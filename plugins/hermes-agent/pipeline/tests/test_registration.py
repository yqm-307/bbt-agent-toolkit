"""注册面：工具 + 精确的 5 个 hook；on_session_end 与 agent_loop_stopped 不注册；
运行库缺失时不注册任何东西。"""

import os

import yaml

from harness import FakeCtx, PLUGIN_DIR, PLUGIN_INIT, PluginCase


class RegistrationTest(PluginCase):

    def test_registers_pipeline_tool_and_exact_hook_set(self):
        self.assertEqual(list(self.ctx.tools), ["pipeline"])
        declaration = self.ctx.tools["pipeline"]
        self.assertEqual(declaration["toolset"], "pipeline")
        self.assertIn("schema", declaration)
        self.assertIn("handler", declaration)
        self.assertEqual(set(self.ctx.hooks), {
            "post_tool_call", "subagent_start", "subagent_stop",
            "post_api_request", "on_session_finalize",
        })
        # DESIGN.md §9 R1/R5：on_session_end 是回合结束不注册；
        # agent_loop_stopped 无法可靠映射 session_id，不注册。
        self.assertNotIn("on_session_end", self.ctx.hooks)
        self.assertNotIn("agent_loop_stopped", self.ctx.hooks)

    def test_plugin_yaml_declares_the_registered_names(self):
        manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertEqual(sorted(manifest["provides_tools"]), ["pipeline"])
        self.assertEqual(set(manifest["provides_hooks"]), set(self.ctx.hooks))
        self.assertNotIn("on_session_end", manifest["provides_hooks"])
        self.assertNotIn("agent_loop_stopped", manifest["provides_hooks"])

    def test_missing_runtime_registers_nothing(self):
        os.environ["BBT_PIPELINE_HOME"] = str(self.root / "no-such-home")
        plugin = self.load_module(PLUGIN_INIT, "plugin-missing")
        ctx = FakeCtx()
        with self.assertLogs(level="WARNING") as logs:
            plugin.register(ctx)
        self.assertEqual(ctx.tools, {})
        self.assertEqual(ctx.hooks, {})
        self.assertTrue(any("runtime unavailable" in line for line in logs.output), logs.output)

    def test_registration_does_not_create_the_database(self):
        self.assertFalse(self.db.exists())
