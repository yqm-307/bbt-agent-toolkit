# Health Scan

从 Hermes 会话、工作产出、评审记录和能力清单中识别值得处理的问题，用行动卡说明做什么、落到哪、为什么和证据。脚本做采集、归并、记账和报告；模型核实原始证据是否成立、是否为同一问题。可单独运行，也可由[每日巡检模板](../pipeline/pub/health-scan/README.md)编排。脚本只维护业务台账，流程进度由 Pipeline 控制器记录。

## 前置条件

- Linux 或 WSL、Python 3.11+、`jsonschema`（按 [PyPI 安装说明](https://pypi.org/project/jsonschema/) 安装于所用解释器）。Git 历史采集另需 `git` 和 `find`。仅在 Linux/WSL 验证。
- `collect` 和 `trace` 从指定 Hermes profile 的 `state.db` 只读读取会话；该库须具备 `sessions` 和 `messages` 表及当前 Hermes 会话字段。`collect` 无论是否配置 TOML 都读取两个公开 GitHub releases 源，源失败记在回执里。用既有脱敏中间产物试运行时，不必执行 `collect`。
- 模型阶段需要调用方提供 HTTPS OpenAI Chat Completions 兼容端点。只在获准把会话片段、规则或 Git 差异发送至该端点时运行。脱敏拦截只是辅助，不替代调用者的数据授权。

| 配置 | 作用 |
| --- | --- |
| `BBT_HEALTH_SCAN_PROFILE` | Hermes profile 目录；默认 `$HERMES_HOME`，否则 `~/.hermes`。默认报告写到该目录的 `reports/health-scan/<日期>/`。 |
| `BBT_HEALTH_SCAN_GATEWAY` | 完整 HTTPS Chat Completions URL；无默认服务。 |
| `BBT_HEALTH_SCAN_MODELS` | 按顺序配置 `模型名=凭据环境变量名,备用模型名=备用凭据环境变量名`。对应值优先取环境变量，否则取 profile 的 `.env`；不要把值填进列表。 |
| `BBT_HEALTH_SCAN_CODE_ROOTS` | 可选，冒号分隔的 Git 扫描根目录，用于发现工作产出和评审记录的仓库；能力清单单独配置路径。 |
| `BBT_HEALTH_SCAN_CONFIG` | 可选，TOML 文件路径，见 [配置示例](references/config.example.toml)；未设置仍采集会话和外部 releases；跳过工作产出、评审记录和能力清单。 |
| `BBT_HEALTH_SCAN_DB` | 可选，跨次台账路径，默认 `~/.bbt/pipeline/health-scan.db`；试运行请指向独立测试库。台账记录摘要、证据引用和判断，不复制会话原文或补丁。 |
| `BBT_HEALTH_SCAN_TRACE_CACHE` | 可选，跨次复盘缓存 JSONL；默认与台账同目录的 `health-scan-traces.jsonl`。 |
| `BBT_HEALTH_SCAN_RULES_FILE` | 可选，最多 6000 字的适用规则文件；内容参与核实及版本比较。 |
| `BBT_HEALTH_SCAN_FIX_REPOS` | 可选，冒号分隔的 Git 仓库根目录；仅明确获准发送其有界 Git 差异时配置。未配置不自动断言 Git 修复。 |
| `BBT_HEALTH_SCAN_DELIVERY_SCRIPT` | 可选，已有投递适配脚本的路径。它接收 stdin 正文及 `--title`、`--source`、`--level`，退出 0 表示已接受。未配置不发送。 |

## 数据源与行动卡

- 会话：用户请求、终端命令和具体的代码或设计批评。普通提问和纠正不直接成簇；任务复盘保留对话上下文，核实后可生成「人工干预」行动卡。
- 工作产出（`outputs.kinds`）：按相对路径 glob 归类本人提交。至少两个仓库或三次提交出现同类改动才成簇；还要核实同一交付物是否真能减少重复劳动。
- 评审记录（`[[reviews]]`）：扫描指定 JSON 文件，按提交去重。至少两次评审指出同类缺陷才报 AI review；人工 review 一条具体批评即足够。
- 能力清单（`[[capabilities]]`）：比较近期上线能力与使用方配置，列出落地缺口，不送模型。Top 5 为本窗口内上线的缺口留一行，该行不进入跨次告警清单。
- 外部来源：公开 GitHub releases，单列技术栈相关动向。

`collect --until YYYY-MM-DD` 指定含当日的本地时间窗口终点，默认今天。评审与能力清单有各自的回看天数。行动卡使用 `map.v6`，详细报告固定渲染 7 节：标题、背景、影响范围、收益、副作用与取舍、下一步与完成条件、证据与状态。字段分别是 `background`（≤160 字）、`impact`（≤160 字）、`benefit`（≤120 字）、`side_effects`（≤120 字）、`next_step`（≤120 字）和 `done_when`（≤120 字），并保留原有 `title`、`summary`、`action`、`target`、`event_refs`、`layer`、`confidence`、`reason`。Top 5 的已核实条目按问题模式轮流取，表格继续使用类型、做什么、落到哪、证据数和状态列。

旧的 `items.jsonl` 或 `verified.jsonl` 缺少新字段时，`render` 仍保留该条行动卡。背景回退到 `summary` 或核实 `cause`，影响范围回退到 `action` 与 `target`，收益为「减少该类问题再次发生」，副作用为「未记录明显副作用」，下一步优先使用核实 `suggestion` 或 `action`，完成条件为「完成交付并补充验证证据」。

已接入判定只看配置文件是否出现带引号的能力 ID，无法区分注释、禁用项或间接接入。缺口检查使用当前文件状态，历史 `--until` 回放不代表当时实际接入状态。Hindsight、LCM 摘要、bad case 和 GitHub PR review 未接入。

## SQLite 决策工作台入口

`workbench.py` 把一次运行的 `verified.jsonl` 导入可持续维护的 SQLite 工作台。它保存 issue 内容、证据、推进级别、决策状态、投递状态、评论和状态事件。默认数据库是 `~/.bbt/health-scan/health-scan-workbench.sqlite`，与现有 `~/.bbt/pipeline/` 目录同级，也可通过 `BBT_HEALTH_SCAN_WORKBENCH_DB` 或 `--db` 指定。

```sh
python3 scripts/workbench.py --db /path/to/workbench.sqlite import-run --run-dir /path/to/run
python3 scripts/workbench.py --db /path/to/workbench.sqlite list --mode auto_candidate
python3 scripts/workbench.py --db /path/to/workbench.sqlite show HS-xxxxxxxxxxxx
python3 scripts/workbench.py --db /path/to/workbench.sqlite update HS-xxxxxxxxxxxx --decision-state approved
python3 scripts/workbench.py --db /path/to/workbench.sqlite comment HS-xxxxxxxxxxxx '先确认方案，再开始开发'
```

导入规则保留已有决策、评论和投递状态。只有 `confirmed` 且处于 `new`、`regression` 或 `worsened` 的 `repeat_work` 默认进入 `auto_candidate`。`human_review`、`ai_review`、`info_gap` 和 `adoption_gap` 默认进入 `co_review`，被拒、证据不足或其他状态进入 `reframe`。这只是初始分流，用户可以在工作台入口更新推进级别。状态更新遵循显式状态转换，不能从 `not_started` 直接跳到 `merged` 或 `done`。

当前入口只做本地 SQLite 导入和状态记录，不打开 Hermes 会话，不创建或修改 PR，不修改仓库和生产台账。

## 一次不投递的运行

在组件目录执行，确保 profile、网关与模型链已配置。`run_dir` 与台账应在仓库外，且单次运行独享该输出目录。

```sh
run_dir=$(mktemp -d)
export BBT_HEALTH_SCAN_DB="$run_dir/shadow.sqlite"
export BBT_HEALTH_SCAN_TRACE_CACHE="$run_dir/trace-cache.jsonl"
for stage in collect trace cluster map rank verify render; do
  python3 scripts/hs.py "$stage" --run-dir "$run_dir" || break
done
```

`trace` 使用 `collect` 记录的时间戳窗口，复盘清洗去重后至少有三条用户消息的会话。骨架上限 7000 字，优先保留首尾、纠正或批评提示及邻近上下文。`[[landing]]` 配置复盘与判定可选的规则或提示词落点。只选择既有方案或提出新的接入需求不计为人工干预。`trace --budget 1` 只做选样和缓存复用，不调用模型。

同一运行目录重跑可从 `traces.jsonl` 续跑；跨目录按提示词、schema 和骨架输入（含落点）命中缓存，缓存只保存通过校验的复盘结果，不保存骨架原文。变更输入或契约就重新复盘。复盘缓存与台账同样应限制访问，多个运行共用缓存时要串行；试跑用独立缓存路径。

每一步末行是 JSON 回执；`partial` 有未完成项，即使进程退出码为 0 也不能视为全量通过。读 `report.md` 即可；只有接入了受控投递时，才填写报告中三个预留字段并运行 `deliver`。不要改动 Top 5 及其校验清单。安装、启用调度、替换原脚本均由部署方明确安排；此目录不会自动执行。

- 除落地缺口外，Top 5 只列新增、影响扩大和回归，依次轮选人工 review、人工干预、重复劳动、落地缺口、AI review 和其他类型。未修的旧问题留在「待处理」；误报与不修仅限已核实的场景。
- 旧判断重用要求候选和整组证据一致；后到的回复改变核实片段时会重查。以独立事件时间计分，最近 3 次、30 天半衰期，低于 1 或规则换版就重查。同一次反复扫不延长证据寿命。
- 仓库有提交不代表改动已启用。自动确认从观察到生效时起算；操作者若有更早的生效证据，可运行 `decide --issue-id <编号> --by <决定人> --reason <依据> --fixed-at <带时区的ISO-8601时间> --evidence <证据引用>`。不加后两项则记录明确不修。
- 单次回归可凭一条修复后确证事件上榜。只有日期且与修复时间重叠时，标待复核，不猜先后。未被上游聚合的事件只做有界词面匹配，完全换一种说法仍可能漏报。未核实、规则冲突或证据不足不会按新问题计数。

## 验证

```sh
python3 -B -m unittest discover -s tests
python3 scripts/hs.py --help
```

测试使用合成证据与临时台账，不需要网关或真实 profile。模型影子校验可用隔离台账和脱敏样本覆盖跨日重复、同标题不同根因、正常操作的误报、修复前历史与修复后单次回归；影子测试不证明生产调度、真实投递或其他 Hermes 数据库版本的兼容性。
