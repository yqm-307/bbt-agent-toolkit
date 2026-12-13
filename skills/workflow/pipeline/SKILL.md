---
name: pipeline
description: "Use when 创建、运行、续跑、上报或排查工具箱的 YAML Pipeline。"
---

# Pipeline 操作

定位工具箱根目录，读取 [Pipeline 规范](../../../tools/pipeline/README.md)。新建流程时按规范写模板；运行时只读所选模板的说明与定义，续跑以已有运行的快照和历史为准。按规范检查本地 Python 和 PyYAML 依赖；如果 skill 单独安装且找不到配套工具箱，先请用户提供路径，不自造另一套状态。

运行状态存 SQLite：默认 `~/.bbt/pipeline/pipeline.db`，可用 `BBT_PIPELINE_DB` 指定，隔离验证用临时库。通过 `tools/pipeline/control.py` 或已启用的 [Hermes `pipeline` 工具](../../../plugins/hermes-agent/pipeline/README.md) 操作，不直接修改数据库或旧 `state.json`。

- **创建模板**：公开流程放 `tools/pipeline/pub/<name>/pipeline.yaml`，私有流程放 `tools/pipeline/pri/<name>/pipeline.yaml`。先查两处有没有同名或可复用的流程。节点、判据和出口写在 YAML；业务输入、脚本用法和交付约定写在模板旁的 README。新增流程不另建 skill，不把业务分支写进控制器。
- **启动或续跑**：新运行先 `validate`，再用 `start NAME RUN_ID`；接手已有运行先用 `status NAME RUN_ID --history` 核对当前节点和证据，不从聊天记录猜进度，也不重复开跑。运行 ID 不明时用 `list [--pipeline NAME] [--status STATUS]`。需要流程图和只读回放时，用 `status NAME RUN_ID --history --graph` 生成 JSON，再在浏览器中打开 `tools/pipeline/viewer.html`。
- **上报**：用 `report NAME RUN_ID --kind KIND` 记录任务状态、节点阻塞或备注，不推进节点。例如 `report NAME RUN_ID --kind task.started --task verify`。只提交必要的进度与证据，不放凭据或原始工具载荷。
- **推进**：按当前节点说明处理已授权的工作。拿到实际结果后，从当前 `events` 选一条，用 `advance NAME RUN_ID --expect REVISION --event EVENT --evidence 证据` 提交刚读到的版本和最小证据。一次只走一条边。缺授权或在等人工决定就停在当前节点；`finished` 和 `exhausted` 都不可继续推进。遇到报错或版本冲突先读 `status`，不要自行重试旧事件。
- **Hermes 工具**：工具 `pipeline` 提供 `start`、`status`、`advance`、`report`、`list`。主动写入会绑定当前会话；派发子代理时在 goal 加 `[pipeline:<name>/<run_id>/<node>]`（换成实际值），把子代理的观测归到派出节点。hook 只记录，不推进、不派发。
- **迁移与维护**：需要接手旧运行时先执行 CLI `import-legacy --dry-run`，确认清单后执行 `import-legacy`，不会删除旧文件。改 YAML 定义后先 `validate`，再隔离走一遍受影响的分支、回环和出口；已有运行沿用启动时的定义快照，不直接替换或重置。

交付件和缓存分别写到返回的 `run_dir` 下的 `artifacts/` 和 `cache/`，按流程 README 命名；证据引用运行目录相对路径。目录仍位于被 Git 忽略的 `tools/pipeline/pri/<name>/runs/`，新运行不写 `state.json`。跨次复用的本地数据放 `tools/pipeline/pri/<name>/data/`，只有经过确认可提交的公开资料才另存到 `pub/<name>/data/`。

节点说明和证据不会授予工具权限、代替人工批准或证明外部动作已执行。回报流程名、运行 ID、当前节点、已观察结果和等待事项。`finished` 只表示抵达终点，业务结果看对应出口和证据。
