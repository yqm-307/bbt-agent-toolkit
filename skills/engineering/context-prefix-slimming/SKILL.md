---
name: context-prefix-slimming
description: "Use when 要降低 agent 每次请求的固定 token 成本（常驻前缀、系统提示词、工具 schema、技能索引过大），或怀疑上下文膨胀却定位不到来源；含按体积排序找真凶、优先复用现有开关、同条件 A/B 量化、可达性与新会话端到端验证。"
---

# Context Prefix Slimming — 常驻前缀瘦身

降低 agent **每次请求都要重发**的那部分体积。文中命令与模块是 Hermes 专属入口，方法本身与宿主无关（见文末「适用前提与验证状态」）。

## 先分清两种成本

| 类型 | 何时付 | 优化杠杆 |
|---|---|---|
| 常驻前缀（系统提示词、工具 schema、技能索引、记忆块） | **每次请求** | 高 |
| 工具输出、历史累积 | 偶发，大结果时 | 低 |

100 次请求里可能只有 3 次输出 5 万字符，但常驻前缀 100 次都要付。**先确认要动的是常驻前缀**；否则换个方向。

判据：如果候选改动的收益小于真凶的 1/10，停手，先找真凶。

## 步骤

### 1. 量，不要想

先测量，再构思方案。真实分布里最大的项往往不是显眼的执行逻辑，而是 schema 里内嵌的说明性文本。

```bash
hermes -p <profile> prompt-size                    # 离线测量，不调 API
hermes -p <profile> prompt-size --json             # 完整 JSON，供程序化排序
hermes -p <profile> prompt-size --platform webui   # 模拟其他平台的前缀
```

输出给出：系统提示词总量、各块体积（skills index / memory / user profile）、stable / context / volatile 三层划分、工具 schema 总量与按 toolset 排序、每个技能的磁盘读取成本与常驻索引成本。要按**单项工具**排序时，用装配函数直接量：

```python
import json, model_tools
defs = model_tools.get_tool_definitions()
rows = sorted(((len(json.dumps(d, ensure_ascii=False, separators=(",", ":"))),
                d["function"]["name"]) for d in defs), reverse=True)
for size, name in rows[:10]:
    print(f"{size:7d}  {name}")
```

固定口径：**紧凑分隔符**（`separators=(",", ":")`）。默认 `json.dumps` 会多出大量空白，混用两种口径会得出矛盾结论。

原始工具池取决于探测进程的插件加载状态：不同解释器可能加载不同插件，单项工具排序会因此冲突。单项结论须注明探测上下文，并与 prompt-size 的 toolset 总量交叉核对。

量完先归类增长来源。如果增长主要来自会话历史，先分开统计摘要和仅清理：按实际执行路径区分，用处理前后的 token 衡量减量，用耗时衡量等待。消息条数不变不等于没做清理；没有逐请求缓存命中或计费数据，就不下缓存或费用结论。

### 2. 查现成开关，再考虑改源码

Hermes 通常已有对应机制。先 `grep` 配置默认值与装配函数，确认开关存在与否，再决定要不要动代码。

| 目标 | 现成机制 |
|---|---|
| 不内嵌工具目录 | `tools.tool_search.listing: off` |
| 减少常驻工具 | `tools.tool_search.defer: [...]` |
| 技能类别降级为仅名称 | `agent.coding_context: focus`（有平台/上下文门槛，见步骤 6） |
| 隐藏上下文引擎注入的 schema（如 lcm_*） | `agent.disabled_toolsets` 移除 `context_engine`（整体替换；有 auto-add 坑与行为代价，见配置语义坑） |
| 单次输出上限 | `char_limit`、结果落盘阈值 |

配置写入走 CLI，不要手改受保护的配置文件：

```bash
hermes -p <profile> config set <dotted.key> <value>
hermes -p <profile> config get <dotted.key>    # 回读确认
```

### 3. 一次改一项，同条件 A/B

两臂必须只差一个变量：同一进程、同一批原始工具定义、同一 profile，绕开配置加载与缓存。用显式配置对象装配，不要靠改环境变量：

```python
from tools.tool_search import ToolSearchConfig, assemble_tool_defs
raw = model_tools.get_tool_definitions(skip_tool_search_assembly=True)

def measure(**overrides):
    cfg = ToolSearchConfig.from_raw({"enabled": "auto", **overrides})
    res = assemble_tool_defs(raw, context_length=1_050_000, config=cfg)
    return len(json.dumps(res.tool_defs, ensure_ascii=False, separators=(",", ":")))
```

同时断言两臂的可见工具数、延迟工具数一致，否则比较不成立。

### 4. 验证可达性，不是"工具还在"

工具被延迟后，模型只能靠检索找到它。先比对注册集合（raw defs 的名字集），再按名逐个探测可达性：query 必须是工具名本身，不要用自然语言描述——v0.23.5 实测 cronjob_manage 用描述 query 零命中、按名命中；把未注册工具说成「注册了但检索不到」是误判。

```python
d = json.loads(model_tools.handle_function_call("tool_search", {"queries": [name]}, task_id=None))
hits = [h for r in d.get("results", []) for h in r.get("matches", [])]
```

`matches` 是工具名字符串列表，直接比对名字即可。未命中项必须区分两种原因：

- **真回归**：工具已注册但检索不到 → 必须修或回滚
- **本来就没注册**：当前环境没有该能力 → 不算回归，写清即可

### 5. 起干净的新会话做端到端实测

当前会话的残留上下文会掩盖问题。新会话要验证的是模型能否自己走完 **检索 → 描述 → 调用**：

```bash
hermes -p <临时profile> -z "请用 <被延迟的工具> 完成 <任务>。必须真的调用工具。"
```

然后从会话库读出真实调用序列，确认没有卡顿、重复搜索或误报工具不存在：

```python
con.execute("select role, tool_name, tool_calls from messages order by rowid")
```

临时 profile 会复制 `.env`，**验证完立即删除**。

### 6. 注意机制门槛

现成开关可能带前置条件，配置写了也可能不生效。例：技能索引降级要求 `agent.coding_context: focus` **且** `is_coding=true`。v0.23.5 实测：webui 平台 `is_coding=False`，cli/tui 为 `True`——同一份配置在不同平台结果不同。改动前先跑一次解析函数确认实际取值：

```python
from agent.coding_context import resolve_runtime_mode
m = resolve_runtime_mode(platform="webui", cwd=None)
print(m.is_coding, m.config_mode)   # 两个都为真才生效
```

也可以用 `prompt-size --platform <平台>` 直接对比不同平台的前缀体积。

### 7. 记录并留回滚

- 改前备份配置 + sha256，改后回读确认
- 报告只写可归因的收益，字符/字节/token/费用分开标注
- 明确"未覆盖"：提供商真实 token 计数、账单金额、长期主观体验
- 给出可执行的回滚命令

## 配置语义坑

- **`defer` 是整体替换，不是追加**。写入时必须把默认清单全部带上，否则静默丢失原有延迟项。改前先读出 `effective_defer_tools` 并完整合并。
- 关闭 `listing` 后，模型需要先检索一次才能看到延迟工具名；常用工具保持常驻，别一起延迟。
- 收益随延迟池大小变化：2026-10 实测，同一开关在 130 项延迟池上省 10,637 字符，在 55 项上只省 4,450。报告要注明当次延迟池规模。
- **部分 schema 在装配后注入，绕过 defer**：上下文引擎工具以 `enabled_toolsets` 含 `context_engine` 为门槛（`agent/agent_init.py` `_inject_context_engine_tools`）。隐藏走 `agent.disabled_toolsets`（全局抑制、最后生效，`hermes_cli/tools_config.py` `_get_platform_tools`）；`hermes tools disable context_engine` 对非默认引擎会被无条件加回。代价：agent 失去这些主动记忆检索工具。v0.23.5 离线验证了引擎仍可初始化，未验证完整压缩或摄取流程；若任务依赖主动检索，不把隐藏当作等价瘦身。
- **前缀改动会使 prompt 缓存失效**。工具集与系统提示词是缓存前缀的一部分：改动后旧缓存作废，在活跃会话中途切换还会破坏后续命中。收益要在缓存重建后核算；没有计费数据不下费用结论。

## 经验与教训

真实优化与评测提炼的正面打法（反面清单见下节「反模式」）。脱敏案例的完整思路与步骤见 [references/cases.md](references/cases.md)。

- **先找杠杆再动手**：两轮源码级微改动收效甚微，换现成配置开关后是数量级突破。动手前问两句：这是真凶吗？有现成开关吗？
- **体积收益 ≠ 费用收益**：缓存命中率是中间变量，前缀改动可能省了字符、丢了命中，账单不降反升。
- **约束封死有效路径就上报**：平台门槛让开关不生效时，请用户在「改源码 / 换目标 / 接受现状」间裁决，不硬做边角项。
- **测量口径决定结论**：字符/字节/token 分开标；消息条数 ≠ 上下文体积；探测进程插件池 ≠ live 会话。
- **方法给出 ≠ 方法执行**：可达性必须按名探测 + 注册核查；描述性 query 会制造假回归。

## 怎么评估收益

指标分三层：体积 → 行为 → 成本，缺哪层数据就不下哪层结论。采集命令、公式、缓存口径与报告模板见 [references/metrics.md](references/metrics.md)。

| 层 | 核心指标 | 判定 |
|---|---|---|
| 体积 | 常驻前缀字符数（紧凑口径）、各块占比、A/B 差值 | 收益 < 真凶 1/10 → 停手找真凶 |
| 行为 | 可见/延迟工具数、已注册项按名可达率、新会话检索→调用成功率 | 可达率 100%；真回归 → 修或回滚 |
| 成本 | 每请求输入 token、缓存命中率、账单 | 缓存重建后再比；无计费数据不下费用结论 |

统计纪律：一次一个变量；注明延迟池规模与探测上下文；n=1 是方向证据不是稳定结论；字符→token 只是量级粗估，精确值以提供商 usage 为准。

## 反模式

| 反模式 | 后果 |
|---|---|
| 不量就挑"看起来大"的项 | 差三个数量级，改了几百字符还以为是主要问题 |
| 给几百字符的改动配三重验证 + 独立审查 | 验证成本超过收益，制造"很努力"的假象 |
| 把调研的方向清单直接当待办 | 做完一个→验证→不采用→换下一个，循环到零交付 |
| 约束封死有效路径仍硬做边角项 | 应立刻上报"约束与目标互斥"，请用户二选一 |
| 用字节量当字符量 | 口径混用，前后数据对不上 |

## 交付

用户判断进展的标准是**有没有可用的东西落地**，不是验证做得多细。交付「一个能用的改动 + 前后数据 + 回滚命令」，不是「方向清单 + 验证报告」。

## 适用前提与验证状态

- 本 skill 的命令与模块仅适用于 Hermes Agent 宿主：`hermes -p <profile> prompt-size`、`config set/get`、`-z` 单次模式，以及 Python 中的 `model_tools`、`tools.tool_search`、`agent.coding_context` 均为 Hermes 内部命令与模块，不是公共稳定接口；各配置键（`tools.tool_search.*`、`agent.coding_context`）亦同。其他宿主没有这些入口，用等价手段测量常驻前缀，方法（先量、一次改一项、同条件 A/B、新会话实测）不变。
- 已在 Hermes v0.23.5（2026-11-30）实测：上述命令入口存在；单项工具排序、A/B 装配、可达性探测三段 Python 片段实际运行通过；步骤 6 的门槛取值为该版本实测。未验证：其他 Hermes 版本、其他宿主、步骤 5 的完整端到端流程。
- 换机或换版本先确认：用 `hermes --help` 与 `hermes -p <profile> prompt-size --help` 确认命令存在；模块导入与调用类探测（handle_function_call）都要用 `hermes --print-runtime-command` 给出的运行时命令（不要猜 venv 路径，也不要用安装目录 venv python 直接调——可能触发重拉 bootstrap 丢失依赖），在该解释器里确认模块可导入。
- 临时 profile 会复制凭据文件：只在用户授权下创建，验证后删除。
