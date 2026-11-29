"""Hermes tool and passive observers for the toolkit pipeline runtime."""

from functools import partial, wraps
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import sqlite3


HOOK_TIMEOUT_MS = 200
_IDENTIFIER = r"[a-z][a-z0-9-]*"
_TERMINAL_COMMAND = re.compile(
    rf"control\.py\s+(?:start|advance|report)\s+({_IDENTIFIER})\s+({_IDENTIFIER})(?=\s|$|[;&|])"
)
_CHILD_MARKER = re.compile(rf"\[pipeline:({_IDENTIFIER})/({_IDENTIFIER})(?:/({_IDENTIFIER}))?\]")
_ACTIONS = {
    "start": (("name", "run_id"), ("scope", "files")),
    "status": (("name", "run_id"), ("history", "graph")),
    "advance": (("name", "run_id", "expected_revision", "event", "evidence"), ()),
    "report": (("name", "run_id", "kind"), ("task_id", "label", "message", "percent", "outcome", "reason")),
    "list": ((), ("pipeline", "status")),
}
_WRITE_ACTIONS = {"start", "advance", "report"}
_TOOL_SCHEMA = {
    "name": "pipeline",
    "description": "Start, inspect, advance, report on, or list toolkit pipeline runs. Read status before advancing.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(_ACTIONS)},
            "name": {"type": "string", "description": "Pipeline name (except list)."},
            "run_id": {"type": "string", "description": "Run identifier (except list)."},
            "scope": {"type": "string", "enum": ["whole-repo", "files"]},
            "files": {"type": "array", "items": {"type": "string"}},
            "history": {"type": "boolean"},
            "graph": {"type": "boolean"},
            "expected_revision": {"type": "integer", "description": "Current revision required by advance."},
            "event": {"type": "string", "description": "One event available at the current node."},
            "evidence": {"type": "string", "description": "Minimal observed evidence for advance."},
            "kind": {"type": "string", "enum": ["task.started", "task.progress", "task.finished", "node.blocked", "node.unblocked", "note"]},
            "task_id": {"type": "string"},
            "label": {"type": "string"},
            "message": {"type": "string"},
            "percent": {"type": "integer", "minimum": 0, "maximum": 100},
            "outcome": {"type": "string", "enum": ["ok", "failed", "skipped"]},
            "reason": {"type": "string"},
            "pipeline": {"type": "string", "description": "Optional pipeline filter for list."},
            "status": {"type": "string", "description": "Optional run status filter for list."},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


def load_runtime():
    configured = os.environ.get("BBT_PIPELINE_HOME")
    home = Path(configured).expanduser() if configured else Path(__file__).resolve().parents[3] / "tools/pipeline"
    path = home / "pipeline_runtime.py"
    spec = importlib.util.spec_from_file_location("_bbt_pipeline_runtime", path)
    if spec is None or spec.loader is None:
        raise ImportError("no loader for pipeline runtime")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_pipeline_tool(runtime, args, **kwargs):
    try:
        action = args.get("action")
        if not isinstance(action, str) or action not in _ACTIONS:
            raise ValueError("action must be start, status, advance, report, or list")
        required, optional = _ACTIONS[action]
        missing = [key for key in required if key not in args]
        if missing:
            raise ValueError(f"{action} requires: {', '.join(missing)}")
        parameters = {key: args[key] for key in required + optional if key in args}
        if action in _WRITE_ACTIONS:
            # The active core calls bind the owner atomically with the write.
            parameters.update(source="tool", session_id=kwargs.get("session_id") or None)
        handler = getattr(runtime, "list_runs" if action == "list" else action)
        result = handler(**parameters)
    except (OSError, TypeError, ValueError, sqlite3.Error, *runtime.YAML_ERRORS) as exc:
        result = {"error": str(exc)}
    return json.dumps(result, ensure_ascii=False)


def observe(callback):
    @wraps(callback)
    def on_hook(runtime, **kwargs):
        try:
            callback(runtime, **kwargs)
        except Exception:
            # Exceptions can include goal text, paths or tool payloads.
            logging.warning("pipeline: dropped observation from %s", callback.__name__)
    return on_hook


def get_result_fields(result):
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return {}
    return result if isinstance(result, dict) else {}


def record_dispatch(runtime, session_id, result, *, binding):
    if result.get("action"):
        return  # steer/stop/continue are not dispatches
    if result.get("status") == "dispatched" and result.get("mode") == "background":
        mode, ids = "background", result.get("subagent_ids") or []
    elif isinstance(result.get("results"), list):
        mode = "sync"
        ids = [item.get("subagent_id") for item in result["results"] if isinstance(item, dict)]
    else:
        return
    data = {"mode": mode, "subagent_ids": [sid for sid in ids if isinstance(sid, str) and sid.strip()]}
    if isinstance(result.get("delegation_id"), str) and result["delegation_id"]:
        data["delegation_id"] = result["delegation_id"]
    runtime.record_passive(session_id, "subagent.dispatched", data, binding=binding,
                           busy_timeout_ms=HOOK_TIMEOUT_MS)


@observe
def post_tool_call(runtime, *, session_id=None, tool_name=None, status=None,
                   duration_ms=None, error_type=None, args=None, result=None, **_):
    if not session_id:
        return
    match = None
    if tool_name == "terminal" and status == "ok" and isinstance(args, dict):
        match = _TERMINAL_COMMAND.search(args.get("command") or "")
    if match and get_result_fields(result).get("exit_code") == 0:
        binding = runtime.bind_owner(*match.groups(), session_id, via="terminal", busy_timeout_ms=HOOK_TIMEOUT_MS)
    else:
        binding = runtime.get_binding(session_id)
        if binding is None:
            return

    data = {"tool": tool_name, "ok": status == "ok"}
    if duration_ms is not None:
        data["duration_ms"] = duration_ms
    if status != "ok" and error_type:
        data["error"] = error_type
    runtime.record_passive(session_id, "tool.finished", data, binding=binding, busy_timeout_ms=HOOK_TIMEOUT_MS)
    if tool_name == "delegate_task" and status == "ok":
        record_dispatch(runtime, session_id, get_result_fields(result), binding=binding)


@observe
def subagent_start(runtime, *, parent_session_id=None, child_session_id=None,
                   child_subagent_id=None, child_goal=None, **_):
    if not (child_session_id and child_subagent_id and parent_session_id):
        return
    marker = _CHILD_MARKER.search(child_goal or "")
    if marker:
        name, run_id, node = marker.groups()
        via = "marker"
    else:
        parent = runtime.get_binding(parent_session_id)
        if parent is None:
            return
        name, run_id = parent["run_key"].split("/", 1)
        via, node = "subagent", None
    binding = runtime.bind_child(name, run_id, child_session_id, via=via, node=node,
                                 parent_session_id=parent_session_id, subagent_id=child_subagent_id,
                                 busy_timeout_ms=HOOK_TIMEOUT_MS)
    if binding is not None:
        data = {"child_session_id": child_session_id, "parent_session_id": parent_session_id}
        runtime.record_passive(child_session_id, "subagent.started", data, subagent_id=child_subagent_id,
                               busy_timeout_ms=HOOK_TIMEOUT_MS)


@observe
def subagent_stop(runtime, *, child_session_id=None, child_status=None, duration_ms=None, **_):
    if not child_session_id:
        return
    data = {"child_session_id": child_session_id, "status": child_status}
    if duration_ms is not None:
        data["duration_ms"] = duration_ms
    runtime.record_passive(child_session_id, "subagent.stopped", data, busy_timeout_ms=HOOK_TIMEOUT_MS)


@observe
def post_api_request(runtime, *, session_id=None, model=None, api_duration=None, usage=None, **_):
    if not session_id:
        return
    binding = runtime.get_binding(session_id)
    if binding is None:
        return
    data = {"model": model}
    if api_duration is not None:
        data["duration_ms"] = api_duration * 1000
    if usage is not None:
        data.update({key: usage[key] for key in ("input_tokens", "output_tokens") if usage.get(key) is not None})
    runtime.record_passive(session_id, "llm.call", data, binding=binding, busy_timeout_ms=HOOK_TIMEOUT_MS)


@observe
def on_session_finalize(runtime, *, session_id=None, **_):
    if not session_id:
        return
    binding = runtime.get_binding(session_id)
    if binding is None or binding["role"] != "owner":
        return
    runtime.record_passive(session_id, "session.ended", binding=binding, busy_timeout_ms=HOOK_TIMEOUT_MS)
    # The host can turn this hook's return value into a user-visible message.


_HOOKS = (post_tool_call, subagent_start, subagent_stop, post_api_request, on_session_finalize)


def register(ctx):
    try:
        runtime = load_runtime()
    except (ImportError, OSError, ValueError):
        logging.warning("pipeline: runtime unavailable; tool and hooks not registered")
        return
    ctx.register_tool(name="pipeline", toolset="pipeline", schema=_TOOL_SCHEMA,
                      handler=partial(run_pipeline_tool, runtime))
    for hook in _HOOKS:
        ctx.register_hook(hook.__name__, partial(hook, runtime))
