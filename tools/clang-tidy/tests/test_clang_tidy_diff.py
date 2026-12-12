import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOL_DIR.parents[1]
PRESET_YAML = REPO_ROOT / 'standards' / 'cpp' / 'clang-tidy.yaml'
sys.path.insert(0, str(TOOL_DIR))

import clang_tidy_diff  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _init_repo(repo: Path) -> None:
    _git(repo, 'init', '-b', 'main')
    _git(repo, 'config', 'user.name', 'tester')
    _git(repo, 'config', 'user.email', 'tester@example.com')


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with patch('sys.stdout', out), patch('sys.stderr', err):
        code = clang_tidy_diff.main(argv)
    return code, out.getvalue(), err.getvalue()


class ClangTidyDiffUnitTests(unittest.TestCase):
    def test_parse_diff_hunks_ignores_deletions_and_body_plus_lines(self) -> None:
        diff = '\n'.join([
            'diff --git a/src/a.cc b/src/a.cc',
            '--- a/src/a.cc',
            '+++ b/src/a.cc',
            '@@ -1,0 +2,1 @@',
            '+++ x;',
            '@@ -10,2 +11,0 @@',
            '-old1',
            '-old2',
            '@@ -20,0 +18,2 @@',
            '+++ /dev/null',
            '+int ok = 1;',
            'diff --git a/src/gone.cc b/src/gone.cc',
            '--- a/src/gone.cc',
            '+++ /dev/null',
            '@@ -1,2 +0,0 @@',
            '-bye',
            'diff --git a/src/end.cc  b/src/end.cc ',
            '--- a/src/end.cc \t',
            '+++ b/src/end.cc \t',
            '@@ -1,0 +1,1 @@',
            '+int trailing = 1;',
        ])
        self.assertEqual(
            clang_tidy_diff.parse_diff_hunks(diff),
            {'src/a.cc': [(2, 2), (18, 19)], 'src/end.cc ': [(1, 1)]},
        )

    def test_git_diff_isolates_user_prefix_and_ext_diff_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            _git(repo, 'config', 'diff.mnemonicPrefix', 'true')
            _git(repo, 'config', 'diff.noprefix', 'true')
            _git(repo, 'config', 'diff.external', '/bin/true')
            (repo / 'b').mkdir()
            src = repo / 'b' / 'a.cc'
            src.write_text('int f() { return 1; }\n', encoding='utf-8')
            _git(repo, 'add', 'b/a.cc')
            _git(repo, 'commit', '-m', 'init')

            src.write_text('int f() { return 2; }\n', encoding='utf-8')
            _git(repo, 'add', 'b/a.cc')

            hunks = clang_tidy_diff.collect_changed_hunks(
                repo,
                staged=True,
                base=None,
                head=None,
                explicit_files=None,
                excludes=[],
                allow_dirty=False,
            )
            self.assertEqual(hunks, {'b/a.cc': [[1, 1]]})

    def test_files_mode_handles_hidden_and_rejects_escape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td)
            repo = parent / 'repo'
            repo.mkdir()
            (parent / 'outside.cc').write_text('int x = 1;\n', encoding='utf-8')
            (repo / 'outside.cc').write_text('int y = 2;\n', encoding='utf-8')
            hidden_dir = repo / '.hidden'
            hidden_dir.mkdir()
            (hidden_dir / 'a.cc').write_text('int z = 3;\n', encoding='utf-8')

            hunks = clang_tidy_diff.collect_changed_hunks(
                repo,
                staged=False,
                base=None,
                head=None,
                explicit_files=['.hidden/a.cc', str((repo / 'outside.cc').resolve())],
                excludes=[],
                allow_dirty=False,
            )
            self.assertEqual(hunks, {'.hidden/a.cc': [[1, 1]], 'outside.cc': [[1, 1]]})

            with self.assertRaises(clang_tidy_diff.ToolError):
                clang_tidy_diff.collect_changed_hunks(
                    repo,
                    staged=False,
                    base=None,
                    head=None,
                    explicit_files=['../outside.cc'],
                    excludes=[],
                    allow_dirty=False,
                )

    def test_rejects_non_standard_cdb_name_and_subdir_root_and_bad_args(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            sub = repo / 'sub'
            sub.mkdir()
            (sub / 'a.cc').write_text('int f() { return 1; }\n', encoding='utf-8')
            _git(repo, 'add', 'sub/a.cc')
            _git(repo, 'commit', '-m', 'init')

            bad_cdb = repo / 'custom_cdb.json'
            bad_cdb.write_text('[]', encoding='utf-8')
            code, _, stderr = _run_cli([
                '--root', str(repo),
                '--compile-db', str(bad_cdb),
                '--files', 'sub/a.cc',
            ])
            self.assertEqual(code, 2)
            self.assertIn('must be named compile_commands.json', stderr)

            good_cdb = repo / 'build'
            good_cdb.mkdir()
            (good_cdb / 'compile_commands.json').write_text('[]', encoding='utf-8')
            code_sub, _, stderr_sub = _run_cli([
                '--root', str(sub),
                '--compile-db', str(good_cdb),
                '--staged',
            ])
            self.assertEqual(code_sub, 2)
            self.assertIn('must be the Git repository root', stderr_sub)

            code_mix, _, stderr_mix = _run_cli([
                '--root', str(repo),
                '--compile-db', str(good_cdb),
                '--staged', '--base', '', '--head', '',
            ])
            self.assertEqual(code_mix, 2)
            self.assertIn('choose exactly one', stderr_mix)

            code_ref, _, stderr_ref = _run_cli([
                '--root', str(repo),
                '--compile-db', str(good_cdb),
                '--base=--bad-ref', '--head', 'HEAD',
            ])
            self.assertEqual(code_ref, 2)
            self.assertIn('invalid git ref', stderr_ref)

    def test_staged_rejects_unstaged_overlap_and_dirty_covering_tu(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            hdr = repo / 'a.hpp'
            src = repo / 'a.cc'
            hdr.write_text('#pragma once\nint f();\n', encoding='utf-8')
            src.write_text('#include "a.hpp"\nint f() { return 1; }\n', encoding='utf-8')
            _git(repo, 'add', 'a.hpp', 'a.cc')
            _git(repo, 'commit', '-m', 'init')

            cdb_dir = repo / 'build'
            cdb_dir.mkdir()
            (cdb_dir / 'compile_commands.json').write_text(
                json.dumps([{'directory': str(repo), 'command': 'g++ -c a.cc', 'file': str(src)}]),
                encoding='utf-8',
            )

            # Only header staged, but its covering TU a.cc has unstaged edit -> exit 2.
            hdr.write_text('#pragma once\nint f(); // changed\n', encoding='utf-8')
            _git(repo, 'add', 'a.hpp')
            src.write_text('#include "a.hpp"\nint f() { return 2; }\n', encoding='utf-8')

            code, _, stderr = _run_cli([
                '--root', str(repo),
                '--compile-db', str(cdb_dir),
                '--staged',
            ])
            self.assertEqual(code, 2)
            self.assertIn('covering translation units', stderr)

    def test_base_head_rejects_dirty_and_head_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            src = repo / 'a.cc'
            src.write_text('int f() { return 1; }\n', encoding='utf-8')
            _git(repo, 'add', 'a.cc')
            _git(repo, 'commit', '-m', 'c1')
            c1 = _git(repo, 'rev-parse', 'HEAD').strip()

            src.write_text('int f() { return 2; }\n', encoding='utf-8')
            _git(repo, 'add', 'a.cc')
            _git(repo, 'commit', '-m', 'c2')
            c2 = _git(repo, 'rev-parse', 'HEAD').strip()

            cdb_dir = repo / 'build'
            cdb_dir.mkdir()
            (cdb_dir / 'compile_commands.json').write_text('[]', encoding='utf-8')

            src.write_text('int f() { return 3; }\n', encoding='utf-8')
            code, _, stderr = _run_cli([
                '--root', str(repo),
                '--compile-db', str(cdb_dir),
                '--base', c1, '--head', c2,
            ])
            self.assertEqual(code, 2)
            self.assertIn('uncommitted working-tree edits', stderr)

            src.write_text('int f() { return 2; }\n', encoding='utf-8')
            code2, _, stderr2 = _run_cli([
                '--root', str(repo),
                '--compile-db', str(cdb_dir),
                '--base', c1, '--head', c1,
            ])
            self.assertEqual(code2, 2)
            self.assertIn('differs from checked-out HEAD', stderr2)

    def test_same_basename_header_picks_matching_tu_not_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / 'include' / 'db').mkdir(parents=True)
            (repo / 'include' / 'net').mkdir(parents=True)
            (repo / 'src' / 'db').mkdir(parents=True)
            (repo / 'src' / 'net').mkdir(parents=True)
            db_hdr = repo / 'include' / 'db' / 'config.hpp'
            net_hdr = repo / 'include' / 'net' / 'config.hpp'
            db_cc = repo / 'src' / 'db' / 'db.cc'
            net_cc = repo / 'src' / 'net' / 'net.cc'
            db_hdr.write_text('#pragma once\nstruct DbCfg {};\n', encoding='utf-8')
            net_hdr.write_text('#pragma once\nstruct NetCfg {};\n', encoding='utf-8')
            db_cc.write_text('#include "db/config.hpp"\n', encoding='utf-8')
            net_cc.write_text('#include "net/config.hpp"\n', encoding='utf-8')

            cdb_map = {
                db_cc.resolve(): {'directory': str(repo), 'command': f'g++ -I{repo}/include -c {db_cc}', 'file': str(db_cc)},
                net_cc.resolve(): {'directory': str(repo), 'command': f'g++ -I{repo}/include -c {net_cc}', 'file': str(net_cc)},
            }
            tu_plan, uncovered = clang_tidy_diff.plan_tu_runs(
                repo,
                {'include/net/config.hpp': [[2, 2]]},
                cdb_map,
            )
            self.assertEqual(uncovered, [])
            self.assertEqual(list(tu_plan.keys()), [net_cc.resolve()])

            # If only db.cc is in compile_commands.json, include/net/config.hpp must be uncovered.
            tu_plan2, uncovered2 = clang_tidy_diff.plan_tu_runs(
                repo,
                {'include/net/config.hpp': [[2, 2]]},
                {db_cc.resolve(): cdb_map[db_cc.resolve()]},
            )
            self.assertEqual(tu_plan2, {})
            self.assertEqual(
                uncovered2,
                [{'file': 'include/net/config.hpp', 'reason': 'no_covering_translation_unit'}],
            )

    def test_parse_diagnostics_strips_ansi_filters_lines_and_captures_unlocated_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            build = repo / 'build'
            src_dir = repo / 'src'
            build.mkdir()
            src_dir.mkdir()
            src = (src_dir / 'a.cc').resolve()
            src.write_text('int x;\n', encoding='utf-8')

            raw_output = '\n'.join([
                '\x1b[1m../src/a.cc:5:10: \x1b[0;35mwarning: \x1b[0muse nullptr [modernize-use-nullptr]',
                '../src/a.cc:99:1: warning: out of changed range [modernize-use-nullptr]',
                'error: unknown argument: "-fbad-flag" [clang-diagnostic-error]',
            ])
            findings, compile_errors = clang_tidy_diff.parse_diagnostics(
                raw_output,
                repo,
                build,
                {src: [[4, 6]]},
            )
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0]['file'], 'src/a.cc')
            self.assertEqual(findings[0]['line'], 5)
            self.assertEqual(len(compile_errors), 1)
            self.assertIn('unknown argument', compile_errors[0]['message'])

    def test_uncovered_files_reported_honestly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            src = repo / 'orphan.cc'
            src.write_text('int f() { return 1; }\n', encoding='utf-8')
            _git(repo, 'add', 'orphan.cc')
            _git(repo, 'commit', '-m', 'init')

            src.write_text('int f() { return 2; }\n', encoding='utf-8')
            _git(repo, 'add', 'orphan.cc')

            cdb_dir = repo / 'build'
            cdb_dir.mkdir()
            (cdb_dir / 'compile_commands.json').write_text('[]', encoding='utf-8')

            code, stdout, _ = _run_cli([
                '--root', str(repo),
                '--compile-db', str(cdb_dir),
                '--staged', '--format', 'json',
            ])
            self.assertEqual(code, 0)
            payload = json.loads(stdout)
            self.assertEqual(payload['counts']['checked_files'], 0)
            self.assertEqual(
                payload['uncovered'],
                [{'file': 'orphan.cc', 'reason': 'not_in_compile_commands'}],
            )

            code_strict, _, _ = _run_cli([
                '--root', str(repo),
                '--compile-db', str(cdb_dir),
                '--staged', '--strict-coverage', '--format', 'json',
            ])
            self.assertEqual(code_strict, 2)


@unittest.skipUnless(shutil.which('clang-tidy') and shutil.which('g++'), 'requires clang-tidy and g++')
class ClangTidyDiffRealExecutionTests(unittest.TestCase):
    def test_catches_only_changed_lines_and_passes_after_fix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            hdr = repo / 'service.hpp'
            src = repo / 'service.cc'

            hdr.write_text(
                '#pragma once\n'
                '#include <string>\n'
                'struct Base {\n'
                '    virtual ~Base() = default;\n'
                '    virtual void Handle(std::string payload) = 0;\n'
                '};\n'
                'struct Legacy : Base {\n'
                '    void Handle(std::string payload);\n'
                '};\n',
                encoding='utf-8',
            )
            src.write_text(
                '#include "service.hpp"\n'
                '#include <memory>\n'
                '#include <string_view>\n'
                'void Legacy::Handle(std::string payload) {\n'
                '    auto old_p = std::unique_ptr<int>(new int(0));\n'
                '    (void)old_p;\n'
                '    (void)payload;\n'
                '}\n',
                encoding='utf-8',
            )
            _git(repo, 'add', 'service.hpp', 'service.cc')
            _git(repo, 'commit', '-m', 'baseline')
            base_sha = _git(repo, 'rev-parse', 'HEAD').strip()

            hdr.write_text(
                hdr.read_text(encoding='utf-8') +
                'struct NewChild : Base {\n'
                '    void Handle(std::string payload);\n'
                '};\n',
                encoding='utf-8',
            )
            src.write_text(
                src.read_text(encoding='utf-8') +
                'void NewChild::Handle(std::string payload) {\n'
                '    std::string_view sv = std::string(payload);\n'
                '    auto p = std::unique_ptr<int>(new int(1));\n'
                '    (void)sv;\n'
                '    (void)p;\n'
                '}\n',
                encoding='utf-8',
            )
            _git(repo, 'add', 'service.hpp', 'service.cc')
            _git(repo, 'commit', '-m', 'add buggy child')
            buggy_sha = _git(repo, 'rev-parse', 'HEAD').strip()

            cdb_dir = repo / 'build'
            cdb_dir.mkdir()
            (cdb_dir / 'compile_commands.json').write_text(
                json.dumps([{
                    'directory': str(repo),
                    'command': f'g++ -std=c++17 -c {src} -o {cdb_dir}/service.o',
                    'file': str(src),
                }]),
                encoding='utf-8',
            )

            code, stdout, stderr = _run_cli([
                '--root', str(repo),
                '--compile-db', str(cdb_dir),
                '--config-file', str(PRESET_YAML),
                '--base', base_sha, '--head', buggy_sha,
                '--format', 'json',
            ])
            self.assertEqual(code, 1, msg=f'stderr={stderr}\nstdout={stdout}')
            payload = json.loads(stdout)
            checks = {(f['file'], f['line'], f['check']) for f in payload['findings']}
            self.assertFalse(any(file == 'service.hpp' and line == 8 for file, line, _ in checks))
            self.assertFalse(any(file == 'service.cc' and line == 5 for file, line, _ in checks))
            self.assertIn(('service.hpp', 11, 'modernize-use-override'), checks)
            self.assertIn(('service.cc', 10, 'bugprone-dangling-handle'), checks)
            self.assertIn(('service.cc', 11, 'modernize-make-unique'), checks)

            hdr.write_text(
                hdr.read_text(encoding='utf-8').replace(
                    'struct NewChild : Base {\n    void Handle(std::string payload);\n};',
                    'struct NewChild : Base {\n    void Handle(std::string payload) override;\n};',
                ),
                encoding='utf-8',
            )
            src.write_text(
                src.read_text(encoding='utf-8').replace(
                    '    std::string_view sv = std::string(payload);\n'
                    '    auto p = std::unique_ptr<int>(new int(1));\n',
                    '    std::string owned = std::move(payload);\n'
                    '    std::string_view sv = owned;\n'
                    '    auto p = std::make_unique<int>(1);\n',
                ),
                encoding='utf-8',
            )
            _git(repo, 'add', 'service.hpp', 'service.cc')
            _git(repo, 'commit', '-m', 'fix child')
            fixed_sha = _git(repo, 'rev-parse', 'HEAD').strip()

            code2, stdout2, stderr2 = _run_cli([
                '--root', str(repo),
                '--compile-db', str(cdb_dir),
                '--config-file', str(PRESET_YAML),
                '--base', base_sha, '--head', fixed_sha,
                '--format', 'json',
            ])
            self.assertEqual(code2, 0, msg=f'stderr={stderr2}\nstdout={stdout2}')
            self.assertEqual(json.loads(stdout2)['findings'], [])

    def test_relative_cdb_dotdot_include_symlink_and_use_color(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            real_repo = base_dir / 'real_repo'
            (real_repo / 'include').mkdir(parents=True)
            (real_repo / 'src').mkdir(parents=True)
            build_dir = real_repo / 'build'
            build_dir.mkdir()
            _init_repo(real_repo)

            # Repo .clang-tidy with UseColor: true must NOT swallow findings.
            (real_repo / '.clang-tidy').write_text(
                'Checks: "-*,modernize-use-override,modernize-make-unique"\nUseColor: true\n',
                encoding='utf-8',
            )
            hdr = real_repo / 'include' / 'api.hpp'
            inl = real_repo / 'include' / 'api.inl'
            src = real_repo / 'src' / 'api.cc'
            hdr.write_text(
                '#pragma once\n'
                'struct Base { virtual ~Base() = default; virtual void Run() = 0; };\n'
                '#include "api.inl"\n',
                encoding='utf-8',
            )
            inl.write_text('#pragma once\n', encoding='utf-8')
            src.write_text('#include "../include/api.hpp"\n#include <memory>\n', encoding='utf-8')
            _git(real_repo, 'add', '.clang-tidy', 'include/api.hpp', 'include/api.inl', 'src/api.cc')
            _git(real_repo, 'commit', '-m', 'init')
            c1 = _git(real_repo, 'rev-parse', 'HEAD').strip()

            hdr.write_text(
                '#pragma once\n'
                'struct Base { virtual ~Base() = default; virtual void Run() = 0; };\n'
                'struct Impl : Base { void Run(); };\n'
                '#include "api.inl"\n',
                encoding='utf-8',
            )
            inl.write_text(
                '#pragma once\n'
                '#include <memory>\n'
                'inline int MakeNum() { auto p = std::unique_ptr<int>(new int(7)); return *p; }\n',
                encoding='utf-8',
            )
            src.write_text(
                '#include "../include/api.hpp"\n'
                '#include "../include/api.inl"\n'
                '#include <memory>\n'
                'void Impl::Run() { auto p = std::unique_ptr<int>(new int(2)); (void)p; (void)MakeNum(); }\n',
                encoding='utf-8',
            )
            _git(real_repo, 'add', 'include/api.hpp', 'include/api.inl', 'src/api.cc')
            _git(real_repo, 'commit', '-m', 'defects')
            c2 = _git(real_repo, 'rev-parse', 'HEAD').strip()

            # Access via symlink + relative compile_commands.json entry from build_dir.
            link_repo = base_dir / 'link_repo'
            os.symlink(real_repo, link_repo)
            (build_dir / 'compile_commands.json').write_text(
                json.dumps([{
                    'directory': str(link_repo / 'build'),
                    'command': 'g++ -std=c++17 -I../include -c ../src/api.cc -o api.o',
                    'file': '../src/api.cc',
                }]),
                encoding='utf-8',
            )

            code, stdout, stderr = _run_cli([
                '--root', str(link_repo),
                '--compile-db', str(link_repo / 'build'),
                '--base', c1, '--head', c2,
                '--format', 'json',
            ])
            self.assertEqual(code, 1, msg=f'stderr={stderr}\nstdout={stdout}')
            payload = json.loads(stdout)
            checks = {(f['file'], f['line'], f['check']) for f in payload['findings']}
            self.assertIn(('include/api.hpp', 3, 'modernize-use-override'), checks)
            self.assertIn(('include/api.inl', 3, 'modernize-make-unique'), checks)
            self.assertIn(('src/api.cc', 4, 'modernize-make-unique'), checks)

    def test_invalid_compiler_flag_with_warning_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            src = repo / 'badflag.cc'
            src.write_text('#include <memory>\nvoid f() { auto p = std::unique_ptr<int>(new int(1)); (void)p; }\n', encoding='utf-8')
            _git(repo, 'add', 'badflag.cc')
            _git(repo, 'commit', '-m', 'init')

            cdb_dir = repo / 'build'
            cdb_dir.mkdir()
            (cdb_dir / 'compile_commands.json').write_text(
                json.dumps([{
                    'directory': str(repo),
                    'command': f'g++ -std=c++17 --definitely-invalid-compiler-flag -c {src} -o badflag.o',
                    'file': str(src),
                }]),
                encoding='utf-8',
            )

            code, stdout, stderr = _run_cli([
                '--root', str(repo),
                '--compile-db', str(cdb_dir),
                '--config-file', str(PRESET_YAML),
                '--files', 'badflag.cc',
                '--fail-on', 'error',
                '--format', 'json',
            ])
            self.assertEqual(code, 2, msg=f'stderr={stderr}\nstdout={stdout}')
            payload = json.loads(stdout)
            self.assertTrue(payload['compile_errors'] or payload['tool_errors'])


if __name__ == '__main__':
    unittest.main()
