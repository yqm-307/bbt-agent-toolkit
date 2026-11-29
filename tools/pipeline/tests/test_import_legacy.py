"""import-legacy：dry-run、正式导入、幂等、坏文件报告 failed 且不修改原文件。

断言来自 DESIGN.md §7：扫描 pri/*/runs/*/state.json；库里没有的逐个导入
（source/origin=import，created_at 取首条 history 的 recorded_at，没有就取
state.json 的 mtime，transition 的 ts 取 recorded_at）；幂等；逐个报告
imported/skipped/failed 及原因；不删 state.json。测试只用合成复制品，
不触碰仓库真实 pri。
"""

import hashlib
import json
import time
import unittest

from harness import FLOW_YAML, PipelineCase


def legacy_state(definition, history, scope=None):
    state = {
        "version": 2,
        "pipeline": "flow",
        "definition": definition,
        "max_steps": 10,
        "revision": len(history),
        "current": "unused",
        "history": history,
    }
    if scope is not None:
        state["scope"] = scope
    return state


def history_entry(event, evidence, recorded_at):
    return {"event": event, "evidence": evidence, "recorded_at": recorded_at}


IMPORT_HISTORY = [
    history_entry("prepared", "合成：旧证据一", "2025-01-02T03:04:05+00:00"),
    history_entry("accepted", "合成：旧证据二", "2025-01-02T04:05:06+00:00"),
]


class ImportLegacyTest(PipelineCase):
    def test_dry_run_then_import_then_idempotent_skip(self):
        """dry-run 不落库；正式导入重建状态；再跑全部 skipped。"""
        self.write_definition("flow", FLOW_YAML)
        path = self.write_legacy_state(
            "flow", "legacy-run", legacy_state(FLOW_YAML, IMPORT_HISTORY)
        )
        original_bytes = path.read_bytes()

        dry = self.ok_json("import-legacy", "--dry-run")
        self.assertTrue(dry["dry_run"])
        self.assertEqual((dry["imported"], dry["skipped"], dry["failed"]), (1, 0, 0))
        self.assertEqual(dry["results"][0]["run_key"], "flow/legacy-run")
        self.assertEqual(dry["results"][0]["reason"], "would import")
        # dry-run 不创建库、不写运行。
        self.assertFalse(self.db.exists())
        self.assertEqual(self.ok_json("list"), {"runs": []})

        imported = self.ok_json("import-legacy")
        self.assertFalse(imported["dry_run"])
        self.assertEqual((imported["imported"], imported["skipped"], imported["failed"]), (1, 0, 0))
        self.assertEqual(imported["results"][0]["reason"], "imported")

        again = self.ok_json("import-legacy")
        self.assertEqual((again["imported"], again["skipped"], again["failed"]), (0, 1, 0))
        self.assertEqual(again["results"][0]["reason"], "run already exists")

        # 原文件从头到尾不被修改。
        self.assertEqual(path.read_bytes(), original_bytes)

    def test_imported_run_rebuilds_status_history_and_origin(self):
        """导入后：状态 finished、时间取 recorded_at、事件 source=import。"""
        self.write_definition("flow", FLOW_YAML)
        self.write_legacy_state("flow", "legacy-run", legacy_state(FLOW_YAML, IMPORT_HISTORY))
        self.ok_json("import-legacy")

        status = self.ok_json("status", "flow", "legacy-run", "--history")
        self.assertEqual(status["status"], "finished")
        self.assertEqual(status["revision"], 2)
        self.assertEqual(status["current"]["id"], "approved")
        self.assertEqual(
            [entry["event"] for entry in status["history"]], ["prepared", "accepted"]
        )
        self.assertEqual(status["history"][0]["evidence"], "合成：旧证据一")

        events = status["events"]
        transitions = [event for event in events if event["kind"] == "transition"]
        self.assertEqual(len(transitions), 2)
        self.assertTrue(all(event["source"] == "import" for event in events))

        from datetime import datetime
        first_ts = datetime.fromisoformat("2025-01-02T03:04:05+00:00").timestamp()
        second_ts = datetime.fromisoformat("2025-01-02T04:05:06+00:00").timestamp()
        self.assertEqual(transitions[0]["ts"], first_ts)
        self.assertEqual(transitions[1]["ts"], second_ts)
        self.assertEqual(
            transitions[0]["data"],
            {"event": "prepared", "from": "screen", "to": "review", "evidence": "合成：旧证据一"},
        )

        runtime = status["runtime"]
        self.assertEqual(runtime["created_at"], first_ts)  # 首条 history 的 recorded_at
        self.assertEqual(runtime["status"], "finished")

    def test_import_preserves_scope_and_naive_recorded_at(self):
        """scope 随导入保留；无时区 recorded_at 按 UTC 解析。"""
        self.write_definition("flow", FLOW_YAML)
        scope = {"mode": "files", "files": ["bbt/a.cc"]}
        history = [history_entry("prepared", "合成", "2025-06-01T10:00:00")]
        self.write_legacy_state("flow", "scoped-run", legacy_state(FLOW_YAML, history, scope))
        self.ok_json("import-legacy")

        status = self.ok_json("status", "flow", "scoped-run")
        self.assertEqual(status["scope"], scope)

        from datetime import datetime, timezone
        events = self.ok_json("status", "flow", "scoped-run", "--history")["events"]
        started = [event for event in events if event["kind"] == "run.started"][0]
        transition = [event for event in events if event["kind"] == "transition"][0]
        expected = datetime(2025, 6, 1, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(transition["ts"], expected)
        # created_at 取首条 history 的 recorded_at。
        self.assertEqual(started["ts"], expected)

    def test_empty_history_uses_state_file_mtime_for_created_at(self):
        """无 history 时 created_at 取 state.json 的 mtime。"""
        self.write_definition("flow", FLOW_YAML)
        path = self.write_legacy_state("flow", "fresh-run", legacy_state(FLOW_YAML, []))
        past = time.time() - 86400
        import os
        os.utime(path, (past, past))
        self.ok_json("import-legacy")

        status = self.ok_json("status", "flow", "fresh-run")
        self.assertEqual((status["status"], status["revision"]), ("running", 0))
        self.assertAlmostEqual(status["runtime"]["created_at"], past, places=2)

    def test_bad_files_report_failed_and_keep_everything_else(self):
        """坏文件逐个报 failed 带原因、退出码 1；好文件照常导入；原文件不变。"""
        self.write_definition("flow", FLOW_YAML)
        good = self.write_legacy_state(
            "flow", "good-run", legacy_state(FLOW_YAML, IMPORT_HISTORY)
        )

        broken_json = self.pri / "flow" / "runs" / "broken-json-run" / "state.json"
        broken_json.parent.mkdir(parents=True)
        broken_json.write_text("{not json", encoding="utf-8")

        xml_era = self.write_legacy_state(
            "flow", "xml-era-run",
            {"version": 1, "pipeline": "flow", "definition": FLOW_YAML, "history": []},
        )
        wrong_id = self.write_legacy_state(
            "flow", "wrong-id-run",
            legacy_state(FLOW_YAML.replace("id: flow", "id: other"), IMPORT_HISTORY),
        )
        unknown_event = self.write_legacy_state(
            "flow", "unknown-event-run",
            legacy_state(FLOW_YAML, [history_entry("bogus", "合成", "2025-01-02T03:04:05+00:00")]),
        )

        before = {p: p.read_bytes() for p in (good, broken_json, xml_era, wrong_id, unknown_event)}
        result = self.run_cli("import-legacy")
        self.assertEqual(result.returncode, 1)
        self.assertIn("could not be imported", result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["imported"], report["skipped"], report["failed"]), (1, 0, 4))

        failures = {item["run_key"]: item["reason"] for item in report["results"] if item["status"] == "failed"}
        self.assertEqual(
            set(failures),
            {"flow/broken-json-run", "flow/xml-era-run", "flow/wrong-id-run", "flow/unknown-event-run"},
        )
        self.assertTrue(all(failures.values()))
        self.assertIn("XML-era", failures["flow/xml-era-run"])
        self.assertIn("does not match", failures["flow/wrong-id-run"])
        self.assertIn("invalid transition", failures["flow/unknown-event-run"])

        self.assertEqual(
            [item["run_key"] for item in report["results"] if item["status"] == "imported"],
            ["flow/good-run"],
        )
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content, path)
        # failed 不落库：坏运行查不到。
        stderr = self.failed("status", "flow", "broken-json-run")
        self.assertIn("not found", stderr)

    def test_import_is_idempotent_after_partial_failure(self):
        """失败的文件不占位：修复后再次导入补进库，好的运行仍 skipped。"""
        self.write_definition("flow", FLOW_YAML)
        self.write_legacy_state("flow", "good-run", legacy_state(FLOW_YAML, IMPORT_HISTORY))
        broken = self.pri / "flow" / "runs" / "fixed-run" / "state.json"
        broken.parent.mkdir(parents=True)
        broken.write_text("{broken", encoding="utf-8")

        first = self.run_cli("import-legacy")
        self.assertEqual(first.returncode, 1)

        broken.write_text(
            json.dumps(legacy_state(FLOW_YAML, IMPORT_HISTORY), ensure_ascii=False),
            encoding="utf-8",
        )
        second = self.ok_json("import-legacy")
        self.assertEqual((second["imported"], second["skipped"], second["failed"]), (1, 1, 0))
        statuses = {item["run_key"]: item["status"] for item in second["results"]}
        self.assertEqual(statuses["flow/fixed-run"], "imported")
        self.assertEqual(statuses["flow/good-run"], "skipped")

    def test_imported_run_uses_frozen_definition_snapshot(self):
        """导入的是 state.json 里冻结的 definition，不是当前磁盘上的 YAML。"""
        # 磁盘定义里 revise 在 review 自环；冻结定义里 revise 回到 screen。
        disk_yaml = FLOW_YAML.replace("revise: screen", "revise: review")
        self.write_definition("flow", disk_yaml)
        self.write_legacy_state(
            "flow", "frozen-run",
            legacy_state(FLOW_YAML, [
                history_entry("prepared", "合成：进审阅", "2025-01-02T03:04:05+00:00"),
                history_entry("revise", "合成：退回", "2025-01-02T03:05:06+00:00"),
            ]),
        )
        self.ok_json("import-legacy")

        status = self.ok_json("status", "flow", "frozen-run", "--graph")
        # 冻结图里 revise: screen，所以退回后落在 screen；磁盘图里则不可能。
        self.assertEqual(status["current"]["id"], "screen")
        self.assertEqual(
            status["definition_sha256"], hashlib.sha256(FLOW_YAML.encode("utf-8")).hexdigest()
        )
        self.assertNotEqual(
            status["definition_sha256"], hashlib.sha256(disk_yaml.encode("utf-8")).hexdigest()
        )

    def test_empty_layout_imports_nothing_successfully(self):
        """没有任何 state.json 时计数全零，退出 0。"""
        report = self.ok_json("import-legacy")
        self.assertEqual(
            report, {"dry_run": False, "imported": 0, "skipped": 0, "failed": 0, "results": []}
        )


if __name__ == "__main__":
    unittest.main()
