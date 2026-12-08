# Git hook 规则进程

供 Linux/WSL 上的 Python 3.11+ 门禁入口调用；只依赖标准库，不安装 Git hook。调用方从自己固定的工具版本加载 `rule_process.py`，传入可信命令的参数列表、可序列化为 JSON 的上下文和超时秒数。不要从被检查的代码发现可执行命令。

`run_rule(command, context, timeout, *, capture_stderr=False)` 把上下文发到标准输入，返回 `(returncode, stdout, stderr)`。默认让规则直接写调用方的标准错误；需要单独处理时才捕获。超时终止该进程组、回收直接子进程，再抛出 `subprocess.TimeoutExpired`。退出码含义、是否阻断、如何报告和选择哪些规则由调用方决定。

在工具目录运行下列检查，无需初始化 Git 仓或安装任何 hook：

```sh
python3 -B -c 'import sys; from rule_process import run_rule; assert run_rule([sys.executable, "-c", "import json,sys; print(json.load(sys.stdin)[0]); sys.exit(1)"], ["sample"], 2) == (1, "sample\n", None)'
```

不负责解析规则报告、裁决超时是否阻断或选择 push 范围；未验证 Windows 原生进程管理。
