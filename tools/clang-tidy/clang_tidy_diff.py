#!/usr/bin/env python3
"""Run clang-tidy strictly on changed C/C++ lines using an existing compile_commands.json."""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Iterable

SOURCE_EXTS = {'.c', '.cc', '.cpp', '.cxx'}
HEADER_EXTS = {'.h', '.hh', '.hpp', '.hxx', '.inl', '.ipp', '.tpp'}
CXX_EXTS = SOURCE_EXTS | HEADER_EXTS

HUNK_RE = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@')
ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
DIAG_RE = re.compile(
    r'^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+):\s+'
    r'(?P<severity>warning|error|note):\s+(?P<message>.+?)'
    r'(?:\s+\[(?P<check>[^\]]+)\])?$'
)
UNLOCATED_ERR_RE = re.compile(
    r'^(?:fatal\s+error|error):\s+(?P<message>.+?)(?:\s+\[(?P<check>[^\]]+)\])?$'
)
TOOL_FATAL_MARKERS = (
    'Error while trying to load a compilation database',
    'Error while processing ',
)
INCLUDE_RE = re.compile(r'^\s*#\s*include\s*([<"])([^>"]+)[>"]', re.M)


class ToolError(RuntimeError):
    """Raised when inputs, environment, or snapshot invariants prevent analysis."""


def _validate_ref(ref: str, label: str) -> str:
    if not ref or ref.startswith('-') or any(ch in ref for ch in ('\0', '\n', '\r')):
        raise ToolError(f'invalid git ref for {label}: {ref!r}')
    return ref


def _run_git(root: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ['git', '-C', str(root), '-c', 'core.quotepath=false', *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f'exit {proc.returncode}'
        raise ToolError(f'git {" ".join(args)} failed: {err}')
    return proc.stdout


def _ensure_git_root(root: Path) -> Path:
    toplevel = Path(_run_git(root, ['rev-parse', '--show-toplevel']).strip()).resolve()
    root_resolved = root.resolve()
    if root_resolved != toplevel:
        raise ToolError(
            f'--root ({root_resolved}) must be the Git repository root ({toplevel}) in Git diff modes'
        )
    return root_resolved


def _resolve_rev(root: Path, ref: str, label: str) -> str:
    _validate_ref(ref, label)
    return _run_git(root, ['rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}']).strip()


def _unquote_git_path(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        inner = raw[1:-1]
        return bytes(inner, 'utf-8').decode('unicode_escape').encode('latin1').decode('utf-8')
    return raw


def parse_diff_hunks(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """Parse `git diff -U0 --no-renames --no-ext-diff --src-prefix=a/ --dst-prefix=b/`."""
    hunks: dict[str, list[tuple[int, int]]] = {}
    current_path: str | None = None
    in_header = False
    for raw_line in diff_text.splitlines():
        line = raw_line.rstrip('\r\n')
        if line.startswith('diff --git '):
            current_path = None
            in_header = True
            continue
        if in_header and line.startswith('+++ '):
            target_raw = line[4:]
            if target_raw.endswith('\t'):
                target_raw = target_raw[:-1]
            target = _unquote_git_path(target_raw)
            if target == '/dev/null':
                current_path = None
            elif target.startswith('b/'):
                current_path = target[2:]
            else:
                current_path = target
            continue
        if line.startswith('@@ '):
            in_header = False
            if current_path is None:
                continue
            match = HUNK_RE.match(line)
            if not match:
                continue
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count <= 0:
                continue
            hunks.setdefault(current_path, []).append((start, start + count - 1))
    return hunks


def _merge_ranges(ranges: Iterable[tuple[int, int] | list[int]]) -> list[list[int]]:
    ordered = sorted((int(a), int(b)) for a, b in ranges)
    if not ordered:
        return []
    merged: list[list[int]] = [[ordered[0][0], ordered[0][1]]]
    for start, end in ordered[1:]:
        if start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _is_excluded(rel_path: str, excludes: list[str]) -> bool:
    return any(fnmatchcase(rel_path, pattern) for pattern in excludes)


def _dirty_files(root: Path, *, staged_only: bool = False) -> set[str]:
    args = ['diff', '--name-only']
    if staged_only:
        args.append('--cached')
    out = _run_git(root, args)
    return {_unquote_git_path(line.rstrip('\r\n')) for line in out.splitlines() if line.rstrip('\r\n')}


def _git_diff_cmd(extra: list[str]) -> list[str]:
    return [
        '-c', 'diff.noprefix=false',
        '-c', 'diff.mnemonicPrefix=false',
        'diff',
        '--no-ext-diff',
        '--no-renames',
        '--src-prefix=a/',
        '--dst-prefix=b/',
        '-U0',
        '--no-color',
        *extra,
    ]


def collect_changed_hunks(
    root: Path,
    *,
    staged: bool,
    base: str | None,
    head: str | None,
    explicit_files: list[str] | None,
    excludes: list[str],
    allow_dirty: bool,
) -> dict[str, list[list[int]]]:
    """Return `{rel_path: [[start, end], ...]}` for C/C++ files to check."""
    root_resolved = root.resolve()

    if explicit_files is not None:
        selected: dict[str, list[list[int]]] = {}
        for raw in explicit_files:
            raw_path = Path(raw)
            abs_path = raw_path.resolve() if raw_path.is_absolute() else (root_resolved / raw_path).resolve()
            try:
                rel_norm = abs_path.relative_to(root_resolved).as_posix()
            except ValueError as exc:
                raise ToolError(f'file escapes --root: {raw}') from exc
            if not abs_path.is_file():
                raise ToolError(f'file does not exist: {rel_norm}')
            if abs_path.suffix.lower() not in CXX_EXTS or _is_excluded(rel_norm, excludes):
                continue
            line_count = max(1, len(abs_path.read_text(encoding='utf-8', errors='replace').splitlines()))
            selected[rel_norm] = [[1, line_count]]
        return selected

    _ensure_git_root(root_resolved)

    if staged:
        diff_text = _run_git(root_resolved, _git_diff_cmd(['--cached']))
        raw_hunks = parse_diff_hunks(diff_text)
        filtered = {
            path: _merge_ranges(ranges)
            for path, ranges in raw_hunks.items()
            if Path(path).suffix.lower() in CXX_EXTS and not _is_excluded(path, excludes)
        }
        if filtered and not allow_dirty:
            unstaged = _dirty_files(root_resolved, staged_only=False)
            overlap = sorted(set(filtered) & unstaged)
            if overlap:
                raise ToolError(
                    'staged C/C++ files also have unstaged working-tree edits (clang-tidy reads disk files): '
                    + ', '.join(overlap)
                )
        return filtered

    assert base is not None and head is not None
    base_sha = _resolve_rev(root_resolved, base, '--base')
    head_sha = _resolve_rev(root_resolved, head, '--head')
    current_head = _resolve_rev(root_resolved, 'HEAD', 'HEAD')
    if not allow_dirty and head_sha != current_head:
        raise ToolError(
            f'--head ({head_sha[:12]}) differs from checked-out HEAD ({current_head[:12]}); '
            'clang-tidy analyzes files on disk (pass --allow-dirty only if intentional)'
        )
    diff_text = _run_git(root_resolved, _git_diff_cmd([base_sha, head_sha]))
    raw_hunks = parse_diff_hunks(diff_text)
    filtered = {
        path: _merge_ranges(ranges)
        for path, ranges in raw_hunks.items()
        if Path(path).suffix.lower() in CXX_EXTS and not _is_excluded(path, excludes)
    }
    if filtered and not allow_dirty:
        dirty = _dirty_files(root_resolved, staged_only=False) | _dirty_files(root_resolved, staged_only=True)
        overlap = sorted(set(filtered) & dirty)
        if overlap:
            raise ToolError(
                'changed C/C++ files have uncommitted working-tree edits (would not match --head): '
                + ', '.join(overlap)
            )
    return filtered


def load_compile_db(compile_db: Path) -> tuple[Path, dict[Path, dict]]:
    if compile_db.is_dir():
        cdb_file = compile_db / 'compile_commands.json'
    else:
        if compile_db.name != 'compile_commands.json':
            raise ToolError(
                f'--compile-db file must be named compile_commands.json (got {compile_db.name}); '
                'clang-tidy -p only reads compile_commands.json'
            )
        cdb_file = compile_db
    if not cdb_file.is_file():
        raise ToolError(f'compile_commands.json not found: {cdb_file}')
    try:
        entries = json.loads(cdb_file.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError(f'failed to read {cdb_file}: {exc}') from exc
    if not isinstance(entries, list):
        raise ToolError(f'invalid compile_commands.json (expected JSON array): {cdb_file}')

    mapping: dict[Path, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict) or 'file' not in entry or 'directory' not in entry:
            continue
        raw_file = Path(entry['file'])
        resolved = (
            raw_file.resolve()
            if raw_file.is_absolute()
            else (Path(entry['directory']) / raw_file).resolve()
        )
        mapping.setdefault(resolved, entry)
    return cdb_file.parent.resolve(), mapping


def _extract_include_dirs(entry: dict) -> list[Path]:
    directory = Path(entry['directory'])
    raw_args = entry.get('arguments')
    if isinstance(raw_args, list):
        tokens = [str(tok) for tok in raw_args]
    elif isinstance(entry.get('command'), str):
        try:
            tokens = shlex.split(entry['command'])
        except ValueError:
            tokens = []
    else:
        tokens = []

    dirs: list[Path] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        inc_val: str | None = None
        if tok in ('-I', '-isystem', '-iquote') and i + 1 < len(tokens):
            inc_val = tokens[i + 1]
            i += 2
        elif tok.startswith('-I') and len(tok) > 2:
            inc_val = tok[2:]
            i += 1
        elif tok.startswith('-isystem') and len(tok) > 8:
            inc_val = tok[8:]
            i += 1
        else:
            i += 1
        if inc_val:
            p = Path(inc_val)
            dirs.append(p.resolve() if p.is_absolute() else (directory / p).resolve())
    return dirs


def _include_resolves_to(tu: Path, entry: dict, quote_kind: str, inc_target: str, header_abs: Path) -> bool:
    search_dirs: list[Path] = []
    if quote_kind == '"':
        search_dirs.append(tu.parent.resolve())
    search_dirs.extend(_extract_include_dirs(entry))
    for base_dir in search_dirs:
        candidate = (base_dir / inc_target).resolve()
        if candidate == header_abs:
            return True
    return False


def _find_covering_tu(
    root: Path,
    header_rel: str,
    cdb_map: dict[Path, dict],
) -> Path | None:
    """Locate one translation unit in compile_commands.json that verifiably covers `header_rel`."""
    root_resolved = root.resolve()
    header_abs = (root_resolved / header_rel).resolve()
    header_posix = Path(header_rel).as_posix()
    stem = header_abs.stem

    # 1. Same-directory, matching-stem translation unit.
    for ext in ('.cc', '.cpp', '.cxx', '.c'):
        direct = (header_abs.parent / f'{stem}{ext}').resolve()
        if direct in cdb_map:
            return direct

    # 2. Scan in-repo translation units for an #include pointing to this exact header.
    candidates: list[tuple[int, int, int, str, Path]] = []
    for tu, entry in cdb_map.items():
        try:
            tu_rel = tu.relative_to(root_resolved).as_posix()
        except ValueError:
            continue
        if not tu.is_file():
            continue
        try:
            text = tu.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue

        best_rank: tuple[int, int] | None = None
        for match in INCLUDE_RE.finditer(text):
            quote_kind = match.group(1)
            inc_raw = match.group(2).strip().replace('\\', '/')
            if not inc_raw:
                continue
            resolved_hit = _include_resolves_to(tu, entry, quote_kind, inc_raw, header_abs)
            suffix_hit = (
                header_posix == inc_raw or header_posix.endswith('/' + inc_raw)
            )
            if not resolved_hit and not suffix_hit:
                continue
            # Require path resolution proof when an #include is only a bare basename (no '/'),
            # unless the header lives directly in the same directory as the TU.
            if not resolved_hit and '/' not in inc_raw and tu.parent.resolve() != header_abs.parent.resolve():
                continue
            seg_count = len(Path(inc_raw).parts)
            rank = (0 if resolved_hit else 1, -seg_count)
            if best_rank is None or rank < best_rank:
                best_rank = rank

        if best_rank is not None:
            common = 0
            for a, b in zip(Path(header_rel).parts[:-1], Path(tu_rel).parts[:-1]):
                if a == b:
                    common += 1
                else:
                    break
            candidates.append((best_rank[0], best_rank[1], -common, tu_rel, tu))

    if not candidates:
        return None
    candidates.sort()
    return candidates[0][4]


def plan_tu_runs(
    root: Path,
    changed_hunks: dict[str, list[list[int]]],
    cdb_map: dict[Path, dict],
) -> tuple[dict[Path, dict[Path, list[list[int]]]], list[dict[str, str]]]:
    """Map changed sources/headers to `{tu_abs: {target_abs: [[s, e], ...]}}` and uncovered entries."""
    root_resolved = root.resolve()
    tu_plan: dict[Path, dict[Path, list[list[int]]]] = {}
    uncovered: list[dict[str, str]] = []

    for rel_path in sorted(changed_hunks.keys()):
        abs_path = (root_resolved / rel_path).resolve()
        try:
            abs_path.relative_to(root_resolved)
        except ValueError as exc:
            raise ToolError(f'changed path resolves outside --root: {rel_path}') from exc
        lines = changed_hunks[rel_path]
        ext = abs_path.suffix.lower()
        if ext in SOURCE_EXTS:
            if abs_path in cdb_map:
                tu_plan.setdefault(abs_path, {})[abs_path] = lines
            else:
                uncovered.append({'file': rel_path, 'reason': 'not_in_compile_commands'})
        elif ext in HEADER_EXTS:
            tu = _find_covering_tu(root_resolved, rel_path, cdb_map)
            if tu is not None:
                tu_plan.setdefault(tu, {})[abs_path] = lines
            else:
                uncovered.append({'file': rel_path, 'reason': 'no_covering_translation_unit'})
    return tu_plan, uncovered


def _check_extra_dirty(
    root: Path,
    tu_plan: dict[Path, dict[Path, list[list[int]]]],
    *,
    staged: bool,
    config_file: Path | None,
) -> None:
    """Verify covering TUs and implicit .clang-tidy are clean on disk for snapshot integrity."""
    root_resolved = root.resolve()
    dirty = _dirty_files(root_resolved, staged_only=False)
    if not staged:
        dirty |= _dirty_files(root_resolved, staged_only=True)

    watched: set[str] = set()
    for tu_abs in tu_plan:
        try:
            watched.add(tu_abs.relative_to(root_resolved).as_posix())
        except ValueError:
            continue
    if config_file is None and (root_resolved / '.clang-tidy').is_file():
        watched.add('.clang-tidy')

    overlap = sorted(watched & dirty)
    if overlap:
        raise ToolError(
            'covering translation units or .clang-tidy have uncommitted working-tree edits: '
            + ', '.join(overlap)
        )


def _resolve_diag_path(raw_path: str, compile_dir: Path, root_resolved: Path) -> Path:
    diag_path = Path(raw_path)
    if diag_path.is_absolute():
        return diag_path.resolve()
    from_compile = (compile_dir / diag_path).resolve()
    if from_compile.exists():
        return from_compile
    return (root_resolved / diag_path).resolve()


def _line_in_ranges(line: int, ranges: list[list[int]]) -> bool:
    return any(start <= line <= end for start, end in ranges)


def parse_diagnostics(
    output: str,
    root: Path,
    compile_dir: Path,
    target_map: dict[Path, list[list[int]]],
) -> tuple[list[dict], list[dict]]:
    """Parse clang-tidy stdout/stderr into `(findings, compile_errors)` with strict path/line filter."""
    root_resolved = root.resolve()
    findings: list[dict] = []
    compile_errors: list[dict] = []

    for raw_line in output.splitlines():
        line = ANSI_RE.sub('', raw_line).strip()
        if not line:
            continue
        match = DIAG_RE.match(line)
        if match:
            severity = match.group('severity')
            if severity == 'note':
                continue
            resolved = _resolve_diag_path(match.group('file'), compile_dir, root_resolved)
            line_no = int(match.group('line'))
            check = match.group('check') or ''
            try:
                rel_file = resolved.relative_to(root_resolved).as_posix()
            except ValueError:
                rel_file = str(Path(match.group('file')))

            item = {
                'file': rel_file,
                'line': line_no,
                'column': int(match.group('col')),
                'severity': severity,
                'check': check,
                'message': match.group('message').strip(),
            }
            if severity == 'error' and (not check or check.startswith('clang-diagnostic-')):
                compile_errors.append(item)
                continue
            ranges = target_map.get(resolved)
            if ranges is not None and _line_in_ranges(line_no, ranges):
                findings.append(item)
            continue

        unlocated = UNLOCATED_ERR_RE.match(line)
        if unlocated:
            compile_errors.append({
                'file': '',
                'line': 0,
                'column': 0,
                'severity': 'error',
                'check': unlocated.group('check') or '',
                'message': unlocated.group('message').strip(),
            })
    return findings, compile_errors


def run_clang_tidy(
    *,
    binary: str,
    cdb_dir: Path,
    cdb_map: dict[Path, dict],
    root: Path,
    tu_plan: dict[Path, dict[Path, list[list[int]]]],
    config_file: Path | None,
    header_filter_override: str | None,
    timeout: int,
) -> tuple[list[dict], list[dict], list[str]]:
    """Execute clang-tidy per planned TU and return deduplicated findings, compile errors, tool errors."""
    resolved_bin = shutil.which(binary)
    if not resolved_bin:
        raise ToolError(f'clang-tidy binary not found: {binary}')

    all_findings: list[dict] = []
    all_compile_errors: list[dict] = []
    tool_errors: list[str] = []
    seen_findings: set[tuple[str, int, int, str]] = set()
    seen_compile_errors: set[tuple[str, int, int, str, str]] = set()
    root_resolved = root.resolve()

    for tu_abs in sorted(tu_plan.keys()):
        target_map = tu_plan[tu_abs]
        entry = cdb_map[tu_abs]
        compile_dir = Path(entry['directory']).resolve()

        # Pass basename-level line filters to clang-tidy so relative/symlink/`..` paths
        # are never dropped by LLVM's literal suffix matching; Python enforces exact path + line.
        by_basename: dict[str, list[list[int]]] = {}
        for target_abs, lines in sorted(target_map.items()):
            by_basename.setdefault(target_abs.name, []).extend(lines)
        line_filter = [
            {'name': name, 'lines': _merge_ranges(ranges)}
            for name, ranges in sorted(by_basename.items())
        ]
        changed_header_names = sorted({p.name for p in target_map if p.suffix.lower() in HEADER_EXTS})

        cmd = [
            resolved_bin,
            '-p',
            str(cdb_dir),
            '--quiet',
            '--use-color=false',
            f'--line-filter={json.dumps(line_filter, separators=(",", ":"))}',
        ]
        if config_file is not None:
            cmd.append(f'--config-file={config_file}')
        if header_filter_override is not None:
            cmd.append(f'--header-filter={header_filter_override}')
        elif changed_header_names:
            # LLVM --header-filter uses POSIX ERE (no Python '(?:...)' non-capturing groups).
            pattern = '(^|/)(' + '|'.join(re.escape(n) for n in changed_header_names) + ')$'
            cmd.append(f'--header-filter={pattern}')
        cmd.append(str(tu_abs))

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            tool_errors.append(f'{tu_abs}: clang-tidy timed out after {timeout}s')
            continue

        combined = '\n'.join(part for part in (proc.stdout, proc.stderr) if part)
        findings, compile_errors = parse_diagnostics(combined, root_resolved, compile_dir, target_map)
        for item in findings:
            key = (item['file'], item['line'], item['column'], item['check'])
            if key not in seen_findings:
                seen_findings.add(key)
                all_findings.append(item)
        for item in compile_errors:
            ckey = (item['file'], item['line'], item['column'], item['check'], item['message'])
            if ckey not in seen_compile_errors:
                seen_compile_errors.add(ckey)
                all_compile_errors.append(item)

        stderr_clean = ANSI_RE.sub('', proc.stderr)
        has_fatal_marker = any(marker in stderr_clean for marker in TOOL_FATAL_MARKERS)
        has_error_finding = any(item['severity'] == 'error' for item in findings)
        if proc.returncode < 0 or has_fatal_marker or (
            proc.returncode != 0 and not has_error_finding and not compile_errors
        ):
            snippet = (stderr_clean.strip() or ANSI_RE.sub('', proc.stdout).strip() or f'exit {proc.returncode}')
            tool_errors.append(f'{tu_abs}: clang-tidy failed (exit {proc.returncode}): {snippet[:300]}')

    all_findings.sort(key=lambda x: (x['file'], x['line'], x['column'], x['check']))
    return all_findings, all_compile_errors, tool_errors


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Run clang-tidy strictly on changed C/C++ lines using compile_commands.json.'
    )
    parser.add_argument('--root', default='.', help='Target Git repository root (default: .)')
    parser.add_argument(
        '--compile-db',
        required=True,
        help='Build directory containing compile_commands.json, or exact path to compile_commands.json',
    )
    parser.add_argument('--config-file', help='Optional .clang-tidy YAML config file')
    parser.add_argument(
        '--binary',
        default=os.environ.get('CLANG_TIDY', 'clang-tidy'),
        help='clang-tidy executable (default: $CLANG_TIDY or clang-tidy)',
    )
    parser.add_argument('--staged', action='store_true', help='Inspect staged diff')
    parser.add_argument('--base', help='Base git revision (used with --head)')
    parser.add_argument('--head', help='Head git revision (used with --base)')
    parser.add_argument('--files', nargs='+', help='Explicit repo-relative or in-root C/C++ files to check')
    parser.add_argument(
        '--exclude',
        action='append',
        default=[],
        help='fnmatch glob against repo-relative path to exclude (repeatable)',
    )
    parser.add_argument('--header-filter', help='Override clang-tidy --header-filter regex')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument('--fail-on', choices=('error', 'warning', 'never'), default='warning')
    parser.add_argument(
        '--strict-coverage',
        action='store_true',
        help='Exit 2 when any changed C/C++ file is missing from compile_commands.json',
    )
    parser.add_argument(
        '--allow-dirty',
        action='store_true',
        help='Bypass snapshot/working-tree consistency check (use with care)',
    )
    parser.add_argument('--timeout', type=int, default=60, help='Per-TU timeout in seconds (default: 60)')
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    has_range = args.base is not None or args.head is not None
    modes = sum(
        (
            1 if args.staged else 0,
            1 if has_range else 0,
            1 if args.files is not None else 0,
        )
    )
    if modes != 1:
        print('error: choose exactly one of --staged, --base/--head, or --files', file=sys.stderr)
        return 2
    if (args.base is None) != (args.head is None):
        print('error: --base and --head must be passed together', file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print('error: --timeout must be a positive integer', file=sys.stderr)
        return 2

    root = Path(args.root).resolve()
    compile_db = Path(args.compile_db)
    if not compile_db.is_absolute():
        compile_db = (Path.cwd() / compile_db).resolve()

    config_file: Path | None = None
    if args.config_file:
        config_file = Path(args.config_file)
        if not config_file.is_absolute():
            config_file = (Path.cwd() / config_file).resolve()
        if not config_file.is_file():
            print(f'error: config file not found: {config_file}', file=sys.stderr)
            return 2

    try:
        changed_hunks = collect_changed_hunks(
            root,
            staged=args.staged,
            base=args.base,
            head=args.head,
            explicit_files=args.files,
            excludes=args.exclude,
            allow_dirty=args.allow_dirty,
        )
        cdb_dir, cdb_map = load_compile_db(compile_db)
        tu_plan, uncovered = plan_tu_runs(root, changed_hunks, cdb_map)
        if tu_plan and args.files is None and not args.allow_dirty:
            _check_extra_dirty(root, tu_plan, staged=args.staged, config_file=config_file)
        if tu_plan:
            findings, compile_errors, tool_errors = run_clang_tidy(
                binary=args.binary,
                cdb_dir=cdb_dir,
                cdb_map=cdb_map,
                root=root,
                tu_plan=tu_plan,
                config_file=config_file,
                header_filter_override=args.header_filter,
                timeout=args.timeout,
            )
        else:
            findings, compile_errors, tool_errors = [], [], []
    except ToolError as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2

    checked_files = sorted(
        {
            target.relative_to(root).as_posix()
            for targets in tu_plan.values()
            for target in targets
        }
    )
    warning_count = sum(1 for item in findings if item['severity'] == 'warning')
    error_count = sum(1 for item in findings if item['severity'] == 'error')

    payload = {
        'schema_version': 1,
        'root': str(root),
        'compile_db': str(cdb_dir / 'compile_commands.json'),
        'checked_files': checked_files,
        'uncovered': uncovered,
        'findings': findings,
        'compile_errors': compile_errors,
        'tool_errors': tool_errors,
        'counts': {
            'checked_files': len(checked_files),
            'uncovered': len(uncovered),
            'warnings': warning_count,
            'errors': error_count,
            'compile_errors': len(compile_errors),
            'tool_errors': len(tool_errors),
        },
    }

    if args.format == 'json':
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for item in findings:
            suffix = f' [{item["check"]}]' if item['check'] else ''
            print(f'{item["file"]}:{item["line"]}:{item["column"]}: {item["severity"]}: {item["message"]}{suffix}')
        for item in compile_errors:
            suffix = f' [{item["check"]}]' if item['check'] else ''
            loc = f'{item["file"]}:{item["line"]}:{item["column"]}: ' if item['file'] else ''
            print(f'{loc}compile-error: {item["message"]}{suffix}', file=sys.stderr)
        for msg in tool_errors:
            print(f'tool-error: {msg}', file=sys.stderr)
        for item in uncovered:
            print(f'uncovered: {item["file"]} ({item["reason"]})', file=sys.stderr)
        if not findings and not compile_errors and not tool_errors:
            print(f'clang-tidy diff: 0 findings ({len(checked_files)} files checked, {len(uncovered)} uncovered)')

    if compile_errors or tool_errors or (args.strict_coverage and uncovered):
        return 2
    if args.fail_on == 'error' and error_count > 0:
        return 1
    if args.fail_on == 'warning' and (error_count > 0 or warning_count > 0):
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
