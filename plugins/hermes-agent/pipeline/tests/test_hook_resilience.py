"""hook 韧性：核心库抛错时每个 hook 都不外抛、只丢观测并警告一行；
所有 hook 写入带 busy_timeout_ms=200；撞真实写锁约 200ms 放弃一次、
不重试、不外抛。"""

import contextlib
import time
from unittest import mock

from harness import PluginCase

BOUND = {"session_id": "s1", "run_key": "flow/r1", "role": "owner", "node": "screen",
         "parent_session_id": None, "subagent_id": None, "bound_at": 0.0}


class HookResilienceTest(PluginCase):

    def test_post_tool_call_survives_get_binding_failure(self):
        self.assert_dropped("post_tool_call",
                            {"get_binding": {"side_effect": RuntimeError("SECRET-FAILURE")}},
                            session_id="s1", tool_name="read_file", status="ok")

    def test_post_tool_call_survives_bind_owner_failure(self):
        self.assert_dropped("post_tool_call",
                            {"bind_owner": {"side_effect": RuntimeError("SECRET-FAILURE")}},
                            session_id="s1", tool_name="terminal", status="ok",
                            args={"command": "control.py start flow r1"},
                            result={"exit_code": 0})

    def test_post_tool_call_survives_record_passive_failure(self):
        self.assert_dropped("post_tool_call",
                            {"get_binding": {"return_value": dict(BOUND)},
                             "record_passive": {"side_effect": RuntimeError("SECRET-FAILURE")}},
                            session_id="s1", tool_name="read_file", status="ok")

    def test_subagent_start_survives_bind_child_failure(self):
        self.assert_dropped("subagent_start",
                            {"bind_child": {"side_effect": RuntimeError("SECRET-FAILURE")}},
                            parent_session_id="p", child_session_id="c",
                            child_subagent_id="sub", child_goal="[pipeline:flow/r1/screen] 任务")

    def test_subagent_start_survives_parent_lookup_failure(self):
        self.assert_dropped("subagent_start",
                            {"get_binding": {"side_effect": RuntimeError("SECRET-FAILURE")}},
                            parent_session_id="p", child_session_id="c",
                            child_subagent_id="sub", child_goal="无标记")

    def test_subagent_stop_survives_record_passive_failure(self):
        self.assert_dropped("subagent_stop",
                            {"record_passive": {"side_effect": RuntimeError("SECRET-FAILURE")}},
                            child_session_id="c", child_status="ok", duration_ms=5)

    def test_post_api_request_survives_record_passive_failure(self):
        self.assert_dropped("post_api_request",
                            {"get_binding": {"return_value": dict(BOUND)},
                             "record_passive": {"side_effect": RuntimeError("SECRET-FAILURE")}},
                            session_id="s1", model="glm", api_duration=1.0)

    def test_on_session_finalize_survives_record_passive_failure(self):
        # §9 R1：finalize 只对已绑定 owner 走 record_passive，先让 get_binding
        # 返回 owner 绑定才能覆盖写入抛错分支。
        self.assert_dropped("on_session_finalize",
                            {"get_binding": {"return_value": dict(BOUND)},
                             "record_passive": {"side_effect": RuntimeError("SECRET-FAILURE")}},
                            session_id="s1", platform="cli")

    def test_hook_writes_pass_200ms_busy_timeout(self):
        self.start_run(session="s1")
        attempts = []
        originals = {name: getattr(self.runtime, name)
                     for name in ("bind_owner", "bind_child", "record_passive")}

        def wrap(name, fn):
            def counted(*args, **kwargs):
                attempts.append((name, kwargs.get("busy_timeout_ms")))
                return fn(*args, **kwargs)
            return counted

        with contextlib.ExitStack() as stack:
            for name, fn in originals.items():
                stack.enter_context(mock.patch.object(self.runtime, name, wrap(name, fn)))
            self.hook("post_tool_call", session_id="s-term", tool_name="terminal",
                      status="ok", args={"command": "control.py start flow r1"},
                      result={"exit_code": 0})
            self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                      child_subagent_id="sub-1", child_goal="[pipeline:flow/r1/screen] 子任务")
            self.hook("post_tool_call", session_id="c1", tool_name="read_file",
                      status="ok", duration_ms=2)
            self.hook("post_api_request", session_id="c1", model="glm", api_duration=0.5,
                      usage={"input_tokens": 1, "output_tokens": 2})
            self.hook("subagent_stop", child_session_id="c1", child_status="ok", duration_ms=7)
            self.hook("on_session_finalize", session_id="s1", platform="cli")
        self.assertEqual(self.plugin.HOOK_TIMEOUT_MS, 200)
        self.assertEqual(len(attempts), 8)
        self.assertEqual({name for name, _ in attempts},
                         {"bind_owner", "bind_child", "record_passive"})
        for name, timeout in attempts:
            self.assertEqual(timeout, 200, (name, timeout))

    def test_locked_write_gives_up_once_and_keeps_binding(self):
        self.start_run(session="s1")
        attempts = []
        original = self.runtime.record_passive

        def counting(session_id, kind, data=None, **kwargs):
            attempts.append(kwargs.get("busy_timeout_ms"))
            return original(session_id, kind, data, **kwargs)

        lock = self.hold_write_lock()
        started_at = time.monotonic()
        with mock.patch.object(self.runtime, "record_passive", counting), \
                self.assertLogs(level="WARNING") as logs:
            outcome = self.hook("post_tool_call", session_id="s1",
                                tool_name="read_file", status="ok")
        self.assert_within_busy_timeout(started_at)
        lock.rollback()
        lock.close()
        self.assertIsNone(outcome)
        self.assertEqual(attempts, [200])  # 只尝试一次，且带 200ms 超时
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("dropped observation from post_tool_call", logs.output[0])
        self.assertEqual([e["kind"] for e in self.events()], ["run.started", "session.bound"])
        self.assertEqual([b["session_id"] for b in self.bindings()], ["s1"])  # 绑定保留

    def test_locked_stop_drops_event_and_keeps_child_binding(self):
        self.start_run(session="s1")
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="[pipeline:flow/r1/screen] 子任务")
        lock = self.hold_write_lock()
        started_at = time.monotonic()
        with self.assertLogs(level="WARNING") as logs:
            outcome = self.hook("subagent_stop", child_session_id="c1",
                                child_status="ok", duration_ms=5)
        self.assert_within_busy_timeout(started_at)
        lock.rollback()
        lock.close()
        self.assertIsNone(outcome)
        self.assertEqual(len(logs.output), 1, logs.output)
        # 没有补写，锁释放后也没有后台重试。
        self.assertNotIn("subagent.stopped", [e["kind"] for e in self.events()])
        self.assertEqual({b["session_id"] for b in self.bindings()}, {"s1", "c1"})
