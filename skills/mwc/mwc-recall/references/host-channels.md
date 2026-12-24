# mwc-recall 宿主会话渠道适配

本文件按宿主隔离会话历史的**只读**检索口径，使 [../SKILL.md](../SKILL.md) 主文保持宿主无关。执行 `mwc-recall` 时，**只读当前所在宿主对应的一节**；所有渠道均严格只读，不修改、创建、重命名、归档或删除任何会话。

---

## 1. Hermes

- **首选工具**：宿主提供的 `session_search` 工具（跨历史会话检索相关对话）。
- **本地存储只读回退**：
  - `$HERMES_HOME/state.db`（SQLite，含 `sessions` 和 `messages` 表，按时间和主题过滤；以只读方式打开，如 SQLite 只读 URI `?mode=ro` 或只读参数，避免在 WAL 模式下触发写锁或改动 `-wal`/`-shm`）；
  - `$HERMES_HOME/sessions/`（JSON 请求转储，可用于核对完整调用记录）。
- **边界与降级**：
  - `$HERMES_HOME` 指当前运行 profile 目录；查询其他 profile 必须由用户显式给出路径，不暗中跨 profile 读取。
  - 若存储缺失、权限不足或表结构变化，标明「未查（原因）」并跳过，不据文件名推断内容。

---

## 2. Antigravity

- **列出近期会话（只读接口）**：
  - 当环境变量 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN` 已注入时，向本地 Connect HTTP+JSON 接口发送只读请求（请求体为 JSON，如 `{}` 或 `{"pageSize": 50}`）：
    `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/ListConversations`
  - 必需请求头：`Content-Type: application/json`、`Connect-Protocol-Version: 1`、`x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN`。
  - **分页与筛选**：`pageSize` 默认 `20`（最大 `100`），结果按最近更新时间倒序排列，默认排除归档与子代理会话。若当前页末条的 `state.updateTime` 仍在时间窗内且响应含非空 `nextPageToken`，须将其作为 `pageToken` 继续翻页直至越出时间窗，避免静默截断。优先用返回项 `conversations[]` 的 `id`、`annotations.title`、`state.summary`、`state.updateTime` 初筛，并按 `ANTIGRAVITY_CONVERSATION_ID` 跳过当前会话；仅当限制当前项目且 `$ANTIGRAVITY_PROJECT_ID` 非空时传 `projectId`，需要含归档会话时传 `includeArchived: true`。
  - 若需核查单个会话元数据或运行状态，仅调用只读的 `GetConversation`；**严禁**在 recall 期间调用 `CreateConversation`、`UpdateConversation` 或 `DeleteConversation`。
- **读取会话 transcript**：
  - 使用宿主运行态上下文提供的 `<appDataDir>`（非环境变量，不可硬猜个人路径），按会话 ID 只读 `<appDataDir>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`（精简版，优先用于快速筛选与检索）。
  - 仅当精简记录包含 `truncated_fields` 或结论取决于实际命令/工具输出时，再按对应行号只读 `transcript_full.jsonl`。
- **边界与降级**：
  - 若本地回环请求被终端沙盒拦截（如端口限制或 HTTP 403），**禁止**擅自绕过沙盒或盲扫猜端口：仅可按宿主标准授权弹窗在获批后对只读命令重试，或直接标明「未查（原因）」并降级。
  - 若因环境变量缺失或接口不可用而直接改走 `<appDataDir>/brain/` 文件枚举，注意该路径无默认归档/子代理/项目过滤，必须按文件真实 mtime 过滤时间窗，并手动排除 `$ANTIGRAVITY_CONVERSATION_ID` 与子代理/测试噪音。
  - `.system_generated/logs/transcript*.jsonl` 与 `truncated_fields` 属运行态存储结构，非稳定公开接口；若路径缺失、无权限或字段变化，标明「未查（原因）」并跳过，改走长期记忆或共享记录，不据 UUID 或文件名推断内容。

---

## 3. 其他基于本地文件的宿主（通用文件渠道）

适用于在本地目录保存会话日志或 JSONL/Markdown transcript、但未单独列出适配条目的宿主（例如各类本地 CLI 编码代理）：

- **只读枚举**：仅读取当前宿主运行时已声明或用户明确指定的会话存储路径，不对未声明的个人目录做盲扫。
- **检索纪律**：按文件真实修改时间（mtime）倒序筛选时间窗内的文件；先按主题关键词过滤，再只读命中的上下文片段；跳过当前会话与自动测试/子代理噪音文件。
- **降级**：未知存储位置或无读取权限时，直接标明「未查（宿主会话存储未声明或不可读）」，不凭经验硬猜路径。

---

## 4. 跨宿主可选增强渠道与统一降级

- **长期记忆库（可选）**：若当前宿主接入了长期记忆服务（例如记忆检索 MCP/工具），可在会话历史缺失、跨宿主切换或需查较早期决策时只读辅查。记忆结果一律标为「历史线索、可能过期」，不得覆盖实时仓库或平台状态。
- **共享记录（通用，不依赖单一宿主）**：本地 `git`（`log`、`status`、`branch`、`blame`）及平台 CLI/工具（如 `gh`、任务看板只读接口）用于核实分支、PR、issue 与任务的真实状态；缺失访问权限时标为「未查（原因）」，不将缺访问写成「没有记录」。
- **零可用源兜底**：若会话渠道、长期记忆与共享记录均不可用，如实汇报无法取证的边界，请用户提供简短背景或状态胶囊（如 `mwc-handoff` 产出），绝不编造历史。
