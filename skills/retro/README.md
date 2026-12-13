# skills/retro — 复盘、诊断与踩坑沉淀能力域

本目录收纳「事后复盘、过程摩擦力诊断、坏体验记录、经验沉淀与重复错误根治」这一类高共性技能，同时作为本仓 **「能力域 + `mwc-<domain>-mode` 聚合入口」** 组织方式的首个落地样板。

## 域内成员

| 技能 | 角色 | 形态 | 说明 |
|---|---|---|---|
| [mwc-retro-mode](mwc-retro-mode/SKILL.md) | 聚合路由入口 | 入口 + `playbooks/` | 按场景自动路由至同域原子技能或内置编排（`env-retro.md` 6 维环境体检、`full-retro.md` 联合复盘）；意图不清先问用户 |
| [mwc-bad-case](mwc-bad-case/SKILL.md) | 原子技能（记现场） | 提示词 + SQLite 脚本 | 记录坏体验与纠偏事实至 SQLite 台账；也供 `mwc-chat-end` 收尾自动扫描调用 |
| [mwc-reflect](mwc-reflect/SKILL.md) | 原子技能（提经验） | 提示词 + 方法参考 | 从单次会话提炼六个月后仍成立的原则，定点落至已有 skill、角色 prompt、规范或长期记忆 |
| [mwc-correct](mwc-correct/SKILL.md) | 原子技能（硬根治） | 提示词 | 同类错误跨会话出现 ≥ 2 次时按架构→类型→lint/CI→测试→文档 5 层根治，并维护 bad case 状态流转 |

跨域联动：提示词快速精简与深度降噪技能 [`mwc-prompt-clean`](../mwc/mwc-prompt-clean/SKILL.md) 因其同时服务于日常提示词写作期，继续留在 `skills/mwc/`，由 `mwc-retro-mode` 在发现常驻指令膨胀、冲突或实测 no-op 时按名联动。

## 维护与扩展规则

后续扩充本域或将同一模式推广到其他大类时，统一遵守以下约定：

1. **严守两层目录结构**：所有独立技能必须放在 `skills/<domain>/<skill-name>/SKILL.md`，不新增第三层族目录，保证与仓库 `AGENTS.md` §2、`tools/prompt-health --lint-skills` 及跨宿主平铺安装路径一致。
2. **一域至多一个聚合入口（`mwc-<domain>-mode`）**：
   - 只在 `mode` 内触发、无需独立斜杠命令的多步编排或纯诊断流程，放入 `mwc-<domain>-mode/playbooks/`，跨宿主保持零顶层菜单噪音。
   - 需要保留脚本、独立高频触发或被外部技能直调的原子能力，作为同级兄弟目录 `skills/<domain>/<skill-name>/` 独立成包。
3. **聚合入口路由与澄清契约**：
   - `mode` 通过同级相对路径 `../<name>/SKILL.md`（或宿主已加载同名 skill）按需读入原子技能，并在 `related_skills` 完整声明所有伴生技能。
   - 场景明确时一步直达；意图模糊或同时命中多项时必须先给 2–3 个清晰选项请用户确认，禁止默认把所有子流程一次全跑。
   - 必须定义伴生技能缺失时的降级行为，不得假报已执行缺失技能。
   - 主文体积保持精炼（控制在 `prompt-health` 15 KB 警告阈值以内），重流程下沉到 `playbooks/` 或 `references/`。
4. **公开仓保原名，宿主隐藏归适配层**：
   - 公开仓库中的原子技能**保持干净原名，不加 `private-` 前缀，不硬编码特定宿主的隐藏 frontmatter**，以免破坏跨技能引用与可迁移性。
   - 使用者在本机接入宿主时，如希望在日常菜单或常驻索引中只看到 `mwc-retro-mode`、把底层原子技能默认藏起，按宿主能力在本地适配层处理：
     - 支持手动触发限制的宿主（如 Cursor、Claude Code、Codex）：在本地投影或适配配置中限制原子技能的自动调用；
     - 全量平铺扫描目录的宿主：仅将 `mwc-retro-mode` 软链至自动发现扫描目录（使实路径的同级兄弟目录 `../<name>/SKILL.md` 留在非自动扫描路径内，前提是宿主按实路径定位技能目录），或在支持前缀隐藏/忽略的宿主中由本地投影层加私有前缀。
5. **新增或迁入子能力检查清单**：
   - 确认 `name` 与目录同名、全仓唯一、`description` 以 `Use when ` 开头；
   - 同步更新 `mwc-retro-mode/SKILL.md` 路由表与 `related_skills`、本 `README.md`、根 `README.md` 及对应 `tests/scenarios.md`；
   - 执行 `python3 tools/prompt-health/prompt_health.py --root . --lint-skills`、`--gate --verbose` 与 `python3 -I tools/check-docs/check_docs.py --root .` 验证零新增告警与断链。

## 迁址与来源说明

- **本机软链同步提示**：`mwc-bad-case`、`mwc-reflect`、`mwc-correct` 已从 `skills/mwc/` 迁至 `skills/retro/`，技能名与脚本接口不变；若本机宿主存在直接指向旧物理路径 `skills/mwc/mwc-{bad-case,reflect,correct}` 的软链，请在同步本仓后更新指向新路径。
- **上游参考**：`mwc-retro-mode` 的「聚合入口 + `playbooks/` + 同级兄弟技能按相对路径加载」架构参考自 `cursor/plugins/pstack`（MIT License, Copyright (c) 2026 Lauren Tan）的 `poteto-mode`；`playbooks/env-retro.md` 的 6 维编码环境摩擦力体检与实现/审查角色分流视角参考自 `mattpocock/skills`（MIT License, Copyright (c) 2026 Matt Pocock）的 `skills/engineering/retro/SKILL.md`，均结合本仓规范做宿主无关化与中文工程语境设计。
