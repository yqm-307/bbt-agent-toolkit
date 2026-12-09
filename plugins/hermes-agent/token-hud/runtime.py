"""Shared runtime: the one live registry both halves of token-hud talk to.

The hook layer feeds events in; the dashboard API reads snapshots. Same
fixed-name-module trick as perf-hud so both files share one instance.
In-memory only — v1 keeps no history file (回顾分析归观测层).
"""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

PLUGIN_ID = "token-hud"
EVENT_STATS = "stats.update"

_HERE = Path(__file__).resolve().parent


def _sibling(name: str):
    module_name = f"hermes_token_hud_{name}"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, _HERE / f"{name}.py")
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError(f"token-hud: cannot load {name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


aggregation = _sibling("aggregation")
SessionAggregate = aggregation.SessionAggregate

_lock = threading.RLock()
_aggregates: dict[str, SessionAggregate] = {}
_last_broadcast = 0.0
_broadcasts = 0
BROADCAST_MIN_INTERVAL = 0.4  # seconds between live pushes


def configure(ctx: Any = None) -> None:
    """Config seam reserved for later; v1 has no settings."""


# Aggregates are in-memory telemetry, not state anyone can act on — a session
# silent for an hour is either ended or abandoned, and keeping its counters
# only leaks memory in a long-running gateway. Two guards matter here:
#   * the session being touched right now is NEVER a prune candidate — a
#     long-idle session that wakes up is still the same session and keeps its
#     counters (dropping it mid-event would lose the very sample being written)
#   * pruning itself is rate-limited, so the registry sort is a once-a-minute
#     cost, not a per-hook cost
_IDLE_TTL_SECONDS = 3600.0
_IDLE_KEEP_MIN = 2
_PRUNE_INTERVAL = 60.0
_last_prune = 0.0


def aggregate(session_id: str) -> SessionAggregate:
    key = session_id or "unknown"
    with _lock:
        _prune_idle(protected=key)
        session = _aggregates.get(key)
        if session is None:
            session = SessionAggregate(key)
            _aggregates[key] = session
        return session


def _prune_idle(protected: str = "") -> None:
    """Drop silent sessions past the TTL, except ``protected``. Caller holds ``_lock``."""
    global _last_prune
    now_mono = time.monotonic()
    if now_mono - _last_prune < _PRUNE_INTERVAL:
        return
    _last_prune = now_mono
    if len(_aggregates) <= _IDLE_KEEP_MIN:
        return
    now = time.time()
    ordered = sorted(_aggregates.values(), key=lambda item: item.last_at or 0, reverse=True)
    keep = {item.session_id for item in ordered[:_IDLE_KEEP_MIN]}
    keep.add(protected)
    for key, item in list(_aggregates.items()):
        if key in keep:
            continue
        last = item.last_at
        if last is not None and now - last > _IDLE_TTL_SECONDS:
            del _aggregates[key]


# -------------------------------------------------------------------- events

def _pick(event: dict[str, Any], *names: str) -> dict[str, Any]:
    return {name: event[name] for name in names if name in event}


def on_pre_api(**event: Any) -> None:
    with _lock:
        agg = aggregate(event.get("session_id", ""))
        agg.note_model(event.get("model", ""), event.get("provider", ""))
        agg.touch()


def on_post_api(**event: Any) -> None:
    fields = _pick(
        event,
        "usage", "api_duration", "started_at", "ended_at",
        "first_chunk_at", "model", "provider", "response_model",
    )
    with _lock:
        aggregate(event.get("session_id", "")).on_api_success(**fields)
    _after_change(event.get("session_id", ""))


def on_api_error(**event: Any) -> None:
    fields = _pick(event, "api_duration", "model", "provider")
    with _lock:
        aggregate(event.get("session_id", "")).on_api_error(**fields)
    _after_change(event.get("session_id", ""))


def on_post_turn(**event: Any) -> None:
    with _lock:
        aggregate(event.get("session_id", "")).on_turn()
    _after_change(event.get("session_id", ""))


def on_session_boundary(started: bool, **event: Any) -> None:
    session_id = event.get("session_id", "")
    with _lock:
        aggregate(session_id).touch()
    _after_change(session_id)


def on_session_delete(**event: Any) -> None:
    with _lock:
        _aggregates.pop(event.get("session_id", ""), None)


_broadcast_lock = threading.Lock()


def _reserve_broadcast_slot() -> bool:
    """Atomically claim the next broadcast slot.

    Without this, two concurrent hooks can both pass a bare check, both build
    a snapshot (yaml read + sort + copy), and one of them is then discarded —
    the exact waste the throttle exists to prevent. Reserving under a tiny
    dedicated lock makes the check-and-set a single step; the loser returns
    before doing any work.
    """
    global _last_broadcast
    with _broadcast_lock:
        now = time.monotonic()
        if now - _last_broadcast < BROADCAST_MIN_INTERVAL:
            return False
        _last_broadcast = now
        return True


def _after_change(session_id: str) -> None:
    # Throttle BEFORE building anything: within the quiet window the snapshot
    # would be dropped anyway, so the sort/copy work is waste on the hook path.
    if not _reserve_broadcast_slot():
        return
    snapshot = snapshot_for(session_id)
    if snapshot is not None:
        _broadcast(snapshot)


def _broadcast(snapshot: dict[str, Any]) -> None:
    """Fan one snapshot out to the desktop (``plugin.token-hud.stats.update``).

    The slot is already reserved by the caller; this only performs the push.
    """
    global _broadcasts
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event

        broadcast_plugin_event(PLUGIN_ID, EVENT_STATS, snapshot)
        _broadcasts += 1
    except Exception:  # bridge absent: the panel polls REST instead
        pass


# ---------------------------------------------------- compression threshold

# The compression trigger lives in the user's compression config, not in any
# hook payload, so the marker has to be resolved here. Resolution mirrors
# agent/context_compressor.py: per-model substring overrides (longest match,
# provider-scoped keys outrank bare ones), then the global ratio. The absolute
# token cap (compression.threshold_tokens) is applied against the real window
# in the snapshot reader, which owns context_length — here we only produce the
# ratio and the cap for the caller to combine.
_cfg_cache: dict[str, Any] = {"at": 0.0, "compression": None}
_CFG_TTL = 30.0  # seconds; config edits are rare and non-fatal to miss briefly


def _compression_config() -> dict[str, Any]:
    now = time.monotonic()
    if now - _cfg_cache["at"] < _CFG_TTL and _cfg_cache["compression"] is not None:
        return _cfg_cache["compression"]
    compression: dict[str, Any] = {}
    try:
        import yaml
        try:
            from hermes_constants import get_hermes_home
            config_path = Path(get_hermes_home()) / "config.yaml"
        except Exception:
            config_path = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "config.yaml"
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(data, dict) and isinstance(data.get("compression"), dict):
            compression = data["compression"]
    except Exception:
        compression = {}
    _cfg_cache["at"] = now
    _cfg_cache["compression"] = compression
    return compression


def compression_threshold(model: str = "", provider: str = "", cfg: Optional[dict[str, Any]] = None) -> Optional[dict[str, float]]:
    """Effective compression trigger for the session's route.

    Returns ``{"ratio": x, "cap_tokens": y}`` (either may be absent), or None
    when compression is disabled/unconfigured — the UI then omits the dashed
    marker instead of inventing one. ``cfg`` is the compression section of the
    user config; callers pre-load it OUTSIDE the registry lock so a sync yaml
    parse can never serialize the hook path.
    """
    if cfg is None:
        cfg = _compression_config()
    if not cfg or cfg.get("enabled", True) is False:
        return None
    try:
        ratio = float(cfg.get("threshold", 0.5))
    except (TypeError, ValueError):
        ratio = 0.5
    overrides = cfg.get("model_thresholds")
    if isinstance(overrides, dict) and overrides and model:
        try:
            from agent.context_compressor import resolve_model_threshold
            ratio = float(resolve_model_threshold(
                model, {str(k): float(v) for k, v in overrides.items()
                        if isinstance(v, (int, float)) and not isinstance(v, bool)},
                ratio, provider or "",
            ))
        except Exception:
            # Core import unavailable: substring fallback, longest key wins
            # (provider-scoped keys only apply on that provider).
            best_key = ""
            best_len = -1
            for key in overrides:
                key_s = str(key)
                if ":" in key_s:
                    scope, _, substr = key_s.partition(":")
                    if scope.strip().lower() != (provider or "").strip().lower() or substr not in model:
                        continue
                    match_len = len(substr)
                elif key_s in model:
                    match_len = len(key_s)
                else:
                    continue
                if match_len > best_len:
                    best_len = match_len
                    best_key = key_s
            if best_key:
                try:
                    ratio = float(overrides[best_key])
                except (TypeError, ValueError):
                    pass
    result: dict[str, float] = {"ratio": ratio}
    cap = cfg.get("threshold_tokens")
    if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap > 0:
        result["cap_tokens"] = float(cap)
    return result


# ------------------------------------------------------------------ read side

def _with_threshold(snapshot: dict[str, Any], cfg: Optional[dict[str, Any]]) -> dict[str, Any]:
    threshold = compression_threshold(snapshot.get("model", ""), snapshot.get("provider", ""), cfg=cfg)
    if threshold is not None:
        snapshot["compression_threshold"] = threshold
    return snapshot


def snapshot_for(session_id: str) -> Optional[dict[str, Any]]:
    cfg = _compression_config()  # outside the registry lock: may touch disk
    with _lock:
        agg = _aggregates.get(session_id or "unknown")
        return _with_threshold(agg.snapshot(), cfg) if agg else None


def focused_snapshot(session_id: str = "", fallback_latest: bool = True) -> Optional[dict[str, Any]]:
    cfg = _compression_config()
    with _lock:
        if session_id:
            agg = _aggregates.get(session_id)
            return _with_threshold(agg.snapshot(), cfg) if agg else None
        if not _aggregates or not fallback_latest:
            return None
        agg = max(_aggregates.values(), key=lambda item: item.last_at or 0)
        return _with_threshold(agg.snapshot(), cfg)


def reset(session_id: str = "") -> dict[str, Any]:
    """Zero this plugin's in-memory counters only; Hermes session state untouched."""
    with _lock:
        if session_id:
            agg = _aggregates.get(session_id)
            if agg is not None:
                fresh = SessionAggregate(agg.session_id)
                agg.__dict__.update(fresh.__dict__)
            return {"reset": agg is not None, "session_id": session_id}
        _aggregates.clear()
        return {"reset": True, "session_id": ""}


def status() -> dict[str, Any]:
    with _lock:
        return {
            "plugin": PLUGIN_ID,
            "sessions_tracked": len(_aggregates),
            "llm_calls_tracked": sum(a.llm_calls for a in _aggregates.values()),
            "broadcasts_sent": _broadcasts,
        }
