"""Exercise the public stack-clue CLI with real clangd and isolated TUs."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CHECK = Path(__file__).resolve().parents[1] / 'bbt_check.py'

class StackObjects(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.flags = ['-std=c++17']

    def write(self, files, commands):
        for name, data in files.items():
            (self.root / name).write_text(data)
        db = [dict(directory=str(self.root), file=name,
                   arguments=['g++', *self.flags, *flags, '-c', name]) for name, flags in commands.items()]
        (self.root / 'compile_commands.json').write_text(json.dumps(db))

    def check(self, *args, format='json'):
        p = subprocess.run([sys.executable, '-IB', str(CHECK), '--root', str(self.root), '--format', format, *args],
                           text=True, capture_output=True, timeout=25)
        if format != 'json':
            return p.returncode, p.stdout
        try:
            report = json.loads(p.stdout)
        except json.JSONDecodeError:
            self.fail(f'CLI exit {p.returncode}: {p.stdout}\n{p.stderr}')
        self.assertEqual(report['exit'], p.returncode, report)
        return p.returncode, report

    def assert_zero_stack_coverage(self, report):
        self.assertEqual(report['stack_coverage'], dict(
            scanned_tus=0, target_tus=0, known_layout_objects=0, unknown_layout_objects=0,
            missing_compile_commands=0, missing_command_files=[]))

    def test_thresholds_and_exclusions(self):
        self.write({'a.cc': '''#include <array>
#include <memory>
#include <vector>
struct Big { char bytes[600]; };
enum class E { x };
char global[4096];
void f(Big& x) {
 char a[255], b[256], c[511], d[512], e[1024];
 char multi[2][256]; int ints[128]; std::array<char,512> arr; Big big;
 std::array<Big,2> record_array;
 static char s[4096]; thread_local char t[4096]; extern char ext[1000];
 Big* p = &x; Big& r = x; std::unique_ptr<Big> ptr; E en = E::x;
 std::vector<Big>::iterator it; std::vector<Big> vec; auto deduced_iter = vec.begin();
}
'''}, {'a.cc': []})
        status, before = self.check()
        self.assertEqual(status, 0, before)
        self.assertNotIn('S01', before['checks'])
        status, r = self.check('--check','S01','--option','S01.warn_bytes=256',
                               '--option','S01.regular_bytes=512','--option','S01.high_bytes=1024')
        self.assertEqual(status, 0, r)
        expected = {
            'b': (8, 'char[256]', 256, 'low'),
            'c': (8, 'char[511]', 511, 'low'),
            'd': (8, 'char[512]', 512, 'regular'),
            'e': (8, 'char[1024]', 1024, 'high'),
            'multi': (9, 'char[2][256]', 512, 'regular'),
            'ints': (9, 'int[128]', 512, 'regular'),
            'arr': (9, 'std::array<char, 512>', 512, 'regular'),
            'big': (9, 'Big', 600, 'regular'),
            'record_array': (10, 'std::array<Big, 2>', 1200, 'high'),
        }
        actual = []
        for row in r['findings']:
            facts = row['facts']
            self.assertEqual((row['id'], row['file'], row['severity']), ('S01', 'a.cc', 'warning'))
            actual.append((row['symbol'], row['line'], facts['type'].replace(' ', ''),
                           facts['size_bytes'], facts['priority'], facts['size_evidence']))
        self.assertCountEqual(actual, [
            (name, line, type_name.replace(' ', ''), size, priority,
             'clangd_hover' if name == 'big' else 'verified_array_extent')
            for name, (line, type_name, size, priority) in expected.items()
        ])
        self.assertEqual(r['gaps'], [])
        solutions = r['guidance']['design.large-auto-object']['solutions']
        self.assertRegex(solutions[0]['intent'], r'(?i)cop(?:y|ies)|scope')
        self.assertNotIn('unique_ptr', str(solutions[0]))
        self.assertTrue(any('heap' in fix['advice'].lower() for fix in solutions[1:]), solutions)

    def test_stateful_standard_library_objects_are_not_small_handle_exemptions(self):
        self.write({'a.cc': '''#include <memory>
#include <set>
#include <vector>
struct Del { char state[4096]; void operator()(int*) const; };
template<class T> struct Alloc {
    using value_type = T;
    char state[4096];
    T* allocate(std::size_t);
    void deallocate(T*, std::size_t);
};
struct Compare { char state[4096]; bool operator()(int, int) const; };
static_assert(sizeof(std::unique_ptr<int, Del>) >= 4096);
static_assert(sizeof(std::vector<int, Alloc<int>>) >= 4096);
static_assert(sizeof(std::set<int, Compare>) >= 4096);
void f() {
    std::unique_ptr<int, Del> with_deleter;
    std::vector<int, Alloc<int>> with_allocator;
    std::set<int, Compare> with_comparator;
}
'''}, {'a.cc': []})
        status, report = self.check('--check', 'S01')
        self.assertEqual(status, 2, report)
        self.assertEqual(report['findings'], [])
        self.assertCountEqual([(g['id'], g['code'], g['file'], g['line']) for g in report['gaps']], [
            ('S07', 'STACK_LAYOUT_UNKNOWN', 'a.cc', line) for line in (16, 17, 18)
        ])
        for gap in report['gaps']:
            self.assertIn({16: 'with_deleter', 17: 'with_allocator', 18: 'with_comparator'}[gap['line']],
                          gap['reason'])

    def test_structured_bindings_measure_only_the_value_backing_object(self):
        self.write({'a.cc': '''#include <utility>
struct Big { char bytes[4096]; };
struct BigPair { Big first, second; };
void f(const BigPair& input) {
    auto [a, b] = BigPair{};
    auto [c, d] = std::pair<Big, Big>{};
    const auto& [e, f] = input;
}
'''}, {'a.cc': []})
        status, report = self.check('--check', 'S01')
        self.assertEqual(status, 2, report)
        self.assertEqual(len(report['findings']), 1, report)
        finding, = report['findings']
        self.assertEqual((finding['id'], finding['file'], finding['line']), ('S01', 'a.cc', 5))
        self.assertEqual(finding['facts']['size_bytes'], 8192)
        self.assertEqual(len(report['gaps']), 1, report)
        gap, = report['gaps']
        self.assertEqual((gap['id'], gap['code'], gap['file'], gap['line']),
                         ('S07', 'STACK_LAYOUT_UNKNOWN', 'a.cc', 6))

    def test_header_configs(self):
        self.write({'shape.hpp': 'namespace ns { struct Big { char bytes[WIDTH]; }; }\n',
                    'a.cc': '#include "shape.hpp"\nvoid a() { ns::Big x; wchar_t w[256]; }\n',
                    'b.cc': '#include "shape.hpp"\nvoid b() { ns::Big x; wchar_t w[256]; }\n'},
                   {'a.cc': ['-DWIDTH=600', '-fshort-wchar'], 'b.cc': ['-DWIDTH=900']})
        status, r = self.check('--check','S01')
        self.assertEqual(status, 0, r)
        self.assertEqual({(x['file'], x['symbol']):x['facts']['size_bytes'] for x in r['findings']},
                         {('a.cc','x'):600,('b.cc','x'):900,('a.cc','w'):512,('b.cc','w'):1024})

    def test_error_in_standalone_header_does_not_supply_layout(self):
        # The type's layout is available even on the error path: the error
        # is outside the complete class and only present on standalone open.
        self.write({'shape.hpp': '''struct Big { char bytes[600]; };
#ifndef INCLUDED_FROM_TU
#error requires includer context
#endif
''', 'a.cc': '''#define INCLUDED_FROM_TU
#include "shape.hpp"
void f() { Big object; }
'''}, {'a.cc': []})
        status, report = self.check('--check', 'S01')
        self.assertEqual(status, 2, report)
        self.assertEqual(report['parsed'], ['a.cc'])
        self.assertEqual(report['findings'], [])
        self.assertEqual(len(report['gaps']), 1, report)
        gap, = report['gaps']
        self.assertEqual((gap['id'], gap['code'], gap['file'], gap['line']),
                         ('S07', 'STACK_LAYOUT_UNKNOWN', 'a.cc', 3))
        self.assertIn('object (Big)', gap['reason'])

    def test_dynamic_allocations_at_exact_lines_without_size_findings(self):
        self.write({'a.cc': """#include <alloca.h>
#ifndef alloca
#error this test needs the system alloca macro
#endif
namespace user { void* alloca(int); }
void a(int n) {
    char v[n];
    typedef char TypedefVLA[n];
    using UsingVLA = char[n];
    TypedefVLA via_typedef;
    UsingVLA via_using;
    (void)alloca(n);
    (void)__builtin_alloca(n);
    (void)__builtin_alloca_with_align(n, 16);
    (void)user::alloca(n);
}
"""}, {'a.cc': []})
        for checks in (('--check', 'S03'), ('--check', 'S01', '--check', 'S03')):
            with self.subTest(checks=checks):
                status, report = self.check(*checks)
                self.assertEqual(status, 0, report)
                self.assertEqual(report['gaps'], [])
                self.assertEqual({f['key'] for f in report['findings']}, {'design.dynamic-stack-allocation'})
                self.assertCountEqual([
                    (f['id'], f['file'], f['line'], f['severity'], f['facts']['allocation'])
                    for f in report['findings']
                ], [('S03', 'a.cc', line, 'warning', 'variable-length array') for line in (7, 10, 11)]
                    + [('S03', 'a.cc', line, 'warning', 'alloca') for line in (12, 13, 14)])

    def test_layout_gap_and_missing_command_coverage_in_both_formats(self):
        self.write({'a.cc': """template<int N> struct Buf { char data[N]; };
void a() { Buf<500> unknown; }
""", 'b.cc': 'void b() { char small[255]; }\n', 'c.cc': 'void c() {}\n'},
                   {'a.cc': [], 'b.cc': []})
        status, report = self.check('--check', 'S01')
        self.assertEqual(status, 2, report)
        self.assertEqual(report['findings'], [])
        gap, = [g for g in report['gaps'] if g['code'] == 'STACK_LAYOUT_UNKNOWN']
        self.assertEqual((gap['id'], gap['file'], gap['line']), ('S07', 'a.cc', 2))
        for detail in ('unknown', 'Buf<500>', 'layout'):
            self.assertIn(detail, gap['reason'])
        self.assertNotIn('size_bytes', gap)
        self.assertNotRegex(gap['reason'], r'\d+\s*bytes')
        command_gap, = [g for g in report['gaps'] if g['file'] == 'c.cc']
        self.assertEqual((command_gap['id'], command_gap['code']), ('S07', 'NO_AST'))
        self.assertCountEqual(report['parsed'], ['a.cc', 'b.cc'])
        expected = dict(scanned_tus=2, target_tus=3, known_layout_objects=1,
                        unknown_layout_objects=1, missing_compile_commands=1,
                        missing_command_files=['c.cc'])
        self.assertEqual(report['stack_coverage'], expected)
        status, text = self.check('--check', 'S01', format='diagnostic')
        self.assertEqual(status, 2, text)
        for line in ('a.cc:2: incomplete [S07] STACK_LAYOUT_UNKNOWN', 'c.cc:1: incomplete [S07] NO_AST'):
            self.assertIn(line, text)
        stats, = [line.removeprefix('Stack coverage: ') for line in text.splitlines()
                  if line.startswith('Stack coverage: ')]
        self.assertEqual(json.loads(stats), expected)
        for output in (json.dumps(report), text):
            self.assertNotRegex(output, r'\b(?:SAFE|PROVEN_SAFE)\b|保证不爆栈')

    def test_no_build_db_distinguishes_stack_and_ordinary_input(self):
        (self.root / 'a.cc').write_text('void f() {}\n')
        for checks, gap_ids in ((('S01',), ('S07',)), (('B01',), ('INPUT',)),
                                (('B01', 'S01'), ('INPUT', 'S07'))):
            with self.subTest(checks=checks):
                args = [arg for check in checks for arg in ('--check', check)]
                status, report = self.check(*args)
                self.assertEqual(status, 2, report)
                self.assertCountEqual([(g['id'], g['code'], g['file']) for g in report['gaps']],
                                      [(gap_id, 'NO_BUILD_DB', 'a.cc') for gap_id in gap_ids])
                status, text = self.check(*args, format='diagnostic')
                self.assertEqual(status, 2, text)
                for gap_id in gap_ids:
                    self.assertIn(f'a.cc:1: incomplete [{gap_id}] NO_BUILD_DB', text)

    def test_explicit_plugin_load_failure_preserves_stack_and_ordinary_input(self):
        self.write({'a.cc': 'void f() {}\n'}, {'a.cc': []})
        installed = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        manifest = installed / 'plugin.json'
        manifest.write_text('{}')
        for extra_checks, gap_ids in (((), ('S07',)), (('--check', 'B01'), ('INPUT', 'S07'))):
            with self.subTest(gap_ids=gap_ids):
                status, report = self.check('--plugin', str(manifest), '--check', 'S01', *extra_checks)
                self.assertEqual(status, 2, report)
                self.assertCountEqual([(g['id'], g['code']) for g in report['gaps']],
                                      [(gap_id, 'PLUGIN') for gap_id in gap_ids])

    def test_context_provider_failures_are_native_stack_gaps(self):
        self.write({'a.cc': 'void a() {}\n'}, {'a.cc': []})
        for callback, params, code, file in (
            ('prepare', 'ctx', 'PREPARE', '.'),
            ('inspect', 'ctx, path, tree, lookup', 'INSPECT', 'a.cc'),
            ('publish_context', 'ctx', 'PUBLISH_CONTEXT', '.'),
        ):
            with self.subTest(callback=callback):
                installed = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                payload = ("from design import Check\nAPI = 1\nVERSION = '1'\nCONTRACT = 'none'\n"
                           "def run(ctx, result): pass\n"
                           "CHECKS = [Check('X01', 'context-probe', 'clue', run)]\n"
                           "def inspect(ctx, path, tree, lookup): pass\n"
                           "def publish_context(ctx): pass\n"
                           f"def {callback}({params}): raise ValueError('fixture context failure')\n").encode()
                (installed / 'plugin.py').write_bytes(payload)
                manifest = installed / 'plugin.json'
                manifest.write_text(json.dumps(dict(package='fixture-provider', version='1', api=1,
                    contract='none', headers={}, sha256=hashlib.sha256(payload).hexdigest())))
                args = ('--check', 'S01', '--plugin', str(manifest))
                status, report = self.check(*args)
                self.assertEqual(status, 2, report)
                self.assertEqual([(g['id'], g['code'], g['file']) for g in report['gaps']],
                                 [('S07', code, file)])
                self.assertIn('fixture context failure', report['gaps'][0]['reason'])
                status, text = self.check(*args, format='diagnostic')
                self.assertEqual(status, 2, text)
                self.assertIn(f'{file}:1: incomplete [S07] {code}', text)
                self.assertIn('fixture context failure', text)

    def test_invalid_preselection_arguments_route_input_gaps_without_loading_plugin(self):
        self.write({'a.cc': 'void a() {}\n'}, {'a.cc': []})
        installed = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        marker = installed / 'imported'
        payload = ("from pathlib import Path\nfrom design import Check\n"
                   f"Path({str(marker)!r}).touch()\n"
                   "API = 1\nVERSION = '1'\nCONTRACT = 'none'\n"
                   "def run(ctx, result): pass\n"
                   "CHECKS = [Check('X01', 'fixture-check', 'clue', run)]\n").encode()
        (installed / 'plugin.py').write_bytes(payload)
        manifest = installed / 'plugin.json'
        manifest.write_text(json.dumps(dict(package='fixture', version='1', api=1, contract='none',
                                           headers={}, sha256=hashlib.sha256(payload).hexdigest())))

        requests = (
            (('S01',), ['S01'], ('S07',)),
            (('S03',), ['S03'], ('S07',)),
            (('design.large-auto-object',), ['S01'], ('S07',)),
            (('large-auto-object',), ['S01'], ('S07',)),
            (('design.dynamic-stack-allocation',), ['S03'], ('S07',)),
            (('dynamic-stack-allocation',), ['S03'], ('S07',)),
            (('S01', 'S03'), ['S01', 'S03'], ('S07',)),
            (('S01', 'B01'), ['B01', 'S01'], ('INPUT', 'S07')),
            (('S01', 'X01'), ['S01'], ('INPUT', 'S07')),
            (('B01',), ['B01'], ('INPUT',)),
            (('X01',), [], ('INPUT',)),
            ((), [], ('INPUT',)),
        )
        for invalid_args, reason in (
            (('--header-root', 'fixture=relative'), '--header-root'),
            (('--dep-root', 'relative'), '--dep-root'),
            (('--timeout', '0'), '--timeout'),
            (('--timeout', 'invalid'), '--timeout'),
            (('--root', str(self.root / 'a.cc')), 'use a source directory'),
            (('--timeout', 'bad', '--timeout', '12'), '--timeout'),
            (('--timeout', '0', '--timeout', '12'), '--timeout'),
            (('--timeout', '12', '--timeout', 'bad'), '--timeout'),
        ):
            for requested, checks, gap_ids in requests:
                with self.subTest(invalid_args=invalid_args, requested=requested):
                    args = [arg for name in requested for arg in ('--check', name)]
                    status, report = self.check('--plugin', str(manifest), *invalid_args, *args)
                    self.assertEqual(status, 2, report)
                    self.assertFalse(marker.exists(), 'plugin was imported before input validation')
                    self.assertCountEqual([(g['id'], g['code']) for g in report['gaps']],
                                          [(gap_id, 'INPUT') for gap_id in gap_ids])
                    for gap in report['gaps']:
                        self.assertIn(reason, gap['reason'])
                    self.assertEqual(report['checks'], checks)
                    self.assertEqual(report['packages'], [])
                    if 'S07' in gap_ids:
                        self.assert_zero_stack_coverage(report)
                    else:
                        self.assertNotIn('stack_coverage', report)

        status, report = self.check('--plugin', str(manifest), '--check', 'S01', '--check', 'X01',
                                    '--timeout', '5', '--timeout', '12')
        self.assertEqual(status, 0, report)
        self.assertEqual(report['checks'], ['S01', 'X01'])
        self.assertEqual(report['gaps'], [])
        self.assertEqual(report['parsed'], ['a.cc'])
        self.assertTrue(marker.exists(), 'valid arguments did not load the fixture plugin')

    def test_invalid_option(self):
        self.write({'a.cc': 'void a() {}\n'}, {'a.cc': []})
        for args, code in (
            (('S01.warn_bytes=0',), 'INPUT'),
            (('S01.warn_bytes=-1',), 'INPUT'),
            (('S01.warn_bytes=2.3',), 'INPUT'),
            (('S01warn_bytes=3',), 'INPUT'),
            (('S01.warn_bytes=2', 'S01.warn_bytes=3'), 'INPUT'),
            (('S01.warn_byte=256',), 'S01_OPTIONS'),
            (('S01.warn_bytes=513', 'S01.regular_bytes=512'), 'S01_OPTIONS'),
        ):
            with self.subTest(args=args):
                status, report = self.check('--check', 'S01', *(a for value in args for a in ('--option', value)))
                self.assertEqual(status, 2, report)
                self.assertEqual([(g['id'], g['code']) for g in report['gaps']], [('S07', code)])
                self.assertEqual(report['checks'], ['S01'])
                self.assert_zero_stack_coverage(report)

    def test_equal_thresholds_are_allowed(self):
        self.write({'a.cc': 'void f() { char boundary[512]; }\n'}, {'a.cc': []})
        status, report = self.check('--check', 'S01', '--option', 'S01.warn_bytes=512',
                                    '--option', 'S01.regular_bytes=512', '--option', 'S01.high_bytes=512')
        self.assertEqual(status, 0, report)
        finding, = report['findings']
        self.assertEqual((finding['id'], finding['symbol'], finding['facts']['priority']),
                         ('S01', 'boundary', 'high'))

if __name__ == '__main__':
    unittest.main(verbosity=2)