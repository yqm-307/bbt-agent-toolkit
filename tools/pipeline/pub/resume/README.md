# 回归任务梳理（resume）

[流程定义](pipeline.yaml) 用于在睡醒、吃完饭、出差回来或同时挂着多条线感到迷茫混乱时，以**全程只读、可审计、可续跑**的方式拉齐当前跟进的任务、需求与未完成项，并挑出 **2–5 个可立即动手** 的启动项。

运行方法、数据库与公开边界见 [Pipeline 规范](../../README.md)；按 `pipeline` skill 约定，本流程不另建独立 skill。

## 基础信息（供路由预览）

| 项目 | 说明 |
| --- | --- |
| 定位 / 适用场景 | 睡醒、饭后、出差回来或思路混乱时，整理当前待排任务/需求/未完成项，并挑出 2–5 件可立即动手的事项 |
| 规模与结构 | 5 个推进节点（`scope → collect → reconcile → triage → brief`）、3 个终态、`max_steps: 12`（支持 `rescope` 回环） |
| 体感耗时 | 轻 · 约 2–5 分钟（仅作体感参考，取决于可用数据源数量与是否需多路扇出） |
| 读写与停顿边界 | 全程只读，不改代码、不改任务板、不代拍板；交付简报后停在 `brief` 等用户选号或确认结束 |
| 推荐执行方式 | 当前主会话推进（交互最顺）；也支持只读子代理后台完成盘点与详报生成后，交回主会话向用户交付概要与选号 |
| 最终交付 | 对话内大白话极简概要（2–5 项立即可做） + 可直接点开的完整详细报告（`artifacts/report-<revision>.md`） |

## 职责边界与 `mwc-recall` 协作

- **本流程（横向分诊与启动决策）**：回答「我现在一共摊着哪些事？球在谁手里？此刻先动哪 2–5 件最值？」。只做宽而薄的全局定心与低摩擦启动选单，不深挖单条线的历史踩坑细节，也不在流程内改代码、改任务板或代用户拍板。
- **`mwc-recall`（纵向回忆与上下文核实渠道）**：`collect` 阶段凡涉及回忆近期会话、捞取未建卡口头需求、过滤噪音和扫描共享记录，**优先通过 `mwc-recall` 渠道完成**（并按 `collect` 节点覆写为多线汇总、只取精简线索、不盲扫无关目录）；用户在 `brief` 选定某一项但前情仍模糊时，也转交 `mwc-recall` 做单线深挖。仅当宿主未安装或读不到 `mwc-recall` 时退回本地只读检索并注明降级。
- **`mwc-what-happened`**：只看当前单个会话或已知单件事的进度与唯一下一步，不走本流程。

## 流程节点与流转

```text
主路径：scope --(ready)--> collect --(collected)--> reconcile --(reconciled)--> triage --(triaged)--> brief

分支与终态：
- scope     --(no-sources)--> insufficient-context
- collect   --(empty)-------> brief
- collect   --(blocked)-----> insufficient-context
- reconcile --(rescope)-----> scope
- brief     --(rescope)-----> scope
- brief     --(selected)----> handed-off
- brief     --(delivered)---> completed
```

## 产出约定

以下文件均相对于控制脚本返回的 `run_dir`（位于 Git 忽略的 `tools/pipeline/pri/resume/runs/<run-id>/`），使用 UTF-8，按需创建 `artifacts/`；不在 `pub/` 写入任何运行产物。`<revision>` 为提交对应 `advance` 事件前的修订号；经 `rescope` 回环重跑时按新修订号写入新文件，保留已被历史证据引用的旧版本。`advance` 的 `--evidence` 只写简短摘要与相对路径，不贴凭据、原始聊天原文或长日志。

| 节点 | 产出文件 | 核心字段 / 约定 |
| --- | --- | --- |
| `scope` | `artifacts/scope-<revision>.yaml` | `reference_time`（ISO 8601）、`break_kind`（`短中断` / `多日归来` / `指定天数` / `未明说`）、`window_days`、`recall_channel`（`mwc-recall` / `local-fallback` / `unavailable`）、`available_sources`、`unavailable_sources`（含原因） |
| `collect` | `artifacts/sources-<revision>.yaml` | `source_status`（各源 `ok` / `unavailable` / `failed` 及原因）、`board_items`、`recall_threads`（来自 `mwc-recall` 的精简线索：主题/停点/未结线程/来源引用）、`optional_memory_hints`（可选长期记忆辅查结果，标为历史线索）、`linked_repos`（仅任务或会话明确指向的仓/分支/PR）、`filtered_noise_count`、`fan_in_summary`（并发扇出时必填：批次总数、已返回数、失败数、重复/冲突项、未覆盖项与下一步事件） |
| `reconcile` | `artifacts/reconciled-<revision>.yaml` | `threads`（跨源去重后的真实事项：`id`、`title`、`sources`、`freshness` 为 `verified-live` 或 `snapshot-only`、`anchored_waiting_since` 按记录自身时间戳换算、`state`、`conflict_note`）、`verified_repos`、`unverified_repos`（有关联但无访问权限或查询失败的仓及原因；不得为填此字段盲扫磁盘） |
| `triage` | `artifacts/triage-<revision>.yaml` | `anchor_summary`（总数与各分组计数自洽）、`buckets`（`my_ball` / `waiting_external` / `suspected_done`，空组省略；超 10 条含 `deferred_low_priority_count`）、`compact_mode`（线索仅 1–3 条时为 `true`）、`immediate_actions`（0–5 项，每项含 `rank`、`tag`、`effort_feel`、`rationale`（第 1 项必填）、`context_one_liner`、`first_move`、`done_signal`、`pointers`） |
| `brief` | `artifacts/report-<revision>.md`（+ 宿主可点开入口） | **双层交付**：① 详细报告落盘为 `artifacts/report-<revision>.md`，并按当前宿主支持的方式提供可立即点开查看的入口；② 对话内只给**大白话极简概要**（见下节）。 |

## 双层交付约定（对话说人话，详报留证据）

用户刚回来或思路混乱时大概率只看对话里的总结，不想先翻长表格和工单编号。`brief` 阶段固定拆成两层：

1. **对话主回复（默认只看这一段，15 秒能读完）**：
   - **开头 2–3 句定心**：用日常口语讲清最近忙着哪几件大事、整体紧不紧。
   - **直接报 1–5 项「现在立刻能干的事」**：按推荐顺序编号，每条讲清「是什么事、为什么先做、大概花多久、第一步干啥」；若当下无须立即动手，直接定心说明，不编造动作。
   - **一句收口**：一句话带过「不用操心的等待项 / 积压项」和「有几张旧单可顺手清」，附上详细报告入口，提示直接回编号开工。
   - **严控噪音**：对话正文里不贴 commit 哈希、CI run ID、内部工单编号、底层异常名或长文件路径，能用大白话说明白就不用术语。

2. **详细报告 `artifacts/report-<revision>.md`（按需点开查证）**：
   - 收齐全部工程证据：盘点范围与未查盲区、三桶完整台账（球在我手里 / 等待外部 / 疑似已完结或重复待核销）、每项的工单号/仓库/分支/哈希/链接、时间换算依据、低优长尾折叠明细。
   - **宿主点开入口适配**（按当前宿主能力择一）：支持用户向 Artifact 的宿主同步生成可一键点开的 Artifact Markdown；支持本地文件链接或 WebApp 预览的宿主给出可点击入口；纯命令行宿主给出报告路径。

以下为通用合成示例（仅说明两层写法差异）：

| 信息类型 | 对话主回复（给刚回来的人看） | 详细报告 `artifacts/report-<revision>.md`（给查证用） |
| --- | --- | --- |
| 构建失败 | 「主线编译和测试都过了，只卡在接口检查上」 | commit SHA、CI run ID、失败 job 名、报错定位与具体符号 |
| 工单与分支 | 「模块 A 待看复验结果；有几张已合入的旧卡可顺手清掉」 | 完整工单号、看板任务 ID、分支/worktree 路径、合并提交 |
| 倒计时提醒 | 「某对外服务的 TLS 证书临期，需尽快续签」 | 域名端口、序列号、原告警时间、到期日与按记录时间戳换算的剩余天数 |
| 盲区说明 | 仅在影响判断时轻提一句（如「部分渠道的最新进度暂时查不到」） | 逐源列出已查/未查、报错码与降级方式 |

## 使用

在工具箱根目录执行（需要 Python 3.10+ 与 PyYAML）：

```sh
python3 tools/pipeline/control.py validate tools/pipeline/pub/resume/pipeline.yaml
RUN_ID="resume-$(date -u +%Y%m%d%H%M%S)"
python3 tools/pipeline/control.py start resume "$RUN_ID"
python3 tools/pipeline/control.py status resume "$RUN_ID"
```

推进示例（每次推进前以 `status` 返回的 `revision` 为准）：

```sh
python3 tools/pipeline/control.py advance resume "$RUN_ID" --expect 0 --event ready \
  --evidence 'artifacts/scope-0.yaml：近 7 天窗口，启用任务板与 mwc-recall 渠道'
```

在 `collect` 或 `reconcile` 节点若并发派发多路只读子代理，可用 `report --kind task.started/task.finished` 记录批次进度，等全部返回并完成去重核验后再提交一次 `advance` 汇合事件。查看流程图与只读回放时生成 `cache/view.json` 并在浏览器中打开 `tools/pipeline/viewer.html`。

## 关键护栏

- **对话说人话、细节放报告**：用户刚回来或思路混乱时大概率只看对话里的总结；对话回复必须用通俗大白话、去掉哈希和长编号，15 秒内能读完并选号开工；全部工程细节、工单号与核实证据统一收进可点开查看的详细报告 `artifacts/report-<revision>.md`。
- **全程只读**：本流程任何节点都不修改代码、不提交/推送/合并、不关闭或新建任务卡、不代用户拍板业务取舍；发现疑似已完结的陈旧卡片只在简报中提示可按需核销。
- **不盲扫、不编造**：`reconcile` 只核实最新 `sources` 产物中明确关联的仓库；`triage` 宁缺毋滥，仅有 1 条或 0 条零阻塞动作时如实呈现，绝不为凑满 2–5 条制造杂活。
- **相对时间锚定**：换算旧会话或旧卡片里的「昨天」「已等两天」等相对时间，必须以该条记录自身时间戳为锚点推算到 `reference_time`。

## 验证与未验证范围

按 [Pipeline 规范](../../README.md#验证) 在临时目录复制 `control.py`、`pipeline_runtime.py` 和 `pub/`，令 `BBT_PIPELINE_DB` 指向临时 SQLite，执行 `validate` 及隔离路径验证（覆盖 `handed-off`、`completed`、`insufficient-context` 三个终点与 `rescope` 回环，不写入真实用户数据）。

当前状态：已在终端实跑完成 `control.py validate`（全 4 套公开模板通过，`resume` 共 8 节点、`max_steps: 12`）、临时隔离 SQLite 全路径走图（4 条运行覆盖 `handed-off`、`completed`、`insufficient-context` 三个终点、`reconcile`/`brief` 两处 `rescope` 回环、`report` 上报、过期修订号冲突拒绝、`status --history --graph` 与 `list`）、`check_docs.py` 相对链接检查（本流程与相关改动 0 断链；全仓仅既有 `tools/check-docs/README.md:18` 示例链接报错）及 `prompt_health.py` 静态门禁（0 错误/0 新增告警）。未验证范围：尚未在多宿主真实任务平台与 `mwc-recall` 联动真实语料环境中实测，亦未在 macOS / Windows 原生环境验证。
