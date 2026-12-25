#!/usr/bin/env python3
"""Read-only history query engine for Antigravity and Hermes sessions.

Zero external dependencies (Python 3.10+ stdlib only).
Reads local Antigravity conversation stores and explicitly configured
Hermes profile SQLite databases strictly in read-only mode.
"""

from __future__ import annotations

import collections
import contextlib
import copy
import datetime as dt
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PLUGIN_DIR_NAME = "session-history"
DEFAULT_HIDDEN_HERMES_SOURCES = ("kanban", "subagent", "tool")
DEFAULT_DEMOTED_HERMES_SOURCES = ("cron",)

DEFAULT_CONFIG: Dict[str, Any] = {
    "agy": {
        "enabled": True,
        "app_data_dir": "~/.gemini/antigravity",
        "exclude_subagents_by_default": True,
        "include_archived_by_default": False,
    },
    "hermes": {
        "root_dir": "~/.hermes",
        "profiles": [],
        "hidden_sources": list(DEFAULT_HIDDEN_HERMES_SOURCES),
        "include_archived_by_default": False,
    },
}

_RELATIVE_TIME_RE = re.compile(r"^(\d+)\s*([mhdw])$", re.IGNORECASE)
_RELATIVE_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_FRAC_SECONDS_RE = re.compile(r"(\.\d{6})\d+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_PBTXT_ARCHIVED_RE = re.compile(r"\barchived:\s*(true|false)\b")
_PBTXT_TITLE_RE = re.compile(r'\btitle:\s*"((?:\\.|[^"\\])*)"')
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+")
_QUOTED_OR_WORD_RE = re.compile(r'"([^"]+)"|(\S+)')

MAX_LIST_LIMIT = 100
MAX_SEARCH_LIMIT = 50
MAX_READ_LIMIT = 60
MAX_WINDOW = 30
MAX_CHARS_PER_MESSAGE = 8000
MIN_CHARS_PER_MESSAGE = 100
DEFAULT_CHARS_PER_MESSAGE = 1500
MAX_TOOL_CALLS_PER_MESSAGE = 10
HERMES_FALLBACK_SESSION_CAP = 200
HERMES_FALLBACK_MSG_SCAN_CAP = 50000
AGY_UNINDEXED_TRANSCRIPT_SCAN_CAP = 100
SQLITE_BUSY_TIMEOUT_MS = 3000


def resolve_config_path(override: Optional[str] = None) -> Path:
    """Resolve the machine-local config.json path without side-effect writes."""
    if override:
        return Path(override).expanduser()
    env_cfg = os.environ.get("SESSION_HISTORY_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser()
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data).expanduser() / "config.json"

    agy_plugin_data = Path("~/.gemini/antigravity/plugin_data").expanduser()
    agy_cfg = agy_plugin_data / PLUGIN_DIR_NAME / "config.json"
    if agy_cfg.is_file() or agy_plugin_data.is_dir():
        return agy_cfg
    return Path("~/.gemini/plugin-data").expanduser() / PLUGIN_DIR_NAME / "config.json"


def _strict_bool(value: Any, default: bool, *, field: str, warnings: List[Dict[str, str]], fail_closed: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    warnings.append({"source": "config", "reason": f"Invalid boolean for {field}: expected true/false, got {type(value).__name__}"})
    return False if fail_closed else default


def _safe_expanduser(raw: str) -> Path:
    path = Path(raw).expanduser()
    # Path.expanduser() leaves '~user' untouched if unknown user on some platforms; guard explicitly.
    if raw.startswith("~") and str(path).startswith("~"):
        raise ValueError(f"Unable to expand home directory in path: {raw!r}")
    return path


def load_config(config_path: Optional[Path] = None) -> Tuple[Dict[str, Any], Path, Optional[str], List[Dict[str, str]]]:
    """Load local config with strict type validation.

    Returns (config, path, fatal_error, field_warnings).
    When the file exists but cannot be read/parsed or has invalid root type,
    fatal_error is non-None and config fails closed on sensitive fields.
    """
    path = config_path or resolve_config_path()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    warnings: List[Dict[str, str]] = []
    if not path.exists() and not path.is_symlink():
        return cfg, path, None, warnings
    try:
        raw_text = path.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        cfg["agy"]["enabled"] = False
        cfg["hermes"]["profiles"] = []
        return cfg, path, f"Failed to read/parse config {path}: {exc}", warnings
    if not isinstance(raw, dict):
        cfg["agy"]["enabled"] = False
        cfg["hermes"]["profiles"] = []
        return cfg, path, f"Invalid config {path}: root must be a JSON object", warnings

    # Validate 'agy' section
    if "agy" in raw:
        raw_agy = raw["agy"]
        if not isinstance(raw_agy, dict):
            warnings.append({"source": "config", "reason": "Invalid config: 'agy' must be an object; disabling agy"})
            cfg["agy"]["enabled"] = False
        else:
            if "enabled" in raw_agy:
                cfg["agy"]["enabled"] = _strict_bool(
                    raw_agy["enabled"], False, field="agy.enabled", warnings=warnings, fail_closed=True
                )
            if "app_data_dir" in raw_agy:
                if isinstance(raw_agy["app_data_dir"], str) and raw_agy["app_data_dir"].strip():
                    cfg["agy"]["app_data_dir"] = raw_agy["app_data_dir"].strip()
                else:
                    warnings.append({"source": "config", "reason": "Invalid config: agy.app_data_dir must be a non-empty string"})
            if "exclude_subagents_by_default" in raw_agy:
                cfg["agy"]["exclude_subagents_by_default"] = _strict_bool(
                    raw_agy["exclude_subagents_by_default"], True,
                    field="agy.exclude_subagents_by_default", warnings=warnings,
                )
            if "include_archived_by_default" in raw_agy:
                cfg["agy"]["include_archived_by_default"] = _strict_bool(
                    raw_agy["include_archived_by_default"], False,
                    field="agy.include_archived_by_default", warnings=warnings, fail_closed=True,
                )

    # Validate 'hermes' section
    if "hermes" in raw:
        raw_h = raw["hermes"]
        if not isinstance(raw_h, dict):
            warnings.append({"source": "config", "reason": "Invalid config: 'hermes' must be an object; skipping Hermes profiles"})
            cfg["hermes"]["profiles"] = []
        else:
            if "root_dir" in raw_h:
                if isinstance(raw_h["root_dir"], str) and raw_h["root_dir"].strip():
                    cfg["hermes"]["root_dir"] = raw_h["root_dir"].strip()
                else:
                    warnings.append({"source": "config", "reason": "Invalid config: hermes.root_dir must be a non-empty string"})
            if "profiles" in raw_h:
                cfg["hermes"]["profiles"] = copy.deepcopy(raw_h["profiles"])
            if "hidden_sources" in raw_h:
                hs = raw_h["hidden_sources"]
                if isinstance(hs, list) and all(isinstance(x, str) for x in hs):
                    cfg["hermes"]["hidden_sources"] = list(hs)
                else:
                    warnings.append({
                        "source": "config",
                        "reason": "Invalid config: hermes.hidden_sources must be a list of strings; using default",
                    })
            if "include_archived_by_default" in raw_h:
                cfg["hermes"]["include_archived_by_default"] = _strict_bool(
                    raw_h["include_archived_by_default"], False,
                    field="hermes.include_archived_by_default", warnings=warnings, fail_closed=True,
                )

    return cfg, path, None, warnings


def save_config(config: Dict[str, Any], config_path: Optional[Path] = None) -> Path:
    """Atomically and safely write local config.json (used only by explicit CLI config commands)."""
    path = config_path or resolve_config_path()
    if path.is_symlink():
        raise OSError(f"Refusing to write config through symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    orig_mode: Optional[int] = None
    if path.exists():
        orig_mode = stat.S_IMODE(path.stat().st_mode)
    payload = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    tmp_name: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_name = tf.name
            os.chmod(tmp_name, orig_mode if orig_mode is not None else 0o600)
            tf.write(payload)
            tf.flush()
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
    return path


def resolve_agy_app_data_dir(config: Dict[str, Any]) -> Tuple[Optional[Path], Optional[str]]:
    agy_cfg = config.get("agy") if isinstance(config.get("agy"), dict) else {}
    raw = str(agy_cfg.get("app_data_dir") or "").strip()
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_dir and (not raw or raw == DEFAULT_CONFIG["agy"]["app_data_dir"]):
        raw = env_dir
    if not raw:
        raw = DEFAULT_CONFIG["agy"]["app_data_dir"]
    try:
        return _safe_expanduser(raw), None
    except ValueError as exc:
        return None, str(exc)


def resolve_hermes_profiles(config: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """Normalize configured Hermes profiles into explicit descriptors + warnings."""
    hermes_cfg = config.get("hermes") if isinstance(config.get("hermes"), dict) else {}
    root_raw = str(hermes_cfg.get("root_dir") or DEFAULT_CONFIG["hermes"]["root_dir"]).strip()
    warnings: List[Dict[str, str]] = []
    try:
        root_dir = _safe_expanduser(root_raw)
    except ValueError as exc:
        warnings.append({"source": "hermes", "reason": str(exc)})
        return [], warnings

    raw_profiles = hermes_cfg.get("profiles")
    if raw_profiles is None:
        return [], warnings
    if not isinstance(raw_profiles, list):
        warnings.append({"source": "hermes", "reason": "Invalid config: hermes.profiles must be a list"})
        return [], warnings

    seen: set[str] = set()
    profiles: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_profiles):
        if isinstance(item, str):
            name = item.strip()
            if not _PROFILE_NAME_RE.match(name):
                warnings.append({
                    "source": f"hermes:{name or idx}",
                    "reason": f"Skipped invalid profile name {item!r}",
                })
                continue
            enabled = True
            candidate_home = root_dir / "profiles" / name
            if name == "default" and not (candidate_home / "state.db").is_file() and (root_dir / "state.db").is_file():
                home = root_dir
            else:
                home = candidate_home
            db_path = home / "state.db"
        elif isinstance(item, dict):
            raw_name = item.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) else ""
            if not _PROFILE_NAME_RE.match(name):
                warnings.append({
                    "source": f"hermes:{name or idx}",
                    "reason": f"Skipped invalid profile name {raw_name!r}",
                })
                continue
            if "enabled" in item:
                enabled = _strict_bool(
                    item["enabled"], False, field=f"hermes.profiles[{name}].enabled",
                    warnings=warnings, fail_closed=True,
                )
            else:
                enabled = True
            home_raw = item.get("home")
            db_raw = item.get("db_path")
            try:
                if isinstance(home_raw, str) and home_raw.strip():
                    home = _safe_expanduser(home_raw.strip())
                elif home_raw is not None:
                    raise ValueError(f"home must be a string for profile '{name}'")
                else:
                    candidate_home = root_dir / "profiles" / name
                    if name == "default" and not (candidate_home / "state.db").is_file() and (root_dir / "state.db").is_file():
                        home = root_dir
                    else:
                        home = candidate_home
                if isinstance(db_raw, str) and db_raw.strip():
                    db_path = _safe_expanduser(db_raw.strip())
                elif db_raw is not None:
                    raise ValueError(f"db_path must be a string for profile '{name}'")
                else:
                    db_path = home / "state.db"
            except ValueError as exc:
                warnings.append({"source": f"hermes:{name}", "reason": str(exc)})
                continue
        else:
            warnings.append({
                "source": f"hermes:#{idx}",
                "reason": "Skipped profile entry: expected string or object",
            })
            continue

        if name in seen:
            warnings.append({"source": f"hermes:{name}", "reason": "Duplicate profile name ignored"})
            continue
        seen.add(name)
        profiles.append({
            "name": name,
            "source_id": f"hermes:{name}",
            "home": home,
            "db_path": db_path,
            "enabled": enabled,
        })
    return profiles, warnings


def parse_time_bound(value: Any, *, is_end: bool = False, now: Optional[float] = None) -> Optional[float]:
    """Parse relative ('7d', '24h', '2w', '30m'), ISO date/datetime, or Unix epoch.

    Raises ValueError on non-empty unparseable values, booleans, NaN, or infinity.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid time bound: boolean {value!r} is not a timestamp")
    if isinstance(value, (int, float)):
        val = float(value)
        if not math.isfinite(val):
            raise ValueError(f"Invalid time bound: non-finite number {value!r}")
        return val
    if not isinstance(value, str):
        raise ValueError(f"Invalid time bound type: {type(value).__name__}")
    text = value.strip()
    if not text:
        return None
    m_rel = _RELATIVE_TIME_RE.match(text)
    if m_rel:
        amount = int(m_rel.group(1))
        unit = m_rel.group(2).lower()
        base_now = time.time() if now is None else now
        return base_now - amount * _RELATIVE_UNIT_SECONDS[unit]
    m_date = _DATE_ONLY_RE.match(text)
    if m_date:
        year, month, day = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
        try:
            if is_end:
                parsed = dt.datetime(year, month, day, 23, 59, 59, 999999, tzinfo=dt.timezone.utc)
            else:
                parsed = dt.datetime(year, month, day, 0, 0, 0, tzinfo=dt.timezone.utc)
        except ValueError as exc:
            raise ValueError(f"Invalid calendar date {text!r}: {exc}") from exc
        return parsed.timestamp()
    ts = parse_timestamp(text)
    if ts is None:
        raise ValueError(
            f"Invalid time bound {text!r}: expected relative ('24h', '7d', '2w'), ISO date/datetime, or Unix timestamp"
        )
    return ts


def parse_time_range(
    since: Any,
    until: Any,
    *,
    now: Optional[float] = None,
) -> Tuple[Optional[float], Optional[float]]:
    since_ts = parse_time_bound(since, is_end=False, now=now)
    until_ts = parse_time_bound(until, is_end=True, now=now)
    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        raise ValueError(f"Invalid time range: since ({since!r}) is after until ({until!r})")
    return since_ts, until_ts


def parse_timestamp(value: Any) -> Optional[float]:
    """Parse Unix epoch or ISO-8601 / Go nanosecond timestamp strings to UTC epoch float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if math.isfinite(val) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if math.isfinite(val) else None
    except ValueError:
        pass
    norm = text.replace(" ", "T")
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    norm = _FRAC_SECONDS_RE.sub(r"\1", norm)
    try:
        parsed = dt.datetime.fromisoformat(norm)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def format_iso_utc(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    try:
        return dt.datetime.fromtimestamp(float(epoch), tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def truncate_text(text: Optional[str], max_chars: int) -> str:
    """Truncate text so the returned string (including truncation notice) never exceeds max_chars."""
    if not text:
        return ""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    suffix = f"...(truncated, total {len(text)} chars)"
    if max_chars <= len(suffix) + 4:
        return text[:max_chars]
    keep = max_chars - len(suffix)
    return text[:keep] + suffix


def _like_pattern(needle: str) -> str:
    """Build a literal SQLite LIKE pattern paired with ESCAPE '\\'."""
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FileNotFoundError(f"Database file not found: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
    conn.execute("PRAGMA query_only = ON;")
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};")
    conn.execute("PRAGMA temp_store = MEMORY;")
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r[1]) for r in rows}


def _col(cols: set[str], name: str, *, prefix: str = "", fallback: str = "NULL") -> str:
    return f"{prefix}{name}" if name in cols else fallback


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_single_path_segment(session_id: str) -> Optional[str]:
    """Validate that session_id is a single safe directory name (no traversal/separators)."""
    sid = (session_id or "").strip()
    if not sid:
        return "session_id is empty"
    if sid in (".", ".."):
        return f"Invalid AGY session_id {sid!r}: dot path segment is not allowed"
    if "\x00" in sid or "/" in sid or "\\" in sid or ":" in sid:
        return f"Invalid AGY session_id {sid!r}: path separators and drive prefixes are not allowed"
    p = Path(sid)
    if p.is_absolute() or p.name != sid or len(p.parts) != 1:
        return f"Invalid AGY session_id {sid!r}: must be a single path segment"
    return None


def _resolve_agy_transcript_path(
    app_data_dir: Path,
    session_id: str,
    *,
    include_full: bool = False,
) -> Tuple[Optional[Path], bool, Optional[str]]:
    """Safely resolve an AGY transcript path strictly contained inside <app_data_dir>/brain/.

    Returns (transcript_path, used_full, error_or_note).
    Rejects traversal segments and symlinks escaping brain/.
    """
    err = _validate_single_path_segment(session_id)
    if err:
        return None, False, err

    brain_dir = app_data_dir / "brain"
    if not brain_dir.is_dir():
        return None, False, None

    try:
        brain_root = brain_dir.resolve(strict=True)
    except OSError as exc:
        return None, False, f"Cannot resolve AGY brain directory: {exc}"

    conv_dir = brain_dir / session_id
    if not conv_dir.exists() and not conv_dir.is_symlink():
        return None, False, None
    try:
        conv_real = conv_dir.resolve(strict=True)
    except OSError:
        return None, False, f"AGY conversation directory cannot be resolved: {session_id}"
    if conv_real == brain_root or not _is_within_root(conv_real, brain_root):
        return None, False, f"Refusing AGY session outside brain root: {session_id!r}"

    logs_dir = conv_real / ".system_generated" / "logs"
    full_path = logs_dir / "transcript_full.jsonl"
    compact_path = logs_dir / "transcript.jsonl"

    def _safe_file(candidate: Path) -> Tuple[Optional[Path], Optional[str]]:
        if not candidate.exists() and not candidate.is_symlink():
            return None, None
        try:
            real_file = candidate.resolve(strict=True)
        except OSError:
            return None, f"Transcript symlink/file unreadable for {session_id!r}"
        if not _is_within_root(real_file, conv_real) or not real_file.is_file():
            return None, f"Refusing AGY transcript outside conversation root: {session_id!r}"
        return real_file, None

    if include_full:
        real_full, f_err = _safe_file(full_path)
        if f_err:
            return None, False, f_err
        if real_full is not None:
            return real_full, True, None
        real_compact, c_err = _safe_file(compact_path)
        if c_err:
            return None, False, c_err
        if real_compact is not None:
            return real_compact, False, "transcript_full.jsonl not found; read compact transcript.jsonl"
        return None, False, None

    real_compact, c_err = _safe_file(compact_path)
    if c_err:
        return None, False, c_err
    if real_compact is not None:
        return real_compact, False, None
    real_full, f_err = _safe_file(full_path)
    if f_err:
        return None, False, f_err
    if real_full is not None:
        return real_full, True, None
    return None, False, None


def _extract_query_terms(query: str) -> List[str]:
    """Split query into phrases and terms while keeping quoted phrases intact."""
    terms: List[str] = []
    for m in _QUOTED_OR_WORD_RE.finditer((query or "").strip()):
        token = (m.group(1) if m.group(1) is not None else m.group(2)) or ""
        token = token.strip()
        if token:
            terms.append(token)
    return terms


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _term_needs_literal_check(term: str) -> bool:
    """Whether FTS5 tokenization may lose symbols/punctuation (e.g. 'C++', 'foo/bar')."""
    if re.fullmatch(r"[A-Za-z0-9]{2,}\*", term):
        return False
    return bool(re.search(r"[^A-Za-z0-9\s\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]", term))


def _build_fts5_query(terms: Sequence[str], *, trigram: bool = False) -> Optional[str]:
    """Build a syntax-safe FTS5 MATCH expression preserving literal reserved words.

    Returns None when any term cannot be faithfully pre-filtered by the target FTS5 table.
    """
    parts: List[str] = []
    for raw in terms:
        if trigram:
            cleaned = raw.strip()
            if len(cleaned) < 3:
                return None
            parts.append('"' + cleaned.replace('"', '""') + '"')
            continue

        # Safe trailing prefix wildcard on pure alphanumeric tokens
        if re.fullmatch(r"[A-Za-z0-9]{2,}\*", raw):
            parts.append(raw)
            continue

        # Extract word tokens (preserving literal AND/OR/NOT/NEAR inside double quotes)
        word_tokens = _FTS_TOKEN_RE.findall(raw)
        if not word_tokens:
            return None
        phrase = " ".join(word_tokens)
        parts.append('"' + phrase.replace('"', '""') + '"')
    if not parts:
        return None
    return " ".join(parts)


def _term_matches_text(text_lower: str, term: str) -> bool:
    tl = term.lower()
    if not tl:
        return True
    if re.fullmatch(r"[a-z0-9]{2,}\*", tl):
        prefix = tl[:-1]
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(prefix), text_lower))
    return tl in text_lower


def _matches_all_terms(haystack: str, terms: Sequence[str]) -> bool:
    low = (haystack or "").lower()
    return all(_term_matches_text(low, t) for t in terms if t)


def _make_excerpt(text: str, terms: Sequence[str], *, radius: int = 100, max_len: int = 280) -> str:
    """Create a compact highlighted excerpt around the first matched term."""
    if not text:
        return ""
    flat = re.sub(r"\s+", " ", text).strip()
    if not flat:
        return ""
    low = flat.lower()
    best_pos = -1
    best_len = 0
    for t in terms:
        needle = t[:-1] if re.fullmatch(r"[A-Za-z0-9]{2,}\*", t) else t
        tl = needle.lower()
        if not tl:
            continue
        pos = low.find(tl)
        if pos != -1 and (best_pos == -1 or pos < best_pos):
            best_pos = pos
            best_len = len(needle)
    if best_pos == -1:
        return truncate_text(flat, max_len)
    start = max(0, best_pos - radius)
    end = min(len(flat), best_pos + best_len + radius)
    snippet = flat[start:end]
    if start > 0:
        snippet = "..." + snippet
    if end < len(flat):
        snippet = snippet + "..."
    needles = sorted(
        {t[:-1] if re.fullmatch(r"[A-Za-z0-9]{2,}\*", t) else t for t in terms if t},
        key=len,
        reverse=True,
    )
    for n in needles:
        if n:
            snippet = re.sub(re.escape(n), lambda m: f">>>{m.group(0)}<<<", snippet, count=2, flags=re.IGNORECASE)
    return truncate_text(snippet, max_len)


def _flatten_hermes_content(raw: Optional[str]) -> str:
    """Decode Hermes structured content ('\\x00json:...') into plain readable text."""
    if not raw:
        return ""
    if raw.startswith("\x00json:"):
        body = raw[6:]
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return body
        if isinstance(parsed, list):
            chunks: List[str] = []
            for part in parsed:
                if isinstance(part, dict):
                    if part.get("type") == "text" and isinstance(part.get("text"), str):
                        chunks.append(part["text"])
                    elif "text" in part and isinstance(part["text"], str):
                        chunks.append(part["text"])
                    elif part.get("type"):
                        chunks.append(f"[{part['type']}]")
                elif isinstance(part, str):
                    chunks.append(part)
            return "\n".join(c for c in chunks if c)
        return json.dumps(parsed, ensure_ascii=False)
    return raw


def _summarize_hermes_tool_calls(
    raw_tool_calls: Optional[str],
    *,
    arg_preview: int = 160,
    max_calls: int = MAX_TOOL_CALLS_PER_MESSAGE,
) -> Tuple[List[Dict[str, Any]], int]:
    if not raw_tool_calls:
        return [], 0
    try:
        parsed = json.loads(raw_tool_calls)
    except json.JSONDecodeError:
        return [{"name": "unknown", "args_preview": truncate_text(raw_tool_calls, arg_preview)}], 0
    if not isinstance(parsed, list):
        return [], 0
    out: List[Dict[str, Any]] = []
    omitted = 0
    for item in parsed:
        if not isinstance(item, dict):
            continue
        if len(out) >= max_calls:
            omitted += 1
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = truncate_text(str(fn.get("name") or item.get("name") or "tool"), 80)
        args_val = fn.get("arguments") if "arguments" in fn else item.get("args")
        if isinstance(args_val, (dict, list)):
            args_str = json.dumps(args_val, ensure_ascii=False)
        else:
            args_str = str(args_val or "")
        out.append({"name": name, "args_preview": truncate_text(args_str, arg_preview)})
    return out, omitted


def _unescape_pbtxt_string(raw: str) -> str:
    """Unescape protobuf text-format string literals (including UTF-8 octal sequences)."""
    out = bytearray()
    i = 0
    n = len(raw)
    escapes = {"n": b"\n", "r": b"\r", "t": b"\t", "\\": b"\\", '"': b'"', "'": b"'"}
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in "01234567":
                oct_digits = raw[i + 1 : i + 4]
                m = re.match(r"^[0-7]{1,3}", oct_digits)
                if m:
                    out.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
            if nxt in escapes:
                out.extend(escapes[nxt])
                i += 2
                continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _load_agy_annotations(app_data_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Read optional annotations/*.pbtxt for archived flag & user titles."""
    ann_dir = app_data_dir / "annotations"
    result: Dict[str, Dict[str, Any]] = {}
    if not ann_dir.is_dir():
        return result
    try:
        entries = list(ann_dir.iterdir())
    except OSError:
        return result
    for p in entries:
        if p.suffix != ".pbtxt" or not p.is_file():
            continue
        cid = p.stem
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m_arch = _PBTXT_ARCHIVED_RE.search(text)
        m_title = _PBTXT_TITLE_RE.search(text)
        result[cid] = {
            "archived": bool(m_arch and m_arch.group(1) == "true"),
            "title": _unescape_pbtxt_string(m_title.group(1)) if m_title else "",
        }
    return result


def _parse_workspace_uris(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if x]
    except json.JSONDecodeError:
        pass
    return [str(raw)]


def _extract_agy_user_text(raw: str) -> str:
    m = _USER_REQUEST_RE.search(raw or "")
    if m:
        return m.group(1).strip()
    return (raw or "").strip()


def _resolve_target_sources(
    config: Dict[str, Any],
    source_filter: str,
) -> Tuple[bool, List[Dict[str, Any]], List[Dict[str, str]]]:
    """Return (include_agy, selected_hermes_profiles, warnings)."""
    agy_cfg = config.get("agy") if isinstance(config.get("agy"), dict) else {}
    agy_enabled = bool(agy_cfg.get("enabled", True))
    profiles, warnings = resolve_hermes_profiles(config)
    enabled_profiles = [p for p in profiles if p["enabled"]]

    sf = (source_filter or "all").strip()
    if sf == "all":
        return agy_enabled, enabled_profiles, warnings
    if sf == "agy":
        if not agy_enabled:
            warnings.append({"source": "agy", "reason": "Antigravity source is disabled in config"})
            return False, [], warnings
        return True, [], warnings
    if sf == "hermes":
        if not enabled_profiles:
            warnings.append({
                "source": "hermes",
                "reason": "No enabled Hermes profiles configured in local config.json",
            })
        return False, enabled_profiles, warnings
    if sf.startswith("hermes:"):
        target_name = sf.split(":", 1)[1].strip()
        for p in profiles:
            if p["name"] == target_name:
                if not p["enabled"]:
                    warnings.append({"source": sf, "reason": f"Hermes profile '{target_name}' is disabled in config"})
                    return False, [], warnings
                return False, [p], warnings
        warnings.append({
            "source": sf,
            "reason": f"Hermes profile '{target_name}' is not configured in local config.json",
        })
        return False, [], warnings

    warnings.append({
        "source": sf,
        "reason": f"Unknown source '{sf}'. Expected 'all', 'agy', 'hermes', or 'hermes:<profile>'",
    })
    return False, [], warnings


# ---------------------------------------------------------------------------
# Source inspection
# ---------------------------------------------------------------------------

def inspect_sources(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """Inspect availability and capabilities of Antigravity and configured Hermes profiles."""
    config, resolved_path, cfg_err, cfg_warnings = load_config(config_path)
    agy_cfg = config.get("agy") if isinstance(config.get("agy"), dict) else {}
    agy_dir, agy_dir_err = resolve_agy_app_data_dir(config)

    agy_info: Dict[str, Any] = {
        "source": "agy",
        "enabled": bool(agy_cfg.get("enabled", True)),
        "app_data_dir": str(agy_dir) if agy_dir else str(agy_cfg.get("app_data_dir") or ""),
        "available": False,
        "mode": None,
        "has_summaries_db": False,
        "has_fts": False,
        "conversation_count": 0,
        "brain_dir_exists": False,
        "error": agy_dir_err,
    }
    if agy_info["enabled"] and agy_dir is not None:
        cs_db = agy_dir / "conversation_summaries.db"
        brain_dir = agy_dir / "brain"
        agy_info["has_summaries_db"] = cs_db.is_file()
        agy_info["brain_dir_exists"] = brain_dir.is_dir()
        if cs_db.is_file():
            try:
                with contextlib.closing(_open_sqlite_ro(cs_db)) as conn:
                    has_summaries = _table_exists(conn, "conversation_summaries")
                    agy_info["has_fts"] = _table_exists(conn, "conversations_fts")
                    if has_summaries:
                        agy_info["conversation_count"] = int(
                            conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]
                        )
                        agy_info["available"] = True
                        agy_info["mode"] = "summaries_db"
                    elif brain_dir.is_dir():
                        agy_info["available"] = True
                        agy_info["mode"] = "brain_fallback"
                        agy_info["error"] = "conversation_summaries table missing; falling back to brain/"
                    else:
                        agy_info["error"] = "conversation_summaries table missing and brain/ directory not found"
            except Exception as exc:
                if brain_dir.is_dir():
                    agy_info["available"] = True
                    agy_info["mode"] = "brain_fallback"
                    agy_info["error"] = f"conversation_summaries.db unreadable ({exc}); falling back to brain/"
                else:
                    agy_info["error"] = str(exc)
        elif brain_dir.is_dir():
            agy_info["available"] = True
            agy_info["mode"] = "brain_fallback"
            agy_info["conversation_count"] = sum(
                1 for p in brain_dir.iterdir()
                if p.is_dir() and (p / ".system_generated" / "logs" / "transcript.jsonl").is_file()
            )
        else:
            agy_info["error"] = f"Antigravity data directory not found: {agy_dir}"

    profiles, prof_warnings = resolve_hermes_profiles(config)
    warnings = [*cfg_warnings, *prof_warnings]
    hermes_list: List[Dict[str, Any]] = []
    for p in profiles:
        db_path: Path = p["db_path"]
        entry: Dict[str, Any] = {
            "source": p["source_id"],
            "name": p["name"],
            "enabled": p["enabled"],
            "home": str(p["home"]),
            "db_path": str(db_path),
            "available": False,
            "db_size_mb": None,
            "session_count": None,
            "has_fts": False,
            "has_trigram": False,
            "error": None,
        }
        if not p["enabled"]:
            entry["error"] = "Disabled in config"
            hermes_list.append(entry)
            continue
        if not db_path.is_file():
            entry["error"] = f"state.db not found: {db_path}"
            hermes_list.append(entry)
            continue
        try:
            entry["db_size_mb"] = round(db_path.stat().st_size / (1024 * 1024), 2)
            with contextlib.closing(_open_sqlite_ro(db_path)) as conn:
                has_sessions = _table_exists(conn, "sessions")
                has_messages = _table_exists(conn, "messages")
                if not has_sessions or not has_messages:
                    missing = [t for t, ok in (("sessions", has_sessions), ("messages", has_messages)) if not ok]
                    entry["error"] = f"Missing required table(s): {', '.join(missing)}"
                else:
                    entry["session_count"] = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
                    entry["has_fts"] = _table_exists(conn, "messages_fts")
                    entry["has_trigram"] = _table_exists(conn, "messages_fts_trigram")
                    entry["available"] = True
        except Exception as exc:
            entry["error"] = str(exc)
        hermes_list.append(entry)

    return {
        "config_path": str(resolved_path),
        "config_exists": resolved_path.is_file(),
        "config_error": cfg_err,
        "agy": agy_info,
        "hermes_profiles": hermes_list,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Antigravity backend (read-only)
# ---------------------------------------------------------------------------

def _load_agy_metadata_map(
    app_data_dir: Path,
    *,
    include_archived: bool,
    include_subagents: bool,
    since_ts: Optional[float],
    until_ts: Optional[float],
    workspace: Optional[str],
    title_contains: Optional[str],
    exclude_ids: set[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, int], List[Dict[str, str]]]:
    """Load filtered AGY session metadata list + FTS coverage map (cid -> max chunk_last_step).

    Also enumerates brain-only conversations missing from conversation_summaries.db.
    """
    warnings: List[Dict[str, str]] = []
    cs_db = app_data_dir / "conversation_summaries.db"
    brain_dir = app_data_dir / "brain"
    annotations = _load_agy_annotations(app_data_dir)
    fts_max_step: Dict[str, int] = {}
    rows_out: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    ws_needle = (workspace or "").strip().lower()
    title_needle = (title_contains or "").strip().lower()
    used_db = False

    if cs_db.is_file():
        try:
            with contextlib.closing(_open_sqlite_ro(cs_db)) as conn:
                fts_archived: Dict[str, bool] = {}
                if _table_exists(conn, "conversations_fts"):
                    try:
                        for cid, arch, max_last_step in conn.execute(
                            "SELECT conversation_id, MAX(archived), MAX(chunk_last_step) "
                            "FROM conversations_fts GROUP BY conversation_id"
                        ):
                            cid_str = str(cid)
                            fts_archived[cid_str] = bool(arch)
                            if max_last_step is None:
                                fts_max_step[cid_str] = -1
                            else:
                                try:
                                    fts_max_step[cid_str] = int(max_last_step)
                                except (ValueError, TypeError, OverflowError):
                                    # Treat unparseable step bound as stale/uncovered so transcript scan checks it
                                    fts_max_step[cid_str] = -1
                                    warnings.append({
                                        "source": "agy",
                                        "reason": f"conversations_fts has non-integer chunk_last_step for {cid_str}; treating as uncovered",
                                    })
                    except (sqlite3.Error, ValueError, TypeError, OverflowError) as exc:
                        warnings.append({
                            "source": "agy",
                            "reason": f"conversations_fts metadata unreadable ({exc}); continuing with conversation_summaries",
                        })
                if _table_exists(conn, "conversation_summaries"):
                    used_db = True
                    cols = _table_columns(conn, "conversation_summaries")
                    select_cols = [
                        "conversation_id",
                        _col(cols, "title", fallback="''"),
                        _col(cols, "preview", fallback="''"),
                        _col(cols, "step_count", fallback="0"),
                        _col(cols, "last_modified_time", fallback="''"),
                        _col(cols, "workspace_uris", fallback="''"),
                        _col(cols, "project_id", fallback="''"),
                        _col(cols, "parent_conversation_id", fallback="''"),
                        _col(cols, "non_top_level", fallback="0"),
                        _col(cols, "pinned", fallback="0"),
                        _col(cols, "status", fallback="''"),
                        _col(cols, "source", fallback="''"),
                    ]
                    sql = f"SELECT {', '.join(select_cols)} FROM conversation_summaries"
                    for row in conn.execute(sql):
                        (
                            cid, title, preview, step_count, last_mod, ws_raw,
                            project_id, parent_id, non_top, pinned, status, origin_src,
                        ) = row
                        cid = str(cid)
                        seen_ids.add(cid)
                        if cid in exclude_ids:
                            continue
                        is_sub = bool(non_top) or bool(parent_id)
                        if is_sub and not include_subagents:
                            continue
                        ann = annotations.get(cid, {})
                        archived = bool(ann.get("archived", False) or fts_archived.get(cid, False))
                        if archived and not include_archived:
                            continue
                        eff_title = (title or ann.get("title") or "").strip()
                        ts = parse_timestamp(last_mod)
                        if since_ts is not None and (ts is None or ts < since_ts):
                            continue
                        if until_ts is not None and (ts is None or ts > until_ts):
                            continue
                        workspaces = _parse_workspace_uris(ws_raw)
                        if ws_needle and not any(ws_needle in w.lower() for w in workspaces):
                            continue
                        if title_needle and title_needle not in eff_title.lower() and title_needle not in (preview or "").lower():
                            continue
                        rows_out.append({
                            "source": "agy",
                            "session_id": cid,
                            "title": eff_title,
                            "preview": truncate_text((preview or "").strip(), 200),
                            "started_at": None,
                            "updated_at": format_iso_utc(ts),
                            "_sort_ts": ts or 0.0,
                            "step_count": int(step_count or 0),
                            "workspace": workspaces,
                            "project_id": project_id or None,
                            "archived": archived,
                            "pinned": bool(pinned),
                            "is_subagent": is_sub,
                            "parent_session_id": parent_id or None,
                            "origin_source": origin_src or None,
                            "status": status or None,
                        })
                else:
                    warnings.append({
                        "source": "agy",
                        "reason": "conversation_summaries table missing; falling back to brain/",
                    })
        except Exception as exc:
            warnings.append({"source": "agy", "reason": f"conversation_summaries.db unreadable ({exc}); falling back to brain/"})

    # Enumerate brain/ for brain-only sessions (or full fallback when summaries DB unavailable)
    if brain_dir.is_dir():
        skipped_ws_unknown = 0
        brain_only_found = 0
        for entry in brain_dir.iterdir():
            if not entry.is_dir():
                continue
            cid = entry.name
            if cid in seen_ids or cid in exclude_ids:
                continue
            if _validate_single_path_segment(cid) is not None:
                continue
            tx_path, _, tx_err = _resolve_agy_transcript_path(app_data_dir, cid, include_full=False)
            if tx_err or tx_path is None:
                continue
            try:
                mtime = tx_path.stat().st_mtime
            except OSError:
                continue
            if since_ts is not None and mtime < since_ts:
                continue
            if until_ts is not None and mtime > until_ts:
                continue
            ann = annotations.get(cid, {})
            archived = bool(ann.get("archived", False))
            if archived and not include_archived:
                continue
            eff_title = (ann.get("title") or "").strip()
            if ws_needle:
                skipped_ws_unknown += 1
                continue
            if title_needle and title_needle not in eff_title.lower():
                continue
            brain_only_found += 1
            rows_out.append({
                "source": "agy",
                "session_id": cid,
                "title": eff_title,
                "preview": "",
                "started_at": None,
                "updated_at": format_iso_utc(mtime),
                "_sort_ts": mtime,
                "step_count": None,
                "workspace": [],
                "project_id": None,
                "archived": archived,
                "pinned": False,
                "is_subagent": None,  # Unknown without summaries DB metadata
                "parent_session_id": None,
                "origin_source": "brain_only" if used_db else "brain_fallback",
                "status": None,
            })
        if not used_db and brain_only_found > 0:
            warnings.append({
                "source": "agy",
                "reason": "Listed AGY sessions via brain/ fallback (subagent/workspace metadata unavailable)",
            })
        if skipped_ws_unknown > 0:
            warnings.append({
                "source": "agy",
                "reason": f"Skipped {skipped_ws_unknown} brain-only AGY session(s) because workspace metadata is unavailable without conversation_summaries.db",
            })
    elif not used_db:
        warnings.append({"source": "agy", "reason": f"Antigravity brain directory not found: {brain_dir}"})

    # Always sort by parsed UTC timestamp descending (never raw text ordering)
    rows_out.sort(key=lambda r: r["_sort_ts"], reverse=True)
    return rows_out, fts_max_step, warnings


def _search_agy_transcript_file(
    tx_path: Path,
    terms: Sequence[str],
    *,
    role_filter: str = "all",
    max_hits: int = 10,
) -> List[Dict[str, Any]]:
    """Stream one AGY transcript JSONL file and return the newest matching step-level hits."""
    if not tx_path.is_file():
        return []
    ring: collections.deque[Dict[str, Any]] = collections.deque(maxlen=max(1, max_hits))
    try:
        with tx_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                step_type = str(obj.get("type") or "")
                if step_type == "USER_INPUT":
                    role = "user"
                    body = _extract_agy_user_text(str(obj.get("content") or ""))
                elif step_type == "PLANNER_RESPONSE":
                    role = "assistant"
                    parts = [str(obj.get("content") or "")]
                    if obj.get("tool_calls"):
                        parts.append(json.dumps(obj["tool_calls"], ensure_ascii=False))
                    body = "\n".join(p for p in parts if p)
                elif step_type == "GENERIC":
                    role = "tool"
                    body = str(obj.get("content") or "")
                else:
                    role = "system"
                    body = str(obj.get("content") or "")

                if role_filter != "all" and role != role_filter:
                    continue
                if not body or not _matches_all_terms(body, terms):
                    continue
                step_idx = obj.get("step_index")
                ts_val = parse_timestamp(obj.get("created_at"))
                ring.append({
                    "message_id": int(step_idx) if step_idx is not None else idx,
                    "anchor_kind": "message",
                    "role": role,
                    "timestamp": format_iso_utc(ts_val),
                    "_ts": ts_val or 0.0,
                    "snippet": _make_excerpt(body, terms),
                })
    except OSError:
        return []
    hits = list(ring)
    hits.reverse()  # newest first
    return hits


def _search_agy(
    app_data_dir: Path,
    query: str,
    *,
    session_id: Optional[str],
    limit: int,
    since_ts: Optional[float],
    until_ts: Optional[float],
    workspace: Optional[str],
    role_filter: str,
    include_archived: bool,
    include_subagents: bool,
    dedupe_by_session: bool,
    exclude_ids: set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    terms = _extract_query_terms(query)
    if not terms:
        return [], []
    warnings: List[Dict[str, str]] = []

    if session_id is not None:
        id_err = _validate_single_path_segment(session_id)
        if id_err:
            warnings.append({"source": "agy", "reason": id_err})
            return [], warnings

    meta_list, fts_max_step, meta_warnings = _load_agy_metadata_map(
        app_data_dir,
        include_archived=include_archived,
        include_subagents=include_subagents,
        since_ts=since_ts,
        until_ts=until_ts,
        workspace=workspace,
        title_contains=None,
        exclude_ids=exclude_ids,
    )
    warnings.extend(meta_warnings)
    meta_by_id = {m["session_id"]: m for m in meta_list}

    # Scoped in-session search enforces identical session-level filters before reading transcript
    if session_id is not None:
        meta = meta_by_id.get(session_id)
        if meta is None:
            return [], warnings
        tx_path, _, tx_err = _resolve_agy_transcript_path(app_data_dir, session_id, include_full=False)
        if tx_err:
            warnings.append({"source": "agy", "reason": tx_err})
            return [], warnings
        if tx_path is None:
            warnings.append({"source": "agy", "reason": f"Transcript not found for AGY session {session_id}"})
            return [], warnings
        max_h = 1 if dedupe_by_session else limit
        step_hits = _search_agy_transcript_file(tx_path, terms, role_filter=role_filter, max_hits=max_h)
        out = [
            {
                "source": "agy",
                "session_id": session_id,
                "title": meta["title"],
                "message_id": h["message_id"],
                "anchor_kind": "message",
                "role": h["role"],
                "timestamp": h["timestamp"] or meta["updated_at"],
                "workspace": meta["workspace"],
                "archived": meta["archived"],
                "snippet": h["snippet"],
                "_sort_ts": h["_ts"] or meta["_sort_ts"],
                "_demoted": False,
            }
            for h in step_hits
        ]
        return out, warnings

    if not meta_by_id:
        return [], warnings

    results: List[Dict[str, Any]] = []
    matched_cids: set[str] = set()
    cs_db = app_data_dir / "conversation_summaries.db"
    fts_ok = False

    # 1. Fast path over conversations_fts (skipped for role='tool' because FTS does not index raw tool outputs)
    if cs_db.is_file() and fts_max_step and role_filter != "tool":
        try:
            with contextlib.closing(_open_sqlite_ro(cs_db)) as conn:
                if _table_exists(conn, "conversations_fts"):
                    eligible_fts_ids = [m["session_id"] for m in meta_list if m["session_id"] in fts_max_step]
                    rows: List[Tuple[Any, ...]] = []
                    if eligible_fts_ids:
                        use_like = _has_cjk(query) or any(_term_needs_literal_check(t) for t in terms)
                        fts_expr = None if use_like else _build_fts5_query(terms, trigram=False)
                        if fts_expr is not None:
                            try:
                                # Filter inside eligible candidates in batches so excluded/archived rows never crowd out LIMIT
                                for i in range(0, len(eligible_fts_ids), 200):
                                    batch = eligible_fts_ids[i : i + 200]
                                    ph = ",".join("?" for _ in batch)
                                    rows.extend(
                                        conn.execute(
                                            f"""
                                            SELECT conversation_id, chunk_first_step, chunk_last_step,
                                                   title, user_body, agent_body
                                            FROM conversations_fts
                                            WHERE conversations_fts MATCH ?
                                              AND conversation_id IN ({ph})
                                            """,
                                            [fts_expr, *batch],
                                        ).fetchall()
                                    )
                                fts_ok = True
                            except sqlite3.Error as exc:
                                warnings.append({"source": "agy", "reason": f"conversations_fts MATCH failed ({exc}); using LIKE fallback"})
                                rows = []
                                use_like = True
                        else:
                            use_like = True

                        if use_like:
                            clauses: List[str] = []
                            like_params: List[Any] = []
                            for t in terms:
                                pat = _like_pattern(t)
                                if role_filter == "user":
                                    clauses.append("user_body LIKE ? ESCAPE '\\'")
                                    like_params.append(pat)
                                elif role_filter == "assistant":
                                    clauses.append("agent_body LIKE ? ESCAPE '\\'")
                                    like_params.append(pat)
                                else:
                                    clauses.append("(title LIKE ? ESCAPE '\\' OR user_body LIKE ? ESCAPE '\\' OR agent_body LIKE ? ESCAPE '\\')")
                                    like_params.extend([pat, pat, pat])
                            cond = " AND ".join(clauses)
                            for i in range(0, len(eligible_fts_ids), 200):
                                batch = eligible_fts_ids[i : i + 200]
                                ph = ",".join("?" for _ in batch)
                                rows.extend(
                                    conn.execute(
                                        f"""
                                        SELECT conversation_id, chunk_first_step, chunk_last_step,
                                               title, user_body, agent_body
                                        FROM conversations_fts
                                        WHERE conversation_id IN ({ph}) AND {cond}
                                        """,
                                        [*batch, *like_params],
                                    ).fetchall()
                                )
                            fts_ok = True

                    for cid, step_start, step_end, _ftitle, user_body, agent_body in rows:
                        cid = str(cid)
                        meta = meta_by_id.get(cid)
                        if meta is None:
                            continue
                        if role_filter == "user":
                            hay = user_body or ""
                            if not _matches_all_terms(hay, terms):
                                continue
                            role_label = "user"
                        elif role_filter == "assistant":
                            hay = agent_body or ""
                            if not _matches_all_terms(hay, terms):
                                continue
                            role_label = "assistant"
                        else:
                            if _matches_all_terms(user_body or "", terms):
                                hay = user_body or ""
                                role_label = "user"
                            elif _matches_all_terms(agent_body or "", terms):
                                hay = agent_body or ""
                                role_label = "assistant"
                            else:
                                hay = f"{meta['title']}\n{user_body or ''}\n{agent_body or ''}"
                                if not _matches_all_terms(hay, terms):
                                    continue
                                role_label = "mixed"
                        matched_cids.add(cid)
                        results.append({
                            "source": "agy",
                            "session_id": cid,
                            "title": meta["title"],
                            "message_id": None,
                            "anchor_kind": "chunk",
                            "step_range": [int(step_start or 0), int(step_end or 0)],
                            "role": role_label,
                            "timestamp": meta["updated_at"],
                            "workspace": meta["workspace"],
                            "archived": meta["archived"],
                            "snippet": _make_excerpt(hay, terms),
                            "_sort_ts": meta["_sort_ts"],
                            "_demoted": False,
                        })
        except Exception as exc:
            warnings.append({"source": "agy", "reason": f"conversations_fts query failed ({exc}); falling back to transcripts"})
            fts_ok = False

    # 2. Title/preview matches ONLY when role_filter == 'all' (never impersonate user/assistant/tool)
    if role_filter == "all":
        for meta in meta_list:
            cid = meta["session_id"]
            if cid in matched_cids:
                continue
            combined = f"{meta['title']} {meta['preview']}"
            if _matches_all_terms(combined, terms):
                matched_cids.add(cid)
                results.append({
                    "source": "agy",
                    "session_id": cid,
                    "title": meta["title"],
                    "message_id": None,
                    "anchor_kind": "title",
                    "role": "title",
                    "timestamp": meta["updated_at"],
                    "workspace": meta["workspace"],
                    "archived": meta["archived"],
                    "snippet": _make_excerpt(combined, terms),
                    "_sort_ts": meta["_sort_ts"],
                    "_demoted": False,
                })

    # 3. Direct transcript scan for sessions not fully covered by FTS
    # Evaluate FTS coverage BEFORE matched_cids so lagging sessions with older chunk/title matches still scan newer steps!
    def _needs_transcript_scan(meta: Dict[str, Any]) -> bool:
        cid = meta["session_id"]
        if role_filter == "tool" or not fts_ok:
            return True
        if cid not in fts_max_step:
            return True
        step_cnt = meta.get("step_count")
        if step_cnt is None:
            return True
        # Chunk indices are 0-based; if step_count > chunk_last_step + 1, newer steps are not yet in FTS
        return int(step_cnt) > int(fts_max_step[cid]) + 1

    to_scan = [m for m in meta_list if _needs_transcript_scan(m)]
    if len(to_scan) > AGY_UNINDEXED_TRANSCRIPT_SCAN_CAP:
        warnings.append({
            "source": "agy",
            "reason": f"Scanned newest {AGY_UNINDEXED_TRANSCRIPT_SCAN_CAP} of {len(to_scan)} AGY transcripts not fully covered by FTS",
        })
        to_scan = to_scan[:AGY_UNINDEXED_TRANSCRIPT_SCAN_CAP]

    replaced_cids: set[str] = set()
    transcript_hits: List[Dict[str, Any]] = []
    for meta in to_scan:
        cid = meta["session_id"]
        tx_path, _, tx_err = _resolve_agy_transcript_path(app_data_dir, cid, include_full=False)
        if tx_err or tx_path is None:
            continue
        step_hits = _search_agy_transcript_file(
            tx_path,
            terms,
            role_filter=role_filter,
            max_hits=1 if dedupe_by_session else limit,
        )
        if step_hits:
            replaced_cids.add(cid)
            for h in step_hits:
                matched_cids.add(cid)
                transcript_hits.append({
                    "source": "agy",
                    "session_id": cid,
                    "title": meta["title"],
                    "message_id": h["message_id"],
                    "anchor_kind": "message",
                    "role": h["role"],
                    "timestamp": h["timestamp"] or meta["updated_at"],
                    "workspace": meta["workspace"],
                    "archived": meta["archived"],
                    "snippet": h["snippet"],
                    "_sort_ts": h["_ts"] or meta["_sort_ts"],
                    "_demoted": False,
                })
    if replaced_cids:
        # Prefer exact transcript hits over stale chunk/title approximations for the same lagging session
        results = [r for r in results if r["session_id"] not in replaced_cids]
        results.extend(transcript_hits)

    results.sort(key=lambda r: r["_sort_ts"], reverse=True)
    if dedupe_by_session:
        deduped: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for r in results:
            if r["session_id"] in seen:
                continue
            seen.add(r["session_id"])
            deduped.append(r)
        results = deduped
    return results[:limit], warnings


def _read_agy_session(
    app_data_dir: Path,
    session_id: str,
    *,
    mode: str,
    anchor_id: Optional[int],
    window: int,
    offset: int,
    limit: int,
    include_tool_calls: bool,
    include_tool_outputs: bool,
    include_thinking: bool,
    include_full: bool,
    max_chars_per_message: int,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, str]]]:
    warnings: List[Dict[str, str]] = []
    tx_path, used_full, tx_note = _resolve_agy_transcript_path(
        app_data_dir, session_id, include_full=include_full
    )
    if tx_path is None:
        if tx_note:
            warnings.append({"source": "agy", "reason": tx_note})
        return None, warnings
    if tx_note:
        warnings.append({"source": "agy", "reason": tx_note})

    meta: Dict[str, Any] = {
        "source": "agy",
        "session_id": session_id,
        "title": "",
        "updated_at": None,
        "workspace": [],
        "archived": False,
        "parent_session_id": None,
    }
    cs_db = app_data_dir / "conversation_summaries.db"
    if cs_db.is_file():
        with contextlib.suppress(Exception):
            with contextlib.closing(_open_sqlite_ro(cs_db)) as conn:
                if _table_exists(conn, "conversation_summaries"):
                    cols = _table_columns(conn, "conversation_summaries")
                    c_title = _col(cols, "title", fallback="''")
                    c_mod = _col(cols, "last_modified_time", fallback="''")
                    c_ws = _col(cols, "workspace_uris", fallback="''")
                    c_par = _col(cols, "parent_conversation_id", fallback="''")
                    row = conn.execute(
                        f"SELECT {c_title}, {c_mod}, {c_ws}, {c_par} "
                        "FROM conversation_summaries WHERE conversation_id = ?",
                        (session_id,),
                    ).fetchone()
                    if row:
                        meta["title"] = (row[0] or "").strip()
                        meta["updated_at"] = format_iso_utc(parse_timestamp(row[1]))
                        meta["workspace"] = _parse_workspace_uris(row[2])
                        meta["parent_session_id"] = row[3] or None
    ann = _load_agy_annotations(app_data_dir).get(session_id)
    if ann:
        if not meta["title"] and ann.get("title"):
            meta["title"] = ann["title"]
        meta["archived"] = bool(ann.get("archived", False))

    messages: List[Dict[str, Any]] = []
    try:
        with tx_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                step_index = obj.get("step_index")
                if step_index is None:
                    step_index = idx
                step_type = str(obj.get("type") or "")
                created_at = format_iso_utc(parse_timestamp(obj.get("created_at")))
                truncated_fields = obj.get("truncated_fields") or []

                if step_type == "USER_INPUT":
                    content = _extract_agy_user_text(str(obj.get("content") or ""))
                    if not content:
                        continue
                    messages.append({
                        "id": int(step_index),
                        "role": "user",
                        "timestamp": created_at,
                        "content": content,
                        "truncated_in_source": bool(truncated_fields),
                    })
                elif step_type == "PLANNER_RESPONSE":
                    content = str(obj.get("content") or "").strip()
                    thinking = str(obj.get("thinking") or "").strip() if include_thinking else ""
                    raw_tcs = obj.get("tool_calls") or []
                    tcs: List[Dict[str, Any]] = []
                    tcs_omitted = 0
                    if include_tool_calls and isinstance(raw_tcs, list):
                        for tc in raw_tcs:
                            if not isinstance(tc, dict):
                                continue
                            if len(tcs) >= MAX_TOOL_CALLS_PER_MESSAGE:
                                tcs_omitted += 1
                                continue
                            args_str = json.dumps(tc.get("args", {}), ensure_ascii=False)
                            tcs.append({
                                "name": truncate_text(str(tc.get("name") or "tool"), 80),
                                "args_preview": truncate_text(args_str, 160),
                            })
                    if not content and not tcs and not thinking:
                        continue
                    item: Dict[str, Any] = {
                        "id": int(step_index),
                        "role": "assistant",
                        "timestamp": created_at,
                        "model": obj.get("model"),
                        "content": content,
                        "truncated_in_source": bool(truncated_fields),
                    }
                    if tcs:
                        item["tool_calls"] = tcs
                    if tcs_omitted:
                        item["tool_calls_omitted"] = tcs_omitted
                    if thinking:
                        item["thinking"] = thinking
                    messages.append(item)
                elif step_type == "GENERIC":
                    if not include_tool_outputs:
                        continue
                    content = str(obj.get("content") or "").strip()
                    if not content:
                        continue
                    messages.append({
                        "id": int(step_index),
                        "role": "tool",
                        "timestamp": created_at,
                        "exit_code": obj.get("exit_code"),
                        "content": content,
                        "truncated_in_source": bool(truncated_fields),
                    })
                elif step_type == "CHECKPOINT":
                    content = str(obj.get("content") or "").strip()
                    if content:
                        messages.append({
                            "id": int(step_index),
                            "role": "checkpoint",
                            "timestamp": created_at,
                            "content": content,
                            "truncated_in_source": bool(truncated_fields),
                        })
    except OSError as exc:
        warnings.append({"source": "agy", "reason": f"Failed to read {tx_path}: {exc}"})
        return None, warnings

    sliced, slice_meta = _slice_messages(
        messages,
        mode=mode,
        anchor_id=anchor_id,
        window=window,
        offset=offset,
        limit=limit,
        max_chars_per_message=max_chars_per_message,
    )
    return {
        "session": meta,
        "transcript_source": "transcript_full.jsonl" if used_full else "transcript.jsonl",
        "total_messages": len(messages),
        **slice_meta,
        "messages": sliced,
    }, warnings


# ---------------------------------------------------------------------------
# Hermes backend (read-only)
# ---------------------------------------------------------------------------

def _hermes_session_filter_sql(
    s_cols: set[str],
    *,
    hidden_sources: Sequence[str],
    since_ts: Optional[float],
    until_ts: Optional[float],
    workspace: Optional[str],
    include_archived: bool,
    include_subagents: bool,
    exclude_ids: set[str],
    alias: str = "s",
) -> Tuple[List[str], List[Any]]:
    where: List[str] = []
    params: List[Any] = []
    eff = f"COALESCE({alias}.last_activity_at, {alias}.started_at)" if "last_activity_at" in s_cols else f"{alias}.started_at"
    if not include_archived and "archived" in s_cols:
        where.append(f"COALESCE({alias}.archived, 0) = 0")
    if not include_subagents:
        if "hidden" in s_cols:
            where.append(f"COALESCE({alias}.hidden, 0) = 0")
        if hidden_sources and "source" in s_cols:
            ph = ",".join("?" for _ in hidden_sources)
            where.append(f"COALESCE({alias}.source, '') NOT IN ({ph})")
            params.extend(hidden_sources)
    if since_ts is not None:
        where.append(f"{eff} >= ?")
        params.append(since_ts)
    if until_ts is not None:
        where.append(f"{eff} <= ?")
        params.append(until_ts)
    if workspace:
        ws_like = _like_pattern(workspace)
        ws_parts = []
        if "cwd" in s_cols:
            ws_parts.append(f"{alias}.cwd LIKE ? ESCAPE '\\'")
            params.append(ws_like)
        if "git_repo_root" in s_cols:
            ws_parts.append(f"{alias}.git_repo_root LIKE ? ESCAPE '\\'")
            params.append(ws_like)
        if ws_parts:
            where.append("(" + " OR ".join(ws_parts) + ")")
    if exclude_ids:
        ph = ",".join("?" for _ in exclude_ids)
        where.append(f"{alias}.id NOT IN ({ph})")
        params.extend(sorted(exclude_ids))
    return where, params


def _list_hermes_profile_sessions(
    profile: Dict[str, Any],
    *,
    hidden_sources: Sequence[str],
    limit: int,
    since_ts: Optional[float],
    until_ts: Optional[float],
    workspace: Optional[str],
    title_contains: Optional[str],
    include_archived: bool,
    include_subagents: bool,
    exclude_ids: set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    warnings: List[Dict[str, str]] = []
    source_id = profile["source_id"]
    db_path: Path = profile["db_path"]
    if not db_path.is_file():
        warnings.append({"source": source_id, "reason": f"state.db not found: {db_path}"})
        return [], warnings

    try:
        with contextlib.closing(_open_sqlite_ro(db_path)) as conn:
            if not _table_exists(conn, "sessions"):
                warnings.append({"source": source_id, "reason": "sessions table missing in state.db"})
                return [], warnings
            cols = _table_columns(conn, "sessions")
            eff_expr = "COALESCE(s.last_activity_at, s.started_at)" if "last_activity_at" in cols else "s.started_at"

            where, params = _hermes_session_filter_sql(
                cols,
                hidden_sources=hidden_sources,
                since_ts=since_ts,
                until_ts=until_ts,
                workspace=workspace,
                include_archived=include_archived,
                include_subagents=include_subagents,
                exclude_ids=exclude_ids,
                alias="s",
            )
            if title_contains:
                t_like = _like_pattern(title_contains)
                t_parts = []
                if "title" in cols:
                    t_parts.append("s.title LIKE ? ESCAPE '\\'")
                    params.append(t_like)
                if "last_activity_description" in cols:
                    t_parts.append("s.last_activity_description LIKE ? ESCAPE '\\'")
                    params.append(t_like)
                if t_parts:
                    where.append("(" + " OR ".join(t_parts) + ")")

            select_fields = [
                "s.id",
                _col(cols, "source", prefix="s.", fallback="''"),
                _col(cols, "title", prefix="s.", fallback="''"),
                _col(cols, "last_activity_description", prefix="s.", fallback="''"),
                _col(cols, "started_at", prefix="s."),
                f"{eff_expr} AS eff_ts",
                _col(cols, "message_count", prefix="s.", fallback="0"),
                _col(cols, "cwd", prefix="s."),
                _col(cols, "git_branch", prefix="s."),
                _col(cols, "git_repo_root", prefix="s."),
                _col(cols, "archived", prefix="s.", fallback="0"),
                _col(cols, "pinned", prefix="s.", fallback="0"),
                _col(cols, "parent_session_id", prefix="s."),
                _col(cols, "end_reason", prefix="s."),
                _col(cols, "model", prefix="s."),
            ]
            where_sql = (" WHERE " + " AND ".join(where)) if where else ""
            sql = f"SELECT {', '.join(select_fields)} FROM sessions s{where_sql} ORDER BY {eff_expr} DESC LIMIT ?"
            params.append(limit)

            rows_out: List[Dict[str, Any]] = []
            for r in conn.execute(sql, params):
                (
                    sid, origin_src, title, desc, started_at, eff_ts, msg_cnt,
                    cwd, branch, repo_root, archived, pinned, parent_id, end_reason, model,
                ) = r
                ws_list = list(dict.fromkeys(x for x in (repo_root, cwd) if x))
                rows_out.append({
                    "source": source_id,
                    "session_id": str(sid),
                    "title": (title or "").strip(),
                    "preview": truncate_text((desc or "").strip(), 200),
                    "started_at": format_iso_utc(started_at),
                    "updated_at": format_iso_utc(eff_ts),
                    "_sort_ts": float(eff_ts or started_at or 0.0),
                    "message_count": int(msg_cnt or 0),
                    "workspace": ws_list,
                    "git_branch": branch or None,
                    "archived": bool(archived),
                    "pinned": bool(pinned),
                    "is_subagent": bool(origin_src in hidden_sources),
                    "parent_session_id": parent_id or None,
                    "end_reason": end_reason or None,
                    "origin_source": origin_src or None,
                    "model": model or None,
                })
            return rows_out, warnings
    except Exception as exc:
        warnings.append({"source": source_id, "reason": f"Failed to query {db_path}: {exc}"})
        return [], warnings


def _search_hermes_profile(
    profile: Dict[str, Any],
    query: str,
    *,
    hidden_sources: Sequence[str],
    session_id: Optional[str],
    limit: int,
    since_ts: Optional[float],
    until_ts: Optional[float],
    workspace: Optional[str],
    role_filter: str,
    include_archived: bool,
    include_subagents: bool,
    dedupe_by_session: bool,
    exclude_ids: set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    terms = _extract_query_terms(query)
    if not terms:
        return [], []
    warnings: List[Dict[str, str]] = []
    source_id = profile["source_id"]
    db_path: Path = profile["db_path"]
    if not db_path.is_file():
        warnings.append({"source": source_id, "reason": f"state.db not found: {db_path}"})
        return [], warnings

    try:
        with contextlib.closing(_open_sqlite_ro(db_path)) as conn:
            if not _table_exists(conn, "sessions") or not _table_exists(conn, "messages"):
                warnings.append({"source": source_id, "reason": "sessions/messages tables missing"})
                return [], warnings
            s_cols = _table_columns(conn, "sessions")
            m_cols = _table_columns(conn, "messages")

            vis_parts: List[str] = []
            if "active" in m_cols and "compacted" in m_cols:
                vis_parts.append("(m.active = 1 OR m.compacted = 1)")
            elif "active" in m_cols:
                vis_parts.append("m.active = 1")
            if "display_kind" in m_cols:
                vis_parts.append("COALESCE(m.display_kind, '') != 'hidden'")
            vis_sql = " AND ".join(vis_parts) if vis_parts else "1=1"

            s_where, s_params = _hermes_session_filter_sql(
                s_cols,
                hidden_sources=hidden_sources,
                since_ts=since_ts,
                until_ts=until_ts,
                workspace=workspace,
                include_archived=include_archived,
                include_subagents=include_subagents,
                exclude_ids=exclude_ids,
                alias="s",
            )
            s_title_c = _col(s_cols, "title", prefix="s.", fallback="''")
            s_src_c = _col(s_cols, "source", prefix="s.", fallback="''")
            s_cwd_c = _col(s_cols, "cwd", prefix="s.")
            s_repo_c = _col(s_cols, "git_repo_root", prefix="s.")
            s_arch_c = _col(s_cols, "archived", prefix="s.", fallback="0")
            m_tname_c = _col(m_cols, "tool_name", prefix="m.")
            m_tcalls_c = _col(m_cols, "tool_calls", prefix="m.")

            # Route A: search inside one specific session (enforces ALL session-level filters!)
            if session_id is not None:
                scoped_where = ["s.id = ?", *s_where]
                s_row = conn.execute(
                    f"SELECT s.id, {s_title_c}, {s_src_c}, {s_cwd_c}, {s_repo_c}, {s_arch_c} "
                    f"FROM sessions s WHERE {' AND '.join(scoped_where)}",
                    [session_id, *s_params],
                ).fetchone()
                if s_row is None:
                    return [], warnings
                title = (s_row[1] or "").strip()
                origin_src = s_row[2] or ""
                ws_list = list(dict.fromkeys(x for x in (s_row[4], s_row[3]) if x))
                archived = bool(s_row[5])
                role_sql = " AND m.role = ?" if role_filter != "all" else ""
                sql_params: List[Any] = [session_id]
                if role_filter != "all":
                    sql_params.append(role_filter)
                cur = conn.execute(
                    f"""
                    SELECT m.id, m.role, m.content, {m_tname_c}, {m_tcalls_c}, m.timestamp
                    FROM messages m
                    WHERE m.session_id = ? AND {vis_sql}{role_sql}
                    ORDER BY m.id DESC
                    """,
                    sql_params,
                )
                max_h = 1 if dedupe_by_session else limit
                hits: List[Dict[str, Any]] = []
                for mid, role, content, tool_name, tool_calls, ts in cur:
                    flat = _flatten_hermes_content(content)
                    hay = f"{flat}\n{tool_name or ''}\n{tool_calls or ''}"
                    if _matches_all_terms(hay, terms):
                        hits.append({
                            "source": source_id,
                            "session_id": session_id,
                            "title": title,
                            "message_id": int(mid),
                            "anchor_kind": "message",
                            "role": str(role),
                            "tool_name": tool_name or None,
                            "timestamp": format_iso_utc(ts),
                            "workspace": ws_list,
                            "archived": archived,
                            "origin_source": origin_src or None,
                            "snippet": _make_excerpt(flat or tool_name or "", terms),
                            "_sort_ts": float(ts or 0.0),
                            "_demoted": origin_src in DEFAULT_DEMOTED_HERMES_SOURCES,
                        })
                        if len(hits) >= max_h:
                            break
                return hits, warnings

            has_fts = _table_exists(conn, "messages_fts")
            has_trigram = _table_exists(conn, "messages_fts_trigram")
            is_cjk = _has_cjk(query)
            all_ge_3 = all(len(t) >= 3 for t in terms)
            needs_literal_verify = any(_term_needs_literal_check(t) for t in terms)

            role_where = ["m.role = ?"] if role_filter != "all" else []
            role_params = [role_filter] if role_filter != "all" else []
            scan_cap = max(limit * 15, 250)
            results: List[Dict[str, Any]] = []
            fts_attempted = False
            fts_failed_reason: Optional[str] = None
            hit_scan_cap = False

            def _run_fts(table_name: str, fts_expr: str, *, exclude_demoted: bool = False) -> Tuple[List[Dict[str, Any]], bool]:
                nonlocal hit_scan_cap
                extra_where = list(s_where)
                extra_params = list(s_params)
                if exclude_demoted and "source" in s_cols and DEFAULT_DEMOTED_HERMES_SOURCES:
                    ph = ",".join("?" for _ in DEFAULT_DEMOTED_HERMES_SOURCES)
                    extra_where.append(f"COALESCE(s.source, '') NOT IN ({ph})")
                    extra_params.extend(DEFAULT_DEMOTED_HERMES_SOURCES)
                where_all = [f"{table_name} MATCH ?", vis_sql, *extra_where, *role_where]
                params_all: List[Any] = [fts_expr, *extra_params, *role_params, scan_cap]
                sql = f"""
                    SELECT m.id, m.session_id, m.role, m.timestamp, {m_tname_c},
                           m.content, {m_tcalls_c},
                           snippet({table_name}, 0, '>>>', '<<<', '...', 24),
                           {s_title_c}, {s_src_c}, {s_cwd_c}, {s_repo_c}, {s_arch_c}
                    FROM {table_name}
                    JOIN messages m ON m.id = {table_name}.rowid
                    JOIN sessions s ON s.id = m.session_id
                    WHERE {' AND '.join(where_all)}
                    ORDER BY {table_name}.rowid DESC
                    LIMIT ?
                """
                rows_found: List[Dict[str, Any]] = []
                raw_count = 0
                for r in conn.execute(sql, params_all):
                    raw_count += 1
                    mid, sid, role, ts, tname, content, tcalls, snip, title, origin_src, cwd, repo_root, archived = r
                    if needs_literal_verify:
                        flat = _flatten_hermes_content(content)
                        hay = f"{flat}\n{tname or ''}\n{tcalls or ''}"
                        if not _matches_all_terms(hay, terms):
                            continue
                        display_snip = _make_excerpt(flat or tname or "", terms)
                    else:
                        display_snip = truncate_text(re.sub(r"\s+", " ", (snip or "")).strip(), 280)
                    ws_list = list(dict.fromkeys(x for x in (repo_root, cwd) if x))
                    rows_found.append({
                        "source": source_id,
                        "session_id": str(sid),
                        "title": (title or "").strip(),
                        "message_id": int(mid),
                        "anchor_kind": "message",
                        "role": str(role),
                        "tool_name": tname or None,
                        "timestamp": format_iso_utc(ts),
                        "workspace": ws_list,
                        "archived": bool(archived),
                        "origin_source": origin_src or None,
                        "snippet": display_snip,
                        "_sort_ts": float(ts or 0.0),
                        "_demoted": (origin_src or "") in DEFAULT_DEMOTED_HERMES_SOURCES,
                    })
                if raw_count >= scan_cap:
                    hit_scan_cap = True
                return rows_found, raw_count >= scan_cap

            def _run_fts_tiered(table_name: str, fts_expr: str) -> List[Dict[str, Any]]:
                # Query interactive sessions first so dense cron matches cannot crowd out scan_cap
                interactive_rows, _ = _run_fts(table_name, fts_expr, exclude_demoted=True)
                distinct_interactive = {r["session_id"] for r in interactive_rows}
                if len(distinct_interactive) >= limit:
                    return interactive_rows
                # Only pull demoted (cron) hits when interactive hits are fewer than requested limit
                all_rows, _ = _run_fts(table_name, fts_expr, exclude_demoted=False)
                seen_mids = {r["message_id"] for r in interactive_rows}
                for r in all_rows:
                    if r["message_id"] not in seen_mids:
                        interactive_rows.append(r)
                return interactive_rows

            # Route B: CJK with all terms >= 3 chars -> trigram index (excluding tool-only queries)
            if is_cjk and all_ge_3 and has_trigram and role_filter != "tool":
                tri_expr = _build_fts5_query(terms, trigram=True)
                if tri_expr:
                    fts_attempted = True
                    try:
                        results.extend(_run_fts_tiered("messages_fts_trigram", tri_expr))
                    except sqlite3.Error as exc:
                        fts_failed_reason = f"messages_fts_trigram query failed ({exc})"
                    if fts_failed_reason is None and role_filter == "all":
                        warnings.append({
                            "source": source_id,
                            "reason": "CJK trigram index excludes tool output rows; use role='tool' to scan recent tool outputs",
                        })

            # Route C: Non-CJK -> word FTS5, with trigram fallback on 0 hits
            elif not is_cjk and has_fts:
                fts_expr = _build_fts5_query(terms, trigram=False)
                if fts_expr:
                    fts_attempted = True
                    try:
                        results.extend(_run_fts_tiered("messages_fts", fts_expr))
                    except sqlite3.Error as exc:
                        fts_failed_reason = f"messages_fts query failed ({exc})"
                if not results and fts_failed_reason is None and has_trigram and all_ge_3 and role_filter != "tool":
                    tri_expr = _build_fts5_query(terms, trigram=True)
                    if tri_expr:
                        fts_attempted = True
                        try:
                            results.extend(_run_fts_tiered("messages_fts_trigram", tri_expr))
                        except sqlite3.Error as exc:
                            fts_failed_reason = f"messages_fts_trigram query failed ({exc})"

            # Route D: Bounded fallback when FTS unavailable, failed, un-indexable (e.g. short CJK / symbol-only / tool CJK)
            need_bounded_fallback = (
                fts_failed_reason is not None
                or not fts_attempted
            )
            eff = "COALESCE(s.last_activity_at, s.started_at)" if "last_activity_at" in s_cols else "s.started_at"

            if need_bounded_fallback:
                # 1) Title match across all filtered sessions (ONLY when role_filter == 'all')
                if role_filter == "all" and "title" in s_cols:
                    title_clauses = ["s.title LIKE ? ESCAPE '\\'" for _ in terms]
                    t_params = [_like_pattern(t) for t in terms]
                    w_title = [*s_where, *title_clauses]
                    where_clause = " AND ".join(w_title) if w_title else "1=1"
                    sql_title = f"""
                        SELECT s.id, s.title, {s_src_c}, {s_cwd_c}, {s_repo_c}, {s_arch_c}, {eff}
                        FROM sessions s
                        WHERE {where_clause}
                        ORDER BY {eff} DESC
                        LIMIT ?
                    """
                    for sid, title, origin_src, cwd, repo_root, archived, eff_ts in conn.execute(
                        sql_title, [*s_params, *t_params, limit * 2]
                    ):
                        ws_list = list(dict.fromkeys(x for x in (repo_root, cwd) if x))
                        results.append({
                            "source": source_id,
                            "session_id": str(sid),
                            "title": (title or "").strip(),
                            "message_id": None,
                            "anchor_kind": "title",
                            "role": "title",
                            "tool_name": None,
                            "timestamp": format_iso_utc(eff_ts),
                            "workspace": ws_list,
                            "archived": bool(archived),
                            "origin_source": origin_src or None,
                            "snippet": _make_excerpt(title or "", terms),
                            "_sort_ts": float(eff_ts or 0.0),
                            "_demoted": (origin_src or "") in DEFAULT_DEMOTED_HERMES_SOURCES,
                        })

                # 2) Bounded recent-session message scan (handles \x00json: structured content + tool_name + tool rows!)
                w_recent = " WHERE " + " AND ".join(s_where) if s_where else ""
                recent_rows = conn.execute(
                    f"""
                    SELECT s.id, {s_title_c} AS title,
                           {s_src_c} AS origin_src,
                           {s_cwd_c} AS cwd,
                           {s_repo_c} AS repo_root,
                           {s_arch_c} AS archived
                    FROM sessions s
                    {w_recent}
                    ORDER BY {eff} DESC
                    LIMIT ?
                    """,
                    [*s_params, HERMES_FALLBACK_SESSION_CAP],
                ).fetchall()
                recent_map = {str(r[0]): r for r in recent_rows}
                if recent_map:
                    sid_list = list(recent_map.keys())
                    sid_ph = ",".join("?" for _ in sid_list)
                    role_restrict = role_where if role_where else ["m.role IN ('user', 'assistant', 'tool')"]
                    role_cond = " AND ".join(role_restrict)
                    # Pre-filter in SQL by LIKE on content/tool_name OR NUL-prefixed structured JSON (\x00json:)
                    first_pat = _like_pattern(terms[0])
                    if "tool_name" in m_cols:
                        pre_cond = (
                            "(m.content LIKE ? ESCAPE '\\' OR m.tool_name LIKE ? ESCAPE '\\' "
                            "OR substr(CAST(m.content AS BLOB), 1, 6) = X'006A736F6E3A')"
                        )
                        pre_params: List[Any] = [first_pat, first_pat]
                    else:
                        pre_cond = (
                            "(m.content LIKE ? ESCAPE '\\' "
                            "OR substr(CAST(m.content AS BLOB), 1, 6) = X'006A736F6E3A')"
                        )
                        pre_params = [first_pat]
                    sql_recent_msgs = f"""
                        SELECT m.id, m.session_id, m.role, m.timestamp,
                               {m_tname_c}, m.content, {m_tcalls_c}
                        FROM messages m
                        WHERE m.session_id IN ({sid_ph})
                          AND {vis_sql}
                          AND {role_cond}
                          AND {pre_cond}
                    """
                    # Stream rows with a bounded cap so large sessions never exhaust memory
                    matched_heap: List[Tuple[int, Dict[str, Any]]] = []
                    scanned_rows = 0
                    for mid, sid, role, ts, tname, content, tcalls in conn.execute(
                        sql_recent_msgs, [*sid_list, *role_params, *pre_params]
                    ):
                        scanned_rows += 1
                        if scanned_rows > HERMES_FALLBACK_MSG_SCAN_CAP:
                            warnings.append({
                                "source": source_id,
                                "reason": f"Fallback message scan hit cap ({HERMES_FALLBACK_MSG_SCAN_CAP} candidate rows)",
                            })
                            break
                        flat = _flatten_hermes_content(content)
                        hay = f"{flat}\n{tname or ''}\n{tcalls or ''}"
                        if not _matches_all_terms(hay, terms):
                            continue
                        sid_str = str(sid)
                        _, title, origin_src, cwd, repo_root, archived = recent_map[sid_str]
                        ws_list = list(dict.fromkeys(x for x in (repo_root, cwd) if x))
                        matched_heap.append((
                            int(mid),
                            {
                                "source": source_id,
                                "session_id": sid_str,
                                "title": (title or "").strip(),
                                "message_id": int(mid),
                                "anchor_kind": "message",
                                "role": str(role),
                                "tool_name": tname or None,
                                "timestamp": format_iso_utc(ts),
                                "workspace": ws_list,
                                "archived": bool(archived),
                                "origin_source": origin_src or None,
                                "snippet": _make_excerpt(flat or tname or "", terms),
                                "_sort_ts": float(ts or 0.0),
                                "_demoted": (origin_src or "") in DEFAULT_DEMOTED_HERMES_SOURCES,
                            },
                        ))
                    matched_heap.sort(key=lambda pair: pair[0], reverse=True)
                    results.extend(item for _, item in matched_heap[:scan_cap])

                if fts_failed_reason:
                    reason = f"{fts_failed_reason}; fell back to bounded scan of newest {HERMES_FALLBACK_SESSION_CAP} sessions"
                elif is_cjk and not all_ge_3:
                    reason = (
                        f"Short (<3 char) CJK query scanned session titles (role=all) + messages in newest "
                        f"{HERMES_FALLBACK_SESSION_CAP} sessions (use >=3 CJK chars for full trigram index)"
                    )
                else:
                    reason = f"Used bounded scan of newest {HERMES_FALLBACK_SESSION_CAP} sessions (FTS not applicable for this query)"
                warnings.append({"source": source_id, "reason": reason})

            # Supplement with title matches ONLY when role_filter == 'all' and FTS returned fewer than limit distinct interactive sessions
            distinct_interactive = {r["session_id"] for r in results if not r["_demoted"]}
            if not need_bounded_fallback and role_filter == "all" and "title" in s_cols and len(distinct_interactive) < limit:
                existing_sids = {r["session_id"] for r in results}
                title_clauses = ["s.title LIKE ? ESCAPE '\\'" for _ in terms]
                t_params = [_like_pattern(t) for t in terms]
                w_title = [*s_where, *title_clauses]
                where_title = " AND ".join(w_title) if w_title else "1=1"
                sql_title = f"""
                    SELECT s.id, s.title, {s_src_c}, {s_cwd_c}, {s_repo_c}, {s_arch_c}, {eff}
                    FROM sessions s
                    WHERE {where_title}
                    ORDER BY {eff} DESC
                    LIMIT ?
                """
                for sid, title, origin_src, cwd, repo_root, archived, eff_ts in conn.execute(
                    sql_title, [*s_params, *t_params, limit]
                ):
                    sid_str = str(sid)
                    if sid_str in existing_sids:
                        continue
                    ws_list = list(dict.fromkeys(x for x in (repo_root, cwd) if x))
                    results.append({
                        "source": source_id,
                        "session_id": sid_str,
                        "title": (title or "").strip(),
                        "message_id": None,
                        "anchor_kind": "title",
                        "role": "title",
                        "tool_name": None,
                        "timestamp": format_iso_utc(eff_ts),
                        "workspace": ws_list,
                        "archived": bool(archived),
                        "origin_source": origin_src or None,
                        "snippet": _make_excerpt(title or "", terms),
                        "_sort_ts": float(eff_ts or 0.0),
                        "_demoted": (origin_src or "") in DEFAULT_DEMOTED_HERMES_SOURCES,
                    })

            if hit_scan_cap and len({r["session_id"] for r in results}) < limit:
                warnings.append({
                    "source": source_id,
                    "reason": f"FTS candidate scan reached cap ({scan_cap} rows); narrow query or time window for older matches",
                })

            results.sort(key=lambda r: (1 if r["_demoted"] else 0, -r["_sort_ts"]))
            if dedupe_by_session:
                deduped: List[Dict[str, Any]] = []
                seen: set[str] = set()
                for r in results:
                    if r["session_id"] in seen:
                        continue
                    seen.add(r["session_id"])
                    deduped.append(r)
                results = deduped
            return results[:limit], warnings
    except Exception as exc:
        warnings.append({"source": source_id, "reason": f"Search failed on {db_path}: {exc}"})
        return [], warnings


def _read_hermes_session(
    profile: Dict[str, Any],
    session_id: str,
    *,
    mode: str,
    anchor_id: Optional[int],
    window: int,
    offset: int,
    limit: int,
    include_tool_calls: bool,
    include_tool_outputs: bool,
    include_thinking: bool,
    include_compacted: bool,
    max_chars_per_message: int,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, str]]]:
    warnings: List[Dict[str, str]] = []
    source_id = profile["source_id"]
    db_path: Path = profile["db_path"]
    if not db_path.is_file():
        warnings.append({"source": source_id, "reason": f"state.db not found: {db_path}"})
        return None, warnings

    try:
        with contextlib.closing(_open_sqlite_ro(db_path)) as conn:
            if not _table_exists(conn, "sessions") or not _table_exists(conn, "messages"):
                warnings.append({"source": source_id, "reason": "sessions/messages tables missing"})
                return None, warnings
            s_cols = _table_columns(conn, "sessions")
            m_cols = _table_columns(conn, "messages")

            eff_expr = "COALESCE(last_activity_at, started_at)" if "last_activity_at" in s_cols else "started_at"
            s_fields = ", ".join([
                "id",
                _col(s_cols, "title", fallback="''"),
                _col(s_cols, "source", fallback="''"),
                _col(s_cols, "started_at"),
                eff_expr,
                _col(s_cols, "cwd"),
                _col(s_cols, "git_branch"),
                _col(s_cols, "git_repo_root"),
                _col(s_cols, "archived", fallback="0"),
                _col(s_cols, "parent_session_id"),
                _col(s_cols, "end_reason"),
                _col(s_cols, "model"),
            ])
            s_row = conn.execute(
                f"SELECT {s_fields} FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if s_row is None:
                return None, warnings

            child_ids: List[str] = []
            if "parent_session_id" in s_cols:
                child_filter = " AND COALESCE(hidden, 0) = 0" if "hidden" in s_cols else ""
                child_ids = [
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT id FROM sessions WHERE parent_session_id = ?{child_filter} ORDER BY started_at ASC LIMIT 20",
                        (session_id,),
                    ).fetchall()
                ]

            ws_list = list(dict.fromkeys(x for x in (s_row[7], s_row[5]) if x))
            meta = {
                "source": source_id,
                "session_id": str(s_row[0]),
                "title": (s_row[1] or "").strip(),
                "origin_source": s_row[2] or None,
                "started_at": format_iso_utc(s_row[3]),
                "updated_at": format_iso_utc(s_row[4]),
                "workspace": ws_list,
                "git_branch": s_row[6] or None,
                "archived": bool(s_row[8]),
                "parent_session_id": s_row[9] or None,
                "child_session_ids": child_ids,
                "end_reason": s_row[10] or None,
                "model": s_row[11] or None,
            }

            vis_parts: List[str] = []
            if include_compacted and "active" in m_cols and "compacted" in m_cols:
                vis_parts.append("(active = 1 OR compacted = 1)")
            elif "active" in m_cols:
                vis_parts.append("active = 1")
            if "display_kind" in m_cols:
                vis_parts.append("COALESCE(display_kind, '') != 'hidden'")
            if not include_tool_outputs:
                vis_parts.append("role != 'tool'")
            vis_sql = (" AND " + " AND ".join(vis_parts)) if vis_parts else ""

            reason_col = (
                "COALESCE(reasoning_content, reasoning)"
                if ("reasoning_content" in m_cols and "reasoning" in m_cols)
                else (_col(m_cols, "reasoning_content") if "reasoning_content" in m_cols else _col(m_cols, "reasoning"))
            )
            m_fields = ", ".join([
                "id",
                "role",
                "content",
                _col(m_cols, "tool_name"),
                _col(m_cols, "tool_calls"),
                "timestamp",
                _col(m_cols, "compacted", fallback="0"),
                reason_col if include_thinking else "NULL",
            ])
            cur = conn.execute(
                f"SELECT {m_fields} FROM messages WHERE session_id = ?{vis_sql} ORDER BY id ASC",
                (session_id,),
            )

            messages: List[Dict[str, Any]] = []
            for mid, role, content, tool_name, tool_calls, ts, compacted, reasoning in cur:
                role_str = str(role or "")
                flat = _flatten_hermes_content(content).strip()
                tcs, tcs_omitted = _summarize_hermes_tool_calls(tool_calls) if (include_tool_calls and tool_calls) else ([], 0)
                think = (str(reasoning).strip() if (include_thinking and reasoning) else "")
                if not flat and not tcs and not think:
                    continue
                item: Dict[str, Any] = {
                    "id": int(mid),
                    "role": role_str,
                    "timestamp": format_iso_utc(ts),
                    "content": flat,
                }
                if tool_name:
                    item["tool_name"] = str(tool_name)
                if tcs:
                    item["tool_calls"] = tcs
                if tcs_omitted:
                    item["tool_calls_omitted"] = tcs_omitted
                if compacted:
                    item["compacted"] = True
                if think:
                    item["thinking"] = think
                messages.append(item)

            sliced, slice_meta = _slice_messages(
                messages,
                mode=mode,
                anchor_id=anchor_id,
                window=window,
                offset=offset,
                limit=limit,
                max_chars_per_message=max_chars_per_message,
            )
            return {
                "session": meta,
                "total_messages": len(messages),
                **slice_meta,
                "messages": sliced,
            }, warnings
    except Exception as exc:
        warnings.append({"source": source_id, "reason": f"Failed to read session {session_id}: {exc}"})
        return None, warnings


# ---------------------------------------------------------------------------
# Slicing & unified per-message budget
# ---------------------------------------------------------------------------

def _apply_message_budget(msg: Dict[str, Any], cap: int) -> Dict[str, Any]:
    """Enforce a unified character budget across content, tool_calls, and thinking."""
    remaining = cap

    if "content" in msg and isinstance(msg["content"], str):
        # Reserve room if tool_calls or thinking are also present
        has_extra = bool(msg.get("tool_calls")) or bool(msg.get("thinking"))
        content_cap = max(60, int(cap * 0.7)) if has_extra else cap
        msg["content"] = truncate_text(msg["content"], min(remaining, content_cap))
        remaining = max(0, remaining - len(msg["content"]))

    if "tool_calls" in msg and isinstance(msg["tool_calls"], list):
        kept_tcs: List[Dict[str, Any]] = []
        omitted = int(msg.get("tool_calls_omitted") or 0)
        for tc in msg["tool_calls"]:
            if remaining <= 24:
                omitted += 1
                continue
            name = truncate_text(str(tc.get("name") or "tool"), min(60, remaining))
            rem_for_args = max(0, remaining - len(name) - 8)
            args_prev = truncate_text(str(tc.get("args_preview") or ""), min(160, rem_for_args)) if rem_for_args >= 12 else ""
            kept_tcs.append({"name": name, "args_preview": args_prev})
            remaining = max(0, remaining - len(name) - len(args_prev) - 8)
        if kept_tcs:
            msg["tool_calls"] = kept_tcs
        else:
            msg.pop("tool_calls", None)
        if omitted:
            msg["tool_calls_omitted"] = omitted

    if "thinking" in msg and isinstance(msg["thinking"], str):
        if remaining >= 24:
            msg["thinking"] = truncate_text(msg["thinking"], min(remaining, 1200))
        else:
            msg.pop("thinking", None)

    return msg


def _slice_messages(
    messages: List[Dict[str, Any]],
    *,
    mode: str,
    anchor_id: Optional[int],
    window: int,
    offset: int,
    limit: int,
    max_chars_per_message: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    total = len(messages)
    m = (mode or "head_tail").strip().lower()
    if m not in ("head_tail", "head", "tail", "range", "around"):
        raise ValueError(f"Invalid read mode {mode!r}. Expected 'head_tail', 'head', 'tail', 'range', or 'around'")
    if m == "around" and anchor_id is None:
        raise ValueError("anchor_id is required when mode='around'")

    cap = max(MIN_CHARS_PER_MESSAGE, min(MAX_CHARS_PER_MESSAGE, int(max_chars_per_message)))
    lim = max(1, min(MAX_READ_LIMIT, int(limit)))
    off = max(0, int(offset))
    win = max(1, min(MAX_WINDOW, int(window)))

    selected: List[Dict[str, Any]] = []
    meta: Dict[str, Any] = {"mode": m, "returned_messages": 0, "omitted_middle": 0}

    if total == 0:
        return [], meta

    if m == "around":
        anchor_idx: Optional[int] = None
        for i, msg in enumerate(messages):
            if msg.get("id") == anchor_id:
                anchor_idx = i
                break
        if anchor_idx is None:
            anchor_idx = min(range(total), key=lambda i: abs(int(messages[i].get("id", 0)) - int(anchor_id)))
            meta["anchor_exact_match"] = False
            meta["requested_anchor_id"] = anchor_id
            meta["nearest_anchor_id"] = messages[anchor_idx].get("id")
        else:
            meta["anchor_exact_match"] = True
        max_return = min(lim, MAX_READ_LIMIT, 2 * win + 1)
        # Center around anchor_idx while strictly respecting max_return
        before_budget = (max_return - 1) // 2
        after_budget = (max_return - 1) - before_budget
        start = max(0, anchor_idx - before_budget)
        end = min(total, anchor_idx + after_budget + 1)
        # Reallocate unused side capacity within the window while keeping <= max_return
        shortfall = max_return - (end - start)
        if shortfall > 0:
            if start > 0:
                shift = min(shortfall, start, max(0, anchor_idx - start + win))
                start -= shift
                shortfall -= shift
            if shortfall > 0 and end < total:
                shift = min(shortfall, total - end)
                end += shift
        meta["slice_start_index"] = start
        meta["slice_end_index"] = end - 1
        for i in range(start, end):
            copy_msg = copy.deepcopy(messages[i])
            if i == anchor_idx:
                copy_msg["is_anchor"] = True
            selected.append(copy_msg)
    elif m in ("head", "range"):
        start = min(off, total)
        end = min(total, start + lim)
        meta["slice_start_index"] = start
        meta["slice_end_index"] = max(start, end - 1) if end > start else start
        selected = [copy.deepcopy(x) for x in messages[start:end]]
    elif m == "tail":
        end = max(0, total - off)
        start = max(0, end - lim)
        meta["slice_start_index"] = start
        meta["slice_end_index"] = max(start, end - 1) if end > start else start
        selected = [copy.deepcopy(x) for x in messages[start:end]]
    else:
        meta["mode"] = "head_tail"
        if total <= lim:
            selected = [copy.deepcopy(x) for x in messages]
            meta["head_count"] = total
            meta["tail_count"] = 0
        elif lim == 1:
            selected = [copy.deepcopy(messages[-1])]
            meta["omitted_middle"] = total - 1
            meta["head_count"] = 0
            meta["tail_count"] = 1
        elif lim == 2:
            selected = [copy.deepcopy(messages[0]), copy.deepcopy(messages[-1])]
            meta["omitted_middle"] = total - 2
            meta["head_count"] = 1
            meta["tail_count"] = 1
        else:
            head_n = max(1, min(lim // 3, 6))
            tail_n = lim - head_n
            selected = [copy.deepcopy(x) for x in messages[:head_n]] + [copy.deepcopy(x) for x in messages[-tail_n:]]
            meta["omitted_middle"] = total - head_n - tail_n
            meta["head_count"] = head_n
            meta["tail_count"] = tail_n

    selected = [_apply_message_budget(msg, cap) for msg in selected]
    meta["returned_messages"] = len(selected)
    return selected, meta


# ---------------------------------------------------------------------------
# Unified public query API
# ---------------------------------------------------------------------------

def list_sessions(
    *,
    source: str = "all",
    limit: int = 20,
    offset: int = 0,
    since: Optional[Any] = None,
    until: Optional[Any] = None,
    workspace: Optional[str] = None,
    title_contains: Optional[str] = None,
    include_archived: Optional[bool] = None,
    include_subagents: Optional[bool] = None,
    exclude_session_ids: Optional[Sequence[str]] = None,
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    since_ts, until_ts = parse_time_range(since, until)
    config, resolved_path, cfg_err, cfg_warnings = load_config(config_path)
    warnings: List[Dict[str, str]] = list(cfg_warnings)
    if cfg_err:
        warnings.append({"source": "config", "reason": cfg_err})

    lim = max(1, min(MAX_LIST_LIMIT, int(limit)))
    off = max(0, int(offset))
    exclude_set = {str(x).strip() for x in (exclude_session_ids or []) if str(x).strip()}

    include_agy, hermes_profiles, src_warnings = _resolve_target_sources(config, source)
    warnings.extend(src_warnings)

    agy_cfg = config.get("agy") if isinstance(config.get("agy"), dict) else {}
    hermes_cfg = config.get("hermes") if isinstance(config.get("hermes"), dict) else {}
    hidden_sources = tuple(str(x) for x in (hermes_cfg.get("hidden_sources") if isinstance(hermes_cfg.get("hidden_sources"), list) else DEFAULT_HIDDEN_HERMES_SOURCES))

    items: List[Dict[str, Any]] = []
    queried_sources: List[str] = []

    if include_agy:
        agy_dir, agy_dir_err = resolve_agy_app_data_dir(config)
        if agy_dir_err or agy_dir is None:
            warnings.append({"source": "agy", "reason": agy_dir_err or "Invalid AGY app_data_dir"})
        else:
            queried_sources.append("agy")
            agy_arch = bool(agy_cfg.get("include_archived_by_default", False)) if include_archived is None else bool(include_archived)
            agy_sub = (not bool(agy_cfg.get("exclude_subagents_by_default", True))) if include_subagents is None else bool(include_subagents)
            agy_rows, _fts_map, agy_warns = _load_agy_metadata_map(
                agy_dir,
                include_archived=agy_arch,
                include_subagents=agy_sub,
                since_ts=since_ts,
                until_ts=until_ts,
                workspace=workspace,
                title_contains=title_contains,
                exclude_ids=exclude_set,
            )
            items.extend(agy_rows)
            warnings.extend(agy_warns)

    fetch_per_profile = off + lim
    h_arch = bool(hermes_cfg.get("include_archived_by_default", False)) if include_archived is None else bool(include_archived)
    h_sub = False if include_subagents is None else bool(include_subagents)

    for prof in hermes_profiles:
        queried_sources.append(prof["source_id"])
        h_rows, h_warns = _list_hermes_profile_sessions(
            prof,
            hidden_sources=hidden_sources,
            limit=fetch_per_profile,
            since_ts=since_ts,
            until_ts=until_ts,
            workspace=workspace,
            title_contains=title_contains,
            include_archived=h_arch,
            include_subagents=h_sub,
            exclude_ids=exclude_set,
        )
        items.extend(h_rows)
        warnings.extend(h_warns)

    items.sort(key=lambda r: r.get("_sort_ts", 0.0), reverse=True)
    paged = items[off : off + lim]
    for it in paged:
        it.pop("_sort_ts", None)

    return {
        "queried_sources": queried_sources,
        "offset": off,
        "limit": lim,
        "returned": len(paged),
        "sessions": paged,
        "warnings": warnings,
        "config_path": str(resolved_path),
    }


def search_sessions(
    *,
    query: str,
    source: str = "all",
    session_id: Optional[str] = None,
    limit: int = 15,
    since: Optional[Any] = None,
    until: Optional[Any] = None,
    workspace: Optional[str] = None,
    role: str = "all",
    include_archived: Optional[bool] = None,
    include_subagents: Optional[bool] = None,
    dedupe_by_session: Optional[bool] = None,
    exclude_session_ids: Optional[Sequence[str]] = None,
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    q = (query or "").strip()
    if not q:
        raise ValueError("query must be a non-empty string")
    role_norm = (role or "all").strip().lower()
    if role_norm not in ("all", "user", "assistant", "tool"):
        raise ValueError(f"Invalid role '{role}'. Expected 'all', 'user', 'assistant', or 'tool'")
    since_ts, until_ts = parse_time_range(since, until)

    config, resolved_path, cfg_err, cfg_warnings = load_config(config_path)
    warnings: List[Dict[str, str]] = list(cfg_warnings)
    if cfg_err:
        warnings.append({"source": "config", "reason": cfg_err})

    lim = max(1, min(MAX_SEARCH_LIMIT, int(limit)))
    exclude_set = {str(x).strip() for x in (exclude_session_ids or []) if str(x).strip()}
    dedupe = (session_id is None) if dedupe_by_session is None else bool(dedupe_by_session)

    include_agy, hermes_profiles, src_warnings = _resolve_target_sources(config, source)
    warnings.extend(src_warnings)

    agy_cfg = config.get("agy") if isinstance(config.get("agy"), dict) else {}
    hermes_cfg = config.get("hermes") if isinstance(config.get("hermes"), dict) else {}
    hidden_sources = tuple(str(x) for x in (hermes_cfg.get("hidden_sources") if isinstance(hermes_cfg.get("hidden_sources"), list) else DEFAULT_HIDDEN_HERMES_SOURCES))

    hits: List[Dict[str, Any]] = []
    queried_sources: List[str] = []

    if include_agy:
        agy_dir, agy_dir_err = resolve_agy_app_data_dir(config)
        if agy_dir_err or agy_dir is None:
            warnings.append({"source": "agy", "reason": agy_dir_err or "Invalid AGY app_data_dir"})
        else:
            queried_sources.append("agy")
            agy_arch = bool(agy_cfg.get("include_archived_by_default", False)) if include_archived is None else bool(include_archived)
            agy_sub = (not bool(agy_cfg.get("exclude_subagents_by_default", True))) if include_subagents is None else bool(include_subagents)
            a_hits, a_warns = _search_agy(
                agy_dir,
                q,
                session_id=session_id,
                limit=lim,
                since_ts=since_ts,
                until_ts=until_ts,
                workspace=workspace,
                role_filter=role_norm,
                include_archived=agy_arch,
                include_subagents=agy_sub,
                dedupe_by_session=dedupe,
                exclude_ids=exclude_set,
            )
            hits.extend(a_hits)
            warnings.extend(a_warns)

    h_arch = bool(hermes_cfg.get("include_archived_by_default", False)) if include_archived is None else bool(include_archived)
    h_sub = False if include_subagents is None else bool(include_subagents)

    for prof in hermes_profiles:
        queried_sources.append(prof["source_id"])
        h_hits, h_warns = _search_hermes_profile(
            prof,
            q,
            hidden_sources=hidden_sources,
            session_id=session_id,
            limit=lim,
            since_ts=since_ts,
            until_ts=until_ts,
            workspace=workspace,
            role_filter=role_norm,
            include_archived=h_arch,
            include_subagents=h_sub,
            dedupe_by_session=dedupe,
            exclude_ids=exclude_set,
        )
        hits.extend(h_hits)
        warnings.extend(h_warns)

    hits.sort(key=lambda r: (1 if r.get("_demoted") else 0, -float(r.get("_sort_ts", 0.0))))
    final_hits = hits[:lim]
    for h in final_hits:
        h.pop("_sort_ts", None)
        h.pop("_demoted", None)

    return {
        "query": q,
        "queried_sources": queried_sources,
        "session_id": session_id,
        "returned": len(final_hits),
        "hits": final_hits,
        "warnings": warnings,
        "config_path": str(resolved_path),
    }


def read_session(
    *,
    session_id: str,
    source: Optional[str] = None,
    mode: str = "head_tail",
    anchor_id: Optional[int] = None,
    window: int = 6,
    offset: int = 0,
    limit: int = 20,
    include_tool_calls: bool = True,
    include_tool_outputs: bool = False,
    include_thinking: bool = False,
    include_full: bool = False,
    include_compacted: bool = True,
    max_chars_per_message: int = DEFAULT_CHARS_PER_MESSAGE,
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    sid = (session_id or "").strip()
    if not sid:
        raise ValueError("session_id is required")
    m = (mode or "head_tail").strip().lower()
    if m not in ("head_tail", "head", "tail", "range", "around"):
        raise ValueError(f"Invalid read mode {mode!r}. Expected 'head_tail', 'head', 'tail', 'range', or 'around'")
    if m == "around" and anchor_id is None:
        raise ValueError("anchor_id is required when mode='around'")

    config, resolved_path, cfg_err, cfg_warnings = load_config(config_path)
    warnings: List[Dict[str, str]] = list(cfg_warnings)
    if cfg_err:
        warnings.append({"source": "config", "reason": cfg_err})

    include_agy, hermes_profiles, src_warnings = _resolve_target_sources(config, source or "all")
    warnings.extend(src_warnings)

    matches: List[Dict[str, Any]] = []
    if include_agy:
        agy_dir, agy_dir_err = resolve_agy_app_data_dir(config)
        if agy_dir_err or agy_dir is None:
            warnings.append({"source": "agy", "reason": agy_dir_err or "Invalid AGY app_data_dir"})
        else:
            res, a_warns = _read_agy_session(
                agy_dir,
                sid,
                mode=m,
                anchor_id=anchor_id,
                window=window,
                offset=offset,
                limit=limit,
                include_tool_calls=include_tool_calls,
                include_tool_outputs=bool(include_tool_outputs),
                include_thinking=include_thinking,
                include_full=include_full,
                max_chars_per_message=max_chars_per_message,
            )
            warnings.extend(a_warns)
            if res is not None:
                matches.append(res)

    for prof in hermes_profiles:
        res, h_warns = _read_hermes_session(
            prof,
            sid,
            mode=m,
            anchor_id=anchor_id,
            window=window,
            offset=offset,
            limit=limit,
            include_tool_calls=include_tool_calls,
            include_tool_outputs=bool(include_tool_outputs),
            include_thinking=include_thinking,
            include_compacted=include_compacted,
            max_chars_per_message=max_chars_per_message,
        )
        warnings.extend(h_warns)
        if res is not None:
            matches.append(res)

    if not matches:
        return {
            "found": False,
            "session_id": sid,
            "source": source or "all",
            "warnings": warnings,
            "config_path": str(resolved_path),
        }

    if len(matches) > 1:
        warnings.append({
            "source": "multi",
            "reason": f"Session {sid} found in multiple sources ({[m['session']['source'] for m in matches]}); returning first. Specify source explicitly to disambiguate.",
        })

    chosen = matches[0]
    return {
        "found": True,
        **chosen,
        "warnings": warnings,
        "config_path": str(resolved_path),
    }


# ---------------------------------------------------------------------------
# Compact Markdown formatters for LLM / CLI display
# ---------------------------------------------------------------------------

def format_sources_markdown(data: Dict[str, Any]) -> str:
    lines = [
        "### Session History Sources",
        f"- **Config**: `{data['config_path']}` ({'loaded' if data['config_exists'] else 'not created yet; using defaults'})",
    ]
    if data.get("config_error"):
        lines.append(f"- **Config Warning**: {data['config_error']}")
    agy = data["agy"]
    agy_state = f"available ({agy.get('mode')})" if agy["available"] else f"unavailable ({agy.get('error') or 'disabled'})"
    lines.append(
        f"- **`agy`**: {agy_state} | dir=`{agy['app_data_dir']}` | "
        f"conversations={agy['conversation_count']} | fts={agy['has_fts']}"
    )
    if agy["available"] and agy.get("error"):
        lines.append(f"  - Note: {agy['error']}")
    profs = data.get("hermes_profiles") or []
    if not profs:
        lines.append("- **Hermes profiles**: none configured (add profiles to local `config.json` to enable Hermes recall)")
    else:
        for p in profs:
            st = "available" if p["available"] else f"unavailable ({p.get('error') or 'disabled'})"
            meta = f"sessions={p['session_count']}, size={p['db_size_mb']}MB, fts={p['has_fts']}, trigram={p['has_trigram']}" if p["available"] else f"db=`{p['db_path']}`"
            lines.append(f"- **`{p['source']}`**: {st} | {meta}")
    for w in data.get("warnings") or []:
        lines.append(f"- **Warning** (`{w['source']}`): {w['reason']}")
    return "\n".join(lines)


def format_list_markdown(data: Dict[str, Any]) -> str:
    lines = [
        f"### Sessions ({data['returned']} returned; sources: {', '.join(data['queried_sources']) or 'none'})"
    ]
    for s in data.get("sessions") or []:
        title = s.get("title") or "(untitled)"
        ts = s.get("updated_at") or s.get("started_at") or "unknown"
        ws = ", ".join(s.get("workspace") or [])
        count_part = (
            f"steps={s['step_count']}" if "step_count" in s and s["step_count"] is not None
            else (f"msgs={s['message_count']}" if s.get("message_count") is not None else "")
        )
        flags = []
        if s.get("archived"):
            flags.append("archived")
        if s.get("pinned"):
            flags.append("pinned")
        if s.get("git_branch"):
            flags.append(f"branch:{s['git_branch']}")
        flag_str = f" [{' '.join(flags)}]" if flags else ""
        ws_str = f" | ws: `{ws}`" if ws else ""
        lines.append(f"- **[{s['source']}]** `{s['session_id']}` | {ts} | {title}{flag_str} ({count_part}){ws_str}")
        if s.get("preview") and s["preview"] != title:
            lines.append(f"  > {s['preview']}")
    if not data.get("sessions"):
        lines.append("_No matching sessions found._")
    for w in data.get("warnings") or []:
        lines.append(f"- **Note** (`{w['source']}`): {w['reason']}")
    return "\n".join(lines)


def format_search_markdown(data: Dict[str, Any]) -> str:
    lines = [
        f"### Search `{data['query']}` ({data['returned']} hits; sources: {', '.join(data['queried_sources']) or 'none'})"
    ]
    for h in data.get("hits") or []:
        title = h.get("title") or "(untitled)"
        if h.get("message_id") is not None:
            anchor = f" #{h['message_id']}"
        elif h.get("step_range"):
            anchor = f" (steps {h['step_range'][0]}-{h['step_range'][1]}, chunk)"
        else:
            anchor = ""
        ts = h.get("timestamp") or "unknown"
        lines.append(f"- **[{h['source']}]** `{h['session_id']}`{anchor} ({h['role']}, {ts}) — {title}")
        if h.get("snippet"):
            lines.append(f"  > {h['snippet']}")
    if not data.get("hits"):
        lines.append("_No matching messages found._")
    for w in data.get("warnings") or []:
        lines.append(f"- **Note** (`{w['source']}`): {w['reason']}")
    return "\n".join(lines)


def format_read_markdown(data: Dict[str, Any]) -> str:
    if not data.get("found"):
        lines = [f"Session `{data['session_id']}` not found in `{data['source']}`."]
        for w in data.get("warnings") or []:
            lines.append(f"- **Note** (`{w['source']}`): {w['reason']}")
        return "\n".join(lines)

    s = data["session"]
    lines = [
        f"### [{s['source']}] `{s['session_id']}` — {s.get('title') or '(untitled)'}",
        f"- **Updated**: {s.get('updated_at') or 'unknown'} | **Mode**: `{data['mode']}` | "
        f"**Showing**: {data['returned_messages']}/{data['total_messages']} messages",
    ]
    if data.get("anchor_exact_match") is False:
        lines.append(
            f"- **Anchor Note**: exact anchor `#{data.get('requested_anchor_id')}` not in filtered messages; "
            f"showing nearest message `#{data.get('nearest_anchor_id')}`"
        )
    if s.get("workspace"):
        lines.append(f"- **Workspace**: `{', '.join(s['workspace'])}`")
    if s.get("parent_session_id"):
        lines.append(f"- **Parent session**: `{s['parent_session_id']}`")
    if s.get("child_session_ids"):
        lines.append(f"- **Child sessions**: {', '.join(f'`{c}`' for c in s['child_session_ids'])}")
    if data.get("transcript_source"):
        lines.append(f"- **Transcript**: `{data['transcript_source']}`")

    omitted = int(data.get("omitted_middle") or 0)
    head_count = int(data.get("head_count") or 0)
    for idx, msg in enumerate(data.get("messages") or []):
        if omitted > 0 and idx == head_count:
            lines.append(f"\n--- _{omitted} middle messages omitted (use mode='range' or mode='around')_ ---\n")
        anchor_mark = (
            " **[NEAREST ANCHOR]**" if (msg.get("is_anchor") and data.get("anchor_exact_match") is False)
            else (" **[ANCHOR]**" if msg.get("is_anchor") else "")
        )
        t_mark = f" ({msg['tool_name']})" if msg.get("tool_name") else ""
        trunc_mark = " [source-truncated]" if msg.get("truncated_in_source") else ""
        lines.append(f"\n#### #{msg['id']} `{msg['role']}`{t_mark} ({msg.get('timestamp') or ''}){anchor_mark}{trunc_mark}")
        if msg.get("content"):
            lines.append(msg["content"])
        if msg.get("tool_calls"):
            tc_lines = [f"  - `{tc['name']}({tc['args_preview']})`" for tc in msg["tool_calls"]]
            if msg.get("tool_calls_omitted"):
                tc_lines.append(f"  - _({msg['tool_calls_omitted']} more tool calls omitted)_")
            lines.append("Tool calls:\n" + "\n".join(tc_lines))
        elif msg.get("tool_calls_omitted"):
            lines.append(f"Tool calls: _({msg['tool_calls_omitted']} omitted due to message budget)_")
        if msg.get("thinking"):
            lines.append(f"<thinking>\n{msg['thinking']}\n</thinking>")

    for w in data.get("warnings") or []:
        lines.append(f"\n- **Note** (`{w['source']}`): {w['reason']}")
    return "\n".join(lines)
