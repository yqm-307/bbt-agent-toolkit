# Health Scan

从 Hermes 会话与可选的 Git 历史里筛出重复的手工操作、规则失效和修复回归。脚本做采集、归并、记账和报告；模型核实原始证据是否成立、是否为同一问题。此工具独立于 [YAML Pipeline 运行时](../pipeline/README.md)，不修改它的运行库。

## 前置条件

- Linux 或 WSL、Python 3.10+、`jsonschema`（按 [PyPI 安装说明](https://pypi.org/project/jsonschema/) 安装于所用解释器）。Git 历史采集另需 `git` 和 `find`。仅在 Linux/WSL 验证。
- `collect` 从指定 Hermes profile 的 `state.db` 只读采集会话；该库须具备 `sessions` 和 `messages` 表及当前 Hermes 会话字段。它也会读取两个公开 GitHub releases 源，源失败会记在回执里。用既有脱敏中间产物试运行时，不必执行 `collect`。
- 模型阶段需要调用方提供 HTTPS OpenAI Chat Completions 兼容端点。只在获准把会话片段、规则或 Git 差异发送至该端点时运行。脱敏拦截只是辅助，不替代调用者的数据授权。

| 配置 | 作用 |
| --- | --- |
| `BBT_HEALTH_SCAN_PROFILE` | Hermes profile 目录；默认 `$HERMES_HOME`，否则 `~/.hermes`。默认报告写到该目录的 `reports/health-scan/<日期>/`。 |
| `BBT_HEALTH_SCAN_GATEWAY` | 完整 HTTPS Chat Completions URL；无默认服务。 |
| `BBT_HEALTH_SCAN_MODELS` | 按顺序配置 `模型名=凭据环境变量名,备用模型名=备用凭据环境变量名`。对应值优先取环境变量，否则取 profile 的 `.env`；不要把值填进列表。 |
| `BBT_HEALTH_SCAN_CODE_ROOTS` | 可选，冒号分隔的 Git 扫描根目录，不配置就不扫仓库。 |
| `BBT_HEALTH_SCAN_DB` | 可选，跨次台账路径，默认 `~/.bbt/pipeline/health-scan.db`；试运行请指向独立测试库。台账记录摘要、证据引用和判断，不复制会话原文或补丁。 |
| `BBT_HEALTH_SCAN_RULES_FILE` | 可选，最多 6000 字的适用规则文件；内容参与核实及版本比较。 |
| `BBT_HEALTH_SCAN_FIX_REPOS` | 可选，冒号分隔的 Git 仓库根目录；仅明确获准发送其有界 Git 差异时配置。未配置不自动断言 Git 修复。 |
| `BBT_HEALTH_SCAN_DELIVERY_SCRIPT` | 可选，已有投递适配脚本的路径。它接收 stdin 正文及 `--title`、`--source`、`--level`，退出 0 表示已接受。未配置不发送。 |

## 一次不投递的运行

在组件目录执行，确保 profile、网关与模型链已配置。`run_dir` 与台账应在仓库外，且单次运行独享该输出目录。

```sh
run_dir=$(mktemp -d)
export BBT_HEALTH_SCAN_DB="$run_dir/shadow.sqlite"
for stage in collect cluster map rank verify render; do
  python3 scripts/hs.py "$stage" --run-dir "$run_dir" || break
done
```

每一步末行是 JSON 回执；`partial` 有未完成项，即使进程退出码为 0 也不能视为全量通过。读 `report.md` 即可；只有接入了受控投递时，才填写报告中三个预留字段并运行 `deliver`。不要改动 Top 5 及其校验清单。安装、启用调度、替换原脚本均由部署方明确安排；此目录不会自动执行。

- Top 5 只列新增、影响扩大和回归。未修的旧问题留在「待处理」；误报与不修仅限已核实的场景。
- 旧判断重用要求候选和整组证据一致；后到的回复改变核实片段时会重查。以独立事件时间计分，最近 3 次、30 天半衰期，低于 1 或规则换版就重查。同一次反复扫不延长证据寿命。
- 仓库有提交不代表改动已启用。自动确认从观察到生效时起算；操作者若有更早的生效证据，可运行 `decide --issue-id <编号> --by <决定人> --reason <依据> --fixed-at <带时区的ISO-8601时间> --evidence <证据引用>`。不加后两项则记录明确不修。
- 单次回归可凭一条修复后确证事件上榜。只有日期且与修复时间重叠时，标待复核，不猜先后。未被上游聚合的事件只做有界词面匹配，完全换一种说法仍可能漏报。未核实、规则冲突或证据不足不会按新问题计数。

## 验证

```sh
python3 -B -m unittest discover -s tests
python3 scripts/hs.py --help
```

测试使用合成证据与临时台账，不需要网关或真实 profile。模型影子校验可用隔离台账和脱敏样本覆盖跨日重复、同标题不同根因、正常操作的误报、修复前历史与修复后单次回归；影子测试不证明生产调度、真实投递或其他 Hermes 数据库版本的兼容性。
