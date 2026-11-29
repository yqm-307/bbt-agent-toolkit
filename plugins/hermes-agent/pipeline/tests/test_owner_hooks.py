"""post_tool_call：terminal 里 control.py 命令的 owner 绑定；已绑会话的
tool.finished 只投影元数据字段。"""

import json

from harness import PluginCase


class PostToolCallTest(PluginCase):

    def start_run_without_session(self):
        # terminal 绑定要求运行已存在。
        self.start_run(run_id="r1", session=None)

    def test_terminal_control_start_binds_owner(self):
        self.start_run_without_session()
        self.hook("post_tool_call", session_id="s-term", tool_name="terminal", status="ok",
                  args={"command": "python3 control.py start flow r1"}, result={"exit_code": 0})
        self.assertEqual([(b["session_id"], b["role"]) for b in self.bindings()],
                         [("s-term", "owner")])
        bound = [json.loads(e["data"]) for e in self.events() if e["kind"] == "session.bound"]
        self.assertEqual(bound, [{"role": "owner", "via": "terminal"}])
        finished = [json.loads(e["data"]) for e in self.events() if e["kind"] == "tool.finished"]
        self.assertEqual(finished, [{"tool": "terminal", "ok": True}])

    def test_terminal_nonzero_exit_does_not_bind_or_record(self):
        self.start_run_without_session()
        self.hook("post_tool_call", session_id="s-term", tool_name="terminal", status="error",
                  args={"command": "control.py start flow r1"}, result={"exit_code": 1},
                  error_type="CalledProcessError")
        self.assertEqual(self.bindings(), [])
        self.assertEqual([e["kind"] for e in self.events()], ["run.started"])

    def test_unmatched_command_does_not_write(self):
        self.start_run_without_session()
        self.hook("post_tool_call", session_id="s-term", tool_name="terminal", status="ok",
                  args={"command": "control.py status flow r1"}, result={"exit_code": 0})
        self.assertEqual(self.bindings(), [])
        self.assertEqual([e["kind"] for e in self.events()], ["run.started"])

    def test_bound_session_records_tool_finished_with_duration(self):
        self.start_run(session="s1")
        self.hook("post_tool_call", session_id="s1", tool_name="read_file",
                  status="ok", duration_ms=12)
        self.assertEqual(self.events()[-1]["kind"], "tool.finished")
        self.assertEqual(self.event_data(), {"tool": "read_file", "ok": True, "duration_ms": 12})

    def test_failure_records_error_type_but_not_message(self):
        self.start_run(session="s1")
        self.hook("post_tool_call", session_id="s1", tool_name="web_fetch", status="error",
                  error_type="TimeoutError",
                  error_message="SECRET-ERROR-OUTPUT 工具输出不能入库")
        self.assertEqual(self.event_data(),
                         {"tool": "web_fetch", "ok": False, "error": "TimeoutError"})
