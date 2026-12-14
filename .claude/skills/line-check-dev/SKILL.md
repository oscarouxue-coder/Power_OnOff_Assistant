---
name: line-check-dev
description: DUTPilot 开发工作流。开工前先读 AGENTS.md + PROJECT_STATUS.md + DEVELOPMENT_LOG.md（最近 3 条）+ ACCEPTANCE_BASELINE.md 相关章节；按 ui/core/services/models 分层；日常修改默认只跑相关检查，完整基线仅在 Git 提交阶段（预提交验证或实际提交钩子）执行，打包不重复运行；按规范追加 DEVELOPMENT_LOG.md 条目；默认不自动 commit；构建后不运行 dist\DUTPilot.exe。覆盖任何代码改动、BUG 修复、重构、文档同步、真实样机验收记录。
---

# DUTPilot 开发工作流

> 适用场景：开关机测试环境搭建助手（Windows Tkinter 桌面工具）的任何代码改动、Bug 修复、文档同步、真实样机验收记录。
> 工作目录：`F:\Aouxue\Power_OnOff_Assistant\`；主源码：`Cheating_machine_execution_tool\`。
> 所有 `src/`、`line_check_assistant/`、`tests/`、`scripts/` 相对路径均以主源码目录为准；先 `cd Cheating_machine_execution_tool` 再运行命令。

---

## 1. 开工前必读

按顺序读这 5 份文档，建立对当前状态的不变量认识：

| 文件 | 必读章节 | 用途 |
| --- | --- | --- |
| `AGENTS.md` | 全文件 | 项目硬规则、目录分层、文档纪律 |
| `PROJECT_STATUS.md` | 表格 + 「已完成/待完成/限制」 | 当前能力清单与未验收项 |
| `ACCEPTANCE_BASELINE.md` | §0 基线 + §1 全局不变量 + 改动章节 | 验收标签、grep 自检项、禁止破坏点 |
| `DEVELOPMENT_LOG.md` | 顶部最近 3 条 | 已完成改动的时间顺序记录与最近同类改动的写法 |
| 改动相关章节的单元测试 | `tests/test_<相关>.py` | 看现有断言、约定 mock 风格 |

**关键 grep 自检项（验收基线 §1.3）**：

```bash
# 以下命令在主源码目录执行；全部必须命中
grep -r "bbfdm.operate" src/
grep -r "tclinux_allinone" src/
grep -r "192.168.1.1" src/
grep -r "vlan_to_serial_port" src/ line_check_assistant/
grep -r "MAX_PARALLEL_UPGRADES = 8" src/
grep -r "clamp_parallel_count" src/ line_check_assistant/
grep -r "source_address=(bind_ip, 0)" src/ line_check_assistant/
grep -r "Device.Firewall.<X_SDMC_>Security.AccessCtrl" src/

# 严禁出现
grep -rn "0.0.0.0" src/core/tftp_transport.py src/core/telnet_transport.py
```

---

## 2. 分层与文件位置（硬规则）

```
src/ui/        只放界面代码（无业务编排）
src/core/      单个底层能力（ping、ssh、telnet、串口、TFTP、升级、写参 transport）
src/services/  多步骤流程编排
src/models/    数据结构与字段定义
src/utils/     工具函数（少量）
config/        兼容单项目配置在Auto_power_on_off_tool/config/；多项目由ProjectContext显式提供独立草稿/已保存版本/任务快照，见操作员说明和single-instance-multi-project计划
assets/        图标和图片
logs/          运行日志，不提交 Git
tests/         unittest（与 src/ 平级，从 src.X 与 line_check_assistant.X 导入）
scripts/       运行和打包脚本
line_check_assistant/  Tk 主程序、配置 store、UI 窗口、网络/页面升级模块
```

**禁止**：
- 业务逻辑写在 UI 文件里（`line_check_assistant/app.py` 的 UI 部分只能显示/输入/调 service）
- 改动 `Auto_Power_On_Off_Tool.py` 源码（旧工具，不再演进）
- 改动 `build/`、`dist/`、`logs/`、`.venv/`

### 2.1 渐进式模块化与已验收功能保护（硬规则）

1. **现有已验收功能采用渐进式整理。** 允许为明确的 AI 接入、业务复用或维护需求实施局部等价提取、适配与整理，保留现有行为；大范围调整遵循 AGENTS.md 的需求和验证边界。
2. **新增功能从正确的独立模块开始。** 新窗口优先放 `src/ui/`，业务流程放 `src/services/`，底层协议放 `src/core/`，请求/结果模型放 `src/models/`；`line_check_assistant/app.py` 只保留入口装配、输入收集、service 调用和 Tk 主线程回调。
3. **旧代码只做需求触发的小步整理。** 当前需求必须修改既有大块代码时，只整理该需求直接涉及的一个功能或一个边界；保留既有入口、方法名或必要兼容代理，确保可以单独回退。
4. **允许关联紧密的局部结构调整与功能修改同轮实施。** 不在同一轮同时大范围搬迁代码并改变默认值、INI / JSON 持久化、确认弹窗、执行日志、线程 / 队列、停止事件、设备命令或业务时序。确需合并时，先向用户确认并在计划中写明不可变行为、验证和回退方式。
5. **先保护再移动。** 结构调整前补齐当前行为的特征测试；调整后按影响范围运行专项测试，完整基线仅在 Git 提交阶段按 §5 执行。涉及已验收 UI 时继续做 Windows 源码版复验；涉及真实设备路径时只能由项目负责人提供现场结果，不得把自动化测试升级为真实样机验收。
6. **禁止用 Mixin 或共享全局状态掩盖耦合。** 新模块应拥有明确输入、输出、生命周期和停止边界，不得只是把同一批 `self.xxx` 状态分散到多个文件。
7. **模块窗口背景统一。** 使用与测试项配置相同的 `COLOR_BG`（当前`#eef2f5`），调用`src/ui/module_theme.py::apply_module_theme`应用局部背景，动态控件同样沿用；保留按钮、输入/日志区、状态文字色和原生勾选语义，不修改全局主题。AI诊断、写样机参数、串口日志、DUT配置和检查更新已接入此入口。

---

## 3. 改动分类与对应文档更新矩阵

| 改动类型 | DEVELOPMENT_LOG.md | PROJECT_STATUS.md | ACCEPTANCE_BASELINE.md | README / 子 README | tests/ |
| --- | --- | --- | --- | --- | --- |
| 新功能 | ✅ | ✅ 若改表格行 | ✅ 若改 §2.x 状态/不变量 | ✅ `line_check_assistant_README.md` 用户可见功能 | ✅ |
| Bug 修复 | ✅ | 一般不改 | ✅ 若改状态/边界 | 一般不改 | ✅ 至少 1 项回归 |
| 重构（无行为变化） | ✅ | 一般不改 | 一般不改 | 一般不改 | ✅ 全绿 |
| 真实样机验收 | ✅「真实样机验收 / 状态更新」段 | ✅ 升级状态标签 | ✅ §2.x 状态从「已实现未验收」→「已确认验收」 | 一般不改 | 一般不需新测 |
| 文档/注释/构建 | ✅ | 按需 | 按需 | 按需 | 不需 |

`ACCEPTANCE_BASELINE.md` 与 `PROJECT_STATUS.md` **冲突时以 baseline 为准**（baseline 抬头明示）。

---

## 4. DEVELOPMENT_LOG.md 追加模板（必须严格遵守）

每次改动完，在 `DEVELOPMENT_LOG.md` **顶部**追加一条（最新在最上）：

```markdown
## YYYY-MM-DD - 简短标题（动词开头，≤ 30 字）

- 类型：功能 / 优化 / 修改 / BUG 修复 / 文档 / 构建 / 测试 / 真实样机验收 / 状态更新
- 背景：（1-3 句）触发原因、用户诉求、报错信息（贴关键日志片段）
- 完成内容：（分点）① ... ② ... ③ ...
- 修改文件：（列表，每个一行相对路径）
- 验证方法：（具体可执行的命令）
- 验证结果：（py_compile 通过 / Ran N tests ... OK / 真实样机通过）
- 后续待办：（若全部完成可写"无"）
```

类型必须是以上枚举之一。标题用动词开头，不写"修复了 xxx"这种描述性语言。

---

## 5. 验证范围与完整基线触发条件

**日常修改默认只运行相关检查**：代码修改按影响范围执行必要的局部编译、相关专项测试及差异检查，不为低影响修改机械新增测试；纯文档修改只检查内容一致性、链接和差异格式，不运行代码测试。相关检查失败时先定位问题并补充直接相关的验证，失败本身不自动触发完整基线。

**完整基线仅在 Git 提交阶段执行**：拟提交文件暂存后的预提交验证及实际 `git commit` 钩子。独立全量回归请求、日常修改、重大结构调整、标准打包及 `-CheckOnly` 均不触发。仅修改局部行为、显示或进行小范围等价抽取/适配，不因“涉及已验收功能”自动触发完整基线；仍做相关检查并遵守原复验要求。用户只说“检查一下”或“验证修改”时默认相关检查。

Git 提交时由版本化钩子调用 `scripts/verify_baseline.py` 按[分级验证规则](../../../docs/GIT_VALIDATION_LEVELS.md)判定；主干、发布、合并提交、业务及未知改动仍执行 `ACCEPTANCE_BASELINE.md` §0 + §1.3 + §1.4 的八类门禁，明确准入的文档开发分支可执行快速门禁。如需强制完整提前验证，暂存拟提交文件后从仓库根目录执行：

```powershell
git hook run pre-commit -- -Force
```

仅 Git 提交门禁可复用本地同级别验证凭证。先核对并暂存拟提交文件，从仓库根目录执行 `git hook run pre-commit` 自动分级，`-- -Full` 明确完整级别，`-- -Force` 实际执行完整门禁。随后 `git commit` 自动复核是否是同一 index、工作区内容、测试清单、Python/依赖环境、对应级别的全部检查通过且完成时间不超过 30 分钟。快速凭证额外绑定分支与候选范围，不能满足完整门禁；快速候选不得直接快进主干或发布，必须通过完整合并提交门禁。输入不一致（包括未暂存差异或未追踪文件）、过期、损坏、失败或中断不能复用；验证过程中输入变化不签发凭证。凭证放在本地 Git 元数据目录。完整基线不作为日常、独立全量回归、打包或结构调整的验证入口。默认保持串行，GUI 预检和运行时隔离、每项测试前主线程 GC 不变；单独 `scripts/compare_baseline_parallel.py` 试验不能替代完整门禁。

- 预期：`ALL CHECKS PASSED`，exit 0
- 任何一条 `FAIL` 都必须先修复再提交（`AGENTS.md` 规则 13）
- 验证包含 8 类检查：① 编译清单全量 py_compile ② 新增 `src/` / `line_check_assistant/` 源码必须纳入编译清单 ③ 全量 unittest（解析 `Ran N tests`）④ 已验收关键行为的指定测试 ID 必须实际执行 ⑤ §1.3 必须命中不变量 grep ⑥ §1.3 / §1.4 必须不出现模式 grep ⑦ GUI动作与能力覆盖清单一致 ⑧ GUI测试离屏覆盖（gui_test_coverage），覆盖失败不启动GUI测试，unittest通过严格守卫入口执行。GUI业务变更须审查并更新CAPABILITY_COVERAGE.md和动作快照；纯视觉调整且无业务动作、绑定或回调变化时仅核对覆盖是否受影响，不能以通用Shell或只登记未实现的条目虚报接入。
- 检查配置定义在 `scripts/verify_baseline.py` 的 `PY_COMPILE_FILES` / `REQUIRED_BASELINE_TEST_IDS` / `MUST_EXIST` / `MUST_NOT_EXIST`；`AGENTS.md` 中验收不变量章节是 grep 清单的可读副本

新增单测后，在实际运行的专项范围内核对 `Ran N tests ... OK` 及新增用例；完整基线触发时再核对全量结果，不为统计全量测试数额外启动完整基线。完成报告列明本轮实际执行的检查及结果；未执行完整基线时明确注明，并保留最近一次完整验证记录，不将旧结果表述为本轮结果。

---

### 5.1 GUI测试窗口隔离

新增真实GUI测试必须在创建窗口前调用`install_offscreen_windows(self)`或使用`OffscreenTkWindows()`上下文；共享辅助函数可用`requires_offscreen`声明并检查调用方作用域。命令行统一`python scripts/run_tests.py ...`，VS Code使用带“离屏预检”的任务；直接运行旧unittest命令不保证先经过门禁。GUI子进程使用`run_gui_child(..., timeout=...)`，缺少独立证据即失败。静态检查不能确认的已识别GUI入口不能自动标为通过；运行时未受管创建、错误线程、原生对话框及泄漏作用域保留失败，即使异常被捕获。禁止整文件豁免、全隐藏、放宽断言或新增跳过。Windows原生像素专项可使用`native_render=True`的系统核验非输入私有桌面；不切换用户桌面，隔离失败不回退。普通布局测试继续屏幕外真实映射，实体多屏和目视结论另记。

PySide6迁移原生测试使用独立环境与`qt_test_guard.QtTestScope`/`install_qt_test_scope`，经`run_gui_child(..., framework='qt', native_render=True, timeout=...)`启动同一测试入口。运行`python scripts/verify_qt_migration.py --output <目录>`覆盖100/125/150%显式Qt缩放和全部指定原生用例，缺环境/插件/证据或任何用例失败均失败；不将Tk作用域当作Qt保护，也不在原Tk构建环境安装Qt。此专项与原完整基线分别记录；真实Windows系统DPI切换仍待人工验证。

## 6. 真实样机验收记录

按 `ACCEPTANCE_BASELINE.md` §0「状态标签」定义升级流程：

1. 用户线下确认通过 → `DEVELOPMENT_LOG.md` 顶部追加「**真实样机验收 / 状态更新**」条目
2. `PROJECT_STATUS.md` 对应行从「代码与单元测试通过...待真实样机验收」→「已 N 台真实样机验收（YYYY-MM-DD）」
3. `ACCEPTANCE_BASELINE.md` 对应 §2.x 状态标签：
   - 全场景通过：`- **状态**：已确认验收`
   - 部分通过（如仅 1 台）：`- **状态**：已确认验收（N 台单台，YYYY-MM-DD）/ 已实现未验收（2/4/8 台并行）`
4. 在「核心验收行为」列出主执行日志期望序列（用户核对实际跑出的日志）
5. 记录本轮实际执行的检查与现场结果；仅记录负责人提供的现场验收结果时不自动运行代码测试或完整基线。若按 §5 触发完整基线，再更新最近一次完整验证记录，否则保留旧记录并注明本轮未运行。

**不要**在没有真实样机记录的情况下擅自升级状态标签。

---

## 7. Git 提交规则（硬规则）

- **默认不自动 commit**：改完代码不要 `git add` 或 `git commit`，等用户说"提交"再执行
- 提交时 Co-Authored-By 必须保留：`Co-Authored-By: Claude <noreply@anthropic.com>`
- 仅当用户明确说"提交"才执行；用户说"先不提交"则保留工作区改动
- 不动 `build/`、`dist/`、`logs/`、`.venv/`（即使有改动）

---

## 8. 构建规则（硬规则）

- 2026-11-17产品改名为DUTPilot，后续产物使用新名称；源码包/入口、旧数据及构建环境路径、Windows应用标识保留。新客户端支持新旧附件名，旧客户端首次换版需手动下载；历史发布记录和已生成产物不改名。

- 2026-10-17负责人确认17.23MiB精简包在其它电脑可以正常运行；以后打包必须采用根README的跨电脑标准：CPython3.9.10 x64仓库外独立环境、`requirements-build.txt`锁定依赖/PyInstaller5.10.1，排除NumPy/OpenBLAS、lxml、PyQt5，禁用UPX。该反馈只确认异机运行，不推定所有设备专项已验收。
- 标准入口`build_line_check_assistant.ps1`要求已有 Git HEAD 且工作区干净（无暂存、未暂存及未追踪改动），自动准备环境、执行`check_build_environment.py`后，使用仓库内相对路径spec构建并检查实际归档/ZIP/哈希。不得绕过入口回退全局Python或临时调整排除项；换电脑不复制虚拟环境。新依赖或工具链升级需单独验证。
- 标准脚本在独立目录生成新包，支持 `-OutputDirectory` 和 `-WorkDirectory` 自定义批次。验包和最终 Git 检查通过后，登记本次产物并永久删除当前工作树内已登记、内容未变的低版本成品和中间文件。同版、更高版本、占用中及无法安全确认的批次保留。构建失败和 `-CheckOnly` 均不清理。正式打包和预检均不运行完整基线。完整步骤及无 PATH 时的 `-BasePython` 用法见根 README。

- 从首个安装版起，GitHub 只上传同一次标准构建的 `DUTPilot_Setup.exe` 和 `DUTPilot_Setup.exe.sha256.txt`。本地保留便携目录、ZIP 和原有全部校验。锁定 NSIS 3.13，安装包的图标、普通用户权限、版本、内嵌 ZIP 及哈希全部通过静态检查后才能登记和清理低版本。打包机不运行安装器、卸载器或新程序。先草稿上传并核对大小和 SHA256，设为 Latest 后匿名完整下载校验两个附件并验证源码更新客户端，再清理旧 Release 及附件。保留 Git 标签和源码历史。
- GitHub每次发布只保留本次新版Release：创建草稿并上传两个附件、核对大小/SHA256，发布为Latest，匿名完整下载校验两个附件并验证源码更新客户端后，再删除全部旧Release及附件。不删除Git标签或源码历史。V1.2.6及其六份附件、历史发布记录不追溯修改。
- 对外发布说明仅包含用户可见更新、下载与使用说明；不加入构建/测试数量、源码基准或工作区提交状态，以及打包电脑未运行/现场验收声明。验证和验收边界仍按本工作流写内部开发日志、状态及验收基线。
- 公开说明指引下载安装包与其 SHA256 校验文件。旧便携用户首次手动迁移。安装版内置更新只读取已校验的程序资源，不运行下载的安装器。

```powershell
# 打包
powershell -NoProfile -ExecutionPolicy Bypass -File .\build_line_check_assistant.ps1

# 打包后不要在当前 PC 运行 EXE —— 只确认打包成功并报告路径
# dist\DUTPilot.exe 仅在交付现场运行
```

---

## 9. 何时进入 plan mode

按工具内置触发条件 + 项目特定场景：

**必须 EnterPlanMode**：
- 新功能（添加新窗口、新流程、新协议）
- 多文件改动（≥ 3 个 py 文件）
- 修改 `src/core/`、`src/services/`、`src/services/sample_parameter_service.py` 等核心模块
- 改动不变量相关字段（`source_address`、`bind_ip`、`MAX_PARALLEL_UPGRADES` 等）
- 跨模块搬迁既有代码、拆分已验收窗口或重构线程 / 队列 / 停止边界；开始前还必须取得用户明确确认

**可以跳过**：
- 单行 typo / 注释调整
- 单元测试本身的修正
- 文档/DEVELOPMENT_LOG 同步

plan 文档存放：`.claude/plans/<slug>.md`（参考已有 `telnet-ubus-pre-enable.md`、`parallel-upgrade-to-8.md` 的格式）。

---

## 10. 常见坑（来自 DEVELOPMENT_LOG 真实记录）

| 坑 | 现象 | 规避 |
| --- | --- | --- |
| 串口升级 `sleep_fn=None` | `'NoneType' object is not callable` | telnet 路径走 `time.sleep`，不要传 `None` |
| UBUS set 用参数路径 | fault 9005 `EnableEnable` | 总开关 SET 用对象路径 `...AccessCtrl.`（末尾带点），不是参数路径 |
| 写参时先建 TCP 后 UBUS | telnet 端口未监听 timed out | 先 `enable_telnet_via_ubus` 再 `TelnetSession(...)` |
| 工厂模式 `ppctl clear` 位置 | 工厂模式重启复原 ppctl 表，"清空"白做 | 移到「二次登录成功后、15 项 set 之前」 |
| TelnetSession 不锁源 IP | 多网卡下随机选样机 | 严格 `socket.create_connection(..., source_address=(bind_ip, 0))`，不可绑直接抛错不回退 `0.0.0.0` |
| `network_card_ip.ini` 缺 `factory_bind_ip` | 弹窗报错"缺少工厂模式配置" | 用 `factory_bind_ip_for(network_card_ip)` 按"29 网段、主机位不变"派生（`network_ops.py`） |

---

## 11. 完成一次改动的标准动作清单

执行下列清单前，先应用 §2.1：判断是否触及已验收功能；若是，默认保持现有结构，只在当前需求直接边界内小步修改并列出不可变行为。新增功能必须先确定独立 `ui / services / core / models` 落点；跨模块搬迁既有代码时，即使文件数量未达到 3 个，也必须先写计划并取得用户确认。

1. 读 5 份文档，定位改动的 §2.x 章节与已有断言
2. **若改动 ≥ 3 文件或核心模块**：写 `.claude/plans/<slug>.md`，用 `EnterPlanMode` 让用户确认
3. 写代码（遵守分层、保留 `sensitive` / `known_secrets` 形参兼容）
4. 按改动需要补充相关单测（参照 `tests/test_*.py` 同类断言风格；优先 mock 外部 IO）；不为低影响修改机械新增测试，纯文档修改不运行代码测试
5. 先按 §5 判断触发条件，再选择验证范围：日常只做相关检查；仅在 Git 提交阶段通过预提交验证或提交钩子执行完整基线并确认 `ALL CHECKS PASSED`。相关检查失败先修复并补充直接相关验证，不自动扩大到完整基线
6. 在 `DEVELOPMENT_LOG.md` 顶部追加模板条目
7. **按 §3 矩阵同步其它文档**（PROJECT_STATUS / ACCEPTANCE_BASELINE / README）
8. 把改动文件、本轮实际验证结果、后续待办告诉用户；未运行完整基线时明确注明，保留最近一次完整验证记录，不将旧结果表述为本轮结果
9. **不执行 git commit**，等用户说"提交"
