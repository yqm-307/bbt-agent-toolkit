# Go：gofmt

默认使用 Go 工具链自带 `gofmt`；项目已采用 `gofumpt` 等工具时按其约定。gofmt 用 tab 缩进、空格对齐，没有独立的行宽或风格配置，不套其他语言的配置。

## 工具和首次试跑

`command -v gofmt` 找 bin；有 Go 时用 `go version` 和 `go env GOROOT` 核所选 `gofmt` 是否来自同一工具链。`gofmt` 没有 `--version`；独立 bin 以同一官方归档的 `go/VERSION` 为准，不用 PATH 上另一份 Go 冒充版本。缺工具时按选定 Go 版本和 OS/CPU 从[官方分发](https://go.dev/dl/)取得，核发布方 SHA256，安装须获授权。运行 gofmt 不需要 `go.mod`、项目依赖或编译器；旧工具链不保证识别新语法。

```bash
gofmt -h
gofmt -l src/foo.go src/bar.go
gofmt -d src/foo.go
```

`-l` 和 `-d` 都只读。`-l` 要同时看**退出码和 stdout**：非零是错误，按 stderr 查读取或语法问题；退出 0 且 stdout 有文件名仍表示有格式差异；退出 0 且 stdout 为空才是 clean。用显式文件清单避开 vendor 和生成物。

`gofmt <文件>` 输出格式化内容到 stdout；授权写回才用 `gofmt -w <文件>`。不要附带 `-s`（简化）或 `-r`（重写）；gofmt 自身也可能重排 import 或注释，需要区分是否超出任务范围。选项见 [gofmt 文档](https://pkg.go.dev/cmd/gofmt)。
