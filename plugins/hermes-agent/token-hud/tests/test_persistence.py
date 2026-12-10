"""Persistence acceptance checks: restore, delete/archive contract, reset, validation.

Run from the plugin directory:  python3 tests/test_persistence.py
"""
import importlib.util
import json as jsonlib
import sys
import tempfile
from pathlib import Path

here = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("token_hud_runtime", here / "runtime.py")
rt = importlib.util.module_from_spec(spec)
sys.modules["token_hud_runtime"] = rt
spec.loader.exec_module(rt)

scratch = Path(tempfile.mkdtemp(prefix="token-hud-test-"))
rt._data_dir = lambda: scratch  # test isolation: never touch a real profile

errors = []
def check(name, cond, detail=""):
    if not cond:
        errors.append(f"{name}: {detail}")

def clear_all():
    """Test isolation helper: memory AND tombstones — a bare dict clear would
    leak tombstones between scenarios."""
    rt._aggregates.clear()
    rt._retired.clear()

# --- cold-start read restore: the regression that motivated persistence ---
agg = rt.aggregate("s1")
agg.on_api_success(usage={"input_tokens": 1000, "output_tokens": 500, "cache_read_tokens": 9000},
                   api_duration=10.0, started_at=100.0, first_chunk_at=101.5)
rt._persist(agg)
rt._aggregates.clear()  # simulate a gateway restart: memory empty, disk has the file
snap = rt.snapshot_for("s1")  # pure read path — no write hook involved
check("cold_start_read_restore", snap is not None and snap["input_tokens"] == 1000,
      f"got {snap and snap['input_tokens']}")
check("cold_start_restores_cache", snap is not None and snap["cache_read_tokens"] == 9000,
      f"got {snap and snap['cache_read_tokens']}")
# generation-only: 500 / (10.0 − 1.5 ttft) = 58.8
check("cold_start_restores_tps", snap is not None and abs(((snap or {}).get("tps_core") or 0) - 58.8) < 0.1,
      f"got {snap and snap.get('tps_core')}")

# no file → no ghost entry, no creation
clear_all()
check("no_file_no_ghost", rt.snapshot_for("never-existed") is None)
check("no_ghost_in_registry", "never-existed" not in rt._aggregates)

# --- host delete contract: batch ids, delete/prune erase, archive survives ---
for sid in ("d1", "d2", "d3"):
    a = rt.aggregate(sid)
    a.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
    rt._persist(a)
before = len(list(scratch.glob("*.json")))
rt.on_session_delete(session_id="d1", deleted_ids=["d1", "d2"], reason="prune")
after = len(list(scratch.glob("*.json")))
check("batch_delete_drops_all", before - after == 2, f"before={before} after={after}")
check("unrelated_file_survives", rt._state_path("d3").exists())
rt.on_session_delete(session_id="d3", deleted_ids=["d3"], reason="archive")
check("archive_keeps_file", rt._state_path("d3").exists())

# --- reset erases the durable copy; nothing can resurrect afterwards ---
rt.reset("d3")
check("reset_drops_file", not rt._state_path("d3").exists())
clear_all()
check("reset_no_resurrect", rt.snapshot_for("d3") is None)

# --- validation is all-or-nothing: tampered or wrong-version files rejected whole ---
p = rt._state_path("evil")
p.write_text(jsonlib.dumps({"v": 1, "session_id": "evil", "input_tokens": "lots"}))
check("tampered_numeric_rejected", rt._load_persisted("evil") is None)
p.write_text(jsonlib.dumps({"v": 99, "session_id": "evil", "input_tokens": 1}))
check("wrong_version_rejected", rt._load_persisted("evil") is None)
p.write_text(jsonlib.dumps({"v": 1, "session_id": "other-session", "input_tokens": 1}))
check("mismatched_session_rejected", rt._load_persisted("evil") is None)
p.write_text("{not json")
check("corrupt_rejected", rt._load_persisted("evil") is None)

# unknown never persists
u = rt.aggregate("")
u.on_api_success(usage={"input_tokens": 1}, api_duration=1.0)
rt._persist(u)
check("unknown_never_persisted", not any(f.read_text().find('"unknown"') >= 0 for f in scratch.glob("*.json") if f.is_file()))

# --- FULL reset with empty memory must erase disk-only archives ---
for sid in ("x1", "x2"):
    a = rt.aggregate(sid)
    a.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
    rt._persist(a)
rt._aggregates.clear()  # cold gateway: memory empty, disk has both sessions
res = rt.reset("")
check("full_reset_reports_success", res.get("reset") is True, f"got {res}")
check("full_reset_erases_disk", not any(scratch.glob("*.json")),
      f"left: {[p.name for p in scratch.glob('*.json')]}")
check("full_reset_no_resurrect_x1", rt.snapshot_for("x1") is None)
check("full_reset_no_resurrect_x2", rt.snapshot_for("x2") is None)

# --- error-path persistence: a failed call must survive a restart too ---
# Driven through the REAL hook — testing agg+_persist directly would pass even
# if on_api_error never persisted.
clear_all()
rt.on_api_error(session_id="err1", api_duration=2.0)
clear_all()
snap = rt.snapshot_for("err1")
check("error_call_restored", snap is not None and snap["api_errors"] == 1,
      f"got {snap and snap.get('api_errors')}")
check("error_duration_restored", snap is not None and snap["llm_calls"] == 1,
      f"got {snap and snap.get('llm_calls')}")

# --- write lock table is bounded: distinct missing ids cannot grow memory ---
lock_len_before = len(rt._write_locks)
for i in range(500):
    rt.snapshot_for(f"ghost-{i}")
check("lock_table_bounded", len(rt._write_locks) == lock_len_before,
      f"{lock_len_before} -> {len(rt._write_locks)}")

# --- eviction: write failure keeps the memory copy ---
clear_all()
idle = rt.aggregate("idle1")
idle.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(idle)
# pruning requires len > KEEP_MIN (2): two live sentinels plus the idle one
live = rt.aggregate("live1")
live.on_api_success(usage={"input_tokens": 1, "output_tokens": 1}, api_duration=1.0)
live2 = rt.aggregate("live2")
live2.on_api_success(usage={"input_tokens": 1, "output_tokens": 1}, api_duration=1.0)
import time as timelib
idle.last_at = timelib.time() - 7200  # force past the TTL
idle.mod_count += 1
rt._last_prune = 0.0
orig_write = rt._write_state
rt._write_state = lambda *a, **k: False  # simulate disk failure
candidates = rt._select_evictions(protected="live1")
check("eviction_candidate_selected", idle in candidates, f"candidates={len(candidates)}")
rt._evict_candidates(candidates)
check("failed_flush_keeps_memory", rt._aggregates.get("idle1") is idle,
      "memory copy must survive a failed flush")
rt._write_state = orig_write
rt._evict_candidates(candidates)  # retry with a healthy disk
check("successful_flush_evicts", "idle1" not in rt._aggregates,
      "eviction should commit once the flush succeeds")
check("evicted_file_survives", rt._state_path("idle1").exists())

# --- generation check: a write extracted before a delete must not resurrect ---
clear_all()
victim = rt.aggregate("vic1")
victim.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(victim)
data = victim.state_dict(); data["v"] = 1
import time as _t
extracted = _t.time_ns()
rt.on_session_delete(session_id="vic1", deleted_ids=["vic1"], reason="delete")
# proper defense test: _persist of a deleted object abandons the write
rt._drop_persisted("vic1")
wrote2, _ = rt._persist(victim)  # victim no longer in registry
check("stale_persist_abandoned", wrote2 is False, "write for a deleted session must not commit")
check("stale_file_not_written", not rt._state_path("vic1").exists())

# --- full reset mutual exclusion: an in-flight write cannot outlive the sweep ---
# The design holds ALL shard locks during the sweep, so a persist can only be
# serialized before (file then swept) or after (extracts post-reset state).
# Observable invariant: immediately after reset returns, no archive exists and
# no pre-reset data can be read back.
clear_all()
e1 = rt.aggregate("e1")
e1.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(e1)
rt.reset("")
check("full_reset_mutex_erased", not rt._state_path("e1").exists())
clear_all()
check("full_reset_mutex_no_resurrect", rt.snapshot_for("e1") is None)
# fresh writes after the reset still work
a = rt.aggregate("post-reset")
a.on_api_success(usage={"input_tokens": 1, "output_tokens": 1}, api_duration=1.0)
wrote3, _ = rt._persist(a)
check("post_reset_writes_work", wrote3 is True)

# --- single reset: file gone, state zeroed, mod_count monotone forward ---
clear_all()
r1 = rt.aggregate("r1")
r1.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(r1)
stamp_before = r1.mod_count
res = rt.reset("r1")
check("single_reset_reports", res.get("reset") is True, f"got {res}")
check("single_reset_erased_file", not rt._state_path("r1").exists())
snap = rt.snapshot_for("r1")
check("single_reset_zero_state", snap is not None and snap["input_tokens"] == 0,
      f"got {snap and snap.get('input_tokens')}")
# The stamp must carry FORWARD: zeroing it would let a pre-reset stamp
# coincide with a post-reset one after enough new mutations.
check("mod_count_carried_forward", rt._aggregates["r1"].mod_count > stamp_before,
      f"{rt._aggregates['r1'].mod_count} <= {stamp_before}")

# --- strict validation: missing counters or malformed elements reject whole ---
base = {"v": 1, "session_id": "val1", "mod_count": 1, "reset_count": 0,
        "llm_calls": 1, "api_errors": 0, "input_tokens": 1, "output_tokens": 1,
        "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
        "total_api_ms": 1.0, "total_output_tokens": 1, "core_window": [[1, 1.0]],
        "ttft_ms": [100.0], "calls": [{"tps": 1.0, "ttft": 100.0}],
        "last_call": {"input": 1, "cache_read": 0, "cache_write": 0, "reasoning": 0, "output": 1},
        "first_at": 1.0, "last_at": 1.0}
p = rt._state_path("val1")
p.write_text(jsonlib.dumps(base))
check("valid_archive_accepted", rt._load_persisted("val1") is not None)
missing = dict(base); del missing["llm_calls"]
p.write_text(jsonlib.dumps(missing))
check("missing_counter_rejected", rt._load_persisted("val1") is None)
null_counter = dict(base); null_counter["input_tokens"] = None
p.write_text(jsonlib.dumps(null_counter))
check("null_counter_rejected", rt._load_persisted("val1") is None)
bad_window = dict(base); bad_window["core_window"] = [[1]]
p.write_text(jsonlib.dumps(bad_window))
check("malformed_window_rejected", rt._load_persisted("val1") is None)
bad_call = dict(base); bad_call["calls"] = [{"tps": "fast"}]
p.write_text(jsonlib.dumps(bad_call))
check("malformed_call_rejected", rt._load_persisted("val1") is None)
extra = jsonlib.loads(jsonlib.dumps(base))
extra["calls"][0]["evil_extra"] = "x"
extra["last_call"]["evil_extra"] = 1
p.write_text(jsonlib.dumps(extra))
restored = rt._load_persisted("val1")
check("extra_keys_stripped", restored is not None
      and all("evil_extra" not in c for c in restored._calls)
      and "evil_extra" not in (restored.last_call or {}),
      "stray keys must never survive the round-trip")
# stricter negatives: empty/partial call dicts, wrong-typed identity fields
empty_call = jsonlib.loads(jsonlib.dumps(base)); empty_call["calls"] = [{}]
p.write_text(jsonlib.dumps(empty_call))
check("empty_call_rejected", rt._load_persisted("val1") is None)
partial_call = jsonlib.loads(jsonlib.dumps(base)); partial_call["calls"] = [{"tps": 1.0}]
p.write_text(jsonlib.dumps(partial_call))
check("partial_call_rejected", rt._load_persisted("val1") is None)
null_values = jsonlib.loads(jsonlib.dumps(base)); null_values["calls"] = [{"tps": None, "ttft": None}]
p.write_text(jsonlib.dumps(null_values))
check("null_measurement_accepted", rt._load_persisted("val1") is not None,
      "a call without tps/ttft measurement is a real writer shape")
bad_model = jsonlib.loads(jsonlib.dumps(base)); bad_model["model"] = {"nested": 1}
p.write_text(jsonlib.dumps(bad_model))
check("object_model_rejected", rt._load_persisted("val1") is None)
bad_stamp = jsonlib.loads(jsonlib.dumps(base)); bad_stamp["mod_count"] = "5"
p.write_text(jsonlib.dumps(bad_stamp))
check("string_stamp_rejected", rt._load_persisted("val1") is None)
neg_stamp = jsonlib.loads(jsonlib.dumps(base)); neg_stamp["mod_count"] = -3
p.write_text(jsonlib.dumps(neg_stamp))
check("negative_stamp_rejected", rt._load_persisted("val1") is None)
p.unlink(missing_ok=True)

# ================= controlled interleavings =================

# --- full reset vs in-flight write, real threads with a barrier ---
# The barrier pauses the writer inside the shard lock BEFORE the rename.
# Reset then blocks acquiring that shard — proving the mutex by construction:
# once the writer is released, reset sweeps AFTER the write commits, so the
# freshly written file is erased. Final state: no file, no resurrection.
import threading as th

clear_all()
for victim_file in scratch.iterdir():
    victim_file.unlink()
cc = rt.aggregate("cc1")
cc.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)

inside_write = th.Event()
release_write = th.Event()
orig_write = rt._write_state
def paused_write(session_id, data):
    if session_id == "cc1":
        inside_write.set()
        release_write.wait(timeout=10)
    return orig_write(session_id, data)
rt._write_state = paused_write
writer = th.Thread(target=rt._persist, args=(cc,), daemon=True)
writer.start()
inside_write.wait(timeout=10)  # writer now holds cc1's shard, pre-rename
reset_done = []
resetter = th.Thread(target=lambda: reset_done.append(rt.reset("")), daemon=True)
resetter.start()
# give the resetter a moment to reach the shard acquisition — it MUST block
# there because the writer still holds cc1's shard
timelib.sleep(0.3)
check("reset_blocked_by_inflight_write", not reset_done,
      "reset must not complete while a write holds a shard")
release_write.set()
writer.join(timeout=10)
resetter.join(timeout=10)
rt._write_state = orig_write
check("mutex_reset_completed", bool(reset_done), "reset must complete after the write releases")
check("mutex_full_reset_erases_cc1", not rt._state_path("cc1").exists(),
      "the in-flight write committed BEFORE the sweep, so the sweep erases it")
clear_all()
check("mutex_full_reset_no_resurrect", rt.snapshot_for("cc1") is None)

# --- eviction with activity BETWEEN flush and commit: structurally impossible ---
# Flush and commit share one shard-lock hold now, so no event can interleave
# there at all. What survives testing is the boundary's two honest behaviors:
# (1) an undisturbed idle session evicts with its archive complete;
# (2) activity before the commit revalidates as "no longer idle" — eviction
#     correctly abandons, memory AND disk both keep the full state.
clear_all()
ev = rt.aggregate("ev1")
ev.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(ev)
lv1 = rt.aggregate("elive1"); lv1.on_api_success(usage={"input_tokens": 1, "output_tokens": 1}, api_duration=1.0)
lv2 = rt.aggregate("elive2"); lv2.on_api_success(usage={"input_tokens": 1, "output_tokens": 1}, api_duration=1.0)
ev.last_at = timelib.time() - 7200
rt._last_prune = 0.0
candidates = rt._select_evictions(protected="elive1")
check("eviction_selects_idle", ev in candidates)
rt._evict_candidates(candidates)
check("eviction_committed_when_undisturbed", "ev1" not in rt._aggregates)
check("evicted_file_survives2", rt._state_path("ev1").exists())
restored = rt._resolve_readonly("ev1")
check("evicted_state_complete", restored is not None and restored.input_tokens == 10,
      f"archive must carry the full state, got {restored and restored.input_tokens}")

# (2) same setup, but activity lands before the eviction runs
clear_all()
ev2 = rt.aggregate("ev2")
ev2.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(ev2)
lv3 = rt.aggregate("xlive1"); lv3.on_api_success(usage={"input_tokens": 1, "output_tokens": 1}, api_duration=1.0)
lv4 = rt.aggregate("xlive2"); lv4.on_api_success(usage={"input_tokens": 1, "output_tokens": 1}, api_duration=1.0)
ev2.last_at = timelib.time() - 7200
rt._last_prune = 0.0
candidates = rt._select_evictions(protected="xlive1")
check("eviction_selects_idle2", ev2 in candidates)
ev2.on_api_success(usage={"input_tokens": 4, "output_tokens": 2}, api_duration=1.0)  # reactivates: fresh last_at
rt._evict_candidates(candidates)
check("activity_blocks_eviction", rt._aggregates.get("ev2") is ev2,
      "a session active at commit time must never be evicted")
check("active_state_intact", ev2.input_tokens == 14)

# --- delete-vs-late-hook with a STALE reference (first validation fails) ---
# Drive the actual failure branch: hand _mutate_live an object that was
# orphaned by a delete. aggregate() is monkeypatched to return the stale ref
# once — after that the real lookup path runs inside the shard lock.
clear_all()
dl = rt.aggregate("dl1")
dl.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(dl)
stale = dl  # the reference a hook would hold when the delete lands
rt.on_session_delete(session_id="dl1", deleted_ids=["dl1"], reason="delete")
check("dl1_memory_gone", "dl1" not in rt._aggregates)
check("dl1_file_gone", not rt._state_path("dl1").exists())
mutated = []
orig_aggregate = rt.aggregate
calls = {"n": 0}
def stale_once(session_id):
    calls["n"] += 1
    return stale if calls["n"] == 1 else orig_aggregate(session_id)
rt.aggregate = stale_once
try:
    result = rt._mutate_live("dl1", lambda a: (mutated.append(True), a.on_api_success(
        usage={"input_tokens": 4, "output_tokens": 2}, api_duration=1.0)))
finally:
    rt.aggregate = orig_aggregate
check("late_hook_after_delete_dropped", result is None and not mutated,
      "a hook holding a pre-delete reference must not mutate anything")
check("delete_not_resurrected_memory", "dl1" not in rt._aggregates)
check("delete_not_resurrected_disk", not rt._state_path("dl1").exists())

# --- same stale-reference scenario for EVICTION: restore + land exactly once ---
clear_all()
rt2 = rt.aggregate("rt2")
rt2.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(rt2)
stale2 = rt2
del rt._aggregates["rt2"]  # evicted: memory gone, file stays
check("rt2_file_kept", rt._state_path("rt2").exists())
calls = {"n": 0}
def stale_once2(session_id):
    calls["n"] += 1
    return stale2 if calls["n"] == 1 else orig_aggregate(session_id)
rt.aggregate = stale_once2
try:
    result = rt._mutate_live("rt2", lambda a: a.on_api_success(
        usage={"input_tokens": 4, "output_tokens": 2}, api_duration=1.0))
finally:
    rt.aggregate = orig_aggregate
back = rt._aggregates.get("rt2")
check("evict_stale_ref_restores", result is not None and back is not None
      and back.input_tokens == 14,
      f"restored 10 + event 4 = 14, got {back and back.input_tokens}")
check("evict_restore_not_stale_object", back is not stale2,
      "the live object must be the disk-restored one, not the orphan")

# --- unlink failure: the tombstone still prevents resurrection ---
# The archive survives on disk, but deleted means deleted: no read restore,
# no write-path revival, no memory entry.
clear_all()
uf = rt.aggregate("uf1")
uf.on_api_success(usage={"input_tokens": 10, "output_tokens": 5}, api_duration=1.0)
rt._persist(uf)
orig_drop = rt._drop_persisted
rt._drop_persisted = lambda sid: False  # unlink fails
try:
    rt.on_session_delete(session_id="uf1", deleted_ids=["uf1"], reason="delete")
finally:
    rt._drop_persisted = orig_drop
check("unlink_failed_file_survives", rt._state_path("uf1").exists())
check("tombstone_blocks_read_restore", rt._resolve_readonly("uf1") is None)
check("tombstone_blocks_aggregate", rt.aggregate("uf1") is None)
check("tombstone_blocks_snapshot", rt.snapshot_for("uf1") is None)
rt._drop_persisted("uf1")  # cleanup for the next scenario

if errors:
    print("FAILURES:")
    for e in errors:
        print(" -", e)
    sys.exit(1)
print("persistence checks passed")
