"""Token HUD — backend routes, mounted at /api/plugins/token-hud/.

The HUD loads the saved snapshot for its focused session. Events only tell
the UI when it can refresh sooner than the polling fallback.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query

router = APIRouter()

RUNTIME_MODULE = "hermes_token_hud_runtime"


def _runtime():
    if RUNTIME_MODULE in sys.modules:
        return sys.modules[RUNTIME_MODULE]
    path = Path(__file__).resolve().parent.parent / "runtime.py"
    spec = importlib.util.spec_from_file_location(RUNTIME_MODULE, path)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise HTTPException(status_code=500, detail="token-hud runtime is missing")
    module = importlib.util.module_from_spec(spec)
    sys.modules[RUNTIME_MODULE] = module
    spec.loader.exec_module(module)
    return module


@router.get("/snapshot")
def snapshot(session_id: str = Query(..., min_length=1, description="Stored session ID")) -> Dict[str, Any]:
    rt = _runtime()
    try:
        saved = rt.persisted_snapshot(session_id)
    except (OSError, ValueError, RecursionError) as exc:
        raise HTTPException(status_code=503, detail="Token HUD archive unavailable") from exc
    return {"ok": True, "snapshot": saved, "status": rt.status()}


@router.post("/reset")
def reset(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    rt = _runtime()
    session_id = str((payload or {}).get("session_id") or "")
    result = rt.reset(session_id)
    return {"ok": True, **result, "snapshot": rt.focused_snapshot(session_id)}


@router.get("/status")
def status() -> Dict[str, Any]:
    return {"ok": True, **(_runtime().status())}
