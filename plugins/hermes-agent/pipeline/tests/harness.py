"""plugins/hermes-agent/pipeline 测试共用夹具。

隔离方式：把仓库的 tools/pipeline/pipeline_runtime.py 复制进临时目录充当
BBT_PIPELINE_HOME，合成 pub 定义；BBT_PIPELINE_DB 指向临时库；插件
__init__.py 以独立模块名加载，register 到捕获注册的假 ctx。全程不读写
~/.bbt/pipeline/pipeline.db，不安装到 ~/.hermes。

运行：仓库根目录执行
  /usr/bin/python3 -m unittest discover -s plugins/hermes-agent/pipeline/tests -v
依赖：解释器需带 PyYAML（夹具用 start 建运行）；API 用例另需
fastapi 与 starlette TestClient（httpx）。系统 Python 缺 fastapi 时，可改用
Hermes 的 venv 解释器，并只把 PyYAML 一个包加进 PYTHONPATH。预期一律来自 DESIGN.md 契约，
不从实现倒推。
"""

import contextlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PLUGIN_INIT = PLUGIN_DIR / "__init__.py"
LINK_SH = PLUGIN_DIR / "link.sh"
REPO_PIPELINE = PLUGIN_DIR.parents[2] / "tools" / "pipeline"

_MODULE_SEQ = itertools.count()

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


class FakeCtx:
    """捕获 register() 的注册调用，不执行任何宿主行为。"""

    def __init__(self):
        self.tools = {}
        self.hooks = {}

    def register_tool(self, name, **declaration):
        self.tools[name] = declaration

    def register_hook(self, name, handler):
        self.hooks[name] = handler


class PluginCase(unittest.TestCase):
    """每个用例：临时运行库 + 临时定义 + 假 ctx 上完成注册。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "pipeline-home"
        (self.home / "pri").mkdir(parents=True)
        shutil.copy2(REPO_PIPELINE / "pipeline_runtime.py", self.home / "pipeline_runtime.py")
        self.write_definition("flow", FLOW_YAML)
        self.write_definition("loop-budget", LOOP_YAML)
        self.db = self.root / "pipeline.db"
        patcher = mock.patch.dict(os.environ, {
            "BBT_PIPELINE_DB": str(self.db),
            "BBT_PIPELINE_HOME": str(self.home),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("BBT_PIPELINE_STALL_AFTER", None)
        self.plugin = self.load_module(PLUGIN_INIT, "plugin")
        self.ctx = FakeCtx()
        self.plugin.register(self.ctx)
        self.runtime = self.ctx.hooks["post_tool_call"].args[0]

    def load_module(self, path, tag):
        name = f"_bbt_pipeline_qa_{tag}_{next(_MODULE_SEQ)}"
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.addCleanup(sys.modules.pop, name, None)
        return module

    def write_definition(self, name, body, scope="pub"):
        directory = self.home / scope / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "pipeline.yaml").write_text(body, encoding="utf-8")

    def tool(self, action, *, session: str | None = None, expect_error=False, **params):
        raw = self.plugin.run_pipeline_tool(
            self.runtime, {"action": action, **params}, session_id=session)
        result = json.loads(raw)
        if expect_error:
            self.assertIn("error", result, result)
        else:
            self.assertNotIn("error", result, result)
        return result

    def start_run(self, run_id="r1", name="flow", session: str | None = "s1", **params):
        return self.tool("start", name=name, run_id=run_id, session=session, **params)

    def advance(self, run_id="r1", name="flow", expect=0, event="prepared",
                evidence="契约测试证据", session=None):
        return self.tool("advance", name=name, run_id=run_id, expected_revision=expect,
                         event=event, evidence=evidence, session=session)

    def hook(self, name, **kwargs):
        return self.ctx.hooks[name](**kwargs)

    def query(self, sql, params=()):
        connection = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(sql, params)]
        finally:
            connection.close()

    def events(self):
        return self.query("SELECT * FROM pipeline_events ORDER BY id")

    def bindings(self):
        return self.query("SELECT * FROM pipeline_bindings ORDER BY session_id")

    def event_data(self):
        return json.loads(self.events()[-1]["data"])

    def hold_write_lock(self):
        """另一连接持有 BEGIN IMMEDIATE，模拟写锁被占。"""
        connection = sqlite3.connect(self.db, isolation_level=None, timeout=10)
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("BEGIN IMMEDIATE")
        self.addCleanup(connection.close)
        return connection

    def assert_dropped(self, hook_name, patches, **kwargs):
        """核心库抛错时 hook 必须返回 None，只警告一行且不含异常载荷。"""
        with contextlib.ExitStack() as stack:
            for attribute, mock_kwargs in patches.items():
                stack.enter_context(mock.patch.object(self.runtime, attribute, **mock_kwargs))
            logs = stack.enter_context(self.assertLogs(level="WARNING"))
            outcome = self.hook(hook_name, **kwargs)
        self.assertIsNone(outcome)
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn(f"dropped observation from {hook_name}", logs.output[0])
        self.assertNotIn("SECRET-FAILURE", logs.output[0])
        return outcome

    def assert_within_busy_timeout(self, started_at):
        """写入确实在锁上等了约 200ms：低于默认 5000ms，也不是立即失败。"""
        elapsed = time.monotonic() - started_at
        self.assertGreaterEqual(elapsed, 0.15)
        self.assertLess(elapsed, 3.0)
