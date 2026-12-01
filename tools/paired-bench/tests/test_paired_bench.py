"""paired_bench.py 的聚焦契约测试：判定方向、校准噪声、失败分类、rc=2 拒跑、vs_parent 与产出。

契约来源：tools/paired-bench/README.md 与 paired_bench.py 模块/函数 docstring。
合成驱动为纯 shell 脚本，按参数输出固定值（整数倍缩放），全部用例确定性、无随机抖动；
制造校准噪声的驱动按计数文件交替输出 1000/2000，A/A 配对比在 0.5 与 2.0 间交替，
噪声恒为 1.0，与计数起点奇偶无关。

运行（在仓库根目录）：
    python3 -B -I -m unittest discover -s tools/paired-bench/tests -v
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "paired_bench.py"
PY = sys.executable

# 合成驱动：mode factor n。正常输出 ok,<n>,<factor*3>，指标随 factor 整数倍缩放。
# wrong 输出错误的 n；hang 长时间睡眠（测超时杀进程组）；noisy 写 stderr 后照常输出；
# counter 按计数文件交替输出 1000/2000，用于制造确定性的 A/A 噪声。
FAKE_SH = """#!/bin/sh
mode=$1; factor=$2; n=$3
case "$mode" in
  wrong) echo "ok,$((n + 1)),3000"; exit 0 ;;
  hang) sleep 47; exit 0 ;;
  noisy) echo "log line" >&2 ;;
  counter)
    cf="__COUNTER__"
    c=0
    [ -f "$cf" ] && c=$(cat "$cf")
    c=$((c + 1))
    echo "$c" > "$cf"
    if [ $((c % 2)) -eq 1 ]; then echo "ok,$n,1000"; else echo "ok,$n,2000"; fi
    exit 0 ;;
esac
echo "ok,$n,$((factor * 3))"
"""


def write_exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def write_wrapper(path: Path, fake: Path, mode: str, factor: int) -> None:
    """驱动包装：满足「可执行文件、参数在后、stdout 打结果」的约定。"""
    write_exe(path, f'#!/bin/sh\nexec "{fake}" {mode} {factor} "$@"\n')


def card_text(*, noise="0.05", timeout=2, gate=False, record_env=False,
              allow_stderr=False, better="lower") -> str:
    lines = [
        'baseline = "base"',
        'candidate = "cand"',
        "pairs = 3",
        "warmup = 1",
        f"timeout = {timeout}",
        f"max_noise = {noise}",
    ]
    if allow_stderr:
        lines.append("allow_stderr = true")
    lines += [
        "",
        "[[prepare]]",
        'name = "pick"',
        "run = 'cp \"$VARIANT\" cand'",
    ]
    if record_env:
        lines += [
            "",
            "[[prepare]]",
            'name = "record"',
            "run = 'printf \"%s\\n\" \"$PB_EXP\" \"$PB_RUN\" \"$PB_WORKDIR\" > \"$PB_RUN/pb-env.txt\"'",
        ]
    if gate:
        lines += [
            "",
            "[[gate]]",
            'name = "unit"',
            "run = 'test \"${GATE:-pass}\" = pass'",
        ]
    lines += [
        "",
        "[[cell]]",
        'name = "run-1"',
        'args = ["1000"]',
        r"expect = 'ok,1000,\d+'",
        r"metric = 'ok,\d+,(\d+)'",
        f'better = "{better}"',
        "[[cell.sanity]]",
        'args = ["3"]',
        r"expect = 'ok,3,\d+'",
        "",
    ]
    return "\n".join(lines)


class Experiment:
    """一个临时实验：exp/ 放卡与基线，wd/ 放候选变体；全部在 TemporaryDirectory 下。"""

    def __init__(self, case: unittest.TestCase, **card_kw):
        self.root = Path(tempfile.mkdtemp(prefix="paired-bench-test-"))
        case.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.exp = self.root / "exp"
        self.wd = self.root / "wd"
        self.exp.mkdir()
        self.wd.mkdir()
        self.fake = self.exp / "fake.sh"
        write_exe(self.fake, FAKE_SH.replace("__COUNTER__", str(self.exp / "fake.counter")))
        write_wrapper(self.exp / "base", self.fake, "normal", 1000)
        (self.exp / "card.toml").write_text(card_text(**card_kw), encoding="utf-8")

    def variant(self, name: str, mode="normal", factor=1000) -> Path:
        path = self.wd / name
        write_wrapper(path, self.fake, mode, factor)
        return path

    def pb(self, *args, env=None):
        return subprocess.run(
            [PY, "-B", "-I", str(TOOL), *map(str, args)],
            capture_output=True, text=True, timeout=120,
            env=dict(os.environ, **(env or {})))

    def calibrate(self):
        return self.pb("calibrate", self.exp)

    def try_(self, label, env=None):
        return self.pb("try", self.exp, label, "--workdir", self.wd, env=env)

    def ledger(self):
        path = self.exp / "experiments.tsv"
        lines = path.read_text(encoding="utf-8").splitlines()
        header = lines[0].split("\t")
        return header, [dict(zip(header, line.split("\t"))) for line in lines[1:]]

    def receipt(self, proc):
        return json.loads(proc.stdout.strip().splitlines()[-1])


def make_variant_env(exp: Experiment, variants: dict) -> dict:
    """variants: label → (mode, factor)；逐一落盘并返回 label → VARIANT 路径的映射。"""
    return {label: str(exp.variant(label, mode, factor))
            for label, (mode, factor) in variants.items()}


class VerdictTest(unittest.TestCase):
    """判定：score-1>噪声为 gain，1-score>噪声为 regress，否则 flat；两个方向各自成立。"""

    def test_lower_better_gain_flat_regress(self):
        exp = Experiment(self, better="lower")
        variants = make_variant_env(exp, {
            "vfast": ("normal", 800),   # score = 3000/2400 = 1.25 → gain
            "vsame": ("normal", 1000),  # score = 1.0 → flat
            "vslow": ("normal", 1300),  # score ≈ 0.77 → regress
        })
        proc = exp.calibrate()
        self.assertEqual(proc.returncode, 0, f"校准应通过：{proc.stdout}{proc.stderr}")
        noise = json.loads((exp.exp / "calibration" / "calibration.json").read_text())["cells"]["run-1"]["noise"]
        self.assertEqual(noise, 0.0, "固定值驱动的 A/A 噪声应为 0（测试确定性的前提）")
        for label, verdict in [("vfast", "gain"), ("vsame", "flat"), ("vslow", "regress")]:
            with self.subTest(label=label):
                proc = exp.try_(label, env={"VARIANT": variants[label]})
                self.assertEqual(proc.returncode, 0, f"测完（任意判定）返回 0：{proc.stdout}{proc.stderr}")
                self.assertEqual(exp.receipt(proc)["status"], verdict)

    def test_higher_better_direction(self):
        exp = Experiment(self, better="higher")
        variants = make_variant_env(exp, {
            "vhigh": ("normal", 1300),  # score = 3900/3000 = 1.3 → gain
            "vlow": ("normal", 800),    # score = 0.8 → regress
        })
        self.assertEqual(exp.calibrate().returncode, 0)
        for label, verdict in [("vhigh", "gain"), ("vlow", "regress")]:
            with self.subTest(label=label):
                proc = exp.try_(label, env={"VARIANT": variants[label]})
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(exp.receipt(proc)["status"], verdict)


class CalibrateNoiseTest(unittest.TestCase):
    """calibrate 噪声超过 max_noise 返回 1，且之后 try 拒跑（rc=2）。"""

    def test_too_noisy_blocks_try(self):
        exp = Experiment(self)
        # 基线换成 counter 驱动：A/A 配对比在 0.5/2.0 交替，噪声恒为 1.0 > 0.05。
        write_wrapper(exp.exp / "base", exp.fake, "counter", 1000)
        proc = exp.calibrate()
        self.assertEqual(proc.returncode, 1, f"过噪校准应返回 1：{proc.stdout}{proc.stderr}")
        self.assertEqual(exp.receipt(proc)["status"], "too-noisy")
        calib = json.loads((exp.exp / "calibration" / "calibration.json").read_text())
        self.assertFalse(calib["passed"])
        self.assertEqual(calib["cells"]["run-1"]["noise"], 1.0)
        variant = str(exp.variant("v1"))
        proc = exp.try_("v1", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 2, f"校准未通过时 try 应拒跑：{proc.stdout}{proc.stderr}")
        self.assertIn("校准", proc.stderr)


class FailureClassificationTest(unittest.TestCase):
    """prepare/gate/run 三类失败：rc=1、账本照样记一行、note 写原因。"""

    @classmethod
    def setUpClass(cls):
        cls._case = unittest.TestCase()
        cls.exp = Experiment(cls._case, gate=True)
        cls.variants = make_variant_env(cls.exp, {
            "vsame": ("normal", 1000),
            "vwrong": ("wrong", 1000),
            "vnoisy": ("noisy", 1000),
            "vhang": ("hang", 1000),
        })
        proc = cls.exp.calibrate()
        assert proc.returncode == 0, proc.stderr

    @classmethod
    def tearDownClass(cls):
        cls._case.doCleanups()

    def test_prepare_failed(self):
        proc = self.exp.try_("p1", env={"VARIANT": str(self.exp.wd / "missing")})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.exp.receipt(proc)["status"], "prepare-failed")
        _, rows = self.exp.ledger()
        row = [r for r in rows if r["label"] == "p1"][0]
        self.assertEqual(row["verdict"], "prepare-failed")
        self.assertIn("prepare", row["note"])

    def test_gate_failed(self):
        proc = self.exp.try_("g1", env={"VARIANT": self.variants["vsame"], "GATE": "fail"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.exp.receipt(proc)["status"], "gate-failed")
        _, rows = self.exp.ledger()
        row = [r for r in rows if r["label"] == "g1"][0]
        self.assertIn("gate", row["note"])

    def test_run_failed_wrong_output(self):
        proc = self.exp.try_("r1", env={"VARIANT": self.variants["vwrong"]})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.exp.receipt(proc)["status"], "run-failed")
        _, rows = self.exp.ledger()
        row = [r for r in rows if r["label"] == "r1"][0]
        self.assertIn("输出不符合", row["note"])

    def test_run_failed_stderr(self):
        proc = self.exp.try_("r2", env={"VARIANT": self.variants["vnoisy"]})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.exp.receipt(proc)["status"], "run-failed")
        _, rows = self.exp.ledger()
        row = [r for r in rows if r["label"] == "r2"][0]
        self.assertIn("stderr", row["note"])

    def test_run_failed_timeout_no_leftover(self):
        proc = self.exp.try_("r3", env={"VARIANT": self.variants["vhang"]})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.exp.receipt(proc)["status"], "run-failed")
        _, rows = self.exp.ledger()
        row = [r for r in rows if r["label"] == "r3"][0]
        self.assertIn("超时", row["note"])
        # 超时须杀掉整个进程组：驱动 shell（命令行含实验路径）与 sleep 47 都不应残留。
        for pattern in (str(self.exp.exp), "sleep 47"):
            out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout.strip()
            self.assertEqual(out, "", f"超时后残留进程（{pattern}）：{out}")

    def test_allow_stderr_lets_noisy_driver_pass(self):
        exp = Experiment(self, allow_stderr=True)
        variant = str(exp.variant("v1", "noisy", 1000))
        self.assertEqual(exp.calibrate().returncode, 0)
        proc = exp.try_("v1", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 0, f"allow_stderr 应放行 stderr：{proc.stdout}{proc.stderr}")
        self.assertEqual(exp.receipt(proc)["status"], "flat")


class RejectTest(unittest.TestCase):
    """rc=2 拒跑：用法或配置错误。"""

    def test_uncalibrated_try_rejected(self):
        exp = Experiment(self)
        variant = str(exp.variant("v1"))
        proc = exp.try_("v1", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("calibrate", proc.stderr)

    def test_duplicate_label_rejected(self):
        exp = Experiment(self)
        variant = str(exp.variant("v1"))
        self.assertEqual(exp.calibrate().returncode, 0)
        self.assertEqual(exp.try_("v1", env={"VARIANT": variant}).returncode, 0)
        proc = exp.try_("v1", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("已用过", proc.stderr)

    def test_illegal_label_rejected(self):
        exp = Experiment(self)
        variant = str(exp.variant("v1"))
        proc = exp.try_("Bad Label", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("label", proc.stderr)

    def test_card_edit_after_calibration_rejected(self):
        exp = Experiment(self)
        variant = str(exp.variant("v1"))
        self.assertEqual(exp.calibrate().returncode, 0)
        card = exp.exp / "card.toml"
        card.write_text(card.read_text() + "\n# comment\n", encoding="utf-8")
        proc = exp.try_("v1", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("改过", proc.stderr)

    def test_baseline_binary_change_rejected(self):
        exp = Experiment(self)
        variant = str(exp.variant("v1"))
        self.assertEqual(exp.calibrate().returncode, 0)
        write_wrapper(exp.exp / "base", exp.fake, "normal", 1001)  # 内容变化 → sha256 变化
        proc = exp.try_("v1", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("基线", proc.stderr)

    def test_invalid_cards_rejected_at_calibrate(self):
        valid = card_text()
        cases = {
            "unknown-top-field": "bogus = 1\n" + valid,
            "unknown-cell-field": valid.replace(
                'better = "lower"', 'better = "lower"\nboguscell = 1'),
            "cell-missing-metric": valid.replace(r"metric = 'ok,\d+,(\d+)'" + "\n", ""),
            "metric-without-group": valid.replace(
                r"metric = 'ok,\d+,(\d+)'", r"metric = 'ok,\d+,\d+'"),
            "pairs-below-3": valid.replace("pairs = 3", "pairs = 2"),
            "duplicate-cell-name": valid + (
                '\n[[cell]]\nname = "run-1"\nargs = ["1000"]\n'
                r"expect = 'ok,1000,\d+'" + "\n" + r"metric = 'ok,\d+,(\d+)'" + "\n"),
            "bad-better-value": valid.replace('better = "lower"', 'better = "sideways"'),
            "missing-baseline-key": valid.replace('baseline = "base"\n', ""),
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                exp = Experiment(self)
                (exp.exp / "card.toml").write_text(text, encoding="utf-8")
                proc = exp.calibrate()
                self.assertEqual(proc.returncode, 2,
                                 f"{name} 应以 rc=2 拒跑：rc={proc.returncode} {proc.stdout}{proc.stderr}")
                self.assertIn("停止", proc.stderr)


def git(wd: Path, *args) -> str:
    proc = subprocess.run(["git", "-C", str(wd), *args],
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class VsParentTest(unittest.TestCase):
    """vs_parent：父提交分数中位数、dirty 行排除、dirty 候选对照 HEAD、两倍噪声阈值。"""

    def test_vs_parent_rules(self):
        exp = Experiment(self, better="higher")
        wd, x = exp.wd, exp.exp
        for name, factor in [("v05", 500), ("v15", 1500), ("v20", 2000), ("v30", 3000),
                             ("v40", 4000), ("v50", 5000), ("v55", 5500)]:
            exp.variant(name, "normal", factor)
        env = {name: str(wd / name) for name in
               ["v05", "v15", "v20", "v30", "v40", "v50", "v55"]}

        git(wd, "init", "-q", "-b", "main")
        git(wd, "config", "user.name", "test")
        git(wd, "config", "user.email", "test@test")
        (wd / ".gitignore").write_text("cand\n", encoding="utf-8")

        def commit(message, content):
            (wd / "file.txt").write_text(content, encoding="utf-8")
            git(wd, "add", "-A")
            git(wd, "commit", "-q", "-m", message)
            return git(wd, "rev-parse", "HEAD")

        def try_ok(label, variant):
            proc = exp.try_(label, env={"VARIANT": env[variant]})
            self.assertEqual(proc.returncode, 0, f"{label}: {proc.stdout}{proc.stderr}")
            return exp.receipt(proc)

        self.assertEqual(exp.calibrate().returncode, 0)

        # C1：三次干净测量（3.0, 3.0, 1.5 → 中位数 3.0）+ 一次 dirty 测量。
        c1 = commit("c1", "v1")
        r = try_ok("c1-a", "v30")
        self.assertEqual(r["vs_parent"], "", "根提交无父提交，vs_parent 应为空")
        try_ok("c1-b", "v30")
        try_ok("c1-c", "v15")
        (wd / "junk").write_text("x", encoding="utf-8")  # 未跟踪文件 → dirty
        r = try_ok("c1-dirty", "v05")
        # dirty 候选对照 HEAD（C1 自身，中位数 3.0）：0.5/3.0 ≈ 0.1667。
        self.assertEqual(r["vs_parent"], "run-1=0.1667:regress")
        (wd / "junk").unlink()

        # C2：干净测 4.0。父分数 = C1 干净行中位数 3.0 → 4/3 ≈ 1.3333；
        # 若 dirty 行（0.5）被错误计入，中位数变 2.25 → 1.7778。
        c2 = commit("c2", "v2")
        r = try_ok("c2-clean", "v40")
        self.assertEqual(r["vs_parent"], "run-1=1.3333:gain")
        # 给 C2 种一行 dirty 测量（2.0），供后续验证 dirty 行不计入父分数。
        (wd / "junk").write_text("x", encoding="utf-8")
        try_ok("c2-dirty", "v20")
        (wd / "junk").unlink()

        # C3 只留 dirty 测量；其子 C4 的 vs_parent 应为空（dirty 行不算父分数）。
        c3 = commit("c3", "v3")
        (wd / "junk").write_text("x", encoding="utf-8")
        try_ok("c3-dirty", "v20")
        (wd / "junk").unlink()
        commit("c4", "v4")
        r = try_ok("c4-clean", "v20")
        self.assertEqual(r["vs_parent"], "", "父提交只有 dirty 行时 vs_parent 应为空")

        # 阈值：两次独立测量误差叠加，按 2×A/A 噪声判定。把校准噪声改写为 0.125 → 阈值 0.25。
        calib_path = x / "calibration" / "calibration.json"
        calib = json.loads(calib_path.read_text())
        calib["cells"]["run-1"]["noise"] = 0.125
        calib_path.write_text(json.dumps(calib, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # 回到 C3（C2 的子）干净测量：before = C2 干净行 4.0（dirty 行 2.0 不计入）。
        git(wd, "checkout", "-q", c3)
        r = try_ok("c3-thresh-flat", "v50")   # 5.0/4.0 = 1.25，恰好 1+2×0.125 → flat（严格大于才算 gain）
        self.assertEqual(r["vs_parent"], "run-1=1.2500:flat")
        r = try_ok("c3-thresh-gain", "v55")   # 5.5/4.0 = 1.375，0.375 > 0.25 → gain
        self.assertEqual(r["vs_parent"], "run-1=1.3750:gain")

        # 账本 dirty 列：c1-dirty 行 dirty>0，干净行 dirty=0。
        _, rows = exp.ledger()
        by_label = {row["label"]: row for row in rows}
        self.assertNotEqual(by_label["c1-dirty"]["dirty"], "0")
        self.assertEqual(by_label["c1-a"]["dirty"], "0")
        self.assertEqual(by_label["c2-clean"]["commit"], c2[:12])


class OutputContractTest(unittest.TestCase):
    """产出：账本表头列、runs/<label>/summary.json 与 raw.jsonl、PB_* 环境变量、JSON 回执。"""

    def test_ledger_header_and_run_artifacts(self):
        exp = Experiment(self)
        variant = str(exp.variant("v1"))
        self.assertEqual(exp.calibrate().returncode, 0)
        proc = exp.try_("v1", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 0)
        receipt = exp.receipt(proc)
        self.assertEqual(receipt["label"], "v1")
        self.assertIn("run-1=", receipt["scores"])

        header, rows = exp.ledger()
        self.assertEqual(header, ["time", "label", "commit", "parent", "dirty", "verdict",
                                  "scores", "noise", "vs_parent", "wall_s", "evidence", "note"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["label"], "v1")
        self.assertEqual(rows[0]["verdict"], "flat")

        run_dir = exp.exp / "runs" / "v1"
        summary = json.loads((run_dir / "summary.json").read_text())
        self.assertEqual(summary["verdict"], "flat")
        self.assertIn("run-1", summary["cells"])
        self.assertIn("git", summary)
        raw_lines = (run_dir / "raw.jsonl").read_text().strip().splitlines()
        self.assertTrue(raw_lines, "raw.jsonl 应记录每次运行")
        first = json.loads(raw_lines[0])
        for key in ("cell", "arm", "phase", "rc", "stdout", "value"):
            self.assertIn(key, first)
        self.assertTrue((run_dir / "prepare-pick.log").exists())

    def test_pb_env_vars_visible_in_prepare(self):
        exp = Experiment(self, record_env=True)
        variant = str(exp.variant("v1"))
        self.assertEqual(exp.calibrate().returncode, 0)
        proc = exp.try_("v1", env={"VARIANT": variant})
        self.assertEqual(proc.returncode, 0)
        lines = (exp.exp / "runs" / "v1" / "pb-env.txt").read_text().splitlines()
        self.assertEqual(lines[0], str(exp.exp), "PB_EXP 应为实验目录")
        self.assertEqual(lines[1], str(exp.exp / "runs" / "v1"), "PB_RUN 应为本次运行目录")
        self.assertEqual(lines[2], str(exp.wd.resolve()), "PB_WORKDIR 应为候选目录")


if __name__ == "__main__":
    unittest.main()
