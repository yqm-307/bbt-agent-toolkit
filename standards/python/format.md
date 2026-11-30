# Python：Ruff format 或仓库已有 formatter

先核 `pyproject.toml`、`ruff.toml`、`.ruff.toml`、Black 配置及 pre-commit/CI 的实际入口。仓库使用 Ruff lint 不表示也用 Ruff 格式化；已有 Black 就沿用，没有约定才试用 Ruff，不混用两种 formatter。

定位 `ruff` / `black` 或项目已锁的 bin，先运行 `--version`。按目标 OS/CPU 和锁定版本从 [Ruff 安装说明](https://docs.astral.sh/ruff/installation/)或 [Black 安装说明](https://black.readthedocs.io/en/stable/getting_started.html)选择渠道；Ruff 原生 bin 不要求安装项目 Python 依赖，Black 需要其版本支持的 Python。不能把会自动拉依赖的 `uvx` 当离线执行。缺工具报告阻塞，安装另获授权。

## 配置与排除

Ruff 使用离目标文件最近的配置，不跨层隐式合并；同目录优先 `.ruff.toml`，其次 `ruff.toml`，再其次带 `[tool.ruff]` 的 `pyproject.toml`。可用 `--config <文件>` 显式试用，但显式指定会改变配置发现，`--isolated` 则忽略配置。无仓规时的[候选配置](ruff.toml)为 88 列目标，不套 C++ 行宽。`target-version` 按仓库宣称支持的最低 Python 版本设定或核对推断结果，不为排版提高版本。

Ruff 默认可能对显式路径绕过排除；保留生成物/vendor 排除时启用 `force-exclude`（候选已启用），并核文件确实被检查而不是被跳过。按项目维护具体排除路径，不把所有 migrations 当生成文件。

## 首次试跑与判定

```bash
ruff --version
ruff format --check src/example.py
ruff format --diff src/example.py
```

`ruff format --check` 和 `--diff`：0 无差异，1 有格式差异，2 为解析/配置/参数等错误。获准写回时使用 `ruff format <文件>`；此时 0 仅代表执行成功，不代表写回前无差异。Black 用 `black --check` 判定，`black --diff` 只预览，不以其退出 0 判无差异。

`ruff check` 是 lint：退出 1 表示违规（可含语法诊断），不是 `format --check` 的差异。导入整理是 lint 规则，不是 formatter；格式授权不含 `--fix`、`--unsafe-fixes` 或导入重排。单独做只读 lint 时用 `ruff check --no-fix`，避免项目配置自动修复。

参见 [Ruff formatter](https://docs.astral.sh/ruff/formatter/)与[配置规则](https://docs.astral.sh/ruff/configuration/)。
