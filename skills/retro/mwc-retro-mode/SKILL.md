---
name: mwc-retro-mode
description: "Use when 会话结束或阶段收尾后，需要统一复盘、诊断编码环境摩擦、记录踩坑现场、沉淀经验或根治重复错误；按场景自动路由至同域原子技能（mwc-bad-case、mwc-reflect、mwc-correct）或内置 playbook，意图不清时先询问用户确认再执行。触发词：retro-mode、复盘模式、环境体检、整体复盘、总结踩坑、mwc-retro-mode。"
related_skills: [mwc-bad-case, mwc-reflect, mwc-correct, mwc-prompt-clean]
---

# mwc-retro-mode — 复盘、诊断与吸纳聚合入口

`skills/retro/` 域的唯一聚合入口：根据当前场景与用户提示，自动路由到合适的同域原子技能或内置编排 playbook；意图不清时先向用户确认，不擅自全量跑完所有流程，也不越权修改仓库或记忆。

## 伴生技能与路径解析

同域原子技能位于同级兄弟目录 `../<name>/SKILL.md`（在平铺安装到宿主技能扫描根时同样成立），也可直接复用宿主已加载的同名 skill。

- `mwc-bad-case`：`../mwc-bad-case/SKILL.md`（记录坏体验与纠偏现场至 SQLite，不分析、不改规则）
- `mwc-reflect`：`../mwc-reflect/SKILL.md`（提炼六个月后仍成立的单会话经验至已有 skill / 角色 prompt / 规范 / 长期记忆）
- `mwc-correct`：`../mwc-correct/SKILL.md`（跨会话同错 ≥ 2 次时按架构→类型→lint/CI→测试→文档 5 层根治，并驱动 bad case 状态流转）
- 跨域联动：`mwc-prompt-clean`（留在 `skills/mwc/`，提示词冗余、冲突或实测 no-op 时按名转交）

**缺失降级**：若当前环境未安装某个目标伴生技能，**不要假报已执行该技能**——先如实报告缺少哪个伴生技能，再基于本次已核实的轨迹证据直接给出对应的问题清单、原因与建议落点，留给用户后续处理。

## 场景意图路由

先结合用户指令与当前会话上下文判断落点；命中单一明确意图时直接读入目标文件并按其规则执行：

| 用户场景与意图 | 路由目标 | 默认是否写入 |
|---|---|---|
| 只记录本次踩坑、坏体验或纠偏现场 | 读 `../mwc-bad-case/SKILL.md` | 按其规则写 SQLite |
| 体检单次编码/排障会话的工程环境摩擦（哪怕零报错、零 bad case） | 读 [playbooks/env-retro.md](playbooks/env-retro.md) | 否（只读诊断排序） |
| 提炼本会话学到的可复用经验并沉淀到已有落点 | 读 `../mwc-reflect/SKILL.md` | 先出清单，采纳后写 |
| 根治跨会话反复出现的错误、加 lint/检查或处理最近 bad case 队列 | 读 `../mwc-correct/SKILL.md` | 核实归并并经确认后改 |
| 整体复盘一次会话（联合扫描现场、环境摩擦、经验与重复错，统一排序再勾选吸纳） | 读 [playbooks/full-retro.md](playbooks/full-retro.md) | 先出总表，勾选后分流 |
| 明确清理某份提示词/规则文件的冗余、冲突或实测 no-op | 联动 `mwc-prompt-clean` | 按其规则先出清单 |

## 意图不清时先问用户

当用户仅说「复盘一下」「总结一下这次」或同时触发多个方向而未明说目的时，**停下来问一次，不要硬猜或一口气执行所有子流程**：

1. 快速瞄一眼当前会话属于哪种现场（例如：偏编码/排障、曾被多次纠偏、还是跑出一条清晰经验）。
2. 给出最贴合的 2–3 个具体选项（每项一句话说明做什么、是否改文件或写台账），请用户回复选择后再加载对应目标执行。

## 共用纪律与边界

- **锚定真实轨迹，不脑补**：所有发现必须基于可读回的会话消息、工具调用序列、仓库状态、git 历史或 bad case 台账。历史已被压缩或读不到工具明细时，如实标明覆盖范围与缺口，不用压缩摘要冒充完整调用轨迹。
- **诊断默认只读，吸纳须经确认**：发现与排序阶段不改代码、配置、提示词、数据库或长期记忆；进入具体落地阶段时，严格遵守目标原子技能的确认条款与所在仓库的受保护文件/独立审查门禁。
- **不越权提交与推送**：改动停在工作区或当前分支，不自动 commit、push 或开 PR。

## 适配与验证

- 适用宿主：支持读取同级相对路径或按名调用伴生 skill 的 agent 宿主；纯提示词入口，不依赖特定宿主的隐藏字段或脚本（SQLite 存储仅在路由到 `mwc-bad-case` 时由其自带脚本承担）。
- 域内维护与宿主侧隐藏约定见同域说明文档；聚焦判定场景见 [tests/scenarios.md](tests/scenarios.md)。未在真实多宿主长会话中实测跨工具轨迹自动诊断效果。
- 来源与参考：聚合入口与 `playbooks/` 分层架构参考自 `cursor/plugins/pstack`（MIT License, Copyright (c) 2026 Lauren Tan）的 `poteto-mode`；`playbooks/env-retro.md` 的 6 维环境诊断与实现/审查角色分流参考自 `mattpocock/skills`（MIT License, Copyright (c) 2026 Matt Pocock）的 `skills/engineering/retro/SKILL.md`，均结合本仓规范做宿主无关化与中文工程语境设计。
