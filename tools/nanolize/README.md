# Nanolize：现有代码的精简候选

复用 [NVlabs/nanolize](https://github.com/NVlabs/nanolize)，不复制上游重写引擎。用 [`mwc-simplify`](../../skills/mwc/mwc-simplify/SKILL.md) 找到值得精简的地方；获授权后，`rewrite.py` 用 AGY 或 Hermes 自动生成一个文件的候选，`check.sh` 则可单独对照手工候选。两者都不替代目标仓的审查。

## 前置条件

- 检查入口需要 POSIX `sh`、Git 及 `PATH` 上的 `nanolize`。已核对上游 [1.2 的固定提交](https://github.com/NVlabs/nanolize/tree/1eabee609a29f047d9212e2050ff4a72708984c3)，其运行时要求 Python 3.11+。
- 按[上游安装说明](https://nvlabs.github.io/nanolize/doc/getting-started/installation/)在独立环境安装；需要复现此处版本时，用固定提交而非浮动分支，例如 `uv tool install 'git+https://github.com/NVlabs/nanolize.git@1eabee609a29f047d9212e2050ff4a72708984c3'`。用 `nanolize --version` 与 `nanolize verify --help` 确认 CLI。脚本不安装或配置任何能力。
- `rewrite.py` 不依赖 Nanolize 插件。用装有完整依赖的 Python 环境执行，`-I` 防止混用宿主的 Python 依赖。需要 Git、目标项目构建与测试工具，以及 `PATH` 上至少一个已登录的 runner。AGY 使用上游隔离 runner，需要 Linux/WSL 和可工作的 `bwrap`。Hermes 需要支持 `chat --query-file --safe-mode --toolsets --format stream-json` 的 CLI，且当前 profile 已配置明确的默认 provider 和 model。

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

## 在另一台机器上使用

在宿主里加载 `mwc-simplify`，或让 agent 读取 toolkit 克隆内的 `skills/mwc/mwc-simplify/SKILL.md`。宿主不会自动扫描任意克隆；若需按名字发现，将该克隆的 `skills/mwc` 纳入宿主自己的技能搜索路径。脚本按克隆内相对位置使用，不需要配置固定路径、开启 MCP 或安装宿主插件。

以下在 toolkit 根执行；先明确允许为本次运行准备隔离依赖。`$venv` 用自己选择的绝对目录，不放在目标工作树、输出目录、Hermes 数据目录或 `/tmp` 里；AGY 沙箱会遮蔽这些位置（只单独挂载作者工作区）：

```sh
python3 -m venv "$venv"
"$venv/bin/python" -m pip install 'git+https://github.com/NVlabs/nanolize.git@1eabee609a29f047d9212e2050ff4a72708984c3'
"$venv/bin/python" -I tools/nanolize/rewrite.py --help
```

### 生成并验证一个文件的候选

先准备一个独立、干净的目标工作树和已审阅的能力清单。清单覆盖全部生产源码，`carry` 列出原样带入的其余生产文件及候选所需的资源；不删功能。检查用 argv 数组，至少一项比较稳定的可观察输出。`inputs` 声明需要冻结的检查与数据，不能把它们同时当成作者参考。以下示例假设目标只有 `reader.py`、`config_types.py` 两个生产文件和一个会打印行为结果的 `tests/probe.py`：

```json
{
  "schema_version": 1,
  "name": "配置读取",
  "goal": "合并重复的配置读取逻辑，不改变缺省和错误行为",
  "capabilities": [
    {"id": "read-config", "label": "读取配置", "required": true,
     "paths": ["reader.py", "config_types.py"], "description": "保留空值、缺省值和失败输出的区别。"}
  ],
  "carry": ["config_types.py"],
  "checks": [
    {"name": "public-behavior", "argv": ["python3", "-B", "tests/probe.py"],
     "capabilities": ["read-config"], "compare": "output", "timeout": 60, "inputs": ["tests/probe.py"]}
  ]
}
```

将 `$manifest` 放在目标仓外。`$run` 是目标仓外一个尚不存在的目录，其父目录须存在：

```sh
"$venv/bin/python" -I tools/nanolize/rewrite.py "$original" \
  --manifest "$manifest" --output "$run" --edit reader.py \
  --reference config_types.py --allow-execution
```

- **默认 `--runner auto`：优先 AGY。** 仅在启动前发现 AGY 不存在、明确未登录，或 `bwrap` 不可用时选 Hermes；先输出选择与原因。AGY 复用 Nanolize 沙箱，只启用文件工具，遮蔽原仓、私有验证目录及默认和自定义 Hermes 数据目录；不等于拦住所有未列出的本机文件。若只能交给作者明确列出的文件，用 `--runner hermes`：独立无工具会话只收行为说明、获准改写的文件和显式 `--reference`，不收冻结测试。`--reference` 不改变 AGY 的借阅范围。
- `--runner agy` / `--runner hermes` 固定选择，不切换。预检无法判断、作者已启动后失败、检查回归都停止；不再换 runner、重跑模型或自动修复。`--timeout`（默认 180 秒）和 `--job-timeout`（默认 300 秒）控制时长，不承诺费用上限。
- `--allow-execution` 同时授权运行清单检查、创建本地候选分支，以及把本次允许的源码交给选中的 runner。用 `auto` 时需要允许两种 runner 接收源码。只在可信目标与审阅过的检查上运行；检查不是沙箱，不上传报告，也不修改常驻配置。
- 从 `$run/result.json` 找候选工作树、作者退出码、状态和源码体量。作者失败即使检查通过也不交付。`checks_passed` 不代表完全等价；`completed_with_gaps` 要读缺口。检查 diff 后按项目规则处置；工具不应用到输入工作树、不推送、不合并。

### 上游插件（可选，多文件交互流程）

在已配置插件的独立、干净 Git checkout 上，使用上游[交互入口](https://nvlabs.github.io/nanolize/doc/getting-started/quick-start/)。**权限在调用前确认，不是等到 Submit。** 启动命令可能在 Submit 前准备依赖、执行已声明的检查，并创建 `nanolize/input-<id>` 工作树；如果恢复出了测试文件，还会自动提交到该输入分支，不另行确认。这不会提交到原工作分支。不允许恢复并提交测试时，在同一条调用消息里明确写「不要恢复测试」；若也不允许创建输入分支，就只走上面的独立核验，不调用插件。见固定版本的[调用授权说明](https://github.com/NVlabs/nanolize/blob/1eabee609a29f047d9212e2050ff4a72708984c3/nanolize/skills/nanolize/SKILL.md#L314-L345)。

调用前还要确认运行范围、允许联网或安装的依赖、检查命令、源码交给哪个 Agent 和成本。`unattended=off` 只保留人工提交，不是费用上限。如果预算有硬要求，要先落实到账号或运行设置；上游 [CLI/MCP 运行限制](https://github.com/NVlabs/nanolize/blob/1eabee609a29f047d9212e2050ff4a72708984c3/docs/manual.zh-CN.md#L395-L403)能限制 author 次数和时长，不是插件短指令的参数，也不能当成总费用限制。无法落实就不启动自动任务。

例如 Codex 会话中的输入（不是 shell 命令）：

```text
$nanolize /path/to/clean-checkout scope=all unattended=off untested=keep public=off
```

这里从保留全部能力开始；要缩小功能范围，需明确列出放弃的能力。优先挑小项目或已有独立构建和测试的模块试跑；不能验证的实现先原样保留，C++ 的 ABI、取消/关闭时序和性能另按风险安排检查。确认选择后由用户提交，不开启无人值守、公开预览或上传。结果只作为候选分支和报告：查看覆盖缺口、范围与 diff，按目标仓门禁验收，不自动应用或合并。

## 验证边界

在 Linux / WSL 的独立 Python 3.12 环境，以固定提交构建的真实 CLI 实跑 `check.sh`：未授权未生成基线；用上游 [`synthetic_config`](https://github.com/NVlabs/nanolize/tree/1eabee609a29f047d9212e2050ff4a72708984c3/docs/examples/synthetic_config) 录制基线后，同仓候选工作树中保持行为的版本返回 `checks_passed`（0），刻意破坏合法假值的版本返回 `regressed`（1）。

`rewrite.py` 在含空格的独立路径上用 INIReader 实跑：AGY 1.6.4 未登录，自动降级到 Hermes；新候选通过 15 个冻结用例，输入工作树不变。显式选 AGY 则停在预检，不写候选目录。离线实跑上游 AGY 沙箱，确认可读作者工作区而看不到原版、私有验证目录或默认和自定义 Hermes 路径中的验证文件。路由和交付守卫离线复现：从 toolkit 根运行 `python3 -B -m unittest discover -s tools/nanolize/tests`。**未验证**登录后 AGY 的真实模型重写、全新机器、其他 OS、安装后行为和 ABI。
