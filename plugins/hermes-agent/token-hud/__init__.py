"""Token HUD — live TPS/TTFT/token stats for the Hermes composer bar.

Backend half. Observes public observer hooks only: read-only, fail-open, and
never stores prompts, responses or tool payloads — counters, timings and token
counts only. Design adapted from hermes-perf-hud (MIT, g3org3yo), extended
with per-call TPS/TTFT history for the sparkline.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any, Callable

PLUGIN_ID = "token-hud"
RUNTIME_MODULE = "hermes_token_hud_runtime"

logger = logging.getLogger(__name__)


def _runtime():
    """Load ``runtime.py`` once, shared with the dashboard API half."""
    if RUNTIME_MODULE in sys.modules:
        return sys.modules[RUNTIME_MODULE]
    path = Path(__file__).resolve().parent / "runtime.py"
    spec = importlib.util.spec_from_file_location(RUNTIME_MODULE, path)
    if spec is None or spec.loader is None:  # pragma: no cover - broken install
        raise ImportError("token-hud: runtime.py is missing")
    module = importlib.util.module_from_spec(spec)
    sys.modules[RUNTIME_MODULE] = module
    spec.loader.exec_module(module)
    return module


def _guard(name: str, fn: Callable[..., Any]) -> Callable[..., None]:
    """Never raise into the host: a telemetry bug must not break a turn."""

    def handler(**event: Any) -> None:
        try:
            fn(**event)
        except Exception:  # pragma: no cover - defensive, logged not raised
            logger.debug("token-hud: %s handler failed", name, exc_info=True)

    handler.__name__ = f"token_hud_{name}"
    return handler


def register(ctx) -> None:
    rt = _runtime()
    rt.configure(ctx)

    hooks: dict[str, Callable[..., Any]] = {
        "pre_api_request": rt.on_pre_api,
        "post_api_request": rt.on_post_api,
        "api_request_error": rt.on_api_error,
        "post_llm_call": rt.on_post_turn,
        "on_session_start": lambda **e: rt.on_session_boundary(True, **e),
        "on_session_end": lambda **e: rt.on_session_boundary(False, **e),
        "on_session_finalize": lambda **e: rt.on_session_boundary(False, **e),
        "on_session_delete": rt.on_session_delete,
    }
    for name, fn in hooks.items():
        ctx.register_hook(name, _guard(name, fn))
