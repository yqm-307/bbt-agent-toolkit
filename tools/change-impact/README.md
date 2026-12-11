# Change Impact Brief

比较两个 Git 提交快照，把改动文件映射到 CMake 目标，沿反向链接图查找直接消费方和关联测试目标。`test` 为 QA 提供候选用例范围，`review` 为 Reviewer 提供契约和覆盖核对项。简报是线索，不是测试清单、审查结论或质量门禁。

## 使用

需要 Python 3.11+（标准库 `tomllib`）、支持 `rev-parse --end-of-options` 的 Git（建议 2.30+）及本地可读的 Git 对象。无需 CMake、网络或 Python 第三方包。在 POSIX/Linux（含 WSL）使用；未验证原生 Windows 或 macOS。`--root` 指向消费仓根目录（普通仓、linked worktree 或 bare 仓）；`--rules` 是显式传入的本地预设文件，不从 Git 快照自动选取。

从 toolkit 根目录执行，例如：

```sh
python3 tools/change-impact/change_impact.py \
  --root /path/to/repo --base HEAD~1 --head HEAD --rules /path/to/preset.toml \
  --mode test --format markdown
```

审查时用 `--mode review`；程序读取用 `--format json`。两个 revision 都必填，可传常见 ASCII ref 名、提交 ID 或 `HEAD~1`、`branch^2` 之类的祖先表达式。不接收选项形态、范围、reflog、`rev:path` 或任意对象查询。两端直接比较，不自动寻找 merge base；要比较分支共同祖先时，先由调用方选定 base。改名按删除旧路径、添加新路径处理；未提交或未跟踪的文件不参与。工具不 checkout、不运行 CMake 或项目命令、不获取缺失的远程对象。

### 消费仓预设

```toml
[targets]
test_globs = ["test_*", "*_test"]
exclude_globs = ["*_header_selfcheck", "*_test_support"]

[owners]
"include/codec/*" = "codec"
"src/runtime/*.cpp" = "runtime"
```

- 两张表及两个数组键均须出现；可用空数组或空 `[owners]`。`[owners]` 的值是单个目标名或别名。glob 使用 Python `fnmatchcase`（区分大小写，`*` 可以跨 `/`）。owner glob 匹配仓库相对路径，target glob 匹配目标名或可解析的别名。
- 每个快照中显式匹配优先，不与自动归属叠加。多个 glob 指向不同目标时保留这些配置线索并报告重叠；配置目标未被静态观察到时，也保留并标出缺口，不伪造链接。无显式规则时，只使用可匹配到同快照常规文件的字面源码声明；不按目录猜归属。
- `test_globs` 只负责把目标归为候选测试，不识别 CTest 用例。`exclude_globs` 隐藏匹配目标的归属与关系输出，但允许有证据的路径经过这些中间节点，如 test-support 库。

## 怎么读结果

JSON 的 `schema_version` 为 `1`。`base`、`head` 是完整提交 ID，`changed_files` 是排序去重后的全部改动路径，`mode` 为请求的角色。`modules` 按 `target` 排序；除 `target` 字符串外，各项如下：

| 字段 | 含义 |
| --- | --- |
| `changed_files` | 归属到该目标的改动路径；同一路径可能属于多个目标 |
| `direct_consumers` | head 中直接引用该目标且未作为候选测试列出的本地目标 |
| `direct_tests` | head 中有直接链接线索的候选测试目标 |
| `downstream_tests` | head 中可经多跳反向链接到达、且未列为 head 直接候选的测试目标 |
| `base_only_relationship` | 对象，按上述三种关系字段分别列出在 base 出现、但未在 head 同一类别出现的目标 |

模块中的文件与关系数组均为排序去重的字符串。删除文件的归属看 base，新增文件看 head，改动文件可保留两侧不同的归属。两侧独立查询可达性，不跨快照拼接路径或合并分类。例如，`T` 从 base 的直接测试变成 head 的间接测试时，会同时出现在 `base_only_relationship.direct_tests` 和 `downstream_tests`，但不会出现在 `direct_tests`。有历史差异时，`gaps` 另有同名提示，Markdown 按类别单列历史关系；不要把历史关系当作 head 的用例覆盖。更改测试目标自己的源码可产生归属条目，并不制造自环。

`gaps` 是对象数组，每项含 `code`、`snapshot`（`base` / `head` / `both`）、`location`（路径、位置、目标名或空字符串）和 `message`。`recommendations` 给出角色相关的 `action` 和 `reason`。Markdown 显示相同的核心信息。错误（参数或预设无效、无法解析提交、缺失要读取的 Git 对象等）退出非零并写 stderr，不输出成功简报；退出 0 仍可能有缺口。空候选列表不是零风险；高扇入不是缺陷，链接边也不证明某个用例必跑。

## 静态边界

- 从快照根 `CMakeLists.txt` 跟随 `add_subdirectory` 与本地 `include`，只读取快照中已跟踪的常规 `CMakeLists.txt` / `*.cmake` 文件。仅解析字面路径，或带字面后缀的 `${CMAKE_CURRENT_LIST_DIR}`（当前脚本目录）、`${CMAKE_CURRENT_SOURCE_DIR}`（当前源码目录）、`${PROJECT_SOURCE_DIR}`（当前或父目录作用域中已确定的 `project()`）。`include` 保留调用方的源码目录；子目录可以用自己的 `project()` 改变继承来的锚点，不影响父目录。条件执行导致锚点不唯一时不猜；不会展开任意变量，也不跟随未引用脚本、软链接、子模块或外部文件。
- 批量检查改动路径两端的 blob 是否可用（子模块只读 gitlink）；只在从根访问脚本时读取内容。未改动且未到达的脚本 blob 缺失不阻断；改动路径的 blob 或已到达脚本的 blob 缺失则退出非零，不输出成功简报。脚本内容按 Git 对象 ID 共用有界缓存，单个脚本最多读取 1 MiB；超过上限则退出非零。
- 观察 `add_library`、`add_executable`、同源码目录的普通 `target_sources` 与本地目标间的 `target_link_libraries`，归一化可解析的 alias。除上述脚本路径锚点外，不求值分支、选项、变量、生成器表达式或宏/函数，也不解释目录可见性、动态源码/链接、`FILE_SET` 或测试注册。静态边甚至可能出自互斥分支；遇到重要缺口，结合预期配置、真实调用和用例断言核对。
- 首版不接复杂度报告、NPath 或历史共变；没有函数配对、通用阈值判定或历史采集，也不接收这些参数。

## 聚焦检查

用上例预设，将已存在的 `REPO` 和 `PRESET` 代入：

```sh
python3 tools/change-impact/change_impact.py --help
python3 tools/change-impact/change_impact.py \
  --root "$REPO" --base HEAD --head HEAD --rules "$PRESET" --mode test --format json |
  python3 -c '
import json, sys
brief = json.load(sys.stdin)
assert brief["schema_version"] == 1 and brief["base"] == brief["head"]
assert brief["changed_files"] == brief["modules"] == []
assert any(gap["code"] == "static_cmake" for gap in brief["gaps"])
'
```

上面的检查只断言 CLI 的同提交比较结果。WSL 上还实跑了两类检查：临时 Git 仓断言 head 与历史分类分离（含 JSON、Markdown、删除及改类），并检查缺失 blob 是否按“到达或已更改”决定退出且失败时无成功输出；消费仓的两段 infra 历史回放核对了 net 的 HTTP/Redis/RPC 消费方及下游候选、schema 的两个直接候选。这些是静态证据，未运行 CMake 配置、构建或实际用例，也未验证跨平台和干净宿主兼容性。
