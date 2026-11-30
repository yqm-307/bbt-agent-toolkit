# Doxygen 本地导出

## 选择依赖与配置

- **基础 HTML/XML**：用目标仓锁定的 Doxygen、其发行包运行库和真实 Doxyfile。先 `command -v doxygen`、`doxygen --version`；没有既有约定时，从 [官方发行包](https://github.com/doxygen/doxygen/releases)选择固定版本与匹配 OS/CPU 的包，核完整性信息。普通导出不需 Node.js、LaTeX 或编译器；过滤器、预处理与源码编译的额外依赖见[官方说明](https://www.doxygen.nl/manual/install.html)。安装、下载须获授权；报告实际缺失项，不自动补齐。
- **候选模板**：[Doxyfile.in](../templates/Doxyfile.in)启用 Awesome CSS、HTML/XML 和 Graphviz；完整路线须有本地非空的 `doxygen-awesome.css` 和能运行的 `dot`（`dot -V`）。选择能识别模板键（包括 `HTML_COLORSTYLE`）的目标版本；不要把未知配置警告当成功。基础导出不需要主题或 dot，项目配置可明确关闭图。选图及其他渲染环境见[图表手册](diagrams.md)。
- **主题来源**：从 [Doxygen Awesome](https://github.com/jothepro/doxygen-awesome-css) 选固定版本，记录 release 及核实的提交 SHA 或归档完整性信息，保留 MIT LICENSE。CSS 只管外观，不增加解析能力；模板只接基础 CSS。手动暗色按钮需要对应 JS 和由同版 Doxygen `-w html` 生成的 header，按所选版本扩展文档接入，不跨版本套旧 header。

## 生成与运行

现有 Doxyfile 沿用仓库入口；没有配置才试模板。用 CMake `configure_file(... @ONLY)` 或等价替换全部变量：

```cmake
# project(... VERSION ...) 已设置项目元数据；按实际仓库修改示意路径。
set(DOC_INPUT_DIR "${PROJECT_SOURCE_DIR}/include")
set(DOXYGEN_AWESOME_DIR "${PROJECT_BINARY_DIR}/doc-tools/doxygen-awesome-css")
file(MAKE_DIRECTORY "${PROJECT_BINARY_DIR}/docs")
configure_file(path/to/Doxyfile.in "${PROJECT_BINARY_DIR}/docs/Doxyfile" @ONLY)
```

核生成文件没有残余变量；确认 `INPUT`/排除项与希望导出的公开头一致。多模块仓可显式列出输入，不假定都在 `include`。`OUTPUT_DIRECTORY` 指向新建或本任务独占的构建目录；确保 `WARN_LOGFILE` 的父目录可写。若按仓库约定从项目根运行且生成路径为 `build/docs/Doxyfile`：

```bash
doxygen build/docs/Doxyfile
```

复杂宏、模板、概念约束和生成代码可能需要按真实构建配置预处理，再检查符号是否出现。`EXTRACT_ALL = NO` 时不依赖全量抽取来掩盖缺失注释；Doxygen 能解析不代表编译器可编译，更不验证接口承诺。

## 按产物验收

1. **诊断**：检查退出码、stderr 与 `WARN_LOGFILE`；非零、读不到预期输入或无法生成输出即报失败。对存量警告区分已知基线与本次新增；新增解析、文档或缺符号问题不能忽略。有日志但为空与文件未生成分开记录，缺日志不证明无警告；核实际写入路径和版本行为。合成夹具不是存量项目，可要求零警告。
2. **内容**：核预期公共符号、参数、返回、中文与交叉链接。使用主题时确认生成页面实际引用了复制出的 CSS；启用图时分别核相应图产物。要声明视觉验收，用浏览器核中文、导航、搜索、样式与图；静态产物检查不能代替浏览器。
3. **发布**：核源码注释和 HTML/XML 不含凭据、内部绝对路径、未脱敏日志或不应公开的符号；只发布约定产物。不要默认接入外部 CDN 或把私有来源送往第三方渲染。上线、CI、站点发布均需单独授权。

合成导出探针的入口见 [coding-documentation](../SKILL.md)；探针通过也只证明合成夹具，不等于实际项目 API 完整或兼容其他版本。未运行则保留未验证。
