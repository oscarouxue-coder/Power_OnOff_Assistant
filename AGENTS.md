# Project Notes

- 主界面（2026-12-02）：日常启动、VS Code 调试、后续界面开发和标准构建统一使用 Qt，源码入口为 `Cheating_machine_execution_tool/run_dutpilot_qt.py`。负责人确认退役 DUTPilot 旧 Tk 界面，按 `docs/TK_RETIREMENT_AUDIT.md` 逐项核对依赖、迁移业务回归并通过相应验证后分批删除；仍承担业务保护的旧实现与测试暂时保留。独立串口升级及 ZTE ONU 工具保持各自入口。Qt 目录包使用既有锁定的 `requirements-qt.txt` 和业务依赖，构建及验收说明见根 README。

- After rebuilding the latest `dist\DUTPilot.exe`, do not run it on the current PC. Only verify that packaging completed successfully and report the output path to the user.
- 安装包体积（2026-12-14）：标准 Qt 构建默认隔离启动器依赖，安装和卸载复用内嵌 ZIP 内同一份启动器，校验两个程序的资源、摘要和重复内容。主程序保留飞书 SDK、Qt 兼容组件及业务依赖，维持离线安装。每次构建输出体积明细和上一份可验证报告的对比，超过 60 MiB 只告警。新增依赖要检查体积影响，完整性检查失败仍须中止，不得登记或清理旧版。
- 打包标准（2026-10-17，负责人已确认17.23MiB精简包在其它电脑正常运行）：以后统一通过`Cheating_machine_execution_tool/build_line_check_assistant.ps1`构建。使用脚本自动准备的仓库外独立CPython3.9.10 x64环境、`requirements-build.txt`固定依赖及PyInstaller5.10.1，排除NumPy/OpenBLAS、lxml、PyQt5，禁用外部UPX；Git 提交门禁通过后从干净工作区构建，构建前环境检查、构建后实际EXE/PYZ与便携ZIP/哈希检查必须通过。禁止回退全局环境、直接使用未锁定依赖或旧机器生成的spec。正式打包要求存在 Git HEAD 且工作区干净（无暂存、未暂存及未追踪改动）；`-CheckOnly` 可在未提交时运行，仅准备和检查环境，两者均不运行完整基线。跨电脑步骤见根`README.md`；工程路径必须从脚本位置推导，不写死盘符。若新增功能确需调整依赖/排除项或升级工具链，单独说明并补验证，不为追求固定17.23MiB删除必需功能。本次仅确认异机正常运行，不扩展真实设备验收范围。
- GitHub 发布规则（2026-12-14）：每次发布新版，先上传并核验新版本及全部附件，确认正式发布、设为 Latest 且对应版本的 updates 分支清单写入与复核通过后，删除旧版 GitHub Releases 及其附件，最终只保留本次新版本 Release；不删除源码历史或 Git 标签。公开发布说明只写用户可见更新、下载与使用说明，不写构建测试数量、源码提交基准/工作区状态或打包电脑未运行及现场验收声明；这些内部记录保留在 DEVELOPMENT_LOG.md / PROJECT_STATUS.md / ACCEPTANCE_BASELINE.md。
- 发布附件（2026-12-14）：从首个安装版起，GitHub 只上传同一次标准构建的 `DUTPilot_Setup.exe` 和 `DUTPilot_Setup.exe.sha256.txt`。本地保留便携目录、ZIP 和原有全部校验。锁定 NSIS 3.13，安装包的图标、普通用户权限、版本、内嵌 ZIP 及哈希全部通过静态检查后才能登记和清理低版本。打包机不运行安装器、卸载器或新程序。在草稿中上传两个附件，核对 GitHub 返回的大小和 SHA256，发布并确认新版为 Latest，核对该版本的 `UPDATE_MANIFEST_VERIFIED` 成功记录后才清理旧 Release 及附件。清单未通过时保留旧版。自 V1.3.4 起，发布后不再重新下载附件或运行源码更新客户端复验。保留 Git 标签和源码历史。

- 产品改名（2026-11-17）：当前产品为DUTPilot，后续EXE/便携目录/ZIP及校验文件使用DUTPilot名称；旧数据路径、源码与构建入口、Windows应用标识保持兼容。旧版首次升级手动下载，新客户端优先安装包，仅在没有安装包及其校验附件时兼容两组历史 ZIP 名，禁止混配；历史发布与产物不追溯改名。本轮未构建或发布。

## 仓库边界

- 仓库根目录：`F:\Aouxue\Power_OnOff_Assistant`；主源码与运行目录：`Cheating_machine_execution_tool`。
- 根目录 `README.md` 是人和 AI 的导航入口；操作员说明固定为 `Cheating_machine_execution_tool/line_check_assistant_README.md`，不要臆造其它 README 路径。
- 本文件中的相对 `src/`、`tests/`、`scripts/` 路径均以主源码目录为准；从仓库根执行命令前必须先 `cd Cheating_machine_execution_tool`。

## 项目背景

这是一个 Windows 桌面应用，用于辅助光猫/路由器测试工程师完成测试环境搭建、设备连通性检查、样机升级、串口日志查看、Ping 检测等工作。

主要用户是网络通信产品软件测试工程师，要求界面简单、操作稳定、日志清晰。

## 技术选型原则

本项目暂不固定具体技术栈。

1. 目标平台：Windows 10/11
2. 交付形式：普通用户可双击运行的桌面应用
3. 主要功能：设备连通性检测、Ping、SSH、Telnet、串口、样机升级、日志查看、测试结果导出
4. 用户特点：非专业开发人员也要能使用
5. 开发要求：易维护、易打包、易调试、适合后续接入 AI Agent
6. 优先考虑：稳定性、开发效率、打包便利性、生态成熟度

在没有得到用户确认前，不要直接创建大规模代码。

## 目录规则

- `Cheating_machine_execution_tool/src/ui`：只放界面代码
- `Cheating_machine_execution_tool/src/core`：放 ping、ssh、telnet、串口、升级等底层能力
- `Cheating_machine_execution_tool/src/services`：放完整业务流程编排
- `Cheating_machine_execution_tool/src/models`：放数据结构
- `Cheating_machine_execution_tool/src/utils`：放工具函数
- `Cheating_machine_execution_tool/Auto_power_on_off_tool/config`：兼容单项目入口使用的本机配置及新项目脱敏模板来源。多项目入口通过显式 `ProjectContext` 定位各项目的 `draft/Auto_power_on_off_tool/config` 草稿、`revisions/` 已保存版本和 `runs/` 任务快照。旧布局从项目根目录解析，新布局从项目的 `data/` 解析。主进程工作目录保持固定。
- `Cheating_machine_execution_tool/logs`：运行日志，不提交 Git
- `Cheating_machine_execution_tool/tests`：测试代码
- `Cheating_machine_execution_tool/scripts`：运行和打包脚本

## 开发规则

1. 不要把业务逻辑直接写在 UI 文件里。
2. UI 只负责显示、输入和调用 service。
3. 单个底层能力放到 core。
4. 多步骤流程放到 services。
5. **新增功能 / Bug 修复若影响已验收功能边界 / 真实样机验收 → 必须同步更新对应文档。** `PROJECT_STATUS.md` 只写当前状态与交接入口；`ACCEPTANCE_BASELINE.md` 只写不变量和验收结论；用户可见行为写入 `Cheating_machine_execution_tool/line_check_assistant_README.md`。详细同步矩阵见 `.claude/skills/line-check-dev/SKILL.md §3`。
6. 修改代码后，必须说明改了哪些文件。
7. 修改代码后，必须给出验证方法和实际执行结果。**日常修改默认只运行相关检查**：按影响范围执行必要的局部编译、相关专项测试及差异检查，不为低影响修改机械新增测试；纯文档修改只检查内容一致性、链接和差异格式，不运行代码测试。相关检查失败时先定位问题并补充直接相关的验证，失败本身不自动触发完整基线。用户只说“检查一下”或“验证修改”时默认相关检查；独立要求“完整基线”或“全量回归”也不触发完整基线；仅在 Git 提交阶段执行。未运行完整基线时必须注明，保留最近一次完整验证记录，不将旧结果表述为本轮结果。
8. 日常开发不要改动 `build`、`dist`、`logs`、`.venv` 目录。负责人已授权本次清理三处指定工作树中经核实早于 v1.3.2 的构建。今后仅由标准构建脚本在验包和最终 Git 复核通过后，永久删除当前工作树内已登记、内容未变且版本号更低的成品和中间文件。保留同版和更高版本，跳过未知、占用、含链接或有用户改动的批次。构建失败和 `-CheckOnly` 不清理，不终止旧程序。
9. 不要随意删除已有功能。
10. 涉及设备登录、升级、重启等危险操作时，必须加确认提示和日志记录。
11. 每次完成的功能、优化、修改、BUG 修复、文档、构建或测试调整，都必须追加记录到 `DEVELOPMENT_LOG.md`；如果影响项目概览或后续入口，同步更新 `PROJECT_STATUS.md`；**真实样机验收或破坏 / 补全验收状态时，同步更新 `ACCEPTANCE_BASELINE.md §2.x 状态标签与 §3 待确认清单**。实施者负责本轮同步，真实样机结论只能依据项目负责人提供的现场结果。
12. 每个新增功能点都必须在主程序执行日志输出关键阶段、实际命令下发、成功、跳过或失败提示，便于操作员核对真实执行结果。
13. **完整基线仅在 Git 提交阶段执行（拟提交文件暂存后的预提交验证及实际提交/合并提交钩子）。** 日常开发、独立全量回归请求、重大结构调整、标准打包和 `-CheckOnly` 均不得触发完整基线；仍按影响范围做相关专项检查。包括 `main` 在内的普通分支提交仅涉及准入文档时自动快速验证。代码、混合变更、合并提交及未知影响变更必须通过完整 `scripts/verify_baseline.py` 八类门禁，详见 [Git 分级验证与凭证复用](docs/GIT_VALIDATION_LEVELS.md)。快速结果不作为完整基线通过，不能用于未经完整验证的主干集成或发布。完整门禁是拦截破坏已验收功能（`ACCEPTANCE_BASELINE §0 / §1.3 / §1.4`）的最低门禁：① 编译清单全量 py_compile ② 新增 `src/` / `line_check_assistant/` 源码必须纳入编译清单 ③ 全量 unittest（解析 `Ran N tests`）④ 已验收关键行为的指定测试 ID 必须实际执行 ⑤ §1.3 必须命中不变量 grep ⑥ §1.3 / §1.4 必须不出现模式 grep ⑦ GUI动作与业务能力覆盖 ⑧ GUI测试离屏覆盖及运行时守卫。任一失败 exit 1，不可绕开。提前验证先明确暂存提交范围；仓库根 `git hook run pre-commit` 自动分级，`-- -Full` 要求完整级别，`-- -Force` 强制实际完整验证。复用仅限完全相同的验证输入、级别、工作区、测试及 Python/依赖环境，成功凭证不超过 30 分钟；未暂存差异、未追踪文件、输入变化、失败、中断或损坏均不能命中。凭证仅保存在本地 Git 元数据目录。当前四进程试验未提速，默认仍串行，不降低 GUI 保护或断言。首次开发环境运行 `powershell -ExecutionPolicy Bypass -File scripts\install_git_hooks.ps1`，启用提交及合并提交钩子；快速验证的分支候选合并到主干时仍执行完整合并门禁，普通快进不触发上述钩子。仅修改局部行为、显示或进行小范围等价抽取/适配，不因“涉及已验收功能”自动触发完整基线，仍按规则 7 做相关检查并遵守原复验要求。
14. 详细工作流（改动分类 → 文档同步矩阵、真实样机验收流程、完成一次改动标准动作清单）见 `.claude/skills/line-check-dev/SKILL.md`。
15. Tkinter 中所有新增或修改的布尔选择控件必须使用 Windows 原生 `Checkbutton`，选中态显示标准勾号“✔”、未选为空框；禁止使用会在 Clam 主题下显示叉号的 `ttk.Checkbutton`。负责人明确授权的 PySide6 迁移页面使用 Qt 标准 `QCheckBox`，保留正常勾号/空框语义，不在 Qt 中嵌入 Tk。调整样式时不得改变选项默认值、持久化、确认或执行语义。
16. **已验收功能采用渐进式整理。** 为明确的 AI 能力接入、业务复用或维护需求，可主动实施局部等价提取、适配和整理，保留既有调用入口与行为；涉及核心执行链或跨业务的大范围调整仍须明确需求、影响范围与验证。不得仅为缩短文件而大范围重写。
17. **新增功能优先从独立模块开始。** 新界面放入 `src/ui/`，新业务编排放入 `src/services/`，新底层能力放入 `src/core/`，数据结构放入 `src/models/`；`line_check_assistant/app.py` 只增加主入口、窗口装配、输入收集、service 调用和主线程 UI 回调，不再新增设备命令、多步骤业务流程或大段独立窗口实现。
18. **允许关联紧密的局部结构调整与功能修改同轮实施。** 明确修改范围、行为变化与回退边界，并保留相关回归覆盖。大范围的结构与行为联合调整仍须先取得用户确认，尤其涉及默认值、持久化、确认、线程、停止、执行时序或设备命令。
19. **采用小步、可回退的渐进整理。** 每轮处理一个功能或清晰边界，保留既有入口和必要兼容代理；小范围等价抽取、适配、核心执行链或跨业务的大范围调整均按影响范围执行专项，完整基线仅在 Git 提交阶段按规则 13 执行。涉及已验收 UI 或真实设备路径时，仍须按原验收范围完成 Windows 源码版或真实样机复验，不得用单元测试替代既有验收结论。
20. **模块窗口背景统一。** Tkinter 新增或调整的模块窗口背景统一使用测试项配置的 `COLOR_BG`（当前 `#eef2f5`），通过 `src/ui/module_theme.py` 的 `apply_module_theme` 应用局部样式；动态子控件同样沿用。PySide6 迁移页面按负责人视觉规范使用 `src/ui/qt/theme.py` 独立设计变量，不修改 Tk 全局主题。保留输入区/日志区背景及按钮、状态色的含义，不修改选项默认值、持久化和执行语义。
21. **新增功能默认不添加常驻的固定说明文字。** 使用说明写入操作员文档，执行反馈通过动态状态和主执行日志呈现；必要的操作确认、风险提示和错误提示继续保留。已有界面提示仅按明确需求调整，不批量清理。

22. **新增功能尽量减少固定按钮。** 优先考虑右键菜单等按需显示的操作入口，兼顾功能的可发现性和操作便利性；常用或关键操作仍可保留必要按钮。此规则用于后续新功能设计，不据此批量调整已有界面，也不改变必要的操作确认、风险提示和执行语义。

23. **新增GUI业务必须同步能力覆盖。** 通过共享业务service和受控Capability注册，不允许AI模拟按钮或调用包含窗口生命周期的GUI回调。新增/改变按钮、菜单、业务绑定或回调后，审查`CAPABILITY_COVERAGE.md`及机器清单，执行`python scripts/verify_capability_coverage.py --update`并运行相关回归；纯视觉调整且未改变业务动作、绑定或回调时，只核对能力覆盖是否受影响；不能只刷新快照而遗漏新业务。未接入项保持pending，人工控制面必须写理由，不能将登记或通用Shell算成业务接入。高频操作直接调用，执行服务内部预检，避免强制多轮发现。已准入长任务独立于模型/对话停止，明确业务取消才请求安全停止；资源保护、身份和权限不因此放宽。

完整基线包含规则13的原有六类检查、第⑦类`capability_coverage`和第⑧类`gui_test_coverage`，触发条件统一按规则13，协议grep清单不变。

24. **新增真实GUI测试必须通过窗口隔离覆盖检查。** 支持的测试入口统一为主源码目录的`python scripts/run_tests.py ...`、VS Code中带“离屏预检”的测试任务，以及完整基线。创建Tk/Toplevel前必须接入`tests/tk_test_windows.py`的离屏作用域；仅导入工具、事后安装或未执行分支中的安装不算接入。创建窗口的子进程必须返回独立隔离证据；未接入、未知/未适配入口、缺少证据、运行时违规或泄漏作用域均失败，异常被测试捕获也不能覆盖失败退出码。普通测试保持真实窗口映射和布局；Windows原生像素专项可使用经系统身份核验的非输入私有桌面，不切换用户桌面，不降低断言或失败回退到用户桌面。不得通过整文件豁免、自动刷新为通过、全隐藏或新增跳过绕开检查。运行方式见根README“开发测试与窗口隔离”。

PySide6 原生测试使用 `scripts/qt_test_guard.py` 的 `QtTestScope` / `install_qt_test_scope`，由 `run_gui_child(..., framework='qt', native_render=True, timeout=...)` 在受核验的非输入桌面内运行同一个 `scripts/run_tests.py`。Qt/Tk 作用域不可互相替代；Qt 构造、错误线程、未适配原生对话框或泄漏仍须失败。Qt 迁移阶段另执行 `python scripts/verify_qt_migration.py --output <验证目录>`，三档缩放、全部指定原生用例与证据必须通过；原 Tk 环境不强装 Qt，Tk 全量通过不代表 Qt 原生验收通过，也不能跳过此专项。

25. **阶段验证通过并完成报告后，必须清理本批次由开发脚本生成的过程 PNG。** 清理前核对项目路径、Git 状态和报告引用，优先移入回收站，并在 `DEVELOPMENT_LOG.md` 记录清理数量与保留项。保留报告引用、待人工比对和现场验收所需的截图。失败批次须在对应问题复验通过并记录后再清理。具体范围见[阶段截图清理](#阶段截图清理)。

## 阶段截图清理

每次阶段验证通过并写完报告后，清理该批次由开发脚本生成的过程 PNG，优先移入回收站。清理前核对项目路径、Git 状态和报告引用。仍用于报告交付或待人工比对的截图保留，失败批次在对应问题复验通过并记录后清理。产品图标、设计源文件和现场验收原始证据按各自用途保留。清理数量与保留项记入本阶段开发记录。

## 验收不变量（来自 `ACCEPTANCE_BASELINE.md §1.3 / §1.4`，不可破坏）

> **本章节是 `scripts/verify_baseline.py` 中 `MUST_EXIST` / `MUST_NOT_EXIST` 的可读副本**。改这里必须同步改脚本里的清单；改脚本里的清单也必须同步改这里。

### 必须命中（grep 必须找到）

| 字符串 | 含义 | 搜索范围 |
| --- | --- | --- |
| `bbfdm.operate` | 页面升级 UBUS 调用形式 | `Cheating_machine_execution_tool/src/` |
| `tclinux_allinone` | `Tftp指令` 文件名映射 | `Cheating_machine_execution_tool/src/` |
| `192.168.1.1` | `Tftp Put` 远端固定 | `Cheating_machine_execution_tool/src/` |
| `vlan_to_serial_port` | `vlan{N} -> COM{N-100}` 映射 | `Cheating_machine_execution_tool/src/`、`line_check_assistant/` |
| `MAX_PARALLEL_UPGRADES = 8` | 并行上限 | `Cheating_machine_execution_tool/src/` |
| `clamp_parallel_count` | 并行数钳制 | `Cheating_machine_execution_tool/src/`、`line_check_assistant/` |
| `source_address=(bind_ip, 0)` | 锁源 IP（TelnetSession / UbusHttpClient 构造路径） | `Cheating_machine_execution_tool/src/`、`line_check_assistant/` |
| `Device.Firewall.<X_SDMC_>Security.AccessCtrl` | UBUS 启用 telnet 协议 | `Cheating_machine_execution_tool/src/` |

### 必须不出现（grep 必须找不到）

| 字符串 | 含义 | 限制范围 |
| --- | --- | --- |
| `0.0.0.0` | 严禁在并行 TFTP 监听 / 数据 socket 路径回退 INADDR_ANY | `Cheating_machine_execution_tool/src/core/tftp_transport.py`, `Cheating_machine_execution_tool/src/core/telnet_transport.py` |
