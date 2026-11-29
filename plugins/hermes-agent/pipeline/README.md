# Pipeline：Hermes 工具与只读看板 API

面向支持 Python 插件、`on_session_finalize`、`subagent_start/stop`、`post_api_request` 和 Dashboard API 的 Hermes Agent。接线按 Hermes CLI 源码标记 `2026.9.24` 的生命周期契约编写；这个标记不是最低兼容版本。`link.sh` 适用于 Linux/WSL（POSIX shell、GNU `ln` 和 `readlink`）。需要 Python 3.11+、SQLite（支持 WAL）；Dashboard API 另需宿主的 FastAPI（随支持 Dashboard 的 Hermes 安装）。PyYAML 可选：Hermes 自带的解释器通常没有它，此时 hook、看板和工具的 `status|advance|report|list` 照常工作（读库里冻结的流程图），只有工具的 `start` 返回错误，改用装有 PyYAML 的解释器执行 `tools/pipeline/control.py start`，见 [CLI 说明](../../../tools/pipeline/README.md)。可用 Hermes 实际运行的解释器执行 `python -c 'import sqlite3, yaml'` 查看 PyYAML 是否可用。

## 安装与配置

在已获授权的目标 profile 中执行以下命令；工具箱需保留原位，数据库和运行目录需对宿主可访问：

```sh
HERMES_HOME=/path/to/target/profile sh plugins/hermes-agent/pipeline/link.sh
```

脚本只建立软链（同目标已存在时不改动，其他占位拒绝覆盖），不会启用插件、修改配置或重启服务。随后通过该版本 Hermes 的插件管理启用 `pipeline`，由宿主发现并加载。核心库默认从软链的真实目标定位到 `tools/pipeline/`；非软链布置需给宿主进程传 `BBT_PIPELINE_HOME`，指向含 `pipeline_runtime.py` 和定义的目录。库加载失败时不注册工具或 hook；GET 返回 503。`hermes plugins doctor pipeline` 会把插件复制到临时目录再加载，软链定位失效，需同时传 `BBT_PIPELINE_HOME` 和一个临时 `BBT_PIPELINE_DB`，否则报 0 个工具和 hook。

`BBT_PIPELINE_DB` 默认 `~/.bbt/pipeline/pipeline.db`；CLI、工具与看板须指向同一数据库才能看到相同运行。隔离验证用临时数据库和流程定义副本，避免在真实 `pri/` 中创建运行目录。`BBT_PIPELINE_STALL_AFTER` 设定停滞阈值（秒，默认 1800）。

## 使用与边界

- 工具 `pipeline` 提供 `start|status|advance|report|list`，返回与 CLI 相同的 JSON；`advance` 用 `expected_revision` 对应 `--expect`，`report` 用 `task_id` 对应 `--task`，`start` 用 `files` 对应重复的 `--file`。`start/advance/report` 使用宿主传入的当前会话绑定 owner，查询不绑定；旧状态迁移只走 CLI `import-legacy`。
- hook 只记观测，不推进、不派发，不存命令、提示词、参数、原始输出、`error_message` 或子代理 goal/summary。子代理可在 goal 添加 `[pipeline:<name>/<run_id>/<node>]`；只有标记中的标识符用于归属。真正会话结束时记录 `session.ended`，不会在每条消息回合结束时解绑。没有注册 `agent_loop_stopped`：只有 `session_key`，不能可靠映射到会话，不记录 `turn.interrupted`。
- hook 写库遇锁最多等待约 200 ms 后放弃该次写入，仅记无载荷警告，不重试、不排队。若丢的是 `subagent.stopped`，子代理可能显示为 stale（停止未观测），绑定残留到运行停止或真正的会话 finalize。工具和 CLI 的主动写入仍使用 5000 ms。
- 看板界面是同包的 desktop 半，宿主默认不启用：在 WebApp / Desktop 的 Settings → Plugins 打开 Pipeline 后，它在右侧栏，关掉后可点状态栏右侧的 Pipeline 按钮重新打开。面板窄时单列、流程图竖排，宽到放得下时流程图横排。
- 看板沿用宿主插件 API 的鉴权。`/api/plugins/pipeline/` 下只有 `GET /runs`、`GET /runs/{pipeline}/{run_id}`、`GET /runs/{pipeline}/{run_id}/events` 和 `GET /pipelines`。运行详情包括流程定义和主动上报的证据，因此不要把敏感信息写入这些输入。

## 验证

源码目录运行 `bash -n plugins/hermes-agent/pipeline/link.sh`，再从工具箱根用临时 `BBT_PIPELINE_DB` 对两份 `tools/pipeline/pub/*/pipeline.yaml` 分别执行 `python tools/pipeline/control.py validate <定义>`。获准在测试 Hermes 安装后，以隔离库调用 `pipeline` 的 `start → report → advance → status → list`，再通过已认证的宿主调用四条 GET，核对事件来源、会话归属与分页。已做隔离注册、handler/API 直调和锁竞争检查；已在一台 WSL 上的真实 Hermes（无 PyYAML 的自带解释器）软链启用，热加载后 hook 记下了绑定会话的工具调用与模型调用，四条路由在宿主 venv 中对真实库直调通过，未认证请求被宿主拒为 401。看板在无头 Chromium 中以 SDK 桩挂载，对真实路由和临时库按 320/480/960 px 面板宽度核对过溢出、连线穿过节点、标签重叠与回放，并在 390 px 触屏视口下对临时库和真实库只读快照核对过触控目标不小于 24 px。未验证：看板在 WebApp 中的实际渲染与宿主主题取值、经宿主鉴权的端到端请求、子代理派发路径的真实生命周期、跨主机兼容性。
