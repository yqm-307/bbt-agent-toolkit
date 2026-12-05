"""prompt_health.py --lint-skills 的回归与仓库一致性检查。

契约来源 tools/prompt-health/DESIGN.md 与 README.md：只扫描 canonical 路径
skills/<domain>/<skill-name>/SKILL.md，退出码 0/1/2 分别对应通过、违规、环境
或用法错误；Git 下未跟踪文件纳入、被忽略文件排除。

夹具为仓外临时目录的最小合成样本，经真实 CLI 观察退出码与输出；每个违规
用例只保留一个故障来源（其余维度合规），命中按规则精确匹配。一致性测试的
输入是宿主仓库本身：独立枚举 canonical 文件核对计数，防止漏扫以全绿通过。

运行（仓库无统一根入口，按组件目录执行）：
    python3 -B -m unittest discover -s tools/prompt-health/tests -v
"""

import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOL = Path(__file__).resolve().parents[1] / "prompt_health.py"
REPO_ROOT = Path(__file__).resolve().parents[3]
EXCLUDED_PARTS = {".git", ".state", ".venv", "venv", "node_modules", "build", "dist", "coverage"}

VALID_DESCRIPTION = "Use when probing lint fixture behavior."
KEBAB = "skills/zeta/probe-skill/SKILL.md"


def write_skill(root, rel, frontmatter, body="Fixture body.\n"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter + "\n---\n" + body, encoding="utf-8")


def valid_frontmatter(name="probe-skill"):
    return f"---\nname: {name}\ndescription: {VALID_DESCRIPTION}\n"


def run_lint(root, *extra_args, py_flags=("-B",)):
    return subprocess.run(
        [sys.executable, *py_flags, str(TOOL), "--root", str(root), "--lint-skills", *extra_args],
        capture_output=True, text=True)


def lint_error_lines(proc):
    return [ln for ln in proc.stdout.splitlines() if ln.startswith("LINT ERROR:")]


class LintSkillsContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 夹具落在任何 Git 工作树内时宿主仓库状态会污染枚举，全部契约用例都不成立。
        # 宿主未安装 git 时 probe 直接抛 FileNotFoundError；按 Git 对 lint 可选降级跳过。
        try:
            probe = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=tempfile.gettempdir(), capture_output=True, text=True)
        except FileNotFoundError:
            raise unittest.SkipTest("git 不可执行，夹具隔离与 Git 语义无法验证")
        if probe.returncode == 0:
            raise unittest.SkipTest(
                f"临时目录 {tempfile.gettempdir()} 位于 Git 工作树内，夹具隔离不成立")
        if subprocess.run([sys.executable, "-B", "-c", "import yaml"],
                          capture_output=True).returncode != 0:
            raise unittest.SkipTest(f"当前解释器 {sys.executable} 无 PyYAML，--lint-skills 无法执行")
        cls.yaml_unimportable = subprocess.run(
            [sys.executable, "-S", "-B", "-c", "import yaml"], capture_output=True).returncode != 0

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="lint-skills-contract-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def check_contract(self, proc, rc, rules, count_line=None):
        detail = f"（rc={proc.returncode}）输出：\n{proc.stdout}{proc.stderr}"
        self.assertEqual(proc.returncode, rc, detail)
        lines = lint_error_lines(proc)
        self.assertEqual(sorted(ln.split()[2] for ln in lines), sorted(rules),
                         f"违规规则须精确等于预期集合{detail}")
        if count_line:
            self.assertIn(count_line, proc.stdout, detail)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr,
                         f"可预期输入必须以规则行报错而非崩溃{detail}")
        return lines

    def run_rows(self, rows):
        for row in rows:
            with self.subTest(case=row["case"]):
                root = Path(tempfile.mkdtemp(prefix="lint-skills-case-"))
                self.addCleanup(shutil.rmtree, root, ignore_errors=True)
                for rel, frontmatter in row.get("files", []):
                    write_skill(root, rel, frontmatter)
                proc = run_lint(root, *row.get("extra", ()))
                lines = self.check_contract(proc, row["rc"], row["rules"], row.get("count"))
                first = lines[0] if lines else ""
                for needle in row.get("needles", ()):
                    self.assertIn(needle, first, f"首条违规行缺少 {needle!r}")
                for needle in row.get("stderr", ()):
                    self.assertIn(needle, proc.stderr)

    def test_cli_contract_cases(self):
        valid = valid_frontmatter()
        bad_name = valid_frontmatter(name="Wrong_Name")
        bad_desc = valid.replace(VALID_DESCRIPTION, "Probing lint fixture behavior.")
        blank_desc = valid.replace(VALID_DESCRIPTION, "Use when ")
        rows = [
            # 额外 frontmatter 字段必须被接受；rc=0 且计数行正确即无违规行。
            dict(case="valid fixture with extra fields", rc=0, rules=[],
                 files=[(KEBAB, valid + "metadata:\n  scope: test-fixture\n")],
                 count="LINT: 1 skills, 0 errors"),
            # 名称非法时不计入重名比较，SKILL-NAME 必须是唯一命中。
            dict(case="non-kebab name", rc=1, rules=["SKILL-NAME"], needles=[KEBAB],
                 files=[(KEBAB, valid_frontmatter(name="Bad_Name"))],
                 count="LINT: 1 skills, 1 errors"),
            # name 为合法 kebab 且 description 合规：命中只能来自目录一致性。
            dict(case="name/dir mismatch", rc=1, rules=["SKILL-DIR"],
                 needles=["'different-name'", "'actual-dir'"],
                 files=[("skills/zeta/actual-dir/SKILL.md", valid_frontmatter(name="different-name"))],
                 count="LINT: 1 skills, 1 errors"),
            # 合法 name 与 description 不应产生其他违规，重名行须含双方路径。
            dict(case="duplicate across domains", rc=1, rules=["REF-DUPLICATE-probe-skill"],
                 needles=[KEBAB, "skills/omega/probe-skill/SKILL.md"],
                 files=[(KEBAB, valid), ("skills/omega/probe-skill/SKILL.md", valid)],
                 count="LINT: 2 skills, 1 errors"),
            dict(case="description missing prefix", rc=1, rules=["SKILL-DESCRIPTION"],
                 files=[(KEBAB, bad_desc)], count="LINT: 1 skills, 1 errors"),
            dict(case="description blank after prefix", rc=1, rules=["SKILL-DESCRIPTION"],
                 files=[(KEBAB, blank_desc)], count="LINT: 1 skills, 1 errors"),
            dict(case="invalid yaml", rc=1, rules=["SKILL-FRONTMATTER"],
                 files=[(KEBAB, "---\nname: [probe-skill\n")], count="LINT: 1 skills, 1 errors"),
            dict(case="missing frontmatter", rc=1, rules=["SKILL-FRONTMATTER"],
                 files=[(KEBAB, "")], count="LINT: 1 skills, 1 errors"),
            dict(case="non-mapping frontmatter", rc=1, rules=["SKILL-FRONTMATTER"],
                 files=[(KEBAB, "---\njust-a-scalar\n")], count="LINT: 1 skills, 1 errors"),
            # canonical 之外带同名错误的样本：任何命中都说明越界扫描。
            # skills/vendor/ 等 canonical 形状路径按 DESIGN 不豁免，不在此夹具内。
            dict(case="out-of-scope shapes ignored", rc=0, rules=[],
                 files=[(KEBAB, valid),
                        ("plugins/hermes-agent/probe-plugin/skills/wrong-name/SKILL.md", bad_name),
                        ("skills/dist/copied-skill/SKILL.md", bad_name),
                        ("skills/zeta/probe-skill/extra/SKILL.md", bad_name),
                        ("skills/zeta/SKILL.md", bad_name)],
                 count="LINT: 1 skills, 0 errors"),
            # 无 canonical 文件是范围错误而非违规，报 stderr 退出 2。
            dict(case="no canonical scope", rc=2, rules=[], files=[], stderr=["SKILL-SCOPE"]),
            # 与其他选项混用由 argparse 拒绝，lint 逻辑根本不进入。
            dict(case="mixed with --gate rejected", rc=2, rules=[], extra=["--gate"],
                 files=[(KEBAB, valid)], stderr=["--lint-skills"]),
        ]
        self.run_rows(rows)

    def test_git_scope_includes_untracked_and_excludes_ignored(self):
        if shutil.which("git") is None:
            self.skipTest("git 不可用，无法验证纳入/忽略语义")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text("skills/zeta/ignored-copy/\n", encoding="utf-8")
        write_skill(self.root, "skills/zeta/tracked-one/SKILL.md",
                    valid_frontmatter(name="tracked-one"))
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        # git ls-files --cached 枚举 staged 文件，无需 commit；提交不改变枚举结果。
        # 未跟踪文件经 --others 纳入：它是唯一违规来源，漏纳则计数与规则双双失守。
        write_skill(self.root, "skills/zeta/new-untracked/SKILL.md",
                    valid_frontmatter(name="dir-mismatch"))
        write_skill(self.root, "skills/zeta/ignored-copy/SKILL.md",
                    valid_frontmatter(name="different-name"))
        proc = run_lint(self.root)
        lines = self.check_contract(proc, 1, ["SKILL-DIR"], "LINT: 2 skills, 1 errors")
        self.assertIn("skills/zeta/new-untracked/SKILL.md", lines[0],
                      "未跟踪 canonical 文件未纳入扫描")
        self.assertNotIn("ignored-copy", proc.stdout, "被忽略文件不应计入扫描范围")

    def test_git_enumeration_failure_exits_2(self):
        # 工作树内 git ls-files 非零：lint 不得退回目录扫描放行，须退出 2 并在 stderr 指认 git。
        # subprocess.run 被 mock 替换，测试中 git 从不真正执行，探测与枚举行为均由合成应答决定。
        write_skill(self.root, KEBAB, valid_frontmatter())

        def fake_run(args, **kwargs):
            argv = [str(a) for a in args]
            if "git" in argv and "rev-parse" in argv:
                # 任意 rev-parse 探测形式（--is-inside-work-tree / --show-toplevel 等）
                # 统一应答成功：本夹具模拟已识别的 Git 工作树。
                return subprocess.CompletedProcess(argv, 0, stdout="true\n", stderr="")
            if "git" in argv and "ls-files" in argv:
                return subprocess.CompletedProcess(argv, 128, stdout="", stderr="fatal: synthetic index error")
            raise AssertionError(f"mock 之外的子进程调用: {argv}")

        sys.path.insert(0, str(TOOL.parent))
        self.addCleanup(sys.path.remove, str(TOOL.parent))
        import prompt_health
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch.object(prompt_health.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(sys, "stdout", buf_out), \
                mock.patch.object(sys, "stderr", buf_err):
            rc = prompt_health.lint_skills(self.root)
        out, err = buf_out.getvalue(), buf_err.getvalue()
        detail = f"rc={rc} stdout={out!r} stderr={err!r}"
        self.assertEqual(rc, 2, f"工作树枚举失败必须退出 2，不得退回目录扫描放行{detail}")
        self.assertNotIn("LINT:", out, f"枚举失败时不得产出任何计数/成功摘要{detail}")
        self.assertIn("git", err.lower(), f"诊断必须指认 git{detail}")

    def test_missing_pyyaml_exits_2(self):
        if not self.yaml_unimportable:
            self.skipTest(f"{sys.executable} -S 仍可导入 yaml，无法构造无依赖环境")
        write_skill(self.root, KEBAB, valid_frontmatter())
        proc = run_lint(self.root, py_flags=("-S", "-B"))
        self.check_contract(proc, 2, [])
        self.assertIn("PyYAML", proc.stderr)


def enumerate_canonical_skill_files(root):
    # 按 DESIGN 的 canonical 形状独立枚举，与工具实现共用尽可能少的逻辑。
    def canonical(rel):
        parts = rel.split("/")
        return (len(parts) == 4 and parts[0] == "skills"
                and parts[3] == "SKILL.md"
                and not any(part in EXCLUDED_PARTS for part in parts))

    git = shutil.which("git")
    if git:
        probe = subprocess.run(
            [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root, capture_output=True, text=True)
        if probe.returncode == 0:
            return sorted(rel for rel in probe.stdout.split("\0") if rel and canonical(rel))
    rows = []
    if (root / "skills").is_dir():
        for path in (root / "skills").rglob("SKILL.md"):
            rel = path.relative_to(root).as_posix()
            if path.is_file() and canonical(rel):
                rows.append(rel)
    return sorted(rows)


class ToolkitCanonicalSkillsConsistencyTest(unittest.TestCase):
    def test_canonical_skills_pass_lint_with_exact_count(self):
        if subprocess.run([sys.executable, "-B", "-c", "import yaml"],
                          capture_output=True).returncode != 0:
            self.skipTest(f"当前解释器 {sys.executable} 无 PyYAML，--lint-skills 无法执行")
        canonical = enumerate_canonical_skill_files(REPO_ROOT)
        if not canonical:
            self.skipTest(f"{REPO_ROOT} 内无 canonical skill 文件，无一致性可检查")
        proc = run_lint(REPO_ROOT)
        detail = f"（rc={proc.returncode}）输出：\n{proc.stdout}{proc.stderr}"
        self.assertEqual(proc.returncode, 0, f"仓库 canonical skill 须全部通过 lint{detail}")
        self.assertIn(f"LINT: {len(canonical)} skills, 0 errors", proc.stdout,
                      f"lint 计数须与独立枚举一致，漏扫不能以全绿通过{detail}")


if __name__ == "__main__":
    unittest.main()
