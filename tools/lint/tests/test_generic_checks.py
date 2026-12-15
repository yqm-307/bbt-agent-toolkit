"""Standalone general rules through the public CLI and real clangd.

Run with python3 -B -m unittest discover -s tools/lint/tests -v.
The isolated scan roots have a CDB and C++17 input, but no pub, plugin, or
family configuration. No C++ is linked or executed.
"""

from copy import deepcopy
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from _generic_fixtures import FILES, GAP_FILES, HITS, KEYS, loan, materialize, sites


CLI = Path(__file__).resolve().parents[1] / 'bbt_check.py'
CJK = r'[\u3400-\u9fff]'
GUIDE_PROSE = ('title', 'why', 'caveats')
SOLUTION_PROSE = ('intent', 'advice')


def invariant(report):
    """Remove prose only, leaving facts, positions, fingerprints and example code."""
    result = deepcopy(report)
    for row in result['findings']:
        del row['message']
    for guide in result['guidance'].values():
        for name in GUIDE_PROSE:
            del guide[name]
        for solution in guide['solutions']:
            for name in SOLUTION_PROSE:
                del solution[name]
    return result


def guidance_examples(guides):
    # A few real TUs, not a separate stdlib parse per snippet. Track function
    # ranges so a hit in somebody else's bad example cannot satisfy an assertion.
    headers = {
        'vector-examples.cpp': '#include <vector>\n',
        'string-examples.cpp': '#include <string>\n#include <string_view>\n',
        'handle-examples.cpp': '#include <vector>\n#include <memory>\n#include <sstream>\n#include <string>\n',
    }
    files, ranges = dict(headers), {}
    for alias, key in KEYS.items():
        name = ('string-examples.cpp' if alias in ('B22', 'S19') else
                'handle-examples.cpp' if alias in ('I01', 'L01', 'U01') else 'vector-examples.cpp')
        guide = guides[key]
        examples = [guide['bad_example'], *(fix['example'] for fix in guide['solutions'])]
        for number, body in enumerate(examples):
            start = files[name].count('\n') + 1
            files[name] += f'\nint example_{alias}_{number}() {{\n{body}\n}}\n'
            ranges[alias, number] = name, start, files[name].count('\n')
    return files, ranges


class GenericChecks(unittest.TestCase):
    def setUp(self):
        self.assertTrue(CLI.is_file(), f'independent CLI is missing: {CLI}')
        self.assertIsNotNone(shutil.which('clangd'), 'real clangd is required')
        scratch = tempfile.TemporaryDirectory(prefix='bbt-generic-')
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()

    def project(self, name, files, *, cdb_name='compile_commands.json'):
        root = self.base / name
        root.mkdir()
        return root, materialize(root, files, cdb_name=cdb_name)

    def scan(self, root, *selected, lang='en', cdb=None, status=0):
        cli_args = ['--root', str(root), '--format', 'json', '--lang', lang]
        if cdb is not None:
            cli_args += ['--cdb', str(cdb)]
        cli_args.extend(arg for check in selected for arg in ('--check', check))
        before = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
        result = subprocess.run([sys.executable, '-IB', str(CLI), *cli_args], cwd=root,
                                capture_output=True, encoding='utf-8', timeout=45)
        self.assertEqual(result.returncode, status, (cli_args, result.stdout, result.stderr))
        report = json.loads(result.stdout)
        self.assertEqual(report['exit'], status)
        self.assertEqual({path: path.read_bytes() for path in root.rglob('*') if path.is_file()},
                         before, 'scan must not modify inputs or generate object files')
        self.assertEqual(set(report['guidance']), {row['key'] for row in report['findings']})
        return report

    def assert_complete(self, report, checks, count):
        self.assertEqual(report['checks'], sorted(checks))
        self.assertEqual(report['gaps'], [])
        self.assertEqual(report['metrics'], {'processes': 1, 'tu_ast': count, 'header_ast': 0})

    def assert_evidence(self, row, alias, files, hit):
        path, marker, operation, alternate_change = hit
        locations = sites(files[path])
        roles = ('buffer', 'length', 'use') if alias == 'L01' else ('owner', 'borrow', 'change', 'use')
        facts = {}
        for role in roles:
            label = alternate_change if role == 'change' and alternate_change else role
            facts[role] = {'path': path, 'line': locations[f'{marker} {label}']}
        if operation is not None:
            facts['operation'] = operation
        if alias == 'L01':
            facts.update(buffer_name='a', length_name='b')
        symbols = {'B22': 'sv', 'I01': 'i', 'L01': 'a', 'S19': 'sv'}
        self.assertEqual((row['id'], row['key'], row['file'], row['line'], row['symbol']),
                         (alias, KEYS[alias], path, locations[f'{marker} use'], symbols.get(alias, 'r')))
        self.assertEqual((row['status'], row['severity']), ('candidate', 'warning'))
        self.assertEqual(row['facts'], facts)
        self.assertRegex(row['fingerprint'], r'\Asha256:[0-9a-f]{64}\Z')

    def test_eleven_single_selections_equal_the_default_shared_scan(self):
        root, cdb = self.project('mixed', FILES)
        combined = self.scan(root)  # default catalog and default CDB
        self.assert_complete(combined, KEYS, len(FILES))
        self.assertCountEqual([row['id'] for row in combined['findings']], HITS.keys())
        self.assertEqual(len({row['fingerprint'] for row in combined['findings']}), len(HITS))
        union = []
        for index, (alias, key) in enumerate(KEYS.items()):
            with self.subTest(alias=alias):
                selector = (alias, key, key.removeprefix('design.'))[index % 3]
                single = self.scan(root, selector, cdb=cdb)
                self.assert_complete(single, (alias,), len(FILES))
                self.assertEqual(len(single['findings']), 1, single['findings'])
                self.assert_evidence(single['findings'][0], alias, FILES, HITS[alias])
                self.assertEqual(single['guidance'][key], combined['guidance'][key])
                union.extend(single['findings'])
        self.assertCountEqual(combined['findings'], union)

    def test_nested_vector_references_and_value_copy(self):
        owner = 'std::vector<std::vector<int>> v{{1}}'
        path = 'nested.cpp'
        source = '#include <vector>\n' + ''.join((
            loan('deduced_clear', owner, 'auto& r = v.front()', 'v.clear()', 'r.size()'),
            # clangd may spell auto& as value_type& rather than the vector type.
            loan('outer_clear', owner, 'std::vector<int>& r = v.front()', 'v.clear()', 'r.size()'),
            loan('outer_push', owner, 'std::vector<int>& r = v.front()', 'v.push_back({2})', 'r.size()'),
            loan('outer_pop', owner, 'std::vector<int>& r = v.back()', 'v.pop_back()', 'r.size()'),
            loan('copy', owner, 'auto r = v.front()', 'v.clear()', 'r.size()'),
            loan('inner_clear', f'{owner};\n    std::vector<int>& inner = v.front()',
                 'auto& r = inner.front()', 'inner.clear()', 'r'),
        ))
        root, _ = self.project('nested', {path: source})
        checks = ('B01', 'B06', 'V02')
        report = self.scan(root, *checks)
        self.assert_complete(report, checks, 1)
        self.assertEqual(report['parsed'], [path])
        where = sites(source)
        self.assertCountEqual(
            [(row['id'], row['file'], row['line'], row['symbol']) for row in report['findings']],
            [(alias, path, where[f'{case} use'], 'r') for alias, case in (
                ('V02', 'deduced_clear'), ('V02', 'outer_clear'), ('B01', 'outer_push'),
                ('B06', 'outer_pop'), ('V02', 'inner_clear'),
            )],
        )

    def test_unsupported_flow_is_a_gap_and_keeps_earlier_evidence(self):
        root, cdb = self.project('flow', GAP_FILES, cdb_name='custom.json')
        report = self.scan(root, 'V03', 'U01', cdb=cdb, status=2)
        self.assertEqual(report['checks'], ['U01', 'V03'])
        self.assertEqual(len(report['findings']), 1, report['findings'])
        self.assert_evidence(report['findings'][0], 'U01', GAP_FILES,
                             ('flow.cpp', 'rebound', 'reset', None))
        where = sites(GAP_FILES['flow.cpp'])
        self.assertCountEqual([(row['id'], row['code'], row['file'], row['line'])
                               for row in report['gaps']], [
            ('V03', 'BORROW_FLOW', 'flow.cpp', where['nested change']),
            ('U01', 'BORROW_FLOW', 'flow.cpp', where['rebound rebind']),
        ])
        for row in report['gaps']:
            self.assertIsInstance(row['reason'], str)
            self.assertTrue(row['reason'].strip())

    def assert_prose(self, text, lang):
        self.assertIsInstance(text, str)
        if lang == 'zh':
            self.assertRegex(text, CJK)
        else:
            self.assertNotRegex(text, CJK)
            self.assertRegex(text, r'[A-Za-z]')

    def test_bilingual_guidance_and_published_repairs(self):
        root, _ = self.project('bilingual', FILES)
        en = self.scan(root, *KEYS)
        zh = self.scan(root, *reversed(KEYS), lang='zh')
        for lang, report in (('en', en), ('zh', zh)):
            self.assert_complete(report, KEYS, len(FILES))
            self.assertEqual(set(report['guidance']), set(KEYS.values()))
            for row in report['findings']:
                self.assert_prose(row['message'], lang)
            for key, guide in report['guidance'].items():
                with self.subTest(key=key, lang=lang):
                    self.assertNotIn('facts', guide)
                    self.assertNotIn('evidence', guide)
                    for field in GUIDE_PROSE:
                        self.assert_prose(guide[field], lang)
                    self.assertTrue(guide['bad_example'].strip())
                    self.assertIsInstance(guide['solutions'], list)
                    self.assertTrue(guide['solutions'])
                    for sol in guide['solutions']:
                        for field in SOLUTION_PROSE:
                            self.assert_prose(sol[field], lang)
                        self.assertTrue(sol['example'].strip())
                    intents = [sol['intent'] for sol in guide['solutions']]
                    self.assertEqual(len(intents), len(set(intents)))
            # Copying the old value and reading after the change are different
            # repairs. Do not let a single generic translation replace both.
            old, fresh = ((r'(?i)\b(old|original|snapshot|copy)\b', r'(?i)\b(new|current|fresh|reacquir\w*)\b')
                          if lang == 'en' else (r'原|旧|复制|快照', r'新|当前|修改后|重新'))
            for alias in ('B01', 'B22', 'S19'):
                with self.subTest(alias=alias, lang=lang):
                    intents = [sol['intent'] for sol in report['guidance'][KEYS[alias]]['solutions']]
                    self.assertTrue(any(i != j and re.search(old, a) and re.search(fresh, b)
                                        for i, a in enumerate(intents) for j, b in enumerate(intents)),
                                    intents)
        self.assertEqual(invariant(en), invariant(zh))

        # Independently check the documentation's bad and good C++ with the
        # whole catalog. A false positive caused by a different rule still
        # disqualifies a published repair; no syntax gap can masquerade as a fix.
        files, ranges = guidance_examples(en['guidance'])
        examples, _ = self.project('examples', files)
        rescanned = self.scan(examples)
        self.assert_complete(rescanned, KEYS, len(files))
        observed = set()
        for row in rescanned['findings']:
            matching = [(alias, n) for (alias, n), (name, start, end) in ranges.items()
                        if name == row['file'] and start <= row['line'] <= end]
            self.assertEqual(len(matching), 1, row)
            alias, number = matching[0]
            self.assertEqual(number, 0, ('recommended repair still reports', alias, number, row))
            observed.add((alias, row['id']))
        self.assertTrue({(alias, alias) for alias in KEYS} <= observed, observed)


if __name__ == '__main__':
    unittest.main()
