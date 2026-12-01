#!/usr/bin/env python3
"""paired-bench：基线与候选的交替配对评测，附候选账本。

一个实验目录放一张冻结的评测卡 card.toml。calibrate 让基线和自己配对（A/A），测出每格噪声；
try 对一个候选依次执行 prepare、gate，再与基线逐格交替配对采样，用配对比中位数对照 A/A 噪声
判 gain / flat / regress，并向 experiments.tsv 追加一行。工具只测量和记账，不改源码、不提交。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
import tomllib
from pathlib import Path

LABEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
CARD_KEYS = {"baseline", "candidate", "pairs", "warmup", "timeout", "max_noise", "cpus", "allow_stderr",
             "clear_env", "prepare", "gate", "cell"}
STEP_KEYS = {"name", "run", "timeout"}
CELL_KEYS = {"name", "args", "expect", "metric", "better", "cpus", "sanity"}
LEDGER_HEADER = ["time", "label", "commit", "parent", "dirty", "verdict", "scores", "noise", "vs_parent", "wall_s",
                 "evidence", "note"]


class Failed(Exception):
    """候选或配置不满足条件：带原因停下。"""


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def load_card(exp: Path) -> tuple[dict, str]:
    path = exp / "card.toml"
    raw = path.read_bytes()
    card = tomllib.loads(raw.decode("utf-8"))
    unknown = set(card) - CARD_KEYS
    for step in card.get("prepare", []) + card.get("gate", []):
        unknown |= set(step) - STEP_KEYS
    for cell in card.get("cell", []):
        unknown |= set(cell) - CELL_KEYS
    if unknown:
        raise Failed(f"评测卡有未知字段：{sorted(unknown)}")
    for key in ("baseline", "candidate", "cell"):
        if key not in card:
            raise Failed(f"评测卡缺少 {key}")
    names = [c["name"] for c in card["cell"]]
    if len(set(names)) != len(names) or not all(LABEL_RE.fullmatch(n) for n in names):
        raise Failed(f"格名须唯一且为小写字母数字：{names}")
    for cell in card["cell"]:
        missing = {"args", "expect", "metric"} - set(cell)
        if missing:
            raise Failed(f"{cell['name']}: 缺少 {sorted(missing)}")
        if cell.get("better", "higher") not in ("higher", "lower"):
            raise Failed(f"{cell['name']}: better 只能是 higher 或 lower")
        if re.compile(cell["metric"]).groups < 1:
            raise Failed(f"{cell['name']}: metric 需要一个捕获组")
    card.setdefault("pairs", 5)
    card.setdefault("warmup", 1)
    card.setdefault("timeout", 30)
    card.setdefault("max_noise", 0.05)
    card.setdefault("allow_stderr", False)
    card.setdefault("clear_env", ["LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT"])
    if card["pairs"] < 3:
        raise Failed("pairs 至少为 3，否则中位数没有意义")
    return card, hashlib.sha256(raw).hexdigest()


def spawn(argv: list[str], timeout: float, **kw) -> tuple[int | None, str, str, float]:
    """跑到结束或超时；超时杀整个进程组，返回码记 None。"""
    start = time.monotonic()
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          start_new_session=True, **kw) as p:
        try:
            out, err = p.communicate(timeout=timeout)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            out, err = p.communicate(timeout=5)
            rc = None
    return rc, out, err, time.monotonic() - start


def binary_identity(path: Path) -> dict:
    """可执行文件与它实际解析到的共享库，防止候选加载了别处的库。"""
    ident = {"path": str(path), "sha256": sha256(path), "libs": {}}
    if shutil.which("ldd"):
        rc, out, _, _ = spawn(["ldd", str(path)], 30)
        for m in re.finditer(r"=>\s+(/\S+)", out if rc == 0 else ""):
            lib = Path(m.group(1))
            ident["libs"][str(lib)] = sha256(lib)
    return ident


class Sampler:
    def __init__(self, card: dict, arms: dict[str, Path], raw: Path):
        self.card, self.arms, self.raw = card, arms, raw.open("x")
        self.env = {k: v for k, v in os.environ.items() if k not in card["clear_env"]}
        if (card.get("cpus") or any(c.get("cpus") for c in card["cell"])) and not shutil.which("taskset"):
            raise Failed("评测卡要求绑核，但找不到 taskset")

    def run(self, cell: dict, arm: str, args: list[str], expect: str, phase: str, index: int) -> float:
        """跑一次并校验输出；sanity 只校验不取数，返回 0。"""
        cpus = cell.get("cpus", self.card.get("cpus"))
        argv = [str(self.arms[arm]), *map(str, args)]
        if cpus:
            argv = ["taskset", "-c", str(cpus), *argv]
        rc, out, err, wall = spawn(argv, self.card["timeout"], env=self.env)
        body = out.strip()
        ok = rc == 0 and bool(re.fullmatch(expect, body)) and (self.card["allow_stderr"] or not err)
        value = 0.0
        if ok and phase != "sanity":
            m = re.search(cell["metric"], body)
            value = float(m.group(1)) if m else 0.0
            ok = value > 0
        row = dict(cell=cell["name"], arm=arm, phase=phase, index=index, argv=argv, rc=rc,
                   timed_out=rc is None, wall_s=round(wall, 4), stdout=out, stderr=err, value=value, ok=ok)
        self.raw.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.raw.flush()
        if not ok:
            if rc is None:
                why = "超时"
            elif rc:
                why = f"rc={rc}"
            elif err and not self.card["allow_stderr"]:
                why = "stderr 非空"
            else:
                why = "输出不符合 expect/metric"
            raise Failed(f"{cell['name']}/{arm}/{phase}#{index} 失败：{why}")
        return value

    def score_cell(self, cell: dict, first: str, second: str) -> list[float]:
        """先跑小 N 正确性，再预热，然后交替顺序配对；返回 second 相对 first 的配对比，>1 表示 second 更好。"""
        for i, s in enumerate(cell.get("sanity", [])):
            for arm in (first, second):
                self.run(cell, arm, s["args"], s["expect"], "sanity", i)
        for i in range(self.card["warmup"]):
            for arm in (first, second):
                self.run(cell, arm, cell["args"], cell["expect"], "warmup", i)
        ratios = []
        for i in range(self.card["pairs"]):
            order = (first, second) if i % 2 == 0 else (second, first)
            got = {arm: self.run(cell, arm, cell["args"], cell["expect"], "pair", i) for arm in order}
            a, b = got[first], got[second]
            ratios.append(b / a if cell.get("better", "higher") == "higher" else a / b)
        return ratios


def resolve_baseline(card: dict, exp: Path) -> Path:
    path = (exp / card["baseline"]).resolve()
    if not os.access(path, os.X_OK):
        raise Failed(f"基线不可执行：{path}")
    return path


def cmd_calibrate(exp: Path) -> int:
    card, card_sha = load_card(exp)
    base = resolve_baseline(card, exp)
    out = exp / "calibration"
    if out.exists():
        shutil.rmtree(out)  # ponytail: 重新校准直接覆盖旧结果；需要保留历史时改成按时间建目录
    out.mkdir()
    sampler = Sampler(card, {"A0": base, "A1": base}, out / "raw.jsonl")
    cells = {}
    for cell in card["cell"]:
        ratios = sampler.score_cell(cell, "A0", "A1")
        cells[cell["name"]] = {"ratios": ratios, "noise": max(abs(r - 1) for r in ratios)}
    passed = all(c["noise"] <= card["max_noise"] for c in cells.values())
    result = {"card_sha256": card_sha, "baseline": binary_identity(base), "host": platform.node(),
              "time": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
              "max_noise": card["max_noise"], "passed": passed, "cells": cells}
    (out / "calibration.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"status": "calibrated" if passed else "too-noisy",
                      "noise": {k: round(v["noise"], 4) for k, v in cells.items()}}, ensure_ascii=False))
    return 0 if passed else 1


def git_identity(workdir: Path) -> dict:
    def git(*a):
        rc, out, _, _ = spawn(["git", "-C", str(workdir), *a], 30)
        return out.strip() if rc == 0 else ""
    return {"commit": git("rev-parse", "HEAD"), "parent": git("rev-parse", "HEAD~1"),
            "dirty": len(git("status", "--porcelain").splitlines())}


def run_steps(kind: str, steps: list[dict], workdir: Path, env: dict, run_dir: Path, walls: dict) -> None:
    for step in steps:
        log = run_dir / f"{kind}-{step['name']}.log"
        rc, out, err, wall = spawn(["/bin/sh", "-c", step["run"]], step.get("timeout", 1800), cwd=workdir, env=env)
        log.write_text(f"$ {step['run']}\n# rc={rc} wall={wall:.1f}s\n{out}{err}")
        walls[f"{kind}:{step['name']}"] = round(wall, 1)
        if rc != 0:
            raise Failed(f"{kind} {step['name']} {'超时' if rc is None else f'rc={rc}'}，见 {log}")


def judge(score: float, noise: float) -> str:
    return "gain" if score - 1 > noise else "regress" if 1 - score > noise else "flat"


def parent_scores(exp: Path, parent: str) -> dict[str, float]:
    """账本里父提交各格分数的中位数（测过多次时用全部）；候选通常叠在上一个保留版本上，保留与否看相对它的变化。
    带未提交改动的行不算该提交自己的分数。"""
    path = exp / "experiments.tsv"
    if not parent or not path.exists():
        return {}
    seen: dict[str, list[float]] = {}
    lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines[1:]:
        row = dict(zip(lines[0].split("\t"), line.split("\t")))
        if row.get("commit") == parent and row.get("dirty") == "0" and row.get("scores"):
            for item in row["scores"].split():
                name, value = item.split("=")
                seen.setdefault(name, []).append(float(value))
    return {name: statistics.median(values) for name, values in seen.items()}


def append_ledger(exp: Path, row: dict) -> None:
    path = exp / "experiments.tsv"
    new = not path.exists()
    with path.open("a", encoding="utf-8") as f:
        if new:
            f.write("\t".join(LEDGER_HEADER) + "\n")
        f.write("\t".join(str(row[k]).replace("\t", " ").replace("\n", " ") for k in LEDGER_HEADER) + "\n")


def cmd_try(exp: Path, label: str, workdir: Path) -> int:
    if not LABEL_RE.fullmatch(label):
        raise Failed(f"label 须为小写字母数字：{label}")
    card, card_sha = load_card(exp)
    calib_path = exp / "calibration" / "calibration.json"
    if not calib_path.exists():
        raise Failed("还没有 A/A 校准，先运行 calibrate")
    calib = json.loads(calib_path.read_text())
    base = resolve_baseline(card, exp)
    if calib["card_sha256"] != card_sha:
        raise Failed("评测卡在校准后被改过；改卡等于新实验，请重新 calibrate")
    if calib["baseline"]["sha256"] != sha256(base):
        raise Failed("基线可执行文件在校准后变了，请重新 calibrate")
    if not calib["passed"]:
        raise Failed("A/A 噪声超过 max_noise，校准未通过，结果不可判")
    workdir = workdir.resolve()
    run_dir = exp / "runs" / label
    if run_dir.exists():
        raise Failed(f"label {label} 已用过，换一个名字；复测同一候选用 {label}-2 之类")
    run_dir.mkdir(parents=True)
    started = time.monotonic()
    walls: dict[str, float] = {}
    ident = git_identity(workdir)
    row = {"time": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "label": label,
           "commit": ident["commit"][:12], "parent": ident["parent"][:12], "dirty": ident["dirty"],
           "scores": "", "noise": "", "vs_parent": "", "evidence": run_dir.relative_to(exp), "note": ""}
    env = dict(os.environ, PB_EXP=str(exp), PB_RUN=str(run_dir), PB_WORKDIR=str(workdir))
    stage = "prepare"
    summary: dict = {"label": label, "workdir": str(workdir), "git": ident, "card_sha256": card_sha}
    try:
        run_steps("prepare", card.get("prepare", []), workdir, env, run_dir, walls)
        stage = "gate"
        run_steps("gate", card.get("gate", []), workdir, env, run_dir, walls)
        stage = "run"
        cand = Path(card["candidate"]) if os.path.isabs(card["candidate"]) else workdir / card["candidate"]
        if not os.access(cand, os.X_OK):
            raise Failed(f"prepare 之后候选仍不可执行：{cand}")
        summary["identity"] = {"baseline": binary_identity(base), "candidate": binary_identity(cand)}
        sampler = Sampler(card, {"baseline": base, "candidate": cand}, run_dir / "raw.jsonl")
        t0 = time.monotonic()
        cells = {}
        # 有未提交改动时，改动叠在 HEAD 上，对照 HEAD；否则对照父提交
        before = parent_scores(exp, row["commit"] if ident["dirty"] else row["parent"])
        for cell in card["cell"]:
            ratios = sampler.score_cell(cell, "baseline", "candidate")
            name = cell["name"]
            score, noise = statistics.median(ratios), calib["cells"][name]["noise"]
            cells[name] = {"score": score, "ratios": ratios, "noise": noise, "verdict": judge(score, noise)}
            if name in before:
                # 两次独立测量之比，两边误差会叠加，所以用两倍 A/A 噪声
                cells[name]["vs_parent"] = score / before[name]
                cells[name]["vs_parent_verdict"] = judge(score / before[name], 2 * noise)
        walls["sample"] = round(time.monotonic() - t0, 1)
        verdicts = {c["verdict"] for c in cells.values()}
        row["verdict"] = "regress" if "regress" in verdicts else "gain" if "gain" in verdicts else "flat"
        row["scores"] = " ".join(f"{k}={v['score']:.4f}" for k, v in cells.items())
        row["noise"] = " ".join(f"{k}={v['noise']:.4f}" for k, v in cells.items())
        row["vs_parent"] = " ".join(f"{k}={v['vs_parent']:.4f}:{v['vs_parent_verdict']}"
                                    for k, v in cells.items() if "vs_parent" in v)
        summary["cells"] = cells
        code = 0
    except Failed as exc:
        row["verdict"] = f"{stage}-failed"
        row["note"] = summary["error"] = str(exc)
        code = 1
    walls["total"] = round(time.monotonic() - started, 1)
    row["wall_s"] = " ".join(f"{k}={v}" for k, v in walls.items())
    summary.update(verdict=row["verdict"], wall_s=walls)
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    append_ledger(exp, row)
    receipt = {"status": row["verdict"], "label": label, "scores": row["scores"], "vs_parent": row["vs_parent"],
               "run_dir": str(run_dir)}
    if "error" in summary:
        receipt["error"] = summary["error"]
    print(json.dumps(receipt, ensure_ascii=False))
    return code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("calibrate", help="基线对基线（A/A）配对，测每格噪声；噪声超过 max_noise 返回 1")
    c.add_argument("exp", type=Path, help="实验目录，内含 card.toml")
    t = sub.add_parser("try", help="对一个候选跑 prepare → gate → 配对评分，并追加账本一行")
    t.add_argument("exp", type=Path, help="实验目录，内含 card.toml 与校准结果")
    t.add_argument("label", help="本次候选的名字，同一实验内不可重复")
    t.add_argument("--workdir", type=Path, default=Path.cwd(), help="候选源码目录，prepare/gate 在此执行；默认当前目录")
    args = ap.parse_args(argv)
    exp = args.exp.resolve()
    try:
        return cmd_calibrate(exp) if args.cmd == "calibrate" else cmd_try(exp, args.label, args.workdir)
    except (Failed, OSError, tomllib.TOMLDecodeError, KeyError, re.error) as exc:
        print(f"停止：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
