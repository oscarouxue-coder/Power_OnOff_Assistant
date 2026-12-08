# DUTPilot 原生聊天与循环开关机证据

起点为本地唯一分支 `main` 的 `b5f8615eaef90bfd14457d7a0c3d95860ec1fa6f`。开始实施时暂存、未暂存、未跟踪文件均为 0。以下模型和 GUI 回放均使用临时项目，未操作现场设备。改动保留在工作区。

## 工程师实际经过的七轮

下表摘录离线可控模型的实际回执。完整记录含逐轮原话、模型选择、只读工具入参、返回数据和最终答复。两次回放独立创建项目，批次编号应在各自实录内对照。[离线完整实录](offline.json) · [DeepSeek 完整实录](deepseek.json)

| 轮次 | 用户原话 | 实际结果 |
|---|---|---|
| 1 | DUT03 为什么离线？ | 离线模型直接答「一般要区分供电、启动和网络检测阶段。」根会话保留了 DUT03。真实 DeepSeek 首轮即查询归档。 |
| 2 | 我是说刚才挂测那一轮。 | 同一会话查到 DUT03 第 4 轮执行中，事件 #70。最近发布已过期，缺少结束记录，离线原因待核实。 |
| 3 | 前面三轮也这样吗？ | 第 3 轮失败且有 Ping 异常（#69）。第 2 轮登录重试后成功（#68、#67、#66）。第 1 轮成功（#2）。 |
| 4 | 把这套排查方法记下来。 | 展示本项目草稿，步骤为定位批次、核对逐轮结果和过程异常、核对同批可归属日志。缺少证据时停止归因。 |
| 5 | 确认入库 | 保存本项目「循环开关机轮次排查」修订 1。 |
| 6 | 换一台，查 DUT07 这轮发生了什么。 | 在另一批次查到 DUT07 第 1 轮成功（#73）。该设备没有调试串口，答复注明跳过时间对齐。 |
| 7 | 换个问法，DUT07 在这次开关机中哪里出了问题？ | 关闭工作台和数据库后，由新 Python 进程打开同一项目并新建会话。命中已确认的 v1，重新取到 DUT07 本批 #73。 |

样本来自 `tests/test_power_round_chat.py` 的 `sample()`。项目内使用真实运行快照、台账和任务事件表。DUT03 和 DUT04 同批，DUT03 第 2 轮包含跨页的 65 条重试，DUT04 故意缺少大部分轮次，两者之间还混入明确归属于另一通道的文字。DUT03 另有较早批次。DUT07 的已结束批次用于重启复用。另一个用例从 GUI 的预览确认入口和聊天启动入口分别准入任务，用设备桩经原业务回调写事件，再从聊天核对两批结果。

DeepSeek 在多次真实回放中也有一次首轮返回了不一致的工具参数。校验拒绝了这次请求，工具回执为零。[该次真实失败记录](deepseek-rejected.json)。回放器现会在首轮出错后仍发送操作者的纠正语。离线专项另在首轮强制模型超时，仅凭下一轮「我问刚刚那次开关机」恢复到原先提到的 DUT03。正式报告保留成功和失败两种结果。

## 代码及证据边界

以下路径以 `Cheating_machine_execution_tool` 为根。

| 范围 | 修改入口 | 解决的问题 |
|---|---|---|
| 项目证据 | `src/services/power_round_evidence.py`、`power_run_overview.py`、`qt_log_history.py`、`qt_power_logs.py`、`qt_archived_logs.py` | 复用概览的参测清单、阶段格式和历史分页。按项目及原任务 owner 核对 run.json 与归档目录，按通道过滤后分页。支持任务编号、运行目录编号和有可信映射的诊断编号。 |
| 能力及权限 | `capability_observation_service.py`、`ai_capability_adapter.py`、`capability_catalog.py` | 新能力 `power.rounds.read` 只读一个已验证通道。已发布的本机 GUI 多 DUT 任务可按通道查阅。既有 `logs.power` 在项目模式按本次归档提取受限片段。 |
| Qt 旁路 | `qt_ai_chat.py`、`ai_evidence_context.py`、`qt_pipeline_serial.py`、`capability_device_services.py` | 修复 Qt 与父类均跳过设备证据的问题。只接收相同诊断批次和通道的类型化 IPC，去重保存。已有 GUI 诊断开始回调携带任务 owner。已打开串口的文件标识及起始字节用于对齐；同一秒的观测只提供时间引用。 |
| 会话及方法 | `workspace_model_turn.py`、`qt_workspace_chat.py`、`workspace_power_rounds.py`、`workspace_skills.py` | 根会话保存指代、核定映射、批次、轮次范围和事件引用。每轮通过已有模型决策和后台通道继续。查询回写前复核权限和选择。方法经确认写入现有版本库，保留作用域和脱敏验证依据。 |
| Qt 窗口 | `src/ui/qt/ai_chat_dialog.py`、`ai_chat_controller.py`、`ai_monitor_dialog.py`、`module_visual_preview.py` | 目标和权限移至上方，详情按需展开，普通输出中使用原发送区停止回答。保留快捷指令、临时审批及 ZCode。修复诊断引擎选择框构造时提前显示和串口预览缺少历史参数。 |
| 回归及登记 | `tests/test_power_round_chat.py`、`test_power_round_isolation.py`、`test_qt_workspace_chat.py`、`test_qt_global_project_access.py`、`qt_workbench_probe.py`、`scripts/replay_power_round_chat.py`、`verify_baseline.py`、`verify_capability_coverage.py`、`verify_qt_migration.py`、`capability_gui_actions.json`、根能力矩阵 | 记录受控业务入口、编译清单、模型回放、实际 GUI 输入、五态布局、权限、读取取消和开关机桩轨迹。 |

归档中「等待第 N 轮」「第 N 轮执行中」「第 N 轮完成」和检测重试来自业务回调。指令发送日志可能只有物理输出编号和命令，缺少可证明的逐 DUT 轮号。启动等待和部分检测开始/结束也无可独立核对的逐轮时间。此时报告最近已记录的阶段。物理上电状态、掉电原因、启动超时以及这些阶段的耗时仍需独立证据。已发布的批次文件观察在回复中单列，带类型、文件名摘要、页起点和行号。超过查询上限会提示更早部分未核对。

一个轮次有唯一的「执行中」和完成回执，且起止时间有效、分页完整、没有续跑时，才报告两条事件之间的秒数并引用两个事件号。两批归档具有相同的排序时间且会影响选择时，返回候选批次。已确认技能修订留存核对过的事件数量和摘要，可恢复指定版本；摘要用于校验来源，不含地址、凭据、原始行文或设备结论。串口起始文件标识和字节位置来自当前进程实际打开的会话，重启后若缺少可核实的同批串口关联，答复会说明这一缺口。

## Qt 同尺寸对照

Windows 私有桌面的真实 Qt 窗口，100% 缩放，1320 × 720。数据为脱敏演示视图。原生测试另从可见输入框完成普通问答、纠正、前三轮对比、追问第 2 轮依据、提炼草稿、文字确认和换到 DUT07 七步，核对根会话和回复。

| 原有入口 | 本次核对 |
|---|---|
| 模型引擎、新建会话、左侧会话列表与管理 | 保留原生与 ZCode 的启动入口，以及历史会话选择、重命名和删除。 |
| 诊断报告、已确认案例、模型连接、实时诊断与监控 | 继续打开现有管理窗口。日常问题、进度、依据和方法管理可从输入框完成。 |
| 任务详情、会话操作 | 原生会话默认收起工具回执、权限说明及用量；展开后仍可检查。公开检索继续使用会话菜单中的既有授权。 |
| DUT 目标、权限、发送、停止 | 顶部显示目标，具备权限设置时显示当前档位。生成中显示停止回答，补参和预览审批继续使用原控件。 |

| 状态 | 调整前 | 调整后 |
|---|---|---|
| 首次打开 | [前](before/round-chat-first.png) | [后](after/round-chat-first.png) |
| 恢复会话 | [前](before/round-chat-restored.png) | [后](after/round-chat-restored.png) |
| 正在输出 | [前](before/round-chat-running.png) | [后](after/round-chat-running.png) |
| 等待补参 | [前](before/round-chat-input.png) | [后](after/round-chat-input.png) |
| 临时审批 | [前](before/round-chat-approval.png) | [后](after/round-chat-approval.png) |

## 挂测隔离

在起点提交的独立副本及本工作区运行相同的 `test_power_round_isolation`。两份 JSON 逐字节相同，SHA-256 为 `3ddf26be7e4ae626ee020498abf0ac66430cdb251216f82c0f1ab31a0832d5e1`。Telnet 和 SSH 的桩均验证 CH3 启动时为初始化断电、上电、断电三个写帧，续跑保留两个业务写帧。核对等待参数、状态、进度、历史及最终结果。分别使既有观察回调抛出超时、取消和一般异常，原业务回执相同。另测真实查询中途停止、修改权限后迟到的分页回执以及模型断连的助手侧行为。[改前轨迹](baseline-power.json) · [改后轨迹](current-power.json)

在另一个挂测准入用例中，设备桩在发布第 1 轮后保持运行。此时让模型超时，再让只读查询停在分页处并通过聊天停止回答。原任务的停止事件始终未置位。随后释放设备桩，原 GUI 任务正常收尾；第二个明确的聊天启动请求生成另一个批次。三档原生窗口测试也核对了关闭助手时不会发出任务取消，原归档仍为运行中。

## 本次验证记录

改前从 `b5f8615e` 使用项目入口运行六组交叉检查，157 通过，0 失败，0 跳过。实施后扩大到下列 19 组，421 通过，0 失败，0 跳过。独立复验新增查询、方法版本恢复与设备桩两组共 8 项，8 通过。早期一次 ZCode 本机回环连接被 Windows 中断，单独重跑和 19 组联合重跑均通过。GUI 动作覆盖和真实窗口隔离登记也已核对。

```powershell
python -B -X utf8 scripts/run_tests.py test_power_run_overview test_qt_log_history test_native_skills test_qt_global_project_access test_qt_workspace_chat test_power_test_resume
python -B -X utf8 scripts/run_tests.py test_power_run_overview test_qt_log_history test_native_skills test_qt_global_project_access test_qt_workspace_chat test_power_test_resume test_qt_power_setup test_qt_workspace_adapter test_qt_native_business test_zcode_bridge test_ai_conversation test_legacy_power_test_service test_power_command_receipts test_power_worker_lifetime test_legacy_power_initialization test_power_round_chat test_power_round_isolation test_typed_power_admission test_compat_power_admission
```

Qt 原生专项在受核验的 Windows 非输入桌面运行。100%、125%、150% 各自重跑五态窗口、七轮可见输入、菜单控件和历史详情四项，12/12 通过，隔离守卫 0 项违规。迁移整套中的旧 PC 连续诊断、补充回执和被动串口三个用例在起点提交也失败。前两项预期进入仅本机取证的 `pc` 记录，现有全局项目转交保存在 `general` 记录中。串口用例能读到桩串口并返回，但全局执行提供的工具集合超过用例预期的三项。150% 下按「菜单控件 → 分隔比例恢复」顺序运行时，主窗口概览分隔条的最小高度限制了历史比例。两版均能重现同样的 16.30 像素差异，单跑恢复用例两版均通过。Qt 迁移整体仍待通过。

| 最后一次按整套运行 Qt 迁移用例 | 通过 | 失败 | 跳过 |
|---|---:|---:|---:|
| 100% | 212 | 3 | 0 |
| 125% | 212 | 3 | 0 |
| 150% | 211 | 4 | 0 |

运行了下方的完整迁移命令。最后一轮按相同的五个 probe 模块、原生窗口守卫及必测清单，在三个独立私有桌面分别复验。项目权限、开关机证据、方法版本、单通道历史及挂测隔离五组另跑 63 项通过。可见输入用例追加了关闭助手的断言后，三档各单独复验通过。可在各档输出的 `tests.txt` 按以下测试名定位失败。

- `QtProjectWorkspaceTests.test_pc_continuous_diagnosis_uses_local_scope_and_keeps_query_evidence`
- `QtProjectWorkspaceTests.test_qt_supplement_receipts_survive_late_snapshots_and_only_confirm_next_transport`
- `QtProjectWorkspaceTests.test_qt_chat_reads_only_the_open_project_serial_monitor`
- `QtWorkbenchTests.test_layout_ratios_reload_window_pages_and_visible_splitter_panes`（150%）

针对数字补参、唯一授权通道和根会话继续查询，使用上面五组加 `test_qt_workspace_chat` 再跑 128 项，全部通过。收到明确的待选 DUT 号（如 `03`）后直接复用原请求和读权限，仍由同一后台通道生成回执。

本轮交付为未暂存的工作区代码。依据仓库规则 13，Git 提交时才运行八类完整基线门禁。

## 复验

在主源码目录使用项目 Qt Python 环境。离线回放和真实模型回放均在临时目录创建样本。真实模型仅读取已配置的对应连接，输出文件记录样本及回执。

```powershell
python -B -X utf8 scripts/run_tests.py test_power_round_chat test_power_round_isolation
python -B -X utf8 scripts/replay_power_round_chat.py --output "$env:TEMP/dutpilot-offline.json"
python -B -X utf8 scripts/replay_power_round_chat.py --model deepseek-flash --output "$env:TEMP/dutpilot-deepseek.json"
python -B -X utf8 scripts/verify_capability_coverage.py
python -B -X utf8 scripts/verify_gui_test_coverage.py
python -B -X utf8 scripts/verify_qt_migration.py --output "$env:TEMP/dutpilot-rounds-qt"
```

**现场待核对。** 本机可读最近项目中未找到在跑的开关机任务。现场选一个已经在跑的循环开关机项目，记录 GUI 显示的参与 DUT、当前轮和更新时间。在聊天授权中只选该 DUT，从输入框询问当前轮和前三轮，按批次与任务事件号打开对应通道历史。核对重试后的最终状态，以及明确缺失的阶段。有匹配串口归档时核对 RX 时标。工程任务保持原状。MiniMax 待有可用配置时用同一脚本重放。[MiniMax 连接检查](minimax.json)

## 分阶段撤回

从本次起点 `b5f8615e` 核对工作区差异，按上表文件使用 `git restore -p --source=b5f8615e -- <文件>` 选择本次修改。先撤 Qt 接线及相应 UI 用例，再撤根会话的动作与方法分支，然后撤只读能力注册及可选的诊断、串口观察。撤掉导入和注册后再移除本轮新增模块、测试和清单条目；报告与人工对照截图可独立保留。新增会话字段及技能版本使用现有 SQLite JSON，旧代码可以忽略。撤回代码无需迁移数据库、删除技能历史或处理现场任务目录。
