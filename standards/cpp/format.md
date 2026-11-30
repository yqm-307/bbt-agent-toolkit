# C/C++：clang-format

先找目标仓固定的版本和 `.clang-format` / `_clang-format`；`--style=file` 从目标文件所在目录向上查找。没有配置不要悄悄退回 LLVM 默认值；`--fallback-style=none` 会跳过格式化，不能据此报 clean。用 `file:<配置路径>` 可以显式锁定配置，试用时不覆盖仓库真源。

## 发现与首次试跑

用 `command -v clang-format` 或项目锁定路径定位 bin。工具来自 [LLVM 发布包](https://github.com/llvm/llvm-project/releases)或匹配平台的发行版包；只需对应 OS/CPU 的可执行文件及其运行库，不要求编译器、头文件或 `compile_commands.json`。缺工具只报告，安装须获授权。无项目配置才试用[候选配置](clang-format.yaml)；其中 `SkipMacroDefinitionBody` 需 clang-format 18+，不把版本号当成所有选项都有效的证明。

```bash
# 先将 CF 和 CFG 分别设为核实的 bin、配置文件的绝对路径。
"$CF" --version
"$CF" --style="file:$CFG" --Werror --dump-config
"$CF" --style="file:$CFG" --dry-run --Werror --fail-on-incomplete-format src/example.cc
```

上述 check 返回 0 表示选定文件符合版本及配置，非零从 stderr 分辨**格式差异**、无效选项、读失败和不完整格式化；不关闭 unknown-option 错误。去掉 `--dry-run` 输出建议文本到 stdout（不要重定向到源路径）；获准写回才用 `-i`。clang-format 不是完整 C++ 解析器，格式成功不证明能编译。若使用 `--output-replacements-xml`，按原文**字节**解释 offset/length，并核对 `incomplete_format`。

## 候选机械样式与人工分组

机械值以 YAML 为准：LLVM 基底，4 空格缩进、120 列换行目标；namespace 内容不额外缩进，访问标签对齐其类而非绝对列 0，指针和引用靠类型（如 `const T& value`）。不排序 include/using、不重新折注释，也不自动添加大括号。include 由人按对应头、系统/标准库、其他库、本项目分组，组间空行；以库形式对外时用尖括号的项目相对路径，纯应用可用引号，同项目保持一致。

函数（含构造、析构、类内定义）左大括号单独一行，控制流、类型、namespace 和 lambda 的大括号同行。`BreakBeforeBraces: Custom`、`AfterFunction` / `SplitEmptyFunction` 和 `AllowShortFunctionsOnASingleLine: None` 合作，短取值函数和空函数也不并回签名行。不能只改括号选项而让短函数折回一行。

120 列是机械目标，不可拆 token 或 URL 仍可能超出；人判断时，简单调用、赋值与短签名保持紧凑，长参数按语义分组，复杂条件按逻辑层次展开，续行对齐保持一致。准备、执行、收尾之间留空行；相关声明放一起，少数长类型不拖宽整组。不做多列手工齐表，不把人工分组当作覆盖已采用 formatter 的理由。

## 宏

宏伪造了语言语法时，先核实际展开，再用项目配置的 `Macros`（clang-format 17+）等提示帮助排版；不要把一个仓的宏名贴进候选配置。`SkipMacroDefinitionBody` 不保证宏零改动，仍核行尾空白、反斜杠续行和差异；复杂块可说明原因后用配对的 `// clang-format off` / `// clang-format on` 缩小例外范围。`--lines` 可能扩展到相关语法单元，不保证只动指定物理行。

选项、版本与集成见 [ClangFormat 文档](https://clang.llvm.org/docs/ClangFormat.html)和[样式选项](https://clang.llvm.org/docs/ClangFormatStyleOptions.html)。
