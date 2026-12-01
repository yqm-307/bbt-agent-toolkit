# Paired Bench

把「改一个性能候选 → 编译 → 过门禁 → 和基线交替配对跑分 → 记账」收成一条命令。一个实验目录放一张冻结的评测卡；`calibrate` 先让基线和自己配对（A/A），量出每格噪声；之后每个候选跑一次 `try`，工具按配对比中位数对照 A/A 噪声给出 `gain` / `flat` / `regress`，并向 `experiments.tsv` 追加一行。

工具只测量和记账：不改源码、不回退、不提交，保留还是淘汰由使用者决定。评测方法（工作量契约、正确性门、统计口径）见 `paired-runtime-benchmark-checks` skill，本工具只承担其中可机械执行的部分。

## 前置条件

- Linux 或 WSL、Python 3.11+（用标准库 `tomllib`，无第三方依赖）。仅在 WSL2 + Python 3.14 实测。
- 卡里写了 `cpus` 时需要 `taskset`（util-linux）；有 `ldd` 时记录可执行文件实际加载的共享库及其哈希，没有就只记可执行文件哈希。
- 被测驱动须是可执行文件，接受卡里的参数，成功时退出 0，把结果打到 stdout；默认 stderr 必须为空。驱动需要多进程编排时，自己包一个满足这一约定的脚本。
- 同机的其他负载会抬高噪声。工具串行执行、按 `cpus` 绑核，但不隔离其他进程；A/A 噪声就是这一现场的实测结果。
- 适合单次运行几秒的场景。每格每次 `try` 要跑 12 次（`pairs = 5`、`warmup = 1` 时），每条小样再加 2 次，`calibrate` 同样多；单次运行要几分钟的长压测会很慢。
- 判定按比值计算，指标必须大于 0。`expect` 对整段 stdout 做完整匹配，输出有多行时在正则前加 `(?s)`。
- 基线只核对可执行文件和 `ldd` 解析到的共享库。驱动是解释型语言时，依赖变了工具查不出来，需要自己冻结基线环境。

## 用法

```sh
EXP=/path/to/experiment          # 内含 card.toml
python3 tools/paired-bench/paired_bench.py calibrate "$EXP"
python3 tools/paired-bench/paired_bench.py try "$EXP" <label> --workdir /path/to/candidate-worktree
```

- `calibrate`：每格先跑 `sanity`，再预热，再交替配对 `pairs` 次（基线对基线）。噪声取配对比与 1 的最大偏差。任一格噪声超过 `max_noise` 返回 1，`try` 会拒跑。重新校准会覆盖上次结果。
- `try`：依次在 `--workdir` 执行 `prepare`、`gate` 各步骤（`/bin/sh -c`，各自超时，日志写入运行目录），再逐格配对评分。任一步失败记为 `prepare-failed` / `gate-failed` / `run-failed` 并照样记账。评测卡或基线可执行文件在校准后变了就拒跑：改卡等于开新实验。
- 退出码：0 测完（任意判定）；1 候选失败或校准过噪；2 用法或配置错误（未校准、label 重复、卡有未知字段等）。stdout 末行是一行 JSON 回执。
- `prepare`、`gate` 的命令可用环境变量 `PB_EXP`（实验目录）、`PB_RUN`（本次运行目录）、`PB_WORKDIR`（候选目录）。

判定：score 为候选相对基线的配对比中位数，大于 1 表示候选更好（`better = "lower"` 时取基线/候选）。`score - 1` 超过该格 A/A 噪声为 `gain`，`1 - score` 超过噪声为 `regress`，否则 `flat`。整行：有一格 `regress` 即 `regress`，否则有 `gain` 即 `gain`。

候选一般叠在上一个保留版本上，相对基线会一直是 `gain`，保留与否看 `vs_parent`：账本里有父提交（工作区有未提交改动时为 HEAD）测完的行，就逐格算 score 与父提交分数之比；父提交测过多次取中位数，带未提交改动的行不计入。两次独立测量相比误差叠加，按两倍 A/A 噪声判定。

A/A 只量同一轮内配对之间的抖动，量不到跨轮漂移。实测中 A/A 噪声 8%～9% 的格，同一提交 4 次 score 落在 1.67～2.74，`vs_parent` 出现过假 `gain`。噪声大的格或临界结果，换 label 复测 2～3 次再采信；父提交多测几次，对照也会更稳。

## 评测卡 `card.toml`

```toml
baseline = "baseline/driver"     # 冻结的基线可执行文件；相对路径按实验目录解析
candidate = "build/driver"       # prepare 产出的候选可执行文件；相对路径按 --workdir 解析
pairs = 5                        # 每格正式配对次数，至少 3
warmup = 1                       # 每格每臂预热次数
timeout = 30                     # 单次运行秒数，超时杀整个进程组
max_noise = 0.05                 # A/A 噪声上限
cpus = "2"                       # 默认绑核，可在格内覆盖；不写则不绑
allow_stderr = false             # 驱动可否写 stderr
clear_env = ["LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT"]   # 跑驱动前清掉的环境变量（默认值）

[[prepare]]                      # 可多步，按顺序执行
name = "build"
run = "cmake --build build --target my_lib && c++ -O3 \"$PB_EXP/driver.cc\" -o build/driver -Lbuild/lib -lmy_lib"
timeout = 1800

[[gate]]                         # 可选：功能门，失败则不评分
name = "tests"
run = "ctest --test-dir build -R '^focused\\.'"

[[cell]]                         # 每格产出一个 score
name = "queue-1"
cpus = "2"
args = ["queue", "1", "500000"]
expect = 'queue,1,500000,\d+'    # 对去掉首尾空白的 stdout 整体 fullmatch，用来校验完成数等不变量
metric = ',(\d+)$'               # 第一个捕获组是指标
better = "lower"                 # higher（默认）或 lower
[[cell.sanity]]                  # 可选：小 N 正确性，两臂都要过
args = ["queue", "1", "3"]
expect = 'queue,1,3,\d+'
```

正则写在 TOML 单引号字符串里不用转义反斜杠。卡里出现未知字段直接报错，避免拼错的字段被静默忽略。

## 产出

```
<exp>/card.toml
<exp>/calibration/{calibration.json, raw.jsonl}
<exp>/runs/<label>/{summary.json, raw.jsonl, prepare-*.log, gate-*.log}
<exp>/experiments.tsv
```

- `raw.jsonl` 每次运行一行：argv、退出码、是否超时、耗时、完整 stdout/stderr、指标值。
- `summary.json` 记 Git 身份（HEAD、父提交、未提交文件数）、两臂可执行文件与已加载库的 sha256、各格配对比、score、噪声和判定。
- `experiments.tsv` 列：`time label commit parent dirty verdict scores noise vs_parent wall_s evidence note`；失败原因写在 `note`。

## 验证

从仓库根目录运行 `python3 -B -I -m unittest discover -s tools/paired-bench/tests`。用纯 shell 的固定输出假驱动和临时 Git 仓，覆盖判定方向、校准过噪、三类失败、配置拒跑和 `vs_parent` 规则，约 5 秒跑完；不需要 `taskset`，也不编译 C++。

已实测：合成驱动覆盖 gain / flat / regress、输出不符、超时（无残留进程）、stderr 非空、prepare 与 gate 失败、label 重复、校准后改卡拒跑；以及用 6 个历史 C++ 协程运行时候选（GCC 15.2、Ninja、ccache）真实回放，两个 chan 格的分数与当时手工记录最多相差 4.2%，`vs_parent` 对已提交与未提交候选各自对照到正确的基点。

未验证：macOS 与原生 Windows、Python 3.11–3.13、无 `taskset` 或 `ldd` 的环境、驱动大量输出时的内存占用、网络文件系统上的实验目录。
