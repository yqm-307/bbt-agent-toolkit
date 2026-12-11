# token-hud — Hermes 会话性能 HUD 插件

在 Hermes Desktop 的输入框控制条里显示 24 px 圆环和 TPS，悬停 0.5 秒展开详情，点击可锁定，点击空白或按 Esc 收起。

## 显示语义

| 元素 | 含义 |
|---|---|
| 圆环填充度 | 当前会话占用了多少模型上下文窗口，使用 Hermes 的上下文读数，不从调用用量反推 |
| 环内整数 | 当前会话累计缓存命中率 `cache_read / (cache_read + input)`，按百分比向上取整 |
| TPS 数字 | 近 10 次可测调用 `Σ output_tokens / Σ (api_duration − ttft)`——纯生成时间，不含首 token 等待 |
| TPS 颜色 | <30 红色，30 至不足 80 琥珀色，≥80 绿色；与主题文字色混合，降低饱和度 |

紧凑面板将累计用量和窗口组成分开。窗口只显示「系统上下文」和「对话历史」：系统提示词、工具定义、规则、技能索引、注入记忆等归入系统上下文。分项用 `≈` 标示估算；色块按估算占比分配，总填充度仍以宿主占用读数为准。虚线是配置估算的压缩阈值，不一定等于宿主实际触发点。

口径（固定）：

- TPS 只计生成时间：`api_duration − ttft`；生成时长不足 100ms 的调用（全缓冲输出等）不进 TPS 样本但 token 照常累计；非流式响应没有 TTFT，按全时长计。TTFT 已在面板单列，不重复计入 TPS——参考 oh-my-pi 状态栏收敛的 generation-only 方向
- TTFT = 首 chunk − 请求发出，取最近 ≤256 个样本的中位数
- 中断请求不计入完整用量
- 总消耗与宿主 `CanonicalUsage.total_tokens` 一致：prompt（input+cache_read+cache_write）+ output；reasoning 是 output 的一部分，不重复计入（单独字段可见）
- 恢复按 Hermes 的持久会话 ID 匹配，不用临时连接里的运行时 ID。刷新或切回同一会话时读回本地统计；分支使用新 ID，不继承父会话用量。宿主压缩若更换持久 ID，也视为新 ID，旧记录仍留在旧 ID 下。
- 当前会话空闲时读取 `session.context_breakdown`，生成中或该接口不可用时用 `focusedUsage` 的窗口读数，不猜分项。两者都没有窗口读数时留空；本地存档只恢复调用统计。
- 已知残余偏差（客户端拆不出来）：Hermes 主机的 `api_duration` 从 retry 循环外起算且不随重试重置，重试后成功的调用其失败尝试时间也计入分母，读数偏低——这是宿主计量问题，pi 的 provider 内部重试同理

## 宿主与前置条件

- 宿主：**Hermes Agent >= 0.22.5**（https://hermes-agent.nousresearch.com），Desktop 应用或使用同一 SDK 的 WebApp，加 gateway 插件系统。调用统计要求 SDK 提供 `focusedStoredSessionId`、`useQuery` 和 composer 扩展点；窗口读数依赖焦点会话用量，分项还要求网关支持 `session.context_breakdown`。
- 操作系统：在 WSL/Ubuntu 验证；运行时依赖仅限 Hermes。验证工具链：Python 3；HTTP 检查另需 FastAPI 与 httpx（Hermes 环境提供）；Node 用于 JS 语法检查。
- Hermes 需要启用 plugins 能力；Desktop 半边需要在 Settings → Plugins 中开启（统一包的 desktop 半边是 opt-in）。

## 安装与启用

把本目录放到目标 profile 的插件目录（可用 symlink 指回本仓，避免重复维护）。注意 `hermes plugins` 命令操作的是 `hermes` CLI 当前激活的 profile——用 `HERMES_HOME` 显式指定同一目标，避免启用错位置：

```bash
PROFILE_HOME=~/.hermes/profiles/<profile>
ln -s <repo>/plugins/hermes-agent/token-hud "$PROFILE_HOME/plugins/token-hud"
HERMES_HOME="$PROFILE_HOME" hermes plugins validate "$PROFILE_HOME/plugins/token-hud"
HERMES_HOME="$PROFILE_HOME" hermes plugins enable token-hud
```

Desktop 半边：打开 Desktop → Settings → Plugins，启用 token-hud。运行副本与开发工作树分开；如用 symlink 安装，不要直接在其目标工作树开发，宿主可能自动重载。更新 Python 半边要让承载该插件的进程重载；不要为开发验证重启正在服务的网关。

## 验证方法

```bash
# 聚合与持久化检查（标准库）
cd plugins/hermes-agent/token-hud
python3 -B tests/test_aggregation.py
python3 -B tests/test_persistence.py

# HTTP 快照契约（用 Hermes 的 Python 环境，或已有 FastAPI + httpx 的环境）
python3 -B tests/test_snapshot_api.py

# 插件清单与 desktop 面校验
hermes plugins validate .

# desktop/plugin.js 纯 ESM 语法检查（不允许 JSX 语法，需走 jsx()/jsxs()）
node --input-type=module --check < desktop/plugin.js
```

行为验证：在同一会话完成调用，检查圆环、命中率和详情，用宿主原生上下文面板核对窗口占用和分类；然后刷新、切到新分支、切回原会话。新分支首次调用前没有累计统计，但宿主可报告它继承的上下文；原会话统计恢复，分支首次调用只更新分支自己的计数。

在 WSL 用隔离的 Hermes profile 验证了快照跨进程读取、匿名请求拒绝、分支隔离，以及原生上下文接口的分类和 profile 拒绝。用 Chromium 和 WebApp SDK 对模拟会话验证了面板、生成时回退、压缩后刷新及会话切换。

## 未验证范围

- 未验证 macOS、原生 Linux、Windows 原生 Desktop、干净机器与旧版 SDK。未实测跨连接的远程 profile。

## 结构与边界

- `__init__.py` — hook 注册（pre/post_api_request、api_request_error、post_llm_call、session 生命周期，与 plugin.yaml 的 provides_hooks 一致），全部 fail-open，只读观察。
- `aggregation.py` — 纯聚合层：事件进 snapshot 出，无文件系统/网络依赖；仅用墙钟时间戳记会话活跃时间（用于时长显示与闲置回收），不进 token/TPS 等业务口径。
- `runtime.py` — 内存 registry（闲置 1h 会话从内存驱逐，磁盘保留可复活）+ 持久化（`$HERMES_HOME/plugin-data/token-hud/<hash>.json`，每完成一次 API 调用原子写入一次——成功与失败路径同样落盘——end/finalize 与驱逐前强制落盘、删除会话时清理）+ 事件桥推送 `plugin.token-hud.stats.update` + 压缩阈值解析（读 `$HERMES_HOME/config.yaml` 的 compression 节，复刻宿主最长匹配规则，30s 缓存）。
- `dashboard/plugin_api.py` — `GET /api/plugins/token-hud/snapshot?session_id=<持久会话ID>` 读取当前 profile 的本地存档，不缓存另一个进程的旧副本。缺少或传入空 ID 返回 422；未采样返回空快照；存档不可读返回 503。
- `desktop/plugin.js` — SDK Popover 与共享查询缓存。累计统计按持久会话 ID 取存档，事件触发重读，5 秒轮询兜底；同会话的临时读取错误保留上一份有效统计。上下文用运行时会话 ID 走活动网关，只在当前连接的活动 profile 查询分项，不轮询。没有持久会话 ID 不显示 HUD；跨连接不发请求，没标记归属的会话只读当前 profile。
- `tests/test_aggregation.py` — 聚合层单元检查。
- `tests/test_persistence.py` — 持久化验收：冷启动读恢复、删除/归档契约、全量 reset 扫盘、全量 reset 与在途写互斥（真实线程屏障）、驱逐写失败不丢内存、驱逐 flush 后活动不驱逐、删除后事件从零开始、驱逐后经 `_mutate_live` 恢复补记、存档严格校验。
- `tests/test_snapshot_api.py` — 成功调用落盘后立即可读、分支独立、旧归档兼容、空会话和坏存档的 HTTP 契约。

安全边界：后端用公开 hook 观察调用，前端用 SDK 读取会话上下文计数。不改 core，不读取上下文文件正文，不存 prompt/response/tool payload。

本地存档位于 `$HERMES_HOME/plugin-data/token-hud/<sha256[:32]>.json`：包含会话 ID、模型和 provider 标识、活动时间戳、计数与耗时、最近一次调用的 token 组成和窗口容量、TPS/TTFT 样本。不含消息内容，也不存无法归属的 `unknown` 桶。软归档保留存档，删除会话时由 hook 清理。

已有 JSON 格式向后兼容，写入用临时文件原子替换。每个 profile 的同一会话仍假设只有一个写进程；HTTP 读进程可独立运行。分片锁与删除墓碑只在同一进程内生效，不协调跨进程写入或 reset。写盘失败不会中断会话，渲染继续使用最后成功写入的快照。

## 署名与许可

后端架构模式（fail-open hook 包装、固定模块名共享 runtime、事件桥推送）参考 MIT 许可的 [hermes-perf-hud](https://github.com/g3org3yo/hermes-perf-hud)（Georgios Kaukas），许可证文本见 `LICENSE-perf-hud`——该文件仅覆盖借用部分。本插件新增代码的许可证随宿主仓库整体而定，在仓库确定整体许可前不单独声明。
