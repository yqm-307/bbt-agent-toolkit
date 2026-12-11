"""HTTP snapshot contract: hook write → GET /snapshot for the same profile.

Covers only what the persistence unit checks cannot see:
  * a completed hook writes an archive the HTTP reader actually serves,
  * a forked (new) session ID starts from zero instead of inheriting the parent's counters,
  * a legacy v1 archive without ``context_max`` still reads back (counters kept, window null),
  * ``session_id`` is required and non-empty (no "most recently active" fallback),
  * a corrupt archive is an error (503), not a silent empty snapshot.

Isolation: the data dir is a fresh temp directory and the compression config is
stubbed, so no real profile file is read or written.

Run from the plugin directory:  python3 -B tests/test_snapshot_api.py
"""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

here = Path(__file__).resolve().parent.parent

# The dashboard half resolves the runtime by this fixed name; registering it
# first guarantees the route reads the same runtime the hooks write through.
RUNTIME_MODULE = "hermes_token_hud_runtime"
spec = importlib.util.spec_from_file_location(RUNTIME_MODULE, here / "runtime.py")
rt = importlib.util.module_from_spec(spec)
sys.modules[RUNTIME_MODULE] = rt
spec.loader.exec_module(rt)

api_spec = importlib.util.spec_from_file_location("token_hud_plugin_api", here / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(api_spec)
sys.modules["token_hud_plugin_api"] = api
api_spec.loader.exec_module(api)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

scratch = Path(tempfile.mkdtemp(prefix="token-hud-api-"))
rt._data_dir = lambda: scratch  # test isolation: never touch a real profile
rt._compression_config = lambda: {}  # never read the real config.yaml

app = FastAPI()
app.include_router(api.router, prefix="/api/plugins/token-hud")
client = TestClient(app)

BASE = "/api/plugins/token-hud/snapshot"

errors = []


def check(name, cond, detail=""):
    if not cond:
        errors.append(f"{name}: {detail}")


def get(session_id):
    return client.get(BASE, params={"session_id": session_id})


# --- a completed hook is visible over HTTP on the very next request ----------
rt.on_post_api(
    session_id="sess-a",
    usage={"input_tokens": 1000, "output_tokens": 500, "cache_read_tokens": 9000},
    api_duration=10.0, started_at=100.0, first_chunk_at=101.5,
    model="gpt-x", provider="prov", context_length=200000,
)
res = get("sess-a")
body = res.json() if res.status_code == 200 else {}
snap = body.get("snapshot") or {}
check("hook_write_served", res.status_code == 200 and body.get("ok") is True, f"{res.status_code} {res.text[:200]}")
check("served_session_identity", snap.get("session_id") == "sess-a", f"got {snap.get('session_id')!r}")
check("served_counters", snap.get("input_tokens") == 1000 and snap.get("cache_read_tokens") == 9000,
      f"input={snap.get('input_tokens')} cache_read={snap.get('cache_read_tokens')}")
check("served_context_max", snap.get("context_max") == 200000, f"got {snap.get('context_max')!r}")

# A later completed call lands in the file the HTTP reader serves (no stale copy).
rt.on_post_api(
    session_id="sess-a",
    usage={"input_tokens": 500, "output_tokens": 100},
    api_duration=5.0, started_at=110.0, first_chunk_at=111.0,
    model="gpt-x", provider="prov", context_length=200000,
)
snap = get("sess-a").json().get("snapshot") or {}
check("fresh_write_served", snap.get("input_tokens") == 1500 and snap.get("llm_calls") == 2,
      f"input={snap.get('input_tokens')} calls={snap.get('llm_calls')}")

# --- a forked session ID starts at zero, the parent keeps its own counters ---
rt.on_post_api(
    session_id="sess-fork",
    usage={"input_tokens": 7, "output_tokens": 3},
    api_duration=1.0, started_at=200.0, first_chunk_at=200.5,
    model="gpt-x", provider="prov", context_length=128000,
)
fork = get("sess-fork").json().get("snapshot") or {}
check("fork_own_counts_only",
      fork.get("session_id") == "sess-fork" and fork.get("llm_calls") == 1
      and fork.get("input_tokens") == 7 and fork.get("total_tokens") == 10,
      f"calls={fork.get('llm_calls')} input={fork.get('input_tokens')} total={fork.get('total_tokens')}")
check("fork_own_context_max", fork.get("context_max") == 128000, f"got {fork.get('context_max')!r}")
parent = get("sess-a").json().get("snapshot") or {}
check("parent_unchanged_by_fork", parent.get("input_tokens") == 1500 and parent.get("llm_calls") == 2,
      f"input={parent.get('input_tokens')} calls={parent.get('llm_calls')}")

# --- legacy v1 archive (no context_max) stays readable ----------------------
legacy = {
    "v": 1, "session_id": "sess-legacy", "mod_count": 4,
    "model": "old-model", "provider": "old-prov",
    "llm_calls": 2, "api_errors": 0, "input_tokens": 300, "output_tokens": 120,
    "cache_read_tokens": 700, "cache_write_tokens": 0, "reasoning_tokens": 0,
    "total_api_ms": 4000.0, "total_output_tokens": 120,
    "core_window": [[120, 2.0]], "ttft_ms": [400.0],
    "calls": [{"tps": 60.0, "ttft": 400.0}],
    "last_call": {"input": 300, "cache_read": 700, "cache_write": 0, "reasoning": 0, "output": 120},
    "first_at": 10.0, "last_at": 20.0,
}
rt._state_path("sess-legacy").write_text(json.dumps(legacy), encoding="utf-8")
res = get("sess-legacy")
snap = (res.json().get("snapshot") if res.status_code == 200 else None) or {}
check("legacy_v1_readable", res.status_code == 200 and snap.get("session_id") == "sess-legacy",
      f"{res.status_code} {res.text[:200]}")
check("legacy_v1_counters_kept", snap.get("input_tokens") == 300 and snap.get("total_tokens") == 1120,
      f"input={snap.get('input_tokens')} total={snap.get('total_tokens')}")
check("legacy_v1_window_unknown", "context_max" in snap and snap.get("context_max") is None,
      f"got {snap.get('context_max')!r}")

# --- missing archive is an empty snapshot, not an error --------------------
res = get("sess-never-existed")
check("missing_archive_empty", res.status_code == 200 and res.json().get("snapshot") is None,
      f"{res.status_code} {res.text[:200]}")

# --- session_id is required: no "most recently active" fallback ------------
for label, url in (("empty", f"{BASE}?session_id="), ("absent", BASE)):
    res = client.get(url)
    check(f"session_id_{label}_rejected", res.status_code == 422, f"{res.status_code} {res.text[:200]}")

# --- unreadable archive reports 503 instead of a clean empty snapshot ------
rt._state_path("sess-broken").write_text("{not json", encoding="utf-8")
res = get("sess-broken")
check("corrupt_archive_503", res.status_code == 503, f"{res.status_code} {res.text[:200]}")

if errors:
    print("FAILURES:")
    for e in errors:
        print(" -", e)
    sys.exit(1)
print("snapshot HTTP checks passed")
