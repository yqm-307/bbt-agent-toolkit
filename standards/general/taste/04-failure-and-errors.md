# 失败与错误

<a id="admission"></a>
## 外部值先准入，内部违约在现场暴露

按契约与来源分类，不按「生产有没有出现过」分类。无效输入、权限不足、I/O、资源耗尽都可能由正常运行触发，用始终执行的检查和明确结果处理。已经建立的内部不变量被破坏才是缺陷；不在每层用默认值、属性探测或大范围捕获把必需数据伪造成可选。原型中有明确用途的守卫可以暂留，等契约和入口落实再删除。

以固定协议的 dispatcher 为例：字符串只确认形状，不确认值已准入。边界识别允许的事件名并按需检查权限或启用状态，产出内部种类；未知或禁用事件是请求失败。启动时核对每个可准入种类都有处理器；若支持动态变更，准入和查找必须用同一有效快照或同等同步协议，插件正常卸载的竞态不能被当成缺陷。对已准入事件，在同一稳定视图里仍缺必需处理器才是程序错误。

```text
# 反例：合法性只靠可能被关闭的断言；未知字符串仍可进入内部表。
assert is_string(raw)
return handlers[raw](request)

# 正例：准入检查始终执行；缺失内部成员现场暴露。
if not is_string(raw) or raw not in enabled_event_names:
    return InvalidOrDisabledEvent
kind = enabled_event_names[raw]  # 与 handlers 属于同一视图
assert kind in handlers          # 开发期检查；后续取值也不得返回假成功
return handlers[kind](request)
```

伪代码省略权限与注册构建，`handlers[kind]` 表示缺失即失败的访问。Python `-O`、C++ `NDEBUG` 可移除相应断言，Java 断言默认关闭；Rust `assert!` 和 `debug_assert!` 行为不同，Go 无内建断言。需要在发布构建执行的检查不能依赖调试开关。

<a id="error-propagation"></a>
## 只在能改变结果或补充信息的层截获

缩窄捕获范围：边界可以把读取超时映射到传输错误，不把同时包住解析与处理器的 `catch` 当恢复。能恢复、补偿或添加本层独有上下文时再处理，否则保留原因传递；不要每层重复记同一条失败。常态失败且调用者要分支，优先清晰结果类型；罕见失败可按目标仓异常机制跨层传递，禁异常则用显式结果。不为审美改变已有错误协议。确能让一条错误不再成立时可改设计；若只是藏掉消费者需要的失败，不算消除。

<a id="retry"></a>
## 区分未执行、部分执行与结果未知

- **确定未执行**：例如尚未送出任何数据；传输层可在原期限和取消约束内恢复同一次尝试。
- **已部分执行**：保留已提交的进度或清楚报告是否回滚；只在协议明确且能验证进度时继续剩余工作，不悄悄从头再做。字节写入内核不等于对端业务已执行。
- **可能已生效，结果未知**：未收到 ACK 不等于没扣款。由懂业务的层按幂等、去重或对账能力决定重试；没有保证就报告未知或转补偿，不把它当未执行。

宿主只在请求间隔离成立、资源可回收且副作用有明确处置契约时，才可在最外层记录缺陷、终止该请求而继续服务；状态可能污染或已提交动作无法安全收敛时，向上升级、隔离受影响单元或有控制地终止，不伪造成功。

## 出处与核验

既有记录已核，未重查：Duffy [缺陷与可恢复错误分治](https://joeduffyblog.com/2016/02/07/the-error-model/)，Meyer《Applying “Design by Contract”》(1992) 的前置条件，Lippert《Vexing exceptions》(2008)，Peters《PEP 20》，Ousterhout CS190 讲稿（2018、2024 冬季），Pike [错误是值，仍应检查](https://go.dev/blog/errors-are-values)，Hejlsberg [Java 式受检异常的版本化代价](https://www.artima.com/intv/handcuffs.html)，[SGLang Omni 错误处理与成熟度](https://raw.githubusercontent.com/sgl-project/sglang-omni/ce38231ff7c194cbda2e6f47ca6fab86560daa6e/.claude/skills/code-review/coding-style.md)（2026-11-22 抓取）。Rust 依据标准库文档；Go 无断言依据 Go FAQ，`%w` 原因链依据 `src/fmt/errors.go` 注释。

旧断言示例记录过 Python 3.14、Java 25、g++ 15 的运行，未重跑；旧 Node 26 示例只验证运行时分支，未用 `tsc` 检查类型；旧 Go 例未执行。修订后的准入示例是伪代码，未执行。Bloch《Effective Java》第 3 版 Item 70 仅见第三方转录，待核；未取得 Ousterhout 原书「Define Errors (and Special Cases) Out of Existence」一章。
