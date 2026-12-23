"""Focused regression tests for portable, repo-agnostic Stage-0 reviewer precheck."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOLKIT_ROOT = Path(__file__).resolve().parents[1]
PRECHECK = TOOLKIT_ROOT / "agents" / "reviewer" / "resources" / "review_precheck.py"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "AGENTS.md").write_text(
        "# AGENTS\n\n"
        "- Architecture: `docs/architecture/world.md`\n"
        "- Engineering: [engineering](docs/engineering/README.md)\n"
        "- Lint hint: `tools/lint/project_layout/exec.py`\n"
        "- Misc: `docs/misc/changelog.md`\n"
        "- Missing: `docs/does-not-exist.md`\n",
        encoding="utf-8",
    )
    (repo / "docs/architecture").mkdir(parents=True)
    (repo / "docs/architecture/world.md").write_text("# World Arch\n", encoding="utf-8")
    (repo / "docs/engineering").mkdir(parents=True)
    (repo / "docs/engineering/README.md").write_text("# Engineering\n", encoding="utf-8")
    (repo / "docs/misc").mkdir(parents=True)
    (repo / "docs/misc/changelog.md").write_text("# Changelog\n", encoding="utf-8")
    (repo / "world").mkdir()
    (repo / "world/sim.cc").write_text("int sim() { return 1; }\n", encoding="utf-8")
    (repo / "other.cc").write_text("int other() { return 0; }\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")


def _run_precheck(repo: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PRECHECK), "--root", str(repo), *extra_args],
        capture_output=True,
        text=True,
        check=False,
    )


class TestReviewerPrecheck(unittest.TestCase):
    def test_worktree_discovers_docs_and_catches_tracked_and_untracked_mechanical_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "world/sim.cc").write_text("int sim() { return 2; }   \n", encoding="utf-8")
            (repo / "world/new_ws.cc").write_text("int ok() { return 1; }  \n", encoding="utf-8")
            (repo / "world/bad.txt").write_bytes(b"\xff\xfeinvalid")
            (repo / "world/file#1?v=2.txt").write_text("special name ok\n", encoding="utf-8")
            req = repo / "docs/req.md"
            req.write_text("# Req\nMust keep world deterministic.\n", encoding="utf-8")

            proc = _run_precheck(
                repo,
                "--format",
                "json",
                "--strict",
                "--requirement",
                "docs/req.md",
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            data = json.loads(proc.stdout)

            self.assertEqual(data["snapshot"]["mode"], "worktree")
            self.assertTrue(data["snapshot"]["candidate_fingerprint"])
            self.assertFalse(data["snapshot"]["snapshot_mutated_during_run"])
            self.assertIn("world/file#1?v=2.txt", data["snapshot"]["changed_files"])
            self.assertGreaterEqual(data["builtin_checks"]["whitespace_count"], 2)
            self.assertEqual(data["builtin_checks"]["encoding_count"], 1)
            self.assertIn("docs/architecture/world.md", data["design_context"]["priority_design_docs"])
            self.assertIn("docs/engineering/README.md", data["design_context"]["priority_design_docs"])
            self.assertNotIn("docs/does-not-exist.md", data["design_context"]["priority_design_docs"])
            self.assertEqual(data["requirements"][0]["status"], "present")

    def test_never_auto_executes_untrusted_same_name_repo_script_without_caller_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            marker = repo / "pwned.txt"
            linter = repo / "tools/lint/project_layout/exec.py"
            linter.parent.mkdir(parents=True)
            linter.write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add same-name script")

            proc = _run_precheck(repo, "--format", "json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(marker.exists())
            data = json.loads(proc.stdout)
            self.assertEqual(data["linters"], [])
            self.assertIn("tools/lint/project_layout/exec.py", data["design_context"]["discovered_lint_hints"])

    def test_authorized_lint_spec_noise_filter_and_tamper_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as ext:
            repo = Path(tmp)
            _init_repo(repo)
            linter = repo / "tools/lint/project_layout/exec.py"
            linter.parent.mkdir(parents=True)
            linter.write_text(
                "import sys\n"
                "print('other.cc:1: baseline warning')\n"
                "print('world/sim.cc:1: layout error')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add authorized linter")

            spec_path = Path(ext) / "spec.json"
            spec_path.write_text(
                json.dumps(
                    {
                        "linters": [
                            {
                                "id": "project_layout",
                                "cmd": ["{python}", "tools/lint/project_layout/exec.py"],
                                "surface": "worktree",
                                "watch_prefixes": ["tools/lint/"],
                                "covers": ["project_layout"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            (repo / "world/sim.cc").write_text("int sim() { return 3; }\n", encoding="utf-8")
            proc = _run_precheck(repo, "--lint-spec", str(spec_path), "--format", "json", "--strict")
            self.assertEqual(proc.returncode, 1, proc.stderr)
            data = json.loads(proc.stdout)
            entry = data["linters"][0]
            self.assertEqual(entry["status"], "failed")
            self.assertEqual(entry["in_diff_total"], 1)
            self.assertEqual(entry["baseline_noise_count"], 1)

            # Tamper guard blocks execution when linter script is modified in diff
            linter.write_text("raise RuntimeError('should not execute')\n", encoding="utf-8")
            proc2 = _run_precheck(repo, "--lint-spec", str(spec_path), "--format", "json")
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            data2 = json.loads(proc2.stdout)
            self.assertEqual(data2["linters"][0]["status"], "skipped_modified_in_diff")

    def test_baseline_noise_summary_vs_unattributed_error_and_timeout_strict_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            base_sha = _git(repo, "rev-parse", "HEAD")
            (repo / "world/sim.cc").write_text("int sim() { return 4; }\n", encoding="utf-8")
            _git(repo, "add", "world/sim.cc")
            _git(repo, "commit", "-m", "update sim")
            head_sha = _git(repo, "rev-parse", "HEAD")

            # Benign summary alongside pure baseline noise -> failed_baseline_noise_only, exit 0
            benign_cmd = (
                f"{sys.executable} -c "
                "\"import sys; print('other.cc:1: old noise'); print('1 issue found'); sys.exit(1)\""
            )
            proc = _run_precheck(
                repo,
                "--base",
                base_sha,
                "--head",
                head_sha,
                "--lint",
                f"noise_only={benign_cmd}",
                "--lint-surface",
                "committed",
                "--format",
                "json",
                "--strict",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["snapshot"]["base_sha"], base_sha)
            self.assertEqual(data["snapshot"]["head_sha"], head_sha)
            self.assertEqual(data["linters"][0]["status"], "failed_baseline_noise_only")

            # Baseline noise + unattributed real error -> failed_unattributed, --strict MUST exit 2!
            mixed_cmd = (
                f"{sys.executable} -c "
                "\"import sys; print('other.cc:1: old noise'); print('config schema invalid: bad key'); sys.exit(1)\""
            )
            proc_bad = _run_precheck(
                repo,
                "--base",
                base_sha,
                "--head",
                head_sha,
                "--lint",
                f"mixed={mixed_cmd}",
                "--lint-surface",
                "committed",
                "--format",
                "json",
                "--strict",
            )
            self.assertEqual(proc_bad.returncode, 2, proc_bad.stderr)
            data_bad = json.loads(proc_bad.stdout)
            self.assertEqual(data_bad["linters"][0]["status"], "failed_unattributed")
            self.assertTrue(data_bad["incomplete_checks"])

            # Timeout under --strict MUST exit 2!
            slow_cmd = f"{sys.executable} -c \"import time; time.sleep(5)\""
            proc_to = _run_precheck(
                repo,
                "--lint",
                f"slow={slow_cmd}",
                "--linter-timeout",
                "1",
                "--format",
                "json",
                "--strict",
            )
            self.assertEqual(proc_to.returncode, 2, proc_to.stderr)
            data_to = json.loads(proc_to.stdout)
            self.assertEqual(data_to["linters"][0]["status"], "timeout")

    def test_strict_summary_regex_and_error_past_truncation_limit_not_swallowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "world/sim.cc").write_text("int sim() { return 8; }\n", encoding="utf-8")

            # 1) Tricky non-summary lines must NOT pass as benign
            for bad_line in ("结果：工具崩溃", "结果：FAIL（工具崩溃）", "--- FATAL: parser crashed"):
                cmd = (
                    f"{sys.executable} -c "
                    f"\"import sys; print('other.cc:1: old noise'); print({bad_line!r}); sys.exit(1)\""
                )
                proc = _run_precheck(repo, "--lint", f"tricky={cmd}", "--format", "json", "--strict")
                self.assertEqual(proc.returncode, 2, f"Expected exit 2 for {bad_line!r}: {proc.stdout}")
                data = json.loads(proc.stdout)
                self.assertEqual(data["linters"][0]["status"], "failed_unattributed")

            # 2) Unattributed error past MAX_DIAG_LINES (line 55) must still trigger failed_unattributed
            past_limit_cmd = (
                f"{sys.executable} -c "
                "\"import sys; print('other.cc:1: old noise'); "
                "[print('---') for _ in range(50)]; "
                "print('late real failure without path'); sys.exit(1)\""
            )
            proc2 = _run_precheck(repo, "--lint", f"late={past_limit_cmd}", "--format", "json", "--strict")
            self.assertEqual(proc2.returncode, 2, proc2.stdout)
            data2 = json.loads(proc2.stdout)
            self.assertEqual(data2["linters"][0]["status"], "failed_unattributed")
            self.assertEqual(data2["linters"][0]["first_unrecognized_general"], "late real failure without path")

    def test_symlink_lint_spec_and_mid_run_new_untracked_file_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as ext:
            repo = Path(tmp)
            _init_repo(repo)
            real_spec = Path(ext) / "real-spec.json"
            real_spec.write_text(
                json.dumps({"linters": [{"id": "x", "cmd": ["{python}", "-c", "print('ok')"]}]}),
                encoding="utf-8",
            )
            # Symlink inside repo pointing to untouched external spec -> MUST be blocked
            link_spec = repo / "lint-spec-link.json"
            os.symlink(real_spec, link_spec)
            proc = _run_precheck(repo, "--lint-spec", str(link_spec), "--format", "json", "--strict")
            self.assertEqual(proc.returncode, 2, proc.stdout)
            data = json.loads(proc.stdout)
            self.assertEqual(data["linters"][0]["status"], "skipped_modified_in_diff")

            # Remove link and verify mid-run addition of a NEW untracked file flips snapshot_mutated_during_run
            link_spec.unlink()
            (repo / "world/sim.cc").write_text("int sim() { return 10; }\n", encoding="utf-8")
            mutator = (
                f"{sys.executable} -c "
                "\"from pathlib import Path; Path('world/midrun_new.cc').write_text('int x=1;')\""
            )
            proc_mut = _run_precheck(repo, "--lint", f"mut={mutator}", "--format", "json")
            self.assertEqual(proc_mut.returncode, 2, proc_mut.stdout)
            data_mut = json.loads(proc_mut.stdout)
            self.assertTrue(data_mut["snapshot"]["snapshot_mutated_during_run"])
            self.assertEqual(data_mut["machine_covered"], [])

    def test_snapshot_isolation_for_agents_docs_and_worktree_linters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            base_sha = _git(repo, "rev-parse", "HEAD")
            (repo / "world/sim.cc").write_text("int sim() { return 6; }\n", encoding="utf-8")
            _git(repo, "add", "world/sim.cc")
            _git(repo, "commit", "-m", "change sim")
            head_sha = _git(repo, "rev-parse", "HEAD")

            # Mutate AGENTS.md and add a new doc ONLY on disk (uncommitted worktree)
            (repo / "docs/architecture/future.md").write_text("# Future\n", encoding="utf-8")
            (repo / "AGENTS.md").write_text(
                "# AGENTS\n- New: `docs/architecture/future.md`\n",
                encoding="utf-8",
            )

            # Committed mode MUST read AGENTS.md from head_sha (NOT disk) and skip worktree --lint
            proc = _run_precheck(
                repo,
                "--base",
                base_sha,
                "--head",
                head_sha,
                "--lint",
                f"wt={sys.executable} -c \"print('should skip')\"",
                "--format",
                "json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertIn("docs/architecture/world.md", data["design_context"]["priority_design_docs"])
            self.assertNotIn("docs/architecture/future.md", data["design_context"]["priority_design_docs"])
            self.assertEqual(data["linters"][0]["status"], "skipped_surface_mismatch")

            # Staged mode with diverged worktree MUST also read AGENTS.md from index (not disk)
            (repo / "world/sim.cc").write_text("int sim() { return 7; }\n", encoding="utf-8")
            _git(repo, "add", "world/sim.cc")
            proc_st = _run_precheck(repo, "--staged", "--format", "json")
            self.assertEqual(proc_st.returncode, 0, proc_st.stderr)
            data_st = json.loads(proc_st.stdout)
            self.assertNotIn("docs/architecture/future.md", data_st["design_context"]["priority_design_docs"])

    def test_non_ascii_space_and_absolute_paths_in_noise_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            (repo / "world/模拟.cc").write_text("int cn() { return 1; }\n", encoding="utf-8")
            (repo / "world/a b.cc").write_text("int sp() { return 1; }\n", encoding="utf-8")
            abs_sim = (repo / "world/sim.cc").resolve().as_posix()
            (repo / "world/sim.cc").write_text("int sim() { return 9; }\n", encoding="utf-8")

            extra_cmd = (
                f"{sys.executable} -c "
                f"\"import sys; "
                f"print('world/模拟.cc:1: error references other.cc:3'); "
                f"print('world/a b.cc:1: space path error'); "
                f"print('{abs_sim}:1: abs path error'); "
                f"print('other.cc:1: pure baseline'); "
                f"sys.exit(1)\""
            )
            proc = _run_precheck(repo, "--lint", f"paths={extra_cmd}", "--format", "json", "--strict")
            self.assertEqual(proc.returncode, 1, proc.stderr)
            data = json.loads(proc.stdout)
            entry = data["linters"][0]
            self.assertEqual(entry["status"], "failed")
            self.assertEqual(entry["in_diff_total"], 3)
            self.assertEqual(entry["baseline_noise_count"], 1)

    def test_rejects_invalid_args_and_option_like_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo)
            self.assertEqual(_run_precheck(repo, "--base", "--exec=bad", "--head", "HEAD").returncode, 2)
            self.assertEqual(_run_precheck(repo, "--base", "HEAD").returncode, 2)

    def test_symlink_is_not_followed_and_withholds_full_coverage_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as ext:
            repo = Path(tmp)
            _init_repo(repo)
            secret = Path(ext) / "secret.txt"
            secret.write_bytes(b"\xff\xfeoutside")
            os.symlink(secret, repo / "world/link.txt")
            proc = _run_precheck(repo, "--format", "json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertIn("world/link.txt", data["builtin_checks"]["symlink_files"])
            self.assertEqual(data["builtin_checks"]["encoding_count"], 0)
            self.assertEqual(data["machine_covered"], [])


if __name__ == "__main__":
    unittest.main()
