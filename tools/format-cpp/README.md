# Git 范围内的 C/C++ 格式检查

需要 Python 3.9+、Git、支持 `--list-ignored` 和 `--fail-on-incomplete-format` 的 clang-format，以及仓内 `.clang-format`。从被检查的仓库运行 `python3 -IB <toolkit>/tools/format-cpp/format_cpp.py --check --all`。`--check --staged` 检查索引中的普通源文件（含类型变化），拒绝符号链接或冲突项。仓库上级目录存在格式或忽略策略时拒绝暂存检查（它不受本仓索引固定）；仓内相关目录的格式与忽略策略必须与索引一致；不把工作树覆盖后的结果当成暂存检查通过。独立默认 formatter 对工作区已缺失的暂存文件报错，不猜其 ignore 策略。默认不锁定版本；团队可设置 `CLANG_FORMAT_VERSION`，`CLANG_FORMAT` 选择可执行文件。

Python 入口 `main(format_source, *, wanted_version=None, exclude_path=None)` 接收受信代码传入的格式函数 `(binary, path, source_bytes) -> bytes | None`。返回 `None` 表示格式函数按项目规则跳过该文件。项目也可传 `exclude_path(path)`，在读取源文件和检查其格式策略前排除特定路径；通用入口不按目录名排除。不要从待检查的项目配置动态导入任意 Python。未传 `--check` 时会改工作区文件，`--staged` 仅支持只读检查。

最小验证：在临时 Git 仓对同一小文件分别运行默认写回和 `--check --all`，后者应退出 0；再暂存未格式化版本、只改工作区，`--check --staged` 应退出 1。未验证 Windows 和无 Git 工作区。
