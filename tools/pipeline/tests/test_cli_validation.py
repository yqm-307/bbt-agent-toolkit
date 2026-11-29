"""CLI 启动与推进的拒绝路径、冻结快照、双范围与旧字段兼容。

断言来自 DESIGN.md §3/§6/§7 与原 state.json 时代保留的契约意图：
YAML 拒绝锚点/别名/显式标签/重复键、不可达节点、无终点路径、max_steps、
scope 校验、软链拒绝、revision 不符、重复 run_id、finished/exhausted 后拒绝推进。
"""

import hashlib
import json
import subprocess
import sys
import unittest

from harness import FLOW_YAML, LOOP_YAML, PIPELINE_DIR, PYTHON, PipelineCase, single_step

DUPLICATE_EVENT_YAML = """version: 1
id: duplicate-event
initial: a
max_steps: 2
steps:
  a:
    instruction: 甲。
    events:
      go: b
      go: c
  b:
    final: true
  c:
    final: true
"""

ANCHOR_YAML = """version: 1
id: anchor
initial: a
max_steps: 1
steps:
  a:
    instruction: 甲。
    events:
      go: &target done
  done:
    final: true
"""

ALIAS_YAML = """version: 1
id: alias
initial: a
max_steps: 1
steps:
  a:
    instruction: &text 甲。
    events:
      go: done
  done:
    final: true
    instruction: *text
"""

TAG_YAML = """version: 1
id: tag
initial: a
max_steps: 1
steps:
  a:
    instruction: 甲。
    events:
      go: !!str done
  done:
    final: true
"""

UNREACHABLE_YAML = """version: 1
id: unreachable
initial: a
max_steps: 2
steps:
  a:
    instruction: 甲。
    events:
      go: done
  b:
    instruction: 乙：从 a 不可达，自身却能到达终点。
    events:
      back: done
  done:
    final: true
"""

NO_EXIT_YAML = """version: 1
id: no-exit
initial: a
max_steps: 3
steps:
  a:
    instruction: 甲。
    events:
      next: b
  b:
    instruction: 乙。
    events:
      back: a
"""

UNKNOWN_TARGET_YAML = """version: 1
id: unknown-target
initial: a
max_steps: 2
steps:
  a:
    instruction: 甲。
    events:
      go: missing
  done:
    final: true
"""


class YamlValidationTest(PipelineCase):
    def test_rejects_unsupported_yaml_forms_before_creating_run(self):
        """锚点、别名、显式标签与重复键都被拒绝，且不建运行目录。"""
        cases = [
            ("duplicate-event", DUPLICATE_EVENT_YAML, "duplicate YAML key"),
            ("anchor", ANCHOR_YAML, "YAML anchors, aliases and explicit tags are not supported"),
            ("alias", ALIAS_YAML, "YAML anchors, aliases and explicit tags are not supported"),
            ("tag", TAG_YAML, "YAML anchors, aliases and explicit tags are not supported"),
        ]
        for name, body, message in cases:
            with self.subTest(definition=name):
                path = self.write_definition(name, body)
                stderr = self.failed("validate", path)
                self.assertIn(message, stderr)
                run = self.run_dir(name, f"{name}-run")
                stderr = self.failed("start", name, f"{name}-run")
                self.assertIn(message, stderr)
                self.assertFalse(run.exists())

    def test_rejects_unreachable_no_exit_unknown_target_and_max_steps(self):
        """图结构四类缺陷都被 validate/start 拒绝，start 不建运行目录。"""
        cases = [
            ("unreachable", UNREACHABLE_YAML, "unreachable nodes: b"),
            ("no-exit", NO_EXIT_YAML, "no path to a final from: a, b"),
            ("unknown-target", UNKNOWN_TARGET_YAML, "unknown target missing"),
        ]
        for name, body, message in cases:
            with self.subTest(definition=name):
                self.write_definition(name, body)
                stderr = self.failed("start", name, f"{name}-run")
                self.assertIn(message, stderr)
                self.assertFalse(self.run_dir(name, f"{name}-run").exists())

        # max_steps 小于最短终点路径同样拒绝（flow 的最短路径是 2 步）。
        shallow = FLOW_YAML.replace("max_steps: 10", "max_steps: 1")
        self.write_definition("flow", shallow)
        stderr = self.failed("validate", self.pub / "flow" / "pipeline.yaml")
        self.assertIn("max_steps is too small to reach any final", stderr)

    def test_validate_accepts_graph_and_reports_sha256(self):
        """validate 输出图结构与摘要，供查看器对齐。"""
        path = self.write_definition("flow", FLOW_YAML)
        result = self.ok_json("validate", path)
        self.assertEqual(result["pipeline"], "flow")
        self.assertEqual(result["max_steps"], 10)
        self.assertEqual(result["initial"], "screen")
        self.assertEqual(
            result["definition_sha256"], hashlib.sha256(FLOW_YAML.encode("utf-8")).hexdigest()
        )
        self.assertEqual(
            [node["id"] for node in result["nodes"]], ["screen", "review", "approved"]
        )
        review = result["nodes"][1]
        self.assertEqual(review["events"], {"revise": "screen", "sampled": "review", "accepted": "approved"})
        final = result["nodes"][2]
        self.assertTrue(final["final"])
        self.assertEqual(final["events"], {})


class StartScopeTest(PipelineCase):
    def test_start_freezes_scope_and_echoes_it_in_status(self):
        """whole-repo 与 files 两种 scope 随运行冻结，status 原样读回。"""
        self.write_definition("flow", FLOW_YAML)

        whole = self.ok_json("start", "flow", "whole-run", "--scope", "whole-repo")
        self.assertEqual(whole["scope"], {"mode": "whole-repo", "files": []})

        files = self.ok_json(
            "start", "flow", "files-run", "--scope", "files",
            "--file", "bbt/a.cc", "--file", "bbt/a.hpp",
        )
        expected = {"mode": "files", "files": ["bbt/a.cc", "bbt/a.hpp"]}
        self.assertEqual(files["scope"], expected)
        status = self.ok_json("status", "flow", "files-run")
        self.assertEqual(status["scope"], expected)
        self.assertEqual(status["runtime"]["scope"], expected)

    def test_rejects_invalid_scope_arguments_before_creating_run(self):
        """范围模式、路径越界、重复文件与 --file 无 scope 都在建目录前拒绝。"""
        self.write_definition("flow", FLOW_YAML)
        cases = [
            (("--scope", "files"), "requires at least one --file"),
            (("--scope", "whole-repo", "--file", "bbt/a.cc"), "cannot be used"),
            (("--scope", "files", "--file", "../escape.cc"), "must be relative"),
            (("--file", "bbt/a.cc"), "requires --scope files"),
            (("--scope", "files", "--file", "bbt/a.cc", "--file", "bbt/a.cc"),
             "must not contain duplicates"),
        ]
        for index, (options, message) in enumerate(cases):
            with self.subTest(options=options):
                run = self.run_dir("flow", f"invalid-scope-{index}")
                stderr = self.failed("start", "flow", f"invalid-scope-{index}", *options)
                self.assertIn(message, stderr)
                self.assertFalse(run.exists())

    def test_duplicate_run_id_is_rejected(self):
        """重复 run_id 报错，首个运行不受影响。"""
        self.start_flow(run_id="taken")
        stderr = self.failed("start", "flow", "taken")
        self.assertIn("already exists", stderr)
        status = self.ok_json("status", "flow", "taken")
        self.assertEqual(status["status"], "running")

    def test_pri_only_definition_runs_without_pub_output(self):
        """只有 pri 定义也可启动，运行目录落在 pri/<name>/runs/<run_id>。"""
        import shutil
        shutil.rmtree(self.pub / "flow")  # 撤掉夹具的 pub 副本，只留 pri
        self.write_definition("flow", FLOW_YAML, scope="pri")
        started = self.ok_json("start", "flow", "private-run")
        run = self.run_dir("flow", "private-run")
        self.assertEqual(started["run_dir"], str(run))
        from pathlib import Path
        self.assertTrue(Path(started["run_dir"]).is_absolute())
        status = self.ok_json("status", "flow", "private-run", cwd=self.toolkit)
        self.assertEqual((status["status"], status["run_dir"]), ("running", str(run)))

    def test_ambiguous_and_misnamed_definitions_are_rejected(self):
        """pub/pri 双定义与目录名、id 不符都在建运行目录前拒绝。"""
        self.write_definition("ambiguous", single_step("ambiguous"))
        self.write_definition("ambiguous", single_step("ambiguous"), scope="pri")
        stderr = self.failed("start", "ambiguous", "dual-run")
        self.assertIn("has definitions in both pub and pri", stderr)
        self.assertFalse((self.pri / "ambiguous" / "runs").exists())

        self.write_definition("misnamed", single_step("other-name"))
        stderr = self.failed("start", "misnamed", "misnamed-run")
        self.assertIn(
            "definition id 'other-name' does not match pipeline 'misnamed'", stderr
        )
        self.assertFalse(self.run_dir("misnamed", "misnamed-run").exists())

    def test_identifier_and_symlink_boundaries_reject_writes(self):
        """非法名称与软链在写盘前被拒，不跟随也不创建布局外文件。"""
        self.write_definition("flow", FLOW_YAML)
        stderr = self.failed("start", "Bad_Name", "run-1")
        self.assertIn("invalid pipeline name", stderr)
        stderr = self.failed("start", "flow", "../escape")
        self.assertIn("invalid run id", stderr)
        self.assertEqual(list(self.pri.rglob("*")), [])

        outside = self.root / "outside"
        outside.mkdir()
        target = outside / "pipeline.yaml"
        target.write_text(FLOW_YAML.replace("id: flow", "id: symlinked"), encoding="utf-8")
        link = self.pub / "symlinked"
        link.mkdir()
        (link / "pipeline.yaml").symlink_to(target)
        stderr = self.failed("start", "symlinked", "linked-run")
        self.assertIn(
            "pipeline layout does not accept symlinks: pub/symlinked/pipeline.yaml", stderr
        )

        run_target = outside / "run-target"
        run_target.mkdir()
        (self.pri / "flow").symlink_to(run_target)
        stderr = self.failed("start", "flow", "linked-run")
        self.assertIn("pipeline layout does not accept symlinks: pri/flow", stderr)
        self.assertEqual(list(run_target.iterdir()), [])

    def test_run_never_writes_state_json(self):
        """运行目录由 start 创建，但推进全程不写 state.json（DESIGN §1）。"""
        started = self.start_flow(run_id="no-state")
        run = self.run_dir("flow", "no-state")
        self.assertTrue(run.is_dir(), started)
        self.assertEqual(sorted(path.name for path in run.iterdir()), [])
        self.advance_flow("no-state", 0, "prepared")
        self.assertFalse((run / "state.json").exists())
        self.assertEqual(sorted(path.name for path in run.iterdir()), [])

    def test_run_keeps_started_definition_snapshot(self):
        """启动后改 YAML 文件，已有运行仍按冻结快照推进，不按磁盘上的新定义。"""
        started = self.start_flow(run_id="frozen-run")
        frozen_sha = started["definition_sha256"]
        # 新定义让 revise 在 review 内自环；冻结定义里 revise 回到 screen。
        replacement = FLOW_YAML.replace("revise: screen", "revise: review")
        self.write_definition("flow", replacement)
        validated = self.ok_json("validate", self.pub / "flow" / "pipeline.yaml")
        self.assertNotEqual(validated["definition_sha256"], frozen_sha)

        status = self.ok_json("status", "flow", "frozen-run")
        self.assertEqual(status["definition_sha256"], frozen_sha)
        self.advance_flow("frozen-run", 0, "prepared")
        result = self.advance_flow("frozen-run", 1, "revise", "合成：按冻结定义退回")
        self.assertEqual(result["current"]["id"], "screen")
        self.assertEqual(result["definition_sha256"], frozen_sha)


class AdvanceControlTest(PipelineCase):
    def test_round_trip_reaches_final_then_rejects_every_write(self):
        """推进到 final 后 status 为 finished，advance 与 report 都被拒且不再产生事件。"""
        started = self.start_flow()
        self.assertEqual(started["status"], "running")
        self.assertEqual(started["revision"], 0)
        self.assertEqual(started["current"]["id"], "screen")

        result = self.advance_flow("run", 0, "prepared", "合成：候选已准备")
        self.assertEqual((result["revision"], result["current"]["id"]), (1, "review"))
        result = self.advance_flow("run", 1, "sampled", "合成：留痕自环")
        self.assertEqual((result["revision"], result["current"]["id"]), (2, "review"))
        result = self.advance_flow("run", 2, "accepted", "合成：人工批准")
        self.assertEqual((result["revision"], result["current"]["id"]), (3, "approved"))

        status = self.ok_json("status", "flow", "run", "--history")
        self.assertEqual(status["status"], "finished")
        self.assertTrue(status["current"]["final"])
        self.assertEqual(status["current"]["events"], {})
        self.assertEqual(len(status["events"]), 4)  # run.started + 3 transitions

        stderr = self.failed(
            "advance", "flow", "run", "--expect", 3, "--event", "accepted",
            "--evidence", "合成：结束后重试",
        )
        self.assertIn("run has stopped", stderr)
        stderr = self.failed("report", "flow", "run", "--kind", "note", "--message", "合成")
        self.assertIn("run has stopped", stderr)
        status = self.ok_json("status", "flow", "run", "--history")
        self.assertEqual(len(status["events"]), 4)

    def test_max_steps_exhausts_loop_then_rejects_every_write(self):
        """自环消耗预算；用满 max_steps 停在 exhausted，之后推进与上报都被拒。"""
        self.write_definition("loop-budget", LOOP_YAML)
        started = self.ok_json("start", "loop-budget", "loop-run")
        self.assertEqual((started["status"], started["current"]["id"]), ("running", "wait"))

        for revision in range(3):
            result = self.ok_json(
                "advance", "loop-budget", "loop-run", "--expect", revision,
                "--event", "stay", "--evidence", f"合成：第 {revision + 1} 次留痕",
            )
            self.assertEqual((result["revision"], result["current"]["id"]), (revision + 1, "wait"))

        status = self.ok_json("status", "loop-budget", "loop-run", "--history")
        self.assertEqual(status["status"], "exhausted")
        self.assertEqual(status["revision"], 3)
        self.assertEqual(status["current"]["id"], "wait")
        self.assertEqual(status["current"]["events"], {})
        self.assertEqual(len(status["events"]), 4)

        stderr = self.failed(
            "advance", "loop-budget", "loop-run", "--expect", 3, "--event", "done",
            "--evidence", "合成：预算用尽后重试",
        )
        self.assertIn("run has stopped", stderr)
        stderr = self.failed("report", "loop-budget", "loop-run", "--kind", "note", "--message", "合成")
        self.assertIn("run has stopped", stderr)
        status = self.ok_json("status", "loop-budget", "loop-run", "--history")
        self.assertEqual(len(status["events"]), 4)

    def test_invalid_event_and_stale_revision_write_nothing(self):
        """非法边与过期修订都拒绝，事件数与位置不变。"""
        self.start_flow()
        stderr = self.failed(
            "advance", "flow", "run", "--expect", 0, "--event", "accepted",
            "--evidence", "合成：非法事件",
        )
        self.assertIn("is not available at screen", stderr)

        stderr = self.failed(
            "advance", "flow", "run", "--expect", 1, "--event", "prepared",
            "--evidence", "合成：过期修订",
        )
        self.assertIn("revision mismatch: expected 1, found 0", stderr)

        status = self.ok_json("status", "flow", "run", "--history")
        self.assertEqual((status["current"]["id"], status["revision"]), ("screen", 0))
        self.assertEqual(status["history"], [])
        self.assertEqual(len(status["events"]), 1)  # 只有 run.started

    def test_concurrent_same_revision_accepts_exactly_one(self):
        """同一修订号的并发提交恰一个成功，其余报 revision mismatch。"""
        self.start_flow()
        attempts = 6
        processes = [
            subprocess.Popen(
                [
                    PYTHON, "-B", str(self.control),
                    "advance", "flow", "run", "--expect", "0",
                    "--event", "prepared", "--evidence", f"合成：并发提交 {index}",
                ],
                cwd=str(self.root),
                env=self.cli_env(),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for index in range(attempts)
        ]
        outputs = [process.communicate() for process in processes]
        codes = [process.returncode for process in processes]

        self.assertEqual(codes.count(0), 1, codes)
        for (stdout, stderr), code in zip(outputs, codes):
            if code == 0:
                self.assertEqual(json.loads(stdout)["revision"], 1)
            else:
                self.assertEqual(code, 1, stderr)
                self.assertIn("revision mismatch", stderr)
                self.assertEqual(stdout, "")

        status = self.ok_json("status", "flow", "run", "--history")
        self.assertEqual(status["revision"], 1)
        self.assertEqual(len(status["history"]), 1)
        transitions = [e for e in status["events"] if e["kind"] == "transition"]
        self.assertEqual(len(transitions), 1)


class StatusCompatTest(PipelineCase):
    def test_status_keeps_legacy_fields_and_adds_runtime(self):
        """旧字段全部保留且语义不变；新增 runtime detail 与 events 原始事件。"""
        self.start_flow()
        self.advance_flow("run", 0, "prepared", "合成：候选卡 DEMO-1")

        plain = self.ok_json("status", "flow", "run")
        self.assertEqual(plain["pipeline"], "flow")
        self.assertEqual(plain["max_steps"], 10)
        self.assertEqual(plain["status"], "running")
        self.assertEqual(plain["revision"], 1)
        self.assertEqual(plain["current"]["id"], "review")
        self.assertEqual(plain["run_dir"], str(self.run_dir("flow", "run")))
        self.assertEqual(
            plain["definition_sha256"], hashlib.sha256(FLOW_YAML.encode("utf-8")).hexdigest()
        )
        self.assertNotIn("history", plain)
        self.assertNotIn("events", plain)
        self.assertIn("runtime", plain)
        self.assertEqual(plain["runtime"]["current_node"], "review")

        full = self.ok_json("status", "flow", "run", "--history", "--graph")
        self.assertEqual(full["initial"], "screen")
        self.assertEqual([node["id"] for node in full["nodes"]], ["screen", "review", "approved"])
        self.assertEqual([entry["event"] for entry in full["history"]], ["prepared"])
        self.assertEqual(full["history"][0]["evidence"], "合成：候选卡 DEMO-1")
        self.assertEqual(set(full["history"][0]), {"event", "evidence", "recorded_at"})

        events = full["events"]
        self.assertEqual([event["kind"] for event in events], ["run.started", "transition"])
        transition = events[1]
        self.assertEqual(transition["source"], "cli")
        self.assertEqual(transition["node"], "screen")
        self.assertEqual(transition["revision"], 1)
        self.assertEqual(
            transition["data"],
            {"event": "prepared", "from": "screen", "to": "review", "evidence": "合成：候选卡 DEMO-1"},
        )
        started_event = events[0]
        self.assertEqual((started_event["node"], started_event["revision"]), ("screen", 0))
        self.assertEqual(started_event["data"], {})

    def test_history_recorded_at_is_iso8601_utc_roundtrip(self):
        """history 的 recorded_at 是 ISO8601，解析回 epoch 与原始事件 ts 一致。"""
        from datetime import datetime, timezone
        self.start_flow()
        self.advance_flow("run", 0, "prepared", "合成：时间校验")
        status = self.ok_json("status", "flow", "run", "--history")
        recorded = status["history"][0]["recorded_at"]
        parsed = datetime.fromisoformat(recorded)
        self.assertIsNotNone(parsed.tzinfo, recorded)
        raw = [e for e in status["events"] if e["kind"] == "transition"][0]
        # 与旧格式一致，recorded_at 只保留到秒：解析值与原始 ts 的整数秒一致。
        self.assertEqual(parsed.timestamp(), float(int(raw["ts"])))
        self.assertEqual(parsed.utcoffset(), timezone.utc.utcoffset(None))

    def test_status_of_unknown_run_fails(self):
        """不存在的运行 status 报业务错误退出 1。"""
        self.write_definition("flow", FLOW_YAML)
        stderr = self.failed("status", "flow", "missing-run")
        self.assertIn("not found", stderr)


if __name__ == "__main__":
    unittest.main()
