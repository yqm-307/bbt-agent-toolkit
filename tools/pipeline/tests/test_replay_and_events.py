"""回放 until、事件分页 after/limit、字符串截断与 16KB 上限。

断言来自 DESIGN.md §2（字符串上限 evidence 4000、message 2000、label 200、
error 200，超出截断并置 truncated: true；data ≤ 16 KB）、§6（回放只用 id ≤ until
的事件派生，now 取该事件 ts）与 §7/§8（get_events after/limit ≤ 500 分页）。
"""

import time
import unittest

from harness import PipelineCase


class ReplayTest(PipelineCase):
    def test_detail_until_replays_only_events_up_to_id(self):
        """until=<event_id> 回放：只用 id ≤ until 的事件派生，状态回到当时。"""
        runtime = self.runtime_env()
        runtime.start("flow", "replay-run")
        runtime.report("flow", "replay-run", "note", message="合成：第一条备注")
        runtime.advance("flow", "replay-run", 0, "prepared", "合成：推进到审阅")
        runtime.report("flow", "replay-run", "note", message="合成：审阅中的备注")
        runtime.advance("flow", "replay-run", 1, "accepted", "合成：批准")

        events = runtime.get_events("flow", "replay-run")["events"]
        # 事件序：run.started, note, transition, note, transition。
        first_transition = next(event["id"] for event in events if event["kind"] == "transition")

        full = runtime.get_detail("flow", "replay-run")
        self.assertEqual(full["status"], "finished")
        self.assertEqual(full["current_node"], "approved")
        self.assertEqual(full["revision"], 2)
        self.assertEqual(len(full["transitions"]), 2)
        self.assertEqual(full["as_of_event_id"], events[-1]["id"])

        replayed = runtime.get_detail("flow", "replay-run", until=first_transition)
        self.assertEqual(replayed["status"], "running")
        self.assertEqual(replayed["current_node"], "review")
        self.assertEqual(replayed["revision"], 1)
        self.assertEqual(len(replayed["transitions"]), 1)
        self.assertEqual(replayed["as_of_event_id"], first_transition)
        self.assertEqual(replayed["progress"], {"visited": 2, "total": 3})
        self.assertEqual(replayed["node_states"]["review"]["status"], "current")
        self.assertEqual(replayed["node_states"]["approved"]["status"], "pending")

        # 回到 run.started 时刻：还没有任何 transition。
        initial = runtime.get_detail("flow", "replay-run", until=events[0]["id"])
        self.assertEqual(initial["current_node"], "screen")
        self.assertEqual(initial["revision"], 0)
        self.assertEqual(initial["transitions"], [])
        self.assertEqual(initial["node_states"]["screen"]["status"], "current")

    def test_replay_clock_uses_event_timestamp(self):
        """回放的 now 取 until 事件的 ts：当时活跃的子代理不会因岁月流逝变 stale。"""
        runtime = self.runtime_env({"BBT_PIPELINE_STALL_AFTER": "10"})
        runtime.start("flow", "clock-run")
        runtime.bind_child("flow", "clock-run", "child-s", via="marker", subagent_id="sa-1")
        runtime.record_passive("child-s", "subagent.started",
                               {"child_session_id": "child-s", "parent_session_id": "p"},
                               subagent_id="sa-1")

        events = runtime.get_events("flow", "clock-run")["events"]
        last = events[-1]["id"]

        # 现实时间已远超 STALL_AFTER：按当前 now 派生是 stale。
        with self.freeze_time(time.time() + 10000):
            detail = runtime.get_detail("flow", "clock-run")
        self.assertEqual(detail["node_states"]["screen"]["subagents"][0]["status"], "stale")

        # 回放到事件时刻：now 取该事件 ts，同一子代理当时是 running。
        with self.freeze_time(time.time() + 10000):
            replayed = runtime.get_detail("flow", "clock-run", until=last)
        child = replayed["node_states"]["screen"]["subagents"][0]
        self.assertEqual(child["status"], "running", replayed)

    def test_replay_rejects_unknown_or_foreign_event_id(self):
        """until 指向不存在的 id，或指针早于该运行的首个事件（属别的运行）都报错。"""
        runtime = self.runtime_env()
        # run-b 先建：它的 run.started 事件 id 比 run-a 的任何事件都小。
        runtime.start("flow", "run-b")
        runtime.start("flow", "run-a")
        foreign = runtime.get_events("flow", "run-b")["events"][0]["id"]

        with self.assertRaisesRegex(ValueError, "unknown event id"):
            runtime.get_detail("flow", "run-a", until=10 ** 9)
        with self.assertRaisesRegex(runtime.RunNotFoundError, "did not exist"):
            runtime.get_detail("flow", "run-a", until=foreign)
        with self.assertRaisesRegex(ValueError, "until must be an integer"):
            runtime.get_detail("flow", "run-a", until=0)


class EventPaginationTest(PipelineCase):
    def test_events_page_strictly_after_cursor_with_limit(self):
        """get_events 严格返回 id > after 的事件；limit 截页，next_after 续页不重不漏。"""
        runtime = self.runtime_env()
        runtime.start("flow", "page-run")
        for index in range(6):
            runtime.report("flow", "page-run", "note", message=f"合成：备注 {index}")

        first_page = runtime.get_events("flow", "page-run", after=0, limit=3)
        events = first_page["events"]
        self.assertEqual(len(events), 3)
        self.assertEqual([event["kind"] for event in events], ["run.started", "note", "note"])
        self.assertEqual(events[0]["node"], "screen")
        self.assertEqual(first_page["next_after"], events[-1]["id"])
        self.assertEqual([event["id"] for event in events], sorted(event["id"] for event in events))

        collected = list(events)
        cursor = first_page["next_after"]
        while True:
            page = runtime.get_events("flow", "page-run", after=cursor, limit=3)
            if not page["events"]:
                break
            collected.extend(page["events"])
            cursor = page["next_after"]
        self.assertEqual(len(collected), 7)  # run.started + 6 notes
        self.assertEqual(len({event["id"] for event in collected}), 7)

        tail = runtime.get_events("flow", "page-run", after=cursor, limit=3)
        self.assertEqual(tail["events"], [])
        self.assertEqual(tail["next_after"], cursor)

    def test_events_reject_out_of_range_cursor_and_limit(self):
        """after 必须是非负整数，limit 必须在 1..500。"""
        runtime = self.runtime_env()
        runtime.start("flow", "bounds-run")
        with self.assertRaisesRegex(ValueError, "after must be an integer"):
            runtime.get_events("flow", "bounds-run", after=-1)
        with self.assertRaisesRegex(ValueError, "after must be an integer"):
            runtime.get_events("flow", "bounds-run", after=1.5)
        for bad in (0, 501, -3):
            with self.subTest(limit=bad):
                with self.assertRaisesRegex(ValueError, "limit must be an integer"):
                    runtime.get_events("flow", "bounds-run", limit=bad)
        # 边界值 1 与 500 接受。
        runtime.get_events("flow", "bounds-run", limit=1)
        runtime.get_events("flow", "bounds-run", limit=500)

    def test_events_of_unknown_run_raise_not_found(self):
        """不存在运行的事件查询报 RunNotFoundError。"""
        runtime = self.runtime_env()
        with self.assertRaises(runtime.RunNotFoundError):
            runtime.get_events("flow", "missing-run")


class TruncationTest(PipelineCase):
    def test_long_fields_are_cut_and_marked_truncated(self):
        """evidence/message/label/error 超限截断并置 truncated: true，限内不动。"""
        runtime = self.runtime_env()
        runtime.start("flow", "cut-run")

        long_evidence = "证" * 5000
        runtime.advance("flow", "cut-run", 0, "prepared", long_evidence)
        events = runtime.get_events("flow", "cut-run")["events"]
        transition = next(event for event in events if event["kind"] == "transition")
        self.assertEqual(len(transition["data"]["evidence"]), 4000)
        self.assertEqual(transition["data"]["evidence"], long_evidence[:4000])
        self.assertIs(transition["data"]["truncated"], True)

        exact_evidence = "证" * 4000
        runtime.advance("flow", "cut-run", 1, "sampled", exact_evidence)
        events = runtime.get_events("flow", "cut-run")["events"]
        exact = [event for event in events if event["kind"] == "transition"][1]
        self.assertEqual(len(exact["data"]["evidence"]), 4000)
        self.assertNotIn("truncated", exact["data"])

        long_message = "消" * 2500
        runtime.report("flow", "cut-run", "note", message=long_message)
        events = runtime.get_events("flow", "cut-run")["events"]
        note = [event for event in events if event["kind"] == "note"][-1]
        self.assertEqual(len(note["data"]["message"]), 2000)
        self.assertIs(note["data"]["truncated"], True)

        long_label = "签" * 300
        runtime.report("flow", "cut-run", "task.started", task_id="t1", label=long_label)
        events = runtime.get_events("flow", "cut-run")["events"]
        task = [event for event in events if event["kind"] == "task.started"][-1]
        self.assertEqual(len(task["data"]["label"]), 200)
        self.assertIs(task["data"]["truncated"], True)

        runtime.report("flow", "cut-run", "note", message="合成：短消息")
        events = runtime.get_events("flow", "cut-run")["events"]
        short = [event for event in events if event["kind"] == "note"][-1]
        self.assertNotIn("truncated", short["data"])

    def test_error_field_in_tool_finished_is_truncated(self):
        """hook 写入的 error 字段同样按 200 字符上限截断。"""
        runtime = self.runtime_env()
        runtime.start("flow", "hook-cut-run", session_id="owner-s")
        runtime.record_passive(
            "owner-s", "tool.finished",
            {"tool": "terminal", "ok": False, "error": "错" * 500},
        )
        events = runtime.get_events("flow", "hook-cut-run")["events"]
        tool = [event for event in events if event["kind"] == "tool.finished"][-1]
        self.assertEqual(len(tool["data"]["error"]), 200)
        self.assertIs(tool["data"]["truncated"], True)

    def test_max_size_evidence_round_trip_after_truncation(self):
        """截断先行于 16KB 上限：单字段最大载荷截断后仍可写入并完整读回。"""
        runtime = self.runtime_env()
        runtime.start("flow", "big-run")
        # evidence 是唯一的长文本入口且先被截到 4000，16KB 上限经公开接口不可达；
        # 这里钉死「截断优先于上限」的顺序：4001 字输入不报错，落库的是 4000 字。
        runtime.advance("flow", "big-run", 0, "prepared", "证" * 4001)
        events = runtime.get_events("flow", "big-run")["events"]
        transition = [event for event in events if event["kind"] == "transition"][0]
        self.assertEqual(len(transition["data"]["evidence"]), 4000)
        self.assertIs(transition["data"]["truncated"], True)


if __name__ == "__main__":
    unittest.main()
