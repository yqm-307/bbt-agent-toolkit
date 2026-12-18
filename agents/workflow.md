# 长程任务的多智能体工作流

本路径保留为跨仓库兼容入口；完整且可按需触发的编排与协作正文已收口至唯一真源：

- **唯一操作真源**：[orchestrator-team-loop](../skills/workflow/orchestrator-team-loop/SKILL.md)（保护编排者注意力、成本取舍、Spec 驱动与并发边界、写测审闭环）
- **反模式与工作包粒度**：[anti-patterns.md](../skills/workflow/orchestrator-team-loop/references/anti-patterns.md)

## 角色映射速览

各协作身份的正文见同目录子路径（仅顶层编排者加载 `orchestrator-team-loop`，各角色专注于自身切片，不递归转派）：

| 角色 | 身份入口 | 在闭环中的核心职责 |
|---|---|---|
| 设计 | [architect](architect/AGENTS.md) | 调研现状、收敛架构与冻结接口契约 |
| 开发 | [engineer](engineer/AGENTS.md) | 依据 Spec 在隔离工作区内连续实现、自测与定向修复 |
| 测试 | [qa](qa/AGENTS.md) | 依据契约独立设计与运行验证、补充反向与边界负例 |
| 审查 | [reviewer](reviewer/AGENTS.md) | 只读核验一手 diff 与复现探针，给出分级意见与增量复核 |

> 无角色分工的批量同构处理或多点只读调研扇出见 [swarm-mode](../skills/workflow/swarm-mode/SKILL.md)；分支自治边界与主干合入门禁按目标仓库自身规范执行。
