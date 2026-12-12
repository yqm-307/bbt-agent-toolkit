# Git 差异范围内的 C/C++ clang-tidy 检查

宿主无关 CLI 工具：只对本次变更涉及的 C/C++ 新增/修改行运行 `clang-tidy`，复用项目已生成的 `compile_commands.json`，避免整仓存量告警淹没增量改动。

## 前置条件与适用范围

- **适用宿主**：宿主无关 CLI，可在任意终端、本地脚本或 CI 中运行。
- **运行时依赖**：Python 3.9+（仅标准库）、Git 2.24+（需 `rev-parse --end-of-options`）、`clang-tidy` 12+（使用 [clang-tidy.yaml](../../standards/cpp/clang-tidy.yaml) 候选预设需 LLVM/clang-tidy 14+，可用 `--binary` 或 `CLANG_TIDY` 指定路径），以及与当前快照一致的 `compile_commands.json`（通常由 CMake `-DCMAKE_EXPORT_COMPILE_COMMANDS=ON` 生成）。
- **测试依赖**：离线单元测试仅需 Python 3.9+ 与 Git；真实执行集成测试另需 `clang-tidy` 与 `g++`（缺任一者时对应集成用例跳过，不视为已实跑）。
- **已验证与未验证范围**：已在 Linux（WSL2，Python 3.14、LLVM 23.1.6 `clang-tidy`、GCC `g++`）通过离线单测与真实集成测试；未验证原生 Windows、macOS、旧版 LLVM（12–18）及大型 C++ 工程的长期信噪比。
- **边界**：不自动调用 CMake 或构建项目；缺失 `compile_commands.json`、`clang-tidy` 或存在编译/工具错误时一律退出 `2`（fail-closed），不把未检查说成通过。

## 使用

三种范围模式三选一：`--staged`（暂存区）、`--base <ref> --head <ref>`（两次提交差异）或 `--files <path>...`（指定仓内文件全量）。Git 差异模式下 `--root` 必须是 Git 仓库根目录；`--compile-db` 传入包含 `compile_commands.json` 的目录或精确的 `compile_commands.json` 文件路径。

```sh
# 检查提交范围（推荐在自驱审查或推送前使用）
python3 -IB tools/clang-tidy/clang_tidy_diff.py \
  --root /path/to/repo \
  --compile-db /path/to/repo/build \
  --config-file standards/cpp/clang-tidy.yaml \
  --base origin/main --head HEAD \
  --format json

# 检查暂存改动
python3 -IB tools/clang-tidy/clang_tidy_diff.py \
  --root /path/to/repo \
  --compile-db /path/to/repo/build \
  --staged --fail-on warning
```

- 未传 `--config-file` 时，由 `clang-tidy` 读取目标仓 `.clang-tidy`。通用低误报 C++17 候选预设见 [clang-tidy.yaml](../../standards/cpp/clang-tidy.yaml)。
- 头文件（`.h/.hh/.hpp/.hxx/.inl/.ipp/.tpp`）变更会在 `compile_commands.json` 中查找可核实包含它的编译单元（优先同目录同名源，其次经 `#include` 与编译参数 `-I`/`-isystem` 核实指向该头的源），并精确过滤只报告变更行；找不到可核实编译单元的头文件记入 `uncovered`（不静默假绿）。注意：仅经多层间接头传递包含、且无直接 `#include` 的头文件可能记为 `uncovered`。
- 为防磁盘内容与目标快照错位：`--staged` 拒绝暂存 C/C++ 文件、覆盖编译单元或隐式 `.clang-tidy` 存在未暂存修改；`--base/--head` 拒绝 `--head` 不等于当前 `HEAD` 或相关文件存在未提交编辑（仅在明确接受工作区偏差时传 `--allow-dirty`）。

## 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 检查完成且未达到 `--fail-on` 阈值（若存在 `uncovered` 会在输出中标明；加 `--strict-coverage` 时将 `uncovered` 视为 `2`） |
| `1` | 命中达到或超过 `--fail-on`（`warning` / `error`）阈值的检查项 |
| `2` | 工具/配置/快照错误、编译错误、超时，或启用 `--strict-coverage` 时存在未覆盖文件 |

## 聚焦检查

```sh
python3 -B -m unittest discover -s tools/clang-tidy/tests -v
```

测试分别覆盖：diff hunk 解析（含正文 `++ ` 行、尾部空格路径、非默认 git diff 配置隔离）、`--files` 越界与隐藏目录路径、同名头文件精确 TU 匹配、诊断解析与非零退出/超时 fail-closed，以及真实 `clang-tidy` 集成场景（相对路径 `compile_commands.json`、`#include "../..."`、符号链接工作区、`UseColor: true`、非法编译器参数与 `.inl` 模板头）。
