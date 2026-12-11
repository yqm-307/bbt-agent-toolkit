"""Pure aggregation layer for Token HUD.

Events in, snapshot dict out. No filesystem, network, clock, or Hermes
imports — unit-testable without an engine. Adapted from hermes-perf-hud (MIT),
with per-call history added for the sparkline and the panel metrics cut down
to the token-hud spec.

Metric contract
---------------
``tps_core``
    ``sum(output_tokens) / sum(gen_duration)`` over the last 10 measurable
    calls, where ``gen_duration = api_duration - ttft`` — generation time
    only, the time to first token excluded. TTFT is its own displayed metric,
    so folding it into TPS double-counts it and drags the reading down exactly
    on the cache-miss calls where the prompt dominates the wait; this matches
    the generation-only direction oh-my-pi is converging on. A call whose
    measured generation time falls below ``GEN_MIN_SECONDS`` (a fully buffered
    or degenerate response) contributes tokens to the totals but no TPS
    sample — a fabricated floor would be worse than a missing one. Calls with
    no TTFT (non-streamed responses) keep their full duration.

``ttft_ms``
    ``(first_chunk_at - started_at)`` per call, milliseconds. Median over the
    session's samples is what the panel shows.

Interrupted/errored calls never contribute tokens or TPS samples (their usage
is absent), matching the "中断不计" rule.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any, Deque, Optional

CORE_WINDOW = 10
CALL_HISTORY = 24
# TTFT samples feed one median; an unbounded list would grow for the lifetime
# of the gateway and get fully sorted on every snapshot. 256 newest samples
# are plenty for a stable median and keep the sort cost constant.
TTFT_SAMPLES = 256
# Generation-time floor for a TPS sample: below this the measurement is noise
# (a fully buffered response, clock slack) and a per-second rate derived from
# it would be fiction. Same 100ms evidence floor oh-my-pi uses.
GEN_MIN_SECONDS = 0.1


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _int(value: Any) -> int:
    return int(_num(value))


def _ratio(numerator: float, denominator: float) -> Optional[float]:
    return numerator / denominator if denominator > 0 else None


def _round(value: Optional[float], digits: int = 1) -> Optional[float]:
    return None if value is None else round(value, digits)


def _percentile(values: Any, q: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


class SessionAggregate:
    """Performance counters for one session. Not thread-safe; the hook layer
    owns the lock."""

    def __init__(self, session_id: str = "") -> None:
        self.session_id = session_id
        # Mutation stamp: increments on every state change and NEVER resets —
        # the persistence layer uses it to prove "the state I wrote is the
        # state that was evicted", and a stamp that could coincide across a
        # reset would defeat that proof.
        self.mod_count = 0
        self._core_window: Deque[tuple[float, float]] = deque(maxlen=CORE_WINDOW)
        # Per-call sparkline history: {"tps", "ttft"} per completed call.
        self._calls: Deque[dict[str, Any]] = deque(maxlen=CALL_HISTORY)
        self.llm_calls = 0
        self.api_errors = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_write_tokens = 0
        self.reasoning_tokens = 0
        self.total_api_ms = 0.0
        self.total_output_tokens = 0
        self.ttft_ms: Deque[float] = deque(maxlen=TTFT_SAMPLES)
        self.model = ""
        self.provider = ""
        self.first_at: Optional[float] = None
        self.last_at: Optional[float] = None
        # Last completed call's usage buckets, not the live context window.
        self.last_call: Optional[dict[str, Any]] = None
        self.context_max: Optional[int] = None

    # ---------------------------------------------------------------- events

    def note_model(self, model: str = "", provider: str = "") -> None:
        if model and model != self.model:
            self.model = model
            self.mod_count += 1
        if provider and provider != self.provider:
            self.provider = provider
            self.mod_count += 1

    def on_api_success(
        self,
        *,
        usage: Optional[dict[str, Any]] = None,
        api_duration: float = 0.0,
        started_at: Optional[float] = None,
        ended_at: Optional[float] = None,
        first_chunk_at: Optional[float] = None,
        model: str = "",
        provider: str = "",
        response_model: str = "",
        context_length: Optional[int] = None,
    ) -> None:
        usage = usage if isinstance(usage, dict) else {}
        duration = max(0.0, _num(api_duration))
        # Same presence rule on the output side: a zero-token completion is a
        # real measurement, not a missing field.
        if "output_tokens" in usage:
            out_tokens = _int(usage.get("output_tokens"))
        else:
            out_tokens = _int(usage.get("completion_tokens"))
        cr_tokens = _int(usage.get("cache_read_tokens"))
        cw_tokens = _int(usage.get("cache_write_tokens"))
        rsn_tokens = _int(usage.get("reasoning_tokens"))
        # Field-presence, not truthiness: a fully cache-hit call reports
        # input_tokens=0, and an `or` fallback to prompt_tokens would resurrect
        # the cached volume as fresh input. When only prompt_tokens exists
        # (bare providers), subtract the known cache slices so the three
        # prompt buckets stay disjoint.
        if "input_tokens" in usage:
            in_tokens = _int(usage.get("input_tokens"))
        elif "prompt_tokens" in usage:
            in_tokens = max(0, _int(usage.get("prompt_tokens")) - cr_tokens - cw_tokens)
        else:
            in_tokens = 0

        self.llm_calls += 1
        self.output_tokens += out_tokens
        self.input_tokens += in_tokens
        self.cache_read_tokens += cr_tokens
        self.cache_write_tokens += cw_tokens
        self.reasoning_tokens += rsn_tokens
        self.total_api_ms += duration * 1000.0
        self.total_output_tokens += out_tokens

        # Hermes CanonicalUsage: input_tokens is the FRESH (uncached) prompt —
        # cache_read/cache_write are disjoint slices of the same prompt. The
        # sum of those slices plus output is the call's total consumption.
        if usage:
            self.last_call = {
                "input": in_tokens,
                "cache_read": cr_tokens,
                "cache_write": cw_tokens,
                "reasoning": rsn_tokens,
                "output": out_tokens,
            }
            self.context_max = context_length if type(context_length) is int and context_length > 0 else None

        ttft = None
        ttft_s = 0.0
        if first_chunk_at is not None and started_at is not None:
            ttft_val = (float(first_chunk_at) - float(started_at)) * 1000.0
            if ttft_val > 0:
                self.ttft_ms.append(ttft_val)
                ttft = round(ttft_val)
                ttft_s = ttft_val / 1000.0

        # Generation time only: the TTFT wait is its own metric. Below the
        # evidence floor the call contributes no TPS sample at all.
        gen_duration = max(0.0, duration - ttft_s)
        per_call_tps = None
        if gen_duration >= GEN_MIN_SECONDS:
            self._core_window.append((out_tokens, gen_duration))
            per_call_tps = _round(_ratio(out_tokens, gen_duration), 1)

        self._calls.append({
            "tps": per_call_tps,
            "ttft": ttft,
        })

        self._touch()
        self.note_model(response_model or model, provider)

    def on_api_error(
        self,
        *,
        api_duration: float = 0.0,
        model: str = "",
        provider: str = "",
        **_: Any,
    ) -> None:
        """Failed attempt: counts as a call, never as tokens or TPS samples."""
        self.llm_calls += 1
        self.api_errors += 1
        self.total_api_ms += max(0.0, _num(api_duration)) * 1000.0
        self._touch()
        self.note_model(model, provider)

    def on_turn(self) -> None:
        self._touch()

    def touch(self) -> None:
        self._touch()

    def _touch(self) -> None:
        now = time.time()
        self.first_at = now if self.first_at is None else min(self.first_at, now)
        self.last_at = now if self.last_at is None else max(self.last_at, now)
        self.mod_count += 1

    # ------------------------------------------------------ persistence shape

    def state_dict(self) -> dict[str, Any]:
        """Serializable counter state — everything needed to resume after a
        gateway restart or plugin reload. Counts only: never any payload."""
        return {
            "session_id": self.session_id,
            "mod_count": self.mod_count,
            "model": self.model,
            "provider": self.provider,
            "llm_calls": self.llm_calls,
            "api_errors": self.api_errors,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_api_ms": self.total_api_ms,
            "total_output_tokens": self.total_output_tokens,
            "core_window": [[t, d] for t, d in self._core_window],
            "ttft_ms": list(self.ttft_ms),
            "calls": list(self._calls),
            "last_call": self.last_call,
            "context_max": self.context_max,
            "first_at": self.first_at,
            "last_at": self.last_at,
        }

    @classmethod
    def from_state_dict(cls, data: dict[str, Any]) -> "SessionAggregate":
        agg = cls(str(data.get("session_id") or ""))
        agg.model = str(data.get("model") or "")
        agg.provider = str(data.get("provider") or "")
        agg.llm_calls = _int(data.get("llm_calls"))
        agg.api_errors = _int(data.get("api_errors"))
        agg.input_tokens = _int(data.get("input_tokens"))
        agg.output_tokens = _int(data.get("output_tokens"))
        agg.cache_read_tokens = _int(data.get("cache_read_tokens"))
        agg.cache_write_tokens = _int(data.get("cache_write_tokens"))
        agg.reasoning_tokens = _int(data.get("reasoning_tokens"))
        agg.total_api_ms = _num(data.get("total_api_ms"))
        agg.total_output_tokens = _int(data.get("total_output_tokens"))
        for pair in data.get("core_window") or []:
            try:
                tokens, duration = pair
                agg._core_window.append((_num(tokens), _num(duration)))
            except (TypeError, ValueError):
                continue
        for sample in data.get("ttft_ms") or []:
            agg.ttft_ms.append(_num(sample))
        for call in data.get("calls") or []:
            if isinstance(call, dict):
                # Key-whitelisted: stray fields in the archive never enter the
                # object, so they can never be written back out either.
                clean: dict[str, Any] = {}
                for key in ("tps", "ttft"):
                    value = call.get(key)
                    if isinstance(value, (int, float)) and not isinstance(value, bool) or value is None:
                        clean[key] = value
                agg._calls.append(clean)
        last_call = data.get("last_call")
        if isinstance(last_call, dict):
            clean_call = {
                key: _num(last_call.get(key))
                for key in ("input", "cache_read", "cache_write", "reasoning", "output")
                if isinstance(last_call.get(key), (int, float)) and not isinstance(last_call.get(key), bool)
            }
            agg.last_call = clean_call or None
        else:
            agg.last_call = None
        agg.context_max = data.get("context_max")  # optional in earlier v1 archives
        agg.first_at = data.get("first_at") if isinstance(data.get("first_at"), (int, float)) else None
        agg.last_at = data.get("last_at") if isinstance(data.get("last_at"), (int, float)) else None
        # Direct assignment, never through _int's float detour: beyond 2**53
        # the round-trip would silently corrupt the generation stamp.
        mod_count = data.get("mod_count")
        if isinstance(mod_count, int) and not isinstance(mod_count, bool):
            agg.mod_count = mod_count
        return agg

    # -------------------------------------------------------------- snapshot

    def tps_core(self) -> Optional[float]:
        if not self._core_window:
            return None
        tokens = sum(tokens for tokens, _ in self._core_window)
        seconds = sum(duration for _, duration in self._core_window)
        return _ratio(tokens, seconds)

    def cache_hit_pct(self) -> Optional[float]:
        read = self.cache_read_tokens
        fresh = self.input_tokens
        total = read + fresh
        if total <= 0:
            return None
        return 100.0 * read / total

    def total_tokens(self) -> int:
        # CanonicalUsage.total_tokens = prompt + output; reasoning is a slice
        # OF output (the host never counts it again), so it must not be added
        # here. It stays visible as its own cumulative counter in the snapshot.
        return (self.input_tokens + self.output_tokens + self.cache_read_tokens
                + self.cache_write_tokens)

    def snapshot(self) -> dict[str, Any]:
        duration_ms = None
        if self.first_at is not None and self.last_at is not None:
            duration_ms = max(0.0, (self.last_at - self.first_at) * 1000.0)
        return {
            "session_id": self.session_id,
            "mod_count": self.mod_count,
            "model": self.model,
            "provider": self.provider,
            "tps_core": _round(self.tps_core(), 1),
            "llm_calls": self.llm_calls,
            "api_errors": self.api_errors,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens(),
            "cache_hit_pct": _round(self.cache_hit_pct(), 1),
            "ttft_ms": _round(_percentile(self.ttft_ms, 0.5), 0),
            "ttft_samples": len(self.ttft_ms),
            "last_call": self.last_call,
            "context_max": self.context_max,
            "calls": list(self._calls),
            "duration_ms": _round(duration_ms, 0),
            "last_at": self.last_at,
        }
