# session-history — Antigravity 跨宿主历史会话查询插件

面向 **Antigravity** 的只读历史会话检索插件，内置零外部依赖的 Python Stdio MCP Server（server 名 `history`）、配套 Skill 与 0-token 终端 CLI，支持统一浏览、搜索和按需回读：

- **Antigravity（`agy`）**：只读读取 `<app_data_dir>/conversation_summaries.db`（摘要与 FTS 索引）、`annotations/*.pbtxt` 与 `brain/<id>/.system_generated/logs/transcript*.jsonl`，并对尚未进入 `conversation_summaries.db` 或 FTS 索引落后的近期会话进行有界 transcript 补扫。
- **Hermes Agent（`hermes:<profile>`）**：按本地白名单配置，以 SQLite 只读 URI（`?mode=ro`、`PRAGMA query_only = ON`）查询指定 profile 的 `state.db`，按需探测并利用 `messages_fts`、`messages_fts_trigram`（3+ 字符中文）及有界降级扫描。

## 适用宿主与依赖

- **适用宿主**：Antigravity 插件宿主（通过 `plugin.json`、`mcp_config.json` 与 `skills/` 加载，并由宿主注入 `PLUGIN_ROOT`；缺失或为空的 `PLUGIN_ROOT` 会直接拒绝启动，绝不回退到当前工作目录）。配套 CLI 也可在终端独立运行。
- **运行时依赖**：Python 3.10+，**仅使用标准库**（无第三方 pip 包）；若本机 SQLite 未启用 FTS5/trigram 扩展，查询自动降级为有界扫描并输出明确 `warnings`（测试夹具依赖本机 SQLite 支持 FTS5/trigram）。
- **随包资源**：`plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/session-history/SKILL.md`、`scripts/{session_history_core.py,mcp_server.py,session_history.py}`、`config.example.json`、`link.sh` 与 `tests/test_session_history.py`。
- **本地前提（按需）**：
  - 查询 AGY 历史：需要本机存在 Antigravity 数据目录（默认 `~/.gemini/antigravity`，可用 `ANTIGRAVITY_APP_DATA_DIR` 或本地 `config.json` 覆盖）。
  - 查询 Hermes 历史（可选）：需要本机存在目标 Hermes profile 的 `state.db` 并在本地 `config.json` 中显式登记；未登记任何 Hermes profile 时仅查询 AGY，不暗中扫描 `~/.hermes/profiles/`。

## 本地配置（不入库）

插件按以下优先级解析机器本地 `config.json`：

1. CLI `--config <path>`
2. 环境变量 `SESSION_HISTORY_CONFIG`
3. 环境变量 `PLUGIN_DATA` 下的 `config.json`（Antigravity 运行 MCP Server 时注入）
4. `~/.gemini/antigravity/plugin_data/session-history/config.json`（若该文件或父目录存在）
5. `~/.gemini/plugin-data/session-history/config.json`

> 独立在终端运行 CLI 且未设置 `PLUGIN_DATA` 时，若宿主把 `PLUGIN_DATA` 放在非默认目录，建议通过 `SESSION_HISTORY_CONFIG` 或 `--config` 与 MCP Server 对齐同一份配置文件。

参考模板见 [config.example.json](config.example.json)。可直接用内置 CLI 配置单个或多个 Hermes profile（若已有配置文件损坏或含非法字段，CLI 会拒绝覆盖原文件）：

```bash
# 登记一个 Hermes profile（默认解析到 ~/.hermes/profiles/<profile-name>/state.db）
python3 scripts/session_history.py config --add-hermes-profile <profile-name>

# 若 profile 位于自定义目录，或需要显式指定 state.db 路径：
python3 scripts/session_history.py config \
  --add-hermes-profile <profile-name> \
  --profile-home /path/to/hermes/profile \
  --profile-db /path/to/custom/state.db

# 查看当前配置与各数据源可用性
python3 scripts/session_history.py config
python3 scripts/session_history.py sources
```

配置示例（`hermes.profiles` 也支持简写字符串数组如 `["<profile-name>"]`）：

```json
{
  "agy": {
    "enabled": true,
    "app_data_dir": "~/.gemini/antigravity",
    "exclude_subagents_by_default": true,
    "include_archived_by_default": false
  },
  "hermes": {
    "root_dir": "~/.hermes",
    "profiles": [
      {
        "name": "<profile-name>",
        "home": "~/.hermes/profiles/<profile-name>",
        "enabled": true
      }
    ],
    "hidden_sources": ["kanban", "subagent", "tool"],
    "include_archived_by_default": false
  }
}
```

## 安装与接入

### 方式一：符号链接（适合从本地 clone 的 toolkit 跟踪更新）

```bash
sh plugins/antigravity/session-history/link.sh
```

`link.sh` 依赖 POSIX shell 与 `python3`（使用排他 `os.symlink` 创建链接，不依赖 GNU `readlink -f`），默认链接到 `~/.gemini/config/plugins/session-history`（可用 `ANTIGRAVITY_PLUGINS_DIR` 覆盖）；若目标已存在且不是指向当前源码的软链（包括已有目录、文件、悬空软链或指向他处的软链）则拒绝覆盖。脚本不修改 `~/.gemini/config/config.json`，不自动重启宿主。

### 方式二：通过 `agy plugin install` 安装副本

```bash
agy plugin install /path/to/bbt-agent-toolkit/plugins/antigravity/session-history
```

安装完成后可在 Antigravity 的 **Plugins** 页面确认 `session-history` 已启用，并在对话或终端中验证 `list_sources`。

## 使用入口

### MCP 工具（server 名 `history`，全部声明 `readOnlyHint: true`）

| 工具 | 作用 | 常用参数 |
|---|---|---|
| `list_sources` | 检查配置路径、`agy` 及已配置 `hermes:<profile>` 状态与 FTS 能力 | 无 |
| `list_sessions` | 跨源按最近活跃时间倒序浏览会话 | `source`、`since`、`until`（UTC）、`workspace`、`title_contains`、`include_archived`、`exclude_session_ids`、`limit` |
| `search_sessions` | 跨源或单会话全文/关键词检索（单会话同样遵循全部会话级过滤） | `query`、`source`、`session_id`、`since`、`workspace`、`role`、`dedupe_by_session`、`limit` |
| `read_session` | 按严格消息条数与字符预算分片读取会话（工具输出与思考块默认关闭） | `session_id`、`source`、`mode`（`head_tail`/`head`/`tail`/`range`/`around`）、`anchor_id`、`window`、`limit`、`include_tool_outputs`、`include_full` |

### 终端 CLI（0-token）

```bash
python3 scripts/session_history.py sources
python3 scripts/session_history.py list --since 7d --limit 15
python3 scripts/session_history.py search "关键词" --source all --limit 10
python3 scripts/session_history.py read <session-id> --source agy --mode head_tail
python3 scripts/session_history.py read <session-id> --source hermes:<profile> --mode around --anchor-id 42 --window 6 --include-tool-outputs
```

## 查询策略、性能与权限边界

- **应用层严格只读**：所有 SQLite 数据库均以 `file://...?mode=ro` + `PRAGMA query_only = ON` + `PRAGMA busy_timeout = 3000` 打开，业务代码不向会话库或配置目录执行写入；MCP Server 不提供任何写入工具。（注：操作系统/SQLite 打开活跃 WAL 库时可能映射现有 `-shm` 共享内存，刻意不使用 `immutable=1` 以免读到陈旧快照；使用 `python3 -B` 可避免 `__pycache__`。）
- **路径与输入边界**：AGY `session_id` 强制单路径段并经规范化校验归属 `<app_data_dir>/brain/`，拒绝路径穿越与越界软链；SQLite `LIKE` 统一转义 `\`、`%`、`_`（`ESCAPE '\'`）；`since`/`until` 仅接受有效相对时间、UTC ISO 日期/时间（精度微秒）或有限 Unix 时间戳，非法值或倒置区间直接报错而不静默失效。
- **大库性能保护与降级透明**：
  - Hermes 非 CJK 检索走 `messages_fts`（交互式优先于 `cron`，避免定时任务刷屏导致 recall blindness），含符号词（如 `C++`）在候选上做字面复核；3+ 字符中文走 `messages_fts_trigram`（提示其不含 `tool` 行）；1–2 字符短中文、符号查询或 FTS 异常时降级为最近 200 个会话的有界流式扫描（含 `\x00json:` 结构化消息与 `tool` 行）并在 `warnings` 中明示。
  - AGY 检索联合查询 `conversations_fts`、未进入或落后于 FTS 索引的近期 `transcript.jsonl`（最多 100 个，流式扫描保留最新命中）以及 `brain/` 独有新会话；指定 `role` 时仅匹配对应角色正文，标题命中不会冒充指定角色正文。
- **上下文预算保护**：所有 `read_session` 模式均保证 `returned_messages <= limit <= 60`；单条消息的 `content`、`tool_calls` 与 `thinking` 共用 `max_chars_per_message` 预算，工具输出与思考块在所有模式下默认关闭。
- **故障隔离**：单个 profile 数据库缺失、缺表、损坏或配置字段非法时只记录 `warnings`（涉及启用开关的非法类型 fail-closed），不阻断其他健康来源。

## 验证方法与当前状态

```bash
# 1. 离线单元、安全反例与 MCP 协议测试（不依赖本机真实历史数据）
python3 -B -m unittest discover -s plugins/antigravity/session-history/tests -v

# 2. Antigravity 官方插件清单与结构严格校验
agy plugin validate --strict plugins/antigravity/session-history

# 3. 仓库文档与提示词检查（在 toolkit 根目录执行）
python3 tools/prompt-health/prompt_health.py --root . --lint-skills
python3 tools/check-docs/check_docs.py --root .
```

- **已验证**：本机离线单元/安全反例/MCP 协议/CLI/`link.sh` 测试（15 项全过，0.47s，Python 3.14.4 + Python 3.10 AST 语法检查通过，覆盖路径穿越与软链逃逸、缺失 `PLUGIN_ROOT` 失败关闭、损坏配置拒写、单会话过滤矩阵、LIKE 转义、符号与 FTS 异常降级、`\x00json:` 结构化消息、角色过滤、AGY 滞后索引与 `brain/` 独有会话、切片与字符预算、MCP 异常请求存活）；`agy plugin validate --strict plugins/antigravity/session-history`（0 错误、0 告警，1 skill + 1 MCP server）；本机真实只读烟测（覆盖 AGY 对话库与 GB 级 Hermes WAL `state.db` 的 `sources`/`list`/`search`/`read` 与短中文降级，单次查询 8–972 ms）；`prompt_health.py --lint-skills` 与 `check_docs.py` 本插件 0 错误。
- **未验证范围**：macOS / Windows 原生路径与环境、Python 3.10–3.13 运行时实测、未启用 FTS5 扩展的 SQLite 编译环境、极老版本 Hermes 无 FTS 表结构下的生产级大库实测、其他非 Antigravity 宿主的 MCP 客户端兼容。
