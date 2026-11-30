---
name: coding-documentation
description: "Use when writing public code comments or exporting API documentation with Doxygen and a modern static-docs theme."
related_skills: [clean-code]
---
# coding-documentation：公共注释与 API 文档导出

输入：目标仓、公共 API 及真实契约；导出另需输入范围、输出位置与预期产物。按任务只走需要的路径：

| 任务 | 入口与前置条件 |
|---|---|
| 写或改注释 | [C/C++ 公共契约注释](../../../standards/cpp/documentation.md)；只需代码与契约，不需要 Doxygen。不要借注释修改签名或行为。 |
| 基础 HTML/XML | [导出手册](references/export.md)；需宿主可运行的 Doxygen 与实际配置，目标仓已有配置优先。 |
| 候选主题与图 | [导出手册](references/export.md)的模板路线另需本地 Awesome CSS 与 Graphviz `dot`；[图表手册](references/diagrams.md)用于选图及核渲染依赖。 |

导出只写获准的构建或临时目录；缺依赖不自动安装、联网或发布。报告实际命令、配置来源、退出码、警告与预期内容的核对结果；只改注释时报告契约证据与修改范围。未执行不记为通过。

从工具箱根运行 `python3 skills/coding-style/coding-documentation/scripts/validate.py`（Python 3，默认仅查结构）。`--doxygen <路径或 PATH 命令>` 查版本；再提供 `--awesome-dir <本地目录>` 才跑合成导出，另需 `dot`。`--require-export` 要求已有导出证据，不会补齐依赖或启动无输入的探针。

验证状态：2026-11-30 在 WSL 实跑：结构检查通过；Doxygen 版本及 HTML/XML、主题和图表导出未验证。其他宿主与干净环境未验证。
