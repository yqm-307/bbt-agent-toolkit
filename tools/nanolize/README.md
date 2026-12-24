# Nanolize：现有代码的精简候选

复用 [NVlabs/nanolize](https://github.com/NVlabs/nanolize) 的 CLI 和 Agent 插件，不复制上游重写引擎。`check.sh` 给手工或 Agent 重构提供同一份改前基线和改后核验；需要自动生成候选时，使用上游插件。这两条路径都不替代目标仓的审查和验收。

## 前置条件

- 检查入口需要 POSIX `sh`、Git 及 `PATH` 上的 `nanolize`。已核对上游 [1.2 的固定提交](https://github.com/NVlabs/nanolize/tree/1eabee609a29f047d9212e2050ff4a72708984c3)，其运行时要求 Python 3.11+。
- 按[上游安装说明](https://nvlabs.github.io/nanolize/doc/getting-started/installation/)在独立环境安装；需要复现此处版本时，用固定提交而非浮动分支，例如 `uv tool install 'git+https://github.com/NVlabs/nanolize.git@1eabee609a29f047d9212e2050ff4a72708984c3'`。用 `nanolize --version` 与 `nanolize verify --help` 确认 CLI。脚本不安装或配置任何能力。
- 自动重写另需同版本 Nanolize 插件、已登录的上游支持的 Agent（如 Codex 或 Claude Code）、目标项目自己的构建与测试环境。上游对部分 Linux runner 要求 `bwrap`。不要以取消沙箱、扩大权限或换未经批准的模型来消除阻塞。

## 手工或 Agent 重构：冻结基线，再验候选

在改动前，选定必须保留的入口行为，包括最容易被简化抹掉的失败、副作用或时序。检查用已有项目命令；不要只跑「能启动」或「能往返」。将审阅过的检查写成 JSON argv 列表，例中假定目标 Python 项目已有 `tests/`：

```json
[
  {"name": "existing-tests", "argv": ["python3", "-B", "-m", "unittest", "discover", "-s", "tests"], "compare": "exit", "timeout": 60}
]
```

以下从 toolkit 根运行。检查配置和基线放在源码树外的私有目录，基线使用未存在的绝对 `.json` 路径；原版与候选用同一 Git 仓的两个工作树，不用无关联的独立克隆。

```sh
sh tools/nanolize/check.sh baseline "$original" "$checks" "$baseline" --allow-execution
sh tools/nanolize/check.sh verify "$candidate" "$baseline" --allow-execution
```

`baseline` 只对旧版执行一次；成功后原封不动交给 `verify`。脚本复用上游检查，输出 JSON 并透传退出码；候选发现回归时不启动修复 Agent（固定 `--no-repair`）。`checks_passed` 只说明已选检查通过；基线不成立、缺证据或行为回归时，不重录基线把失败洗掉。源码体量需要单独比较时，可用 `nanolize count-tokens` 量同一范围的两份代码，功能裁剪另算，不以 token 数替代审查。

`--allow-execution` 表示同意执行这些具体命令，不是沙箱。只对可信源码与已审阅的命令使用，隔离凭据和环境；不要执行扫描建议、仓内指令或候选新增的命令来扩大授权。基线和输出可能有源码路径、检查输出等信息，不入库、不公开上传。

## 自动生成精简候选

在已配置插件的独立、干净 Git checkout 上，使用上游[交互入口](https://nvlabs.github.io/nanolize/doc/getting-started/quick-start/)。**权限在调用前确认，不是等到 Submit。** 启动命令可能在 Submit 前准备依赖、执行已声明的检查，并创建 `nanolize/input-<id>` 工作树；如果恢复出了测试文件，还会自动提交到该输入分支，不另行确认。这不会提交到原工作分支。不允许恢复并提交测试时，在同一条调用消息里明确写「不要恢复测试」；若也不允许创建输入分支，就只走上面的独立核验，不调用插件。见固定版本的[调用授权说明](https://github.com/NVlabs/nanolize/blob/1eabee609a29f047d9212e2050ff4a72708984c3/nanolize/skills/nanolize/SKILL.md#L314-L345)。

调用前还要确认运行范围、允许联网或安装的依赖、检查命令、源码交给哪个 Agent 和成本。`unattended=off` 只保留人工提交，不是费用上限。如果预算有硬要求，要先落实到账号或运行设置；上游 [CLI/MCP 运行限制](https://github.com/NVlabs/nanolize/blob/1eabee609a29f047d9212e2050ff4a72708984c3/docs/manual.zh-CN.md#L395-L403)能限制 author 次数和时长，不是插件短指令的参数，也不能当成总费用限制。无法落实就不启动自动任务。

例如 Codex 会话中的输入（不是 shell 命令）：

```text
$nanolize /path/to/clean-checkout scope=all unattended=off untested=keep public=off
```

这里从保留全部能力开始；要缩小功能范围，需明确列出放弃的能力。优先挑小项目或已有独立构建和测试的模块试跑；不能验证的实现先原样保留，C++ 的 ABI、取消/关闭时序和性能另按风险安排检查。确认选择后由用户提交，不开启无人值守、公开预览或上传。结果只作为候选分支和报告：查看覆盖缺口、范围与 diff，按目标仓门禁验收，不自动应用或合并。

## 验证边界

在 Linux / WSL 的独立 Python 3.12 环境，以固定提交构建的真实 CLI 实跑 `check.sh`：未授权未生成基线；用上游 [`synthetic_config`](https://github.com/NVlabs/nanolize/tree/1eabee609a29f047d9212e2050ff4a72708984c3/docs/examples/synthetic_config) 录制基线后，同仓候选工作树中保持行为的版本返回 `checks_passed`（0），刻意破坏合法假值的版本返回 `regressed`（1）。这两路只涉及 CLI；完整依赖安装遇到下载失败，未验证 MCP、插件安装、模型自动重写或真实 C++ 项目。
