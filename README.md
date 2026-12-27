# DUTPilot

这是面向光猫 / 路由器测试工程师的 Windows 桌面工具仓库。当前主程序为 `DUTPilot`，用于环境线路检查、程控电源、串口日志、样机升级、批量写参、ONU 注册和测试项执行。

## 产品名称与旧版升级

**DUTPilot** 自 V1.3.3 起，Windows 正式版使用中文安装向导。首次安装下载 `DUTPilot_Setup.exe` 和 `DUTPilot_Setup.exe.sha256.txt`，核对摘要后在目标电脑安装。已经发布的 V1.3.2 仍是便携版。

旧版无法通过内置更新切换到安装版。请先安全退出并备份旧目录、配置和独立项目，再手动运行首个正式安装包。沿用 `LineCheckAssistant` 本机数据目录和构建环境路径。详见[安装、更新与卸载](Cheating_machine_execution_tool/line_check_assistant_README.md#安装版更新)。

## 从这里开始

- 用 VS Code 打开本仓库根目录，按 **Ctrl+F5** 启动当前 PySide6 源码工作台。如果运行面板此前选过其他配置，先选择 **DUTPilot V1.3.2 · PySide6 工作台**。该配置使用独立的 `qt-dev-py39` 环境并传入 `--workspace`。[启动配置](.vscode/launch.json)

- Qt 后续开发遵循[统一 GUI 设计规范](GUI_DESIGN_GUIDELINES.md)。V1.3.0 迁移交接条件、两份指导书的业务口径和 V1.3.x 增量清单见[升级执行记录](docs/GUI_UPGRADE_EXECUTION_PLAN.md)。

- Qt 运行概览已接入失败轮次续跑，右键选择符合原条件的通道，从未完成轮次继续。[续跑阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/RESUME_QT_REPORT.md)

- Qt「测试项配置 → 消息推送」已接入本机确认后的钉钉/飞书试发，使用当前推送草稿及已保存项目名。[消息试发阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/PUSH_TRIAL_QT_REPORT.md)

- Qt「测试项配置 → 项目信息」已接入单通道样机版本查询，使用当前 Telnet 草稿，在手填版本基准下方显示只读回读结果。[版本查询阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/VERSION_QUERY_QT_REPORT.md)

- Qt「测试项配置 → 测试项」同页配置[命令检测](Cheating_machine_execution_tool/line_check_assistant_README.md#命令检测)与[属性一致性](Cheating_machine_execution_tool/line_check_assistant_README.md#属性一致性检测)。[单次预备测试](Cheating_machine_execution_tool/line_check_assistant_README.md#单次预备测试)可临时选择 DUT，使用当前命令草稿执行。

- Qt 项目详情的「全流程…」已接入串口日志预启动、环境线路检查与开关机测试。三项默认均不勾选，确认后执行原任务，可从项目详情请求安全停止。[全流程阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/PIPELINE_QT_REPORT.md)

- Qt ONU 已接入 C300/C600 配置、查询、目标与业务设置、只读命令预览、注册、当前 PON 批量删除、注册后独立保存 OLT 启动配置，以及 C300 单台注册的可选离线清理重试。[ONU 查询报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/ONU_QUERY_REPORT.md) [ONU 注册报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/ONU_REGISTRATION_REPORT.md) [ONU 管理报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/ONU_MANAGEMENT_REPORT.md) [OLT 保存报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/ONU_SAVE_REPORT.md) [C300 清理报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/ONU_CLEANUP_REPORT.md)
- Qt 写样机参数已接入参数表生成、导入、预检、确认、批量执行与停止。走串口时自动打开只读日志。[写参阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/PARAMETER_WRITER_REPORT.md) [串口观察报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/PARAMETER_OBSERVATION_REPORT.md)
- Qt 样机升级已接入原页面升级和三种全包升级。无程控电源时，本机操作员确认已手动重启后继续。全包升级期间可查看自动打开的只读串口日志。[样机升级阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/FIRMWARE_REPORT.md) [升级日志阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/FIRMWARE_OBSERVATION_REPORT.md) [手动重启报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/FIRMWARE_MANUAL_REPORT.md)

- Qt 已接入 DUT 的 Telnet、WAN、2.4G/5G WiFi、语音和 TR069 六页。DUT 阶段完整基线 3,093 项通过，三档 Windows 原生 105 项通过。旧项目导入和后续显示修正见对应检查记录。[DUT 阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/VOICE_TR069_REPORT.md) · [后续报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/QT_FOLLOWUP_REPORT.md)

- Qt WiFi阶段：2.4G/5G 已接入原受控服务并完成三档稳定布局截图。测试与操作边界见[WiFi阶段报告](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/WIFI_REPORT.md)。

- 完整迁移目标逐项进度及缺少的验收证据见[迁移进度表](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/MIGRATION_PROGRESS.md)，不会把已完成增量算作整份计划完成。

- PySide6迁移：独立工作台、真实项目基础管理、原开关机控制链、六标签配置编辑、通道选择/绑定/矩阵与列表及基本串口终端已接入，整体迁移/设备复验及其它业务页面仍待完成。最新[串口终端与截图](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/SERIAL_REPORT.md)、[通道配置](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/CHANNELS_REPORT.md)、[配置编辑](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/CONFIGURATION_REPORT.md)、[开关机接入](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/PHASE3_REPORT.md)、[工作台原型](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/PHASE1_2_REPORT.md)、[初始审计](Cheating_machine_execution_tool/validation/pyside6_migration_20261118/PHASE0_AUDIT.md)及[代码计划](.claude/plans/pyside6-migration.md)分别记录分阶段交付和未完成范围。

- 多项目主程序验收：在主源码目录执行 `python run_dutpilot_qt.py`，通过项目菜单新建或打开验收项目。操作及现场记录见[验收清单](Cheating_machine_execution_tool/validation/multi_project_completion_20261117/ACCEPTANCE_CHECKLIST.md)。自动化结果不代替可见Windows或真实设备验收。

- 单实例多项目入口：正式 EXE 整机最多一个工作台（新构建后生效），源码工作台可独立调试并与正式版共存，各自保留同用户会话重复启动唤起机制。使用可收起项目侧栏或“项目”菜单，新建/打开/保存独立项目；旧目录通过“导入旧配置目录”迁入，操作见主源码操作员说明。本轮源码改造的验证和待验收边界见`PROJECT_STATUS.md`及`ACCEPTANCE_BASELINE.md §2.18`。

- 主源码与运行目录：`Cheating_machine_execution_tool/`
- Qt 源码入口：`Cheating_machine_execution_tool/run_dutpilot_qt.py`
- 进入主源码目录执行 `python run_dutpilot_qt.py`。如需打开指定项目，执行 `python run_dutpilot_qt.py "项目目录/project.linecheck.json"`。旧脚本 `run_line_check_assistant.py` 已移除，快捷方式、批处理和计划任务改用 `run_dutpilot_qt.py`，原启动参数可沿用。
- 日常修改默认只运行相关检查：按影响范围执行必要的局部编译、相关专项测试及差异检查；纯文档只检查内容一致性、链接和差异格式，不运行代码测试。
- 完整基线：仅在 Git 提交阶段（暂存后的预提交验证及实际提交/合并提交钩子）执行。普通提交仅涉及准入文档时自动快速验证，包括 `main` 上的发布记录。代码、混合变更、合并提交及未知影响改动仍完整验证；输入和级别完全一致的 30 分钟内成功凭证可复用。独立全量回归请求、重大结构调整、标准打包及 `-CheckOnly` 均不触发完整基线。局部行为、显示修改及小范围等价抽取或适配不因涉及已验收功能自动触发完整基线，原复验要求仍保留；详细规则见 [Git 分级验证与凭证复用](docs/GIT_VALIDATION_LEVELS.md)、[AGENTS.md](AGENTS.md) 和 [开发工作流 §5](.claude/skills/line-check-dev/SKILL.md#5-验证范围与完整基线触发条件)。

## 开发测试与窗口隔离

源码环境：在主源码目录执行`powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup_qt_environment.ps1 -WithBusinessDependencies`，使用输出的独立Python运行`run_dutpilot_qt.py --demo`查看明确演示数据，或`run_dutpilot_qt.py --workspace [原项目路径]`操作真实项目。真实项目的开关机/环境检查须明确确认，配置编辑与任务互斥，其它未迁移按钮禁用。原项目格式、配置值和运行记录沿用，实际设备验收尚未完成。源码运行说明见[操作员说明](Cheating_machine_execution_tool/line_check_assistant_README.md)。

Qt 迁移专项从主源码目录运行 `python scripts/verify_qt_migration.py --output validation/本次Qt验证目录`，可用 `--python` 指定安装了锁定依赖的解释器。100%、125%、150% 三档原生用例要求完整的私有桌面证据。Qt 私有桌面测试拒绝导入 Tk，旧回归继续使用 Tk 隔离守卫。实际 Windows 系统缩放及实体多屏按现场范围核对。[Tk 退役核对](docs/TK_RETIREMENT_AUDIT.md)

含设备任务的模拟专项仍使用原主机资源锁；Qt原生专项与相关服务回归请依次执行，避免两套测试同时占用相同模拟COM/VLAN。资源冲突必须按失败处理，不绕过保护。

自动化测试统一从主源码目录使用带离屏预检的入口；先检查整个测试目录，再导入并执行指定测试。新增真实 GUI 测试遗漏保护、无法确认的窗口入口或运行时违规都会返回非零，不能靠捕获异常、登记名称或跳过测试变成通过。

```powershell
cd .\Cheating_machine_execution_tool
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
python scripts/run_tests.py discover -s tests -v
python scripts/run_tests.py test_ai_workspace -v
python scripts/run_tests.py test_gui_test_coverage.GuiCoverageTests.test_missing_fixture_and_import_only_fail -v
python scripts/verify_gui_test_coverage.py
```

VS Code 使用“终端 → 运行任务”中的 **DUTPilot: 测试（离屏预检）** 或 **DUTPilot: 指定测试（离屏预检）**；后者输入模块、类或方法 ID，使用当前选择的 Python 解释器。测试资源管理器直接调用旧 unittest 命令不属于强制预检入口。已有测试保留自身离屏保护，旧命令不提供运行前门禁保证。

真实 Tk 测试在首次创建窗口前调用 `install_offscreen_windows(self)`，或将创建过程放在 `with OffscreenTkWindows():` 内。共享 GUI 辅助函数可用 `@requires_offscreen` 声明并检查调用方作用域；测试子进程使用 `run_gui_child(..., timeout=...)` 返回独立隔离证据。工具均来自 `tests/tk_test_windows.py`，禁止由产品代码导入。纯 Mock、`Tcl()` 和 `Tk(useTk=False)` 不需创建窗口作用域；真实原生确认/文件对话框须由测试明确模拟回答。

窗口默认保持真实映射并移出全部显示器范围。Windows 原生像素专项使用 `run_gui_child(..., native_render=True)` 创建一次性私有桌面，子进程在导入 GUI 前绑定，并由系统 API 核验其不是输入桌面；不切换用户桌面。创建/绑定/身份核验失败即失败，不回退到用户桌面或跳过像素断言。此适配用于保留原有 GetDC/GetPixel 渲染检查。

完整基线增加第八类 `gui_test_coverage` 门禁，覆盖失败时不启动测试；触发条件统一为 Git 提交阶段，原有七类检查保持。专项测试通过不代表完整基线、Windows 人工目视或真实设备验收通过。

## 跨电脑配置 Git 提交检查

提交检查统一使用 **CPython 3.9.10 x64**，安装目录可以不同，不必修改系统默认 Python。首次在仓库根目录执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Cheating_machine_execution_tool\scripts\install_git_hooks.ps1
```

钩子依次寻找：本仓库 `linecheck.pythonExecutable` 配置 → 已激活虚拟环境 → 仓库根目录的 `.venv` → 主源码目录的 `.venv` → `%LOCALAPPDATA%\LineCheckAssistant\build-env-py39` → `py -3.9` → PATH 中的 `python`、`python3`。已有虚拟环境无需先激活；自动搜索会跳过 Windows Store 占位入口、无法执行或版本/位数不符的候选。

非标准位置或其它名称的已有环境，可单独指定（换成该电脑的实际路径）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Cheating_machine_execution_tool\scripts\install_git_hooks.ps1 -PythonExecutable "C:\my-project-env\Scripts\python.exe"
```

脚本先验证解释器，再将绝对路径写入本仓库 `.git/config`，不会把本机路径提交到源码，也不会影响其它仓库。不带参数重新安装钩子会保留已有配置；指定路径失效或版本不符时会阻止提交并提示修正，不会悄悄换用其它环境。恢复自动识别：

```powershell
git config --local --unset linecheck.pythonExecutable
```

提交时显示实际 Python 路径、版本与位数，进入主源码目录按 [分级规则](docs/GIT_VALIDATION_LEVELS.md) 选择验证级别。主干及合并提交保持完整门禁。静态检查先行，GUI 静态预检由正式测试入口执行一次，Tk/Qt 运行时隔离和主线程垃圾回收保护保持不变。实时显示测试进度、阶段/模块和垃圾回收耗时；检查失败保留原始输出和退出码，阻止提交。钩子进程内使用 UTF-8，并将已有 TMPDIR/TEMP/TMP 的 Windows 短路径规范化为完整路径，不修改系统设置。

**提前验证与提交复用：**先用 `git status` 核对并暂存本次拟提交的文件，从仓库根目录执行同一个版本化钩子（不创建提交）：

```powershell
git hook run pre-commit -- -Force
```

这会实际执行八类完整基线。成功后生成位于当前 worktree 的 Git 元数据目录中的 `dutpilot-baseline-v1.json`（当前含验证级别的新格式），记录 Git index、实际工作区内容、测试 ID、全部检查结果、Python 及依赖实际文件和环境指纹、完成时间。相同输入且 30 分钟内提交时，完整凭证命中显示 `BASELINE RECEIPT HIT` 和 `ALL CHECKS PASSED (reused)`；快速凭证单独绑定范围并显示 `QUICK VALIDATION PASSED (reused; not full baseline)`，不能用于满足完整门禁。命中不会延长有效期。凭证不进 Git。任何未暂存差异、未追踪文件、内容/依赖/规则变化、过期、失败、中断或凭证损坏都不能复用；验证前后输入变化也不会签发凭证。

也可运行 `git hook run pre-commit` 自动分级和尝试复用，或加 `-- -Full` 明确要求完整级别。仓库根目录的原 PowerShell 入口同样支持 `-Full`（需要实际重跑完整门禁时加 `-Force`）：

```powershell
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\Cheating_machine_execution_tool\scripts\run_git_pre_commit.ps1 -Force
```

建议提前验证使用 `git hook run`，保证与提交钩子同一解释器/调用环境；不同环境指纹不可复用，无法核验输入时回退完整验证。完整基线脚本由提交门禁调用，不再作为独立完整回归或标准构建入口。普通快进不调用本地提交钩子，快速候选必须通过完整合并提交门禁后才能用于主干或发布，具体操作与限制见 [分级规则](docs/GIT_VALIDATION_LEVELS.md)。原串行路径保持默认；四进程候选实验入口为主源码目录 `python scripts/compare_baseline_parallel.py`，仅做明确候选组的三轮比较，不能替代完整门禁。当前候选 204 项三轮结果一致但未提速，未启用全量并行。

出现 `Python was not found` 通常是系统命中了 Microsoft Store 占位入口。新入口会明确指出缺少可用的 CPython 3.9.10 x64，并给出指定路径的方法；不会自动安装 Python 或下载依赖。新电脑仍需先安装对应 Python 和项目依赖；需要标准锁定环境时按下节的 `-CheckOnly` 流程准备。若解释器已找到但缺依赖，应修复所选环境后重试，不能跳过提交检查。修改 PATH 后需重启编辑器，使其读取新环境；使用本仓库显式路径配置则不依赖 Python 的 PATH 设置。此优化只影响提交检查，打包标准及入口保持下节规定。

## 在另一台 Windows 电脑打包

标准构建使用独立 CPython 3.9.10 x64、PyInstaller 5.10.1 及锁定的业务和 PySide6 依赖。Qt 目录包包含 Windows 平台插件和运行库。

1. 同步完整工程，包括 `requirements-build.txt`、`requirements-qt.txt`、`scripts/`、`tests/fixtures/`、`line_check_assistant/packaging_specs/`和图标/资源；不要复制原电脑的虚拟环境、`build/`或`dist/`。通过Git换电脑时，这些源码改动需先提交/同步；本轮不会自动提交。
2. 安装[Python 3.9.10 Windows 64-bit](https://www.python.org/downloads/release/python-3910/)，保留Tcl/Tk和pip，建议安装`py`启动器。无需把默认Python切换成3.9；脚本优先使用`py -3.9`，再查找PATH中的Python，版本和位数必须准确匹配。
3. 在仓库根目录打开PowerShell，执行：

```powershell
cd .\Cheating_machine_execution_tool
powershell -NoProfile -ExecutionPolicy Bypass -File .\build_line_check_assistant.ps1
```

脚本首次自动在`%LOCALAPPDATA%\LineCheckAssistant\qt-build-py39`创建独立环境并联网安装锁定依赖；以后复用并检查该环境。正式打包前必须使用通过完整 Git 提交门禁的候选（快速门禁不足），脚本检查存在 HEAD 且全仓库无暂存、未暂存或未追踪改动（忽略正常 Git 忽略项），并在环境准备后及产物核验后复核同一提交及干净状态。每次检查版本、隔离状态和依赖，不再重复运行完整基线；任一步失败即停止构建，不跳过门禁或回退全局环境。其他电脑克隆已完整验证的交付提交后的干净仓库可直接打包，无需本机历史提交凭证；构建脚本不能自动证明历史提交实际通过过本地钩子。使用脚本相对位置解析工程路径，支持移动目录、换盘符、中文及空格路径。每次构建使用独立输出目录。

**本地旧版清理**　验包和最终 Git 检查都通过后，脚本在本次 `build` 批次目录写入 `.dutpilot-build.json`，记录版本、相对输出路径和文件摘要。随后只在当前工作树永久删除已登记且版本号更低的 `build` 和 `dist` 批次，不经过回收站。需要长期留存的旧包请提前复制到构建目录之外。默认时间戳目录和自定义目录采用相同规则。

同版重建和更高版本会保留。没有登记记录、文件有改动、存在链接、受 Git 跟踪或正在使用的批次不清理，也不会关闭旧程序。遇到占用等问题会显示原因，后续成功构建会再次检查。构建失败和 `-CheckOnly` 不触发清理。GitHub Release 仍按单独的发布流程处理。

本次迁移遗留的 `dist/LineCheckAssistant.exe` 单独按本机 `build/.dutpilot-legacy.sha256` 登记。仅在构建 v1.3.2 或更新版本成功、原程序已退出且摘要一致时删除该文件和登记记录。其他电脑没有这条记录时不处理同名文件。

如果Python不在PATH且没有`py`启动器，在构建命令末尾加`-BasePython "实际安装目录\python.exe"`。若希望使用另一个独立环境，加`-PythonExecutable "新环境目录\Scripts\python.exe"`，脚本仍会自动准备并严格检查它。环境被装入额外库时会拒绝构建；可指定新的环境目录重新准备，不改全局Python。

只准备和检查环境、不运行完整基线、不生成EXE（允许在未提交时执行）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\build_line_check_assistant.ps1 -CheckOnly
```

标准脚本默认构建 Qt，拒绝退役的 `-Gui Tk`。每次在 `dist/qt-<构建批次>/` 下保留完整便携目录、ZIP、SHA256 和构建报告。原有 EXE/PYZ、Qt 插件、运行文件清单、脱敏配置和 ZIP 检查通过后才制作安装包。静态检查安装器图标、版本、普通用户权限、嵌入 ZIP 逐字节一致性和最终 SHA256，通过后才可进入最终 Git 复核与本地清理。打包机不运行安装器、卸载器或新程序。

`-CheckOnly` 和标准构建会准备 [NSIS 3.13](https://sourceforge.net/projects/nsis/files/NSIS%203/3.13/) 编译器，无需系统安装。可预先将官方 `nsis-3.13.zip` 放到 `%LOCALAPPDATA%\LineCheckAssistant\build-tools`，校验 SHA256 `ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8`。缓存缺失时自动下载，每次从已核验的 ZIP 临时解压编译器。预检不制作安装包。安装器格式和所需启动器接口均从 1 开始，今后若变更启动器接口须提高新包所需版本，让旧端提示手动覆盖安装。

每次正式构建自动隔离启动器依赖。主程序保留飞书 SDK 和 Qt 兼容组件。便携 ZIP 根目录的启动器以原始字节保存，安装和卸载均从自身资源提取该文件并在执行前核对 SHA256。构建时还会静态重建卸载器，检查两个程序的 CRC、内嵌 ZIP 和重复内容。原安装包格式、离线安装与更新入口保持兼容。

控制台和 `PACKAGING_REPORT.json` 的 `size_report` 给出安装包、ZIP、安装器额外开销、启动器、主程序、PySide6 及压缩后最大的十个文件。报告以字节记录，控制台使用 MiB。`main_pyz_top_bytes` 是主程序内部 Python 模块按顶层包聚合的前十项，不能与 ZIP 体积相加。历史对比取本工作树最近登记且报告和安装包摘要仍匹配的批次，缺少历史记录时跳过对比。安装包超过 60 MiB 只告警，依赖或完整性检查失败仍中止。新增依赖请核对体积变化。

安装包专项和目标电脑复验见[安装版验证](docs/WINDOWS_INSTALLER_ACCEPTANCE.md)。

当前标准规格为 `DUTPilotQt.spec`。旧版 Tk 构建规格已从当前源码移除，复现历史构建时使用对应的历史 Git 提交。旧主程序源码退役以[依赖和业务回归核对](docs/TK_RETIREMENT_AUDIT.md)为准。

## GitHub 发布附件

标准构建同时生成全部人工确认案例及修订快照 `CONFIRMED_CASES.json`，包含停用记录，同一份快照随EXE和便携ZIP交付。来源为当前Windows用户的共用案例库及迁入的旧AI/项目库；导出失败阻止构建，空库可生成空快照。包校验核对EXE/ZIP内快照与构建快照一致并记录案例数、修订数及SHA256。目标电脑的AI服务启动后只补充新案例，保留本地修订、停用和删除结果；共用库位置与备份方法见操作员说明。不复制整个AI数据库，GitHub附件仍仅为以下两份。

从首个安装版起，GitHub Release 只上传同一次标准构建的两个文件。

- `DUTPilot_Setup.exe`
- `DUTPilot_Setup.exe.sha256.txt`

本地保留已验的便携 ZIP 作为安装器的内嵌资源，版本说明、第三方声明和启动器校验文件随包提供。对外说明只指引下载安装包和对应校验文件，首次从便携版手动迁移。程序内更新按数据读取资源，不执行下载的安装器。

在草稿中上传两个附件，核对 GitHub 返回的大小和 SHA256，发布并确认新版为 Latest，核对该版本的 `UPDATE_MANIFEST_VERIFIED` 成功记录后才清理旧 Release 及附件。清单未通过时保留旧版。自 V1.3.4 起，发布后不再重新下载附件或运行源码更新客户端复验。保留 Git 标签和源码历史。构建脚本只负责本地构建，不自动上传。用户使用程序内更新时仍会校验下载的安装包。

### 发布更新清单

1. [DUTPilot update manifest](.github/workflows/update-manifest.yml) 须在默认分支生效。启用 GitHub Actions，允许工作流以 `contents: write` 写入 `updates` 分支。首次启用时在 Actions 中选择该工作流和默认分支，点击 **Run workflow**，为当前 Latest 初始化清单。客户端无需令牌。
2. 发布或编辑正式版时，工作流读取 Latest 元数据，核对触发版本、安装包和校验附件的地址、上传状态、大小和摘要。首次创建独立分支，此后在同一提交写入 `latest.json` 与 `versions/<标签>.json`，保留历史清单。清单不会作为第三个附件上传。
3. 清理旧版前，确认工作流成功且日志中的 `UPDATE_MANIFEST_VERIFIED <标签> <提交>` 与本次 Latest 及远端 `updates` 分支头一致。工作流只维护清单，旧版清理仍由发布流程执行。触发缺失、写入失败或 Latest 变化时，先保留旧版，检查附件及分支权限，手动运行工作流并重新核对。使用 GitHub Actions 内置令牌发布导致未触发时也按此处理。

## 文档职责

| 文件 | 只负责什么 | 何时更新 |
| --- | --- | --- |
| `AGENTS.md` | 人与 AI 的硬规则、目录边界、文档更新纪律 | 工作流或硬规则变化时 |
| `PROJECT_STATUS.md` | 当前能力、待办、限制、继续开发入口 | 当前状态或后续入口变化时 |
| `ACCEPTANCE_BASELINE.md` | 不变量、验收状态、真实样机待确认项 | 功能边界或验收结论变化时 |
| `DEVELOPMENT_LOG.md` | 已完成改动的时间顺序记录 | 每次完成代码、测试、文档或构建调整后 |
| `Cheating_machine_execution_tool/line_check_assistant_README.md` | 操作员使用方式与界面可见行为 | 操作步骤、配置项或界面行为变化时 |
| `Cheating_machine_execution_tool/THIRD_PARTY_NOTICES.md` | 当前发布涉及的第三方声明边界 | 依赖、随包组件或发布方式变化时 |

发生功能改动时，实施者先按 `AGENTS.md` 判断需要同步哪些文档；不以 `DEVELOPMENT_LOG.md` 代替当前状态，也不以 `PROJECT_STATUS.md` 代替验收证据。

## 目录边界

- `Cheating_machine_execution_tool/src/`：当前主程序的 core / services / models / ui。
- `Cheating_machine_execution_tool/line_check_assistant/`：Tk 主窗口、配置 store、窗口和页面升级集成。
- `Cheating_machine_execution_tool/tests/`：当前主程序单元测试。
- `Cheating_machine_execution_tool/Auto_power_on_off_tool/`：旧工具源码与当前程序仍使用的本机配置目录；默认不扩展旧工具业务代码。全流程子任务7按项目负责人明确要求，通过新 service 的独立无 GUI 子进程复用旧 `test_case/common/clients` 业务类，但不启动或实例化旧 GUI；其它当前主程序路径继续与旧业务隔离。
- `Cheating_machine_execution_tool/test_boot_upgrade/`、`Page_upgrade/`、`SdmcUbusLib/`：历史实现或协议参考；修改前必须先确认当前主程序是否依赖。

## 本机文件与发布边界

- 按负责人要求，`Cheating_machine_execution_tool/Auto_power_on_off_tool/config/` 下所有配置与源码文件均纳入 Git 跟踪，包括本机配置；后续新增配置可正常加入跟踪，自动生成的 Python 缓存仍按通用规则忽略。
- `build/`、`dist/`、日志和测试结果是生成物，不提交 Git。
- 打包后不得在当前 PC 运行安装器、卸载器或新生成的 DUTPilot.exe，仅做静态核验并报告产物路径。
- 上述配置按负责人要求原样纳入跟踪；其中的 webhook、密码或其他凭据不要额外复制到文档、日志或提交说明；配置模板化与凭据轮换应作为单独任务处理。

中兴C300： 
GPON ONU类型模板:
SD-41 (4GE,1POTS)
OSCAR_GPON (5GE,2POTS)

DBA带宽模板：
1G：  1G、1000m
100M：100M
50M： 50M



中兴C600：
XGSPON ONU类型模板:
NP7287XGS (4GE,1POTS)
OSCAR_XGS (5GE,2POTS)

GPON ONU类型模板:
TZW-99 

DBA带宽模板：
1G： HGU-1G
10G：WT-10G


