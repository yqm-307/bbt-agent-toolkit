#!/usr/bin/env python3
"""Format or check C/C++ files using the repository's clang-format style."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys



CPP_EXTENSIONS = {'.c', '.cc', '.cpp', '.cxx', '.h', '.hh', '.hpp', '.hxx', '.inl', '.ipp'}


def clang_format(binary, path, source):
    if not path.is_file():
        raise ValueError(f'{path}: missing worktree file; supply a formatter with staged-only ignore handling')
    if subprocess.check_output([binary, '--list-ignored', '--', str(path)]).strip():
        return None
    return subprocess.check_output(
        [binary, f'--assume-filename={path}', '--style=file', '--fail-on-incomplete-format'], input=source)


def main(format_source=clang_format, *, wanted_version=None, exclude_path=None):
    parser = argparse.ArgumentParser(description=__doc__)
    selected = parser.add_mutually_exclusive_group()
    selected.add_argument('--all', action='store_true', help='select all tracked C/C++ files')
    selected.add_argument('--staged', action='store_true', help='check C/C++ blobs in the Git index')
    parser.add_argument('--check', action='store_true', help='check without changing files or the Git index')
    args = parser.parse_args()
    if args.staged and not args.check:
        parser.error('--staged requires --check')
    os.chdir(os.fsdecode(subprocess.check_output(['git', 'rev-parse', '--show-toplevel'])).rstrip('\n'))
    if not any(Path(name).is_file() for name in ('.clang-format', '_clang-format')):
        parser.error('missing repository .clang-format or _clang-format')

    binary = os.environ.get('CLANG_FORMAT', 'clang-format')
    wanted = os.environ.get('CLANG_FORMAT_VERSION', wanted_version)
    if wanted == '':
        parser.error('CLANG_FORMAT_VERSION must not be empty')
    version = subprocess.check_output([binary, '--version'], text=True).strip()
    reported = re.search(r'\bclang-format version (\S+)', version)
    if not reported or (wanted and reported[1] != wanted):
        parser.error(f'need clang-format {wanted}; got {version}')

    def paths(*args):
        data = subprocess.check_output(['git', *args, '-z'])
        return {Path(os.fsdecode(p)) for p in data.split(b'\0') if p}

    index = {}
    if args.all:
        candidates = paths('ls-files')
    elif args.staged:
        candidates = paths('diff', '--cached', '--name-only', '--diff-filter=ACMRTU')
        entries = subprocess.check_output(['git', 'ls-files', '--stage', '-z'])
        for entry in entries.split(b'\0'):
            if entry:
                metadata, name = entry.split(b'\t', 1)
                mode, oid, stage = metadata.split()
                index[Path(os.fsdecode(name))] = (mode, oid, stage)
    else:
        candidates = paths('diff', '--cached', '--name-only') | paths('ls-files', '-mo', '--exclude-standard')
    files = sorted(p for p in candidates if p.suffix in CPP_EXTENSIONS
                   and (exclude_path is None or not exclude_path(p)))
    if args.staged:
        policy_names = ('.clang-format', '_clang-format', '.clang-format-ignore')
        # clang and project callbacks may inherit rules even above the checkout.
        # Those rules do not have an index blob to validate.
        if files:
            for ancestor in Path.cwd().parents:
                for name in policy_names:
                    if os.path.lexists(ancestor / name):
                        raise ValueError(f'{ancestor / name}: external format policy is not pinned')
        # clang-format resolves policy by walking ancestors of each source.
        # Reject mixed snapshots, including newly created and ignored policy files.
        for parent in {p for path in files for p in path.parents}:
            if parent.resolve() != parent.absolute():
                raise ValueError(f'{parent}: staged source directory is a worktree symlink')
            for name in policy_names:
                policy = parent / name
                record = index.get(policy)
                if record is None and not os.path.lexists(policy):
                    continue
                if (record is None or record[0] not in (b'100644', b'100755') or record[2] != b'0'
                        or policy.is_symlink() or not policy.is_file()
                        or policy.read_bytes() != subprocess.check_output(['git', 'cat-file', 'blob', record[1]])):
                    raise ValueError(f'{policy}: format policy differs from the Git index')
    checked, changed = 0, {}
    for path in files:
        if args.staged:
            mode, oid, stage = index[path]
            if mode not in (b'100644', b'100755') or stage != b'0' or path.is_symlink():
                raise ValueError(f'{path}: staged check requires a regular stage-0 source and no worktree symlink')
            source = subprocess.check_output(['git', 'cat-file', 'blob', oid])
        else:
            resolved = path.resolve()
            if resolved != path.absolute():
                if not args.check:
                    continue
                if not resolved.is_relative_to(Path.cwd()) or not resolved.is_file():
                    raise ValueError(f'{path}: symbolic link does not resolve to a file inside the repository')
            if not path.is_file():
                if args.check and args.all:
                    raise ValueError(f'{path}: tracked file is missing from the worktree')
                continue
            source = path.read_bytes()
        formatted = format_source(binary, path, source)
        if formatted is None:
            continue
        checked += 1
        if formatted != source:
            if args.check:
                print(f'{path}: C/C++ format differs', file=sys.stderr)
            changed[path] = formatted
    if args.check and changed:
        print(f'Format failed: {len(changed)}/{checked} C/C++ files differ', file=sys.stderr)
        return 1
    for path, formatted in changed.items():
        path.write_bytes(formatted)
    print(f'Format OK: {checked} C/C++ files checked, {len(changed)} updated')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        sys.exit(f'format-cpp: {error}')