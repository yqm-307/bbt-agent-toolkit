"""Black-box CLI checks for optional declaration probes (README, plugin API 1)."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent, indent
import unittest


CLI = Path(__file__).resolve().parents[1] / 'bbt_check.py'
HEADER_TEXT = 'inline int declaration_probe() { return 7; }\n'
REQUEST_HEADER = "ctx.declarations.add('api.hpp')"
PREPARE = f'def prepare(ctx):\n    {REQUEST_HEADER}\n'
INSPECT = '''
    ctx.state.setdefault('inspected', []).append(path)
    if path.endswith('.hpp'):
        assert tree, f'missing header AST: {path}'
        ctx.state.setdefault('symbols', []).extend(
            symbol['name'] for symbol in lookup('documentSymbol', {'line': 0, 'character': 11})
        )
'''
RUN = '''
    result.add('sample.cpp', 1, 'sample', 'Declaration probe evidence', {
        'inspected': sorted(ctx.state.get('inspected', [])),
        'symbols': ctx.state.get('symbols', []),
        'header_source': ctx.sources.get('api.hpp'),
        'sources': sorted(ctx.sources),
        'ast': sorted(path for path, _ in ctx.ast(result)),
    })
'''


class DeclarationCliTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.work / 'scan'
        self.root.mkdir()
        self.source = self.root / 'sample.cpp'
        self.source.write_text('int sample() { return 0; }\n', encoding='utf-8')
        self.header = self.root / 'api.hpp'
        self.header.write_text(HEADER_TEXT, encoding='utf-8')
        self.write_cdb(self.command(self.source))

    def command(self, source, *flags):
        return dict(directory=str(self.root), file=str(source),
                    arguments=['c++', '-std=c++17', '-c', str(source), *flags])

    def write_cdb(self, *entries):
        (self.root / 'compile_commands.json').write_text(json.dumps(entries), encoding='utf-8')

    def declaration_package(self, name, check, prepare=None):
        directory = self.work / 'installed' / name
        directory.mkdir(parents=True)
        payload = (
            'from design import Check\nAPI = 1\nVERSION = "1.0"\nCONTRACT = "none"\n'
            + (prepare or '')
            + 'def inspect(ctx, path, tree, lookup):\n' + indent(dedent(INSPECT), '    ')
            + 'def run(ctx, result):\n' + indent(dedent(RUN), '    ')
            + f'CHECKS = [Check({check!r}, {name!r}, "clue", run)]\n'
        ).encode('utf-8')
        (directory / 'plugin.py').write_bytes(payload)
        manifest = directory / 'plugin.json'
        manifest.write_text(json.dumps(dict(package=name, version='1.0', api=1,
                                            sha256=hashlib.sha256(payload).hexdigest(),
                                            contract='none', headers={})), encoding='utf-8')
        return manifest

    def invoke(self, expected, *, checks, plugins):
        command = [sys.executable, '-IB', str(CLI), '--root', str(self.root), '--format', 'json']
        for check in checks:
            command += ['--check', check]
        for plugin in plugins:
            command += ['--plugin', str(plugin)]
        proc = subprocess.run(command, cwd=self.root, capture_output=True,
                              encoding='utf-8', timeout=30, check=False)
        detail = f'{command!r}\nstdout: {proc.stdout}\nstderr: {proc.stderr}'
        self.assertEqual(proc.returncode, expected, detail)
        self.assertNotIn('Traceback (most recent call last)', proc.stderr, detail)
        try:
            report = json.loads(proc.stdout)
        except json.JSONDecodeError as error:
            self.fail(f'No valid JSON report: {error}\n{detail}')
        self.assertEqual(report['exit'], expected, detail)
        if expected == 0:
            self.assertEqual(report['gaps'], [], detail)
        return report

    def add_main(self, *flags):
        other = self.root / 'other.cpp'
        other.write_text('int other() { return 0; }\n', encoding='utf-8')
        self.write_cdb(self.command(self.source), self.command(other, *flags))
        return other.name, self.source.name

    def assert_main_analysis(self, report, mains, *, header_ast):
        self.assertCountEqual(report['targets'], mains, report)
        self.assertCountEqual(report['parsed'], mains, report)
        self.assertEqual(report['metrics'], dict(processes=1, tu_ast=len(mains),
                                                 header_ast=header_ast), report)

    def test_shared_probe_is_visible_only_to_requesters_and_is_not_a_main_tu(self):
        # Different raw commands, with the same analysis flags after filtering.
        mains = self.add_main('-o', str(self.work / 'other.o'))
        plugins = (self.declaration_package('requester', 'X01', PREPARE),
                   self.declaration_package('also-requests', 'X02', PREPARE),
                   self.declaration_package('observer', 'X03'))
        report = self.invoke(0, checks=('X01', 'X02', 'X03'), plugins=plugins)
        self.assert_main_analysis(report, mains, header_ast=1)
        self.assertCountEqual([row['id'] for row in report['findings']],
                              ['X01', 'X02', 'X03'], report)
        for row in report['findings']:
            requests_header = row['id'] != 'X03'
            files = ['api.hpp', *mains] if requests_header else list(mains)
            self.assertEqual(row['facts'], dict(
                inspected=files, sources=files, ast=list(mains),
                symbols=['declaration_probe'] if requests_header else [],
                header_source=HEADER_TEXT if requests_header else None,
            ), row)

    def test_invalid_header_paths_are_not_probed(self):
        outside = self.work / 'outside.hpp'
        outside.write_text(HEADER_TEXT, encoding='utf-8')
        link = self.root / 'alias.hpp'
        link.symlink_to(self.header.name)
        plain = self.root / 'plain.txt'
        plain.write_text(HEADER_TEXT, encoding='utf-8')
        for index, path in enumerate(('../outside.hpp', str(outside), plain.name, link.name)):
            with self.subTest(path=path):
                prepare = f'def prepare(ctx):\n    ctx.declarations.add({path!r})\n'
                manifest = self.declaration_package(f'invalid-{index}', 'X01', prepare)
                report = self.invoke(2, checks=('B01', 'X01'), plugins=(manifest,))
                self.assert_main_analysis(report, [self.source.name], header_ast=0)
                self.assertEqual(report['findings'], [], report)
                self.assertTrue(any(gap['code'] == 'PREPARE' and path in gap['reason']
                                    for gap in report['gaps']), report)

    def test_prepare_requires_synchronous_none_return(self):
        cases = (
            ('async-prepare', f'async def prepare(ctx):\n    {REQUEST_HEADER}\n', 'PLUGIN'),
            ('bad-return', PREPARE + '    return 1\n', 'PREPARE'),
        )
        for name, prepare, code in cases:
            with self.subTest(name=name):
                manifest = self.declaration_package(name, 'X01', prepare)
                report = self.invoke(2, checks=('B01', 'X01'), plugins=(manifest,))
                self.assert_main_analysis(report, [self.source.name], header_ast=0)
                self.assertEqual(report['findings'], [], report)
                self.assertTrue(any(gap['code'] == code and name in gap['reason']
                                    for gap in report['gaps']), report)

    def test_conflicting_main_configurations_report_a_header_gap_without_probing(self):
        mains = self.add_main('-DPROBE_MODE=2')
        manifest = self.declaration_package('requester', 'X01', PREPARE)
        report = self.invoke(2, checks=('X01',), plugins=(manifest,))
        self.assert_main_analysis(report, mains, header_ast=0)
        self.assertEqual([(gap['code'], gap['file']) for gap in report['gaps']],
                         [('NO_AST', 'api.hpp')], report)
        self.assertCountEqual([row['id'] for row in report['findings']], ['X01'], report)
        self.assertEqual(report['findings'][0]['facts']['inspected'], list(mains), report)


if __name__ == '__main__':
    unittest.main()
