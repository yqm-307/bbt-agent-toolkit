"""Separate exact .su parser boundary fixtures from real GNU compiler evidence."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[1] / 'su_audit.py'

class SuAudit(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def audit(self, directory=None, config='Debug', *args, format='json'):
        cmd = [sys.executable, '-IB', str(TOOL), '--format', format, '--build-dir',
               str(directory or self.root), '--build-config', config, *args]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if format != 'json':
            return p.returncode, p.stdout
        try:
            report = json.loads(p.stdout)
        except json.JSONDecodeError:
            self.fail(f'{cmd!r}: exit {p.returncode}\n{p.stdout}\n{p.stderr}')
        self.assertEqual(report['exit'], p.returncode, report)
        return p.returncode, report

    def artifact(self, relative, lines):
        su = self.root / relative
        su.parent.mkdir(parents=True, exist_ok=True)
        su.write_text(lines)
        su.with_suffix('.o').touch()
        return su

    def test_exact_thresholds_and_distinct_objects(self):
        self.artifact('a.su', 'src.cc:5:7:f()\t1023\tstatic\nsrc.cc:6:1:internal()\t1024\tstatic\n'
                      'src.cc:1:1:d()\t48\tdynamic\nsrc.cc:1:1:b()\t80\tdynamic,bounded\n')
        self.artifact('b.su', 'src.cc:6:1:internal()\t2048\tstatic\n')
        status, r = self.audit()
        self.assertEqual(status, 0, r)
        self.assertEqual([(x['bytes'],x['priority'],x['object_path']) for x in r['frames']],
                         [(2048,'high','b.o'),(1024,'regular','a.o')])
        status, r = self.audit(None, 'Debug', '--top','1')
        self.assertEqual(status, 0, r)
        self.assertEqual(len(r['frames']),1)
        for key, expected in (('unbounded_dynamic', ('d()', 48, 'dynamic')),
                              ('bounded_dynamic', ('b()', 80, 'dynamic,bounded'))):
            row, = r[key]
            self.assertEqual((row['signature'], row['bytes'], row['qualifier']), expected)
        status, text = self.audit(format='text')
        self.assertEqual(status, 0, text)
        for token in ('S04 Debug:', '48 B dynamic - src.cc:1:1: d()',
                      '80 B dynamic,bounded - src.cc:1:1: b()'):
            self.assertIn(token, text)
        for output in (json.dumps(r), text):
            self.assertNotRegex(output, r'\b(?:SAFE|PROVEN_SAFE)\b|保证不爆栈')

    def test_input_failures(self):
        status, r = self.audit()
        self.assertEqual(status, 2, r)
        self.assertEqual([(g['id'], g['code']) for g in r['gaps']], [('S07', 'MISSING_SU')])
        self.assertEqual(r['gaps'][0]['file'], str(self.root.resolve()))
        self.assertFalse(r['frames'])
        status, text = self.audit(format='text')
        self.assertEqual(status, 2, text)
        self.assertIn(f'incomplete [MISSING_SU] {self.root.resolve()}', text)
        self.artifact('bad.su', 'src.cc:1:1:big()\t4096\tstatic\nnot GCC output\n')
        stale = self.artifact('stale.su', 'src.cc:6:1:f()\t2048\tstatic\n')
        stamp = stale.stat().st_mtime_ns - 20_000_000_000
        os.utime(stale, ns=(stamp,stamp))
        missing_obj = self.artifact('orphan.su', 'src.cc:6:1:f()\t2048\tstatic\n')
        missing_obj.with_suffix('.o').unlink()
        status, r = self.audit()
        self.assertEqual(status, 2, r)
        self.assertCountEqual([(g['id'], g['code'], g['file']) for g in r['gaps']], [
            ('S07', 'MALFORMED_SU', 'bad.su'), ('S07', 'STALE_SU', 'stale.su'),
            ('S07', 'STALE_SU', 'orphan.su'),
        ])
        self.assertFalse(r['frames'])
        status, text = self.audit(format='text')
        self.assertEqual(status, 2, text)
        self.assertIn('incomplete [MALFORMED_SU] bad.su:2:', text)
        self.assertNotRegex(text, r'\b(?:SAFE|PROVEN_SAFE)\b|保证不爆栈')

    def test_multi_config(self):
        (self.root / 'CMakeCache.txt').write_text('CMAKE_CONFIGURATION_TYPES:STRING=Debug;Release\n')
        self.artifact('foo.dir/Debug/a.su', 'src.cc:6:1:f()\t2048\tstatic\n')
        self.artifact('foo.dir/Release/a.su', 'src.cc:6:1:f()\t2048\tstatic\n')
        status, r = self.audit()
        self.assertEqual(status, 2, r)
        self.assertEqual(r['gaps'][0]['code'],'BUILD_CONFIG_MISMATCH')
        self.assertEqual([x['su_path'] for x in r['frames']], ['foo.dir/Debug/a.su'])
        self.assertEqual(self.audit(self.root / 'foo.dir/Release', 'Release')[0], 0)

    def test_nested_build_is_discovered_but_not_mixed_into_parent(self):
        row = 'src.cc:6:1:f()\t2048\tstatic\n'
        self.artifact('CMakeFiles/parent.dir/sub/a.su', row)
        self.artifact('vendor/build/CMakeFiles/child.dir/sub/b.su', row)
        nested = self.root / 'vendor/build'
        cache = nested / 'CMakeCache.txt'
        cache.write_text('CMAKE_BUILD_TYPE:STRING=Release\n')

        status, report = self.audit()
        self.assertEqual(status, 2, report)
        self.assertEqual([(g['id'], g['code'], g['file']) for g in report['gaps']],
                         [('S07', 'BUILD_CONFIG_MISMATCH', str(cache))])
        self.assertEqual([f['su_path'] for f in report['frames']], ['CMakeFiles/parent.dir/sub/a.su'])

        status, report = self.audit(nested, 'Release')
        self.assertEqual(status, 0, report)
        self.assertEqual(report['gaps'], [])
        self.assertEqual([f['su_path'] for f in report['frames']], ['CMakeFiles/child.dir/sub/b.su'])

    def test_mtime_skew_boundary_in_both_directions(self):
        stamp = 1_700_000_000_000_000_000
        su = self.artifact('frame.su', 'src.cc:1:1:f()\t2048\tstatic\n')
        obj = su.with_suffix('.o')
        os.utime(obj, ns=(stamp, stamp))
        # Positive skew means the object was written after the .su.
        for skew, expected in ((0, 0), (2_000_000_000, 0), (2_001_000_000, 2),
                               (-2_000_000_000, 0), (-2_001_000_000, 2)):
            with self.subTest(object_minus_su_ns=skew):
                os.utime(su, ns=(stamp - skew, stamp - skew))
                self.assertEqual(obj.stat().st_mtime_ns - su.stat().st_mtime_ns, skew)
                status, report = self.audit()
                self.assertEqual(status, expected, report)
                self.assertEqual([f['su_path'] for f in report['frames']], [] if expected else ['frame.su'])
                self.assertEqual([(g['id'], g['code'], g['file']) for g in report['gaps']],
                                 [('S07', 'STALE_SU', 'frame.su')] if expected else [])

    def test_real_gcc_keeps_same_named_internal_functions_in_each_tu(self):
        expected = []
        for tu, extent in (('left', 1536), ('right', 3072)):
            source = self.root / f'{tu}.cc'
            source.write_text(f'''extern void escape(void*);
static void same_name() {{ char buf[{extent}]; escape(buf); }}
void {tu}() {{ same_name(); }}
''')
            obj = self.root / 'objects' / tu / 'part.o'
            obj.parent.mkdir(parents=True)
            proc = subprocess.run(['g++', '-O0', '-fstack-usage', '-c', str(source), '-o', str(obj)],
                                  text=True, capture_output=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            su = obj.with_suffix('.su')
            row, = [line for line in su.read_text().splitlines() if 'void same_name()\t' in line]
            location, size, qualifier = row.split('\t')
            file, line, col, signature = location.split(':', 3)
            self.assertGreaterEqual(int(size), 1024)
            expected.append((su.relative_to(self.root).as_posix(), obj.relative_to(self.root).as_posix(),
                             Path(file).name, int(line), int(col), signature, int(size), qualifier))

        status, report = self.audit()
        self.assertEqual(status, 0, report)
        self.assertEqual(report['gaps'], [])
        self.assertCountEqual([
            (f['su_path'], f['object_path'], Path(f['source_file']).name, f['line'], f['column'],
             f['signature'], f['bytes'], f['qualifier']) for f in report['frames']
        ], expected)

    def test_real_gcc_debug_release(self):
        code = self.root / 'frame.cc'
        code.write_text('''extern void escape(void*);
void several() { char a[240], b[240], c[240], d[240], e[240];
  escape(a); escape(b); escape(c); escape(d); escape(e); }
int optimized() { char x[2048]; x[0]=1; return x[0]; }
void dynamic(int n) { escape(__builtin_alloca(n)); }
extern int many(int,int,int,int,int,int,int,int,int,int);
int bounded(int n) { return many(n,n,n,n,n,n,n,n,n,n)+1; }
''')
        reports = {}
        for config, flag in [('Debug', '-O0'), ('Release', '-O2')]:
            build = self.root / config
            build.mkdir()
            with self.subTest(config=config):
                compiler = subprocess.run(['g++', flag, '-fstack-usage', '-c', str(code),
                                           '-o', str(build / 'frame.o')],
                                          text=True, capture_output=True, timeout=15)
                self.assertEqual(compiler.returncode, 0, compiler.stderr)
                # Read compiler evidence directly; do not use the parser under test as oracle.
                rows = {}
                for line in (build / 'frame.su').read_text().splitlines():
                    location, size, qualifier = line.split('\t')
                    source, row, column, signature = location.split(':', 3)
                    rows[signature] = (Path(source).name, int(row), int(column), int(size), qualifier)
                self.assertGreaterEqual(rows['void several()'][3], 1200)
                self.assertEqual(rows['void several()'][4], 'static')
                self.assertLess(rows['void dynamic(int)'][3], 1024)
                self.assertEqual(rows['void dynamic(int)'][4], 'dynamic')
                status, report = self.audit(build, config)
                self.assertEqual(status, 0, report)
                self.assertEqual((report['build_config'], report['build_dir']),
                                 (config, str(build.resolve())))
                for key, signatures in (
                    ('frames', [name for name, row in rows.items() if row[4] == 'static' and row[3] >= 1024]),
                    ('unbounded_dynamic', ['void dynamic(int)']),
                    ('bounded_dynamic', [name for name, row in rows.items() if row[4] == 'dynamic,bounded']),
                ):
                    self.assertCountEqual([r['signature'] for r in report[key]], signatures)
                    for frame in report[key]:
                        self.assertEqual((Path(frame['source_file']).name, frame['line'], frame['column'],
                                          frame['bytes'], frame['qualifier']), rows[frame['signature']])
                        self.assertEqual(frame['object_path'], 'frame.o')
                reports[config] = rows['int optimized()'][3]
        self.assertGreaterEqual(reports['Debug'], 2048)
        self.assertLess(reports['Release'], 1024)


if __name__ == '__main__':
    unittest.main(verbosity=2)