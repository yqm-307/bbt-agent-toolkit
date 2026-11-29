# C++ 注释瘦身与结构审计

[流程定义](pipeline.yaml) 用于整理 C/C++ 注释，同时发现应由代码结构解决的问题。

核心目标是减少维护真源。声明处负责公共契约，实现处只保留局部原因和不变量。核心循环保留函数级阶段说明和简短 stage 标记，删除逐行流程旁白。注释无法清楚表达一段责任时，流程生成结构候选，供后续代码重构单独处理。

## 范围

启动时必须选择处理规模，并由 `control.py` 写入冻结的 run state：

```bash
python3 pipeline/control.py start comment-cleanup "$WHOLE_RUN_ID" --scope whole-repo
python3 pipeline/control.py start comment-cleanup "$FILES_RUN_ID" --scope files \
  --file bbt/coroutine/detail/Processer.cc \
  --file bbt/coroutine/detail/Processer.hpp
```

- `whole-repo` 由 `inventory` 盘点整个目标仓库的候选范围。
- `files` 只允许修改列出的文件。其他文件可以作为只读的契约输入，不能被批次写入。
- `--file` 可以重复，必须使用仓库内相对路径，不能重复或越出仓库。
- `inventory.yaml` 同时记录 `requested_scope` 和 `effective_scope`。如果需要读取配对文件或公共声明，会在产物中说明读写边界。

## 流程节点

| 节点 | 产出 |
| --- | --- |
| `inventory` | 目标文件、声明/实现对、公共头、`detail`、排除项 |
| `classify` | 每条注释的处理分类与唯一真源 |
| `structure-audit` | 复杂 class 内嵌对象、缺少函数抽象、实现细节暴露等候选 |
| `dispatch` | 按范围、声明/实现关系切出的互不重叠批次 |
| `fan-out` | 主会话按批次派发子代理，记录轮次、句柄和并发上限 |
| `fan-in` | 主会话等待所有子代理返回，核对覆盖、越界、冲突和失败 |
| `verify` | 汇合后的完整 diff、代码等价、Doxygen、格式、文档链接和未覆盖项 |
| `review` | 未参与任何 fan-out 批次的独立审查 |

## 注释分类

- `redundant` 由函数名、类型名或代码直接表达，删除
- `stage` 核心流程阶段标记，压缩为短句
- `why` 解释原因、顺序、锁、所有权或生命周期，保留并简化
- `contract` 调用者需要知道的前置条件、失败语义或线程边界，保留
- `volatile-detail` 容易随实现变化的细节，删除
- `rewrite` 内容有价值但表达冗余、断裂、歧义或有 AI 味，重写
- `duplicate-contract` 与声明或其他文档重复，收敛到声明处
- `structure-candidate` 注释正在代替缺失的代码抽象，记录候选

## 产出约定

文件路径都相对于控制脚本返回的 `run_dir`。执行者按需创建 `artifacts/`，不向公开 pipeline 目录写运行状态。

| 产出 | 内容 |
| --- | --- |
| `artifacts/inventory.yaml` | 文件范围、配对关系、公共面、`detail` 面和排除项 |
| `artifacts/comment-candidates.yaml` | 注释分类、处理决定、唯一真源和证据位置 |
| `artifacts/structure-candidates.yaml` | 结构问题、建议责任边界、建议 `detail` 路径和影响面 |
| `artifacts/batches.yaml` | scope、批次数量、写入范围、只读输入、排除范围和验证命令 |
| `artifacts/batches/<batch-id>.yaml` | 单批次修改、保留项、删除项、阻塞项和结构候选 |
| `artifacts/fan-out/<round>.yaml` | 主会话的派发轮次、批次句柄、并发上限和派发状态 |
| `artifacts/fan-in/<round>.yaml` | 批次总数、返回数、成功/失败数、冲突、越界、未覆盖项和下一步事件 |
| `artifacts/verification.md` | 真实检查命令、退出码、产物路径和未覆盖项 |
| `artifacts/review.md` | 独立审查结论和逐项发现 |

## 使用

从工具箱根目录运行：

```bash
python3 pipeline/control.py validate pipeline/pub/comment-cleanup/pipeline.yaml
RUN_ID="comment-$(date -u +%Y%m%d%H%M%S)"
python3 pipeline/control.py start comment-cleanup "$RUN_ID" --scope whole-repo
python3 pipeline/control.py status comment-cleanup "$RUN_ID"
```

运行状态只通过 `pipeline/control.py` 管理。主会话是编排者，负责按冻结范围切批次、fan-out 派发、等待子代理、fan-in 汇总并推进 pipeline。子代理各自只写一个批次，不能共享写入文件。实际注释修改、验证和审查由流程执行者按目标仓库授权完成。流程不会因为发现结构候选就自动移动对象、修改 include 或改变公共 API。

## 验收重点

- 同一事实只有一个维护入口
- `.hpp` 与 `.cc` 没有重复契约
- fan-in 的批次数量、文件范围和子代理返回数一致
- 核心循环没有逐行旁白
- 并发、所有权、生命周期、失败和时序约束仍然可定位
- 代码 token、签名、控制流、字符串、include、目录和公共 API保持不变
- 结构问题进入候选报告，代码重构另行执行
