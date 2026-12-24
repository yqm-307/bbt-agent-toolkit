# 接口与契约

<a id="caller-decisions"></a>
## 不隐藏会改变下一步的事实

从调用者动作倒推契约：结果、错误、状态、副作用及顺序是否改变重试、补偿、对账或资源管理？会，就明确进结果、状态或通知；内部恢复不改变承诺时才隐藏过程。查询不改可观察状态，但外部状态会变，重排前核对读的时机。若需要原子性，保留 `take`、比较并交换、取或创建等组合操作，不拆成有竞争窗口的读和写。

例：队列初始 `[A, B]`，`peek` 返回 `A` 后长度仍为 2，再 `peek` 仍是 `A`；`take` 同样返回 `A`，但长度变为 1，下一次读到 `B`。仅验「返回 A」不能区分查询和消费。名称见 [函数动词](../naming.md#function-verbs)，部分结果见 [失败与重试](04-failure-and-errors.md#retry)。

<a id="defaults"></a>
## 默认值由策略层选，破坏性后果要求显式选择

大多数消费者都传同一安全选项，就在拥有策略处默认；下层工厂接收已选值，不自己再设一份旧容量。若省略会删除、覆盖、收费或外发，不给破坏性默认，要求显式选择。输入默认按已发布契约拒绝无效值并给定位信息；只有不可控的上游确有可识别、仍适用的变体且拒绝代价更高时，才在边界明确归一，保留必要诊断，不静默把无效输入改成另一种意图。

只在参数确实缺省时使用默认值。`0`、`false` 或空字符串若是合法值，不能用真假判断把它们和「未提供」合并。例如重试次数传 `0` 就不重试，省略才读取默认次数。

<a id="evolution"></a>
## 变更前查依赖，迁移到能退场为止

区分三类行为：**已承诺**的守契约；**虽未承诺但已被依赖**的按兼容问题处理；**有意未保证**的可以设计成不诱导依赖，但直接打散已有顺序也可能破坏消费者。错误文本、顺序、时序与副作用都可能可观察；无法确认消费者时，不用「仓内无调用」代替证据。

- **一次可控变更**：能列全调用点、同步切换且不涉及持久数据或外部协议，就直接改，不留空壳。用户或部署不能同步切换时采用分阶段迁移。
- **对外入口**：先加新入口，再迁移和观测旧入口使用情况，满足通知期与消费者退场条件后才收缩。旧入口适配只在保留旧语义时委托；多提供、少要求相对易兼容，但增加能力也要核旧消费行为。按项目版本策略记录实际破坏。
- **持久数据**：需要并行迁移时，让新旧写入一致，回填并核对，再切读、切写、删旧；按实际切换点定义回滚及数据后果。读、写、回填未对齐或回滚仍需旧数据，就没到删除条件。

## 出处与核验

下列为既有来源核验，未重核；本页示意未运行。旧接口示例记录过 Python 3.14.9 运行与 Node 26 直接执行 TypeScript（不检查类型），迁移旧例的弃用警告曾用 Python 3.14 核对，均未重跑。

| # | 论断 | 出处 | 状态 |
|---|---|---|---|
| 1 | Hyrum 定律:可观察行为皆被依赖,与承诺无关 | Hyrum Wright, Hyrum's Law, https://www.hyrumslaw.com/;Winters 等, Software Engineering at Google 第1章, https://abseil.io/resources/swe-book/html/ch01.html | 已核 |
| 2 | 主动随机化迭代顺序防依赖;随机化也会被依赖 | Software Engineering at Google 第1章(同上) | 已核 |
| 3 | CQS 由 Meyer 提出:查询无副作用,命令改状态不返回;pop 属例外 | Martin Fowler, CommandQuerySeparation, https://martinfowler.com/bliki/CommandQuerySeparation.html | 已核 |
| 4 | Postel 原话 | J. Postel, RFC 761 §2.10, https://www.rfc-editor.org/rfc/rfc761.txt | 已核 |
| 5 | 宽容使错误固化、迫使他人继续宽容 | IAB, RFC 9413 §4.1, https://www.rfc-editor.org/rfc/rfc9413.html | 已核 |
| 6 | 破坏=多要求或少提供;安全方向=多提供或少要求;新旧共存 | Rich Hickey, Spec-ulation, Clojure/conj 2016,讲稿转录 https://github.com/matthiasn/talk-transcripts/blob/master/Hickey_Rich/Spec_ulation.md | 已核 |
| 7 | 无文档也易用、难误用;最小意外;只增不减 | Joshua Bloch, How to Design a Good API and Why it Matters,OOPSLA 2006 幻灯 https://research.google.com/pubs/archive/32713.pdf 及其本人转述版 https://www.infoq.com/articles/API-Design-Joshua-Bloch/ | 已核 |
| 8 | 不兼容变化记 MAJOR,向后兼容新增记 MINOR | semver.org 2.0.0, https://semver.org/ | 已核 |
| 9 | 配置默认值由单一层拥有并向下传递 | SGLang Omni `coding-style.md`, `CONFIG & MAGIC VALUES`, https://raw.githubusercontent.com/sgl-project/sglang-omni/ce38231ff7c194cbda2e6f47ca6fab86560daa6e/.claude/skills/code-review/coding-style.md | 已核（2026-11-22 抓取） |

并行变更见 Sato [Parallel Change](https://martinfowler.com/bliki/ParallelChange.html)，持久数据切换见 Stripe [Online migrations at scale](https://stripe.com/blog/online-migrations)，可逆性判断见 Bezos [2015 Letter to Shareholders](https://www.sec.gov/Archives/edgar/data/1018724/000119312516530910/d168744dex991.htm)（均为既有记录已核）。Meyer 原书未取得，命令与查询分离经 Fowler 转述。
