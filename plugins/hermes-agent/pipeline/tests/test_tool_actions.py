"""pipeline 工具五个 action：结果形状、source=tool 落库、owner 绑定。"""

from harness import PluginCase


class ToolActionsTest(PluginCase):

    def test_start_binds_owner_and_writes_tool_source(self):
        result = self.tool("start", name="flow", run_id="r1", session="s1")
        self.assertEqual(result["pipeline"], "flow")
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["revision"], 0)
        self.assertEqual(result["current"]["id"], "screen")
        started = self.events()[0]
        self.assertEqual(started["kind"], "run.started")
        self.assertEqual(started["source"], "tool")
        self.assertEqual(started["session_id"], "s1")
        self.assertEqual([(b["session_id"], b["role"], b["run_key"]) for b in self.bindings()],
                         [("s1", "owner", "flow/r1")])

    def test_start_with_files_scope_stores_scope(self):
        result = self.tool("start", name="flow", run_id="r1", scope="files",
                           files=["a.py"], session="s1")
        self.assertEqual(result["scope"], {"mode": "files", "files": ["a.py"]})

    def test_status_and_list_do_not_bind_the_caller(self):
        self.start_run(session="s1")
        status = self.tool("status", name="flow", run_id="r1")
        self.assertIn("runtime", status)
        listed = self.tool("list")
        self.assertEqual([run["run_id"] for run in listed["runs"]], ["r1"])
        self.assertEqual([b["session_id"] for b in self.bindings()], ["s1"])

    def test_advance_binds_the_calling_session(self):
        self.start_run(session="s1")
        result = self.advance(expect=0, event="prepared", session="s2")
        self.assertEqual(result["revision"], 1)
        transition = next(e for e in self.events() if e["kind"] == "transition")
        self.assertEqual(transition["kind"], "transition")
        self.assertEqual(transition["source"], "tool")
        self.assertEqual(transition["session_id"], "s2")
        bound = {b["session_id"]: (b["role"], b["run_key"]) for b in self.bindings()}
        self.assertEqual(bound["s2"], ("owner", "flow/r1"))

    def test_report_returns_raw_event_and_binds(self):
        self.start_run(session="s1")
        raw = self.tool("report", name="flow", run_id="r1", kind="note",
                        message="备注", session="s3")
        self.assertEqual(raw["kind"], "note")
        self.assertEqual(raw["source"], "tool")
        self.assertEqual(raw["session_id"], "s3")
        self.assertEqual(raw["data"], {"message": "备注"})
        self.assertIn("s3", [b["session_id"] for b in self.bindings()])

    def test_bad_calls_return_error_objects(self):
        self.tool("nope", expect_error=True)
        self.tool("advance", name="flow", run_id="r1", expected_revision=0,
                  event="prepared", expect_error=True)  # 缺 evidence
        self.start_run(session="s1")
        self.tool("start", name="flow", run_id="r1", session="s1",
                  expect_error=True)  # 重复 run_id
