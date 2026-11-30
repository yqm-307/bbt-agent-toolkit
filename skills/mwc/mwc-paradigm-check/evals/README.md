# mwc-paradigm-check 评测入口

## 复建输入

```bash
python3 evals/setup_fixtures.py <target-dir>
```

生成两个 git 仓（仅依赖 Python 标准库与 git，脚本自带状态自检）：

- `<target-dir>/fixture-repo`：已有事件范式与文档规范（baseline 提交），外加 2 个未跟踪新产出 `events/handler_signup.py`、`docs/guide-signup.md`。用例 1、2 的工作目录。
- `<target-dir>/fixture-trivial`：baseline 提交 + `app.py` 两行日志措辞改动（未提交，+2/-2）。用例 3 的工作目录。

## 运行用例

用例 prompt 与 expectations 见 [evals.json](evals.json)。按 skill-creator 的 run-and-grade 流程，每条用例同一轮派「带 skill」与「不带 skill」两个执行者：

- 带 skill：先 `skill_view(name='mwc-paradigm-check')` 再按方法处理。
- 不带 skill（baseline）：**明确禁止加载被测 skill**。iteration-1 有 2 个 baseline 自行加载了它（description 触发强），对照失效，已剔除重跑。
- 执行者无子代理派发能力时，把拟派发的审查包写出来代替实际派发，并注明未实际派发。

## 已跑记录与限定

- iteration-1（2026-11-30，Hermes 子代理执行，3 用例 × 带/不带，每配置 n=1）：按用例等权通过率 91.7% vs 78.3%，平均耗时 42.5s vs 76.5s。小 fixture、强模型，偏离发现接近上限；差异主要在审查契约与耗时，不是稳定提速结论。
- 评分针对当时的 expectations；其后新增的判定要求（检查/修复授权、点名范围、降级不冒充独立等）在 [../tests/scenarios.md](../tests/scenarios.md)，**未重跑模型评测**。
- 原始运行数据（响应、评分、时序、污染样本）按仓规不入库；本目录只提供可复建的输入与用例。

## 检查本脚本

在临时目录运行 `python3 evals/setup_fixtures.py <tmp>/fx`，退出码 0 且自检通过即输入复建可用；本次提交前已实跑并与 iteration-1 所用 fixture 逐文件比对一致。
