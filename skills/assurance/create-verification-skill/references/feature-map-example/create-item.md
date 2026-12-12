# 创建与持久化条目（CLI / HTTP 服务示例）

允许用户通过 CLI 或 HTTP API 创建带标题的条目，拒绝非法空标题，并在独立只读查询与进程重启后确认数据真实落盘。

## Sub-features

- `create-http`：通过 HTTP 接口创建条目并返回新建 ID。
- `create-cli`：通过 CLI 命令行创建同结构条目。
- `create-invalid-reject`：标题为空时明确拒绝且不写入存储。
- `create-persist-restart`：重启隔离服务后仍能只读查回已创建条目。

## How to get to it (user POV)

- 向本地隔离服务发送 `POST /api/v1/items`。
- 在终端执行 `myapp item create --title <title> --format json`。

## Driving it with scripts/verify_harness.sh

Preconditions:

- 隔离实例已在 `http://127.0.0.1:$APP_PORT` 就绪，且使用空初始化后的 `$APP_DATA_DIR`。
- `scripts/verify_harness.sh doctor` 返回退出码 `0` 且打印预期端口、数据目录与构建版本。
- 当前不存在标题为 `verify-sample` 的条目。

- **HTTP 创建**：发送创建请求。运行 `curl -sS -w "\n%{http_code}" -X POST "http://127.0.0.1:$APP_PORT/api/v1/items" -H "Content-Type: application/json" -d '{"title":"verify-sample"}' > "$EVIDENCE_DIR/create-http.txt"`。末行状态码为 `201`，响应体含新建 `id` 与 `"title":"verify-sample"`。
- **非法输入拒绝**：发送空标题请求。运行 `curl -sS -w "\n%{http_code}" -X POST "http://127.0.0.1:$APP_PORT/api/v1/items" -H "Content-Type: application/json" -d '{"title":""}' > "$EVIDENCE_DIR/create-invalid.txt"`。状态码为 `400`，错误体指明标题不能为空。
- **CLI 创建**：从终端再建一条。运行 `APP_DATA_DIR="$APP_DATA_DIR" myapp item create --title "verify-cli" --format json > "$EVIDENCE_DIR/create-cli.json"`。退出码为 `0`，输出 JSON 含 `id` 与 `"title":"verify-cli"`。
- **重启并只读二次核验持久化**：执行隔离实例重启（`scripts/verify_harness.sh restart` 后再跑 `doctor`），再运行 `curl -sS "http://127.0.0.1:$APP_PORT/api/v1/items" > "$EVIDENCE_DIR/list-after-restart.json"`。输出列表同时包含 `verify-sample` 与 `verify-cli`，且不包含空标题脏记录。

## Gotchas

- 仅凭创建接口返回 `201` 不构成持久化证明，必须通过独立只读接口或重启后二次回读确认落盘。
- CLI 默认输出面向人读的对齐表格，自动化断言必须显式加 `--format json`。
- 清理阶段只停止本次记录的 PID 并删除 `$APP_DATA_DIR`，绝不能按进程名 `pkill myapp`，也不得删除 `$EVIDENCE_DIR`。
