"""绑定查找预算（§9 R2/R7）：已绑定会话普通工具调用与 post_api_request
对公开 get_binding 只查一次，未绑定也只查一次；terminal 成功匹配直接
bind_owner，完全不查。包装计数方式沿用独立审查的复现写法。"""

from unittest import mock

from harness import PluginCase


class LookupBudgetTest(PluginCase):

    def count_lookups(self):
        calls = []
        original = self.runtime.get_binding

        def counted(session_id):
            calls.append(session_id)
            return original(session_id)

        return calls, mock.patch.object(self.runtime, "get_binding", counted)

    def test_bound_post_tool_call_looks_up_binding_once(self):
        self.start_run(session="s1")
        calls, patcher = self.count_lookups()
        with patcher:
            self.hook("post_tool_call", session_id="s1", tool_name="read_file", status="ok")
        self.assertEqual(calls, ["s1"])
        self.assertEqual(self.events()[-1]["kind"], "tool.finished")

    def test_bound_post_api_request_looks_up_binding_once(self):
        self.start_run(session="s1")
        calls, patcher = self.count_lookups()
        with patcher:
            self.hook("post_api_request", session_id="s1", model="glm", api_duration=0.5)
        self.assertEqual(calls, ["s1"])
        self.assertEqual(self.events()[-1]["kind"], "llm.call")

    def test_unbound_post_tool_call_looks_up_binding_once_and_writes_nothing(self):
        self.start_run(session="s1")
        before = len(self.events())
        calls, patcher = self.count_lookups()
        with patcher:
            self.hook("post_tool_call", session_id="ghost", tool_name="read_file", status="ok")
        self.assertEqual(calls, ["ghost"])
        self.assertEqual(len(self.events()), before)

    def test_unbound_post_api_request_looks_up_binding_once_and_writes_nothing(self):
        self.start_run(session="s1")
        before = len(self.events())
        calls, patcher = self.count_lookups()
        with patcher:
            self.hook("post_api_request", session_id="ghost", model="glm", api_duration=0.5)
        self.assertEqual(calls, ["ghost"])
        self.assertEqual(len(self.events()), before)

    def test_terminal_owner_match_never_looks_up_binding(self):
        # R2 顺序固定：terminal 成功匹配优先走 owner 绑定，这是绑定查找前
        # 唯一允许写库的情形，整条路径不产生公开 get_binding 读。
        self.start_run(run_id="r1", session=None)
        calls, patcher = self.count_lookups()
        with patcher:
            self.hook("post_tool_call", session_id="s-term", tool_name="terminal", status="ok",
                      args={"command": "control.py start flow r1"}, result={"exit_code": 0})
        self.assertEqual(calls, [])
        self.assertEqual([(b["session_id"], b["role"]) for b in self.bindings()],
                         [("s-term", "owner")])
        self.assertEqual(self.events()[-1]["kind"], "tool.finished")
