# 数据与状态

<a id="representation"></a>
## 形状先表达合法分支

如果调用者到处检查若干布尔位和可空字段的组合，优先用有标签的分支，每支只带自己的数据：`Disconnected | Connected(Session)`。反例 `State(connected, session?)` 容许 `connected=true` 却没有会话；标签联合让「取连接会话」先匹配到 `Connected`，而不是让调用点各猜一次。支持封闭联合和穷尽匹配的语言可以让遗漏分支在编译期失败；这只证明分支形状，成员是否可空或有效要看具体类型、构造逻辑和运行时，注解本身不把动态语言的 `Connected(None)` 变成非法。

外部 schema 无法改变或语言表达不了组合约束时，保留边界形状，在唯一构造或转换点集中检查。别让原始表示一路传给内部消费者。

<a id="parsing"></a>
## 解析保留已建立的保证

如果多层在复查同一限制，让入口返回更窄的值。例如约定配置端口只接受十进制 ASCII 数字串（范围 1–65535）：先检查原始输入类型和整串文法，再解析并检查范围，成功产出由受控入口创建的 `Port`；不要把 `True` 或浮点先无条件转整数后再声称严格解析。需要授权或限制开销时，在昂贵解析前先做相应检查。若校验廉价且只消费一次，可在使用点就地检查；流式输入按块或记录验证，不为统一类型先整体缓冲。

<a id="derived-state"></a>
## 派生状态默认现算

列表与其长度、状态与镜像位若总要一起更新，先删可漂移的副本。测量表明读放大是瓶颈，才缓存或物化；让所有写入经过同一失效或更新点，说明读者能看到多旧，不能把两份逻辑都当权威。多方别名导致读者防御性复制时优先不可变值；若经证据确认拷贝不可接受或既有接口要求就地改，将可变性收在最小范围，不把内部可变引用泄出。并发读写约束见 [同步保护](../ownership-and-concurrency.md#synchronization)。

## 出处与核验

既有核验记录，未重新联网。本页对照为示意；旧示例曾记录 Python 3.14 运行与 Java 25 封闭分支穷尽性检查，未重跑，不据此声称动态语言能阻止所有非法值。

| 论断 | 出处 | 状态 |
|---|---|---|
| "Make illegal states unrepresentable" 是 Effective ML 要点之一 | Yaron Minsky,《Effective ML》,Jane Street 博客,<https://blog.janestreet.com/effective-ml/> | 已核 |
| 联合类型按可能性穷尽表示,两者皆无的第四种情况不被允许 | Scott Wlaschin,《Designing with types: Making illegal states unrepresentable》,2013,<https://fsharpforfunandprofit.com/posts/designing-with-types-making-illegal-states-unrepresentable/> | 已核 |
| 解析与校验的差别在信息是否保留:"a parser is just a function that consumes less-structured input and produces more-structured output";去规范化的数据表示要藏在封装后;保留:解析前可能需先授权防 DoS | Alexis King,《Parse, don't validate》,2019,<https://lexi-lambda.github.io/blog/2019/11/05/parse-don-t-validate/> | 已核 |
| DRY 原文 "Every piece of knowledge must have a single, unambiguous, authoritative representation within a system",指知识不是文本;同形不等于重复 | Hunt 与 Thomas,《The Pragmatic Programmer》20 周年版 Tip 15,摘录 <https://media.pragprog.com/titles/tpp20/dry.pdf>;Line.length 缓存例:违例可为性能保留,但要局部化 | 已核 |
| 不可变对象只有一个状态,可自由共享;不能不可变时至少尽量少突变 | Joshua Bloch,《Effective Java》第 2 版条目 15,作者访谈 <https://www.oracle.com/technetwork/articles/javase/bloch-effective-08-qa-140880.html> | 已核 |
| 值的两个特征是 immutable 与 semantically transparent,不可变即可放心共享 | Rich Hickey,《The Value of Values》,2012,社区转录 <https://github.com/matthiasn/talk-transcripts/blob/master/Hickey_Rich/ValueOfValues.md> | 已核 |
