# 通用编码规范

这里保存跨语言的设计判断和按语言组织的通用写法。命名取值、目录、宏、错误协议和构建入口由项目声明，不在这里规定。

## 采用

项目在规则入口注明采用的固定提交、页面和覆盖项；目标仓的契约、语言约束和项目规范优先。角色按项目声明工作，不直接链接本目录，也不复制规范正文。采用默认写法不是改变公共契约或批量整理存量的授权。

## 规则归属

| 要决定什么 | 正文 |
|---|---|
| 模块边界、状态归属、抽象与分发 | [工程设计](general/design.md) |
| 函数、参数、单位与领域用语 | [命名](general/naming.md) |
| 公共契约、实现原因与文档维护 | [文档与注释](general/documentation.md) |
| 资源、回调、等待、取消与关闭 | [所有权与并发](general/ownership-and-concurrency.md) |
| 数据表示、输入解析、派生状态 | [数据与状态](general/taste/01-data-and-state.md) |
| 接口默认、调用者依赖与兼容迁移 | [接口与契约](general/taste/03-interfaces-and-contracts.md) |
| 错误分类、部分结果、重试与隔离 | [失败与错误](general/taste/04-failure-and-errors.md) |
| 表达层次、控制流与行为等价 | [可读性](general/taste/06-readability.md) |
| 语言无关的正反例 | [伪代码](general/examples.md)，不可直接编译 |

- C++：[写法](cpp/style.md)、[进阶与构建排错](cpp/advanced.md)、[文档注释](cpp/documentation.md)、[格式](cpp/format.md)、[格式候选配置](cpp/clang-format.yaml)、[静态检查候选配置](cpp/clang-tidy.yaml)、[可运行对照](cpp/examples/readability-examples.md)。
- Python：[格式](python/format.md)、[候选配置](python/ruff.toml)。Go：[格式](go/format.md)。

同一规则只在归属页保留完整正文。规范之间用相对链接；外部出处、原文核验和历史运行记录留在归属页，不视为当前实测。

许可：[通用内容](LICENSE)、[克制建设来源](general/ponytail-license.txt)、[C++ 教学示例与检查器](cpp/examples/cpp-examples-LICENSE.txt)。不重新许可外部文献或既有团队材料。
