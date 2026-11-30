# 可读性

<a id="local-reasoning"></a>
## 一个抽象层次，局部就能推理

业务步骤和索引、切片、单位换算挤在一起时，提取能独立命名的细节，让读者顺着业务层读。单次调用也值得提取，如果名字能替调用点解释行为；如果名字不比表达式提供更多信息，读者必须跳过去才能知道做什么，就留下或改善局部命名。依赖远处状态或隐式调用顺序时，先让数据通过参数与返回值流动，相关决定放近；日志、指标等真横切规则在多处重复且发生漂移时，再统一至适当所有者。见 [调用点命名](../naming.md#names-at-call-sites)、[实现注释](../documentation.md#implementation-comments)。

同一个计费契约：按到达次序逐条解析并累加，首条不合法即停止。原先循环内同时做分隔、取列与累加；提取只降低表达层次，不先 `map(parse_line)` 物化全部输入：

```text
for line in lines:
    fields = split_invoice_line(line)
    cents = parse_required_cents(fields)
    total += cents

for line in lines:
    total += parse_line_cents(line)
```

`parse_line_cents` 保留原两步、失败类型与时序；不预读下一行、不引入中间数组。若解析步骤本来已一眼看懂，内联反而更清楚。三步异或不如标准交换（例如 `std::swap`）直接；仓内已有明确命名、读者认识的惯例则不必展开。

<a id="preserve-behavior"></a>
## 拍平控制流，不改实际执行

有效路径藏在深层否定时，命名复杂谓词或用卫语句先排除；条件必须保持短路和原来的求值次数，不能把有副作用的参数、读取或调用移出守卫。若早退越过手动释放、计数、审计或通知，先用可靠清理机制，或保留共同出口；不靠读者猜哪条分支做过清理。单次失败、错误集合、状态变更、日志、回调次数和顺序都是可观察行为；等价不是只断言一个正常返回值。

例：仅当队列还接单才取下一个元素；把 `take()` 提到 `if accepting` 前，即使关闭时仍返回 `Closed`，也会消费队列。核对关闭分支没有调用 `take()`；失败路径也要比较副作用和释放责任。构造与释放机制见 [所有权](../ownership-and-concurrency.md#ownership)。

## 出处与核验

以下沿用既有核验，未重查。Martin 的短函数主张经 [与 Ousterhout 的讨论](https://raw.githubusercontent.com/johnousterhout/aposd-vs-clean-code/main/README.md) 转引，原书未取得；双方差异是小单元减少当前记忆量，还是浅接口增加跨处推理，本页不采行数阈值。旧示例曾记录 Python 3.14.9、Node 26（只剥类型执行）及 g++ 15.2.0 C++20 的运行，未重跑；新对照为伪代码。

| # | 论断 | 出处与位置 | 状态 |
|---|---|---|---|
| 1 | 同一方法内的操作保持同一抽象层次 | Kent Beck, Smalltalk Best Practice Patterns, 1997, Composed Method, p.21,样章 PDF: https://ptgmedia.pearsoncmg.com/images/9780134769042/samplepages/013476904X.pdf | 已核 |
| 2 | 只看一个代码单元本身就能判断它的行为 | Carson Gross, Locality of Behaviour, 2020: https://htmx.org/essays/locality-of-behaviour/ | 已核 |
| 3 | 缠在一起(complect)是复杂度的来源 | Rich Hickey, Simple Made Easy, Strange Loop 2011,约 31:35,社区转录: https://raw.githubusercontent.com/matthiasn/talk-transcripts/master/Hickey_Rich/SimpleMadeEasy-mostly-text.md | 已核 |
| 4 | 嵌套等破坏线性阅读流的结构使代码更难懂 | G. Ann Campbell, Cognitive Complexity, SonarSource 博文, 2016: https://www.sonarsource.com/blog/cognitive-complexity-because-testability-understandability/ | 已核 |
| 5 | 认知负荷是完成任务要思考的量;早退让读者只跟正路 | Artem Zakirullin, Cognitive load is what matters, GitHub: https://github.com/zakirullin/cognitive-load | 已核 |

Beck 同页承认拆太多方法会难追控制流；Gross 明说局部性要与 DRY 权衡。Hickey 讨论语言构件，本页只借其「缠」的意象，不外推到架构；Campbell 的计分与 Zakirullin 引用的工作记忆数字不作为阈值。未核 Kernighan 与 Plauger《The Elements of Programming Style》的书内原页。
