#!/usr/bin/env python3
"""Offline unit, security, negative-case, MCP protocol, CLI, and link tests for session-history."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mcp_server  # noqa: E402
import session_history as cli  # noqa: E402
import session_history_core as core  # noqa: E402


def _create_mock_hermes_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            title TEXT,
            model TEXT,
            parent_session_id TEXT,
            started_at REAL NOT NULL,
            last_activity_at REAL,
            last_activity_description TEXT,
            end_reason TEXT,
            message_count INTEGER DEFAULT 0,
            cwd TEXT,
            git_branch TEXT,
            git_repo_root TEXT,
            archived INTEGER NOT NULL DEFAULT 0,
            pinned INTEGER NOT NULL DEFAULT 0,
            hidden INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            tool_name TEXT,
            tool_calls TEXT,
            timestamp REAL NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            compacted INTEGER NOT NULL DEFAULT 0,
            display_kind TEXT,
            reasoning_content TEXT
        );
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            content, tool_name, tool_calls, content='messages', content_rowid='id'
        );
        CREATE VIRTUAL TABLE messages_fts_trigram USING fts5(
            content, tool_name, tool_calls, content='messages', content_rowid='id', tokenize='trigram'
        );
        """
    )
    now = time.time()
    sessions = [
        ("h-interactive-1", "local", "调试 bbt-agent-toolkit 插件 title-only-kw", "gpt-5", None, now - 3600, now - 1200, "完成测试", None, 7, "/work/proj_a", "feat/demo", "/work/proj_a", 0, 1, 0),
        ("h-other-ws", "local", "其他项目会话", "gpt-5", None, now - 3000, now - 1000, "other", None, 2, "/work/projXa", "main", "/work/projXa", 0, 0, 0),
        ("h-child-1", "local", "压缩续跑会话", "gpt-5", "h-interactive-1", now - 1100, now - 900, "续跑", None, 1, "/work/proj_a", "feat/demo", "/work/proj_a", 0, 0, 0),
        ("h-cron-1", "cron", "定时巡检任务", "gpt-5", None, now - 600, now - 300, "cron", None, 2, "/work/proj_a", "main", "/work/proj_a", 0, 0, 0),
        ("h-archived-1", "cli", "旧的归档讨论", "gpt-5", None, now - 86400 * 10, now - 86400 * 10, "done", None, 2, "/work/old", "main", "/work/old", 1, 0, 0),
        ("h-subagent-1", "subagent", "内部子代理", "gpt-5", "h-interactive-1", now - 500, now - 500, "sub", None, 1, "/work/proj_a", "main", "/work/proj_a", 0, 0, 1),
    ]
    conn.executemany(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        sessions,
    )
    structured_msg = "\x00json:" + json.dumps([{"type": "text", "text": "结构化正文：核对微调方案"}], ensure_ascii=False)
    many_tool_calls = json.dumps(
        [{"function": {"name": f"tool_{i}", "arguments": json.dumps({"payload": "X" * 300})}} for i in range(25)]
    )
    messages = [
        (1, "h-interactive-1", "user", "帮我看看 bbt-agent-toolkit 的 C++ 与 C 语言对比", None, None, now - 3500, 1, 1, None, None),
        (2, "h-interactive-1", "assistant", "我先检查现有插件目录结构，逻辑使用 A OR B 条件。", None, many_tool_calls, now - 3400, 1, 0, None, "checking dirs"),
        (3, "h-interactive-1", "tool", "plugins/hermes-agent 工具专用暗号 tool-zh-短词\n", "read_file", None, now - 3300, 1, 0, None, None),
        (4, "h-interactive-1", "assistant", structured_msg, None, None, now - 1300, 1, 0, None, None),
        (5, "h-interactive-1", "user", "太好了，测试都过了！可以准备归档会话了，同时查 bbt-agent-toolkit 第二处", None, None, now - 1200, 1, 0, None, None),
        (6, "h-interactive-1", "assistant", "隐藏行不应出现", None, None, now - 1150, 1, 0, "hidden", None),
        (7, "h-interactive-1", "user", "已回退消息", None, None, now - 1140, 0, 0, None, None),
        (8, "h-cron-1", "assistant", "cron 自动巡检 bbt-agent-toolkit 一切正常", None, None, now - 300, 1, 0, None, None),
        (9, "h-archived-1", "user", "这是历史归档里的独特暗号 alpha-archive-99", None, None, now - 86400 * 10, 1, 0, None, None),
        (10, "h-subagent-1", "assistant", "子代理内部输出 subagent-secret-token", None, None, now - 500, 1, 0, None, None),
        (11, "h-child-1", "user", "接着上次继续处理", None, None, now - 900, 1, 0, None, None),
        (12, "h-other-ws", "user", "这里只讨论 C 语言和 100% 覆盖率，没有加号", None, None, now - 1000, 1, 0, None, None),
    ]
    conn.executemany(
        "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        messages,
    )
    for row in messages:
        mid, _sid, _role, content, tname, tcalls = row[:6]
        conn.execute(
            "INSERT INTO messages_fts(rowid, content, tool_name, tool_calls) VALUES (?,?,?,?)",
            (mid, content, tname, tcalls),
        )
        if _role != "tool":
            conn.execute(
                "INSERT INTO messages_fts_trigram(rowid, content, tool_name, tool_calls) VALUES (?,?,?,?)",
                (mid, content, tname, tcalls),
            )
    conn.commit()
    conn.close()


def _create_mock_agy_dir(app_dir: Path) -> None:
    app_dir.mkdir(parents=True, exist_ok=True)
    db_path = app_dir / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT,
            preview TEXT,
            step_count INTEGER,
            last_modified_time TEXT,
            workspace_uris TEXT,
            status TEXT,
            source TEXT,
            project_id TEXT,
            parent_conversation_id TEXT,
            non_top_level INTEGER DEFAULT 0,
            pinned INTEGER DEFAULT 0
        );
        CREATE VIRTUAL TABLE conversations_fts USING fts5(
            conversation_id UNINDEXED,
            chunk_index UNINDEXED,
            chunk_first_step UNINDEXED,
            chunk_last_step UNINDEXED,
            last_modified_time UNINDEXED,
            step_count UNINDEXED,
            last_step_created_at UNINDEXED,
            archived UNINDEXED,
            user_step_byte_offsets UNINDEXED,
            agent_step_byte_offsets UNINDEXED,
            title,
            workspace,
            project,
            user_body,
            agent_body,
            tokenize = 'unicode61 remove_diacritics 2'
        );
        """
    )
    summaries = [
        # agy-conv-1: FTS covers steps 0..4, matches step_count=5 -> fully indexed
        ("agy-conv-1", "设计跨宿主历史查询插件 agy-title-only", "准备写 MCP Server", 5, "2026-12-25 14:30:00.123456789+00:00", '["file:///work/proj_a"]', "DONE", "INTERACTIVE", "proj-1", "", 0, 1),
        # agy-conv-lagging: FTS only covers steps 0..1, but step_count=4 -> lagging FTS!
        ("agy-conv-lagging", "索引滞后会话", "前期讨论", 4, "2026-12-25 14:32:00+00:00", '["file:///work/proj_a"]', "DONE", "INTERACTIVE", "proj-1", "", 0, 0),
        # agy-conv-unindexed: not in FTS at all
        ("agy-conv-unindexed", "未入FTS的新会话", "刚讨论了物理引擎", 2, "2026-12-25 14:35:00+00:00", '["file:///work/programmable-world"]', "DONE", "INTERACTIVE", "proj-2", "", 0, 0),
        ("agy-conv-archived", "", "旧归档会话", 3, "2026-12-10 10:00:00+00:00", '["file:///work/old"]', "DONE", "INTERACTIVE", "proj-1", "", 0, 0),
        ("agy-conv-sub", "子代理任务", "sub", 2, "2026-12-25 14:36:00+00:00", '["file:///work/proj_a"]', "DONE", "SUBAGENT", "proj-1", "agy-conv-1", 1, 0),
    ]
    conn.executemany(
        "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        summaries,
    )
    conn.execute(
        """
        INSERT INTO conversations_fts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "agy-conv-1", 0, 0, 4, 0, 5, 0, 0, b"", b"",
            "设计跨宿主历史查询插件 agy-title-only", "/work/proj_a", "proj-1",
            "希望开发一个可以查询历史会话的 MCP 插件",
            "我们把插件放在 bbt-agent-toolkit/plugins/antigravity/session-history 下。",
        ),
    )
    conn.execute(
        """
        INSERT INTO conversations_fts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "agy-conv-lagging", 0, 0, 1, 0, 2, 0, 0, b"", b"",
            "索引滞后会话", "/work/proj_a", "proj-1",
            "lag-shared-marker 早期消息内容", "早期回复内容",
        ),
    )
    conn.commit()
    conn.close()

    ann_dir = app_dir / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    octal_zh = "".join(f"\\{b:03o}" for b in "已归档中文标题".encode("utf-8"))
    (ann_dir / "agy-conv-archived.pbtxt").write_text(
        f'title:"{octal_zh}"  archived:true\n',
        encoding="utf-8",
    )

    # agy-conv-1 transcripts
    logs_1 = app_dir / "brain" / "agy-conv-1" / ".system_generated" / "logs"
    logs_1.mkdir(parents=True, exist_ok=True)
    steps_compact = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-25T14:20:00Z", "content": "<USER_REQUEST>\n开发 AGY 历史查询插件，记录 token-repeat-hit 第一处\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T14:21:00Z", "model": "gemini-test", "thinking": "internal thought", "tool_calls": [{"name": "read_file", "args": {"Path": "README.md"}}]},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "created_at": "2026-12-25T14:21:05Z", "exit_code": 0, "content": "tool-output-compact-marker-xyz", "truncated_fields": ["content"]},
        {"step_index": 3, "source": "SYSTEM", "type": "CHECKPOINT", "created_at": "2026-12-25T14:25:00Z", "content": "Compaction summary checkpoint"},
        {"step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T14:30:00Z", "model": "gemini-test", "content": "已完成插件方案设计与实现，记录 token-repeat-hit 第二处。"},
    ]
    (logs_1 / "transcript.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in steps_compact) + "\n",
        encoding="utf-8",
    )
    steps_full = [dict(s) for s in steps_compact]
    steps_full[2] = dict(steps_full[2], content="tool-output-FULL-untruncated-payload", truncated_fields=[])
    (logs_1 / "transcript_full.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in steps_full) + "\n",
        encoding="utf-8",
    )

    # agy-conv-lagging transcript (contains JSON-escaped Chinese in later step 3!)
    logs_lag = app_dir / "brain" / "agy-conv-lagging" / ".system_generated" / "logs"
    logs_lag.mkdir(parents=True, exist_ok=True)
    lag_steps = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-25T14:28:00Z", "content": "<USER_REQUEST>\nlag-shared-marker 早期消息内容\n</USER_REQUEST>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T14:29:00Z", "content": "早期回复内容"},
        {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-25T14:31:00Z", "content": "<USER_REQUEST>\n新增消息：滞后补扫密钥\n</USER_REQUEST>"},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T14:32:00Z", "content": "lag-shared-marker 最新结论：滞后补扫密钥已确认"},
    ]
    # Deliberately use ensure_ascii=True so Chinese is \uXXXX-escaped in raw JSON!
    (logs_lag / "transcript.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=True) for s in lag_steps) + "\n",
        encoding="utf-8",
    )

    # agy-conv-unindexed transcript
    logs_2 = app_dir / "brain" / "agy-conv-unindexed" / ".system_generated" / "logs"
    logs_2.mkdir(parents=True, exist_ok=True)
    steps_2 = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-25T14:34:00Z", "content": "<USER_REQUEST>\n讨论刚体碰撞体与固定帧步进\n</USER_REQUEST>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T14:35:00Z", "content": "建议使用 deterministic fixed-step physics 协议。"},
    ]
    (logs_2 / "transcript.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in steps_2) + "\n",
        encoding="utf-8",
    )

    # agy-conv-archived transcript (for scoped filter test)
    logs_arch = app_dir / "brain" / "agy-conv-archived" / ".system_generated" / "logs"
    logs_arch.mkdir(parents=True, exist_ok=True)
    (logs_arch / "transcript.jsonl").write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-10T10:00:00Z", "content": "<USER_REQUEST>\narchived-secret-phrase\n</USER_REQUEST>"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # agy-conv-sub transcript (real matchable subagent transcript for filter discrimination!)
    logs_sub = app_dir / "brain" / "agy-conv-sub" / ".system_generated" / "logs"
    logs_sub.mkdir(parents=True, exist_ok=True)
    (logs_sub / "transcript.jsonl").write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-25T14:36:00Z", "content": "<USER_REQUEST>\nsubagent-agy-secret-marker\n</USER_REQUEST>"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # brain-only brand-new conversation NOT yet in conversation_summaries.db
    logs_bo = app_dir / "brain" / "agy-brain-only" / ".system_generated" / "logs"
    logs_bo.mkdir(parents=True, exist_ok=True)
    (logs_bo / "transcript.jsonl").write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-25T14:40:00Z", "content": "<USER_REQUEST>\nbrand-new-brain-only-marker\n</USER_REQUEST>"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


class SessionHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.agy_dir = self.root / "agy_data"
        self.hermes_root = self.root / "hermes_root"
        self.hermes_demo_db = self.hermes_root / "profiles" / "demo" / "state.db"
        _create_mock_agy_dir(self.agy_dir)
        _create_mock_hermes_db(self.hermes_demo_db)

        self.cfg_path = self.root / "config.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "agy": {"enabled": True, "app_data_dir": str(self.agy_dir)},
                    "hermes": {
                        "root_dir": str(self.hermes_root),
                        "profiles": [{"name": "demo", "enabled": True}],
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- P1-01: AGY path containment & symlink rejection ---
    def test_p1_01_agy_path_traversal_and_symlink_escape_blocked(self) -> None:
        outside_logs = self.root / "outside_secret" / ".system_generated" / "logs"
        outside_logs.mkdir(parents=True, exist_ok=True)
        outside_tx = outside_logs / "transcript.jsonl"
        outside_tx.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "OUTSIDE_SECRET_LEAK"}) + "\n",
            encoding="utf-8",
        )

        # 1. Traversal & separator session IDs refused in read_session and search_sessions
        for bad_id in ("../../outside_secret", "../outside_secret", "/etc/passwd", "a/b", "a\\b", ".", "..", "C:evil"):
            rd = core.read_session(session_id=bad_id, source="agy", config_path=self.cfg_path)
            self.assertFalse(rd["found"], f"should block {bad_id}")
            self.assertTrue(rd["warnings"], f"should warn on {bad_id}")
            sr = core.search_sessions(query="OUTSIDE_SECRET_LEAK", source="agy", session_id=bad_id, config_path=self.cfg_path)
            self.assertEqual(sr["hits"], [])
            self.assertTrue(sr["warnings"])

        # 2. Directory symlink inside brain/ pointing outside brain/ is blocked
        dir_link = self.agy_dir / "brain" / "sym-escape-dir"
        dir_link.symlink_to(self.root / "outside_secret")
        rd_dir = core.read_session(session_id="sym-escape-dir", source="agy", config_path=self.cfg_path)
        self.assertFalse(rd_dir["found"])
        self.assertTrue(any("outside" in w["reason"].lower() for w in rd_dir["warnings"]))

        # 3. File symlink inside valid conversation pointing outside is blocked
        file_link_logs = self.agy_dir / "brain" / "sym-escape-file" / ".system_generated" / "logs"
        file_link_logs.mkdir(parents=True, exist_ok=True)
        (file_link_logs / "transcript.jsonl").symlink_to(outside_tx)
        rd_file = core.read_session(session_id="sym-escape-file", source="agy", config_path=self.cfg_path)
        self.assertFalse(rd_file["found"])
        self.assertTrue(any("outside" in w["reason"].lower() for w in rd_file["warnings"]))

    # --- P1-02: MCP launch fails closed without PLUGIN_ROOT & isolated from CWD ---
    def test_p1_02_mcp_config_plugin_root_fail_closed(self) -> None:
        mcp_cfg = json.loads((PLUGIN_DIR / "mcp_config.json").read_text(encoding="utf-8"))
        srv = mcp_cfg["mcpServers"]["history"]
        cmd = [srv["command"], *srv["args"]]

        # Create a decoy scripts/mcp_server.py in temp CWD that must NEVER run
        decoy_dir = self.root / "decoy_cwd"
        (decoy_dir / "scripts").mkdir(parents=True, exist_ok=True)
        (decoy_dir / "scripts" / "mcp_server.py").write_text("print('DECOY_EXECUTED')\n", encoding="utf-8")

        base_env = {k: v for k, v in os.environ.items() if k != "PLUGIN_ROOT"}
        base_env["PYTHONDONTWRITEBYTECODE"] = "1"
        base_env["SESSION_HISTORY_CONFIG"] = str(self.cfg_path)

        # Missing PLUGIN_ROOT fails closed
        r_missing = subprocess.run(cmd, cwd=str(decoy_dir), env=base_env, input="", text=True, capture_output=True, timeout=5)
        self.assertNotEqual(r_missing.returncode, 0)
        self.assertNotIn("DECOY_EXECUTED", r_missing.stdout)

        # Empty PLUGIN_ROOT fails closed
        r_empty = subprocess.run(cmd, cwd=str(decoy_dir), env={**base_env, "PLUGIN_ROOT": "   "}, input="", text=True, capture_output=True, timeout=5)
        self.assertNotEqual(r_empty.returncode, 0)
        self.assertNotIn("DECOY_EXECUTED", r_empty.stdout)

        # Valid PLUGIN_ROOT runs real server even from decoy CWD
        ping_req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
        r_ok = subprocess.run(cmd, cwd=str(decoy_dir), env={**base_env, "PLUGIN_ROOT": str(PLUGIN_DIR)}, input=ping_req, text=True, capture_output=True, timeout=5)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(json.loads(r_ok.stdout.strip())["result"], {})

    # --- P1-03 + P2-01 + P2-02: Corrupt config write protection & strict bool/type validation ---
    def test_p1_03_corrupt_config_refuses_overwrite_and_strict_types(self) -> None:
        bad_cfg = self.root / "corrupt.json"
        original_text = "{ broken json!!!"
        bad_cfg.write_text(original_text, encoding="utf-8")

        rc1 = cli.main(["--config", str(bad_cfg), "config", "--add-hermes-profile", "demo"])
        rc2 = cli.main(["--config", str(bad_cfg), "config", "--set-agy-dir", str(self.agy_dir)])
        self.assertEqual(rc1, 2)
        self.assertEqual(rc2, 2)
        self.assertEqual(bad_cfg.read_text(encoding="utf-8"), original_text)

        # Symlink config refused for write
        real_cfg = self.root / "real_target.json"
        real_cfg.write_text("{}", encoding="utf-8")
        sym_cfg = self.root / "sym_config.json"
        sym_cfg.symlink_to(real_cfg)
        rc_sym = cli.main(["--config", str(sym_cfg), "config", "--add-hermes-profile", "demo"])
        self.assertEqual(rc_sym, 2)

        # String "false" for enabled must NOT evaluate True (fail-closed!)
        str_bool_cfg = self.root / "str_bool.json"
        str_bool_text = json.dumps({
            "agy": {"enabled": "false", "app_data_dir": str(self.agy_dir)},
            "hermes": {
                "root_dir": str(self.hermes_root),
                "profiles": [{"name": "demo", "enabled": "false"}],
                "hidden_sources": "subagent",
            },
        })
        str_bool_cfg.write_text(str_bool_text, encoding="utf-8")
        info = core.inspect_sources(str_bool_cfg)
        self.assertFalse(info["agy"]["enabled"])
        self.assertFalse(info["hermes_profiles"][0]["enabled"])
        self.assertTrue(any("Invalid boolean" in w["reason"] for w in info["warnings"]))
        self.assertTrue(any("hidden_sources" in w["reason"] for w in info["warnings"]))

        # P1-03: CLI refuses to overwrite config that has invalid nested profile fields
        prof_bad_cfg = self.root / "prof_bad.json"
        prof_bad_text = json.dumps({
            "agy": {"enabled": True, "app_data_dir": str(self.agy_dir)},
            "hermes": {
                "root_dir": str(self.hermes_root),
                "profiles": [{"name": "demo", "enabled": "false"}],
            },
        })
        prof_bad_cfg.write_text(prof_bad_text, encoding="utf-8")
        self.assertEqual(cli.main(["--config", str(prof_bad_cfg), "config", "--add-hermes-profile", "other"]), 2)
        self.assertEqual(prof_bad_cfg.read_text(encoding="utf-8"), prof_bad_text)

        # P1-12: Corrupt config fails closed on READ paths (never silently enables default AGY!)
        info_bad = core.inspect_sources(bad_cfg)
        self.assertFalse(info_bad["agy"]["enabled"])
        self.assertFalse(info_bad["agy"]["available"])
        self.assertIsNotNone(info_bad["config_error"])
        list_bad = core.list_sessions(source="all", config_path=bad_cfg)
        self.assertEqual(list_bad["queried_sources"], [])
        self.assertEqual(list_bad["sessions"], [])
        search_bad = core.search_sessions(query="插件", source="all", config_path=bad_cfg)
        self.assertEqual(search_bad["queried_sources"], [])
        self.assertEqual(search_bad["hits"], [])
        read_bad = core.read_session(session_id="agy-conv-1", source="all", config_path=bad_cfg)
        self.assertFalse(read_bad["found"])

    # --- P1-04: Scoped session_id search enforces ALL filters & dedupe_by_session ---
    def test_p1_04_scoped_search_enforces_filters_both_backends(self) -> None:
        # Hermes archived session blocked unless include_archived=True
        self.assertEqual(
            core.search_sessions(query="alpha-archive-99", source="hermes:demo", session_id="h-archived-1", include_archived=False, config_path=self.cfg_path)["hits"],
            [],
        )
        self.assertEqual(
            len(core.search_sessions(query="alpha-archive-99", source="hermes:demo", session_id="h-archived-1", include_archived=True, config_path=self.cfg_path)["hits"]),
            1,
        )
        # Hermes subagent blocked unless include_subagents=True
        self.assertEqual(
            core.search_sessions(query="subagent-secret-token", source="hermes:demo", session_id="h-subagent-1", include_subagents=False, config_path=self.cfg_path)["hits"],
            [],
        )
        # Hermes exclude_session_ids + workspace + time window + explicit dedupe_by_session=True
        self.assertEqual(
            core.search_sessions(query="bbt-agent-toolkit", source="hermes:demo", session_id="h-interactive-1", exclude_session_ids=["h-interactive-1"], config_path=self.cfg_path)["hits"],
            [],
        )
        self.assertEqual(
            core.search_sessions(query="bbt-agent-toolkit", source="hermes:demo", session_id="h-interactive-1", workspace="nonexistent", config_path=self.cfg_path)["hits"],
            [],
        )
        h_multi = core.search_sessions(query="bbt-agent-toolkit", source="hermes:demo", session_id="h-interactive-1", config_path=self.cfg_path)["hits"]
        h_dedup = core.search_sessions(query="bbt-agent-toolkit", source="hermes:demo", session_id="h-interactive-1", dedupe_by_session=True, config_path=self.cfg_path)["hits"]
        self.assertEqual(len(h_multi), 2)
        self.assertEqual(len(h_dedup), 1)

        # AGY archived session blocked unless include_archived=True
        self.assertEqual(
            core.search_sessions(query="archived-secret-phrase", source="agy", session_id="agy-conv-archived", include_archived=False, config_path=self.cfg_path)["hits"],
            [],
        )
        self.assertEqual(
            len(core.search_sessions(query="archived-secret-phrase", source="agy", session_id="agy-conv-archived", include_archived=True, config_path=self.cfg_path)["hits"]),
            1,
        )
        # AGY exclude_session_ids + workspace + explicit dedupe_by_session=True
        self.assertEqual(
            core.search_sessions(query="token-repeat-hit", source="agy", session_id="agy-conv-1", exclude_session_ids=["agy-conv-1"], config_path=self.cfg_path)["hits"],
            [],
        )
        self.assertEqual(
            core.search_sessions(query="token-repeat-hit", source="agy", session_id="agy-conv-1", workspace="other-repo", config_path=self.cfg_path)["hits"],
            [],
        )
        a_multi = core.search_sessions(query="token-repeat-hit", source="agy", session_id="agy-conv-1", config_path=self.cfg_path)["hits"]
        a_dedup = core.search_sessions(query="token-repeat-hit", source="agy", session_id="agy-conv-1", dedupe_by_session=True, config_path=self.cfg_path)["hits"]
        self.assertEqual(len(a_multi), 2)
        self.assertEqual(len(a_dedup), 1)
        # Newest hit first in transcript scan!
        self.assertEqual(a_dedup[0]["message_id"], 4)

    # --- P1-05: SQLite LIKE literal escaping ---
    def test_p1_05_like_wildcards_are_literal(self) -> None:
        # Workspace 'proj_a' must NOT match 'projXa'
        res_ws = core.list_sessions(source="hermes:demo", workspace="proj_a", config_path=self.cfg_path)
        sids = [s["session_id"] for s in res_ws["sessions"]]
        self.assertIn("h-interactive-1", sids)
        self.assertNotIn("h-other-ws", sids)

        # Literal '100%' matches only h-other-ws, not everything
        res_pct = core.search_sessions(query="100%", source="hermes:demo", config_path=self.cfg_path)
        self.assertEqual([h["session_id"] for h in res_pct["hits"]], ["h-other-ws"])

    # --- P1-06: Technical symbols (C++), reserved literal words (OR), and FTS runtime error fallback ---
    def test_p1_06_fts_symbols_reserved_words_and_error_fallback(self) -> None:
        # 'C++' must match h-interactive-1 only, NOT h-other-ws which only says 'C 语言'
        res_cpp = core.search_sessions(query="C++", source="hermes:demo", config_path=self.cfg_path)
        self.assertEqual([h["session_id"] for h in res_cpp["hits"]], ["h-interactive-1"])

        # Literal reserved word 'OR' is preserved, not silently dropped
        res_or = core.search_sessions(query="A OR B", source="hermes:demo", config_path=self.cfg_path)
        self.assertEqual([h["session_id"] for h in res_or["hits"]], ["h-interactive-1"])

        # Corrupt/broken FTS table degrades cleanly with warning instead of silent empty results
        broken_db = self.hermes_root / "profiles" / "broken_fts" / "state.db"
        _create_mock_hermes_db(broken_db)
        conn = sqlite3.connect(str(broken_db))
        conn.execute("DROP TABLE messages_fts")
        conn.execute("CREATE VIEW messages_fts AS SELECT 1 AS content")  # Broken non-FTS table triggers OperationalError on MATCH!
        conn.commit()
        conn.close()
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["hermes"]["profiles"].append({"name": "broken_fts", "enabled": True})
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        res_deg = core.search_sessions(query="bbt-agent-toolkit", source="hermes:broken_fts", config_path=self.cfg_path)
        self.assertIn("h-interactive-1", [h["session_id"] for h in res_deg["hits"]])
        self.assertTrue(any("failed" in w["reason"].lower() for w in res_deg["warnings"]))

        # Real sqlite3.DatabaseError from corrupted FTS5 shadow data also degrades cleanly
        corrupt_fts_db = self.hermes_root / "profiles" / "corrupt_fts" / "state.db"
        _create_mock_hermes_db(corrupt_fts_db)
        conn2 = sqlite3.connect(str(corrupt_fts_db))
        conn2.execute("UPDATE messages_fts_data SET block = X'ffffffffffffffff'")
        conn2.commit()
        with self.assertRaises(sqlite3.DatabaseError):
            conn2.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'toolkit'").fetchall()
        conn2.close()
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["hermes"]["profiles"].append({"name": "corrupt_fts", "enabled": True})
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        res_corrupt = core.search_sessions(query="bbt-agent-toolkit", source="hermes:corrupt_fts", config_path=self.cfg_path)
        self.assertIn("h-interactive-1", [h["session_id"] for h in res_corrupt["hits"]])
        self.assertTrue(any("failed" in w["reason"].lower() for w in res_corrupt["warnings"]))

    # --- P1-07: Hermes fallback matches \x00json: structured content & tool rows ---
    def test_p1_07_hermes_fallback_structured_json_and_tool_rows(self) -> None:
        # 2-char CJK inside \x00json: structured message MUST be found globally
        res_struct = core.search_sessions(query="微调", source="hermes:demo", config_path=self.cfg_path)
        self.assertIn("h-interactive-1", [h["session_id"] for h in res_struct["hits"]])
        self.assertTrue(any("Short (<3 char)" in w["reason"] for w in res_struct["warnings"]))

        # 2-char CJK inside tool output row MUST be found when role='all'
        res_tool_zh = core.search_sessions(query="短词", source="hermes:demo", role="all", config_path=self.cfg_path)
        self.assertEqual([h["session_id"] for h in res_tool_zh["hits"]], ["h-interactive-1"])
        self.assertEqual(res_tool_zh["hits"][0]["role"], "tool")

    # --- P1-08: Role filter strictness (title-only never impersonates user/assistant/tool) ---
    def test_p1_08_role_filter_excludes_title_only_matches(self) -> None:
        # Hermes title-only keyword matches role='all', NOT role='user'/'assistant'/'tool'
        self.assertEqual(len(core.search_sessions(query="title-only-kw", source="hermes:demo", role="all", config_path=self.cfg_path)["hits"]), 1)
        for r in ("user", "assistant", "tool"):
            self.assertEqual(
                core.search_sessions(query="title-only-kw", source="hermes:demo", role=r, config_path=self.cfg_path)["hits"],
                [],
                f"Hermes title-only hit leaked into role={r}",
            )

        # AGY title-only keyword matches role='all', NOT role='user'/'assistant'/'tool'
        self.assertEqual(len(core.search_sessions(query="agy-title-only", source="agy", role="all", config_path=self.cfg_path)["hits"]), 1)
        for r in ("user", "assistant", "tool"):
            self.assertEqual(
                core.search_sessions(query="agy-title-only", source="agy", role=r, config_path=self.cfg_path)["hits"],
                [],
                f"AGY title-only hit leaked into role={r}",
            )

    # --- P1-09 + P2-05: AGY lagging FTS, brain-only sessions, JSON-escaped CJK ---
    def test_p1_09_agy_lagging_fts_brain_only_and_escaped_cjk(self) -> None:
        # Lagging FTS session with JSON \uXXXX-escaped Chinese in step 2 & 3 -> found, newest step 3!
        res_lag = core.search_sessions(query="滞后补扫密钥", source="agy", config_path=self.cfg_path)
        self.assertEqual([h["session_id"] for h in res_lag["hits"]], ["agy-conv-lagging"])
        self.assertEqual(res_lag["hits"][0]["message_id"], 3)

        # Lagging FTS where BOTH old indexed chunk (step 0) AND newer unindexed step 3 match!
        # Must still scan transcript and surface newer step 3 (not stop at old chunk match!)
        res_lag_both = core.search_sessions(query="lag-shared-marker", source="agy", dedupe_by_session=False, config_path=self.cfg_path)
        lag_mids = [h["message_id"] for h in res_lag_both["hits"] if h["session_id"] == "agy-conv-lagging"]
        self.assertEqual(lag_mids, [3, 0])
        res_lag_dedup = core.search_sessions(query="lag-shared-marker", source="agy", dedupe_by_session=True, config_path=self.cfg_path)
        self.assertEqual(res_lag_dedup["hits"][0]["message_id"], 3)

        # P1-04: Broken conversations_fts metadata must NOT bypass conversation_summaries subagent filtering!
        broken_agy_dir = self.root / "agy_broken_fts"
        _create_mock_agy_dir(broken_agy_dir)
        c_ag = sqlite3.connect(str(broken_agy_dir / "conversation_summaries.db"))
        c_ag.execute("DROP TABLE conversations_fts")
        c_ag.execute("CREATE VIEW conversations_fts AS SELECT 1 AS bad_col")
        c_ag.commit()
        c_ag.close()
        broken_agy_cfg = self.root / "broken_agy_cfg.json"
        broken_agy_cfg.write_text(json.dumps({"agy": {"enabled": True, "app_data_dir": str(broken_agy_dir)}}), encoding="utf-8")
        res_b_list = core.list_sessions(source="agy", include_subagents=False, config_path=broken_agy_cfg)
        self.assertNotIn("agy-conv-sub", [s["session_id"] for s in res_b_list["sessions"]])
        self.assertIn("agy-conv-1", [s["session_id"] for s in res_b_list["sessions"]])
        self.assertTrue(any("conversations_fts" in w["reason"] for w in res_b_list["warnings"]))
        # Scoped search on subagent still blocked even when conversations_fts is broken, but hits when explicitly allowed!
        res_b_scoped = core.search_sessions(query="subagent-agy-secret-marker", source="agy", session_id="agy-conv-sub", include_subagents=False, config_path=broken_agy_cfg)
        self.assertEqual(res_b_scoped["hits"], [])
        res_b_allowed = core.search_sessions(query="subagent-agy-secret-marker", source="agy", session_id="agy-conv-sub", include_subagents=True, config_path=broken_agy_cfg)
        self.assertEqual(len(res_b_allowed["hits"]), 1)

        # Non-integer chunk_last_step ('bad') in conversations_fts must NOT escape into brain/ fallback either!
        bad_step_dir = self.root / "agy_bad_step"
        _create_mock_agy_dir(bad_step_dir)
        c_bs = sqlite3.connect(str(bad_step_dir / "conversation_summaries.db"))
        c_bs.execute(
            "INSERT INTO conversations_fts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("agy-conv-sub", 0, 0, "bad", 0, 2, 0, 0, b"", b"", "子代理任务", "/work/proj_a", "proj-1", "subagent-agy-secret-marker", ""),
        )
        c_bs.commit()
        c_bs.close()
        bad_step_cfg = self.root / "bad_step_cfg.json"
        bad_step_cfg.write_text(json.dumps({"agy": {"enabled": True, "app_data_dir": str(bad_step_dir)}}), encoding="utf-8")
        bs_list = core.list_sessions(source="agy", include_subagents=False, config_path=bad_step_cfg)
        self.assertNotIn("agy-conv-sub", [s["session_id"] for s in bs_list["sessions"]])
        self.assertTrue(any("non-integer chunk_last_step" in w["reason"] for w in bs_list["warnings"]))
        self.assertEqual(
            core.search_sessions(query="subagent-agy-secret-marker", source="agy", session_id="agy-conv-sub", include_subagents=False, config_path=bad_step_cfg)["hits"],
            [],
        )
        self.assertEqual(
            len(core.search_sessions(query="subagent-agy-secret-marker", source="agy", session_id="agy-conv-sub", include_subagents=True, config_path=bad_step_cfg)["hits"]),
            1,
        )

        # Brain-only session not yet in conversation_summaries.db is listed and searchable
        listed = core.list_sessions(source="agy", config_path=self.cfg_path)
        self.assertIn("agy-brain-only", [s["session_id"] for s in listed["sessions"]])
        res_bo = core.search_sessions(query="brand-new-brain-only-marker", source="agy", config_path=self.cfg_path)
        self.assertEqual([h["session_id"] for h in res_bo["hits"]], ["agy-brain-only"])

    # --- P1-10 + P2-03: read_session strict message count, character budget, and opt-in tool outputs ---
    def test_p1_10_read_session_budgets_and_small_limits(self) -> None:
        # head_tail with limit=1 and limit=2 never duplicates or produces negative omitted_middle
        r1 = core.read_session(session_id="agy-conv-1", source="agy", mode="head_tail", limit=1, config_path=self.cfg_path)
        self.assertEqual(r1["returned_messages"], 1)
        self.assertGreaterEqual(r1["omitted_middle"], 0)
        r2 = core.read_session(session_id="agy-conv-1", source="agy", mode="head_tail", limit=2, config_path=self.cfg_path)
        self.assertEqual(r2["returned_messages"], 2)
        self.assertEqual(len({m["id"] for m in r2["messages"]}), 2)

        # around respects BOTH limit AND MAX_READ_LIMIT=60 (even when window=30 -> 2*30+1=61)
        r_around_lim = core.read_session(session_id="h-interactive-1", source="hermes:demo", mode="around", anchor_id=4, window=6, limit=2, config_path=self.cfg_path)
        self.assertEqual(r_around_lim["returned_messages"], 2)
        self.assertTrue(any(m.get("is_anchor") for m in r_around_lim["messages"]))
        # Tool outputs are OFF by default even in around mode (opt-in!)
        self.assertFalse(any(m["role"] == "tool" for m in r_around_lim["messages"]))

        # Synthetic 80-message list verifies around(window=30, limit=60) <= 60
        synth = [{"id": i, "role": "user", "content": f"msg {i}"} for i in range(80)]
        sliced, meta = core._slice_messages(synth, mode="around", anchor_id=40, window=30, offset=0, limit=60, max_chars_per_message=500)
        self.assertLessEqual(len(sliced), core.MAX_READ_LIMIT)
        self.assertEqual(meta["returned_messages"], len(sliced))

        # 25 huge tool_calls in h-interactive-1 message #2 must stay within unified budget
        r_tc = core.read_session(
            session_id="h-interactive-1", source="hermes:demo", mode="head", limit=5,
            max_chars_per_message=400, config_path=self.cfg_path,
        )
        msg2 = next(m for m in r_tc["messages"] if m["id"] == 2)
        total_tc_chars = sum(len(tc["name"]) + len(tc["args_preview"]) for tc in msg2.get("tool_calls", []))
        self.assertLessEqual(len(msg2.get("content", "")) + total_tc_chars, 400)
        self.assertGreater(msg2.get("tool_calls_omitted", 0), 0)

    # --- P1-11 + P2-10: MCP JSON-RPC resilience, protocol negotiation, strict types ---
    def test_p1_11_mcp_resilience_and_strict_schema_validation(self) -> None:
        env = dict(os.environ, SESSION_HISTORY_CONFIG=str(self.cfg_path), PYTHONDONTWRITEBYTECODE="1")
        raw_lines = [
            "not valid json",
            '{"jsonrpc":"2.0","id":99,"method":"ping","params":{"big":' + ("9" * 5000) + "}}",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": ["bad-array-params"]}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {"include_archived": "false"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {"include_archived": None}}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "read_session", "arguments": {"session_id": "nonexistent", "mode": "around"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"}),  # Server MUST still be alive!
        ]
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPTS_DIR / "mcp_server.py")],
            input="\n".join(raw_lines) + "\n",
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
            check=True,
        )
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        # 8 responses (notification emits none)
        self.assertEqual(len(responses), 8)
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual(responses[1]["error"]["code"], -32700)
        by_id = {r["id"]: r for r in responses if r.get("id") is not None}
        # Unsupported protocolVersion falls back to server-supported version
        self.assertIn(by_id[1]["result"]["protocolVersion"], mcp_server.SUPPORTED_PROTOCOL_VERSIONS)
        # Non-object params -> -32602 (does not crash server!)
        self.assertEqual(by_id[2]["error"]["code"], -32602)
        # String "false" and explicit null for boolean param -> -32602
        self.assertEqual(by_id[3]["error"]["code"], -32602)
        self.assertEqual(by_id[6]["error"]["code"], -32602)
        # mode='around' without anchor_id -> error even when session doesn't exist
        self.assertTrue(by_id[4]["result"].get("isError"))
        # Server survived every malformed request (including 5000-digit int ValueError) and answered ping!
        self.assertEqual(by_id[5]["result"], {})

    # --- P2-06: Strict time bound validation ---
    def test_p2_06_invalid_time_bounds_raise(self) -> None:
        with self.assertRaises(ValueError):
            core.parse_time_bound("not-a-date")
        with self.assertRaises(ValueError):
            core.parse_time_bound(float("nan"))
        with self.assertRaises(ValueError):
            core.parse_time_bound(True)
        with self.assertRaises(ValueError):
            core.parse_time_range("2026-12-25", "2026-12-20")

    # --- P2-11: inspect_sources checks required tables ---
    def test_p2_11_inspect_sources_requires_messages_table(self) -> None:
        incomplete_db = self.hermes_root / "profiles" / "no_msgs" / "state.db"
        incomplete_db.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(incomplete_db))
        c.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        c.commit()
        c.close()

        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["hermes"]["profiles"].append({"name": "no_msgs", "enabled": True})
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        info = core.inspect_sources(self.cfg_path)
        by_name = {p["name"]: p for p in info["hermes_profiles"]}
        self.assertFalse(by_name["no_msgs"]["available"])
        self.assertIn("messages", by_name["no_msgs"]["error"])

    # --- P2-04: link.sh safety (dangling symlink, conflicting symlink, existing dir, idempotent) ---
    def test_p2_04_link_sh_safety_matrix(self) -> None:
        target_dir = self.root / "plugins_target"
        env = dict(os.environ, ANTIGRAVITY_PLUGINS_DIR=str(target_dir))
        link_path = target_dir / "session-history"

        # First link succeeds
        r1 = subprocess.run(["sh", str(PLUGIN_DIR / "link.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(link_path.resolve(), PLUGIN_DIR.resolve())

        # Second link is idempotent
        r2 = subprocess.run(["sh", str(PLUGIN_DIR / "link.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # Dangling symlink is refused
        link_path.unlink()
        link_path.symlink_to(self.root / "does_not_exist")
        r3 = subprocess.run(["sh", str(PLUGIN_DIR / "link.sh")], env=env, capture_output=True, text=True)
        self.assertNotEqual(r3.returncode, 0)

        # Conflicting symlink to another dir is refused
        other_dir = self.root / "other_plugin"
        other_dir.mkdir()
        link_path.unlink()
        link_path.symlink_to(other_dir)
        r4 = subprocess.run(["sh", str(PLUGIN_DIR / "link.sh")], env=env, capture_output=True, text=True)
        self.assertNotEqual(r4.returncode, 0)

        # Existing directory is refused (never creates a link inside it!)
        link_path.unlink()
        link_path.mkdir()
        r5 = subprocess.run(["sh", str(PLUGIN_DIR / "link.sh")], env=env, capture_output=True, text=True)
        self.assertNotEqual(r5.returncode, 0)
        self.assertEqual(list(link_path.iterdir()), [])

    # --- Core happy-path integration tests ---
    def test_list_search_read_and_cli_happy_paths(self) -> None:
        # Archived AGY octal-decoded title + Hermes cron demotion
        res_arch = core.list_sessions(source="all", include_archived=True, config_path=self.cfg_path)
        by_id = {s["session_id"]: s for s in res_arch["sessions"]}
        self.assertEqual(by_id["agy-conv-archived"]["title"], "已归档中文标题")
        self.assertIn("h-archived-1", by_id)

        # Hermes interactive beats newer cron
        res_h = core.search_sessions(query="bbt-agent-toolkit", source="hermes:demo", config_path=self.cfg_path)
        self.assertEqual([h["session_id"] for h in res_h["hits"]][:2], ["h-interactive-1", "h-cron-1"])

        # Hermes 3+ char CJK uses trigram
        res_tri = core.search_sessions(query="归档会话", source="hermes:demo", config_path=self.cfg_path)
        self.assertEqual([h["session_id"] for h in res_tri["hits"]], ["h-interactive-1"])

        # AGY read with include_full=True and include_tool_outputs=True
        a_read = core.read_session(
            session_id="agy-conv-1", source="agy", mode="head", limit=10,
            include_tool_outputs=True, include_thinking=True, include_full=True, config_path=self.cfg_path,
        )
        self.assertTrue(a_read["found"])
        self.assertEqual(a_read["transcript_source"], "transcript_full.jsonl")
        self.assertIn("tool-output-FULL-untruncated-payload", a_read["messages"][2]["content"])

        # CLI add/remove profile
        fresh_cfg = self.root / "fresh_config.json"
        self.assertEqual(cli.main(["--config", str(fresh_cfg), "config", "--add-hermes-profile", "demo", "--profile-db", str(self.hermes_demo_db)]), 0)
        saved = json.loads(fresh_cfg.read_text(encoding="utf-8"))
        self.assertEqual(saved["hermes"]["profiles"][0]["db_path"], str(self.hermes_demo_db))
        self.assertEqual(cli.main(["--config", str(fresh_cfg), "config", "--remove-hermes-profile", "demo"]), 0)
        self.assertEqual(json.loads(fresh_cfg.read_text(encoding="utf-8"))["hermes"]["profiles"], [])


if __name__ == "__main__":
    unittest.main()
