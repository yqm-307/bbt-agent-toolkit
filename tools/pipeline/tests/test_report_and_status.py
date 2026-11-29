"""report 各 kind 的写入与校验，以及 status/runtime detail 的派生字段。

断言来自 DESIGN.md §3（主动上报封闭集合、必填字段、percent 0-100、停止后拒绝）
与 §6（detail 形状：node_states/tasks/visits/tokens/blocked、transitions、as_of_event_id）。
"""

import unittest

from harness import PipelineCase

NODE_STATE_KEYS = {
    "status", "visits", "duration_s", "tasks", "subagents", "tool_calls",
    "tool_errors", "llm_calls", "tokens", "blocked", "last_activity_at",
}
DETAIL_KEYS = {
    "definition_sha256", "initial", "nodes", "node_states", "transitions",
    "bindings", "as_of_event_id",
}


class ReportValidationTest(PipelineCase):
    def test_rejects_unknown_kind_missing_task_id_and_field_misuse(self):
        """未知 kind、缺 task_id、非 task kind 带 task、kind 不接受的字段都被拒。"""
        self.start_flow()
        stderr = self.failed("report", "flow", "run", "--kind", "bogus", "--message", "合成")
        self.assertIn("unknown report kind", stderr)

        stderr = self.failed("report", "flow", "run", "--kind", "task.started")
        self.assertIn("task id must be non-empty", stderr)

        stderr = self.failed("report", "flow", "run", "--kind", "note",
                             "--message", "合成", "--task", "t1")
        self.assertIn("does not accept a task id", stderr)

        cases = [
            (("--kind", "task.started", "--task", "t1", "--percent", "10"), "task.started does not accept: percent"),
            (("--kind", "task.progress", "--task", "t1", "--label", "甲"), "task.progress does not accept: label"),
            (("--kind", "note", "--message", "合成", "--reason", "甲"), "note does not accept: reason"),
            (("--kind", "node.blocked", "--reason", "甲", "--outcome", "ok"), "node.blocked does not accept: outcome"),
        ]
        for options, message in cases:
            with self.subTest(options=options):
                stderr = self.failed("report", "flow", "run", *options)
                self.assertIn(message, stderr)

    def test_rejects_out_of_range_percent_and_bad_outcome(self):
        """percent 越界（-1/101）拒绝，边界 0/100 接受；outcome 枚举外的值被 argparse 拒。"""
        self.start_flow()
        for value in ("-1", "101"):
            with self.subTest(percent=value):
                stderr = self.failed(
                    "report", "flow", "run", "--kind", "task.progress",
                    "--task", "t1", "--percent", value,
                )
                self.assertIn("percent must be an integer from 0 to 100", stderr)
        for value in ("0", "100"):
            with self.subTest(percent=value):
                result = self.ok_json(
                    "report", "flow", "run", "--kind", "task.progress",
                    "--task", "t1", "--percent", value,
                )
                self.assertEqual(result["data"]["percent"], int(value))

        result = self.run_cli(
            "report", "flow", "run", "--kind", "task.finished",
            "--task", "t1", "--outcome", "bogus",
        )
        self.assertEqual(result.returncode, 2)  # argparse choices 参数错误
        self.assertEqual(result.stdout, "")

    def test_required_fields_of_blocked_and_note(self):
        """node.blocked 必须有 reason，note 必须有 message，task.finished 必须有合法 outcome。"""
        self.start_flow()
        stderr = self.failed("report", "flow", "run", "--kind", "node.blocked")
        self.assertIn("reason must be non-empty", stderr)
        stderr = self.failed("report", "flow", "run", "--kind", "note")
        self.assertIn("message must be non-empty", stderr)
        stderr = self.failed("report", "flow", "run", "--kind", "task.finished", "--task", "t1")
        self.assertIn("outcome must be one of: ok, failed, skipped", stderr)

    def test_report_kinds_write_events_on_current_node(self):
        """六种 kind 全部写入：kind/data/task_id 正确，node 归属写入时刻的当前节点。"""
        self.start_flow()

        started = self.ok_json(
            "report", "flow", "run", "--kind", "task.started",
            "--task", "t1", "--label", "合成：盘点候选",
        )
        self.assertEqual(started["kind"], "task.started")
        self.assertEqual(started["task_id"], "t1")
        self.assertEqual(started["node"], "screen")
        self.assertEqual(started["data"], {"label": "合成：盘点候选"})
        self.assertEqual(started["source"], "cli")

        progress = self.ok_json(
            "report", "flow", "run", "--kind", "task.progress",
            "--task", "t1", "--percent", "40", "--message", "合成：过半",
        )
        self.assertEqual(progress["data"], {"percent": 40, "message": "合成：过半"})

        finished = self.ok_json(
            "report", "flow", "run", "--kind", "task.finished",
            "--task", "t1", "--outcome", "ok", "--message", "合成：完成",
        )
        self.assertEqual(finished["data"], {"outcome": "ok", "message": "合成：完成"})

        blocked = self.ok_json(
            "report", "flow", "run", "--kind", "node.blocked", "--reason", "合成：等待输入"
        )
        self.assertEqual(blocked["data"], {"reason": "合成：等待输入"})
        self.assertIsNone(blocked["task_id"])

        unblocked = self.ok_json(
            "report", "flow", "run", "--kind", "node.unblocked", "--message", "合成：已拿到输入"
        )
        self.assertEqual(unblocked["data"], {"message": "合成：已拿到输入"})

        note = self.ok_json("report", "flow", "run", "--kind", "note", "--message", "合成：备注")
        self.assertEqual(note["data"], {"message": "合成：备注"})

        for event in (started, progress, finished, blocked, unblocked, note):
            self.assertEqual(event["node"], "screen", event)
            self.assertEqual(set(event), {
                "id", "ts", "source", "kind", "node", "revision",
                "session_id", "subagent_id", "task_id", "data",
            })

        # 推进后新事件归属新节点。
        self.advance_flow("run", 0, "prepared")
        moved = self.ok_json("report", "flow", "run", "--kind", "note", "--message", "合成：二审")
        self.assertEqual(moved["node"], "review")

        status = self.ok_json("status", "flow", "run", "--history")
        self.assertEqual(len(status["events"]), 9)  # run.started + 6 次上报 + transition + 换节点 note


class DetailShapeTest(PipelineCase):
    def test_runtime_detail_projects_tasks_visits_and_transitions(self):
        """detail 形状符合契约 §6：node_states、tasks、visits、transitions、tokens。"""
        self.start_flow()
        self.ok_json("report", "flow", "run", "--kind", "task.started",
                     "--task", "t1", "--label", "合成：盘点")
        self.ok_json("report", "flow", "run", "--kind", "task.progress",
                     "--task", "t1", "--percent", "50", "--message", "合成：一半")
        self.ok_json("report", "flow", "run", "--kind", "task.finished",
                     "--task", "t1", "--outcome", "failed", "--message", "合成：验收未过")
        self.advance_flow("run", 0, "prepared", "合成：候选已备")

        status = self.ok_json("status", "flow", "run")
        detail = status["runtime"]
        self.assertTrue(DETAIL_KEYS <= set(detail), detail.keys())

        self.assertEqual(detail["current_node"], "review")
        self.assertEqual(detail["revision"], 1)
        self.assertEqual(detail["progress"], {"visited": 2, "total": 3})
        self.assertEqual(detail["counts"]["tasks_failed"], 1)
        self.assertEqual(detail["counts"]["tasks_open"], 0)
        self.assertIsNone(detail["blocked_reason"])

        states = detail["node_states"]
        self.assertEqual(set(states), {"screen", "review", "approved"})
        for node_state in states.values():
            self.assertEqual(set(node_state), NODE_STATE_KEYS)

        screen = states["screen"]
        self.assertEqual(screen["status"], "done")
        self.assertEqual(len(screen["visits"]), 1)
        visit = screen["visits"][0]
        self.assertIsNone(visit["via_event"])  # initial 节点无入边事件
        self.assertIsNotNone(visit["exited_at"])
        self.assertGreaterEqual(visit["exited_at"], visit["entered_at"])
        self.assertGreater(screen["duration_s"], -1)

        review = states["review"]
        self.assertEqual(review["status"], "current")
        self.assertEqual(review["visits"][0]["via_event"], "prepared")
        self.assertIsNone(review["visits"][0]["exited_at"])
        self.assertEqual(review["visits"][0]["entered_at"], visit["exited_at"])

        approved = states["approved"]
        self.assertEqual(approved["status"], "pending")
        self.assertEqual(approved["visits"], [])
        self.assertEqual(approved["duration_s"], 0.0)

        # task 生命周期都在 screen 写入：聚合出最终态 failed，percent/message 留痕。
        screen_task = screen["tasks"][0]
        self.assertEqual(screen_task["task_id"], "t1")
        self.assertEqual(screen_task["label"], "合成：盘点")
        self.assertEqual(screen_task["percent"], 50)
        self.assertEqual(screen_task["status"], "failed")
        self.assertIsNotNone(screen_task["started_at"])
        self.assertIsNotNone(screen_task["finished_at"])
        self.assertEqual(screen_task["last_message"], "合成：验收未过")
        self.assertEqual(review["tasks"], [])

        transitions = detail["transitions"]
        self.assertEqual(len(transitions), 1)
        self.assertEqual(
            {key: transitions[0][key] for key in ("revision", "event", "from", "to", "evidence")},
            {"revision": 1, "event": "prepared", "from": "screen", "to": "review",
             "evidence": "合成：候选已备"},
        )
        self.assertIn("ts", transitions[0])

        self.assertNotIn("tokens", detail)  # tokens 在 node_states 里按节点记账
        self.assertEqual(review["tokens"], {"input": 0, "output": 0})

        events = self.ok_json("status", "flow", "run", "--history")["events"]
        self.assertEqual(detail["as_of_event_id"], events[-1]["id"])

    def test_elapsed_s_stops_at_final_transition(self):
        """停止运行的 elapsed_s 取最后一次 transition 减 created_at，不随时间增长。"""
        self.start_flow()
        self.advance_flow("run", 0, "prepared")
        self.advance_flow("run", 1, "accepted")
        import time
        first = self.ok_json("status", "flow", "run")["runtime"]
        time.sleep(1.1)
        second = self.ok_json("status", "flow", "run")["runtime"]
        self.assertEqual(first["status"], "finished")
        self.assertAlmostEqual(first["elapsed_s"], second["elapsed_s"], places=5)
        expected = first["transitions"][-1]["ts"] - first["created_at"]
        self.assertAlmostEqual(first["elapsed_s"], expected, places=5)


if __name__ == "__main__":
    unittest.main()
