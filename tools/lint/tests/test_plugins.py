"""Black-box checks for explicit plugin loading and bbt-check's JSON/exit contract."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent, indent
import unittest


CLI = Path(__file__).resolve().parents[1] / 'bbt_check.py'
B01_KEY = 'design.vector-borrow-invalidation'
DEMO_KEY = 'design.demo'
DEMO_BAD_EXAMPLE = 'int sample() { return 0; }'
DEMO_FIX = dict(intent='返回成功标记', advice='将返回值改为 1',
                example='int sample() { return 1; }')
DEMO_GUIDANCE = dict(
    title='检查示例返回值', why='调用方需要成功标记',
    bad_example=DEMO_BAD_EXAMPLE, caveats='仅适用于此示例契约', solutions=[DEMO_FIX],
)
B01_SOURCE = '''#include <vector>
int old_reference() {
    std::vector<int> v{1};
    int& x = v[0];
    v.push_back(2);
    return x;
}
'''


class PluginCliTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(CLI.is_file(), f'CLI under test is missing: {CLI}')
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.work / 'scan'
        self.root.mkdir()
        self.source = self.root / 'sample.cpp'
        self.source.write_text('int sample() { return 0; }\n', encoding='utf-8')
        self.header = self.root / 'api.hpp'
        self.header.write_bytes(b'#pragma once\n')
        self.cdb = self.root / 'compile_commands.json'
        self.command = dict(directory=str(self.root), file=str(self.source),
                            arguments=['c++', '-std=c++17', '-c', str(self.source)])
        self.write_cdb(self.command)

    def write_cdb(self, *entries):
        self.cdb.write_text(json.dumps(entries), encoding='utf-8')

    def package(self, *, package='demo', check_id='X01', slug='demo',
                status='violation', body=None, api=1, version='1.0',
                contract='demo-v1', directory=None, marker=None, inspect_body=None,
                async_run=False, async_inspect=False, facts=None,
                finding_contract='demo-v1', guidance=DEMO_GUIDANCE):
        directory = directory or self.work / 'installed' / package
        directory.mkdir(parents=True)
        if body is None:
            facts = {'fixture': 'demo'} if facts is None else facts
            evidence = (f', contract={finding_contract!r}'
                        if status == 'violation' and finding_contract is not None else '')
            body = f'''
                if 'sample.cpp' in ctx.sources:
                    result.add('sample.cpp', 1, 'sample',
                               '合成诊断' if ctx.lang == 'zh' else 'Synthetic finding',
                               {facts!r}, status={status!r}{evidence})
            '''
        script = directory / 'plugin.py'
        prefix = (f'from pathlib import Path\nPath({str(marker)!r}).touch()\n'
                  if marker is not None else '')
        inspect_def = 'async def' if async_inspect else 'def'
        run_def = 'async def' if async_run else 'def'
        inspect = (f'{inspect_def} inspect(ctx, path, tree, lookup):\n'
                   + indent(dedent(inspect_body).strip() + '\n', '    ')
                   if inspect_body is not None else '')
        guide = f'def guide(zh):\n    return {guidance!r}\n' if guidance is not None else ''
        guide_arg = ', guidance=guide' if guide else ''
        script.write_text(
            prefix + 'from design import Check\n'
            f'API = {api!r}\nVERSION = {version!r}\nCONTRACT = {contract!r}\n'
            f'{run_def} run(ctx, result):\n' + indent(dedent(body).strip() + '\n', '    ')
            + inspect + guide
            + f'CHECKS = [Check({check_id!r}, {slug!r}, "contract", run{guide_arg})]\n',
            encoding='utf-8',
        )
        manifest = directory / 'plugin.json'
        manifest.write_text(json.dumps(dict(
            package=package, version='1.0', api=1, sha256=self.digest(script),
            contract='demo-v1', headers={'api.hpp': self.digest(self.header)},
        )), encoding='utf-8')
        return manifest

    @staticmethod
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def update_manifest(path, **fields):
        manifest = json.loads(path.read_text(encoding='utf-8'))
        manifest.update(fields)
        path.write_text(json.dumps(manifest), encoding='utf-8')

    def invoke(self, expected, *, checks=(), plugins=(), advisory=False, cdb=None,
               tus=(), output='json'):
        command = [sys.executable, '-IB', str(CLI), '--root', str(self.root),
                   '--format', output, '--lang', 'zh']
        if cdb is not None:
            command += ['--cdb', str(cdb)]
        for tu in tus:
            command += ['--tu', tu]
        if advisory:
            command.append('--advisory')
        for check in checks:
            command += ['--check', check]
        for plugin in plugins:
            command += ['--plugin', str(plugin)]
        proc = subprocess.run(command, cwd=self.root, capture_output=True,
                              encoding='utf-8', timeout=30, check=False)
        detail = f'{command!r}\nstdout: {proc.stdout}\nstderr: {proc.stderr}'
        self.assertEqual(proc.returncode, expected, detail)
        self.assertNotIn('Traceback (most recent call last)', proc.stderr, detail)
        if output == 'diagnostic':
            return proc.stdout
        try:
            report = json.loads(proc.stdout)
        except json.JSONDecodeError as error:
            self.fail(f'No valid JSON report: {error}\n{detail}')
        self.assertEqual(report['exit'], expected, detail)
        self.assertIsInstance(report['findings'], list, detail)
        self.assertIsInstance(report['gaps'], list, detail)
        if expected == 2:
            self.assertTrue(report['gaps'], detail)
            for gap in report['gaps']:
                self.assertLessEqual({'id', 'code', 'file', 'line', 'reason'}, set(gap), detail)
                self.assertTrue(gap['code'], detail)
                self.assertIsInstance(gap['reason'], str, detail)
                self.assertTrue(gap['reason'].strip(), detail)
        else:
            self.assertEqual(report['gaps'], [], detail)
        return report

    def assert_gap_mentions(self, report, token):
        self.assertIn(str(token), json.dumps(report['gaps'], ensure_ascii=False))

    def assert_demo_finding(self, report, *, severity, status, facts=None):
        findings = [row for row in report['findings'] if row['id'] == 'X01']
        self.assertEqual(len(findings), 1, report)
        finding = findings[0]
        self.assertEqual({field: finding[field] for field in (
            'id', 'key', 'file', 'line', 'severity', 'status', 'symbol', 'facts', 'message',
        )}, dict(id='X01', key=DEMO_KEY, file='sample.cpp', line=1,
                 severity=severity, status=status, symbol='sample',
                 facts={'fixture': 'demo'} if facts is None else facts, message='合成诊断'))
        self.assertIsInstance(finding['fingerprint'], str)
        self.assertTrue(finding['fingerprint'])
        return finding

    def test_missing_explicit_package_and_unregistered_rule_are_gaps(self):
        missing = self.work / 'missing-demo' / 'plugin.json'
        report = self.invoke(2, checks=('B01',), plugins=(missing,))
        self.assert_gap_mentions(report, 'missing-demo')
        for unknown in ('X01', 'design.not-registered'):
            with self.subTest(unknown=unknown):
                report = self.invoke(2, checks=('B01', unknown))
                self.assert_gap_mentions(report, unknown)

    def test_incompatible_package_metadata_and_exports(self):
        cases = (
            ('manifest-api', {'api': 99}, {}, 'api'),
            ('export-api', {}, {'api': 99}, 'api'),
            ('export-version', {}, {'version': '9.9'}, 'version'),
            ('export-contract', {}, {'contract': 'other-contract'}, 'contract'),
        )
        for index, (name, manifest_fields, exports, field) in enumerate(cases):
            with self.subTest(name=name):
                manifest = self.package(directory=self.work / f'metadata-{index}', **exports)
                self.update_manifest(manifest, **manifest_fields)
                report = self.invoke(2, checks=('B01',), plugins=(manifest,))
                details = json.dumps(report['gaps'], ensure_ascii=False)
                self.assertTrue(str(manifest) in details or 'demo' in details, details)
                self.assertIn(field, details.lower())
                if name == 'manifest-api':
                    self.assertTrue(any(gap['code'] == 'PLUGIN'
                                        and str(manifest) in gap['reason']
                                        and 'demo: API 99 incompatible with API 1' in gap['reason']
                                        for gap in report['gaps']), details)
                self.assertEqual(report['findings'], [])

    def test_tampered_plugin_does_not_execute(self):
        marker = self.work / 'imported'
        manifest = self.package(marker=marker)
        with manifest.with_name('plugin.py').open('ab') as script:
            script.write(b'# changed after hashing\n')
        report = self.invoke(2, checks=('B01',), plugins=(manifest,))
        self.assert_gap_mentions(report, 'demo')
        self.assertFalse(marker.exists(), 'plugin was imported before hash verification')

    def test_changed_or_missing_header_breaks_contract(self):
        manifest = self.package()
        self.header.write_bytes(b'#pragma once\nint changed();\n')
        for state in ('changed', 'missing'):
            with self.subTest(state=state):
                report = self.invoke(2, checks=('X01',), plugins=(manifest,))
                self.assert_gap_mentions(report, 'api.hpp')
                self.assertEqual(report['findings'], [])
            if state == 'changed':
                self.header.unlink()

    def test_manifest_fields_are_required_even_when_headers_can_be_empty(self):
        manifest = self.package()
        fields = json.loads(manifest.read_text(encoding='utf-8'))
        for field in ('package', 'version', 'api', 'sha256', 'contract', 'headers'):
            with self.subTest(field=field):
                manifest.write_text(json.dumps({key: value for key, value in fields.items()
                                               if key != field}), encoding='utf-8')
                report = self.invoke(2, checks=('B01',), plugins=(manifest,))
                self.assert_gap_mentions(report, field)

    def test_framework_contract_cannot_omit_header_evidence(self):
        manifest = self.package()
        self.update_manifest(manifest, headers={})
        report = self.invoke(2, checks=('B01',), plugins=(manifest,))
        self.assert_gap_mentions(report, 'demo')

    def test_registry_rejects_key_and_alias_collisions(self):
        demo = self.package()
        duplicate_key = self.package(package='duplicate-key', check_id='X02')
        report = self.invoke(2, checks=('B01',), plugins=(demo, duplicate_key))
        self.assert_gap_mentions(report, 'design.demo')
        duplicate_alias = self.package(package='duplicate-alias', check_id='B01', slug='other')
        report = self.invoke(2, checks=('B01',), plugins=(duplicate_alias,))
        self.assert_gap_mentions(report, 'B01')

    def test_scan_tree_cannot_supply_or_shadow_an_explicit_package(self):
        marker = self.work / 'scan-imported'
        trusted_marker = self.work / 'trusted-imported'
        decoy = self.package(directory=self.root / 'demo', marker=marker)
        trusted = self.package(marker=trusted_marker)

        report = self.invoke(2, checks=('X01',))
        self.assert_gap_mentions(report, 'X01')
        self.assertFalse(marker.exists())
        for path in (decoy, Path('..') / trusted.relative_to(self.work)):
            with self.subTest(path=path):
                self.invoke(2, checks=('X01',), plugins=(path,))
                self.assertFalse(marker.exists())
                self.assertFalse(trusted_marker.exists())

        report = self.invoke(1, checks=('X01',), plugins=(trusted,))
        self.assert_demo_finding(report, severity='error', status='violation')
        self.assertTrue(trusted_marker.exists())
        self.assertFalse(marker.exists(), 'scanned copy executed instead of the trusted package')

    def test_warning_error_and_advisory_keep_status_separate(self):
        candidate = self.package(status='candidate', contract='none')
        self.update_manifest(candidate, contract='none', headers={})
        report = self.invoke(0, checks=('demo', 'X01', 'design.demo'), plugins=(candidate,))
        self.assertEqual(report['checks'], ['X01'])
        self.assert_demo_finding(report, severity='warning', status='candidate')

        violation = self.package(directory=self.work / 'violation')
        strict = self.invoke(1, checks=('design.demo',), plugins=(violation,))
        advisory = self.invoke(0, checks=('design.demo',), plugins=(violation,), advisory=True)
        error = self.assert_demo_finding(strict, severity='error', status='violation')
        warning = self.assert_demo_finding(advisory, severity='warning', status='violation')
        self.assertEqual(error['fingerprint'], warning['fingerprint'])
        for report, finding in ((strict, error), (advisory, warning)):
            self.assertEqual(finding['contract_ref'], 'demo-v1')
            self.assertEqual(report['guidance'][DEMO_KEY], DEMO_GUIDANCE)
        text = self.invoke(1, checks=(DEMO_KEY,), plugins=(violation,), output='diagnostic')
        self.assertIn('错误示例：\n    ' + DEMO_BAD_EXAMPLE, text)
        self.assertIn(f"建议：{DEMO_FIX['intent']} — {DEMO_FIX['advice']}\n    {DEMO_FIX['example']}", text)

    def test_runtime_gap_wins_over_error_and_is_not_downgraded(self):
        demo = self.package()
        broken = self.package(package='broken', check_id='X02', slug='broken',
                              body='raise RuntimeError("fixture runtime failure")')
        for advisory, severity in ((False, 'error'), (True, 'warning')):
            with self.subTest(advisory=advisory):
                report = self.invoke(2, checks=('X02', 'X01'), plugins=(demo, broken),
                                     advisory=advisory)
                self.assertEqual(report['checks'], ['X01', 'X02'])
                self.assert_gap_mentions(report, 'X02')
                self.assert_demo_finding(report, severity=severity, status='violation')

    def test_callbacks_must_be_synchronous_and_return_none(self):
        self.source.write_text(B01_SOURCE, encoding='utf-8')
        builtin = self.invoke(0, checks=('B01',))
        self.assertTrue(builtin['findings'], builtin)
        cases = (
            ('async-function', True, 'pass'),
            ('generator-function', False, 'yield None'),
            ('async-generator-function', True, 'yield None'),
            ('returns-awaitable', False, '''
                class Deferred:
                    def __await__(self):
                        return iter(())
                return Deferred()
            '''),
            ('returns-iterator', False, 'return iter(())'),
            ('returns-scalar', False, 'return 0'),
        )
        for callback in ('inspect', 'run'):
            for case, asynchronous, body in cases:
                with self.subTest(callback=callback, case=case):
                    options = (dict(inspect_body=body, async_inspect=asynchronous, body='pass')
                               if callback == 'inspect' else dict(body=body, async_run=asynchronous))
                    manifest = self.package(directory=self.work / f'{callback}-{case}', **options)
                    report = self.invoke(2, checks=('B01', 'X01'), plugins=(manifest,))
                    self.assertEqual(report['parsed'], builtin['parsed'])
                    self.assertEqual(report['findings'], builtin['findings'])

    def test_invalid_violation_evidence_or_guidance_retains_finding(self):
        cases = [
            ('empty-facts', dict(facts={})),
            ('non-dict-facts', dict(facts=['fixture'])),
            ('missing-contract', dict(finding_contract=None)),
            ('empty-contract', dict(finding_contract='')),
            ('non-string-contract', dict(finding_contract=1)),
            ('missing-guidance', dict(guidance=None)),
            ('empty-solutions', dict(guidance=dict(DEMO_GUIDANCE, solutions=[]))),
        ]
        for field in ('title', 'why', 'bad_example', 'caveats'):
            cases.append((f'empty-{field}', dict(guidance=dict(DEMO_GUIDANCE, **{field: ''}))))
        for field in ('intent', 'advice', 'example'):
            guide = dict(DEMO_GUIDANCE, solutions=[{**DEMO_FIX, field: ''}])
            cases.append((f'empty-solution-{field}', dict(guidance=guide)))

        for case, options in cases:
            with self.subTest(case=case):
                manifest = self.package(directory=self.work / case, **options)
                # Validation follows status, not the severity after --advisory.
                report = self.invoke(2, checks=('X01',), plugins=(manifest,), advisory=True)
                self.assertTrue(any(gap['code'] == 'RESULT' and gap['id'] == 'X01'
                                    for gap in report['gaps']), report)
                self.assert_demo_finding(report, severity='warning', status='violation',
                                         facts=options.get('facts'))

    def test_zero_tus_missing_cdb_and_conflicting_entries_are_gaps(self):
        for case in ('zero-tus', 'missing-default', 'conflicting-entries', 'missing-explicit'):
            with self.subTest(case=case):
                cdb = None
                if case == 'zero-tus':
                    self.write_cdb()
                elif case == 'missing-default':
                    self.cdb.unlink()
                elif case == 'conflicting-entries':
                    alt = dict(self.command, arguments=self.command['arguments'] + ['-DMODE=2'])
                    self.write_cdb(self.command, alt)
                else:
                    self.write_cdb(self.command)
                    cdb = self.work / 'absent-cdb.json'
                report = self.invoke(2, checks=('B01',), cdb=cdb)
                self.assertEqual(report['findings'], [])

    def test_malformed_cdb_entries_do_not_hide_valid_tu_or_escape_selection(self):
        self.source.write_text(B01_SOURCE, encoding='utf-8')
        other = self.root / 'other.cpp'
        other.write_text(B01_SOURCE, encoding='utf-8')
        selected = (self.source.name,)
        builtin = self.invoke(0, checks=('B01',), tus=selected)
        self.assertEqual(builtin['parsed'], list(selected))
        self.assertTrue(builtin['findings'], builtin)
        self.assertTrue(all(row['id'] == 'B01' and row['key'] == B01_KEY
                            and row['file'] == self.source.name for row in builtin['findings']), builtin)

        unassigned = {key: value for key, value in self.command.items() if key != 'file'}
        missing_directory = dict(file=str(other), arguments=['c++', '-std=c++17', '-c', str(other)])
        driver, standard, compile_only, _ = self.command['arguments']
        other_entry = dict(self.command, file=str(other))
        flags = [driver, standard, compile_only]
        cases = (
            ('missing-file', unassigned, selected, 2),
            ('wrong-file-type', dict(unassigned, file=1), selected, 2),
            ('unselected-missing-directory', missing_directory, selected, 0),
            ('selected-missing-directory', missing_directory, (*selected, other.name), 2),
            ('driver-only', dict(other_entry, arguments=[driver]), (*selected, other.name), 2),
            ('flags-only', dict(other_entry, arguments=flags), (*selected, other.name), 2),
            ('repeated-source', dict(other_entry, arguments=[*flags, str(other), str(other)]),
             (*selected, other.name), 2),
        )
        for case, bad_entry, tus, expected in cases:
            with self.subTest(case=case):
                self.write_cdb(bad_entry, self.command)
                report = self.invoke(expected, checks=('B01',), tus=tus)
                self.assertCountEqual(report['targets'], tus)
                self.assertEqual(report['parsed'], builtin['parsed'])
                self.assertEqual(report['findings'], builtin['findings'])

    def test_default_selection_includes_explicit_plugin(self):
        demo = self.package(status='candidate')
        report = self.invoke(0, plugins=(demo,))
        self.assertEqual(report['checks'], sorted(set(report['checks'])))
        self.assertLessEqual({'B01', 'X01'}, set(report['checks']))
        self.assert_demo_finding(report, severity='warning', status='candidate')

    def test_combined_run_preserves_b01_and_reuses_main_ast(self):
        self.source.write_text(B01_SOURCE, encoding='utf-8')
        demo = self.package(inspect_body='''
            if path == 'sample.cpp' and tree:
                # Resolve the reference in `return x;` while the document is open.
                ctx.state['demo-definition'] = lookup('definition', {'line': 5, 'character': 11})
        ''', body='''
            if ctx.ast(result, 'NO_AST') and ctx.state.get('demo-definition'):
                result.add('sample.cpp', 1, 'sample', '合成诊断',
                           {'fixture': 'demo'}, contract='demo-v1', status='violation')
        ''')
        builtin = self.invoke(0, checks=('B01',))
        solo = self.invoke(1, checks=('X01',), plugins=(demo,))
        combined = self.invoke(1, checks=('X01', 'B01'), plugins=(demo,), cdb=self.cdb)

        self.assertEqual(combined['checks'], ['B01', 'X01'])
        self.assertTrue(builtin['findings'], builtin)
        self.assertTrue(all(row['id'] == 'B01' and row['key'] == B01_KEY
                            for row in builtin['findings']), builtin)
        self.assert_demo_finding(solo, severity='error', status='violation')
        self.assertCountEqual(combined['findings'], builtin['findings'] + solo['findings'])
        self.assertIn(B01_KEY, combined['guidance'])
        self.assertNotIn('B01', combined['guidance'])
        for report in (builtin, solo, combined):
            metrics = report['metrics']
            self.assertLessEqual({'processes', 'tu_ast', 'header_ast'}, set(metrics))
            self.assertEqual(metrics['tu_ast'], 1, report)
        self.assertEqual(combined['metrics']['processes'], builtin['metrics']['processes'])


if __name__ == '__main__':
    unittest.main()
