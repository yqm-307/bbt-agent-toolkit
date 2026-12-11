# token-hud — Hermes 会话性能 HUD 插件

在 Hermes Desktop 的 composer（输入框）控制条里常驻一个 28px 环形指示器 + TPS 读数，悬停展开详情面板。

## 显示语义

| 元素 | 含义 |
|---|---|
| 环填充度 | 会话整体缓存命中率 `cache_read / (cache_read + input)` |
| 环内整数 | 命中率向上取整，最大 100 |
| 环颜色 | 命中率 ≥50% 绿色，<50% 黄色，无数据时中性灰 |
| TPS 数字 | 近 10 次可测调用 `Σ output_tokens / Σ (api_duration − ttft)`——纯生成时间，不含首 token 等待 |
| TPS 颜色 | <30 红，30–80 黄，>80 绿 |

面板（悬停 0.5s 展开，点击锁定，点击空白/再点环收起）：总消耗 / 输入 / 输出 / 缓存 / 调用数 / 时长摘要、TPS/TTFT/命中率水位条、逐次 TPS 趋势、上下文窗口条（最近一次调用的 token 组成 + 压缩阈值虚线）、口径脚注。

口径（固定）：

- TPS 只计生成时间：`api_duration − ttft`；生成时长不足 100ms 的调用（全缓冲输出等）不进 TPS 样本但 token 照常累计；非流式响应没有 TTFT，按全时长计。TTFT 已在面板单列，不重复计入 TPS——参考 oh-my-pi 状态栏收敛的 generation-only 方向
- TTFT = 首 chunk − 请求发出，取最近 ≤256 个样本的中位数
- 中断请求不计入完整用量
- 总消耗与宿主 `CanonicalUsage.total_tokens` 一致：prompt（input+cache_read+cache_write）+ output；reasoning 是 output 的一部分，不重复计入（单独字段可见）
- 跨会话回顾归外部观测层，本插件只服务当前会话
- 已知残余偏差（客户端拆不出来）：Hermes 主机的 `api_duration` 从 retry 循环外起算且不随重试重置，重试后成功的调用其失败尝试时间也计入分母，读数偏低——这是宿主计量问题，pi 的 provider 内部重试同理

## 宿主与前置条件

- 宿主：**Hermes Agent >= 0.22.5**（https://hermes-agent.nousresearch.com），Desktop 应用 + gateway 插件系统。
- 操作系统：作者在 WSL/Ubuntu 验证；依赖仅限 Hermes 自身能力，无额外系统依赖。验证工具链：Python 3（标准库）+ Node（仅语法检查）。
- Hermes 需要启用 plugins 能力；Desktop 半边需要在 Settings → Plugins 中开启（统一包的 desktop 半边是 opt-in）。

## 安装与启用

把本目录放到目标 profile 的插件目录（可用 symlink 指回本仓，避免重复维护）。注意 `hermes plugins` 命令操作的是 `hermes` CLI 当前激活的 profile——用 `HERMES_HOME` 显式指定同一目标，避免启用错位置：

```bash
PROFILE_HOME=~/.hermes/profiles/<profile>
ln -s <repo>/plugins/hermes-agent/token-hud "$PROFILE_HOME/plugins/token-hud"
HERMES_HOME="$PROFILE_HOME" hermes plugins validate "$PROFILE_HOME/plugins/token-hud"
HERMES_HOME="$PROFILE_HOME" hermes plugins enable token-hud
```

Desktop 半边：打开 Desktop → Settings → Plugins，启用 token-hud；改动 `desktop/plugin.js` 后热加载即时生效。Python 半边改动需要 `hermes plugins disable/enable token-hud` 让 gateway 重载（已 wire 的平台 hook 要等 gateway 重启彻底换血）。

## 验证方法

```bash
# 聚合层单元检查（无外部依赖）
cd plugins/hermes-agent/token-hud && python3 tests/test_aggregation.py

# 插件清单与 desktop 面校验
hermes plugins validate <plugin-dir>

# desktop/plugin.js 纯 ESM 语法检查（不允许 JSX 语法，需走 jsx()/jsxs()）
node --experimental-vm-modules -e "
const vm=require('node:vm'),fs=require('fs')
new vm.SourceTextModule(fs.readFileSync('desktop/plugin.js','utf8'),{identifier:'plugin.js'})
console.log('ESM parse OK')"
```

行为验证：在 Desktop 发起一次对话后，环内出现命中率数字、TPS 读数更新；悬停 0.5s 面板从环上方展开。

## 未验证范围

- 未在 macOS / 原生 Linux / Windows 原生桌面验证（仅 WSL dev 环境）。
- 会话归属策略：无焦点会话时 HUD 不展示；无法归属的 `unknown` 样本不用于补充任何会话。展示数据严格按 `session_id` 匹配，切换会话时全部状态重挂载。
- 压缩阈值虚线是配置估算（ratio×window 与 token 上限取小），不含宿主小窗口地板与 max_tokens 修正，可能与真实触发点有偏差。
- 持久化只覆盖计数器（token 数、时长、TTFT/TPS 样本、逐次历史），不含任何 payload；`unknown` 桶不落盘。

## 结构与边界

- `__init__.py` — hook 注册（pre/post_api_request、api_request_error、post_llm_call、session 生命周期，与 plugin.yaml 的 provides_hooks 一致），全部 fail-open，只读观察。
- `aggregation.py` — 纯聚合层：事件进 snapshot 出，无文件系统/网络依赖；仅用墙钟时间戳记会话活跃时间（用于时长显示与闲置回收），不进 token/TPS 等业务口径。
- `runtime.py` — 内存 registry（闲置 1h 会话从内存驱逐，磁盘保留可复活）+ 持久化（`$HERMES_HOME/plugin-data/token-hud/<hash>.json`，每完成一次 API 调用原子写入一次——成功与失败路径同样落盘——end/finalize 与驱逐前强制落盘、删除会话时清理）+ 事件桥推送 `plugin.token-hud.stats.update` + 压缩阈值解析（读 `$HERMES_HOME/config.yaml` 的 compression 节，复刻宿主最长匹配规则，30s 缓存）。
- `dashboard/plugin_api.py` — `/api/plugins/token-hud/snapshot` 首屏快照。
- `desktop/plugin.js` — composer HUD：SDK Popover（portal 渲染，绕开 composer 卡片 overflow:hidden 裁剪），事件驱动 + 5s 快照轮询兜底；快照严格按 session_id 归属。
- `tests/test_aggregation.py` — 聚合层单元检查。
- `tests/test_persistence.py` — 持久化验收：冷启动读恢复、删除/归档契约、全量 reset 扫盘、全量 reset 与在途写互斥（真实线程屏障）、驱逐写失败不丢内存、驱逐 flush 后活动不驱逐、删除后事件从零开始、驱逐后经 `_mutate_live` 恢复补记、存档严格校验。

安全边界：只读公开 hook，不修改 core，不存 prompt/response/tool payload。

磁盘真实落盘内容（`$HERMES_HOME/plugin-data/token-hud/<sha256[:32]>.json`）：明文 session id、model/provider 标识、活动时间戳、token/毫秒计数器与逐次 TPS/TTFT 样本——即面板展示的全部数值，不含任何消息内容。文件名哈希化、写入原子化（唯一临时文件+rename）、存档带版本号与严格字段校验（无效整条丢弃，杂散键不进内存）。一致性收敛于单一咽喉点：aggregate() 在同一个 64 分片写锁持有内完成墓碑检查、磁盘恢复与创建发布（锁序：分片锁 → registry 锁），读路径走同一规则但从不创建空对象；驱逐的 flush+提交也在同一锁持有内，变更要么进入提取要么阻止驱逐；删除走进程内墓碑（上限 256，超出后陈旧 hook 复活是已记录的 ceiling），墓碑覆盖 unlink 失败反例；reset（单会话或全量）语义是清零后继续计量，与删除严格区分，全量 reset 持全部分片锁完成清空+扫盘；单会话 reset 的 mutation 代次前进不回零（全量 reset 后是全新对象，身份由 registry 引用比对保证）。unknown 桶不落盘，其创建只受 registry 锁保护。写盘失败时 hook 静默降级为内存态，不影响会话（驱逐时写失败则保留内存副本，不丢最新状态）；删除/清空会话时文件同步删除（软归档不删），删除失败会在 reset 响应或 stderr 留痕。单写者假设：同一 profile 一个 gateway 进程——跨进程并发写是 last-writer-wins，不做互斥。

## 署名与许可

后端架构模式（fail-open hook 包装、固定模块名共享 runtime、事件桥推送）参考 MIT 许可的 [hermes-perf-hud](https://github.com/g3org3yo/hermes-perf-hud)（Georgios Kaukas），许可证文本见 `LICENSE-perf-hud`——该文件仅覆盖借用部分。本插件新增代码的许可证随宿主仓库整体而定，在仓库确定整体许可前不单独声明。
