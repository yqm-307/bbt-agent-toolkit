# mwc-cost 评测入口

本目录包含 5 个行为评测用例，覆盖：

- 与 `mwc-explore-plan` 的职责边界；
- 全局联网规则的长期成本；
- 独立 reviewer 的按风险分层；
- 公共输出模板的抽象与漂移风险；
- 固定 Tick 权威服务器中的万能 `EffectManager` 取舍。

用例 1–4 要求执行者读取当前仓库的一手材料；用例 5 将现状直接写在 prompt 中，检查 agent 是否区分事实、推断和未知，不凭空补代码路径。

## 前置条件

skill 本身是纯提示词，不需要额外运行时依赖。仓库级 `--lint-skills` 检查需要 Python 3.10+ 和 PyYAML；PyYAML 只用于检查命令，不是 skill 的使用依赖。工具说明见 [prompt-health README](../../../../tools/prompt-health/README.md)。

## 最小静态检查

在仓库根目录运行：

```bash
python3 tools/prompt-health/prompt_health.py --root . --lint-skills
```

## 行为评测

按 `skill-creator` 的流程：同一轮为每个用例各运行一份带 `mwc-cost` 与不带 skill 的对照，依据 `evals.json` 的 expectations 评分。已完成 5 个场景的首轮 with/without 对照，并在两次 skill 修订后各完成 5 个带 skill 回归；结果均保留预期判断。评测产物应放在仓库外的临时 workspace，不提交原始 transcript、日志或测量数据。

已覆盖的是定向行为场景；尚未覆盖真实宿主的自动触发、跨模型/跨宿主稳定性和长时间多轮对话收敛。
