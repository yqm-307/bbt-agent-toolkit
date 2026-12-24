---
name: clock
description: "Use when waiting on long-running commands, setting a timed check-in/wakeup, or coordinating non-blocking parallel work across AGY and Hermes without polling loops or bare background bash sleep timers."
related_skills: []
---

# clock — 跨宿主异步等待与定时唤醒

把「等结果 / 到点回看」交给宿主原生异步机制，立即腾出当前回合并行推进无依赖工作。**严禁**用裸后台 bash `sleep` 模拟定时器，**严禁**无变化高频 `poll` 空转。

## 1. 场景判别

先判断眼前等待属于哪一类，再选路由：

- **有界长任务（会自然退出）**：构建、测试、CI 检查、批量导出、远程任务等待。
- **纯定时唤醒 / 延迟回看**：等外部审核/对方回复、过 N 分钟再看状态、周期巡检。
- **常驻服务 / 守护进程（不自然退出）**：本地 dev server、file watcher、隧道——单独做就绪探测，不等待退出。

## 2. 宿主原生路由矩阵

按当前宿主、会话类型及**当轮实际可见的工具**查表（缺少某一工具时仅降级对应场景，不为此擅自申请/增加工具权限）：

| 场景 | AGY | Hermes 交互会话（桌面 / WebApp 网关） | Hermes 无状态 / 有限回合（Kanban worker、`-z`、cron） |
|---|---|---|---|
| 有界长任务并行等待 | `run_command` 设较小 `WaitMsBeforeAsync` 转后台，并设 `NotificationTimeoutSeconds` 兜底提醒；收到完成/超时通知再处理 | `terminal(background=true, notify=true)`（旧别名 `notify_on_complete` 仍兼容，优先用 `notify`；`notify` 仅能与 `background=true` 同传）；需要中途进度心跳时加 `heartbeat=N`（最小 60 秒，隐含 `notify=true`）。不要反复 `poll` | 默认执行 `terminal(background=true)` 后立刻并行做无依赖工作，回合结束前**无条件**对本次 `session_id` 执行有界 `process_manage(action='wait', session_id=..., timeout=<不超过剩余预算>)` 收口；仅当显式传入 `notify=true` 且返回值确实包含 `completion_delivery` 时，才可做完无依赖工作后结束回合等待宿主自动收口，不假设回合结束后还能跨回合异步唤醒 |
| 纯定时唤醒 / 延迟回看 | `schedule(DurationSeconds=..., Prompt=...)`；若等的是子代理或后台任务消息，同时设 `TimerCondition`（`'any'` 或发送方 ID）提前取消；周期任务用 `CronExpression`；取消用 `manage_task` | 若可见 `cronjob`，使用 `cronjob(action='create', schedule='in 30m', prompt=...)` 创建一次性定时任务（优先用相对时长 `in Nm/Nh`，不要手算绝对时间戳）；周期任务用 cron 表达式或 `every ...`。**`cronjob` 在全新独立会话运行、不携带当前聊天上下文**，prompt 须自包含（仅传必要的非敏感任务标识、检查入口、授权边界与投递目标），不可视为恢复当前回合；失效时用 `cronjob(action='remove', job_id=...)` 取消。仅极短固定等待（几秒内）才在前台 `sleep`，不放后台 | **不支持跨回合异步定时唤醒**。仅能在当前回合内按总预算有界 `wait`，或交回上层调度器 / Kanban 依赖挂起 |
| 常驻服务 / 守护进程 | `run_command(IsDaemon=true, WaitMsBeforeAsync=500)` 启动，另做一次就绪健康检查；**不设** `NotificationTimeoutSeconds` | `terminal(background=true)`（不设 `notify`、`heartbeat`），另做一次就绪健康检查；如需在日志命中就绪字样时触发低频信号提醒，可用 `notify=['pattern']`（旧别名 `watch_patterns`；受限流与生命周期约束，非严格 exactly-once，收到后仍须核验服务状态）。子代理需把存活进程转交父代理时用 `process_manage(action='handoff', session_id=..., data='<一句话用途>')` | 同左，但回合结束前必须明确清理或转交，不留孤儿进程 |

## 3. 并行执行模板

启动异步任务或定时器后，按三步推进：

1. **发车并记预算**：记录任务 ID / `session_id` / 定时器 ID、预期退出条件、**任务总等待预算**（区别于单次 `wait` 的 `timeout`）。
2. **立刻做无依赖工作**：并行完成代码阅读、文档梳理、其他独立子任务或前置检查；只有在所有无依赖事项都做完、或依赖异步结果才能继续时才停下等待。
3. **回调收口与超时停止**：
   - 宿主推送通知后，一次性读取必要退出码/日志摘要（优先日志尾或失败段，不反复 `poll`）。
   - 单次 `wait` 超时不代表进程已退出，每次续等不得超过剩余总预算。**总预算耗尽后硬停止续等**：做一次必要的日志/状态核查（`process_manage(action='log')` / `manage_task(Action='status')`），对自己拥有且已获授权的进程执行终止清理，否则记录句柄与未完成状态交回上层；**不要**把等待超时报为任务失败或已完成。
   - 目标结果提前到达时，显式取消冗余定时器：AGY 若未设 `TimerCondition` 用 `manage_task(Action='kill', TaskId=...)`；Hermes 一次性定时任务用 `cronjob(action='remove', job_id=...)`。

## 4. 硬禁令与边界

- **禁止裸后台 bash `sleep` 当计时器**：AGY 宿主明确禁止；Hermes 中不仅占用子进程与状态记录，且在无状态后台回合结束后不会触发异步唤醒，甚至可能被回收。
- **禁止无变化轮询**：不要在没有新信号时循环调用 `poll`、`sleep` 或重复查状态；连续两次查看无实质进展时，先核查句柄是否仍存活或是否漏传通知参数。
- **不以「通知」替代核验**：收到完成事件或信号提醒后仍需核对真实退出码与关键输出，退出 0 不自动等于业务通过。
- **取消与清理**：不再需要后台任务或定时器时显式终止/取消，避免无意义唤醒或端口/锁残留。

## 5. 适配与验证

- **适用宿主**：AGY、Hermes（桌面/WebApp 交互会话及有限/无状态后台回合）；不依赖额外脚本、daemon 或外部包。
- **前置条件**：按第 2 节所需场景核对当轮**实际可见工具**（AGY：`run_command`、`schedule`、`manage_task`；Hermes：后台等待需 `terminal`/`process_manage`，定时唤醒另需 `cronjob`）。缺少 `cronjob` 时仅降级定时场景，不影响后台并行与有界等待。
- **使用入口**：按 Skill 名 `clock` 加载；扫描 `skills/agent-tools/`（或 `skills/`）的宿主自动发现，按单项路径挂载技能的 profile 需将 `skills/agent-tools/clock` 加入其 `skills.external_dirs`。
- **验证方法**：纯提示词 Skill，使用 `python3 tools/prompt-health/prompt_health.py --root . --lint-skills`、`python3 -I tools/check-docs/check_docs.py --root skills/agent-tools/clock` 与 `git diff --check` 校验元数据唯一性、引用完整性与空白；对照第 2 节三类宿主核查无裸 `sleep` 建议、无不可达分支、无无状态续唤醒误导。
- **未验证范围**：未在真实多轮生产会话中做改造前后 `poll` 次数 A/B 实测；未验证 Codex / OpenCode / dsh 的定时唤醒工具语义（按需另行查证补充，不套用本表参数名）。
