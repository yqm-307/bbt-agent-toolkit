"""One clangd session for the selected C++ checks. Run with python3 -IB."""
import sys

if not sys.flags.isolated:
    print('Run bbt-check with python3 -IB to isolate imports from the scanned project.', file=sys.stderr)
    sys.exit(2)

import argparse
from contextlib import redirect_stdout
import os
from pathlib import Path
import re
from types import MappingProxyType

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / 'core'), str(HERE)]

from check_packages import ast_input_gap, builtin_requests, invoke, select
from check_report import Report
from design import Result
from design_ast import analyze
from rules.stack_objects import STACK_CHECKS, s01_cutoffs


SUFFIXES = {'.cc', '.cpp', '.cxx', '.C', '.c++'}


def parse_header_roots(values):
    roots = {}
    for value in values:
        package, _, directory = value.partition('=')
        if not package.strip() or not directory:
            raise ValueError(f'expected --header-root PACKAGE=DIR, got {value!r}')
        if package in roots:
            raise ValueError(f'duplicate --header-root for package {package!r}')
        path = Path(directory)
        if (not path.is_absolute() or not path.is_dir() or path.resolve(strict=True) != path
                or HERE.is_relative_to(path)):
            raise ValueError(f'--header-root {value!r} requires an existing canonical absolute directory '
                             'without symlinks that does not contain the tool installation')
        roots[package] = path
    return roots


def inputs(root, selected, gap):
    if selected:
        for name in sorted(set(selected)):
            file = root / name
            if Path(name).is_absolute() or '..' in Path(name).parts or file.suffix not in SUFFIXES:
                gap('TARGET', 'select a relative C++ source under --root', name)
            else:
                yield file
        return

    def failed(error):
        gap('TARGET', str(error), error.filename or '.')

    for directory, dirs, files in os.walk(root, onerror=failed):
        if '.git' in dirs:
            dirs.remove('.git')
        for child in dirs:
            path = Path(directory) / child
            if path.is_symlink():
                gap('TARGET', 'symlink directory skipped; select explicit --tu files', str(path))
        for name in files:
            if Path(name).suffix in SUFFIXES:
                yield Path(directory) / name


def load_sources(root, selected, report):
    sources = {}
    gap = ast_input_gap(report)
    files = sorted(set(inputs(root, selected, gap)))
    for file in files:
        path = file.relative_to(root).as_posix()
        report.data['targets'].append(path)
        try:
            if file.resolve() != file or not file.is_file():
                raise ValueError('expected a regular source file, not a symlink')
            sources[path] = file.read_text(encoding='utf-8')
        except (OSError, UnicodeError, ValueError, RuntimeError) as error:
            gap('TARGET', str(error), path)
    if not files:
        gap('TARGET', 'no C++ translation units selected; verify --root and --tu')
    return sources


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(map(freeze, value))
    if type(value) in (str, int, bool, type(None)):
        return value
    raise ValueError(f'unsupported context value: {type(value).__name__}')


def parse_dep_roots(values, root):
    roots = []
    seen = set()
    for value in values:
        path = Path(value)
        if (not value or not path.is_absolute() or not path.is_dir() or path.resolve(strict=True) != path
                or HERE.is_relative_to(path) or path == root):
            raise ValueError(f'--dep-root {value!r} requires an existing canonical absolute directory '
                             'without symlinks distinct from --root and outside the tool installation')
        if path in seen:
            raise ValueError(f'duplicate --dep-root {value!r}')
        seen.add(path)
        roots.append(path)
    return tuple(roots)


def _resolve_declaration_header(root, dep_roots, path):
    if not isinstance(path, str) or not path or '\x00' in path:
        raise ValueError(f'invalid declaration header: {path!r}')
    candidate = Path(path)
    if candidate.is_absolute():
        file = candidate
        if (not any(file.is_relative_to(dep_root) for dep_root in dep_roots)
                or file.is_relative_to(HERE)):
            raise ValueError(f'invalid declaration header outside --dep-root: {path}')
    else:
        file = root / path
        if not file.is_relative_to(root) or file.relative_to(root).as_posix() != path:
            raise ValueError(f'invalid declaration header: {path}')
    if file.resolve() != file or file.suffix not in {'.h', '.hh', '.hpp', '.hxx'} or not file.is_file():
        raise ValueError(f'invalid declaration header: {path}')
    return file


class Context:
    """One package's analysis state. The source text and ASTs are shared, not re-parsed."""
    def __init__(self, root, cdb, sources, trees, lang, checks, options, shared, exports_requested, *,
                 header_root, pinned_headers, dep_roots):
        self.root, self.cdb, self.lang = root, cdb, lang
        self._header_root = header_root
        self._pinned_headers = MappingProxyType(pinned_headers)
        self._dep_roots = tuple(dep_roots)
        self.sources = MappingProxyType(sources)
        self.checks = frozenset(c.source_ref for c in checks)
        self.options = options
        self.shared = MappingProxyType(shared)
        self.exports_requested = exports_requested
        self.state = {}
        self.partial = set()
        self.declarations: set[str] | frozenset[str] = set()
        self._trees = trees
        self._exports = None

    def publish_context(self, key, value):
        if self._exports is None or not isinstance(key, str) or not key.strip():
            raise ValueError('publish context under a nonempty key during publish_context(ctx)')
        if key in self.shared or key in self._exports:
            raise ValueError(f'duplicate shared context key: {key}')
        self._exports[key] = freeze(value)

    @property
    def header_root(self):
        return self._header_root

    @property
    def pinned_headers(self):
        return self._pinned_headers

    @property
    def dep_roots(self):
        return self._dep_roots

    def ast(self, result, code='NO_AST'):
        # The driver reports missing input once per TU, also for checks not calling ast().
        return tuple(self._trees)


def run_checks(args, root, sources, packages, report, missing_commands, dep_roots):
    cdb = args.cdb.resolve() if args.cdb else root / 'compile_commands.json'
    report.data['cdb'] = str(cdb)
    input_gap = ast_input_gap(report)
    if not cdb.is_file():
        for path in sources:
            input_gap('NO_BUILD_DB', f'generate a compilation database: {cdb}', path)
        missing_commands.update(sources)
        return

    trees, active, headers, shared = [], {}, {}, {}
    uses_shared = any(check.uses_shared for _, _, checks, _, _ in packages for check in checks)
    stack = STACK_CHECKS.intersection(report.data['checks'])

    def package_gap(name, module, checks, code, reason, path='.'):
        affects_stack = stack and (any(c.source_ref in STACK_CHECKS for c in checks)
                                   or hasattr(module, 'publish_context'))
        report.gap(code, reason, path, rule='S07' if affects_stack else name)

    for pin, module, checks, header_root, pinned_headers in packages:
        ctx = Context(root, cdb, sources, trees, args.lang, checks, args.options, shared, uses_shared,
                      header_root=header_root, pinned_headers=pinned_headers, dep_roots=dep_roots)
        name = pin['package']
        if hasattr(module, 'prepare'):
            try:
                invoke(module.prepare, ctx)
                ctx.declarations = frozenset(ctx.declarations)
                for path in sorted(ctx.declarations):
                    file = _resolve_declaration_header(root, dep_roots, path)
                    if path not in headers:
                        headers[path] = file.read_text(encoding='utf-8')
                ctx.sources = MappingProxyType(sources | {p: headers[p] for p in ctx.declarations})
            except (Exception, SystemExit) as error:
                package_gap(name, module, checks, 'PREPARE', f'{name}: {error!r}; check plugin and headers')
                continue
        active[name] = (module, checks, ctx)

    def inspect(path, tree, lookup):
        for name, (module, checks, ctx) in list(active.items()):
            if hasattr(module, 'inspect') and (path in sources or path in ctx.declarations):
                try:
                    invoke(module.inspect, ctx, path, tree, lookup)
                except (Exception, SystemExit) as error:
                    package_gap(name, module, checks, 'INSPECT', f'{name}: {error!r}; check plugin and inputs', path)
                    del active[name]

    seen = set()
    try:
        for path, tree, errors, _ in analyze(root, cdb, sources, args.timeout, inspect=inspect,
                                            declaration_sources=headers, metrics=report.data['metrics'],
                                            missing_commands=missing_commands):
            seen.add(path)
            if errors:
                input_gap('NO_AST', '; '.join(errors), path)
            elif path in sources:
                trees.append((path, tree))
                report.data['parsed'].append(path)
    except Exception as error:
        input_gap('ANALYSIS', f'{error!r}; check clangd and --cdb')
    for path in sorted(sources.keys() - seen):
        input_gap('NO_AST', 'missing compilation command or failed analysis; check --cdb', path)

    for ctx in (item[2] for item in active.values()):
        ctx.partial = set(report.data['targets']) - set(report.data['parsed'])
    if uses_shared:
        for name, (module, checks, ctx) in active.items():
            if hasattr(module, 'publish_context'):
                ctx._exports = {}
                try:
                    invoke(module.publish_context, ctx)
                    shared.update(ctx._exports)
                except (Exception, SystemExit) as error:
                    package_gap(name, module, checks, 'PUBLISH_CONTEXT', f'{name}: {error!r}; verify plugin context')
                finally:
                    ctx._exports = None

    for name, (_, checks, ctx) in active.items():
        for check in checks:
            result = Result(check)
            gap_rule = 'S07' if check.source_ref in STACK_CHECKS else check.source_ref
            try:
                invoke(check.run, ctx, result)
            except (Exception, SystemExit) as error:
                report.gap('CHECK', f'{name}/{check.key}: {error!r}; verify rule and inputs', rule=gap_rule)
            try:
                report.collect(name, result)
            except (Exception, SystemExit) as error:
                report.gap('RESULT', f'{name}/{check.key}: {error!r}; verify rule output', rule=gap_rule)


def stack_coverage(report, missing_commands):
    data = report.data
    if STACK_CHECKS.intersection(data['checks']):
        data['stack_coverage'] = dict(
            scanned_tus=len(data['parsed']), target_tus=len(data['targets']),
            missing_compile_commands=len(missing_commands),
            missing_command_files=sorted(missing_commands),
            known_layout_objects=data['provenance'].get('design.large-auto-object', {}).get('known_layout_objects', 0),
            unknown_layout_objects=sum(gap['code'] == 'STACK_LAYOUT_UNKNOWN' for gap in data['gaps']))


def parse_options(values):
    options = {}
    for value in values:
        match = re.fullmatch(r'([A-Za-z][\w-]*\.[A-Za-z][\w-]*)=([0-9]+)', value, re.ASCII)
        if not match or not (number := int(match[2])) or match[1] in options:
            raise ValueError(f'expected unique --option <rule>.<key>=<positive-int>: {value!r}')
        options[match[1]] = number
    return MappingProxyType(options)


def parse_timeout(values):
    timeout = 12
    for value in values:
        try:
            timeout = int(value)
        except ValueError as error:
            raise ValueError(f'--timeout requires an integer, got {value!r}') from error
        if timeout <= 0:
            raise ValueError('--timeout must be positive')
    return timeout


def main():
    parser = argparse.ArgumentParser(prog='bbt-check', allow_abbrev=False)
    parser.add_argument('--root', required=True, type=Path, help='target source directory')
    parser.add_argument('--cdb', type=Path, help='default: ROOT/compile_commands.json')
    parser.add_argument('--tu', action='append', help='relative C++ file; repeat to limit scope')
    parser.add_argument('--plugin', type=Path, action='append', default=[], help='absolute trusted manifest; repeatable')
    parser.add_argument('--header-root', metavar='PACKAGE=DIR', action='append', default=[],
                        help='canonical absolute directory of pinned contract headers; repeatable')
    parser.add_argument('--dep-root', metavar='DIR', action='append', default=[],
                        help='canonical absolute directory of dependency headers to inspect for declarations; repeatable')
    parser.add_argument('--check', action='append', help='rule ID, key or slug; repeatable, excludes opt-in rules by default')
    parser.add_argument('--option', action='append', default=[], metavar='RULE.KEY=INT', help='positive integer rule option')
    parser.add_argument('--lang', choices=['en', 'zh'], default='en')
    parser.add_argument('--format', choices=['diagnostic', 'json'], default='diagnostic')
    parser.add_argument('--advisory', action='store_true', help='downgrade violations, never missing inputs')
    parser.add_argument('--timeout', action='append', default=[], help='seconds to wait for each clangd response or exit')
    args = parser.parse_args()
    report = Report(args.lang, args.advisory)
    report.data['checks'], unmatched = builtin_requests(args.check)
    sources = {}
    missing_commands = set()
    with redirect_stdout(sys.stderr):
        try:
            root = args.root.resolve(strict=True)
            if not root.is_dir() or HERE.is_relative_to(root):
                raise ValueError('use a source directory that does not contain the tool installation')
            args.timeout = parse_timeout(args.timeout)
            header_roots = parse_header_roots(args.header_root)
            dep_roots = parse_dep_roots(args.dep_root, root)
            args.options = parse_options(args.option)
            packages = list(select(root, args.plugin, args.check, report, header_roots))
            unmatched = False  # select() resolves requests against the full registry.
            try:
                s01_cutoffs(args.options)
            except ValueError as error:
                rule = 'S07' if STACK_CHECKS.intersection(report.data['checks']) else 'INPUT'
                report.gap('S01_OPTIONS', str(error), rule=rule)
            else:
                sources = load_sources(root, args.tu, report)
                if sources and packages:
                    run_checks(args, root, sources, packages, report, missing_commands, dep_roots)
        except Exception as error:
            ast_input_gap(report, unmatched=unmatched)('INPUT', repr(error))
    stack_coverage(report, missing_commands)
    return report.emit(args.format, sources)


if __name__ == '__main__':
    sys.exit(main())
