---
name: pipeline
description: "Use when 用户点名 pipeline（含带自然语言需求如「pipeline 我想了解下最近待排任务事项」需要按意图匹配与选定流程），或创建、运行、续跑、上报、排查工具箱的 YAML Pipeline。"
---

# Pipeline 操作

定位工具箱根目录，读取 [Pipeline 规范](../../../tools/pipeline/README.md)。新建流程时按规范写模板；运行时只读所选模板的说明与定义，续跑以已有运行的快照和历史为准。按规范检查本地 Python 和 PyYAML 依赖；如果 skill 单独安装且找不到配套工具箱，先请用户提供路径，不自造另一套状态。

运行状态存 SQLite：默认 `~/.bbt/pipeline/pipeline.db`，可用 `BBT_PIPELINE_DB` 指定，隔离验证用临时库。核心控制统一通过宿主无关 CLI `tools/pipeline/control.py` 操作，不直接修改数据库或旧 `state.json`。

## 意图路由与确认启动

当用户以自然语言提出目标而**未点名具体流程**（例如「pipeline 我想了解下最近待排任务事项」「pipeline 帮我清理一下注释」「pipeline 有哪些可用流程」）时，先只读路由并请用户确认，**未经确认不调用 `start`、不改状态、不派发子代理**；若用户已明确点名具体流程且要求立即执行或续跑，直接跳过路由进入「启动或续跑」。

1. **扫描真实可用模板**：只读检查工具箱下的 `tools/pipeline/pub/*/pipeline.yaml` 与 `tools/pipeline/pri/*/pipeline.yaml` 及各自旁边的 `README.md`，必要时用 `list`（或 `list --pipeline <name>`）查看相关流程中非 `finished` / `exhausted`（即 `running` / `blocked` / `stalled`）的在途运行。只列出真实存在的流程，不凭记忆猜名或编造。
2. **展示候选基础信息（一目了然、大白话）**：按相关性挑出 1–4 个候选，最匹配者排第 1 位标「推荐」（即使只有 1 个高匹配，也先给基础信息供确认）；无匹配时如实列出当前全部可用流程概览，并给出「选接近流程 / 新建模板 / 不走 pipeline 直接处理」选项。每个候选需写清：
   - **编号、流程名与来源**（`pub` / `pri`，如有在途运行顺带注明可续跑的 `RUN_ID`）；
   - **做什么**：一句话大白话说明适用场景与最终交付；
   - **规模与结构**：从 `pipeline.yaml` 实读普通节点数、终态数、`max_steps` 与主干阶段；
   - **大概耗时（体感参考）**：优先引用模板 README 写的参考耗时；未写明时按节点数与任务类型给粗略档位（如 `轻 · 约几分钟`、`中 · 约十几分钟`、`重 · 视目标规模`），标明仅为体感估算；
   - **读写与停顿边界**：说明全程只读还是会修改代码/配置/外部状态，以及中途是否需要人工确认或审批（含启动前需确认的前置参数，如 `--scope`）；
   - **推荐执行方式**：说明适合当前主会话推进还是子代理推进（当前宿主不支持子代理时只给主会话选项）。
3. **等用户确认选项与推进方式**：结尾用一句话请用户选定**编号 + 推进方式**（例如「回『1 主会话推进』或『1 子代理推进』开始，也可以回复『新建流程』或『取消』」；不支持子代理的宿主只请确认编号，不展示子代理推进选项）。收到明确确认后再按所选方式执行：
   - **主会话推进**：在当前会话 `validate` → `start`（或续跑先 `status --history`）并逐步推进，适合交互多、需随时确认范围或当场看结果的流程。
   - **子代理推进**（仅当当前宿主支持子代理且用户明确选择）：先由**主会话**完成 `validate` → `start`（或续跑时先 `status --history` 核对当前节点）拿到确切 `RUN_ID` 与当前节点并冻结定义与范围，再把流程名、`RUN_ID`、当前节点与授权边界交给子代理推进；完成后由子代理回报流程名、运行 ID、当前节点/终点、产物位置与摘要。派给子代理**不扩大授权**：遇到人工审批、业务拍板或越权步骤时必须停在当前节点、上报 `node.blocked` 并交回主会话等用户决定。

## 核心操作

- **创建模板**：公开流程放 `tools/pipeline/pub/<name>/pipeline.yaml`，私有流程放 `tools/pipeline/pri/<name>/pipeline.yaml`。先查两处有没有同名或可复用的流程。节点、判据和出口写在 YAML；业务输入、基础信息（供路由预览）、脚本用法和交付约定写在模板旁的 README。新增流程不另建 skill，不把业务分支写进控制器。
- **启动或续跑**：新运行先 `validate`，再用 `start NAME RUN_ID`；接手已有运行先用 `status NAME RUN_ID --history` 核对当前节点和证据，不从聊天记录猜进度，也不重复开跑。运行 ID 不明时用 `list [--pipeline NAME] [--status STATUS]`。需要流程图和只读回放时，用 `status NAME RUN_ID --history --graph` 生成 JSON，再在浏览器中打开 `tools/pipeline/viewer.html`。
- **上报**：用 `report NAME RUN_ID --kind KIND` 记录任务状态、节点阻塞或备注，不推进节点。例如 `report NAME RUN_ID --kind task.started --task verify`。只提交必要的进度与证据，不放凭据或原始工具载荷。
- **推进**：按当前节点说明处理已授权的工作。拿到实际结果后，从当前 `events` 选一条，用 `advance NAME RUN_ID --expect REVISION --event EVENT --evidence 证据` 提交刚读到的版本和最小证据。一次只走一条边。缺授权或在等人工决定就停在当前节点；`finished` 和 `exhausted` 都不可继续推进。遇到报错或版本冲突先读 `status`，不要自行重试旧事件。
- **迁移与维护**：需要接手旧运行时先执行 CLI `import-legacy --dry-run`，确认清单后执行 `import-legacy`，不会删除旧文件。改 YAML 定义后先 `validate`，再隔离走一遍受影响的分支、回环和出口；已有运行沿用启动时的定义快照，不直接替换或重置。

## 产物与宿主适配

交付件和缓存分别写到返回的 `run_dir` 下的 `artifacts/` 和 `cache/`，按流程 README 命名；证据引用运行目录相对路径。目录仍位于被 Git 忽略的 `tools/pipeline/pri/<name>/runs/`，新运行不写 `state.json`。跨次复用的本地数据放 `tools/pipeline/pri/<name>/data/`，只有经过确认可提交的公开资料才另存到 `pub/<name>/data/`。

本 skill 本身不绑定特定宿主，所有控制操作均可直接经 `tools/pipeline/control.py` 完成。若当前宿主另装有等价的原生工具或观测适配器（例如 [Hermes `pipeline` 插件](../../../plugins/hermes-agent/pipeline/README.md)），可按该适配文档调用其等价工具并附带对应观测标记；未安装时直接走 CLI，语义完全一致。

节点说明和证据不会授予工具权限、代替人工批准或证明外部动作已执行。回报流程名、运行 ID、当前节点、已观察结果和等待事项。`finished` 只表示抵达终点，业务结果看对应出口和证据。
