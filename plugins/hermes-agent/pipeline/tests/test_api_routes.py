"""只读 API：四条 GET 的响应形状、400/404/503 与 {"detail"} 错误体、
不暴露非 GET 路由。"""

import fastapi
from fastapi.testclient import TestClient
import os

from harness import PLUGIN_DIR, PluginCase

SUMMARY_KEYS = {
    "run_key", "pipeline", "run_id", "status", "current_node", "revision", "max_steps",
    "progress", "created_at", "last_activity_at", "elapsed_s", "counts",
    "blocked_reason", "scope",
}
DETAIL_KEYS = SUMMARY_KEYS | {
    "definition_sha256", "initial", "nodes", "node_states", "transitions",
    "bindings", "as_of_event_id",
}
EVENT_KEYS = {"id", "ts", "source", "kind", "node", "revision",
              "session_id", "subagent_id", "task_id", "data"}


class ApiRoutesTest(PluginCase):

    def setUp(self):
        super().setUp()
        module = self.load_module(PLUGIN_DIR / "dashboard" / "plugin_api.py", "plugin-api")
        self.api = module
        app = fastapi.FastAPI()
        app.include_router(module.router)
        self.client = TestClient(app)
        self.seed_runs()

    def seed_runs(self):
        self.start_run(run_id="r1", session="s1")
        self.tool("report", name="flow", run_id="r1", kind="note", message="备注", session="s1")
        self.advance(run_id="r1", expect=0, event="prepared")
        self.start_run(name="loop-budget", run_id="done", session="s2")
        self.advance(name="loop-budget", run_id="done", expect=0, event="done")

    def test_routes_are_get_only_and_exactly_four(self):
        routes = {route.path: route.methods for route in self.api.router.routes
                  if hasattr(route, "methods")}
        self.assertEqual(routes, {
            "/runs": {"GET"},
            "/runs/{pipeline}/{run_id}": {"GET"},
            "/runs/{pipeline}/{run_id}/events": {"GET"},
            "/pipelines": {"GET"},
        })
        self.assertEqual(self.client.post("/runs").status_code, 405)
        self.assertEqual(self.client.post("/pipelines").status_code, 405)
        self.assertEqual(self.client.delete("/runs/flow/r1").status_code, 405)

    def test_runs_shape_and_filters(self):
        body = self.client.get("/runs").json()
        self.assertEqual(set(body), {"runs"})
        statuses = {run["run_id"]: run["status"] for run in body["runs"]}
        self.assertEqual(statuses, {"r1": "running", "done": "finished"})
        for run in body["runs"]:
            self.assertEqual(set(run), SUMMARY_KEYS)
        filtered = self.client.get("/runs", params={"pipeline": "flow", "status": "running"}).json()
        self.assertEqual([run["run_id"] for run in filtered["runs"]], ["r1"])
        self.assertEqual(self.client.get("/runs", params={"pipeline": "flow", "status": "finished"}).json()["runs"], [])

    def test_detail_shape(self):
        response = self.client.get("/runs/flow/r1")
        self.assertEqual(response.status_code, 200)
        detail = response.json()
        self.assertEqual(set(detail), DETAIL_KEYS)
        self.assertEqual(set(detail["nodes"][0]), {"id", "final", "instruction", "events"})
        self.assertEqual(set(detail["bindings"][0]), {"session_id", "role", "node", "bound_at"})

    def test_events_shape_and_cursor_echo(self):
        page = self.client.get("/runs/flow/r1/events").json()
        self.assertEqual(set(page), {"events", "next_after"})
        self.assertTrue(page["events"])
        for event in page["events"]:
            self.assertEqual(set(event), EVENT_KEYS)
        after = page["next_after"]
        empty = self.client.get(f"/runs/flow/r1/events?after={after}").json()
        self.assertEqual(empty, {"events": [], "next_after": after})

    def test_pipelines_shape(self):
        body = self.client.get("/pipelines").json()
        self.assertEqual(set(body), {"pipelines"})
        items = {item["name"]: item for item in body["pipelines"]}
        self.assertEqual(set(items), {"flow", "loop-budget"})
        for item in items.values():
            self.assertEqual(set(item), {"name", "scope", "runs"})
        self.assertEqual(items["flow"]["scope"], "pub")
        self.assertEqual(items["flow"]["runs"], 1)
        self.assertEqual(items["loop-budget"]["runs"], 1)

    def test_400_rejects_bad_query_integers_with_detail_body(self):
        for url in ("/runs/flow/r1/events?after=abc", "/runs/flow/r1/events?limit=0",
                    "/runs/flow/r1/events?limit=501", "/runs/flow/r1?until=abc"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 400, url)
            self.assertEqual(set(response.json()), {"detail"})
        self.assertIn("after must be an integer",
                      self.client.get("/runs/flow/r1/events?after=abc").json()["detail"])

    def test_404_unknown_run_with_detail_body(self):
        response = self.client.get("/runs/flow/missing")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(set(response.json()), {"detail"})
        self.assertIn("not found", response.json()["detail"])

    def test_503_when_storage_unavailable_with_detail_body(self):
        broken = self.root / "not-a-database"
        broken.mkdir()
        os.environ["BBT_PIPELINE_DB"] = str(broken)
        response = self.client.get("/runs")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(set(response.json()), {"detail"})
        self.assertEqual(response.json()["detail"],
                         "Pipeline storage unavailable; check database access and schema")
