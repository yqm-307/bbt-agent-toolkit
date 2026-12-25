#!/usr/bin/env python3
"""Zero-dependency read-only stdio MCP server for the Antigravity session-history plugin.

Implements JSON-RPC 2.0 / Model Context Protocol over newline-delimited stdio.
Exposes four strictly read-only tools for inspecting, listing, searching, and reading
Antigravity and configured Hermes session histories.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from session_history_core import (  # noqa: E402
    DEFAULT_CHARS_PER_MESSAGE,
    format_list_markdown,
    format_read_markdown,
    format_search_markdown,
    format_sources_markdown,
    inspect_sources,
    list_sessions,
    read_session,
    search_sessions,
)

SERVER_INFO = {
    "name": "session-history",
    "version": "0.1.0",
}

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "list_sources",
        "title": "List Session History Sources",
        "description": (
            "Inspect configured session history sources (Antigravity and locally configured "
            "Hermes profiles), their config path, database availability, session counts, and FTS support."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "list_sessions",
        "title": "List Historical Sessions",
        "description": (
            "Browse recent historical sessions across Antigravity ('agy') and locally configured "
            "Hermes profiles ('hermes' or 'hermes:<profile>'), sorted newest-first by activity time."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Target source: 'all' (default), 'agy', 'hermes', or 'hermes:<profile>'.",
                    "default": "all",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                    "description": "Maximum sessions to return (default 20, max 100).",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Pagination offset after merging and sorting (default 0).",
                },
                "since": {
                    "type": "string",
                    "description": "Lower time bound (UTC): relative ('24h', '7d', '2w') or ISO date/datetime ('2026-12-20').",
                },
                "until": {
                    "type": "string",
                    "description": "Upper time bound (UTC): relative or ISO date/datetime.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Case-insensitive literal substring filter on workspace URI, cwd, or git repo root.",
                },
                "title_contains": {
                    "type": "string",
                    "description": "Case-insensitive literal substring filter on session title or preview.",
                },
                "include_archived": {
                    "type": "boolean",
                    "description": "Include archived sessions (defaults to config setting, typically false).",
                },
                "include_subagents": {
                    "type": "boolean",
                    "description": "Include subagent / hidden automation sessions (default false).",
                },
                "exclude_session_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Session IDs to exclude (e.g., the current conversation ID).",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "search_sessions",
        "title": "Search Historical Sessions",
        "description": (
            "Full-text and keyword search across Antigravity and locally configured Hermes session "
            "histories. Supports English/ASCII phrases, Chinese/CJK terms, time bounds, workspace "
            "filtering, and scoping to a single session_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords or quoted phrases (required).",
                },
                "source": {
                    "type": "string",
                    "description": "Target source: 'all' (default), 'agy', 'hermes', or 'hermes:<profile>'.",
                    "default": "all",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional session ID to search within a single session (still subject to filters).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 15,
                    "description": "Maximum hits to return (default 15, max 50).",
                },
                "since": {
                    "type": "string",
                    "description": "Lower session activity time bound (UTC): relative ('24h', '7d', '2w') or ISO date/datetime.",
                },
                "until": {
                    "type": "string",
                    "description": "Upper session activity time bound (UTC): relative or ISO date/datetime.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Case-insensitive literal substring filter on workspace URI, cwd, or git repo root.",
                },
                "role": {
                    "type": "string",
                    "enum": ["all", "user", "assistant", "tool"],
                    "default": "all",
                    "description": "Restrict matching to a specific message role.",
                },
                "include_archived": {
                    "type": "boolean",
                    "description": "Include archived sessions (defaults to config setting).",
                },
                "include_subagents": {
                    "type": "boolean",
                    "description": "Include subagent / hidden automation sessions (default false).",
                },
                "dedupe_by_session": {
                    "type": "boolean",
                    "description": "Return at most one top hit per session (default true globally, false when session_id is set).",
                },
                "exclude_session_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Session IDs to exclude (e.g., the current conversation ID).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "read_session",
        "title": "Read Historical Session Messages",
        "description": (
            "Read a bounded slice of messages from a specific Antigravity or Hermes session. "
            "Supports 'head_tail' overview, 'head', 'tail', 'range', or 'around' a specific "
            "message_id / step_index. Tool outputs and thinking blocks are opt-in across all modes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session or conversation ID to read (required).",
                },
                "source": {
                    "type": "string",
                    "description": "Source identifier ('agy' or 'hermes:<profile>'). Auto-resolved if omitted.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["head_tail", "head", "tail", "range", "around"],
                    "default": "head_tail",
                    "description": "Slice mode: 'head_tail' (default overview), 'head', 'tail', 'range', or 'around'.",
                },
                "anchor_id": {
                    "type": "integer",
                    "description": "Message ID (Hermes) or step_index (AGY) anchor for mode='around'.",
                },
                "window": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 30,
                    "default": 6,
                    "description": "Messages before and after anchor_id when mode='around' (bounded by limit and 60).",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Message offset for mode='head', 'tail', or 'range'.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 60,
                    "default": 20,
                    "description": "Maximum messages to return across all modes (default 20, max 60).",
                },
                "include_tool_calls": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include compact summaries of assistant tool calls (default true).",
                },
                "include_tool_outputs": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include tool result rows (default false across all modes; opt-in).",
                },
                "include_thinking": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include model thinking/reasoning blocks (default false).",
                },
                "include_full": {
                    "type": "boolean",
                    "default": False,
                    "description": "For AGY, read transcript_full.jsonl instead of compact transcript.jsonl.",
                },
                "include_compacted": {
                    "type": "boolean",
                    "default": True,
                    "description": "For Hermes, include compaction-archived messages (default true).",
                },
                "max_chars_per_message": {
                    "type": "integer",
                    "minimum": 100,
                    "maximum": 8000,
                    "default": DEFAULT_CHARS_PER_MESSAGE,
                    "description": "Unified per-message character budget across content, tool_calls, and thinking (default 1500, max 8000).",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
]

_TOOL_ALLOWED_KEYS: Dict[str, set[str]] = {
    t["name"]: set((t["inputSchema"].get("properties") or {}).keys())
    for t in TOOLS
}


class InvalidParamsError(ValueError):
    """Raised when JSON-RPC / tool argument types or shapes violate the schema."""


def _expect_str(args: Dict[str, Any], key: str, *, required: bool = False, default: Optional[str] = None) -> Optional[str]:
    if key not in args:
        if required:
            raise InvalidParamsError(f"Missing required string parameter '{key}'")
        return default
    val = args[key]
    if not isinstance(val, str):
        raise InvalidParamsError(f"Parameter '{key}' must be a string, got {type(val).__name__}")
    return val


def _expect_bool(args: Dict[str, Any], key: str, *, default: Optional[bool] = None) -> Optional[bool]:
    if key not in args:
        return default
    val = args[key]
    if not isinstance(val, bool):
        raise InvalidParamsError(f"Parameter '{key}' must be a boolean, got {type(val).__name__}")
    return val


def _expect_int(args: Dict[str, Any], key: str, *, default: Optional[int] = None) -> Optional[int]:
    if key not in args:
        return default
    val = args[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise InvalidParamsError(f"Parameter '{key}' must be an integer, got {type(val).__name__}")
    return val


def _expect_str_list(args: Dict[str, Any], key: str) -> Optional[List[str]]:
    if key not in args:
        return None
    val = args[key]
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise InvalidParamsError(f"Parameter '{key}' must be an array of strings")
    return val


def _check_unknown_keys(tool_name: str, args: Dict[str, Any]) -> None:
    allowed = _TOOL_ALLOWED_KEYS.get(tool_name)
    if allowed is None:
        return
    unknown = sorted(set(args.keys()) - allowed)
    if unknown:
        raise InvalidParamsError(f"Unknown parameter(s) for '{tool_name}': {', '.join(unknown)}")


def _tool_result(
    text: str,
    structured: Optional[Dict[str, Any]] = None,
    is_error: bool = False,
) -> Dict[str, Any]:
    res: Dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
    }
    if structured is not None:
        res["structuredContent"] = structured
    if is_error:
        res["isError"] = True
    return res


def handle_tool_call(name: str, arguments: Any) -> Dict[str, Any]:
    if name not in _TOOL_ALLOWED_KEYS:
        raise InvalidParamsError(f"Unknown tool: {name}")
    if arguments is None:
        args: Dict[str, Any] = {}
    elif isinstance(arguments, dict):
        args = arguments
    else:
        raise InvalidParamsError("Tool arguments must be a JSON object")

    _check_unknown_keys(name, args)

    if name == "list_sources":
        data = inspect_sources()
        return _tool_result(format_sources_markdown(data), structured=data)

    if name == "list_sessions":
        data = list_sessions(
            source=_expect_str(args, "source", default="all") or "all",
            limit=_expect_int(args, "limit", default=20),  # type: ignore[arg-type]
            offset=_expect_int(args, "offset", default=0),  # type: ignore[arg-type]
            since=_expect_str(args, "since"),
            until=_expect_str(args, "until"),
            workspace=_expect_str(args, "workspace"),
            title_contains=_expect_str(args, "title_contains"),
            include_archived=_expect_bool(args, "include_archived"),
            include_subagents=_expect_bool(args, "include_subagents"),
            exclude_session_ids=_expect_str_list(args, "exclude_session_ids"),
        )
        return _tool_result(format_list_markdown(data), structured=data)

    if name == "search_sessions":
        data = search_sessions(
            query=_expect_str(args, "query", required=True) or "",
            source=_expect_str(args, "source", default="all") or "all",
            session_id=_expect_str(args, "session_id"),
            limit=_expect_int(args, "limit", default=15),  # type: ignore[arg-type]
            since=_expect_str(args, "since"),
            until=_expect_str(args, "until"),
            workspace=_expect_str(args, "workspace"),
            role=_expect_str(args, "role", default="all") or "all",
            include_archived=_expect_bool(args, "include_archived"),
            include_subagents=_expect_bool(args, "include_subagents"),
            dedupe_by_session=_expect_bool(args, "dedupe_by_session"),
            exclude_session_ids=_expect_str_list(args, "exclude_session_ids"),
        )
        return _tool_result(format_search_markdown(data), structured=data)

    if name == "read_session":
        data = read_session(
            session_id=_expect_str(args, "session_id", required=True) or "",
            source=_expect_str(args, "source"),
            mode=_expect_str(args, "mode", default="head_tail") or "head_tail",
            anchor_id=_expect_int(args, "anchor_id"),
            window=_expect_int(args, "window", default=6),  # type: ignore[arg-type]
            offset=_expect_int(args, "offset", default=0),  # type: ignore[arg-type]
            limit=_expect_int(args, "limit", default=20),  # type: ignore[arg-type]
            include_tool_calls=bool(_expect_bool(args, "include_tool_calls", default=True)),
            include_tool_outputs=bool(_expect_bool(args, "include_tool_outputs", default=False)),
            include_thinking=bool(_expect_bool(args, "include_thinking", default=False)),
            include_full=bool(_expect_bool(args, "include_full", default=False)),
            include_compacted=bool(_expect_bool(args, "include_compacted", default=True)),
            max_chars_per_message=_expect_int(args, "max_chars_per_message", default=DEFAULT_CHARS_PER_MESSAGE),  # type: ignore[arg-type]
        )
        return _tool_result(
            format_read_markdown(data),
            structured=data,
            is_error=not bool(data.get("found", False)),
        )

    raise InvalidParamsError(f"Unknown tool: {name}")


def _jsonrpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_message(msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")

    has_id = "id" in msg
    req_id = msg.get("id")
    if has_id and req_id is not None and not isinstance(req_id, (str, int)):
        return _jsonrpc_error(None, -32600, "Invalid Request: id must be string, integer, or null")

    if msg.get("jsonrpc") != "2.0":
        return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request: jsonrpc must be '2.0'")

    method = msg.get("method")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request: method must be a non-empty string")

    raw_params = msg.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        if not has_id:
            return None
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected JSON object")
    params: Dict[str, Any] = raw_params or {}

    # Notifications omit "id" and expect no response
    if not has_id:
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        negotiated = (
            client_ver if (isinstance(client_ver, str) and client_ver in SUPPORTED_PROTOCOL_VERSIONS)
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _jsonrpc_error(req_id, -32602, "Invalid params: tools/call requires non-empty string 'name'")
        arguments = params.get("arguments")
        try:
            result = handle_tool_call(tool_name, arguments)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except InvalidParamsError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))
        except ValueError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": _tool_result(f"Invalid argument: {exc}", is_error=True)}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": _tool_result(f"Tool execution failed: {exc}", is_error=True)}

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _send_response(msg: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (json.JSONDecodeError, ValueError) as exc:
            _send_response(_jsonrpc_error(None, -32700, f"Parse error: {exc}"))
            continue
        try:
            resp = handle_message(msg)
        except Exception as exc:
            req_id = msg.get("id") if isinstance(msg, dict) and isinstance(msg.get("id"), (str, int)) else None
            resp = _jsonrpc_error(req_id, -32603, f"Internal error: {exc}")
        if resp is not None:
            _send_response(resp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
