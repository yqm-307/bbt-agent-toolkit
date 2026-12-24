---
name: clean-code
description: "Use when 编写、审查或重构代码，判断命名、职责、抽象与可读性；C++ 风格也从这里进入。"
related_skills: []
---
# Clean Code

编写、审查或重构涉及结构取舍的代码时使用。先取目标、授权范围、涉及的真实调用方、已有契约与语言约束；查清当前结果、副作用和资源由谁负责，再只读命中的条文。目标仓约定优先。

动笔前先列出受影响的调用点、测试、配置和公开入口；够判断本次范围就停，不通读无关代码。区分从零设计和维护旧代码，按下列规则选满足契约的最小方案。

- 对象状态、文件职责与新项目主流程 → [工程结构](../../../standards/general/design.md#object-state)
- 接口或工厂值不值得提 → [抽象](../../../standards/general/design.md#abstraction)
- 分支只差数据或需要统一分发 → [注册与分发](../../../standards/general/design.md#registration)
- 重复实现与局部变更 → [单实现](../../../standards/general/design.md#single-implementation)
- 够用方案、删改范围与已证实的热点 → [最小变更](../../../standards/general/design.md#minimal-change)
- 名称与副作用 → [动词](../../../standards/general/naming.md#function-verbs)
- 契约注释 → [声明处](../../../standards/general/documentation.md#public-contract)
- 等待、取消与关闭 → [完成仲裁](../../../standards/general/ownership-and-concurrency.md#completion)、[关闭](../../../standards/general/ownership-and-concurrency.md#shutdown)
- 状态与解析 → [合法分支](../../../standards/general/taste/01-data-and-state.md#representation)、[边界解析](../../../standards/general/taste/01-data-and-state.md#parsing)
- 缺省值与合法空值、已有契约与兼容 → [默认](../../../standards/general/taste/03-interfaces-and-contracts.md#defaults)、[迁移](../../../standards/general/taste/03-interfaces-and-contracts.md#evolution)
- 准入与部分失败 → [准入](../../../standards/general/taste/04-failure-and-errors.md#admission)、[重试](../../../standards/general/taste/04-failure-and-errors.md#retry)
- 表达层次与行为保持 → [局部推理](../../../standards/general/taste/06-readability.md#local-reasoning)、[行为保持](../../../standards/general/taste/06-readability.md#preserve-behavior)
- C++ 语义写法 → [所有权](../../../standards/cpp/style.md#ownership)、[状态与契约](../../../standards/cpp/style.md#state-and-contracts)、[回调](../../../standards/cpp/style.md#callbacks)、[错误](../../../standards/cpp/style.md#errors)、[头文件](../../../standards/cpp/style.md#headers)
- C++ 模板、ODR、静态析构、宏与构建排错 → [进阶](../../../standards/cpp/advanced.md)

修改给最小 diff、关键取舍和实际检查；审查给「位置 — 依据/影响 — 最小修法」，不擅改。纯排版和纯性能测量不触发；不接管架构选型或项目门禁，缺事实标未验证。

可选示例检查：从工具箱根运行 `python3 -I standards/cpp/examples/check_examples.py`，需 Python 3 与支持 C++17 的 g++。
