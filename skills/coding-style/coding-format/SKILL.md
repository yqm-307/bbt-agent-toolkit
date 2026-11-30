---
name: coding-format
description: "Use when formatting or checking source code mechanically with language-specific tools and repository configs."
related_skills: [clean-code]
---
# coding-format：机械格式化与只读检查

输入：目标仓、授权文件范围、check 或 format 意图。先核实际生效的 formatter、版本、配置与忽略范围；排除预期不处理的生成物、vendor 和构建输出。目标仓已有配置优先，无配置才考虑语言页的候选。范围或配置不明时先停，不默认全仓写回。

| 语言 | 工具、配置和判定 |
|---|---|
| C/C++ | [clang-format](../../../standards/cpp/format.md) |
| Python | [Ruff format 或已有 Black](../../../standards/python/format.md) |
| Go | [gofmt](../../../standards/go/format.md) |

1. **只读 check**：运行语言的只读入口一次，区分无差异、有差异和 ERROR/BLOCKED；缺工具、配置无效、版本不匹配或解析失败都不算 clean。
2. **format**：无写回授权只给建议 diff；批量、换配置或宏等高风险变更先看预览。写回仅限约定文件，再运行只读检查。配置冲突或意外差异先缩小范围，不顺手修 lint、改命名或逻辑。
3. 报告文件范围、实际版本与配置、命令退出码、差异或失败原因、未覆盖项。clean 仅表示符合该 formatter/config，不替代语义检查或测试。

适用于能运行对应原生 CLI 的宿主；依赖自备，缺失不自动安装或联网。维护模板时从工具箱根运行 `python3 skills/coding-style/coding-format/scripts/validate.py`（Python 3.11+，默认只核结构）；显式传 `--clang-format`、`--ruff` 或 `--gofmt` 加对应的可执行文件路径才实跑；`--require-all` 要求三种探针均通过。

验证状态：2026-11-30 在 WSL 实跑：结构检查与 clang-format 23.1.3 探针通过；Ruff、gofmt 未运行。其他宿主与干净环境未验证。
