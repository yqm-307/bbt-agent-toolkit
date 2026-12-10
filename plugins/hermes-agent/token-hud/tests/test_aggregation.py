"""Unit check of token-hud aggregation logic with synthetic events.

Run from the plugin directory:  python3 tests/test_aggregation.py
"""
import importlib.util
import sys
from pathlib import Path

here = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(here))

spec = importlib.util.spec_from_file_location("agg", here / "aggregation.py")
agg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agg)

S = agg.SessionAggregate("test-session")

# 5 successful calls with varying perf
samples = [
    # (out_tokens, duration_s, ttft_offset_s, input, cache_read, cache_write, reasoning)
    (2000, 20.0, 1.5, 40000, 90000, 5000, 1000),
    (1500, 18.0, 1.8, 38000, 88000, 3000, 800),
    (800, 30.0, 2.2, 35000, 70000, 4000, 600),
    (300, 25.0, 1.2, 30000, 60000, 2000, 400),
    (2200, 22.0, 1.6, 42000, 95000, 6000, 1200),
]
t = 1700000000.0
for out, dur, ttft_off, inp, cr, cw, rsn in samples:
    S.on_api_success(
        usage={"output_tokens": out, "input_tokens": inp, "cache_read_tokens": cr,
               "cache_write_tokens": cw, "reasoning_tokens": rsn},
        api_duration=dur, started_at=t, first_chunk_at=t + ttft_off,
        model="swe-2.1", provider="custom",
    )
    t += dur + 5

# 1 error — must count as call but no tokens
S.on_api_error(api_duration=3.0, model="swe-2.1", provider="custom")

snap = S.snapshot()

errors = []
def check(name, cond, detail=""):
    if not cond:
        errors.append(f"{name}: {detail}")

# TPS window: generation time only — Σout/Σ(dur−ttft) = 6800/106.7 = 63.73
check("tps_core", abs(snap["tps_core"] - 63.7) < 0.15, f"got {snap['tps_core']}")
# llm_calls includes the error
check("llm_calls", snap["llm_calls"] == 6, f"got {snap['llm_calls']}")
check("api_errors", snap["api_errors"] == 1, f"got {snap['api_errors']}")
# tokens exclude the error call
check("output_tokens", snap["output_tokens"] == 6800, f"got {snap['output_tokens']}")
check("input_tokens", snap["input_tokens"] == 185000, f"got {snap['input_tokens']}")
# hit rate: 403000/(403000+185000) = 68.54
check("cache_hit_pct", abs(snap["cache_hit_pct"] - 68.5) < 0.2, f"got {snap['cache_hit_pct']}")
# ttft median of [1500,1800,2200,1200,1600] = 1600
check("ttft_ms", snap["ttft_ms"] == 1600, f"got {snap['ttft_ms']}")
# per-call history: 5 entries, fast/slow variety — per-call tps is generation-only too
check("calls_len", len(snap["calls"]) == 5, f"got {len(snap['calls'])}")
check("calls_tps", abs(snap["calls"][0]["tps"] - 108.1) < 0.1, f"got {snap['calls'][0]}")
check("calls_slow", abs(snap["calls"][3]["tps"] - 12.6) < 0.1, f"got {snap['calls'][3]}")
check("calls_ttft", snap["calls"][0]["ttft"] == 1500, f"got {snap['calls'][0]}")
# total: host arithmetic prompt+output; reasoning is inside output, not added
# again. samples: input 185000 + cache_read 403000 + cache_write 20000 + output 6800
check("total_tokens", snap["total_tokens"] == 614800, f"got {snap['total_tokens']}")
# reasoning still visible as its own cumulative counter
check("reasoning_tokens", snap["reasoning_tokens"] == 4000, f"got {snap['reasoning_tokens']}")

# --- explicit-zero and full-cache-hit shapes (real provider wire values) ---
S2 = agg.SessionAggregate("s2")
# 1) fully cache-hit: fresh input is 0 and BOTH fields are present — an `or`
#    fallback to prompt_tokens would resurrect the cached 100k as fresh input
#    and halve the measured hit rate.
S2.on_api_success(
    usage={"input_tokens": 0, "prompt_tokens": 100000, "output_tokens": 500,
           "cache_read_tokens": 100000, "cache_write_tokens": 0},
    api_duration=5.0, started_at=1.0, first_chunk_at=2.0,
)
s2 = S2.snapshot()
check("zero_input_respected", s2["input_tokens"] == 0, f"got {s2['input_tokens']}")
check("full_hit_100pct", s2["cache_hit_pct"] == 100.0, f"got {s2['cache_hit_pct']}")
check("full_hit_total", s2["total_tokens"] == 100500, f"got {s2['total_tokens']}")
# 2) bare provider: only prompt_tokens, no input_tokens split — subtract cache
S3 = agg.SessionAggregate("s3")
S3.on_api_success(
    usage={"prompt_tokens": 50000, "completion_tokens": 100,
           "cache_read_tokens": 30000, "cache_write_tokens": 5000},
    api_duration=2.0, started_at=1.0, first_chunk_at=1.5,
)
s3 = S3.snapshot()
check("prompt_derived_input", s3["input_tokens"] == 15000, f"got {s3['input_tokens']}")
# 3) zero-token completion is a real measurement, not a missing field — and the
#    regression guard needs a non-zero completion_tokens alongside, or the old
#    `or` implementation would pass this test too.
S4 = agg.SessionAggregate("s4")
S4.on_api_success(usage={"input_tokens": 1000, "output_tokens": 0, "completion_tokens": 999}, api_duration=1.0)
check("zero_output_respected", S4.snapshot()["output_tokens"] == 0, f"got {S4.snapshot()['output_tokens']}")
# ring buffer caps at 24
for i in range(30):
    S.on_api_success(usage={"output_tokens": 100, "input_tokens": 10}, api_duration=1.0,
                     started_at=t, first_chunk_at=t+0.5)
check("ring_cap", len(S.snapshot()["calls"]) == 24, f"got {len(S.snapshot()['calls'])}")
# last_call carries the most recent composition only
lc = S.snapshot()["last_call"]
check("last_call", lc is not None and lc["output"] == 100 and lc["input"] == 10 and lc["cache_read"] == 0,
      f"got {lc}")

# --- generation-time floor and non-streamed shapes ---
# 4) fully buffered output: generation time below the 100ms evidence floor —
#    the call contributes tokens but no TPS sample, in the window or the
#    sparkline.
S5 = agg.SessionAggregate("s5")
S5.on_api_success(
    usage={"input_tokens": 100, "output_tokens": 50},
    api_duration=1.0, started_at=1.0, first_chunk_at=1.97,  # gen = 0.03s
)
s5 = S5.snapshot()
check("floor_no_window_sample", s5["tps_core"] is None, f"got {s5['tps_core']}")
check("floor_sparkline_null", s5["calls"][0]["tps"] is None, f"got {s5['calls'][0]}")
check("floor_tokens_kept", s5["output_tokens"] == 50, f"got {s5['output_tokens']}")
# 5) non-streamed response: no first_chunk_at, the full duration stands as
#    generation time.
S6 = agg.SessionAggregate("s6")
S6.on_api_success(
    usage={"input_tokens": 100, "output_tokens": 300},
    api_duration=6.0,
)
s6 = S6.snapshot()
check("nonstream_tps", abs(s6["tps_core"] - 50.0) < 0.1, f"got {s6['tps_core']}")
check("nonstream_ttft_none", s6["calls"][0]["ttft"] is None, f"got {s6['calls'][0]}")

if errors:
    print("FAILURES:")
    for e in errors:
        print(" -", e)
    sys.exit(1)
print("all checks passed")
print(f"  tps_core={snap['tps_core']} hit={snap['cache_hit_pct']}% ttft_med={snap['ttft_ms']}ms total={snap['total_tokens']:,}")
