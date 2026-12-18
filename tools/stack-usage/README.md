# GCC 函数栈帧普查

`su_audit.py`（S04）读取 GCC `-fstack-usage` 生成的 `.su` 和同名 `.o`，不运行编译命令，不计算调用链预算。需要 Python 3.11+ 标准库；参考环境为 Linux x86_64、GCC 15。其他编译器的产物格式、LTO 重命名产物和没有同名 `.o` 的直链构建未覆盖。

为每种配置单独构建，例如将 Debug 和 Release 分别放入 `build-debug` 和 `build-release`，再从工具箱根运行：

```sh
python3 -IB tools/stack-usage/su_audit.py --build-dir "$BUILD" --build-config Debug --top 20
python3 -IB tools/stack-usage/su_audit.py --build-dir "$BUILD" --build-config Debug --format json
```

- 默认 `>=1024 B` 为常规、`>=2048 B` 为高优先级。可用 `--warn-bytes`、`--high-bytes` 覆盖，`--top` 只限制静态大帧排行。记录中保留源文件、行列、完整签名与 `.su`/`.o` 相对路径，同名函数不合并。
- `dynamic` 没有编译器报告的静态上界，字节数不能当成总帧；`dynamic,bounded` 的字节数是编译器给出的上界。两组始终单列，不按阈值截掉。`static` 是 GCC 的帧限定符，不是 C++ 函数的链接属性。
- CMake 单配置与 `CMAKE_BUILD_TYPE` 核对；多配置必须选择只含指定配置产物的子目录（例如 `CMakeFiles/app.dir/Debug`），含其他配置的输入会报告缺口，不混排。非 CMake 构建的配置标签由调用者保证，脚本只能识别显式目录标签，不能验证实际优化参数。
- `.o` 缺失，或与 `.su` 的 mtime 相差超过 2 秒，报 `STALE_SU` 并排除该文件。GCC 通常先写 `.su`，再写 `.o`；时间窗口只是筛查，无法区分窗口内重编译或同时间戳的陈旧产物。用干净构建复核，必要时关闭编译缓存，不能把时间戳当作构建证明。
- `0` 表示输入普查完成，即使有风险候选；`2` 表示覆盖不完整或输入有误（如缺少、空白、畸形或陈旧 `.su`）。JSON 含配置、覆盖计数、排行、两类动态行及 `gaps`。已有证据仍显示，但零条记录不代表目标无风险；脚本不知道哪些对象本应启用采集。

从工具箱根验证命令入口：`python3 -IB tools/stack-usage/su_audit.py --help`。做行为复核时，用同一源文件在两个独立构建目录内分别以 `g++ -O0 -fstack-usage -c` 和 `g++ -O2 -fstack-usage -c` 生成 `.o/.su`，检查报告的构建配置与函数帧差异。
