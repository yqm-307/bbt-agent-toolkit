"""运行进入 final / exhausted 后：清掉全部绑定，之后不再记录被动事件。"""


from harness import PluginCase


class StoppedRunTest(PluginCase):

    def advance_to_final(self):
        # flow：screen --prepared--> review --accepted--> approved(final)。
        self.start_run(session="s1")
        self.advance(expect=0, event="prepared")
        self.advance(expect=1, event="accepted")  # 到达 final 节点，运行停止

    def test_final_run_clears_bindings_and_drops_passive_events(self):
        self.advance_to_final()
        self.assertEqual(self.bindings(), [])  # advance 原子清绑定
        self.hook("post_tool_call", session_id="s1", tool_name="read_file", status="ok")
        self.hook("on_session_finalize", session_id="s1", platform="cli")
        kinds = [e["kind"] for e in self.events()]
        self.assertNotIn("tool.finished", kinds)
        self.assertNotIn("session.ended", kinds)
        self.assertEqual(self.bindings(), [])

    def test_exhausted_run_clears_bindings_and_drops_passive_events(self):
        self.start_run(name="loop-budget", run_id="loop", session="s1")
        for revision in range(3):
            self.advance(name="loop-budget", run_id="loop", expect=revision, event="stay")
        status = self.tool("status", name="loop-budget", run_id="loop")
        self.assertEqual(status["status"], "exhausted")
        self.assertEqual(self.bindings(), [])
        self.hook("post_tool_call", session_id="s1", tool_name="read_file", status="ok")
        self.assertNotIn("tool.finished", [e["kind"] for e in self.events()])
        self.assertEqual(self.bindings(), [])

    def test_child_binding_refused_after_stop(self):
        self.advance_to_final()
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="[pipeline:flow/r1] 子任务")
        self.assertEqual(self.bindings(), [])
        self.assertNotIn("subagent.started", [e["kind"] for e in self.events()])
