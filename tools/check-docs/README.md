# Markdown 文档检查

只读检查 Markdown 行内链接和引用定义指向的本地文件。忽略纯锚点、外部链接和围栏代码块。检查器按行识别链接，适用于常见写法。解析范围以 CLI 的实际行为为准。

需要 Python 3.9 或更新版本，只使用标准库。可以独立检出 toolkit，也可以单独取本目录。下例从 toolkit 根目录运行。

```sh
python3 -I tools/check-docs/check_docs.py --root /path/to/repository
python3 -I tools/check-docs/check_docs.py --root /path/to/repository --readme-max 200
```

输出为 `path:line: 原因`。退出码 `0` 表示通过，`1` 表示发现文档问题，`2` 表示参数错误或目标目录不存在。省略 `--readme-max` 时不限制 README 行数。

家族或项目可以从自己的入口调用 `main`，传入文件名模式、ADR 目录、跳过的目录名和 README 行数默认值。工具独立使用时默认检查链接。命名模式只用于目标仓的 `docs/`，ADR 目录按仓库根的相对路径分段传入。项目配置和 CI 调用由采用方维护。

## 聚焦验证

在独立样例目录放一个 `README.md`，包含 `[示例](guide.md)`。创建 `guide.md` 后执行首条命令，预期退出 `0`。把链接改成不存在的文件再执行，应退出 `1` 并报告 `README.md` 的链接所在行。可传入不存在的仓根验证退出 `2`。

## 来源与许可

改编自 Apache-2.0 授权的 `bbt-framework` 文档检查器。本次让链接检查可以独立运行，将文件名模式、ADR 目录和默认阈值交由调用方提供。[源文件](https://github.com/yqm-307/bbt-framework/blob/ed4cedf8e661a71332923948a5bd08796e674de6/scripts/ci/check_docs.py) · [Apache-2.0](LICENSE)
