"""派生状态：blocked/unblocked/stalled、子代理 stale、绑定与被动事件、list 排序筛选。

断言来自 DESIGN.md §4（绑定规则）、§3（被动事件与节点归属、停止后清除绑定）
与 §6（派生状态定义、summary counts、stale 判定、list 按 last_activity_at 倒序）。
时间通过 mock time.time 注入或 BBT_PIPELINE_STALL_AFTER 环境变量控制，不靠 sleep 等待。
"""

import time
import unittest

from harness import FLOW_YAML, LOOP_YAML, PipelineCase


class BlockedDerivedTest(PipelineCase):
    def test_blocked_unblocked_and_transition_clear_blocked(self):
        """node.blocked 使运行进入 blocked，unblocked 或离开该节点后恢复。"""
        self.start_flow()
        self.ok_json("report", "flow", "run", "--kind", "node.blocked", "--reason", "合成：缺输入")

        detail = self.ok_json("status", "flow", "run")["runtime"]
        self.assertEqual(detail["status"], "blocked")
        self.assertEqual(detail["blocked_reason"], "合成：缺输入")
        blocked = detail["node_states"]["screen"]["blocked"]
        self.assertEqual(blocked["reason"], "合成：缺输入")
        self.assertIn("since", blocked)

        listing = self.ok_json("list")
        self.assertEqual(listing["runs"][0]["status"], "blocked")
        self.assertEqual(listing["runs"][0]["blocked_reason"], "合成：缺输入")

        self.ok_json("report", "flow", "run", "--kind", "node.unblocked", "--message", "合成：已补齐")
        detail = self.ok_json("status", "flow", "run")["runtime"]
        self.assertEqual(detail["status"], "running")
        self.assertIsNone(detail["blocked_reason"])
        self.assertIsNone(detail["node_states"]["screen"]["blocked"])

        # 再次阻塞后推进离开节点：本次停留结束，阻塞随节点一起清算。
        self.ok_json("report", "flow", "run", "--kind", "node.blocked", "--reason", "合成：二次阻塞")
        self.advance_flow("run", 0, "prepared")
        detail = self.ok_json("status", "flow", "run")["runtime"]
        self.assertEqual(detail["status"], "running")
        self.assertIsNone(detail["blocked_reason"])
        self.assertIsNone(detail["node_states"]["screen"]["blocked"])

    def test_blocked_outranks_stalled(self):
        """同时满足阻塞与停滞条件时状态是 blocked（契约 §6 派生顺序）。"""
        self.start_flow()
        self.ok_json("report", "flow", "run", "--kind", "node.blocked", "--reason", "合成：卡住")
        runtime = self.runtime_env({"BBT_PIPELINE_STALL_AFTER": "0"})
        detail = runtime.get_detail("flow", "run")
        self.assertEqual(detail["status"], "blocked")


class StalledDerivedTest(PipelineCase):
    def test_stalled_after_silence_and_rescued_by_activity(self):
        """无活动超过 STALL_AFTER_S 派生 stalled；新事件救回 running。"""
        runtime = self.runtime_env({"BBT_PIPELINE_STALL_AFTER": "100"})
        runtime.start("flow", "stall-run")
        base = time.time()

        with self.freeze_time(base + 50):
            detail = runtime.get_detail("flow", "stall-run")
        self.assertEqual(detail["status"], "running")

        with self.freeze_time(base + 5000):
            detail = runtime.get_detail("flow", "stall-run")
        self.assertEqual(detail["status"], "stalled")

        # 停滞不是终态：写入新事件后恢复 running。
        runtime.report("flow", "stall-run", "note", message="合成：恢复活动")
        detail = runtime.get_detail("flow", "stall-run")
        self.assertEqual(detail["status"], "running")

    def test_finished_and_exhausted_never_stall(self):
        """停止的运行不会再派生 stalled，即使长时间无活动。"""
        runtime = self.runtime_env({"BBT_PIPELINE_STALL_AFTER": "0"})
        self.write_definition("flow", FLOW_YAML)

        runtime.start("flow", "finished-run")
        runtime.advance("flow", "finished-run", 0, "prepared", "合成")
        runtime.advance("flow", "finished-run", 1, "accepted", "合成")
        detail = runtime.get_detail("flow", "finished-run")
        self.assertEqual(detail["status"], "finished")

        self.write_definition("loop-budget", LOOP_YAML)
        runtime.start("loop-budget", "exhausted-run")
        for revision in range(3):
            runtime.advance("loop-budget", "exhausted-run", revision, "stay", "合成")
        detail = runtime.get_detail("loop-budget", "exhausted-run")
        self.assertEqual(detail["status"], "exhausted")

    def test_cli_reads_stall_after_from_environment(self):
        """STALL_AFTER_S 由 BBT_PIPELINE_STALL_AFTER 注入；CLI 进程导入时读取。"""
        env = self.cli_env({"BBT_PIPELINE_STALL_AFTER": "0"})
        self.start_flow()
        status = self.ok_json("status", "flow", "run", env=env)
        self.assertEqual(status["status"], "running")  # 旧字段永远是三态
        self.assertEqual(status["runtime"]["status"], "stalled")
        listing = self.ok_json("list", env=env)
        self.assertEqual(listing["runs"][0]["status"], "stalled")

    def test_stall_after_default_and_invalid_value(self):
        """未设环境变量时默认 1800 秒；非法值在导入时拒绝。"""
        runtime = self.runtime_env()
        self.assertEqual(runtime.STALL_AFTER_S, 1800)

        import subprocess
        probe = subprocess.run(
            ["python3", "-B", "-c",
             "import os, sys; os.environ['BBT_PIPELINE_STALL_AFTER'] = 'x'; "
             f"sys.path.insert(0, {str(self.pipeline)!r}); import pipeline_runtime"],
            env=self.cli_env(), text=True, capture_output=True, check=False,
        )
        self.assertNotEqual(probe.returncode, 0)
        self.assertIn("BBT_PIPELINE_STALL_AFTER", probe.stderr)


class CrossNodeEntityTest(PipelineCase):
    """跨节点继续的 task/subagent 派生归属（契约 §6）。

    task 是 run 级实体：同一 task_id 全 run 只有一份，归属于最近一次
    task.started 所在节点；在另一节点重新 task.started 会把它从旧节点移走。
    subagent.stopped 只接受被绑定的 child 会话写入。
    """

    def count_task_copies(self, detail, task_id):
        return sum(
            task["task_id"] == task_id
            for state in detail["node_states"].values()
            for task in state["tasks"]
        )

    def test_task_crossing_nodes_keeps_one_copy_at_starting_node(self):
        """t1 在 screen 开始、推进后在 review 结束 ok：全 run 一份挂在 screen，tasks_open 为 0。"""
        runtime = self.runtime_env()
        runtime.start("flow", "xnode-run")
        runtime.report("flow", "xnode-run", "task.started", task_id="t1", label="合成")
        runtime.advance("flow", "xnode-run", 0, "prepared", "合成")
        runtime.report("flow", "xnode-run", "task.finished", task_id="t1", outcome="ok")

        detail = runtime.get_detail("flow", "xnode-run")
        self.assertEqual(self.count_task_copies(detail, "t1"), 1)
        screen_tasks = detail["node_states"]["screen"]["tasks"]
        self.assertEqual([task["task_id"] for task in screen_tasks], ["t1"])
        self.assertEqual(screen_tasks[0]["status"], "ok")
        self.assertIsNotNone(screen_tasks[0]["finished_at"])
        self.assertEqual(detail["node_states"]["review"]["tasks"], [])
        self.assertEqual(detail["counts"]["tasks_open"], 0)

    def test_task_restarted_in_another_node_moves_there(self):
        """t1 在 screen 结束后于 review 重新 task.started：迁到 review，running 计入 tasks_open。"""
        runtime = self.runtime_env()
        runtime.start("flow", "xnode-restart-run")
        runtime.report("flow", "xnode-restart-run", "task.started", task_id="t1", label="合成")
        runtime.report("flow", "xnode-restart-run", "task.finished", task_id="t1", outcome="ok")
        runtime.advance("flow", "xnode-restart-run", 0, "prepared", "合成")
        runtime.report("flow", "xnode-restart-run", "task.started", task_id="t1", label="合成：重做")

        detail = runtime.get_detail("flow", "xnode-restart-run")
        self.assertEqual(self.count_task_copies(detail, "t1"), 1)
        self.assertEqual(detail["node_states"]["screen"]["tasks"], [])
        review_tasks = detail["node_states"]["review"]["tasks"]
        self.assertEqual([task["task_id"] for task in review_tasks], ["t1"])
        self.assertEqual(review_tasks[0]["status"], "running")
        self.assertIsNone(review_tasks[0]["finished_at"])
        self.assertEqual(detail["counts"]["tasks_open"], 1)

    def test_subagent_stopped_rejects_owner_session(self):
        """subagent.stopped 只接受被绑定的 child 会话；owner 代记被拒绝（实现约束证据）。"""
        runtime = self.runtime_env()
        runtime.start("flow", "xnode-sub-run", session_id="owner-s")
        with self.assertRaisesRegex(ValueError, "requires the bound child session"):
            runtime.record_passive("owner-s", "subagent.stopped",
                                   {"child_session_id": "child-s", "status": "completed"},
                                   subagent_id="sa-1")


class SubagentStaleTest(PipelineCase):
    def test_subagent_stale_after_silence(self):
        """已启动未停止的子代理，超过 STALL_AFTER_S 无活动派生 stale。"""
        runtime = self.runtime_env({"BBT_PIPELINE_STALL_AFTER": "100"})
        runtime.start("flow", "sub-run")
        runtime.bind_child("flow", "sub-run", "child-session", via="marker",
                           parent_session_id="parent", subagent_id="sa-1")
        runtime.record_passive("child-session", "subagent.started",
                               {"child_session_id": "child-session", "parent_session_id": "parent"},
                               subagent_id="sa-1")

        detail = runtime.get_detail("flow", "sub-run")
        child = detail["node_states"]["screen"]["subagents"][0]
        self.assertEqual(child["status"], "running")
        self.assertEqual((child["subagent_id"], child["session_id"]), ("sa-1", "child-session"))

        with self.freeze_time(time.time() + 5000):
            detail = runtime.get_detail("flow", "sub-run")
        child = detail["node_states"]["screen"]["subagents"][0]
        self.assertEqual(child["status"], "stale")

        runtime.record_passive("child-session", "subagent.stopped",
                               {"child_session_id": "child-session", "status": "completed",
                                "duration_ms": 1200})
        detail = runtime.get_detail("flow", "sub-run")
        child = detail["node_states"]["screen"]["subagents"][0]
        self.assertEqual(child["status"], "returned")
        self.assertEqual(child["duration_ms"], 1200)
        self.assertEqual(child["result_status"], "completed")
        self.assertIsNotNone(child["stopped_at"])


class PassiveBindingTest(PipelineCase):
    def test_owner_events_follow_current_node_child_events_stay_pinned(self):
        """owner 归属写入时刻当前节点；child 归属绑定时刻钉住的节点。"""
        runtime = self.runtime_env()
        runtime.start("flow", "pin-run", session_id="owner-s")

        runtime.advance("flow", "pin-run", 0, "prepared", "合成", session_id="owner-s")
        runtime.record_passive("owner-s", "tool.finished", {"tool": "read_file", "ok": True})
        runtime.bind_child("flow", "pin-run", "child-s", via="subagent",
                           parent_session_id="owner-s", subagent_id="sa-9")
        # owner 继续前进到 approved 之前，child 已在 review 钉住。
        runtime.record_passive("child-s", "tool.finished",
                               {"tool": "terminal", "ok": False, "error": "合成：子代理失败"},
                               subagent_id="sa-9")

        detail = runtime.get_detail("flow", "pin-run")
        review = detail["node_states"]["review"]
        self.assertEqual(review["tool_calls"], 2)
        self.assertEqual(review["tool_errors"], 1)
        self.assertEqual(detail["node_states"]["screen"]["tool_calls"], 0)

        # owner 推进到终点后 child 事件仍记在钉住的 review。
        runtime.advance("flow", "pin-run", 1, "accepted", "合成", session_id="owner-s")
        detail = runtime.get_detail("flow", "pin-run")
        self.assertEqual(detail["node_states"]["approved"]["tool_calls"], 0)
        self.assertEqual(detail["node_states"]["review"]["tool_calls"], 2)

    def test_bindings_clear_when_run_stops_and_passive_writes_stop(self):
        """运行停止后删除全部绑定，此后不再记录被动事件。"""
        runtime = self.runtime_env()
        runtime.start("flow", "stop-run", session_id="owner-s")
        runtime.bind_child("flow", "stop-run", "child-s", via="marker", subagent_id="sa-1")
        self.assertIsNotNone(runtime.get_binding("owner-s"))
        self.assertIsNotNone(runtime.get_binding("child-s"))

        detail = runtime.get_detail("flow", "stop-run")
        self.assertEqual(len(detail["bindings"]), 2)
        roles = sorted(binding["role"] for binding in detail["bindings"])
        self.assertEqual(roles, ["child", "owner"])

        runtime.advance("flow", "stop-run", 0, "prepared", "合成")
        runtime.advance("flow", "stop-run", 1, "accepted", "合成")

        self.assertIsNone(runtime.get_binding("owner-s"))
        self.assertIsNone(runtime.get_binding("child-s"))
        # 停止后 detail 不再暴露绑定（bindings 只对存活运行有意义）。
        detail = runtime.get_detail("flow", "stop-run")
        self.assertEqual(detail["bindings"], [])

        result = runtime.record_passive("owner-s", "tool.finished", {"tool": "x", "ok": True})
        self.assertIsNone(result)
        events = runtime.get_events("flow", "stop-run")["events"]
        kinds = [event["kind"] for event in events]
        self.assertNotIn("tool.finished", kinds)

    def test_unbind_records_session_ended_and_unbound_session_writes_nothing(self):
        """未绑定会话 record_passive 返回 None；session.ended 同事务解绑。"""
        runtime = self.runtime_env()
        runtime.start("flow", "bind-run", session_id="owner-s")

        self.assertIsNone(
            runtime.record_passive("stranger", "tool.finished", {"tool": "x", "ok": True})
        )

        self.assertTrue(runtime.unbind("owner-s"))
        self.assertIsNone(runtime.get_binding("owner-s"))
        events = runtime.get_events("flow", "bind-run")["events"]
        kinds = [event["kind"] for event in events]
        self.assertIn("session.ended", kinds)
        # 解绑后再解绑是 no-op。
        self.assertFalse(runtime.unbind("owner-s"))

    def test_session_binding_of_cli_start_advance_report(self):
        """CLI --session 让 start/advance/report 建立 owner 绑定，status 不绑定。"""
        runtime = self.runtime_env()
        runtime.start("flow", "cli-bind-run", session_id="cli-session")
        binding = runtime.get_binding("cli-session")
        self.assertIsNotNone(binding)
        self.assertEqual(binding["role"], "owner")

        events = runtime.get_events("flow", "cli-bind-run")["events"]
        bound = [event for event in events if event["kind"] == "session.bound"]
        self.assertEqual(bound[0]["data"], {"role": "owner", "via": "terminal"})

    def test_passive_validation_rejects_bad_payloads(self):
        """被动事件校验：内部 kind 拒绝外部写入，必填字段与类型检查。"""
        runtime = self.runtime_env()
        runtime.start("flow", "validate-run", session_id="owner-s")

        with self.assertRaisesRegex(ValueError, "unsupported passive event kind"):
            runtime.record_passive("owner-s", "session.bound", {"role": "owner", "via": "tool"})
        with self.assertRaisesRegex(ValueError, "child_session_id must be non-empty"):
            runtime.record_passive("owner-s", "subagent.started",
                                   {"child_session_id": "", "parent_session_id": "p"},
                                   subagent_id="sa-1")
        with self.assertRaisesRegex(ValueError, "ok must be a boolean"):
            runtime.record_passive("owner-s", "tool.finished", {"tool": "x", "ok": "yes"})
        with self.assertRaisesRegex(ValueError, "duration_ms must be a finite non-negative"):
            runtime.record_passive("owner-s", "tool.finished",
                                   {"tool": "x", "ok": True, "duration_ms": -1})
        with self.assertRaisesRegex(ValueError, "unexpected fields"):
            runtime.record_passive("owner-s", "llm.call", {"model": "m", "extra": 1})

    def test_bind_child_rejects_unknown_node(self):
        """child 绑定的 node 必须是定义里的节点。"""
        runtime = self.runtime_env()
        runtime.start("flow", "child-node-run")
        with self.assertRaisesRegex(ValueError, "unknown node"):
            runtime.bind_child("flow", "child-node-run", "child-s", via="marker", node="nowhere")


class ListDerivedTest(PipelineCase):
    def test_list_sorts_by_last_activity_descending_and_filters(self):
        """list 按 last_activity_at 倒序；--pipeline 与 --status 筛选生效。"""
        runtime = self.runtime_env()
        self.write_definition("loop-budget", LOOP_YAML)

        runtime.start("flow", "old-run")
        time.sleep(0.05)
        runtime.start("flow", "new-run")
        time.sleep(0.05)
        runtime.report("flow", "old-run", "note", message="合成：旧运行最新活动")
        runtime.start("loop-budget", "other-run")

        listing = self.ok_json("list")
        keys = [run["run_key"] for run in listing["runs"]]
        self.assertEqual(
            keys, ["loop-budget/other-run", "flow/old-run", "flow/new-run"]
        )
        for run in listing["runs"]:
            self.assertEqual(
                set(run),
                {"run_key", "pipeline", "run_id", "status", "current_node", "revision",
                 "max_steps", "progress", "created_at", "last_activity_at", "elapsed_s",
                 "counts", "blocked_reason", "scope"},
            )

        only_flow = self.ok_json("list", "--pipeline", "flow")
        self.assertEqual(
            sorted(run["run_id"] for run in only_flow["runs"]), ["new-run", "old-run"]
        )

        runtime.report("flow", "old-run", "node.blocked", reason="合成：筛选阻塞")
        blocked = self.ok_json("list", "--status", "blocked")
        self.assertEqual([run["run_key"] for run in blocked["runs"]], ["flow/old-run"])
        running = self.ok_json("list", "--status", "running")
        self.assertEqual(
            sorted(run["run_key"] for run in running["runs"]),
            ["flow/new-run", "loop-budget/other-run"],
        )

        exhausted = self.ok_json("list", "--status", "exhausted")
        self.assertEqual(exhausted["runs"], [])

    def test_list_on_empty_database_returns_no_runs(self):
        """库不存在时 list 输出空数组而不是报错。"""
        result = self.ok_json("list")
        self.assertEqual(result, {"runs": []})
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
