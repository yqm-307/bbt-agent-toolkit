"""on_session_finalize（§9 R1）：已绑定会话写 session.ended 并解绑，回调必须
返回 None；未绑定会话无副作用。"""

import json

from harness import PluginCase


class FinalizeTest(PluginCase):

    def test_finalize_unbinds_bound_session_and_returns_none(self):
        self.start_run(session="s1")
        outcome = self.hook("on_session_finalize", session_id="s1", platform="cli")
        self.assertIsNone(outcome)
        self.assertEqual(self.bindings(), [])
        last = self.events()[-1]
        self.assertEqual((last["kind"], last["source"], last["session_id"]),
                         ("session.ended", "hook", "s1"))
        self.assertEqual(json.loads(last["data"]), {})

    def test_finalize_unbound_session_is_noop(self):
        self.start_run(session="s1")
        before = len(self.events())
        self.assertIsNone(self.hook("on_session_finalize", session_id="ghost", platform="cli"))
        self.assertEqual(len(self.events()), before)
        self.assertEqual([b["session_id"] for b in self.bindings()], ["s1"])

    def test_finalize_without_session_id_is_noop(self):
        self.assertIsNone(self.hook("on_session_finalize", platform="cli"))
        self.assertFalse(self.db.exists())

    def test_child_finalize_is_noop_and_stop_still_unbinds(self):
        # §9 R1 独立审查复现时序：child 已绑定时 finalize 不解绑、不写
        # session.ended、返回 None；之后的 subagent_stop 仍能记上并解绑。
        self.start_run(session="s1")
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="[pipeline:flow/r1/screen] 子任务")
        before_kinds = [e["kind"] for e in self.events()]
        outcome = self.hook("on_session_finalize", session_id="c1", platform="cli")
        self.assertIsNone(outcome)
        self.assertIn("c1", [b["session_id"] for b in self.bindings()])
        self.assertEqual([e["kind"] for e in self.events()], before_kinds)
        self.assertNotIn("session.ended", before_kinds)
        self.assertIsNone(self.hook("subagent_stop", child_session_id="c1",
                                    child_status="ok", duration_ms=5))
        self.assertEqual(self.events()[-1]["kind"], "subagent.stopped")
        self.assertEqual([b["session_id"] for b in self.bindings()], ["s1"])

    def test_owner_finalize_ends_only_the_owner_session(self):
        # §9 R1 另一支：child 在场时 owner finalize 仍写一条 session.ended
        # 并解绑 owner，child 绑定保留到它自己的 stop。
        self.start_run(session="s1")
        self.hook("subagent_start", parent_session_id="s1", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="[pipeline:flow/r1/screen] 子任务")
        outcome = self.hook("on_session_finalize", session_id="s1", platform="cli")
        self.assertIsNone(outcome)
        last = self.events()[-1]
        self.assertEqual((last["kind"], last["session_id"]), ("session.ended", "s1"))
        self.assertEqual([b["session_id"] for b in self.bindings()], ["c1"])
        self.assertEqual([e["session_id"] for e in self.events() if e["kind"] == "session.ended"],
                         ["s1"])
