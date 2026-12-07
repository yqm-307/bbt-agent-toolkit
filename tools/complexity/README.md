# C/C++ 复杂度检查

Python 3.11+；结构扫描依赖 [lizard](https://pypi.org/project/lizard/1.25.0/)，在自己的虚拟环境安装 `python -m pip install -r tools/complexity/requirements.txt`。Git 仅用于 `--base`。不调用网络服务或模型，不修改源码。实现来自 bbtools-pub 的复杂度工具；不随包分发 lizard 或家族量表。

从 toolkit 仓根运行，`--root` 指向实际源码目录，例如 `python tools/complexity/complexity.py scan --root /path/to/src`。默认递归扫描常见 C/C++ 后缀；扫描范围、阈值与增量策略可由 `--config` TOML 覆盖。0 表示覆盖完整（不一定无告警）；1 是 fail 策略下的违规；2 表示输入、工具或覆盖错误。可选 Git 基准使用 `--base`，已有完整 JSON 基准使用 `--baseline`，两者互斥。

`prepare` 需要 `--rubric` 指定 UTF-8 量表正文，并在配置的 `[semantic]` 设置非空 `rubric_version`；`score` 用同版本配置读取评估包和已有判断。分别运行 `python tools/complexity/complexity.py prepare --help` 和 `score --help` 查看参数。量表和评估内容由调用方提供。验证结构扫描：对含一个 C++ 函数的目录运行上述 scan，检查 observations 非空且 coverage.files_scanned 为 1。仅在 Linux/WSL 验证；不是消费仓 CI 已切换的证明。
