#!/usr/bin/env python3
"""Standalone CLI for querying Antigravity and configured Hermes session history."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from session_history_core import (  # noqa: E402
    DEFAULT_CHARS_PER_MESSAGE,
    _PROFILE_NAME_RE,
    format_list_markdown,
    format_read_markdown,
    format_search_markdown,
    format_sources_markdown,
    inspect_sources,
    list_sessions,
    load_config,
    read_session,
    resolve_config_path,
    resolve_hermes_profiles,
    save_config,
    search_sessions,
)


def _emit(data: Dict[str, Any], markdown: str, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(markdown)


def _cmd_config(args: argparse.Namespace, cfg_path: Optional[Path]) -> int:
    config, path, err, cfg_warnings = load_config(cfg_path)
    want_write = bool(
        args.add_hermes_profile
        or args.remove_hermes_profile
        or args.set_hermes_root
        or args.set_agy_dir
    )

    # Never overwrite an existing unreadable or corrupt config.json
    if err is not None:
        print(f"Error: {err}", file=sys.stderr)
        if want_write:
            print("Refusing to overwrite existing corrupt/unreadable config file; fix or back it up first.", file=sys.stderr)
        return 2

    _, prof_warnings = resolve_hermes_profiles(config)
    all_cfg_warnings = [*cfg_warnings, *prof_warnings]
    if want_write and all_cfg_warnings:
        for w in all_cfg_warnings:
            print(f"Error: {w['reason']}", file=sys.stderr)
        print("Refusing to write config while existing config contains invalid fields; fix them first.", file=sys.stderr)
        return 2

    changed = False
    hermes_cfg = config.get("hermes")
    if not isinstance(hermes_cfg, dict):
        print("Error: existing config 'hermes' section is not an object.", file=sys.stderr)
        return 2
    profiles = hermes_cfg.get("profiles")
    if not isinstance(profiles, list):
        print("Error: existing config 'hermes.profiles' is not a list.", file=sys.stderr)
        return 2

    if args.set_hermes_root:
        hermes_cfg["root_dir"] = args.set_hermes_root
        changed = True

    if args.set_agy_dir:
        agy_cfg = config.get("agy")
        if not isinstance(agy_cfg, dict):
            print("Error: existing config 'agy' section is not an object.", file=sys.stderr)
            return 2
        agy_cfg["app_data_dir"] = args.set_agy_dir
        changed = True

    if args.add_hermes_profile:
        name = args.add_hermes_profile.strip()
        if not _PROFILE_NAME_RE.match(name):
            print(f"Error: invalid profile name: {name!r}", file=sys.stderr)
            return 2
        entry: Dict[str, Any] = {"name": name, "enabled": True}
        if args.profile_home:
            entry["home"] = args.profile_home
        if args.profile_db:
            entry["db_path"] = args.profile_db
        updated = False
        new_profiles: List[Any] = []
        for item in hermes_cfg["profiles"]:
            item_name = item.strip() if isinstance(item, str) else str((item or {}).get("name") or "").strip()
            if item_name == name:
                new_profiles.append(entry)
                updated = True
            else:
                new_profiles.append(item)
        if not updated:
            new_profiles.append(entry)
        hermes_cfg["profiles"] = new_profiles
        changed = True

    if args.remove_hermes_profile:
        target = args.remove_hermes_profile.strip()
        kept = [
            item for item in hermes_cfg["profiles"]
            if (item.strip() if isinstance(item, str) else str((item or {}).get("name") or "").strip()) != target
        ]
        if len(kept) != len(hermes_cfg["profiles"]):
            hermes_cfg["profiles"] = kept
            changed = True

    if changed:
        try:
            saved = save_config(config, path)
        except OSError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"config_path": str(saved), "config": config}, ensure_ascii=False, indent=2))
        else:
            print(f"Updated config: {saved}")
            print(json.dumps(config, ensure_ascii=False, indent=2))
        return 0

    payload = {"config_path": str(path), "exists": path.is_file(), "config": config, "warnings": cfg_warnings}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Config path: {path} ({'exists' if path.is_file() else 'not created yet'})")
        print(json.dumps(config, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="session_history",
        description="Read-only query CLI for Antigravity and configured Hermes session histories.",
    )
    parser.add_argument("--config", help="Override path to local config.json")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("sources", help="Inspect configured history sources and availability")

    p_list = sub.add_parser("list", help="List recent historical sessions")
    p_list.add_argument("--source", default="all", help="all | agy | hermes | hermes:<profile>")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--offset", type=int, default=0)
    p_list.add_argument("--since", help="Relative ('24h', '7d', '2w') or ISO date/datetime (UTC)")
    p_list.add_argument("--until", help="Relative or ISO date/datetime (UTC)")
    p_list.add_argument("--workspace", help="Literal substring filter on workspace/cwd/git repo")
    p_list.add_argument("--title", dest="title_contains", help="Literal substring filter on title/preview")
    p_list.add_argument("--include-archived", action="store_true", default=None)
    p_list.add_argument("--include-subagents", action="store_true", default=None)
    p_list.add_argument("--exclude", action="append", default=[], help="Session ID to exclude")

    p_search = sub.add_parser("search", help="Search messages across historical sessions")
    p_search.add_argument("query", help="Search keywords or quoted phrases")
    p_search.add_argument("--source", default="all", help="all | agy | hermes | hermes:<profile>")
    p_search.add_argument("--session-id", help="Scope search inside a single session")
    p_search.add_argument("--limit", type=int, default=15)
    p_search.add_argument("--since", help="Relative ('24h', '7d', '2w') or ISO date/datetime (UTC)")
    p_search.add_argument("--until", help="Relative or ISO date/datetime (UTC)")
    p_search.add_argument("--workspace", help="Literal substring filter on workspace/cwd/git repo")
    p_search.add_argument("--role", default="all", choices=["all", "user", "assistant", "tool"])
    p_search.add_argument("--include-archived", action="store_true", default=None)
    p_search.add_argument("--include-subagents", action="store_true", default=None)
    p_search.add_argument("--no-dedupe", action="store_true", help="Do not deduplicate hits by session")
    p_search.add_argument("--dedupe", action="store_true", help="Explicitly deduplicate hits by session")
    p_search.add_argument("--exclude", action="append", default=[], help="Session ID to exclude")

    p_read = sub.add_parser("read", help="Read messages from a specific session")
    p_read.add_argument("session_id", help="Session or conversation ID")
    p_read.add_argument("--source", help="agy | hermes:<profile> (auto-resolved if omitted)")
    p_read.add_argument("--mode", default="head_tail", choices=["head_tail", "head", "tail", "range", "around"])
    p_read.add_argument("--anchor-id", type=int, help="Message ID / step_index for mode=around")
    p_read.add_argument("--window", type=int, default=6)
    p_read.add_argument("--offset", type=int, default=0)
    p_read.add_argument("--limit", type=int, default=20)
    p_read.add_argument("--no-tool-calls", action="store_true")
    p_read.add_argument("--include-tool-outputs", action="store_true", default=False)
    p_read.add_argument("--include-thinking", action="store_true")
    p_read.add_argument("--include-full", action="store_true")
    p_read.add_argument("--no-compacted", action="store_true")
    p_read.add_argument("--max-chars", type=int, default=DEFAULT_CHARS_PER_MESSAGE)

    p_cfg = sub.add_parser("config", help="View or update local plugin config.json")
    mx = p_cfg.add_mutually_exclusive_group()
    mx.add_argument("--add-hermes-profile", help="Add or update a Hermes profile name")
    mx.add_argument("--remove-hermes-profile", help="Remove a Hermes profile by name")
    p_cfg.add_argument("--profile-home", help="Optional explicit Hermes profile directory")
    p_cfg.add_argument("--profile-db", help="Optional explicit state.db path")
    p_cfg.add_argument("--set-hermes-root", help="Set default Hermes root directory (default ~/.hermes)")
    p_cfg.add_argument("--set-agy-dir", help="Set Antigravity app_data_dir (default ~/.gemini/antigravity)")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg_path = resolve_config_path(args.config) if args.config else None

    try:
        if args.command == "sources":
            data = inspect_sources(cfg_path)
            _emit(data, format_sources_markdown(data), args.json)
            return 0
        if args.command == "list":
            data = list_sessions(
                source=args.source,
                limit=args.limit,
                offset=args.offset,
                since=args.since,
                until=args.until,
                workspace=args.workspace,
                title_contains=args.title_contains,
                include_archived=args.include_archived,
                include_subagents=args.include_subagents,
                exclude_session_ids=args.exclude,
                config_path=cfg_path,
            )
            _emit(data, format_list_markdown(data), args.json)
            return 0
        if args.command == "search":
            dedupe = False if args.no_dedupe else (True if args.dedupe else None)
            data = search_sessions(
                query=args.query,
                source=args.source,
                session_id=args.session_id,
                limit=args.limit,
                since=args.since,
                until=args.until,
                workspace=args.workspace,
                role=args.role,
                include_archived=args.include_archived,
                include_subagents=args.include_subagents,
                dedupe_by_session=dedupe,
                exclude_session_ids=args.exclude,
                config_path=cfg_path,
            )
            _emit(data, format_search_markdown(data), args.json)
            return 0
        if args.command == "read":
            data = read_session(
                session_id=args.session_id,
                source=args.source,
                mode=args.mode,
                anchor_id=args.anchor_id,
                window=args.window,
                offset=args.offset,
                limit=args.limit,
                include_tool_calls=not args.no_tool_calls,
                include_tool_outputs=args.include_tool_outputs,
                include_thinking=args.include_thinking,
                include_full=args.include_full,
                include_compacted=not args.no_compacted,
                max_chars_per_message=args.max_chars,
                config_path=cfg_path,
            )
            _emit(data, format_read_markdown(data), args.json)
            return 0 if data.get("found") else 1
        if args.command == "config":
            return _cmd_config(args, cfg_path)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
