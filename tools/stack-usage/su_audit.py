#!/usr/bin/env python3
"""Rank GCC .su function records for one build configuration; never sum a call chain."""
import argparse
import json
import os
from pathlib import Path
import re
import sys

LOCATION = re.compile(r'(.+?):([0-9]+):([0-9]+):(.+)\Z')
QUALIFIERS = ('static', 'dynamic', 'dynamic,bounded')
STANDARD_CONFIGS = {'debug', 'release', 'relwithdebinfo', 'minsizerel'}
# GCC can write .su just before the assembler finishes writing .o.
MAX_MTIME_SKEW_NS = 2_000_000_000


def parse_row(line):
    fields = line.split('\t')
    if len(fields) == 3:
        site, size, qualifier = fields
        if ((match := LOCATION.fullmatch(site)) and re.fullmatch(r'[0-9]+', size)
                and qualifier in QUALIFIERS and match[4].strip()):
            return dict(source_file=match[1], line=int(match[2]), column=int(match[3]),
                        signature=match[4], bytes=int(size), qualifier=qualifier)
    raise ValueError('expected file:line:column:signature<TAB>bytes<TAB>GCC qualifier')


def cmake_configuration(root):
    for folder in (root, *root.parents):
        cache = folder / 'CMakeCache.txt'
        if cache.is_file():
            fields = {}
            for line in cache.read_text(encoding='utf-8').splitlines():
                if match := re.fullmatch(r'(CMAKE_BUILD_TYPE|CMAKE_CONFIGURATION_TYPES):[^=]+=(.*)', line):
                    fields[match[1]] = match[2]
            return folder, fields.get('CMAKE_BUILD_TYPE', ''), fields.get('CMAKE_CONFIGURATION_TYPES', '').split(';')
    return root, '', []


def scan(build_dir, build_config, warn_bytes=1024, high_bytes=2048, top=20):
    root = build_dir.resolve()
    report: dict = dict(schema_version=1, tool=dict(name='su-audit'), build_dir=str(root), build_config=build_config,
                  thresholds_bytes=dict(warn=warn_bytes, high=high_bytes), top=top,
                  coverage=dict(su_files=0, usable_su_files=0, functions=0, large_static_frames=0),
                  frames=[], unbounded_dynamic=[], bounded_dynamic=[], gaps=[], exit=0)

    def gap(code, path, reason, **site):
        report['gaps'].append(dict(id='S07', code=code, file=str(path), reason=reason, **site))
        report['exit'] = 2

    if not root.is_dir():
        gap('MISSING_SU', root, 'expected an existing build directory with GCC .su files')
        return report
    try:
        owner, actual, configured = cmake_configuration(root)
        configs = {config.casefold() for config in configured if config}
        wanted = build_config.casefold()
        if (actual and actual.casefold() != wanted) or (configs and wanted not in configs):
            gap('BUILD_CONFIG_MISMATCH', owner / 'CMakeCache.txt',
                f'requested {build_config!r}; CMake declares {actual or ";".join(configured)!r}')
            return report
        if not configs:
            # For plain compiler outputs the label is caller-supplied. Still reject
            # visibly mixed conventional config folders within the selected tree.
            owner = root
        files = []
        for directory, dirs, names in os.walk(root, onerror=lambda error: gap('SU_INPUT', error.filename, str(error))):
            folder = Path(directory)
            if folder != root and 'CMakeCache.txt' in names:
                gap('BUILD_CONFIG_MISMATCH', folder / 'CMakeCache.txt', 'nested build; select one build directory')
                dirs.clear()
                continue
            files.extend(folder / name for name in names if name.endswith('.su'))
        files.sort()
    except (OSError, UnicodeError) as error:
        gap('SU_INPUT', root, str(error))
        return report
    report['coverage']['su_files'] = len(files)
    if not files:
        gap('MISSING_SU', root, 'no .su files; rebuild the selected configuration with -fstack-usage')
        return report

    rows: list[dict] = []
    for path in files:
        relative = path.relative_to(root).as_posix()
        obj = path.with_suffix('.o')
        parts = {part.casefold() for part in path.parent.relative_to(owner).parts}
        labels = parts & (configs or (STANDARD_CONFIGS | {wanted}))
        if (configs and labels != {wanted}) or (not configs and labels - {wanted}):
            gap('BUILD_CONFIG_MISMATCH', relative, f'cannot assign artifact exclusively to {build_config!r}')
            continue
        try:
            if path.resolve() != path or not path.is_file():
                raise ValueError('expected a regular .su file, not a symlink')
            text = path.read_text(encoding='utf-8')
            lines = text.splitlines()
            rows_in_file = []
            for n, line in enumerate(lines, 1):
                try:
                    rows_in_file.append(parse_row(line))
                except ValueError as error:
                    gap('MALFORMED_SU', relative, str(error), line=n)
            if not obj.is_file() or obj.resolve() != obj:
                gap('STALE_SU', relative, f'missing regular companion object {obj.relative_to(root)}')
                continue
            if abs(path.stat().st_mtime_ns - obj.stat().st_mtime_ns) > MAX_MTIME_SKEW_NS:
                gap('STALE_SU', relative, f'mtime differs from {obj.relative_to(root)} by more than 2 seconds')
                continue
            if not rows_in_file and not text:
                gap('EMPTY_SU', relative, 'empty .su has no function records')
                continue
            if len(rows_in_file) != len(lines):
                continue
        except (OSError, ValueError, RuntimeError) as error:
            gap('SU_INPUT', relative, str(error))
            continue
        report['coverage']['usable_su_files'] += 1
        for row in rows_in_file:
            size = row['bytes']
            priority = 'high' if size >= high_bytes else 'regular' if size >= warn_bytes else None
            rows.append(dict(row, id='S04', priority=priority, su_path=relative,
                             object_path=obj.relative_to(root).as_posix()))

    rows.sort(key=lambda r: (-r['bytes'], r['su_path'], r['source_file'], r['line'], r['column'], r['signature']))
    large_static = [r for r in rows if r['qualifier'] == 'static' and r['priority'] is not None]
    report['coverage'].update(functions=len(rows), large_static_frames=len(large_static))
    report['frames'] = large_static[:top]
    report['unbounded_dynamic'] = [r for r in rows if r['qualifier'] == 'dynamic']
    report['bounded_dynamic'] = [r for r in rows if r['qualifier'] == 'dynamic,bounded']
    return report


def text_lines(report):
    yield f"S04 {report['build_config']}: {report['build_dir']}"
    coverage = report['coverage']
    yield (f"{coverage['usable_su_files']}/{coverage['su_files']} usable .su files; "
           f"{coverage['functions']} function records; {coverage['large_static_frames']} large static frames")
    for key, title in (('frames', 'Large static frames'), ('unbounded_dynamic', 'Dynamic (no reported bound)'),
                       ('bounded_dynamic', 'Dynamic (compiler-bounded)')):
        yield f"{title} ({len(report[key])} shown):"
        for row in report[key]:
            yield (f"  {row['bytes']} B {row['qualifier']} {row['priority'] or '-'} "
                   f"{row['source_file']}:{row['line']}:{row['column']}: {row['signature']} [{row['object_path']}]")
    for item in report['gaps']:
        yield (f"incomplete [{item['code']}] {item['file']}:{item.get('line', 1)}: "
               f"{item['reason']} [{item['id']}]")


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError('expected a positive integer')
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--build-dir', type=Path, required=True)
    parser.add_argument('--build-config', required=True)
    parser.add_argument('--warn-bytes', type=positive_int, default=1024)
    parser.add_argument('--high-bytes', type=positive_int, default=2048)
    parser.add_argument('--top', type=positive_int, default=20)
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = parser.parse_args(argv)
    if not args.build_config.strip() or args.high_bytes < args.warn_bytes:
        parser.error('use a nonempty configuration and high-bytes >= warn-bytes')
    report = scan(args.build_dir, args.build_config, args.warn_bytes, args.high_bytes, args.top)
    if args.format == 'json':
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        print('\n'.join(text_lines(report)))
    return report['exit']


if __name__ == '__main__':
    sys.exit(main())
