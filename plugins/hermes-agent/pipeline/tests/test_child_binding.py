"""subagent_start 的 child 绑定（标记带/不带节点、父会话继承）与
subagent_stop 解绑；child 只在 stop 解绑。"""

import json

from harness import PluginCase


class ChildBindingTest(PluginCase):

    def test_marker_with_node_pins_the_node(self):
        self.start_run(session="s1")
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="先筛查 [pipeline:flow/r1/review] 再汇报")
        binding = self.bindings()[0]
        self.assertEqual(
            (binding["session_id"], binding["role"], binding["node"],
             binding["parent_session_id"], binding["subagent_id"], binding["run_key"]),
            ("c1", "child", "review", "s1", "sub-1", "flow/r1"))
        started = self.events()[-1]
        self.assertEqual(started["kind"], "subagent.started")
        self.assertEqual(started["node"], "review")  # §3：child 绑定取标记节点
        self.assertEqual(started["subagent_id"], "sub-1")
        self.assertEqual(json.loads(started["data"]),
                         {"child_session_id": "c1", "parent_session_id": "s1"})
        bound = [json.loads(e["data"]) for e in self.events() if e["kind"] == "session.bound"]
        self.assertEqual(bound[-1], {"role": "child", "via": "marker"})

    def test_marker_without_node_uses_current_node(self):
        self.start_run(session="s1")
        self.advance(expect=0, event="prepared")  # 当前节点 review
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="[pipeline:flow/r1] 协助审阅")
        self.assertEqual(self.bindings()[0]["node"], "review")

    def test_marker_node_survives_later_advance(self):
        # 带节点的标记把 child 钉在该节点，不随运行推进迁移。
        self.start_run(session="s1")
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="[pipeline:flow/r1/screen] 子任务")
        self.advance(expect=0, event="prepared")
        self.assertEqual(self.bindings()[0]["node"], "screen")

    def test_parent_binding_inherited_without_marker(self):
        self.start_run(session="s1")
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="普通目标，没有标记")
        binding = self.bindings()[0]
        self.assertEqual((binding["role"], binding["run_key"], binding["node"]),
                         ("child", "flow/r1", "screen"))
        bound = [json.loads(e["data"]) for e in self.events() if e["kind"] == "session.bound"]
        self.assertEqual(bound[-1], {"role": "child", "via": "subagent"})

    def test_unbound_parent_without_marker_records_nothing(self):
        self.start_run(session=None)
        self.hook("subagent_start", parent_session_id="s-other", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="无标记")
        self.assertEqual(self.bindings(), [])
        self.assertEqual([e["kind"] for e in self.events()], ["run.started"])

    def test_unknown_marker_node_is_swallowed(self):
        self.start_run(session="s1")
        with self.assertLogs(level="WARNING") as logs:
            self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                      child_subagent_id="sub-1", child_goal="[pipeline:flow/r1/nope] 标记")
        self.assertEqual([b["session_id"] for b in self.bindings()], ["s1"])  # 只有 owner
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("dropped observation from subagent_start", logs.output[0])

    def test_child_stays_bound_until_stop(self):
        # §9 R1 真实时序：subagent_start → child 回合结束（插件无回合结束 hook）
        # → subagent_stop；回合内的 hook 只记观测，不能解绑，stop 仍能记上。
        self.start_run(session="s1")
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="[pipeline:flow/r1/screen] 子任务")
        self.advance(expect=0, event="prepared")  # 运行推进不迁移 child 锚点
        self.hook("post_tool_call", session_id="c1", tool_name="read_file", status="ok")
        self.hook("post_api_request", session_id="c1", model="glm", api_duration=0.4)
        kinds = [e["kind"] for e in self.events()]
        self.assertIn("tool.finished", kinds)
        self.assertIn("llm.call", kinds)
        self.assertEqual({b["session_id"] for b in self.bindings()}, {"s1", "c1"})
        self.assertIsNone(self.hook("subagent_stop", child_session_id="c1",
                                    child_status="ok", duration_ms=900))
        last = self.events()[-1]
        self.assertEqual(last["kind"], "subagent.stopped")
        self.assertEqual(last["node"], "screen")  # stop 事件落在 child 锚点节点
        self.assertEqual(json.loads(last["data"]),
                         {"child_session_id": "c1", "status": "ok", "duration_ms": 900})
        self.assertEqual([b["session_id"] for b in self.bindings()], ["s1"])

    def test_stop_for_unbound_session_records_nothing(self):
        self.start_run(session="s1")
        self.assertIsNone(self.hook("subagent_stop", child_session_id="ghost",
                                    child_status="ok", duration_ms=1))
        self.assertNotIn("subagent.stopped", [e["kind"] for e in self.events()])
        self.assertEqual([b["session_id"] for b in self.bindings()], ["s1"])
