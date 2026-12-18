# bbt-check：C++ 静态检查

在可信目录保留整个 `tools/lint/`，与待查源码分开。以下命令从工具箱根目录执行。语义检查只用 Python 3.11+ 标准库和 LLVM [clangd](https://clangd.llvm.org/installation)，需要本机 C++ 头文件和编译数据库。Linux/WSL 的参考环境为 clangd 23.1.0、GCC 15、C++17；其他 clangd 版本的 AST 扩展、其他平台和交叉编译未验证。把可信 clangd 所在的绝对目录放入 PATH，先核对 `clangd --version`。无需额外的框架仓库、编辑器或 lizard。

## 选择目标

`ROOT` 是待查源码目录，`CDB` 是与源码一致的 `compile_commands.json` 路径（例如 CMake 在配置时启用 `CMAKE_EXPORT_COMPILE_COMMANDS` 后生成）。默认使用 `$ROOT/compile_commands.json`。命令行给出的相对 `--cdb` 从调用目录解析。

```sh
python3 -IB tools/lint/bbt_check.py --root "$ROOT" --cdb "$CDB" --lang zh
python3 -IB tools/lint/bbt_check.py --root "$ROOT" --cdb "$CDB" --check B01 --check B22 --format json
```

- 必须用 `-I` 隔离导入。默认递归检查 `.cc`、`.cpp`、`.cxx`、`.C`、`.c++`，跳过 `.git` 目录。用可重复的 `--tu src/main.cc` 明确限定翻译单元，路径相对 `ROOT`。建议使用源目录或显式文件列表，避免把构建产物算入目标。输入为 UTF-8，不跟随源码软链。头文件由包含它的翻译单元解析，不自动作为独立目标，也不保证检查头中的所有定义。
- `--check` 可重复，接受短 ID、完整键或去掉 `design.` 的名称。省略时运行通用包和显式加载包中未标记 `opt_in` 的规则。`--option RULE.KEY=INT` 可重复；值须为正十进制整数，同一键不可重复，选项不自动启用规则。默认英文，`--lang zh` 切换通用诊断与指导。`--format diagnostic`（默认）输出位置和按键去重的修复示例；`--format json` 含实际包版本与契约、`checks`、`targets`、`parsed`、`metrics`、`findings`、`guidance`、`gaps` 和 `exit`。`tu_ast` 是主 AST 请求次数，不代表编译器内部解析次数。
- 引擎以白名单重建仅语法分析参数，不执行数据库命令，不加载项目 clangd 配置。每个目标文件只能有一种明确的分析配置。冲突、缺项、解析错误、超时均视为未完成。`--timeout` 默认 12 秒，限制请求发出后的响应等待和正常退出等待，不限制写入或总耗时。请重新生成目标的编译数据库或缩小 `--tu` 范围，不要猜测宏和包含路径。

## 结果与规则

默认严格模式。`0`：所选检查完成，无命中或仅 warning；`1`：检查完整且存在 error；`2`：检查失败或覆盖不完整，包括零目标、插件失败、未知键。`2` 优先于 `1`，已发现的诊断仍保留。`--advisory` 仅把违反契约的 error 降到 warning，不改变事实或缺口。接入构建时按进程退出码判断，不要用命中条数代替；工具不会自动安装门禁。

通用包给出风险候选，不证明发生了未定义行为。前十项查借用建立、同一对象修改和旧借用再次使用，L01 查写入参数来源。这里只列 ID 和触发条件，完整键见 JSON。

| ID | 取值或借用 | 后续操作 |
|---|---|---|
| B01 | vector 下标、front 引用 | push_back |
| B06 | vector back 引用 | pop_back |
| V02 | vector 下标、front、back 引用 | resize、reserve、clear |
| V03 | vector 下标、front、back、at 引用 | emplace_back |
| V04 | emplace_back 返回的引用 | 后续 push_back、emplace_back |
| V05 | vector back、at 引用 | push_back |
| B22 | string_view | 原 string 用 `+=` 追加 |
| S19 | string_view | 原 string 赋值、assign、append、push_back、clear、resize、reserve |
| I01 | vector begin、cbegin 迭代器 | push_back、emplace_back、clear、reserve、resize、erase |
| U01 | unique_ptr 的 get 裸指针、解引用取得的左值引用 | reset |
| L01 | 不同局部 string 的 data 和 size | 标准窄输出流 write |

限函数内的直接关系和受支持的控制流。不推算容器容量、擦除位置或实际可读字节数；复杂别名和跨函数传播不在范围内。被识别但不能判定的借用流报 `BORROW_FLOW`。零命中不等于不存在其他风险。

### 按需栈风险检查

```sh
python3 -IB tools/lint/bbt_check.py --root "$ROOT" --cdb "$CDB" \
  --check S01 --check S03 --option S01.warn_bytes=512 --lang zh
```

- `S01` 检查函数内自动存储对象。按值结构化绑定只度量底层对象一次；跳过全局、静态、线程局部、指针、引用和已知的小句柄（如使用默认删除器的 `std::unique_ptr<T>`）。不会因模板名字相同而跳过带自定义删除器、分配器、比较器或其他未知内联状态的对象。定长数组使用 `verified_array_extent`（含多维数组与能确认元素大小的正长度 `std::array`）；具名非模板类和结构体通过声明处的 `clangd_hover` 提供布局线索。`std::array` 只按常见标准库的连续元素布局估算，不验证特殊实现。无法确认布局时报告 `S07/STACK_LAYOUT_UNKNOWN`，不填估计字节数。
- `S03` 报告 VLA（包括由 `typedef` 或 `using` 引入的 VLA）及实际的 `alloca` 或相应编译器内建调用，不使用字节阈值。普通命名空间中的同名函数即使经系统头宏展开，也不是动态栈分配。
- `S01.warn_bytes` / `regular_bytes` / `high_bytes` 默认 `512 / 1024 / 2048`；恰好达到阈值即进入该级别，命中仅为 warning。未知域和非协程域可用 `S01.unknown_*` 和 `S01.non_coroutine_*` 覆盖这三个值；未覆写的值继承对应的基础阈值。每组有效阈值必须满足 `warn_bytes <= regular_bytes <= high_bytes`；拼错的 `S01.*` 键或逆序阈值均退出 `2`。
- 默认执行栈归属是 `unknown_domain`。受信任插件可以提供 `coroutine_reachable` 或 `non_coroutine` 的正向证据；未标注不表示在原生线程栈上。文本与 JSON 的 `stack_coverage` 区分所扫 TU、缺少命令、已经测量及布局未知的对象。AST 输入或栈上下文失败单列为 `S07`，不改写挂起契约的 `A07`。两条规则不度量参数、闭包捕获、编译后的真实帧或整条调用链。

## 受信任插件（接口 1）

用可重复的 `--plugin /absolute/install/demo/plugin.json` 指定扫描树外、固定且受信任的清单。使用方在扫描前审核清单和代码，不能从待查仓库生成或选择清单。插件是同进程 Python 代码，**没有沙箱**。摘要用于发现内容漂移，不是签名。安装目录和文件不能用软链；只从清单旁的 `plugin.py` 加载，不搜索待查目录。清单示意（替换摘要占位符）：

```json
{
  "package": "demo", "version": "1.0", "api": 1,
  "sha256": "<plugin.py 原始字节的 SHA-256 小写十六进制>",
  "contract": "demo-v1", "headers": {"api.hpp": "<契约头原始字节的 SHA-256 小写十六进制>"}
}
```

清单中的头路径默认相对 `ROOT`。消费外部依赖时，用可重复的 `--header-root PACKAGE=DIR` 为指定包改用契约头根目录，例如 `--header-root "bbtco=$BBT_COROUTINE_SOURCE_DIR"`（仍须用 `--plugin` 加载相应清单）。`DIR` 必须是已存在的规范绝对目录，不得经过软链或包含工具安装目录。每个包只允许指定一次；未加载的包、无契约或无固定头文件的包不能使用此选项。头文件不存在、经过软链、越界或摘要不匹配时拒绝加载该插件，不回退到 `ROOT`。JSON 的 `packages[].header_root` 记录各包实际使用的目录。

框架包必须指定契约头；不依赖框架的插件可声明 `contract: "none"` 和空 `headers`。`--header-root` 只改变契约头的校验位置，不改变 `ctx.root`、扫描目标或编译数据库的包含路径；编译数据库须已包含实际依赖路径。核对头文件摘要不代表调用一定解析到该头，插件仍须核对声明来源；证据不足要报缺口。升级或回退时一起固定工具、插件、契约头与选项，不自动降级或跳过包。

插件导出与清单一致的 `API`、`VERSION`、`CONTRACT` 和非空 `CHECKS` 列表。用 `from design import Check`，按 `Check('X01', 'demo', 'contract', run, guidance=guide)` 注册；键为 `design.demo`，ID 和短名均为别名，全局不可冲突。`run(ctx, result)` 读取 `ctx.ast(result, 'NO_AST')` 中的相对路径和树；依据 `ctx.lang` 提供消息。缺证据调用 `result.gap('NO_AST', 'file.cc:12: reason')`，自有缺口码在 `Check` 的 `missing_codes` 声明。

`ctx.header_root` 是本包契约头的 `Path`；`ctx.pinned_headers` 是只读映射，键是清单中原样的相对路径字符串，值是通过校验的原始 `bytes`（无固定头时为空）。插件应使用 `ctx.header_root` 核对契约头来源；待查仓库的源码和本地声明仍以 `ctx.root` 定位。

`result.add(file, line, symbol, message, facts)` 默认为 `candidate`。报告契约错误时再传 `status='violation', contract='具体契约引用'`，`facts` 必须是非空证据字典。此时 `guide(zh)` 必须返回含非空字符串 `title`、`why`、`bad_example`、`caveats` 的字典及非空 `solutions` 列表，每项含非空的 `intent`、`advice`、`example` 字符串。缺契约、证据或修法时保留可输出的诊断并退出 2，提示模式也一样。工具验证结构，插件负责证据真实性。

可在同步、返回 `None` 的 `prepare(ctx)` 中把需要查询的头路径加入 `ctx.declarations`。相对路径仅限 `ROOT`；绝对路径仅限可重复指定的 `--dep-root DIR`，这些目录通过 `ctx.dep_roots` 以 `Path` 元组提供。每个 `DIR` 必须是已存在的规范绝对目录，不得经过软链、等于 `ROOT`、包含工具安装目录或重复指定。只接受不经过软链的普通 `.h/.hh/.hpp/.hxx` 文件；`--header-root` 不授权声明探测，`--dep-root` 也不会给编译数据库添加包含路径。要求各主文件具有相同的过滤后 C++ 配置；不一致时报告缺口。每份头文件只探测一次，只向申请包的 `inspect` 提供头 AST 和对应 `ctx.sources` 文本，不计入主文件和 `ctx.ast()`。独立探测不证明实际包含关系或文件内宏条件一致，插件须核验来源。

可选的模块函数 `inspect(ctx, path, tree, lookup)` 在每个成功的主 AST 和申请的头 AST 仍可查询时执行；`lookup(method, position)` 只在该回调内有效，支持 `definition`、`declaration`、`symbolInfo`、`documentSymbol`、`documentLink` 和 `hover`。`inspect` 和 `run` 须同步执行并返回 `None`，不能使用协程或生成器。包内规则共享 `ctx.state` 字典；`ctx.checks` 是本包启用的 ID。将 `ctx.sources`、AST 和查询结果视为只读，不再次启动解析。插件返回的证据须可序列化为 JSON。

`lookup('hover', position, uri=definition_uri)` 还可查询 `ROOT` 下不经过软链的普通本地头文件；`--header-root` 和 `--dep-root` 均不扩大跨头 hover 的范围。宿主不支持逐级禁止跟随软链的文件打开方式时，不进行跨头 hover。探测沿用发起 TU 的过滤后编译参数，不将该头计入已扫描 TU。单独解析头不会复现包含点的宏、包含顺序或 `#pragma pack` 状态；无诊断结果或有错误诊断时不采用该 hover。`ctx.options` 是 `RULE.KEY` → 正整数的只读映射，选项语义和范围由规则解释。

规则可声明 `uses_shared=True`。只要有消费者，显式加载并导出 `publish_context(ctx)` 的插件也会采集上下文，即使本包未选中规则。全部 AST 处理完、执行规则前，发布者调用 `ctx.publish_context(key, data)` 写入唯一的键；插件规则从 `ctx.shared` 只读访问。映射和序列递归冻结，不共享发布者的可变对象；这不是沙箱。`stack_domain` 视图使用 `(相对路径, 函数或 lambda 起始行, 起始列)` 键（均从 1 计，列按 UTF-16 代码单元）；无条目即未知。

## 验证

```sh
python3 -B -m unittest discover -s tools/lint/tests -v
```

## 可独立使用的词法扫描与测量内核

Python 3.11+。`core/source_scan.py` 提供 `Scan`，不自动发现或运行来自被扫描源码目录的插件；调用方提供可信词法模型、有序规则列表与已解析配置。每个规则条目为 `(id, check, options, report_class)`；覆盖规则 T000 和词法模型的 `valid` 标志沿用原报告协议。调用 `file(path)` 或 `text(path, text, exists)`，最后 `report()`。`classified_report` 区分旧报告与含候选/覆盖分组的报告；不能把覆盖缺口解释为零命中。

`core/design_measure.py` 是相似函数和复杂度增量的可选后端；与同一次检出的 `../complexity/` 一起使用。需要 lizard 1.25.0（见相邻工具的 requirements.txt）。规则选择、源码语言模型和 CLI 目前仍由调用方提供。可从本目录执行 `python -B -c "import sys; sys.path.insert(0,'core'); from design_measure import load_complexity; ctx=load_complexity(); common,structural,backend=ctx.__enter__(); print(structural.__file__); ctx.__exit__(None,None,None)"` 核对实际加载的测量路径。没有后端时应报告覆盖缺失。Linux/WSL 已验证；没有自动启用 hook 或接入 CI。

若调用方需要区分不可读输入、词法错误和普通覆盖缺口，可读取 `Scan.failed_inputs`。它记录不可读输入和未跟随的符号链接；调用方还可传 `lexical_error(source)` 标记其词法模型认定的输入错误。
