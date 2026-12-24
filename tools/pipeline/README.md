# Pipeline 规范

Pipeline 是可持久化的流程图：**YAML 定义节点与连线，`control.py` 按事件推进，SQLite 记录运行和事件，读取时派生进度。** 脚本不执行节点里的工作；实际操作由人或 agent 在已有权限内完成，再提交结果。

定义与运行使用扁平状态机。入口、事件和终点的设计参考 [Apache Commons SCXML](https://commons.apache.org/proper/commons-scxml/guide/scxml-documents.html) 和 [W3C SCXML](https://www.w3.org/TR/scxml/#BasicStateMachineNotation)。本仓使用下面的 YAML v1 格式，控制器只负责一次推进一条边，不负责调度子代理、并行节点、条件表达式或自动执行。需要并发时，由主会话在某个节点内编排 fan-out，等结果齐全后做 fan-in，再用一次事件推进状态机。

## 目录与产出

`<name>` 是流程名称，与定义里的 `id` 一致；`<run-id>` 由发起人指定，在同一流程内不得复用。这两个名称都用小写字母开头的小写字母、数字和连字符。

| 路径（相对 `tools/pipeline/`） | 放什么 |
| --- | --- |
| `pub/<name>/pipeline.yaml` | 可公开的流程定义。同目录的 `README.md` 补充该流程的产出格式，并建议在开头给出「基础信息」（适用场景、体感耗时、读写边界、推荐执行方式与最终交付）供 `pipeline` skill 路由预览。 |
| `pub/<name>/data/` | 可提交的公开样例、测试资料或经人工确认可公开的交付件。 |
| `pri/<name>/pipeline.yaml` | 可选的私有流程定义。同名定义只能在 `pub`、`pri` 中择一；不会自动覆盖。 |
| `pri/<name>/data/` | 跨次复用的本地输入和数据。 |
| `pri/<name>/runs/<run-id>/` | `start` 创建的私有运行目录；旧版 `state.json` 仅作为导入源。 |
| `pri/<name>/runs/<run-id>/artifacts/` | 本次运行要保留的候选卡、报告等。由节点执行者按该流程的约定写入。 |
| `pri/<name>/runs/<run-id>/cache/` | 本次运行可重建的缓存与中间文件，不作为唯一证据来源。 |

运行目录即使使用公开定义，也始终创建在 `pri`，脚本不会往 `pub` 写任何文件。运行状态写入 pipeline 独占的 SQLite 库。`pri/` 整体由 Git 忽略；它不是凭据存储，也不是访问控制。流程执行者按需建数据和产出子目录，不在仓库其他位置落一套运行文件。证据用简短描述和相对路径（从 `run_dir` 起算），不塞入原始材料、不依赖本机绝对路径。对外公开时另做可公开的副本，经确认后再放入 `pub`；不复制整个运行目录，也不提交缓存、状态、原始样本或日志。

## 公开流程

- [每日巡检](pub/health-scan/README.md)：由执行者逐步调用 Health Scan，区分报告完整性和投递结果。
- [提示词规则准入](pub/prompt-admission/README.md)：对单条候选做筛查、人审、观察和人工批准；只记录是否获准，不启用规则。
- [C++ 注释瘦身与结构审计](pub/comment-cleanup/README.md)：按冻结范围清理 C/C++ 注释冗余与重复契约，产出结构重构候选与独立审查报告。
- [回归任务梳理](pub/resume/README.md)：跨任务板与 `mwc-recall` 回忆渠道做只读全景分诊，对话给大白话概要与 2–5 项立即可做清单，详细台账落盘为可点开报告。

## YAML v1

```yaml
version: 1
id: example
initial: review
max_steps: 3

steps:
  review:
    instruction: 人工检查材料，补充后可重审，确认后结束。
    events:
      revise: review
      accept: done
  done:
    final: true
```

| 字段 | 规则 |
| --- | --- |
| 顶层 | 必填 `version: 1`、`id`、`initial`、`max_steps`、`steps`。`initial` 指向普通节点；`max_steps` 是 1–1000 的十进制整数。 |
| `steps` | 键是节点 ID。普通节点必填非空文本 `instruction` 和非空 `events`。说明写清做什么、何时能提交哪种事件；长说明可以用 `>-` 换行书写。 |
| `events` | 每行一个 `事件名: 目标节点`。可指回自身或任意已有节点。 |
| `final` | 写为 `final: true`，可附非空 `instruction`，不可声明 `events`。用不同终点区分成功、拒绝等结果。 |

- 定义是 UTF-8 编码的单个 YAML 文档。不接受重复键、未知字段、锚点、别名或显式标签。ID、事件名使用小写字母开头的小写字母、数字和连字符。标量按字段含义解释，不自动把 `on`、`no` 等事件名转成布尔值。
- 所有节点必须从入口可达，且每个节点都要有通往某个终点的路径；起点至少有一条能在步数上限内结束的路径。每次成功推进消耗一步，包含自环。最后一步到达终点仍为 `finished`；用完步数却未到终点为 `exhausted`，不能继续，也不算业务成功。
- 同一时刻只有一个当前节点。脚本只接受该节点列出的确切事件；不会自动选边。等待外部结果或人工决定时保持当前节点，不消耗步数。

## 操作

需要 Linux（包括 WSL 的 Linux 文件系统）、工具箱中可写的 `tools/pipeline/pri/`（不存在时由 `start` 创建），可写的本地 SQLite 数据库目录，以及装有 [PyYAML](https://pypi.org/project/PyYAML/) 的 Python 3.10+。用 `python3 -c 'import sqlite3, yaml; print(sqlite3.sqlite_version, yaml.__version__)'` 确认所选解释器能导入 PyYAML，版本范围见 [`requirements.txt`](requirements.txt)。缺依赖时，在有安装权限的 Python 虚拟环境中运行 `python3 -m pip install -r tools/pipeline/requirements.txt`。装好后，运行流程不联网。以下命令从工具箱根执行，示例只用合成证据。需要查看历史和回放时，先生成只读查看数据：

```sh
python3 tools/pipeline/control.py validate tools/pipeline/pub/prompt-admission/pipeline.yaml
RUN_ID="demo-$(date -u +%Y%m%d%H%M%S)"
python3 tools/pipeline/control.py start prompt-admission "$RUN_ID"
python3 tools/pipeline/control.py status prompt-admission "$RUN_ID"
python3 tools/pipeline/control.py advance prompt-admission "$RUN_ID" --expect 0 --event prepared --evidence '合成演示：候选卡 DEMO-1 已准备'
python3 tools/pipeline/control.py advance prompt-admission "$RUN_ID" --expect 1 --event revise --evidence '合成演示：审阅要求补反例'
mkdir -p tools/pipeline/pri/prompt-admission/runs/"$RUN_ID"/cache
python3 tools/pipeline/control.py status prompt-admission "$RUN_ID" --history --graph \
  > tools/pipeline/pri/prompt-admission/runs/"$RUN_ID"/cache/view.json
# 在浏览器中打开 tools/pipeline/viewer.html
```

支持范围的流程在启动时冻结范围。`whole-repo` 表示由盘点节点决定整个仓库的可处理范围，`files` 表示只处理重复声明的文件列表：

```sh
python3 tools/pipeline/control.py start comment-cleanup "$WHOLE_RUN_ID" --scope whole-repo
python3 tools/pipeline/control.py start comment-cleanup "$FILES_RUN_ID" --scope files \
  --file bbt/coroutine/detail/Processer.cc \
  --file bbt/coroutine/detail/Processer.hpp
```

`files` 模式的路径必须是仓库内相对路径，`--file` 可以重复，范围会随 SQLite 中的运行快照冻结，并由 `status` 返回。控制器不检查目标仓库是否存在这些文件，盘点节点负责报告缺失、声明/实现配对和无法安全处理的范围。

| 命令 | 行为 |
| --- | --- |
| `validate YAML` | 只读检查指定 YAML 并输出节点、事件与目标；也可检查未归档的草稿。 |
| `start NAME RUN_ID [--scope MODE] [--file PATH] [--session ID]` | 找到唯一的流程定义，确认 `id` 与名称相同，创建私有运行目录并冻结 YAML 和范围。`--file` 只用于 `--scope files`，可重复。 |
| `status NAME RUN_ID [--history] [--graph]` | 返回当前节点、可用事件、控制状态、修订号、定义 SHA‑256 和 `runtime` 详情。`--history` 附旧格式的转换历史和原始事件，`--graph` 附查看器所需的旧格式入口和节点。 |
| `advance NAME RUN_ID --expect REVISION --event EVENT --evidence TEXT [--session ID]` | 在一个 SQLite 写事务中核对修订号和事件，记录非空证据，推进一条边。修订号从 0 开始，自环也会加 1。冲突后先查 `status`，不要盲重试。 |
| `report NAME RUN_ID --kind KIND [--task ID] [--label TEXT] [--message TEXT] [--percent N] [--outcome ok\|failed\|skipped] [--reason TEXT] [--session ID]` | 为当前节点写入并返回一条上报事件，不推进、不消耗修订号；已停止的运行不能上报。 |
| `list [--pipeline NAME] [--status STATUS]` | 返回 `{"runs":[...]}`，可按流程和派生状态过滤，最近活动的运行排在前面。 |
| `import-legacy [--dry-run]` | 扫描 `pri/*/runs/*/state.json`，逐个报告导入、跳过或失败。不修改旧文件；重复导入跳过库中已存在的运行。 |

`report` 支持 `task.started`（必填 `--task`，可选 `--label`）、`task.progress`（必填 `--task`，可选 `--message` 和 0–100 的整数 `--percent`）、`task.finished`（必填 `--task` 和 `--outcome`，可选 `--message`）、`node.blocked`（必填 `--reason`）、`node.unblocked`（可选 `--message`）和 `note`（必填 `--message`）。`--session ID` 将会话绑定为运行的 owner；状态查询不建立绑定。

```sh
python3 tools/pipeline/control.py report prompt-admission "$RUN_ID" --kind node.blocked --reason '等待审阅'
python3 tools/pipeline/control.py report prompt-admission "$RUN_ID" --kind node.unblocked --message '审阅已返回'
python3 tools/pipeline/control.py list --pipeline prompt-admission --status running
```

成功时 stdout 输出 JSON，退出码为 0；业务或 I/O 错误写入 stderr，退出码为 1；参数解析错误为 2。`start`、`status` 和 `advance` 返回绝对路径 `run_dir`，以脚本所在的 `tools/pipeline/` 为基准，与当前目录无关。受控定义、运行路径及旧版 `state.json` 不接受符号链接。`validate`、`status`、`list` 和 `import-legacy --dry-run` 不写入运行数据。

### 历史查看与回放

[`viewer.html`](viewer.html) 是零依赖、可离线打开的只读查看器。它不直接解析 `state.json` 或 YAML，避免浏览器端复制一套与 `control.py` 不同的解析规则。`status --history --graph` 生成的 JSON 可通过文件选择、拖放或粘贴载入查看器。

查看器支持流程图、当前节点、事件时间线和逐步回放。回放只移动内存中的游标，不修改状态，也不会调用 `advance`。游标回到最新位置且运行仍为 `running` 时，页面可以复制一条带占位证据的 CLI 命令；实际推进仍须回到命令行并重新核对 `revision`。

```sh
mkdir -p tools/pipeline/pri/prompt-admission/runs/"$RUN_ID"/cache
python3 tools/pipeline/control.py status prompt-admission "$RUN_ID" --history --graph \
  > tools/pipeline/pri/prompt-admission/runs/"$RUN_ID"/cache/view.json
# 在浏览器中打开 tools/pipeline/viewer.html
```

页面载入的数据只保存在当前页面内存中，关闭页面即丢弃。不要把 `view.json`、原始证据或运行目录复制到 `pub`。

## 状态和维护

- **运行态只走脚本或运行时接口。** 不直接修改数据库或旧状态文件。数据库默认在 `~/.bbt/pipeline/pipeline.db`，可用 `BBT_PIPELINE_DB` 指定其他路径；CLI 与网关要共享运行状态时须指向同一个文件。新数据库父目录以 `0700` 创建。库由 pipeline 独占，表仍带 `pipeline_` 前缀，SQLite 使用 WAL；并行提交同一修订号只接受一次。这不是对同一系统账号的防篡改隔离，也不验证证据真假或人物身份。
- **只记录必要元数据。** 不放入原始提示词、工具参数、工具输出、模型回复、子代理摘要或凭据。主动提交的 `evidence`、`message`、`label` 以及观测的 `error` 分别限 4000、2000、200、200 字符，截断时标记 `truncated`。单条事件的 JSON `data` 不超过 16 KB。
- **控制状态与观测状态分开。** `status` 顶层保留 `running`、`finished`、`exhausted`；`runtime.status`（也是 `list` 使用的状态）还会显示本次停留的 `blocked`，或长期无活动的 `stalled`。`BBT_PIPELINE_STALL_AFTER` 以秒计，默认 1800；CLI 和网关应设为同一值。上报和观测都不推进流程。
- YAML 是源码，可按普通代码变更维护。改完先 `validate`，再开新运行试走受影响的分支、回环和终点。已有运行沿用启动时冻结的定义和图，不读取当前 YAML 来复算状态。
- 当前支持一条流程中一次一步，由人或 agent 依据可观察结果选择事件。这里的一次一步只约束状态推进，不限制节点内部的主会话编排。需要并行处理时，主会话负责按已冻结范围切片、fan-out 子代理、等待全部返回、fan-in 校验批次数量和写入范围，再提交一个汇合事件。子代理不得共享写入文件，主会话不得在结果未齐时推进汇合事件。
- 并行批次必须有明确的汇合产物和退出条件。至少记录批次总数、已返回数、失败数、重复或冲突文件数、未覆盖项和下一步事件。无法汇合时进入 `blocked`，不要把已派发当成已完成。

### 迁移旧运行

`state.json` 已退役：新运行不再写它，查询也不再直接读它。停用旧控制器后，先对目标库做试运行，再实际导入：

```sh
python3 tools/pipeline/control.py import-legacy --dry-run
python3 tools/pipeline/control.py import-legacy
```

命令输出 `imported`、`skipped`、`failed` 计数和逐条结果；试运行的 `imported` 表示将导入。任何单条失败都会被记录，其余运行继续处理，最终退出 1。迁移读取 v2 状态文件中冻结的 YAML 定义、范围和历史；保留历史时间，没有历史的运行以文件修改时间为创建时间。旧文件不删除。XML 原型运行不能导入，可用旧脚本查看或另开 YAML 运行。

## 验证

在临时位置复制 `tools/pipeline/` 下的 `control.py`、`pipeline_runtime.py` 和 `pub/`。先令 `BBT_PIPELINE_DB` 指向该临时位置的 SQLite 文件，再在副本内执行 `validate`、`start`、`report`、`advance`、`status --history --graph` 和 `list`。用同一个 `--expect` 并行提交两次，只应成功一次。验证导入时保留旧文件的目录结构和修改时间，依次执行试运行、导入、再次导入，第三次应全部跳过。原 `tests/test_control.py` 仍假定单文件控制器和 `state.json` 写入，不适用于新运行时。

未验证 macOS、Windows 原生环境、网络文件系统、断电恢复、浏览器交互和不同宿主的 skill 自动触发。命令和示例不依赖外部 eval 平台或 CI。
