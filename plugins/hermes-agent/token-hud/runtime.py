"""Shared runtime for the hook writer and the dashboard snapshot reader.

The fixed module name shares the registry within a process. The dashboard
snapshot reads disk directly because it may run outside the hook process.

Persistence: one small JSON per session under the plugin's own data dir,
written once per completed api call (success or error) and deleted with the
session. Counters only — never any payload. This is what survives a gateway
restart or plugin reload; 跨会话回顾分析仍然归观测层,这里只服务"恢复当前会话的 HUD".
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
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


def aggregate(session_id: str) -> Optional[SessionAggregate]:
    """Resolve the live aggregate for a session — the ONE place where
    tombstones, liveness, restore and creation are decided. Everything commits
    inside a single shard-lock hold: deletion, eviction flush and the
    full-reset sweep all need that same lock, so no invalidation can interleave
    between the decision and the object the caller receives.

    Contract: the returned object is ALWAYS the registry's live entry for its
    id (or None for a tombstoned id). Every other path — mutation, persist,
    eviction — derives its consistency from this single choke point.

    Documented exception: the "unknown" bucket never persists, so its creation
    is protected by the registry lock alone — the shard protocol exists to
    keep memory and disk coherent, and there is no disk side to protect."""
    key = session_id or "unknown"
    with _lock:
        candidates = _select_evictions(protected=key)
    _evict_candidates(candidates)
    if key == "unknown":
        with _lock:
            session = _aggregates.get(key)
            if session is None:
                session = SessionAggregate(key)
                _aggregates[key] = session
            return session
    with _write_lock_for(key):
        with _lock:
            if key in _retired:
                return None  # deleted ids never come back, whatever the disk says
            session = _aggregates.get(key)
            if session is not None:
                return session
        # Restore and publish inside the SAME shard hold: a delete that lands
        # while the disk read is in flight cannot resurrect the session,
        # because it cannot pass this lock until the publish decision is made.
        restored = _load_persisted(key)
        with _lock:
            if key in _retired:
                return None
            session = _aggregates.get(key)
            if session is None:
                session = restored if restored is not None else SessionAggregate(key)
                _aggregates[key] = session
            return session


# ---------------------------------------------------------------- persistence
#
# One JSON per session, keyed by a hash of the session id so arbitrary ids
# never become paths. Writes are atomic (unique tmp + rename) and happen once
# per COMPLETED api call — the natural granularity of this telemetry, bounded
# by network latency, so no throttle state machine is needed at all. Counters
# only, never any payload. The unknown bucket is never persisted.
#
# Consistency model: every mutation of an aggregate bumps ``mod_count``. Every
# write/restore/delete validates against the LIVE registry under the session
# write lock, so an in-flight operation for a deleted/reset session can never
# resurrect it — neither in memory nor on disk.
#
# Lock order (never reversed): session write lock → registry ``_lock``.
# ``_write_locks`` is a fixed 64-shard table, so lookups for nonexistent
# sessions cannot grow memory. Disk I/O never happens under the registry lock.
#
# Single-writer assumption: one gateway process per profile — the hash-named
# file makes cross-process corruption impossible to hide, but last-writer-wins
# across processes is accepted.
#
# What lands on disk (README mirrors this): the plaintext session id, model
# and provider slug, wall-clock activity timestamps, and token/timing
# counters. No message content, no payloads.

_STATE_VERSION = 1
# Fixed shard table: 64 locks total regardless of how many distinct session
# ids are ever queried — a stream of misses can never grow the process.
_write_locks = [threading.Lock() for _ in range(64)]


def _data_dir() -> Path:
    """``$HERMES_HOME/plugin-data/token-hud`` — the profile-scoped per-plugin
    location hermes provisions for plugin state (same contract as other
    plugins' data dirs)."""
    try:
        from hermes_constants import get_hermes_home
        home = Path(get_hermes_home())
    except Exception:
        home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
    return home / "plugin-data" / PLUGIN_ID


def _state_path(session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()[:32]
    return _data_dir() / f"{digest}.json"


def _write_lock_for(session_id: str) -> threading.Lock:
    shard = int(hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest(), 16) % len(_write_locks)
    return _write_locks[shard]


def _write_state(session_id: str, data: dict[str, Any]) -> bool:
    """Atomically write one session's state. False on any failure — callers
    treat it as a signal for eviction decisions, never as an error to raise."""
    if not session_id or session_id == "unknown":
        return False
    tmp: Optional[Path] = None
    try:
        target_dir = _data_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        path = _state_path(session_id)
        # Unique tmp per process+thread: two writers must never share one
        # scratch file even though they serialize on the session lock.
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:  # disk trouble must never break a hook
        try:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def _persist(session: SessionAggregate) -> tuple[bool, int]:
    """Atomic-extraction write: state extraction and liveness validation are
    ONE indivisible step (shard lock → registry lock). Whatever gets written
    is therefore always a consistent snapshot of a live object — never a stale
    extraction validated later, and a concurrent mutation can never falsely
    abandon the write (it either lands inside the extraction or after it,
    in which case this write carries it).

    Only commits for the object that is STILL the registry's live entry: a
    delete/reset that interleaves removes or zeroes that entry, so an
    in-flight write can never resurrect erased state.

    Returns ``(written, mod_count)`` — eviction uses the stamp to prove the
    state on disk IS the state it is about to drop from memory.
    """
    session_id = session.session_id
    with _write_lock_for(session_id):
        with _lock:
            live = _aggregates.get(session_id)
            if live is not session:
                return False, session.mod_count
            data = session.state_dict()
            data["v"] = _STATE_VERSION
            stamp = session.mod_count
        return _write_state(session_id, data), stamp


def _drop_persisted(session_id: str) -> bool:
    """Erase the archive. True on success or absence; False only when the file
    actually exists but cannot be removed — callers surface that, because a
    silent failure means the old state resurrects on the next cold read."""
    try:
        _state_path(session_id).unlink(missing_ok=True)
        return True
    except Exception:
        return False


def _load_persisted(session_id: str, *, strict: bool = False) -> Optional[SessionAggregate]:
    """Restore an exact session. The HTTP reader distinguishes unreadable
    state from a missing archive; the hook stays fail-open.

    Validation is all-or-nothing by design: a file with a wrong version, a
    mismatched session id, non-numeric counters or malformed history is
    rejected WHOLE — resuming half a state would silently mix counters from
    different lives of the session."""
    if not session_id or session_id == "unknown":
        return None
    try:
        data = json.loads(_state_path(session_id).read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("v") != _STATE_VERSION
                or data.get("session_id") != session_id or not _state_fields_sane(data)):
            raise ValueError("invalid token-hud archive")
        return aggregation.SessionAggregate.from_state_dict(data)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        if strict:
            raise
        return None


def _finite_number(value: Any, ceiling: float = 1e15) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= ceiling and value == value)  # value==value rejects NaN


def _state_fields_sane(data: dict[str, Any]) -> bool:
    """v1 archive validation, all-or-nothing. Required counters must exist and
    be finite non-negative numbers; window/history shapes must be exact.
    Anything else — missing fields, nulls, strings-in-numeric-slots, malformed
    elements — rejects the WHOLE file, because a partial state would silently
    mix counters from different lives of the session."""
    required = ("llm_calls", "api_errors", "input_tokens", "output_tokens",
                "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
                "total_api_ms", "total_output_tokens")
    for key in required:
        if key not in data or not _finite_number(data.get(key)):
            return False
    window = data.get("core_window")
    if not isinstance(window, list):
        return False
    for pair in window:
        if not isinstance(pair, list) or len(pair) != 2 or not all(_finite_number(v) for v in pair):
            return False
    ttft = data.get("ttft_ms")
    if not isinstance(ttft, list) or not all(_finite_number(v) for v in ttft):
        return False
    calls = data.get("calls")
    if not isinstance(calls, list):
        return False
    for call in calls:
        if not isinstance(call, dict):
            return False
        # The writer shape is exactly {"tps", "ttft"}: keys must be present,
        # values may be null (missing measurement) or a finite number. An
        # empty or partial dict is not something this plugin ever writes.
        for key in ("tps", "ttft"):
            if key not in call:
                return False
            value = call[key]
            if value is not None and not _finite_number(value):
                return False
    last_call = data.get("last_call")
    if last_call is not None:
        if not isinstance(last_call, dict):
            return False
        for key in ("input", "cache_read", "cache_write", "reasoning", "output"):
            if not _finite_number(last_call.get(key)):
                return False
    context_max = data.get("context_max")
    if context_max is not None and not (type(context_max) is int and context_max > 0):
        return False
    # Generation stamp: always written, so it must be PRESENT as a
    # non-negative int — null, absence, bools and numeric strings are all
    # shapes this writer never produces.
    mod_count = data.get("mod_count")
    if not isinstance(mod_count, int) or isinstance(mod_count, bool) or mod_count < 0:
        return False
    # Identity fields must be strings WHEN PRESENT (absence falls back to "");
    # an explicit null or object would stringily re-persist garbage.
    for key in ("model", "provider"):
        if key in data and not isinstance(data[key], str):
            return False
    for key in ("first_at", "last_at"):
        value = data.get(key)
        if value is not None and not _finite_number(value, ceiling=1e18):
            return False
    return True


def _select_evictions(protected: str = "") -> list[SessionAggregate]:
    """Pick idle sessions past the TTL (rate-limited). Caller holds ``_lock``;
    the flush+drop happens later, outside it, in ``_evict_candidates``."""
    global _last_prune
    now_mono = time.monotonic()
    if now_mono - _last_prune < _PRUNE_INTERVAL:
        return []
    _last_prune = now_mono
    if len(_aggregates) <= _IDLE_KEEP_MIN:
        return []
    now = time.time()
    ordered = sorted(_aggregates.values(), key=lambda item: item.last_at or 0, reverse=True)
    keep = {item.session_id for item in ordered[:_IDLE_KEEP_MIN]}
    keep.add(protected)
    evict: list[SessionAggregate] = []
    for key, item in list(_aggregates.items()):
        if key in keep:
            continue
        last = item.last_at
        if last is not None and now - last > _IDLE_TTL_SECONDS:
            evict.append(item)
    return evict


def _evict_candidates(candidates: list[SessionAggregate]) -> None:
    """Flush and drop eviction candidates — both steps inside ONE shard-lock
    hold per session. Flush and commit can therefore never observe different
    states of the world: a mutation either precedes the extraction (and is
    carried to disk) or follows the commit decision (and the object stays).

    The commit rule is strict: only evict when the flush SUCCEEDED, the
    flushed stamp still matches the live object (nothing arrived since), the
    registry entry is still that same object, and the session is STILL idle.
    A failed write keeps the memory copy — the only up-to-date state must
    never be thrown away. Tombstoned candidates are dropped without a flush:
    the delete owns their archive now."""
    now = time.time()
    for item in candidates:
        key = item.session_id
        with _write_lock_for(key):
            with _lock:
                if key in _retired or _aggregates.get(key) is not item:
                    continue
                data = item.state_dict()
                data["v"] = _STATE_VERSION
                stamp = item.mod_count
            if key != "unknown" and not _write_state(key, data):
                continue  # disk trouble: memory copy survives, nothing lost
            with _lock:
                current = _aggregates.get(key)
                if (current is item and item.mod_count == stamp
                        and item.last_at is not None and now - item.last_at > _IDLE_TTL_SECONDS):
                    del _aggregates[key]


# -------------------------------------------------------------------- events

def _pick(event: dict[str, Any], *names: str) -> dict[str, Any]:
    return {name: event[name] for name in names if name in event}


# Deletion tombstones: a deleted session id must NEVER be resurrected by an
# in-flight hook — not even when the archive unlink fails (in which case the
# file-existence signal would lie). In-memory scope is correct: tombstones
# only need to outlive in-flight hooks, and hooks cannot survive the process
# that would need the tombstone. Hermes never reuses a deleted session id for
# a new session, so tombstones never expire semantically; the cap is purely a
# memory bound (256 ids ≈ a few KB — stale-hook resurrection past the cap is
# accepted as a documented ceiling).
_retired: dict[str, None] = {}
_RETIRED_CAP = 256


def _retire(session_id: str) -> None:
    """Tombstone a deleted session. Caller holds the registry lock."""
    _retired.pop(session_id, None)
    _retired[session_id] = None
    while len(_retired) > _RETIRED_CAP:
        _retired.pop(next(iter(_retired)))


def _mutate_live(session_id: str, mutation: Any) -> Optional[SessionAggregate]:
    """Mutate the live aggregate inside one shard-lock hold. ``aggregate()``
    is the single choke point where tombstones, restore and creation are
    decided — so a validation failure here can only mean an eviction committed
    in the microscopic gap between resolution and this lock. Re-resolving
    through the same choke point is unconditionally safe: it restores the
    evicted session from disk, or returns None for a tombstoned one."""
    for _attempt in range(2):
        agg = aggregate(session_id)
        if agg is None:
            return None  # tombstoned: the event dies with the session
        key = session_id or "unknown"
        with _write_lock_for(key):
            with _lock:
                if key != "unknown" and key in _retired:
                    return None
                if _aggregates.get(key) is agg:
                    mutation(agg)
                    return agg
        # evicted in the gap: loop once — aggregate() re-resolves from disk
    return None  # twice-evicted inside one event: drop as noise, fail-open


def on_pre_api(**event: Any) -> None:
    _mutate_live(
        event.get("session_id", ""),
        lambda agg: (agg.note_model(event.get("model", ""), event.get("provider", "")), agg.touch()),
    )


def on_post_api(**event: Any) -> None:
    fields = _pick(
        event,
        "usage", "api_duration", "started_at", "ended_at",
        "first_chunk_at", "model", "provider", "response_model", "context_length",
    )
    agg = _mutate_live(event.get("session_id", ""), lambda item: item.on_api_success(**fields))
    # One write per completed call — the natural granularity, bounded by
    # network latency. Atomic extraction inside _persist means a concurrent
    # hook can never falsely abandon this write.
    if agg is not None:
        _persist(agg)
    _after_change(event.get("session_id", ""))


def on_api_error(**event: Any) -> None:
    fields = _pick(event, "api_duration", "model", "provider")
    agg = _mutate_live(event.get("session_id", ""), lambda item: item.on_api_error(**fields))
    # Same persistence as the success path: a failed final call must survive
    # a restart exactly like a successful one.
    if agg is not None:
        _persist(agg)
    _after_change(event.get("session_id", ""))


def on_post_turn(**event: Any) -> None:
    _mutate_live(event.get("session_id", ""), lambda agg: agg.on_turn())
    _after_change(event.get("session_id", ""))


def on_session_boundary(started: bool, **event: Any) -> None:
    session_id = event.get("session_id", "")
    agg = _mutate_live(session_id, lambda item: item.touch())
    if not started and agg is not None:
        # End/finalize is the last chance to capture the session's tail —
        # flush whatever arrived since the last completed call.
        _persist(agg)
    _after_change(session_id)


def on_session_delete(**event: Any) -> None:
    """The host fires ONE hook per sweep: ``deleted_ids`` carries the batch,
    ``reason`` separates a real delete/prune from a soft archive. An archived
    session can come back — its stats must survive; only delete/prune erase."""
    reason = str(event.get("reason") or "delete")
    if reason == "archive":
        return
    ids = event.get("deleted_ids")
    if not isinstance(ids, list) or not ids:
        ids = [event.get("session_id", "")]
    for session_id in ids:
        if not session_id:
            continue
        # Write lock first (the global lock order), registry inside: removal
        # and file deletion are atomic against any in-flight restore or write
        # for this session — they need the same write lock to commit. The
        # tombstone is the durable signal: even if the unlink fails, late
        # hooks and read-restores still treat the session as dead.
        with _write_lock_for(session_id):
            with _lock:
                _aggregates.pop(session_id, None)
                _retire(session_id)
            if not _drop_persisted(session_id):
                # fail-open contract: never raise inside a hook, but a file
                # that refuses to die WILL resurrect on the next cold read —
                # that must be visible somewhere.
                print(f"token-hud: WARNING could not erase archive for deleted session {session_id!r}",
                      file=sys.stderr)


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


def _resolve_readonly(key: str) -> Optional[SessionAggregate]:
    """Read-side resolution: same tombstone/restore discipline as the write
    path, but NEVER creates an empty object — querying a session that has no
    archive must not materialize a ghost entry (memory growth on lookups,
    zeroed ghost files on the next eviction flush). A restored archive IS
    published: subsequent events must accumulate onto it, not restart."""
    with _write_lock_for(key):
        with _lock:
            if key in _retired:
                return None
            existing = _aggregates.get(key)
            if existing is not None:
                return existing
        restored = _load_persisted(key)
        if restored is None:
            return None
        with _lock:
            if key in _retired:
                return None
            existing = _aggregates.get(key)
            if existing is not None:
                return existing
            _aggregates[key] = restored
            return restored


def persisted_snapshot(session_id: str) -> Optional[dict[str, Any]]:
    """Read the current profile's archive without caching a second copy.

    Atomic replacement lets a separate HTTP process see each completed write
    without publishing a stale session into its own registry.
    """
    with _write_lock_for(session_id):
        with _lock:
            if session_id in _retired:
                return None
        agg = _load_persisted(session_id, strict=True)
    return _with_threshold(agg.snapshot(), cfg=None) if agg is not None else None


def snapshot_for(session_id: str) -> Optional[dict[str, Any]]:
    cfg = _compression_config()  # outside the registry lock: may touch disk
    key = session_id or "unknown"
    if key != "unknown":
        agg = _resolve_readonly(key)
    else:
        with _lock:
            agg = _aggregates.get(key)
    if agg is None:
        return None
    with _lock:
        return _with_threshold(agg.snapshot(), cfg)


def focused_snapshot(session_id: str = "", fallback_latest: bool = True) -> Optional[dict[str, Any]]:
    cfg = _compression_config()
    if session_id:
        return snapshot_for(session_id)
    with _lock:
        if not _aggregates or not fallback_latest:
            return None
        agg = max(_aggregates.values(), key=lambda item: item.last_at or 0)
        return _with_threshold(agg.snapshot(), cfg)


def reset(session_id: str = "") -> dict[str, Any]:
    """Zero this plugin's counters only; Hermes session state untouched.

    Must erase the persisted file too — otherwise the next read-side restore
    (or a gateway restart) resurrects exactly what the user asked to forget,
    and reset would be a lie. Sessions already evicted from memory are covered
    because the file, not the registry, is the durable copy."""
    if session_id:
        # Whole sequence under the session write lock: an in-flight persist
        # serialized BEFORE us commits the pre-reset state, then we erase it —
        # correct order. One serialized after us extracts the POST-reset state
        # (atomic extraction), so stale pre-reset data can never be written.
        with _write_lock_for(session_id):
            with _lock:
                agg = _aggregates.get(session_id)
                if agg is not None:
                    # mod_count carries FORWARD across the reset: the stamp is
                    # the monotone proof eviction relies on, and zeroing it
                    # would let a pre-reset stamp coincide with a post-reset
                    # one after enough new mutations.
                    carry = agg.mod_count + 1
                    fresh = SessionAggregate(agg.session_id)
                    fresh.mod_count = carry
                    agg.__dict__.update(fresh.__dict__)
            erased = _drop_persisted(session_id)
        result: dict[str, Any] = {"reset": erased, "session_id": session_id}
        if not erased:
            result["warning"] = "persisted file could not be erased — old counters may resurface"
        return result
    # Full reset: mutual exclusion, not a wall-clock heuristic. Holding EVERY
    # shard lock (fixed order — no other path ever nests two shards, so no
    # deadlock) makes the sweep atomic against every write/restore/delete of
    # every session: they all need one of these locks to commit. The registry
    # key set is NOT the disk inventory (a cold gateway may hold nothing in
    # memory), so the sweep covers the whole data dir.
    shards = _write_locks  # fixed list order — deterministic acquisition
    # ExitStack: if acquiring is ever interrupted midway, the shards already
    # held still unwind in reverse order instead of wedging every later write.
    with contextlib.ExitStack() as stack:
        for shard in shards:
            stack.enter_context(shard)
        with _lock:
            # No tombstones here: reset means "counters back to zero", not
            # "session gone" — sessions keep counting afterwards, exactly like
            # the single-session reset. Consistency for in-flight operations
            # comes from the shard locks this sweep holds, not from tombstones
            # (which would also evict REAL deletion tombstones under the cap).
            _aggregates.clear()
        leftovers = 0
        data_dir = _data_dir()
        try:
            # iterdir directly, no is_dir pre-check: a stat that fails with a
            # permission error must report failure, not silently skip. Only a
            # genuinely absent directory counts as already-empty.
            entries = list(data_dir.iterdir())
        except FileNotFoundError:
            entries = []
        except OSError:
            leftovers = -1  # unreadable directory: nothing erased, say so
            entries = None
        if entries is not None:
            for entry in entries:
                if not entry.name.endswith((".json", ".tmp")):
                    continue
                try:
                    entry.unlink()
                except OSError:
                    leftovers += 1
    result = {"reset": leftovers == 0, "session_id": ""}
    if leftovers:
        result["warning"] = "some persisted files could not be erased" if leftovers > 0 else "data dir unreadable"
    return result


def status() -> dict[str, Any]:
    with _lock:
        return {
            "plugin": PLUGIN_ID,
            "sessions_tracked": len(_aggregates),
            "llm_calls_tracked": sum(a.llm_calls for a in _aggregates.values()),
            "broadcasts_sent": _broadcasts,
        }
