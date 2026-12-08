"""离线聚焦检查（Linux/WSL，Python 3.11+）。

仓根执行：python3 -B -m unittest discover -s tests -p test_direct_tools.py -v
格式检查需要 Git 和支持 --list-ignored、--fail-on-incomplete-format 的 clang-format；
可用 CLANG_FORMAT 指定。Git 基线证据检查也需要 Git。
实际结构测量需要 lizard 1.25.0；缺失路径用禁用 site-packages 的独立进程验证。
"""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest


TOOLS = Path(__file__).resolve().parents[1] / 'tools'
GIT = shutil.which('git')
CLANG = shutil.which(os.environ.get('CLANG_FORMAT', 'clang-format'))


def load_tool(relative_path, name):
    path = TOOLS / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f'cannot load {path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(*argv, **kwargs):
    return subprocess.run(argv, capture_output=True, text=True, timeout=10, **kwargs)


class GitFixture(unittest.TestCase):
    root: Path

    def init_git(self):
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ATTR_NOSYSTEM='1')
        self.git('init', '--quiet', '--template=')

    def git(self, *args):
        assert GIT is not None
        result = run(GIT, *args, cwd=self.root, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout


@unittest.skipUnless(GIT and CLANG, '需要 Git 和支持相应选项的 clang-format')
class FormatterTest(GitFixture):
    def setUp(self):
        assert CLANG is not None  # 由类的 skip 条件保证。
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = scratch / 'checkout'
        self.root.mkdir()
        self.init_git()
        self.env['CLANG_FORMAT'] = os.path.abspath(CLANG)
        self.env.pop('CLANG_FORMAT_VERSION', None)
        (self.root / '.clang-format').write_bytes(b'BasedOnStyle: LLVM\n')
        self.source = self.root / 'sample file.cpp'

    def check(self, scope):
        return run(sys.executable, '-IB', TOOLS / 'format-cpp/format_cpp.py', '--check', scope,
                   cwd=self.root, env=self.env)

    def test_index_and_worktree_can_disagree_in_either_direction(self):
        good = b'int value() { return 1; }\n'
        bad = b'int  value( ){return 1;}\n'
        for staged, worktree in ((bad, good), (good, bad)):
            with self.subTest(staged=staged):
                self.source.write_bytes(staged)
                self.git('add', '--', '.clang-format', self.source.name)
                self.source.write_bytes(worktree)
                for scope, content in (('--staged', staged), ('--all', worktree)):
                    result = self.check(scope)
                    self.assertEqual(result.returncode, int(content == bad), result)
                    if content == bad:
                        self.assertIn(f'{self.source.name}: C/C++ format differs', result.stderr)
                    else:
                        self.assertIn('1 C/C++ files checked, 0 updated', result.stdout)
                    self.assertEqual(self.git('show', ':' + self.source.name), staged.decode())
                    self.assertEqual(self.source.read_bytes(), worktree)

    def test_staged_rejects_policy_not_pinned_to_index(self):
        self.source.write_bytes(b'int value() { return 1; }\n')
        self.git('add', '--', '.clang-format', self.source.name)
        for policy, diagnostic in (
            (self.root / '.clang-format-ignore', 'format policy differs from the Git index'),
            (self.root.parent / '.clang-format-ignore', 'external format policy is not pinned'),
        ):
            with self.subTest(policy=policy):
                policy.write_text(self.source.name + '\n', encoding='utf-8')
                result = self.check('--staged')
                self.assertNotEqual(result.returncode, 0, result)
                self.assertIn(diagnostic, result.stderr)
                policy.unlink()
        result = self.check('--staged')
        self.assertEqual(result.returncode, 0, result)
        self.assertIn('1 C/C++ files checked', result.stdout)

    def test_incomplete_format_is_not_a_clean_check(self):
        # clang-format 23.1.3 在未启用严格选项时会原样输出并返回 0。
        malformed = b'int a = );\n'
        self.source.write_bytes(malformed)
        self.git('add', '--', self.source.name)
        result = self.check('--all')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn('format-cpp:', result.stderr)
        self.assertNotIn('C/C++ format differs', result.stderr)
        self.assertEqual(self.source.read_bytes(), malformed)

    def test_third_party_is_not_implicitly_excluded(self):
        path = 'third-party/library.cpp'
        source = self.root / path
        source.parent.mkdir()
        source.write_bytes(b'int  value( ){return 1;}\n')
        self.git('add', '--', '.clang-format', path)
        result = self.check('--staged')
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(f'{path}: C/C++ format differs', result.stderr)


@unittest.skipUnless(sys.platform.startswith('linux'), 'hook 进程管理支持 Linux/WSL')
class HookRuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rule_process = load_tool('git-hooks/rule_process.py', 'direct_rule_process')

    def test_json_and_nonzero_exit_are_preserved(self):
        context = {'files': ['样例.cpp'], 'staged': True}
        command = [sys.executable, '-c',
                   'import json, sys; print(json.dumps(json.load(sys.stdin))); '
                   'print("rule diagnostic", file=sys.stderr); sys.exit(7)']
        code, stdout, stderr = self.rule_process.run_rule(command, context, 5, capture_stderr=True)
        self.assertEqual((code, stderr), (7, 'rule diagnostic\n'))
        self.assertEqual(json.loads(stdout), context)

    def test_timeout_raises_and_reaps_direct_child(self):
        # 打印 PID 证明子进程已经启动；有限等待使回归时的测试子进程也会退出。
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        completed = scratch / 'completed'
        command = [sys.executable, '-c',
                   'import os, sys, time; from pathlib import Path; '
                   'print(os.getpid(), flush=True); time.sleep(5); Path(sys.argv[1]).touch()',
                   str(completed)]
        with self.assertRaises(subprocess.TimeoutExpired) as timed_out:
            self.rule_process.run_rule(command, {}, 1, capture_stderr=True)
        self.assertTrue(timed_out.exception.output, '超时前未观察到子进程启动')
        pid = int(timed_out.exception.output)
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        self.assertFalse(completed.exists(), '超时后规则仍运行到了结束')


class ScanTest(unittest.TestCase):
    def test_lexical_error_and_ordinary_coverage_gap_are_distinct(self):
        scanner = load_tool('lint/core/source_scan.py', 'direct_source_scan')
        config = {'exclude': [], 'scope': {'exclude': []}}
        checks = [
            ('T000', lambda source, _: [] if source.valid else [(1, 'incomplete', '')], {}, 'coverage'),
            ('T001', lambda *_: [(1, 'candidate', 'value')], {}, 'candidate'),
        ]
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            scan = scanner.Scan(
                root, config, checks,
                lambda path, text, exists: SimpleNamespace(valid=text.startswith('int '),
                                                          lexical_error=text == '/*\n'),
                classified_report=True, lexical_error=lambda source: source.lexical_error,
            )
            for name, text in (('valid.cpp', 'int value;\n'), ('partial.cpp', '#if FEATURE\n'),
                               ('lexical.cpp', '/*\n')):
                source = root / name
                source.write_text(text, encoding='utf-8')
                scan.file(source)
            report = scan.report()
        self.assertEqual(scan.failed_inputs, {'lexical.cpp'})
        self.assertEqual(report['coverage']['files_scanned'], 3)
        self.assertEqual(report['coverage']['partial_files'], ['lexical.cpp', 'partial.cpp'])
        self.assertEqual(report['candidate_counts'], {'T001': 1})
        self.assertEqual(report['coverage_counts'], {'T000': 2})
        self.assertEqual([(row['file'], row['rule']) for row in report['findings']],
                         [('lexical.cpp', 'T000'), ('partial.cpp', 'T000'), ('valid.cpp', 'T001')])


class ComplexityTest(GitFixture):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def scan(self, *python_options):
        (self.root / 'sample.cpp').write_text('int value() { return 1; }\n', encoding='utf-8')
        return run(sys.executable, '-EB', *python_options, TOOLS / 'complexity/complexity.py',
                   'scan', '--root', self.root)

    def test_missing_lizard_is_analysis_error(self):
        result = self.scan('-S')
        self.assertEqual(result.returncode, 2, result)
        self.assertEqual(result.stdout, '')
        error = json.loads(result.stderr)
        self.assertEqual(error['analysis_status'], 'analysis_error')
        self.assertIn('lizard is missing', error['error'])

    @unittest.skipUnless(importlib.util.find_spec('lizard'), '缺少 lizard；未运行真实结构测量')
    def test_cpp_function_produces_one_observation(self):
        result = self.scan()
        self.assertEqual(result.returncode, 0, result)
        report = json.loads(result.stdout)
        self.assertEqual(report['coverage'], {'files_total': 1, 'files_scanned': 1, 'skipped': []})
        self.assertEqual(len(report['observations']), 1)
        observation = report['observations'][0]
        self.assertEqual(observation['path'], 'sample.cpp')
        self.assertEqual(observation['metrics']['cyclomatic_complexity'], 1)

    @unittest.skipUnless(GIT, 'Git 基线证据需要 Git')
    def test_prepare_uses_literal_git_paths_for_before_evidence(self):
        self.init_git()
        self.git('config', 'core.quotePath', 'true')
        fixtures = {
            'src/样例.cpp': ('int sample = 1;\n', 'int sample = 2;\n'),
            'src/item[1].cpp': ('int item = 1;\n', 'int item = 2;\n'),
        }
        (self.root / 'src').mkdir()
        for path, (before, _) in fixtures.items():
            (self.root / path).write_text(before, encoding='utf-8')
        self.git('add', '--', 'src')
        tree = self.git('write-tree').strip()
        # 只在临时仓内创建基线对象，不更新任何分支或 HEAD。
        base = self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                        'commit-tree', tree, '-m', 'Fixture baseline').strip()
        for path, (_, after) in fixtures.items():
            (self.root / path).write_text(after, encoding='utf-8')
        config = self.root / 'policy.toml'
        config.write_text('[semantic]\nrubric_version = "fixture-1"\n', encoding='utf-8')
        rubric = self.root / 'rubric.txt'
        rubric.write_text('Fixture rubric\n', encoding='utf-8')
        result = run(sys.executable, '-EB', TOOLS / 'complexity/complexity.py', 'prepare',
                     '--root', self.root, '--config', config, '--rubric', rubric,
                     '--unit', 'fixture', '--scenario', 'change', '--base', base,
                     '--base-mode', 'commit', '--file', 'src/样例.cpp', '--file', 'src/item[1].cpp',
                     cwd=self.root, env=self.env)
        self.assertEqual(result.returncode, 0, result)
        packet = json.loads(result.stdout)
        self.assertEqual(packet['base_revision'], base)
        self.assertCountEqual(
            [(row['path'], row['version'], row['content']) for row in packet['files']],
            [(path, version, text) for path, texts in fixtures.items()
             for version, text in zip(('before', 'after'), texts)],
        )

    def test_project_override_preserves_unrelated_preset_scope(self):
        common = load_tool('complexity/common.py', 'direct_complexity_common')
        preset = self.root / 'preset.toml'
        project = self.root / 'project.toml'
        preset.write_text('[scope]\ninclude = ["src/**/*.cpp"]\n'
                          '[structural.thresholds]\ncyclomatic_complexity = 8\n', encoding='utf-8')
        project.write_text('[structural.thresholds]\ncyclomatic_complexity = 3\n', encoding='utf-8')
        config = common.config_load(project, preset=preset)
        self.assertEqual(config['scope']['include'], ['src/**/*.cpp'])
        self.assertEqual(config['structural']['thresholds']['cyclomatic_complexity'], 3)
