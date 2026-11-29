"""Read-only pipeline routes, mounted and authenticated by Hermes."""

from pathlib import Path
import runpy
import sqlite3

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool


# Hermes loads dashboard entry points as standalone modules, not subpackages.
try:
    runtime = runpy.run_path(str(Path(__file__).resolve().parents[1] / "__init__.py"))["load_runtime"]()
except (ImportError, OSError, ValueError):
    runtime = None

router = APIRouter()


def read_runtime(method, *args, **kwargs):
    if runtime is None:
        raise HTTPException(503, "Pipeline runtime unavailable; check BBT_PIPELINE_HOME and PyYAML")
    try:
        return getattr(runtime, method)(*args, **kwargs)
    except runtime.RunNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Pipeline storage unavailable; check database access and schema") from exc


def parse_integer(value, field):
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, f"{field} must be an integer") from exc


@router.get("/runs")
async def runs(pipeline: str = "", status: str = ""):
    return await run_in_threadpool(read_runtime, "list_runs", pipeline=pipeline or None, status=status or None)


@router.get("/runs/{pipeline}/{run_id}")
async def detail(pipeline: str, run_id: str, until: str | None = None):
    cursor = parse_integer(until, "until") if until is not None else None
    return await run_in_threadpool(read_runtime, "get_detail", pipeline, run_id, until=cursor)


@router.get("/runs/{pipeline}/{run_id}/events")
async def events(pipeline: str, run_id: str, after: str = "0", limit: str = "200"):
    cursor = parse_integer(after, "after")
    page_size = parse_integer(limit, "limit")
    return await run_in_threadpool(read_runtime, "get_events", pipeline, run_id, after=cursor, limit=page_size)


@router.get("/pipelines")
async def pipelines():
    return await run_in_threadpool(read_runtime, "list_pipelines")
