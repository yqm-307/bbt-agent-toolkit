"""只存元数据：库里任何列都不含 child_goal 全文、child_summary、
tool_call_history、工具参数与输出的特征字符串；hook 事件 data 的键集合
不出允许投影。"""

import json
from pathlib import Path

from harness import PluginCase

# 每个特征串只出现在 hook 输入的某个被忽略字段里；任何一个入库即违界。
SECRETS = (
    "SECRET-TERMINAL-COMMAND",   # terminal 命令参数（命令本身只用于匹配正则）
    "SECRET-TERMINAL-STDOUT",    # terminal 结果
    "SECRET-CHILD-GOAL",         # child_goal 全文（标记之外的部分）
    "SECRET-GOAL-TAIL",
    "SECRET-CHILD-SUMMARY",      # child_summary（不存）
    "SECRET-HISTORY-PATH",       # tool_call_history（不存）
    "SECRET-HISTORY-RESULT",
    "SECRET-ARGS-PATH",          # 工具参数（不存）
    "SECRET-ARGS-BODY",
    "SECRET-RESULT-BODY",        # 工具输出（不存）
    "SECRET-ERROR-MESSAGE",      # error_message（R4：只存 error_type）
    "SECRET-API-RESPONSE",       # 模型回复（不存）
)

ALLOWED_DATA_KEYS = {
    "session.bound": {"role", "via"},
    "subagent.started": {"child_session_id", "parent_session_id"},
    "subagent.dispatched": {"delegation_id", "subagent_ids", "mode"},
    "subagent.stopped": {"child_session_id", "status", "duration_ms"},
    "tool.finished": {"tool", "ok", "duration_ms", "error"},
    "llm.call": {"model", "duration_ms", "input_tokens", "output_tokens"},
    "session.ended": set(),
}


class MetadataBoundaryTest(PluginCase):

    def test_database_stores_no_payload_secrets(self):
        self.start_run(run_id="m1", session="s-own")
        self.hook("post_tool_call", session_id="s-term", tool_name="terminal", status="ok",
                  args={"command": "control.py start flow m1 --evidence SECRET-TERMINAL-COMMAND"},
                  result={"exit_code": 0, "stdout": "SECRET-TERMINAL-STDOUT"})
        self.hook("subagent_start", parent_session_id="s-own", child_session_id="c1",
                  child_subagent_id="sub-1",
                  child_goal="背景 SECRET-CHILD-GOAL [pipeline:flow/m1/screen] 收尾 SECRET-GOAL-TAIL")
        self.hook("subagent_stop", child_session_id="c1", child_status="ok", duration_ms=5,
                  child_summary="SECRET-CHILD-SUMMARY 摘要",
                  tool_call_history=[{"tool": "read_file", "args": {"path": "SECRET-HISTORY-PATH"},
                                      "result": "SECRET-HISTORY-RESULT"}])
        self.hook("post_tool_call", session_id="s-own", tool_name="read_file", status="ok",
                  duration_ms=3, args={"path": "SECRET-ARGS-PATH", "content": "SECRET-ARGS-BODY"},
                  result={"output": "SECRET-RESULT-BODY"})
        self.hook("post_tool_call", session_id="s-own", tool_name="web_fetch", status="error",
                  error_type="TimeoutError", error_message="SECRET-ERROR-MESSAGE 工具输出")
        self.hook("post_api_request", session_id="s-own", model="glm", api_duration=0.8,
                  usage={"input_tokens": 4, "output_tokens": 6},
                  response="SECRET-API-RESPONSE 模型回复")
        self.hook("on_session_finalize", session_id="s-own", platform="cli")
        raw = bytearray()
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db) + suffix)
            if path.exists():
                raw += path.read_bytes()
        for secret in SECRETS:
            self.assertNotIn(secret.encode("utf-8"), bytes(raw), secret)
        # 正向对照：字节扫描覆盖的是真实写入库的文件。
        self.assertIn(b"tool.finished", raw)
        self.assertIn(b"session.ended", raw)
        self.assertEqual([b["session_id"] for b in self.bindings()], ["s-term"])

    def test_hook_event_data_keys_stay_within_allowed_projection(self):
        self.start_run(run_id="m1", session="s-own")
        self.hook("subagent_start", parent_session_id="s-own", child_session_id="c1",
                  child_subagent_id="sub-1", child_goal="[pipeline:flow/m1] 协助")
        self.hook("post_tool_call", session_id="c1", tool_name="read_file",
                  status="ok", duration_ms=2)
        self.hook("post_api_request", session_id="c1", model="glm", api_duration=0.5,
                  usage={"input_tokens": 1, "output_tokens": 2})
        self.hook("subagent_stop", child_session_id="c1", child_status="ok", duration_ms=7)
        self.hook("on_session_finalize", session_id="s-own", platform="cli")
        for event in self.events():
            if event["source"] == "hook":
                data = json.loads(event["data"])
                self.assertEqual(set(data) - ALLOWED_DATA_KEYS[event["kind"]], set(),
                                 (event["kind"], data))
