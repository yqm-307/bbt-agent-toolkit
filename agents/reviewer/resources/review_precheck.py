#!/usr/bin/env python3
"""Read-only, repo-agnostic Stage-0 mechanical pre-screen for code reviews.

Zero third-party dependencies (Python 3.10+ stdlib + git). Safe across machines,
repositories, and harnesses:
  1. Pins exact candidate snapshot (resolved base..head SHAs, staged index, or
     worktree) with a verifiable content fingerprint checked before & after run.
  2. Runs built-in zero-trust mechanical checks (whitespace, conflict markers,
     UTF-8 encoding, binary/large-file inventory) without executing target repo code.
  3. Reads root & ancestor AGENTS.md from the EXACT target snapshot (not disk
     when reviewing committed/staged snapshots) to surface two-hop design docs
     and static lint script hints (discovery only, never auto-executed).
  4. Runs external read-only linters ONLY when explicitly authorized by the
     trusted caller via --lint or --lint-spec, enforcing strict snapshot-surface
     matching, tamper protection, and fail-closed noise filtering.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import subprocess
import sys
from typing import Any

MAX_DOC_SCAN_BYTES = 256 * 1024
MAX_TEXT_CHECK_BYTES = 1024 * 1024
MAX_DIAG_LINES = 40
MAX_NOISE_SAMPLES = 5

MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
BACKTICK_PATH_RE = re.compile(
    r"`([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+\.(?:md|toml|yaml|yml|json))`"
)
BACKTICK_DIR_RE = re.compile(
    r"`([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+/)`"
)
LINT_HINT_RE = re.compile(
    r"`([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+\.(?:py|sh|mjs|js))`"
)
DIAG_PATH_RE = re.compile(
    r"(?:^|[\s'\"(\[])([^\s'\"()\[\]:<>|*?]+(?:/[^\s'\"()\[\]:<>|*?]+)*\.[A-Za-z0-9_+\-]+)(?::(\d+))?"
)
CONFLICT_LINE_RE = re.compile(rb"^(?:<{7}\s|={7}$|>{7}\s)")

# Narrow allowlist of benign summary/header lines permitted alongside pure
# baseline-noise diagnostics when classifying failed_baseline_noise_only.
BENIGN_SUMMARY_RE = re.compile(
    r"^(?:"
    r"={3,}|-{3,}|"
    r"\d+\s+(?:issues?|warnings?|errors?|problems?|files?)\s+(?:found|checked|failed|warned)\.?|"
    r"(?:Found|Checked|Total)\s+\d+\s+(?:issues?|warnings?|errors?|files?)\.?|"
    r"(?:FAIL|WARN|OK|PASS|SKIP)\s*:\s*\d+|"
    r"结果\s*[:：]\s*(?:PASS(?:（warn 不阻断）)?|FAIL(?:（有硬错，见上）)?)"
    r")$",
    re.IGNORECASE,
)

MAX_STREAM_HASH_BYTES = 16 * 1024 * 1024

PRIORITY_DOC_KEYWORDS = (
    "architecture",
    "engineering",
    "design",
    "review",
    "development",
    "constraint",
    "convention",
    "dependenc",
    "layout",
    "terminology",
    "policy",
    "contract",
    "schema",
    "boundary",
    "security",
)


class PrecheckError(RuntimeError):
    """Raised when CLI arguments, git state, or paths are invalid."""


def _validate_ref(ref: str, label: str) -> str:
    if not ref or ref.startswith("-") or any(ch in ref for ch in ("\0", "\n", "\r")):
        raise PrecheckError(f"invalid git ref for {label}: {ref!r}")
    return ref


def _run_git(
    root: Path,
    args: list[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
        capture_output=True,
    )
    if check and proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise PrecheckError(f"git {' '.join(args)} failed: {msg or f'exit {proc.returncode}'}")
    return proc


def _resolve_repo_root(raw_root: Path) -> Path:
    resolved = raw_root.resolve()
    if not resolved.is_dir():
        raise PrecheckError(f"repository path does not exist: {raw_root}")
    proc = _run_git(resolved, ["rev-parse", "--show-toplevel"])
    top = proc.stdout.decode("utf-8", errors="replace").strip()
    if not top:
        raise PrecheckError(f"not inside a git repository: {raw_root}")
    return Path(top).resolve()


def _parse_name_status_z(raw: bytes) -> list[dict[str, str]]:
    tokens = raw.split(b"\0")
    entries: list[dict[str, str]] = []
    idx = 0
    while idx < len(tokens):
        status_b = tokens[idx]
        idx += 1
        if not status_b:
            continue
        status = status_b.decode("utf-8", errors="replace")
        if not status:
            continue
        code = status[0]
        if code in ("R", "C"):
            if idx + 1 >= len(tokens):
                break
            old_path = tokens[idx].decode("utf-8", errors="replace")
            new_path = tokens[idx + 1].decode("utf-8", errors="replace")
            idx += 2
            entries.append({"status": status, "path": new_path, "old_path": old_path})
        else:
            if idx >= len(tokens):
                break
            path = tokens[idx].decode("utf-8", errors="replace")
            idx += 1
            entries.append({"status": status, "path": path})
    return entries


def _parse_nul_paths(raw: bytes) -> list[str]:
    return [
        tok.decode("utf-8", errors="replace")
        for tok in raw.split(b"\0")
        if tok
    ]


def _normalize_git_path(raw: str) -> str | None:
    """Normalize a literal repo-relative file path without stripping '#' or '?'."""
    if not raw or "\0" in raw or "\n" in raw or "\r" in raw:
        return None
    cleaned = raw.replace("\\", "/")
    if cleaned.startswith(("/", "~")):
        return None
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    pure = PurePosixPath(cleaned)
    if pure.is_absolute() or ".." in pure.parts:
        return None
    norm = pure.as_posix()
    return None if norm in ("", ".") else norm


def _normalize_markdown_ref(raw: str) -> str | None:
    """Normalize a Markdown link/backtick reference (stripping #anchor and ?query)."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    cleaned = cleaned.split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned or "://" in cleaned or cleaned.startswith(("mailto:", "/", "~")):
        return None
    return _normalize_git_path(cleaned)


def _to_repo_rel_path(root: Path, raw: str) -> str | None:
    """Normalize a repo-relative or repo-contained absolute path to POSIX relative form."""
    cleaned = raw.strip().strip("'\"")
    if not cleaned:
        return None
    posix_root = root.resolve().as_posix().rstrip("/")
    cleaned_posix = cleaned.replace("\\", "/")
    if cleaned_posix == posix_root:
        return None
    if cleaned_posix.startswith(posix_root + "/"):
        cleaned_posix = cleaned_posix[len(posix_root) + 1 :]
    return _normalize_git_path(cleaned_posix)


def _safe_read_regular_file(
    root: Path,
    rel_path: str,
    *,
    max_bytes: int,
) -> tuple[bytes | None, str | None, int]:
    """Read a repo-contained regular file without following symlinks."""
    norm = _normalize_git_path(rel_path)
    if norm is None:
        return None, "invalid_path", 0

    parts = PurePosixPath(norm).parts

    if os.name == "posix" and hasattr(os, "O_DIRECTORY"):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        nonblock = getattr(os, "O_NONBLOCK", 0)

        cur_fd: int | None = None
        try:
            cur_fd = os.open(str(root), dir_flags)
            for seg in parts[:-1]:
                nxt = os.open(seg, dir_flags | nofollow, dir_fd=cur_fd)
                os.close(cur_fd)
                cur_fd = nxt
            leaf_fd = os.open(parts[-1], os.O_RDONLY | nofollow | nonblock, dir_fd=cur_fd)
            try:
                st = os.fstat(leaf_fd)
                if not stat.S_ISREG(st.st_mode):
                    return None, "non_regular", 0
                size = int(st.st_size)
                if size > max_bytes:
                    return None, "too_large", size
                chunks: list[bytes] = []
                remaining = max_bytes + 1
                while remaining > 0:
                    buf = os.read(leaf_fd, min(65536, remaining))
                    if not buf:
                        break
                    chunks.append(buf)
                    remaining -= len(buf)
                data = b"".join(chunks)
                if len(data) > max_bytes:
                    return None, "too_large", len(data)
                return data, None, size
            finally:
                os.close(leaf_fd)
        except FileNotFoundError:
            return None, "missing", 0
        except NotADirectoryError:
            return None, "non_regular", 0
        except OSError as exc:
            if exc.errno == getattr(os, "ELOOP", 40):
                return None, "symlink", 0
            return None, f"os_error:{exc.errno}", 0
        finally:
            if cur_fd is not None:
                try:
                    os.close(cur_fd)
                except OSError:
                    pass

    cur = root.resolve()
    for seg in parts:
        cur = cur / seg
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return None, "missing", 0
        except OSError as exc:
            return None, f"os_error:{exc.errno}", 0
        if stat.S_ISLNK(st.st_mode):
            return None, "symlink", 0
    if not stat.S_ISREG(st.st_mode):
        return None, "non_regular", 0
    size = int(st.st_size)
    if size > max_bytes:
        return None, "too_large", size
    try:
        data = cur.read_bytes()
    except OSError as exc:
        return None, f"os_error:{exc.errno}", 0
    if len(data) > max_bytes:
        return None, "too_large", len(data)
    return data, None, size


def _read_git_blob(
    root: Path,
    rev_spec: str,
    *,
    max_bytes: int,
) -> tuple[bytes | None, str | None, int]:
    size_proc = _run_git(root, ["cat-file", "-s", rev_spec], check=False)
    if size_proc.returncode != 0:
        return None, "missing_blob", 0
    try:
        size = int(size_proc.stdout.decode("ascii", errors="replace").strip())
    except ValueError:
        size = 0
    if size > max_bytes:
        return None, "too_large", size
    data_proc = _run_git(root, ["cat-file", "blob", rev_spec], check=False)
    if data_proc.returncode != 0:
        return None, "read_error", size
    return data_proc.stdout, None, len(data_proc.stdout)


def _git_ls_tree_mode(root: Path, ref: str, rel_path: str) -> str | None:
    proc = _run_git(root, ["ls-tree", ref, "--", rel_path], check=False)
    if proc.returncode != 0:
        return None
    lines = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()
    if not lines:
        return None
    return lines[0].split(" ", 1)[0]


def _git_index_mode(root: Path, rel_path: str) -> str | None:
    proc = _run_git(root, ["ls-files", "--stage", "--", rel_path], check=False)
    if proc.returncode != 0:
        return None
    lines = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()
    if not lines:
        return None
    return lines[0].split(" ", 1)[0]


def _read_snapshot_file(
    root: Path,
    snapshot: dict[str, Any],
    rel_path: str,
    *,
    max_bytes: int,
) -> tuple[bytes | None, str | None, int]:
    """Read a file strictly from the selected candidate snapshot (committed/staged/worktree)."""
    mode = snapshot["mode"]
    norm = _normalize_git_path(rel_path)
    if norm is None:
        return None, "invalid_path", 0
    if mode == "committed":
        head_sha = snapshot["head_sha"]
        gmode = _git_ls_tree_mode(root, head_sha, norm)
        if gmode is None:
            return None, "missing", 0
        if gmode == "160000":
            return None, "gitlink", 0
        if gmode == "120000":
            return None, "symlink", 0
        return _read_git_blob(root, f"{head_sha}:{norm}", max_bytes=max_bytes)
    if mode == "staged":
        gmode = _git_index_mode(root, norm)
        if gmode is None:
            return None, "missing", 0
        if gmode == "160000":
            return None, "gitlink", 0
        if gmode == "120000":
            return None, "symlink", 0
        return _read_git_blob(root, f":{norm}", max_bytes=max_bytes)
    return _safe_read_regular_file(root, norm, max_bytes=max_bytes)


def _stream_file_sha256(root: Path, rel_path: str) -> tuple[bytes | None, str | None, int]:
    """Stream-hash a repo-contained regular file up to MAX_STREAM_HASH_BYTES using safe O_NOFOLLOW FD open."""
    norm = _normalize_git_path(rel_path)
    if norm is None:
        return None, "invalid_path", 0
    parts = PurePosixPath(norm).parts
    if os.name == "posix" and hasattr(os, "O_DIRECTORY"):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        nonblock = getattr(os, "O_NONBLOCK", 0)
        cur_fd: int | None = None
        try:
            cur_fd = os.open(str(root), dir_flags)
            for seg in parts[:-1]:
                nxt = os.open(seg, dir_flags | nofollow, dir_fd=cur_fd)
                os.close(cur_fd)
                cur_fd = nxt
            leaf_fd = os.open(parts[-1], os.O_RDONLY | nofollow | nonblock, dir_fd=cur_fd)
            try:
                st = os.fstat(leaf_fd)
                if not stat.S_ISREG(st.st_mode):
                    return None, "non_regular", 0
                size = int(st.st_size)
                if size > MAX_STREAM_HASH_BYTES:
                    return None, "too_large", size
                h = hashlib.sha256()
                total = 0
                while True:
                    buf = os.read(leaf_fd, 65536)
                    if not buf:
                        break
                    total += len(buf)
                    if total > MAX_STREAM_HASH_BYTES:
                        return None, "too_large", total
                    h.update(buf)
                return h.digest(), None, total
            finally:
                os.close(leaf_fd)
        except FileNotFoundError:
            return None, "missing", 0
        except NotADirectoryError:
            return None, "non_regular", 0
        except OSError as exc:
            if exc.errno == getattr(os, "ELOOP", 40):
                return None, "symlink", 0
            return None, f"os_error:{exc.errno}", 0
        finally:
            if cur_fd is not None:
                try:
                    os.close(cur_fd)
                except OSError:
                    pass

    data, tag, size = _safe_read_regular_file(root, norm, max_bytes=MAX_STREAM_HASH_BYTES)
    if tag is None and data is not None:
        return hashlib.sha256(data).digest(), None, size
    return None, tag, size


def _compute_candidate_fingerprint(root: Path, snapshot: dict[str, Any]) -> str:
    """Compute a reproducible SHA-256 fingerprint of the exact candidate content."""
    h = hashlib.sha256()
    mode = snapshot["mode"]
    h.update(f"mode={mode}\n".encode("utf-8"))
    if mode == "committed":
        base_sha = snapshot["base_sha"]
        head_sha = snapshot["head_sha"]
        h.update(f"range={base_sha}..{head_sha}\n".encode("utf-8"))
        raw = _run_git(root, ["diff", "--raw", "-z", f"{base_sha}..{head_sha}"]).stdout
        h.update(raw)
        return h.hexdigest()[:16]

    h.update(f"head={snapshot.get('head_full') or 'unborn'}\n".encode("utf-8"))
    if mode == "staged":
        raw = _run_git(root, ["diff", "--cached", "--raw", "-z"], check=False).stdout
        h.update(raw)
        for rel in snapshot["changed_files"]:
            st = _run_git(root, ["ls-files", "--stage", "--", rel], check=False).stdout
            h.update(st)
        return h.hexdigest()[:16]

    # Worktree mode: include staged index + exact disk content hash of every changed file.
    h.update(_run_git(root, ["diff", "--cached", "--raw", "-z"], check=False).stdout)
    for rel in snapshot["changed_files"]:
        status = snapshot["changed_status"].get(rel, "")
        h.update(f"{status}\0{rel}\0".encode("utf-8"))
        if status.startswith("D"):
            continue
        digest, tag, size = _stream_file_sha256(root, rel)
        if tag is None and digest is not None:
            h.update(digest)
        else:
            h.update(f"tag={tag};size={size}\0".encode("utf-8"))
    return h.hexdigest()[:16]


def _collect_snapshot(
    root: Path,
    *,
    mode: str,
    base: str | None,
    head: str | None,
) -> dict[str, Any]:
    head_full_proc = _run_git(root, ["rev-parse", "HEAD"], check=False)
    head_full = (
        head_full_proc.stdout.decode("utf-8", errors="replace").strip()
        if head_full_proc.returncode == 0
        else None
    )
    head_sha_short = head_full[:7] if head_full else None
    branch_proc = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
    branch = (
        branch_proc.stdout.decode("utf-8", errors="replace").strip()
        if branch_proc.returncode == 0
        else None
    )

    staged: list[dict[str, str]] = []
    unstaged: list[dict[str, str]] = []
    untracked: list[str] = []
    committed: list[dict[str, str]] = []
    changed_map: dict[str, str] = {}
    worktree_dirty = False
    base_sha: str | None = None
    target_head_sha: str | None = None

    if mode == "committed":
        assert base is not None and head is not None
        base_sha = _run_git(root, ["rev-parse", f"{base}^{{commit}}"]).stdout.decode(
            "utf-8", errors="replace"
        ).strip()
        target_head_sha = _run_git(root, ["rev-parse", f"{head}^{{commit}}"]).stdout.decode(
            "utf-8", errors="replace"
        ).strip()
        diff_proc = _run_git(root, ["diff", "--name-status", "-z", f"{base_sha}..{target_head_sha}"])
        committed = _parse_name_status_z(diff_proc.stdout)
        for row in committed:
            changed_map[row["path"]] = row["status"]
        wt_status = _run_git(root, ["status", "--porcelain"], check=False)
        worktree_dirty = bool(wt_status.stdout.strip())
    elif mode == "staged":
        if head_full:
            st_proc = _run_git(root, ["diff", "--cached", "--name-status", "-z"])
            staged = _parse_name_status_z(st_proc.stdout)
        else:
            st_proc = _run_git(root, ["diff", "--cached", "--name-status", "-z", "--root"], check=False)
            staged = _parse_name_status_z(st_proc.stdout)
        for row in staged:
            changed_map[row["path"]] = row["status"]
        un_proc = _run_git(root, ["diff", "--name-status", "-z"], check=False)
        unstaged = _parse_name_status_z(un_proc.stdout)
        ut_proc = _run_git(root, ["ls-files", "--others", "--exclude-standard", "-z"], check=False)
        untracked = _parse_nul_paths(ut_proc.stdout)
        worktree_dirty = bool(unstaged or untracked)
    else:
        if head_full:
            st_proc = _run_git(root, ["diff", "--cached", "--name-status", "-z"])
            staged = _parse_name_status_z(st_proc.stdout)
        else:
            st_proc = _run_git(root, ["diff", "--cached", "--name-status", "-z", "--root"], check=False)
            staged = _parse_name_status_z(st_proc.stdout)
        un_proc = _run_git(root, ["diff", "--name-status", "-z"])
        unstaged = _parse_name_status_z(un_proc.stdout)
        ut_proc = _run_git(root, ["ls-files", "--others", "--exclude-standard", "-z"])
        untracked = _parse_nul_paths(ut_proc.stdout)
        for row in staged:
            changed_map[row["path"]] = row["status"]
        for row in unstaged:
            changed_map[row["path"]] = row["status"]
        for p in untracked:
            changed_map.setdefault(p, "??")
        worktree_dirty = bool(staged or unstaged or untracked)

    all_dirty_paths: set[str] = set(changed_map.keys())
    for args in (
        ["diff", "--cached", "--name-only", "-z"],
        ["diff", "--name-only", "-z"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        p = _run_git(root, args, check=False)
        if p.returncode == 0:
            all_dirty_paths.update(_parse_nul_paths(p.stdout))

    changed_files = sorted(changed_map.keys())
    worktree_matches_target = (
        (mode == "worktree")
        or (mode == "staged" and not worktree_dirty)
        or (mode == "committed" and not worktree_dirty and head_full == target_head_sha)
    )
    snap: dict[str, Any] = {
        "mode": mode,
        "branch": branch,
        "head": head_sha_short,
        "head_full": head_full,
        "base": base,
        "base_sha": base_sha,
        "target_head": head,
        "head_sha": target_head_sha,
        "worktree_dirty": worktree_dirty,
        "worktree_matches_target": worktree_matches_target,
        "changed_files": changed_files,
        "changed_status": changed_map,
        "staged_count": len(staged),
        "unstaged_count": len(unstaged),
        "untracked_count": len(untracked),
        "committed_count": len(committed),
        "tamper_paths": sorted(all_dirty_paths),
    }
    snap["candidate_fingerprint"] = _compute_candidate_fingerprint(root, snap)
    return snap


def _run_builtin_mechanical_checks(
    root: Path,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    mode = snapshot["mode"]
    changed_status: dict[str, str] = snapshot["changed_status"]
    whitespace_issues: list[str] = []
    encoding_issues: list[str] = []
    conflict_issues: list[str] = []
    binary_files: list[str] = []
    large_files: list[dict[str, Any]] = []
    symlink_files: list[str] = []
    uninspected_files: list[str] = []
    tool_errors: list[str] = []

    diff_check_cmds: list[list[str]] = []
    if mode == "committed":
        diff_check_cmds.append(["diff", "--check", f"{snapshot['base_sha']}..{snapshot['head_sha']}"])
    elif mode == "staged":
        diff_check_cmds.append(["diff", "--cached", "--check"])
    else:
        diff_check_cmds.append(["diff", "--cached", "--check"])
        diff_check_cmds.append(["diff", "--check"])

    seen_ws: set[str] = set()
    for cmd in diff_check_cmds:
        proc = _run_git(root, cmd, check=False)
        if proc.returncode in (1, 2):
            out = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
            for raw_line in out.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("+"):
                    continue
                if line not in seen_ws:
                    seen_ws.add(line)
                    whitespace_issues.append(line)
        elif proc.returncode != 0:
            tool_errors.append(f"git {' '.join(cmd)} exited {proc.returncode}")

    for rel_path, status in sorted(changed_status.items()):
        if status.startswith("D"):
            continue
        data, tag, size = _read_snapshot_file(
            root, snapshot, rel_path, max_bytes=MAX_TEXT_CHECK_BYTES
        )
        if tag == "gitlink":
            continue
        if tag == "symlink":
            symlink_files.append(rel_path)
            continue
        if tag == "too_large":
            large_files.append({"path": rel_path, "size_bytes": size})
            continue
        if tag is not None or data is None:
            if tag in ("missing", "non_regular"):
                uninspected_files.append(f"{rel_path} ({tag})")
            else:
                tool_errors.append(f"could not inspect {rel_path}: {tag}")
            continue

        if b"\x00" in data[:8192]:
            binary_files.append(rel_path)
            continue

        try:
            data.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            encoding_issues.append(f"{rel_path}: non-UTF-8 byte at offset {exc.start}")
            continue

        # Parity with git diff --check for untracked text files: check both trailing
        # whitespace and unresolved merge conflict markers.
        if status == "??":
            markers = 0
            first_marker_line = 1
            for lineno, bline in enumerate(data.splitlines(), 1):
                raw_no_cr = bline[:-1] if bline.endswith(b"\r") else bline
                if raw_no_cr.endswith((b" ", b"\t")):
                    item = f"{rel_path}:{lineno}: trailing whitespace."
                    if item not in seen_ws:
                        seen_ws.add(item)
                        whitespace_issues.append(item)
                if CONFLICT_LINE_RE.match(raw_no_cr):
                    markers += 1
                    if markers == 1:
                        first_marker_line = lineno
            if markers >= 3:
                conflict_issues.append(
                    f"{rel_path}:{first_marker_line}: possible unresolved merge conflict markers ({markers} lines)"
                )

    hard_errors: list[str] = []
    for item in whitespace_issues[:MAX_DIAG_LINES]:
        hard_errors.append(f"[whitespace/conflict] {item}")
    for item in encoding_issues[:MAX_DIAG_LINES]:
        hard_errors.append(f"[encoding] {item}")
    for item in conflict_issues[:MAX_DIAG_LINES]:
        hard_errors.append(f"[conflict] {item}")

    # Honest coverage: only claim global built-in coverage when no file was skipped
    # due to size/symlink/uninspected/tool error.
    full_file_scan_complete = (
        not tool_errors and not large_files and not symlink_files and not uninspected_files
    )
    machine_covered: list[str] = []
    if full_file_scan_complete:
        if not whitespace_issues and not conflict_issues:
            machine_covered.append("git_whitespace_and_conflict_markers")
        if not encoding_issues:
            machine_covered.append("changed_files_utf8_encoding")

    return {
        "hard_errors": hard_errors,
        "whitespace_count": len(whitespace_issues),
        "encoding_count": len(encoding_issues),
        "conflict_count": len(conflict_issues),
        "binary_files": binary_files,
        "large_files": large_files,
        "symlink_files": symlink_files,
        "uninspected_files": uninspected_files,
        "tool_errors": tool_errors,
        "machine_covered": machine_covered,
    }


def _discover_agents_and_design_docs(
    root: Path,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Read AGENTS.md/REVIEW.md from the EXACT candidate snapshot (never another snapshot)."""
    changed_files: list[str] = snapshot["changed_files"]
    rule_entries: list[str] = []
    candidate_rule_paths: list[str] = ["AGENTS.md", "REVIEW.md"]
    ancestor_dirs: set[str] = set()
    touched_top_dirs: set[str] = set()
    touched_tokens: set[str] = set()

    for rel in changed_files:
        pure = PurePosixPath(rel)
        if len(pure.parts) > 1:
            touched_top_dirs.add(pure.parts[0].lower())
        for part in pure.parts[:-1]:
            if len(part) >= 2:
                touched_tokens.add(part.lower())
        parent = pure.parent
        while str(parent) not in ("", "."):
            ancestor_dirs.add(parent.as_posix())
            parent = parent.parent

    for anc in sorted(ancestor_dirs):
        candidate_rule_paths.append(f"{anc}/AGENTS.md")
        candidate_rule_paths.append(f"{anc}/REVIEW.md")

    seen_rules: set[str] = set()
    referenced_docs: list[str] = []
    seen_docs: set[str] = set()
    lint_hints: list[str] = []
    seen_lint_hints: set[str] = set()

    for rel in candidate_rule_paths:
        if rel in seen_rules:
            continue
        data, tag, _ = _read_snapshot_file(root, snapshot, rel, max_bytes=MAX_DOC_SCAN_BYTES)
        if tag is not None or data is None:
            continue
        seen_rules.add(rel)
        rule_entries.append(rel)
        text = data.decode("utf-8", errors="replace")
        base_dir = PurePosixPath(rel).parent

        # Static discovery of script hints mentioned in AGENTS.md (informational ONLY, never auto-executed).
        for raw_hint in LINT_HINT_RE.findall(text):
            norm_hint = _normalize_markdown_ref(raw_hint)
            if norm_hint and norm_hint not in seen_lint_hints:
                _, htag, _ = _read_snapshot_file(root, snapshot, norm_hint, max_bytes=MAX_DOC_SCAN_BYTES)
                if htag in (None, "too_large"):
                    seen_lint_hints.add(norm_hint)
                    lint_hints.append(norm_hint)

        raw_refs: list[str] = []
        raw_refs.extend(MD_LINK_RE.findall(text))
        raw_refs.extend(BACKTICK_PATH_RE.findall(text))
        for raw_dir in BACKTICK_DIR_RE.findall(text):
            norm_dir = _normalize_markdown_ref(raw_dir)
            if norm_dir:
                for probe in ("review.md", "README.md"):
                    raw_refs.append(f"{norm_dir}/{probe}")
        for raw_ref in raw_refs:
            norm = _normalize_markdown_ref(raw_ref)
            if norm is None:
                continue
            resolved_candidates = [norm]
            if str(base_dir) not in ("", "."):
                rel_to_dir = _normalize_markdown_ref(f"{base_dir.as_posix()}/{norm}")
                if rel_to_dir and rel_to_dir not in resolved_candidates:
                    resolved_candidates.insert(0, rel_to_dir)
            for cand in resolved_candidates:
                if cand in seen_docs or cand in seen_rules:
                    break
                if not cand.endswith((".md", ".toml", ".yaml", ".yml", ".json")):
                    continue
                _, ctag, _ = _read_snapshot_file(root, snapshot, cand, max_bytes=MAX_DOC_SCAN_BYTES)
                if ctag in (None, "too_large"):
                    seen_docs.add(cand)
                    referenced_docs.append(cand)
                    break

    priority_docs: list[str] = []
    other_docs: list[str] = []
    for doc in referenced_docs:
        low = doc.lower()
        matches_touched = any(tok in low for tok in touched_top_dirs | touched_tokens)
        matches_core = any(kw in low for kw in PRIORITY_DOC_KEYWORDS)
        if matches_touched or matches_core:
            priority_docs.append(doc)
        else:
            other_docs.append(doc)

    return {
        "rule_entries": rule_entries,
        "priority_design_docs": priority_docs[:25],
        "other_indexed_docs": other_docs[:20],
        "discovered_lint_hints": lint_hints[:20],
        "touched_modules": sorted(touched_top_dirs),
    }


def _path_has_symlink_component(root: Path, rel_path: str) -> bool:
    cur = root.resolve()
    for part in PurePosixPath(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _unresolved_repo_rel(root: Path, raw: str) -> str | None:
    """Resolve raw relative to cwd/root WITHOUT following symlinks, returning repo-relative path if inside root."""
    p = Path(raw).expanduser()
    abs_unres = Path(os.path.abspath(str(p))) if p.is_absolute() else Path(os.path.abspath(str(root / p)))
    return _to_repo_rel_path(root, str(abs_unres))


def _load_caller_lint_specs(
    root: Path,
    snapshot: dict[str, Any],
    *,
    lint_spec_paths: list[str],
    cli_linters: list[str],
    default_surface: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load ONLY explicitly caller-authorized lint specs; never auto-discover executables from repo."""
    specs: list[dict[str, Any]] = []
    skipped_specs: list[dict[str, Any]] = []
    tamper_set = set(snapshot["tamper_paths"])
    py = sys.executable or "python3"
    placeholders = {
        "{python}": py,
        "{base}": snapshot.get("base_sha") or "",
        "{head}": snapshot.get("head_sha") or "",
    }

    for raw_spec_path in lint_spec_paths:
        raw_p = Path(raw_spec_path).expanduser()
        unres_abs = Path(os.path.abspath(str(raw_p)))
        unres_rel = _to_repo_rel_path(root, str(unres_abs))
        resolved_p = raw_p.resolve()
        res_rel = _to_repo_rel_path(root, str(resolved_p))

        # Check BOTH unresolved entry path (catches modified symlink!) and resolved target path.
        tampered_hits = [r for r in (unres_rel, res_rel) if r and r in tamper_set]
        if tampered_hits:
            skipped_specs.append({
                "id": f"lint_spec:{tampered_hits[0]}",
                "status": "skipped_modified_in_diff",
                "reason": f"lint spec path or symlink modified in candidate/worktree: {', '.join(dict.fromkeys(tampered_hits))}",
            })
            continue
        if unres_rel and _path_has_symlink_component(root, unres_rel):
            skipped_specs.append({
                "id": f"lint_spec:{unres_rel}",
                "status": "skipped_modified_in_diff",
                "reason": f"refusing repo-internal symlink lint-spec path: {unres_rel}",
            })
            continue
        p = resolved_p
        if not p.is_file():
            raise PrecheckError(f"--lint-spec file not found: {raw_spec_path}")
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PrecheckError(f"invalid --lint-spec JSON ({raw_spec_path}): {exc}") from exc
        raw_list = doc.get("linters") if isinstance(doc, dict) else None
        if not isinstance(raw_list, list):
            raise PrecheckError(f"--lint-spec must contain a 'linters' list: {raw_spec_path}")
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict) or not item.get("id") or not isinstance(item.get("cmd"), list):
                raise PrecheckError(f"invalid linter entry #{idx} in {raw_spec_path}")
            surface = str(item.get("surface") or "worktree")
            if surface not in ("worktree", "committed"):
                raise PrecheckError(f"invalid surface {surface!r} for linter {item['id']}")
            cmd = [placeholders.get(str(tok), str(tok)) for tok in item["cmd"]]
            specs.append({
                "id": str(item["id"]),
                "cmd": cmd,
                "surface": surface,
                "modes": tuple(item.get("modes") or (["committed"] if surface == "committed" else ["committed", "staged", "worktree"])),
                "watch_prefixes": tuple(str(w) for w in (item.get("watch_prefixes") or [])),
                "covers": [str(c) for c in (item.get("covers") or [])],
                "json_output": bool(item.get("json_output", False)),
                "require_file": str(item["require_file"]) if item.get("require_file") else None,
            })

    for raw_cli in cli_linters:
        if "=" in raw_cli:
            name, cmd_str = raw_cli.split("=", 1)
            name = name.strip() or "caller_lint"
        else:
            name, cmd_str = "caller_lint", raw_cli
        argv = [placeholders.get(tok, tok) for tok in shlex.split(cmd_str)]
        if not argv:
            raise PrecheckError(f"empty --lint command: {raw_cli!r}")
        specs.append({
            "id": name,
            "cmd": argv,
            "surface": default_surface,
            "modes": ("committed",) if default_surface == "committed" else ("committed", "staged", "worktree"),
            "watch_prefixes": (),
            "covers": [],
            "json_output": False,
            "require_file": None,
        })

    return specs, skipped_specs


def _is_tampered(
    root: Path,
    spec: dict[str, Any],
    tamper_paths: list[str],
) -> list[str]:
    hits: list[str] = []
    watch_prefixes: tuple[str, ...] = spec.get("watch_prefixes") or ()
    tamper_set = set(tamper_paths)
    for p in tamper_paths:
        for pref in watch_prefixes:
            if pref.endswith("/") and p.startswith(pref):
                hits.append(p)
                break
            if p == pref:
                hits.append(p)
                break
    for tok in spec.get("cmd") or []:
        tok_str = str(tok)
        unres_rel = _unresolved_repo_rel(root, tok_str)
        if unres_rel and unres_rel in tamper_set and unres_rel not in hits:
            hits.append(unres_rel)
        if unres_rel and _path_has_symlink_component(root, unres_rel) and unres_rel not in hits:
            hits.append(f"{unres_rel}(symlink)")
        cand_path = Path(tok_str).expanduser()
        abs_cand = cand_path if cand_path.is_absolute() else (root / cand_path)
        if abs_cand.exists():
            res_rel = _to_repo_rel_path(root, str(abs_cand.resolve()))
            if res_rel and res_rel in tamper_set and res_rel not in hits:
                hits.append(res_rel)
    return hits


def _line_matches_changed_path(norm_line: str, changed_files_desc: list[str]) -> bool:
    boundaries_before = {"", " ", "\t", "'", '"', "(", "[", ","}
    boundaries_after = {"", " ", "\t", ":", "'", '"', ")", "]", ",", ";"}
    for path in changed_files_desc:
        start = 0
        plen = len(path)
        while True:
            idx = norm_line.find(path, start)
            if idx == -1:
                break
            before = norm_line[idx - 1] if idx > 0 else ""
            after = norm_line[idx + plen] if idx + plen < len(norm_line) else ""
            if before in boundaries_before and after in boundaries_after:
                return True
            start = idx + 1
    return False


def _pack_filtered_output(
    in_diff: list[str],
    baseline_noise: list[str],
    general_lines: list[str],
) -> dict[str, Any]:
    """Compute full unattributed-error counts BEFORE truncating display samples."""
    unrecognized = [
        line for line in general_lines
        if not BENIGN_SUMMARY_RE.match(line)
    ]
    return {
        "in_diff": in_diff[:MAX_DIAG_LINES],
        "in_diff_total": len(in_diff),
        "baseline_noise_count": len(baseline_noise),
        "baseline_noise_samples": baseline_noise[:MAX_NOISE_SAMPLES],
        "general_lines": general_lines[:MAX_DIAG_LINES],
        "unrecognized_general_count": len(unrecognized),
        "first_unrecognized_general": unrecognized[0] if unrecognized else None,
    }


def _filter_linter_output(
    root: Path,
    snapshot: dict[str, Any],
    output: str,
    changed_files_set: set[str],
    *,
    is_json: bool = False,
) -> dict[str, Any]:
    in_diff: list[str] = []
    baseline_noise: list[str] = []
    general_lines: list[str] = []
    posix_root_prefix = root.resolve().as_posix().rstrip("/") + "/"
    os_root_prefix = str(root.resolve()).rstrip(os.sep) + os.sep
    changed_files_desc = sorted(changed_files_set, key=len, reverse=True)

    if is_json:
        try:
            payload = json.loads(output)
            if isinstance(payload, dict):
                candidates = payload.get("candidates") or payload.get("findings") or []
                if isinstance(candidates, list):
                    for item in candidates:
                        if not isinstance(item, dict):
                            continue
                        p = _to_repo_rel_path(root, str(item.get("path") or item.get("file") or ""))
                        line = item.get("line", "")
                        rule = item.get("review_rule") or item.get("rule") or "clue"
                        msg = str(item.get("message") or item.get("summary") or "").strip()
                        formatted = f"{p or '<unknown>'}:{line} [{rule}] {msg}".strip()
                        if p and p in changed_files_set:
                            in_diff.append(formatted)
                        elif p:
                            baseline_noise.append(formatted)
                        else:
                            general_lines.append(formatted)
                    return _pack_filtered_output(in_diff, baseline_noise, general_lines)
        except json.JSONDecodeError:
            pass

    exists_cache: dict[str, bool] = {}

    def _is_repo_path(norm_path: str, has_line_no: bool) -> bool:
        if norm_path in changed_files_set:
            return True
        if "/" not in norm_path and not has_line_no:
            return False
        cached = exists_cache.get(norm_path)
        if cached is None:
            _, tag, _ = _read_snapshot_file(root, snapshot, norm_path, max_bytes=1)
            cached = tag in (None, "too_large", "symlink")
            exists_cache[norm_path] = cached
        return cached

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        norm_line = line.replace(os_root_prefix, "").replace(posix_root_prefix, "")
        if _line_matches_changed_path(norm_line, changed_files_desc):
            in_diff.append(norm_line)
            continue
        matched_paths: list[str] = []
        for match in DIAG_PATH_RE.finditer(norm_line):
            norm = _to_repo_rel_path(root, match.group(1))
            if norm and _is_repo_path(norm, bool(match.group(2))):
                matched_paths.append(norm)
        if matched_paths:
            if any(p in changed_files_set for p in matched_paths):
                in_diff.append(norm_line)
            else:
                baseline_noise.append(norm_line)
        else:
            general_lines.append(norm_line)

    return _pack_filtered_output(in_diff, baseline_noise, general_lines)


def _classify_nonzero_linter(
    linter_id: str,
    exit_code: int,
    filtered: dict[str, Any],
) -> tuple[str, list[str], list[str]]:
    """Fail-closed classification using FULL pre-truncation counts."""
    if filtered["in_diff_total"] > 0:
        return "failed", [f"[{linter_id}] {msg}" for msg in filtered["in_diff"]], []
    if filtered["baseline_noise_count"] > 0 and filtered["unrecognized_general_count"] == 0:
        return "failed_baseline_noise_only", [], []
    summary = (
        filtered.get("first_unrecognized_general")
        or (filtered["general_lines"] or [f"exit {exit_code}"])[0]
    )
    return "failed_unattributed", [], [f"linter {linter_id} failed_unattributed (exit {exit_code}): {summary}"]


def _run_caller_linters(
    root: Path,
    snapshot: dict[str, Any],
    *,
    lint_spec_paths: list[str],
    cli_linters: list[str],
    default_surface: str,
    timeout_s: int,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str]]:
    specs, skipped_specs = _load_caller_lint_specs(
        root,
        snapshot,
        lint_spec_paths=lint_spec_paths,
        cli_linters=cli_linters,
        default_surface=default_surface,
    )
    changed_set = set(snapshot["changed_files"])
    tamper_paths = snapshot["tamper_paths"]
    results: list[dict[str, Any]] = list(skipped_specs)
    machine_covered: list[str] = []
    in_diff_failures: list[str] = []
    incomplete_checks: list[str] = [
        f"{item['id']} ({item['status']}): {item.get('reason', '')}" for item in skipped_specs
    ]

    for spec in specs:
        entry: dict[str, Any] = {
            "id": spec["id"],
            "surface": spec["surface"],
            "covers": spec["covers"],
        }
        req_file = spec.get("require_file")
        if req_file:
            _, rtag, _ = _read_snapshot_file(root, snapshot, req_file, max_bytes=MAX_TEXT_CHECK_BYTES)
            if rtag not in (None, "too_large"):
                entry["status"] = "skipped_missing_target"
                entry["reason"] = f"required file not present in snapshot: {req_file}"
                results.append(entry)
                continue

        tampered = _is_tampered(root, spec, tamper_paths)
        if tampered:
            entry["status"] = "skipped_modified_in_diff"
            entry["reason"] = f"linter or watched config modified in candidate/worktree: {', '.join(tampered[:5])}"
            results.append(entry)
            continue
        if snapshot["mode"] not in spec["modes"]:
            entry["status"] = "skipped_mode_mismatch"
            entry["reason"] = f"requires mode in {list(spec['modes'])}; current mode is {snapshot['mode']}"
            results.append(entry)
            continue
        if spec["surface"] == "worktree" and not snapshot["worktree_matches_target"]:
            entry["status"] = "skipped_surface_mismatch"
            entry["reason"] = (
                f"linter inspects working tree on disk, which diverges from target {snapshot['mode']} snapshot"
            )
            results.append(entry)
            continue

        try:
            proc = subprocess.run(
                spec["cmd"],
                cwd=root,
                capture_output=True,
                timeout=timeout_s,
            )
            combined = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
            filtered = _filter_linter_output(
                root,
                snapshot,
                combined,
                changed_set,
                is_json=bool(spec.get("json_output")),
            )
            entry["exit_code"] = proc.returncode
            entry.update(filtered)
            if proc.returncode == 0:
                entry["status"] = "passed"
                if filtered["in_diff_total"] == 0:
                    machine_covered.extend(spec["covers"])
            else:
                st, hard_errs, inc_errs = _classify_nonzero_linter(spec["id"], proc.returncode, filtered)
                entry["status"] = st
                in_diff_failures.extend(hard_errs)
                incomplete_checks.extend(inc_errs)
        except subprocess.TimeoutExpired:
            entry["status"] = "timeout"
            entry["reason"] = f"exceeded {timeout_s}s timeout"
            incomplete_checks.append(f"linter {spec['id']} timed out after {timeout_s}s")
        except OSError as exc:
            entry["status"] = "error"
            entry["reason"] = str(exc)
            incomplete_checks.append(f"linter {spec['id']} failed to start: {exc}")
        results.append(entry)

    return results, list(dict.fromkeys(machine_covered)), in_diff_failures, incomplete_checks


def _inspect_requirements(root: Path, req_paths: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in req_paths:
        p = Path(raw)
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        if not resolved.is_file():
            out.append({"input": raw, "status": "missing"})
            continue
        data = resolved.read_bytes()
        digest = hashlib.sha256(data).hexdigest()[:12]
        try:
            display = resolved.relative_to(root).as_posix()
        except ValueError:
            display = str(resolved)
        out.append({
            "input": raw,
            "path": display,
            "status": "present",
            "size_bytes": len(data),
            "sha256_12": digest,
        })
    return out


def build_report(
    root: Path,
    *,
    mode: str,
    base: str | None,
    head: str | None,
    lint_spec_paths: list[str],
    cli_linters: list[str],
    default_surface: str,
    requirements: list[str],
    linter_timeout: int,
) -> dict[str, Any]:
    snapshot = _collect_snapshot(root, mode=mode, base=base, head=head)
    builtin = _run_builtin_mechanical_checks(root, snapshot)
    docs = _discover_agents_and_design_docs(root, snapshot)
    linters, linter_covered, linter_in_diff_failures, linter_incomplete = _run_caller_linters(
        root,
        snapshot,
        lint_spec_paths=lint_spec_paths,
        cli_linters=cli_linters,
        default_surface=default_surface,
        timeout_s=linter_timeout,
    )
    req_records = _inspect_requirements(root, requirements)

    # Re-collect candidate snapshot after all checks (detects newly added untracked
    # files or mid-run edits in staged/worktree modes; committed uses pinned SHAs).
    post_snap = (
        snapshot
        if mode == "committed"
        else _collect_snapshot(root, mode=mode, base=base, head=head)
    )
    post_fingerprint = post_snap["candidate_fingerprint"]
    mutated = post_fingerprint != snapshot["candidate_fingerprint"]
    snapshot["snapshot_mutated_during_run"] = mutated

    all_hard_errors = [*builtin["hard_errors"], *linter_in_diff_failures]
    all_incomplete = [*builtin["tool_errors"], *linter_incomplete]
    if mutated:
        all_incomplete.append(
            f"candidate snapshot mutated during precheck ({snapshot['candidate_fingerprint']} -> {post_fingerprint})"
        )
    all_covered = [] if mutated else list(dict.fromkeys([*builtin["machine_covered"], *linter_covered]))

    uncovered: list[str] = []
    if not req_records:
        uncovered.append("未提供原始需求文档（--requirement）：轨 B 意图与范围收敛核验受限")
    if snapshot["mode"] == "committed" and snapshot["worktree_dirty"]:
        uncovered.append("工作区存在未提交改动，未纳入本次 base..head 预筛范围")
    for item in linters:
        st = item.get("status")
        if st in (
            "skipped_modified_in_diff",
            "skipped_mode_mismatch",
            "skipped_surface_mismatch",
            "skipped_missing_target",
            "failed_unattributed",
            "timeout",
            "error",
        ):
            uncovered.append(f"linter {item['id']} ({st}): {item.get('reason', '')}".strip())
    if builtin["large_files"]:
        uncovered.append(f"{len(builtin['large_files'])} 个超 1MiB 文件未做全文扫描（machine_covered 未声明完整覆盖）")
    if builtin["symlink_files"]:
        uncovered.append(f"{len(builtin['symlink_files'])} 个符号链接未跟踪目标内容，需人工核对")
    if builtin["uninspected_files"]:
        uncovered.append(
            f"{len(builtin['uninspected_files'])} 个候选文件无法按普通文件读取（{', '.join(builtin['uninspected_files'][:5])}）"
        )
    if docs["discovered_lint_hints"] and not linters:
        uncovered.append("已静态发现仓内脚本线索，但未收到调用方显式 --lint / --lint-spec 授权，未自动执行")

    public_snap = {
        k: v for k, v in snapshot.items() if k not in ("tamper_paths", "head_full")
    }
    return {
        "schema_version": 1,
        "snapshot": public_snap,
        "mechanical_hard_errors": all_hard_errors,
        "incomplete_checks": all_incomplete,
        "machine_covered": all_covered,
        "builtin_checks": builtin,
        "design_context": docs,
        "requirements": req_records,
        "linters": linters,
        "uncovered": uncovered,
    }


def render_markdown(report: dict[str, Any]) -> str:
    snap = report["snapshot"]
    docs = report["design_context"]
    hard = report["mechanical_hard_errors"]
    incomplete = report["incomplete_checks"]
    covered = report["machine_covered"]
    linters = report["linters"]
    reqs = report["requirements"]
    uncovered = report["uncovered"]

    lines: list[str] = [
        "# Stage 0 机械预筛与审查上下文包",
        "",
        "## 1. 候选快照",
        (
            f"- 模式：`{snap['mode']}` | 分支：`{snap.get('branch') or 'detached'}`"
            f" | HEAD：`{snap.get('head') or 'none'}`"
            f" | 指纹：`{snap['candidate_fingerprint']}`"
        ),
    ]
    if snap["mode"] == "committed":
        lines.append(
            f"- 固定提交范围：`{snap['base_sha'][:12]}..{snap['head_sha'][:12]}`"
            f"（变更文件 {len(snap['changed_files'])} 个）"
        )
    else:
        lines.append(
            f"- 变更统计：变更文件 {len(snap['changed_files'])} 个"
            f"（staged={snap['staged_count']}, unstaged={snap['unstaged_count']}, untracked={snap['untracked_count']}）"
        )
    if snap["changed_files"]:
        lines.append("- 触及模块：" + (", ".join(f"`{m}`" for m in docs["touched_modules"]) or "根级文件"))
        lines.append("- 变更文件（最多列 30 个）：")
        for f in snap["changed_files"][:30]:
            st = snap["changed_status"].get(f, "")
            lines.append(f"  - `{st}` `{f}`")
        if len(snap["changed_files"]) > 30:
            lines.append(f"  - …其余 {len(snap['changed_files']) - 30} 个文件见 JSON 输出")

    lines.extend(["", "## 2. 机械硬错（优先打回，不消耗 LLM 语义 token）"])
    if hard:
        for err in hard[:MAX_DIAG_LINES]:
            lines.append(f"- {err}")
    else:
        lines.append("- 无 diff 内机械硬错。")

    if incomplete:
        lines.extend(["", "## 2.1 检查未完成 / 不可归属失败（不得当作通过）"])
        for inc in incomplete[:MAX_DIAG_LINES]:
            lines.append(f"- {inc}")

    lines.extend(["", "## 3. 机器已覆盖项（语义轨禁止重复检查）"])
    if covered:
        lines.append("- " + ", ".join(f"`{c}`" for c in covered))
    else:
        lines.append("- 无完整覆盖项（需人工/语义核验）。")

    lines.extend(["", "## 4. 两跳规范与原需求基线（按目标快照读取）"])
    lines.append("- 规则入口：" + (", ".join(f"`{p}`" for p in docs["rule_entries"]) or "未发现 `AGENTS.md`"))
    if docs["priority_design_docs"]:
        lines.append("- 建议优先读取的设计/架构规范（按触及模块与核心关键词筛选）：")
        for p in docs["priority_design_docs"]:
            lines.append(f"  - `{p}`")
    if docs["discovered_lint_hints"]:
        lines.append("- 静态发现的仓内脚本线索（仅发现，不自动执行）：")
        for h in docs["discovered_lint_hints"]:
            lines.append(f"  - `{h}`")
    if reqs:
        lines.append("- 原需求基线：")
        for r in reqs:
            if r["status"] == "present":
                lines.append(f"  - `{r['path']}`（{r['size_bytes']}B, sha256:{r['sha256_12']}）")
            else:
                lines.append(f"  - `{r['input']}`（缺失）")
    else:
        lines.append("- 原需求基线：未提供（建议传入 `--requirement <path>` 以支撑轨 B 意图与收敛审计）")

    lines.extend(["", "## 5. 显式授权 Linter 结果与噪音过滤"])
    if linters:
        for item in linters:
            st = item["status"]
            extra = ""
            if "in_diff_total" in item:
                extra = (
                    f" | diff内命中={item['in_diff_total']}"
                    f" | 已过滤存量噪音={item['baseline_noise_count']}"
                )
            elif item.get("reason"):
                extra = f" | {item['reason']}"
            lines.append(f"- `{item['id']}`：`{st}`{extra}")
            for hit in item.get("in_diff", [])[:10]:
                lines.append(f"  - [diff内] {hit}")
    else:
        lines.append("- 未传入显式授权的 `--lint` / `--lint-spec`（仅运行了内建只读 Git 检查）。")

    lines.extend(["", "## 6. 未覆盖与限制"])
    if uncovered:
        for u in uncovered:
            lines.append(f"- {u}")
    else:
        lines.append("- 无额外预筛缺口。")

    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Portable, repo-agnostic, read-only Stage-0 mechanical pre-screen for code reviews."
    )
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Target git repo path (default: cwd)")
    parser.add_argument("--base", help="Base git ref (enables committed base..head mode with --head)")
    parser.add_argument("--head", help="Head git ref (requires --base)")
    parser.add_argument("--staged", action="store_true", help="Inspect only staged index changes")
    parser.add_argument(
        "--lint-spec",
        action="append",
        default=[],
        help="Trusted caller-supplied JSON lint spec path (explicit execution authorization; repeatable)",
    )
    parser.add_argument(
        "--lint",
        action="append",
        default=[],
        help="Trusted caller-supplied read-only lint command as 'name=cmd' (repeatable)",
    )
    parser.add_argument(
        "--lint-surface",
        choices=["worktree", "committed"],
        default="worktree",
        help="Snapshot surface inspected by --lint commands (default: worktree)",
    )
    parser.add_argument(
        "--requirement",
        action="append",
        default=[],
        help="Requirement/spec document path to pin for Track B intent & convergence audit (repeatable)",
    )
    parser.add_argument("--linter-timeout", type=int, default=60, help="Per-linter timeout in seconds (default: 60)")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 on diff hard errors; exit 2 on incomplete checks, timeouts, or snapshot mutation",
    )
    args = parser.parse_args(argv)

    try:
        if bool(args.base) != bool(args.head):
            raise PrecheckError("--base and --head must be provided together")
        if args.staged and args.base:
            raise PrecheckError("--staged cannot be combined with --base/--head")
        if args.linter_timeout <= 0:
            raise PrecheckError("--linter-timeout must be positive")

        base = _validate_ref(args.base, "--base") if args.base else None
        head = _validate_ref(args.head, "--head") if args.head else None
        mode = "committed" if base else ("staged" if args.staged else "worktree")
        root = _resolve_repo_root(args.root)
        report = build_report(
            root,
            mode=mode,
            base=base,
            head=head,
            lint_spec_paths=args.lint_spec,
            cli_linters=args.lint,
            default_surface=args.lint_surface,
            requirements=args.requirement,
            linter_timeout=args.linter_timeout,
        )
    except PrecheckError as exc:
        sys.stderr.write(f"[precheck error] {exc}\n")
        return 2

    if args.format == "json":
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(render_markdown(report))

    if report["snapshot"].get("snapshot_mutated_during_run"):
        return 2
    if args.strict:
        if report["incomplete_checks"]:
            return 2
        if report["mechanical_hard_errors"]:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
