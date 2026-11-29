"""tools/pipeline 测试共用夹具。

每个用例把 control.py、pipeline_runtime.py 和 pub/ 复制到临时工具箱，
BBT_PIPELINE_DB 指向临时库，断言一律来自 DESIGN.md 契约，不从实现倒推。
"""

import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PIPELINE_DIR = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

FLOW_YAML = """version: 1
id: flow
initial: screen
max_steps: 10
steps:
  screen:
    instruction: 合成：筛查候选。
    events:
      prepared: review
  review:
    instruction: 合成：人工审阅，可回退、留痕或接受。
    events:
      revise: screen
      sampled: review
      accepted: approved
  approved:
    final: true
    instruction: 合成：已通过。
"""

LOOP_YAML = """version: 1
id: loop-budget
initial: wait
max_steps: 3
steps:
  wait:
    instruction: 合成：等待外部结果，可留痕或结束。
    events:
      stay: wait
      done: finish
  finish:
    final: true
"""


def single_step(pipeline_id):
    return f"""version: 1
id: {pipeline_id}
initial: only
max_steps: 1
steps:
  only:
    instruction: 合成：一步结束。
    events:
      finish: done
  done:
    final: true
"""


class PipelineCase(unittest.TestCase):
    """临时工具箱：复制 control.py、pipeline_runtime.py 与 pub/，库指向临时文件。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.toolkit = self.root / "toolkit"
        self.pipeline = self.toolkit / "pipeline"
        self.pipeline.mkdir(parents=True)
        for filename in ("control.py", "pipeline_runtime.py"):
            shutil.copy2(PIPELINE_DIR / filename, self.pipeline / filename)
        self.pub = self.pipeline / "pub"
        shutil.copytree(PIPELINE_DIR / "pub", self.pub)
        self.pri = self.pipeline / "pri"
        self.pri.mkdir()
        self.control = self.pipeline / "control.py"
        self.db = self.root / "pipeline.db"
        self.write_definition("flow", FLOW_YAML)  # 合成主夹具，用例可覆盖

    def cli_env(self, extra=None):
        env = dict(os.environ)
        env["BBT_PIPELINE_DB"] = str(self.db)
        env.pop("BBT_PIPELINE_STALL_AFTER", None)
        if extra:
            env.update(extra)
        return env

    def run_cli(self, *args, env=None, cwd=None):
        return subprocess.run(
            [PYTHON, "-B", str(self.control), *map(str, args)],
            cwd=str(cwd or self.root),
            env=env or self.cli_env(),
            text=True,
            capture_output=True,
            check=False,
        )

    def ok_json(self, *args, env=None, cwd=None):
        result = self.run_cli(*args, env=env, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def failed(self, *args, env=None, cwd=None):
        result = self.run_cli(*args, env=env, cwd=cwd)
        self.assertEqual(
            result.returncode, 1, f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.startswith("pipeline: "), result.stderr)
        return result.stderr

    def runtime_env(self, extra=None):
        """BBT_PIPELINE_STALL_AFTER 在导入时读取，必须先设环境再导入。"""
        os.environ["BBT_PIPELINE_DB"] = str(self.db)
        os.environ.pop("BBT_PIPELINE_STALL_AFTER", None)
        if extra:
            os.environ.update(extra)
        self.addCleanup(os.environ.pop, "BBT_PIPELINE_DB", None)
        self.addCleanup(os.environ.pop, "BBT_PIPELINE_STALL_AFTER", None)
        sys.path.insert(0, str(self.pipeline))
        self.addCleanup(sys.path.remove, str(self.pipeline))
        import pipeline_runtime
        self.addCleanup(sys.modules.pop, "pipeline_runtime", None)
        return pipeline_runtime

    def write_definition(self, name, body, scope="pub"):
        directory = self.pipeline / scope / name
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "pipeline.yaml"
        path.write_text(body, encoding="utf-8")
        return path

    def run_dir(self, name, run_id):
        return self.pri / name / "runs" / run_id

    def start_flow(self, run_id="run", body=FLOW_YAML, name="flow", **extra):
        """用合成 flow 定义开一个运行，返回 status 输出的启动结果。"""
        self.write_definition(name, body)
        args = ["start", name, run_id]
        for key, value in extra.items():
            args += [f"--{key}"] if value is True else [f"--{key}", str(value)]
        return self.ok_json(*args)

    def advance_flow(self, run_id, expect, event, evidence="合成：推进", name="flow", **extra):
        args = ["advance", name, run_id, "--expect", expect, "--event", event,
                "--evidence", evidence]
        for key, value in extra.items():
            args += [f"--{key}", str(value)]
        return self.ok_json(*args)

    def write_legacy_state(self, name, run_id, state):
        """在临时 pri 布局下合成一份 v2 state.json（import-legacy 的输入复制品）。"""
        directory = self.pri / name / "runs" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "state.json"
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        return path

    @contextlib.contextmanager
    def freeze_time(self, moment):
        """把 now 注入派生读取：契约允许用时间注入证明 stalled/stale。"""
        with mock.patch("time.time", return_value=moment):
            yield
