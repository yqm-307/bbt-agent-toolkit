# C++ 扫描与测量内核

Python 3.11+。`core/source_scan.py` 提供 `Scan`，不自动发现或运行来自被扫描源码目录的插件；调用方提供可信词法模型、有序规则列表与已解析配置。每个规则条目为 `(id, check, options, report_class)`；覆盖规则 T000 和词法模型的 `valid` 标志沿用原报告协议。调用 `file(path)` 或 `text(path, text, exists)`，最后 `report()`。`classified_report` 区分旧报告与含候选/覆盖分组的报告；不能把覆盖缺口解释为零命中。

`core/design_measure.py` 是相似函数和复杂度增量的可选后端；与同一次检出的 `../complexity/` 一起使用。需要 lizard 1.25.0（见相邻工具的 requirements.txt）。规则选择、源码语言模型和 CLI 目前仍由调用方提供。可从本目录执行 `python -B -c "import sys; sys.path.insert(0,'core'); from design_measure import load_complexity; ctx=load_complexity(); common,structural,backend=ctx.__enter__(); print(structural.__file__); ctx.__exit__(None,None,None)"` 核对实际加载的测量路径。没有后端时应报告覆盖缺失。Linux/WSL 已验证；没有自动启用 hook 或接入 CI。

若调用方需要区分不可读输入、词法错误和普通覆盖缺口，可读取 `Scan.failed_inputs`。它记录不可读输入和未跟随的符号链接；调用方还可传 `lexical_error(source)` 标记其词法模型认定的输入错误。
