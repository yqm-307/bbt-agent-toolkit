# 每日巡检

[模板](pipeline.yaml)定义步骤和出口。执行者按 [Pipeline 规范](../../README.md)推进，调用 [Health Scan](../../../health-scan/README.md) 处理业务；控制器不执行脚本，也不创建定时任务。

## 基础信息（供路由预览）

| 项目 | 说明 |
| --- | --- |
| 定位 / 适用场景 | 对近期会话与代码仓做定期/按需健康巡检，发现重复问题、回归与异常并生成巡检报告 |
| 规模与结构 | 11 个推进节点（`collect → trace → cluster → map → rank → verify → sample → render → delivery`，含 2 个单次重试节点）、5 个终态、`max_steps: 11` |
| 体感耗时 | 中 · 约 5–15 分钟（仅作体感参考，取决于待采会话量与模型聚类/映射批次） |
| 读写与停顿边界 | **会联网、调用模型并写业务台账**（即使仅保存本地也不等于离线只读）；是否复盘与是否外部投递须在启动前确认授权 |
| 推荐执行方式 | 主会话推进或按既定授权交由后台子代理推进（定时或批处理友好） |
| 最终交付 | 本地巡检报告 `artifacts/report.md`（及按授权确认是否外部投递的回执） |

## 启动与续跑

在工具箱根目录操作。Linux / WSL 下准备 Python 3.11+、PyYAML 和 jsonschema，按上述两份文档配置。先确认会话、Git 采集范围（含 `outputs.kinds`）、外部访问、模型接收的数据范围和业务台账写权限。共享同一台账或复盘缓存时串行运行。默认不复盘、不投递。仅保存本地也会联网、调用模型并写业务台账，不等于离线试验。

```sh
python3 tools/pipeline/control.py validate tools/pipeline/pub/health-scan/pipeline.yaml
```

新巡检用 `start health-scan RUN_ID`，接手用 `status health-scan RUN_ID --history`。定时入口只需指定模板、唯一运行 ID、授权范围和交付方式；不要复制步骤或先运行旧的 prepare。启动后用 `report` 记录日期窗口、是否复盘和是否投递，不含原文或密钥。缺失时核对原始授权，不凭历史扩大权限。

## 执行当前节点

本模板使用控制器分配的私有目录 `pri/health-scan/runs/<run-id>/`，不采用独立运行示例的临时目录。跨次台账和复盘缓存放在仓库外。`RUN` 取返回的 `run_dir` 绝对路径，续跑沿用原目录。脚本以目录名生成标题，因此缓存目录以运行 ID 结尾。

`STAGE` 取当前节点名，`map-retry` 和 `verify-retry` 分别调用 `map` 和 `verify`。`sample` 默认抽查 3 条，`render` 可追加 `--leader-session` 和已知会话 ID。投递另见下文。

```sh
: "${RUN:?需指定运行目录}"
WORK="$RUN/cache/${RUN##*/}"
case "$STAGE" in map-retry|verify-retry) STAGE=${STAGE%-retry} ;; esac
case "$STAGE" in
  collect|trace|cluster|map|rank|verify|sample|render)
    mkdir -p "$WORK" "$RUN/artifacts" &&
      timeout 580 python3 tools/health-scan/scripts/hs.py "$STAGE" --run-dir "$WORK" ;;
  *) printf '%s\n' '不是数据处理阶段' >&2; exit 1 ;;
esac
```

- 每次只处理当前节点。保存末行 JSON 到 `artifacts/<阶段>-<尝试序号>.json`，核对阶段名、退出码、状态和回执列出的产物。`advance` 证据引用该相对路径、状态与失败/跳过数。抽查原文不写入历史。续跑先核对历史、当前尝试回执与文件，已完成只补推进；执行结果不明先阻塞，不盲跑。
- 脚本成功且产物齐备才可选 `ready`。`partial` 有可用产物且符合当前节点要求时可继续，但必须保留异常。`map`、`verify` 超时或失败占输入超过 10% 时，各可在原目录选一次 `retry`，先确认旧进程已停止。缺必要产物、回执非法或失败且不能重试选 `failed`。缺授权或回执 `blocked` 时用 `report --kind node.blocked` 记录原因，原地等待。
- 无回执时只记录退出码、阶段和脱敏原因，不伪造 JSON 回执。数据处理阶段除可重试的超时外均按失败处理。阻塞标记仅作记录，执行者须在解除原因并上报 `node.unblocked` 后才继续。
- 报告以每阶段最后有效结果为准，未解决的 `partial`、失败批次或台账异常都算不完整。将 `$WORK/report.md` 移至 `artifacts/report.md`，仅替换 `{FLAGS}`（必要时标注结果不完整）、`{CONCLUSION}`（仅据报告概括）、`{ANOMALIES}`（异常、抽查和重试情况）。保留 Top 5 和校验注释。交接时若报告已移动，核对后继续，不重新渲染覆盖。
- `delivery` 不是脚本名。仅明确要求且获准投递时，先核实同一运行的投递状态，再执行 `python3 tools/health-scan/scripts/hs.py deliver --run-dir "$RUN/artifacts"`。禁止 `--force`。须有成功回执和对应的 `artifacts/delivered.json`；确认已送达的不重发。凭据检查拦截按拒绝处理，不复制命中内容，不绕过检查。外部结果未知、回执与台账不一致时阻塞核对。

返回业务结果、报告位置、是否确认投递和异常摘要。定时执行时不完整、拒绝或阻塞均不得报成功。离线验证用临时控制器副本和隔离库走各出口，不执行真实采集或发送；流程验证不代表已部署或实际送达。
