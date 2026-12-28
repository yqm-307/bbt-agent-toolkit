# bbt-agent-toolkit

可独立复用的 Agent 技能、提示词优化方法、插件与辅助工具。

## 范围

收录通用能力及其使用说明、测试和来源；不收录个人助手画像与偏好、私有运维资料、机器配置、账号信息或实际部署记录。公开内容必须在没有私有仓库的前提下可理解、可使用，不承诺兼容未经验证的宿主或版本。

## 目录约定

```text
bbt-agent-toolkit/
├── README.md                 # 项目介绍、范围和使用导航
├── AGENTS.md                 # 唯一协作规则入口，含提交规范
├── .gitignore
├── agents/<role>/             # 可复用的协作身份：角色怎么干活（设计、开发、测试、审查）
├── standards/<lang>/          # 通用编码规范与审美：代码长什么样（general、cpp、python、go）
├── skills/<domain>/<skill-name>/ # 按能力域分类，每个 skill 独立成包
├── plugins/<host>/<name>/    # 按宿主隔离的插件源码、说明与测试
├── tools/<tool-name>/        # 可独立运行的辅助工具（含 pipeline/ YAML 流程）、说明与测试
├── docs/guides/              # 跨组件使用指南
├── docs/knowledge/           # 跨组件知识与原理
└── docs/decisions/           # 架构与维护取舍
```

已收录 skill 分类：

| 能力域 | Skill |
|---|---|
| `coding-style` | `clean-code`、`coding-format`、`coding-documentation` |
| `assurance` | [`qa-mode`](skills/assurance/qa-mode/SKILL.md)、`test-case-design`、[`create-verification-skill`](skills/assurance/create-verification-skill/SKILL.md) |
| `engineering` | `context-prefix-slimming`、`git-worktree-ops` |
| `knowledge` | `decision-matrix` |
| `workflow` | `chinese-documentation`、`harness-neutral-agent-prompts`、[`orchestrator-team-loop`](skills/workflow/orchestrator-team-loop/SKILL.md)、`pipeline`、`skill-creator`、`swarm-mode` |
| `retro` | [`mwc-retro-mode`](skills/retro/mwc-retro-mode/SKILL.md)、`mwc-bad-case`、`mwc-reflect`、`mwc-correct`（域规范见 [skills/retro/README.md](skills/retro/README.md)） |
| `mwc` | `mwc-bro`、`mwc-chat-end`、`mwc-commonality`、[`mwc-deslop`](skills/mwc/mwc-deslop/SKILL.md)、[`mwc-explore-plan`](skills/mwc/mwc-explore-plan/SKILL.md)、[`mwc-handoff`](skills/mwc/mwc-handoff/SKILL.md)、`mwc-in-your-own-words`、`mwc-loop-design`、`mwc-paradigm-check`、`mwc-prompt-clean`、`mwc-recall`、`mwc-reframe`、`mwc-sharpen`、[`mwc-simplify`](skills/mwc/mwc-simplify/SKILL.md)、`mwc-skeleton`、`mwc-teach`、`mwc-try-unblock`、`mwc-what-happened`、[`mwc-write-plan`](skills/mwc/mwc-write-plan/SKILL.md) |

分类仅用于导航，不改变 skill 名称。`mwc` 域收指令式快速指令，`workflow` 域收流程式编排与工作方法；判据与边界见 [AGENTS.md](AGENTS.md) §2。

原 `/mwc-brief` 已并入 [`mwc-what-happened`](skills/mwc/mwc-what-happened/SKILL.md)。要接回一件事的前情，可以直接说「brief 一下」，也可以调用 `/mwc-what-happened`。

组件专属的参考资料、脚本、模板和测试随组件保存，跨组件验证可放根 `tests/`。部分资产许可待定。下列验证状态记录已执行的检查。仓库尚无统一验证命令或 CI。

- `clean-code`：`scripts/check_examples.py` 在 WSL2（g++ 15.2.0、Python 3.14.9）实跑通过（3 个 C++17 示例与本地链接检查，退出码 0）；未在其他平台验证。
- `coding-format`：`scripts/validate.py` 未运行。
- `coding-documentation`：`scripts/validate.py` 未运行。
- `context-prefix-slimming`：Hermes 专属方法 skill，评测输入与案例/指标参考随包（`evals/`、`references/`）。在 Hermes v0.23.5（WSL）实测 `prompt-size`（--json/--platform）、`-p`、`-z`、`config get` 入口与三段 Python 片段（单项排序、A/B 装配、可达性探测）；门槛取值经源码核对（`compact_skill_categories` 要求 focus+is_coding；webui False / cli-tui True）。skill-creator 评测在 Hermes 子代理（swe-2.1）实跑：iteration-1 3 用例×旧/新版（n=1），assertion 通过率 100%（13/13）vs 76.9%（10/13）；iteration-2 修补步骤 4（按名探测+注册核查）后复测 tiny-gain 3/3 且探测执行正确（复测子代理收尾溢出，交付完整）；iteration-3 经验章节+references enriched 版 vs v2 复测 eval-2 两臂 6/6（enriched 版采用三层指标与 n=1 纪律），据评测发现补入 `agent.disabled_toolsets` 开关与 auto-add 坑（源码核验）。原始运行数据按仓规不入库。未验证：其他 Hermes 版本、其他宿主、步骤 5 完整端到端（需临时 profile 授权）。
- `decision-matrix`：`scripts/check_fixtures.py` 未运行。
- `git-worktree-ops`：无可执行入口；`.gitignore` 尾斜杠与同分支多 worktree 两条行为断言在临时仓中实测，未执行 push 与 `gh pr create`。
- `mwc-prompt-clean`：用户入口，快速问题按三条标准处理，规则冲突、多文件审计和行为症状进入 `references/deep-audit.md` 深度方法（原 `prompt-denoise`，已并入）。深度模式 `tests/` 离线单元测试 11 项通过（Python 3.14.9、3.11）；`scripts/extract_inventory.py` 在两份真实提示词上实跑（一份 241 句；一份带 `--follow` 共 10 个文件、2162 句，触发清单过大提示）。完整流程在 Hermes 中对一份 241 句的角色提示词实跑一次：三路子代理并行产出 39 条发现，`--verify` 查出 1 条编号错误，合并为 26 处建议；未做改前改后的行为对比。未在 macOS、Windows 或 Python 3.10、3.12、3.13 上实测。
- [Pipeline](tools/pipeline/README.md)：用 YAML 描述可回环的流程，用脚本推进，运行状态与事件存 SQLite、读时派生；提示词规则准入是其中一条流程，`tools/pipeline/viewer.html` 提供历史查看与只读回放。agent 操作入口见 [pipeline](skills/workflow/pipeline/SKILL.md)。
- [Health Scan](tools/health-scan/README.md)：用独立 SQLite 台账核实重复问题和修复回归，按独立事件与规则版本重查旧结论。
- [Markdown 文档检查](tools/check-docs/README.md) 可独立检查相对链接，项目按需传入文档命名和 README 行数规则。
- [Nanolize 精简候选](tools/nanolize/README.md)：用 `mwc-simplify` 分析结构；获授权后，默认用 AGY、可降级到 Hermes 生成并核验单文件候选。也可仅对手工重构冻结并对照行为。
- `mwc-chat-end`：`scripts/session_archive.py self-test` 实跑通过（Python 3.14.9）；WebApp 侧 `check` 在真实会话上运行，`hermes sessions archive` 的 `--include-open` 归档在一次性会话上实测并读回，当前会话做过归档→读回→恢复往返；压缩轮换后的回退路径与 WebUI 分支只有自检覆盖，真实 WebUI `check` / `archive` 未运行。
- `mwc-bad-case`：`tests/test_bad_case_db.py` 实跑通过（3 项）；覆盖 SQLite 记录、查询、更新事件、软删除、恢复、过滤（含列表默认只显示待处理/处理中）和非法输入。未在真实 Hermes session 上验证压缩历史恢复、跨宿主触发或可视化前端。
- `mwc-loop-design`：`tests/test_check_loop.py` 在仓库内及独立目录实跑通过（各 11 项）；检查不可执行的 Loop DSL 语法、节点/边引用、可达性、并发 join 和每个环的退出/阻塞条件，覆盖空输入拒绝及局部子环漏检回归。未验证真实 DAG/OMH 适配器、模型生成质量与多宿主触发。
- `mwc-paradigm-check`：纯提示词方法，含 11 条判定场景与 3 条评测用例（输入可复建，见 [evals/README.md](skills/mwc/mwc-paradigm-check/evals/README.md)）。已执行：omh skill-eval 六宿主检查（源仓直评 hermes loads；`~/.claude/skills`、`~/.agents/skills` 平铺安装模拟其余 5 宿主 loads，0 degraded、0 静态发现，命令可复跑）；skill-creator 评测 iteration-1 在 Hermes 子代理实跑 3 用例×带/不带 skill：通过率 91.7% vs 78.3%、平均耗时 42.5s vs 76.5s（n=1、小 fixture，非稳定提速结论；原始运行数据按仓规不入库）；frontmatter/相对链接检查、prompt-health reference_errors=0。据评测与独立审查补独立性条款、区分检查/修复授权、评测输入随包提供。未验证真实子代理派发全链路、大仓与弱模型效果。
- `mwc-reframe`：纯提示词。在 Hermes 子代理（swe-2.1）上对一段「多人同图服务端、全量广播卡顿、想拆多机」的描述实跑一次：列出 3 个候选问题并选定 1 个，给出 11 个术语、2 个邻近领域（各写明类比失效处）和重写后的描述；保留 11 条已核实引用，删除 20 条（404、抓取失败或用法对不上）；另抽查 4 条保留引用，用法属实；耗时约 19 分钟，大部分花在找可核实的链接。未与不带 skill 的基线对比，未换模型或宿主实测。

- `mwc-commonality`：纯提示词。方法来自一轮文献调研，依据和来源见 [references/evidence.md](skills/mwc/mwc-commonality/references/evidence.md)。草稿方法在一个 C++ 代码库的四个远程客户端上由作者手工试跑过一次，据此补了三条：只给对不上的概念贴标签、表里必须有绑定时间和变更影响两列、回代时必须带一个反事实变体。评测：由未参与编写的子代理（gpt-6.2-sol）只读 SKILL.md、不看判定标准，跑 [tests/scenarios.md](skills/mwc/mwc-commonality/tests/scenarios.md) 的场景 1、3–6（场景 2 在更早的冒烟轮跑过并达标），另用 deepseek-flash 跑场景 1；再由另一个未参与的子代理（gpt-6.2-astra）按判定条目逐条打分。首轮 gpt-6.2-sol 15 条过 13 条：缺变更场景时只问一句就停、用户要求改代码时没说明交给谁；deepseek-flash 6 条全过。据此改了四处：缺变更场景时自定并标明假设、只有两个实例时不留验证实例、对齐后判定「不是一回事」就停并给出下一步、说明实现交给谁。重跑受影响的场景 3、4、6：场景 3、6 判定条目全过；场景 4 末次运行 4 条过 3 条，没有在对齐后停下、仍走完五步，但结论同样是不合并并建议改名（前一次运行停下了）。另与不加载 skill 的同模型回复做盲对比（jev 评委，正反顺序各 5 次，评委看不到附录）：「让人清楚要决定什么」skill 版胜率 0.99；「整体更有用」skill 版仍落后（场景 1 为 0.43，用的是修订前的输出；场景 4 为 0.19）。未在宿主真实会话中触发。原始运行数据按仓规不入库。
- `mwc-skeleton`：纯提示词。评测方式同 `mwc-commonality`：gpt-6.2-sol 跑 [tests/scenarios.md](skills/mwc/mwc-skeleton/tests/scenarios.md) 全部 6 个场景，deepseek-flash 跑场景 1，gpt-6.2-astra 逐条打分。首轮 gpt-6.2-sol 13 条过 12 条：拍板写回骨架后没有接着推进；deepseek-flash 8 条全过，但把整条回复照抄进了模板外层的代码块。据此删掉模板外层代码块，拍板后接着展开下一个空位，每轮展开的空位从 1–3 个改为 1–2 个。重跑场景 1、4 判定条目全过：场景 1 回复从 3,087 字降到 2,058 字；场景 4 只在骨架对应空位下加了一行决定注释，别处未动。与不加载 skill 的同模型回复盲对比（jev，场景 1）：「让人清楚要决定什么」0.99、「抓准共同点」0.85、「好读」0.69，「整体更有用」0.27。未在宿主真实会话中触发。原始运行数据按仓规不入库。
- `mwc-explore-plan`、`mwc-write-plan`：纯提示词配对技能。已完成 `prompt-health --lint-skills`（0 errors）、`--gate --verbose`（两新 skill 0 错误/0 告警/0 未声明引用）与 `check-docs` 链接检查；在独立隔离的子代理上实跑 5 个场景（`tools/check-docs` 标准写 Plan、`mwc-bad-case` 范围约束重构写 Plan、`tools/health-scan` 模糊输入拒出并转 `mwc-explore-plan`、就地修订旧 Plan 并拒改代码、`tools/pipeline` 探索实测），据首轮发现的源码零 warning 空转方案、篇幅过载与假待定项修订 `mwc-write-plan` 后复测 3 个场景全部改善（冲突场景克制停下提问，两份 Plan 篇幅各降 21%–22%、零巨型正则与假待定项）。未验证：跨模型/跨宿主触发稳定性、多轮对话收敛与真实宿主会话现场调用。原始运行数据按仓规不入库。
- `mwc-handoff`、`mwc-retro-mode`、`create-verification-skill`：纯提示词与参考示范。已完成全仓 `prompt-health --lint-skills`（39 skills, 0 errors）、`--gate --verbose`（三项新增及改动文件 0 错误/0 新增告警/0 未声明引用）、`prompt-health` 单测 6/6、`skills/retro/mwc-bad-case/tests/test_bad_case_db.py` 迁域回归 3/3 与 `check-docs` 链接检查（新增与改动文件 0 断链）；首版另派 3 个独立只读子代理（不读 `tests/scenarios.md`）分别实跑 2 组核心场景（共 6 组：探索后文本胶囊与缺权/脱敏降级、模糊复盘先问澄清与零报错 6 维环境体检、`tools/check-docs` 真实只读盘仓与坏基线停下红线），全部满足判定并据此及独立审查反馈微调了公开 Issue 剥离私有路径、未知现场显式保留、零报错护栏接线独立归类、`full-retro.md` 相对路径、`skills/<domain>/` 路径歧义确认及 CLI Doctor/证据目录分离。未验证：上述修订后的提示词仅完成静态检查与独立只读审查、未重跑子代理行为实测；真实多宿主现场触发与长会话压缩恢复、真实目标仓端到端生成并执行 `verify-<app>` 全链路，以及本机旧软链迁址切换均未实测。原始运行数据按仓规不入库。
- 无可执行入口的提示词类 skill（`chinese-documentation`、`harness-neutral-agent-prompts`、`mwc-bro`、`mwc-correct`、`mwc-deslop`、`mwc-in-your-own-words`、`mwc-recall`、`mwc-reflect`、`mwc-sharpen`、`mwc-teach`、`mwc-try-unblock`、`mwc-what-happened`、`qa-mode`、`test-case-design`）：已做 frontmatter 与相对链接检查，提示词效果未在宿主中实测。
- `orchestrator-team-loop`：仅面向顶层编排者的工作流方法技能（收口原 `agents/workflow.md` 正文为兼容指针）；已完成 `prompt-health --lint-skills`、相对链接检查与独立只读首审及增量复核通过，未在多宿主真实长程与运行时隔离场景下实测。
- [mm-disclosure 插件](plugins/hermes-agent/mm-disclosure/README.md)：离线单元测试 15 项通过；`hermes plugins doctor --ci` 通过（0.3.0，3 个 hook）。未验证宿主实际加载与新会话首轮注入，未对真实 Hindsight 服务端做端到端测试。
- [custom-prompt-inject 插件](plugins/hermes-agent/custom-prompt-inject/README.md)：按 JSON 条件把自定义提示词注入 system prompt 或 user context；本地离线测试结果以组件 README 为准，未验证宿主实际加载与 WebUI/CLI/gateway 端到端送达。
- [omh-dag-boundary 插件](plugins/hermes-agent/omh-dag-boundary/README.md)：离线单元测试 13 项通过。未验证宿主 `pre_tool_call` 改写行为、真实 OMH 派发链路与宿主版本兼容性。
- [pipeline 插件](plugins/hermes-agent/pipeline/README.md)：`pipeline` 工具、只记录的观测 hook 与 WebApp 只读看板；离线测试 66 项通过，已在一台 WSL 上的真实 Hermes 启用并记下 hook 事件。未验证看板在 WebApp 中的实际渲染与子代理派发的真实生命周期。
- [session-history 插件](plugins/antigravity/session-history/README.md)：Antigravity 只读跨宿主历史会话查询插件（零外部依赖 Python Stdio MCP Server + 配套 Skill + 终端 CLI），支持 Antigravity 对话库/transcript 与本地显式配置的 Hermes profile `state.db`；离线单元与安全反例测试 15 项通过（Python 3.14.4，含 Python 3.10 AST 校验）、`agy plugin validate --strict` 零错误零告警通过，已在本机真实 AGY 与 Hermes WAL 数据库上完成只读烟测。未验证 macOS/Windows 原生环境、Python 3.10–3.13 实跑、无 FTS5 编译环境与无 FTS 旧版 Hermes 大库。
- 工具验证入口见 [prompt-health](tools/prompt-health/README.md)。
- [agents](agents/README.md)：architect、engineer、qa、reviewer 四个协作身份及其与 DAG 节点的对应；各身份目录自包含（只引用本目录 references/、resources/），只放角色方法；只做了 frontmatter、链接闭环与个人路径检索，身份在宿主中的实际行为未实测。
- [standards](standards/README.md)：通用原则、代码品位、命名、所有权与并发、文档，及 C++/Python/Go 的写法与格式；`standards/cpp/examples/check_examples.py` 实跑通过（3 个 C++17 示例，退出码 0）；其余为文档，只做了相对链接与项目专名检索。
- [dag-scope-audit 工具](tools/dag-scope-audit/README.md)：离线单元测试 23 项通过；`--help` 正常退出，`--db` 指向不存在的文件时报错并退出 2。未在真实会话库或真实 OMH 运行记录上执行；未在 macOS、Windows 或 Python 3.10–3.13 上实测。
- [dag-subagent-scope-control.md](docs/knowledge/dag-subagent-scope-control.md)（知识文档）：文内相对链接、仓库路径与引用的测试数（插件 13 项、工具 23 项）已核对；文档只描述通用方法与限制，不含本机运行样本。
- [长期工程意识：让下一次改动更容易](docs/knowledge/compound-engineering.md)：用代码、Skill 和提示词的例子说明何时复用、预防复发、沉淀经验或停止投入。

## 使用与贡献

选择需要的组件，按其说明接入目标宿主；不提供默认启用全部能力的安装方式，不自动改写用户配置。宿主相关的工具与前置条件必须由组件说明。

目录、验证、迁移和 Git 提交规则见 [AGENTS.md](AGENTS.md)。

## 许可证状态

仓库整体许可证尚未选定；公开可见不等于已授予整体再分发许可。引入第三方内容前须核实授权、保留适用的许可证与署名，并注明来源及本地修改；不得用未来的根许可证覆盖第三方原有条款。
