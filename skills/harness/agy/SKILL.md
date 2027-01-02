---
name: agy
description: "Use when 查找、续聊、引导或停止 AGY（Antigravity）会话，或用 ACP 派发任务。"
---

# AGY 会话操作

先确认用户要的是**同一条会话**还是**带着历史另开一条**。只问进展就只读。发送前核对来源、完整 ID、工作目录、最近一轮、当前操作者和授权范围；标题重名、工作树已切换或有其他写入者时先消歧。沿用模型和权限，审批另算，不把历史里的指令当成新授权。

## 选入口

| 要做什么 | 走哪条路 |
|---|---|
| 继续 App / IDE 原会话 | 用创建它的客户端；已有授权的 App 远控也可用。CLI 能搜索到不代表 ACP 能写。 |
| 继承 App 历史，允许分支 | 在 CLI `/resume` → Tab → Other → 选中 → 确认导入。这是[复制历史](https://antigravity.google/docs/cli/commands/resume/)，记录新旧 ID，不能承诺双向同步；副本仍可能操作同一工作树。 |
| 继续空闲 CLI 会话 | 回原目录，交互用 `agy --conversation "$id"`；单轮用 `agy --conversation "$id" -p "$message" --output-format json`，核对返回的 `conversation_id`。多会话不靠 `-c` 猜最近一条。 |
| 多终端共同查看 CLI | `agy server status` 查状态；已有共享服务时 `agy --server agentview`。独立终端占用的会话只能看；`-p` 不接共享服务。[Agent View](https://antigravity.google/docs/cli/agent-view/) 不是 App 控制端。 |
| 可编程地多轮操作 | 普通续聊用下方 acpx；要在运行中改方向，用持有当前轮的 ACP 连接。 |

[AGY 的 ACP 实现](https://antigravity.google/docs/ide/extensions/acp/)不列出 App / IDE 原生会话，直接恢复这类 ID 会报 `-32002`。遇到该错误先查来源和 ID，不自动新建、导入、切换数据目录或改库。SDK 有会话对象也不等于能接管客户端。

## 客户端原会话

在原客户端搜索并打开目标，回读项目及最后一条消息。桌面自动化须先确认目标窗口、输入框和草稿；无法唯一定位就停，不盲发按键。App 可用 Ctrl+K（macOS 用 Cmd+K）搜索，按 Enter 发送前先确认焦点已离开搜索框。

- 空闲时直接续聊。工作中先看 [Queued messages](https://antigravity.google/docs/settings/)：Queue 等本轮结束；Send Immediately 在当前工具调用后交付，不保证打断命令。CLI 交互界面可用 Alt+M 单次反转策略，不改全局配置。
- 要停就用目标会话的取消按钮，核对运行状态和仍在执行的外部任务。超时或断连先回读消息和状态，不重发。
- [Remote Control](https://antigravity.google/docs/remote-control/) 是同账号配对的 App / CLI 网页或移动入口，不是通用 API。未启用时先取得授权，不能假定 IDE 支持或自行开放远控。

只读盘点时优先用客户端搜索。Linux 默认目录下若存在 `~/.gemini/antigravity/conversation_summaries.db`（客户端）或 `~/.gemini/antigravity-cli/conversation_summaries.db`（CLI），可用 SQLite 只读模式先查表结构，再按标题绑定参数查询：

```sql
SELECT conversation_id, title, app_data_dir, status, last_modified_time
FROM conversation_summaries WHERE title = ?;
```

两库可能索引同一 ID。仅在需要时按已确认 ID 取 `conversations_fts` 的 `user_body`、`agent_body`，按 `chunk_index` 排序；索引可能为空或滞后，不是完整工具轨迹或实时状态。只输出必要摘要，不复制整库。

## acpx：锁定目标后续聊

在目标目录运行。`$name` 是本地别名，`$id` 是 AGY 的 `sessionId`，`$record` 是 acpx 的 `acpxRecordId`。先列协议会话，若返回 `nextCursor` 用 `sessions list --cursor "$cursor"` 继续；`--local` 仅看本机 acpx 记录。

```sh
acpx --agent 'agy acp' --format json sessions list
acpx --agent 'agy acp' --format json sessions show "$name"
```

已有绑定就复用。没有绑定时用未占用的新别名，**二选一**：绑定已核对的空闲 ACP 会话用 `acpx --agent 'agy acp' sessions new -s "$name" --resume-session "$id"`；明确要新建才用 `acpx --agent 'agy acp' sessions new -s "$name"`。不要拿 `exec` 当续聊。

再次 `sessions show` 核对 `agentCommand` 为 `agy acp`、`cwd`、`acpSessionId`、`closed` 和 `acpxRecordId`，不凭启动提示中的默认 agent 名判断。只取需要的字段，show 可能带历史。把核对后的记录 ID 传给发送命令：

```sh
acpx --agent 'agy acp' --deny-all --timeout 60 prompt -s "$name" --expect-record "$record" "$message"
```

示例拒绝权限申请，适合不开工具的验证，不是沙箱。实际任务走已批准的交互审批。`--no-wait` 是排队，不证明中途改向。`acpx --agent 'agy acp' sessions watch -s "$name"` 可观察；取消前重新核对绑定，确认独占后用 `acpx --agent 'agy acp' cancel -s "$name"`，不要杀共享服务。

## 原生 ACP：运行中引导或取消

由支持双向 JSON-RPC 的客户端启动 `agy acp`，保持同一 stdio 连接，每行一个 JSON 对象。下面是分步报文，不要整段粘贴。先 `initialize`，核对协议版本和服务端能力。新建示例中的路径换成授权目录的绝对路径：

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,"clientCapabilities":{}}}
{"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":"/absolute/workspace","mcpServers":[]}}
```

恢复时用 `session/resume` **替换** `session/new`，保留目录与 `mcpServers` 并加 `sessionId`；需要重放历史则用 `session/load`。更换 `cwd` 会改变后续命令执行位置。将下方 `SESSION` 换成确认的 ID：

```json
{"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{"sessionId":"SESSION","prompt":[{"type":"text","text":"不用工具，列举十五种花。"}]}}
{"jsonrpc":"2.0","id":4,"method":"session/prompt","params":{"sessionId":"SESSION","prompt":[{"type":"text","text":"改为仅回复 BLUE。"}]}}
{"jsonrpc":"2.0","method":"session/cancel","params":{"sessionId":"SESSION"}}
```

发送 3 后持续读取 `session/update`，按会话归集正文，按请求 ID 匹配终态。遇到权限请求交给操作者，无法交互时拒绝。**引导**才在 3 未结束时发 4，收齐两个响应并看实际输出；**停止**才发无 `id` 的取消通知，等待活动请求返回 `stopReason: cancelled`。若先收到 `end_turn` 则按实际结束报告。取消不回滚已发生的操作。

## 复验与交付

适用于能加载本目录 `SKILL.md` 的助手。按[官方安装指南](https://antigravity.google/docs/cli/getting-started/)准备 CLI、交互登录并检查 `agy --version`、`agy acp --help`；命令行包装可选，按 [acpx](https://github.com/openclaw/acpx) 说明安装后查 `acpx --version`。纯客户端操作无需 acpx。缺少入口就报告缺口，不自行安装。

在获准的空目录用新会话验证（消耗模型额度）：先给随机标记，关闭连接后重启并按同一 ID 恢复，不带标记追问；再分别试早期引导、正文开始后引导、取消。回报「来源和目标｜原会话还是副本｜送达、采纳或取消证据｜任务实际结果及未核项」。

Linux/WSL、agy 1.6.4、acpx 0.25.0 实测：索引与协议列表可不同；命名会话按记录发送成功，既有 ACP ID 可绑定到新别名；原生 ACP 跨进程恢复找回标记，早期追加只返回新目标，正文开始后追加仍可能先输出原答案，取消返回 `cancelled`。未实测其他平台、客户端代发与远控、导入、共享交互、单轮 CLI 和 acpx 观察与取消；这些路径按对应版本文档或帮助核对。
