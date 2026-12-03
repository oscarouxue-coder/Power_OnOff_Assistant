# DUTPilot 功能窗口视觉统一

2026-12-02。比对[确认稿](../global_window_style_preview_20261202/01-comparison.png)与[源码实窗对照](screens/01-comparison.png)。样机升级的功能标题按随后反馈压缩为 40 个逻辑像素，保留标题字号和操作按钮的自然高度。[紧凑标题前后对照](screens/05-title-spacing.png)

## 正式窗口与入口

| 入口 | 实施与检查 |
| --- | --- |
| 工作台总览、项目详情 | 深青色主导航作为参照。项目详情内嵌页使用宿主标题；通道快照独立窗口使用设备标题。 |
| 工作台及项目 AI 助手 | 共享助手外窗继续管理标题栏、任务栏和置顶。内部标题展示当前功能和实际范围，适配长项目名、窄窗和详情切换。[AI 实窗](screens/02-ai.png) |
| AI 会话管理、诊断报告、已确认案例、诊断授权与监控、当前会话留存证据、进度及会话详情 | 独立窗口使用共用标题，保留既有来源、审批提示、会话选择和报告操作。 |
| 串口日志、串口诊断快照、业务只读串口观察 | 手动终端的打开全部、停止全部和目录选择位于功能标题右侧。日志区使用等宽字体；无反馈时收起空行，收到反馈时恢复。观察窗沿用各自任务的记录。[串口实窗](screens/03-serial.png) |
| 样机升级 | 白色固件设置及目标区，逐台结果独立显示，底部操作栏沿用同一组按钮。100% 缩放下实际测得功能标题高 40 像素。[升级实窗](screens/04-upgrade.png) |
| 写样机参数、参数表生成器、ONU 注册/查询/配置、AI 模型连接 | 共用功能标题，滚动表单使用白色内容区。ONU 的嵌入配置页沿用注册窗标题，保留确认执行页。实窗见[写参数](alignment/1/parameters-wide.png)、[ONU 配置](alignment/1/onu-business-targets.png)和[模型连接](alignment/1/ai-model-settings.png)。 |
| DUT 配置、测试项配置、通道配置、属性检测项编辑 | 独立窗口使用共用标题，内嵌编辑器沿用宿主。DUT 配置沿用原有分区和状态区尺寸。通道宽表按控件最小宽度对齐表头；窄窗沿用逐行标签。 |
| 单次上下电、全流程执行、AI 开关机挂测准备 | 独立标题区，电源表单及流程选择置于白色面板。原操作入口、确认和停止流程沿用。 |
| 项目向导、设备管理、导入接入配置、平台及测试电脑配置、远程可访问项目、受控扩展、软件更新 | 使用共用功能标题。向导显示当前步骤标题，设备管理在标题右侧使用原刷新操作；配置及选择窗口保留原输入和列表。 |
| 任务历史、批次结果文件、留存报告、归档日志、通道重试/失败、开关机指标详情、老化检查历史、系统检测预览、记录业务检查 | 使用共用功能标题，表格、编辑器、结果和分页沿用各自的数据与动作。 |
| 原生文件和输入对话框、业务确认与批准、受控模板审阅、飞书 SDK 安装进度 | 沿用现有紧凑对话框，保留风险提示、默认操作和取消。 |
| 设计展示入口、旧 Tk、独立串口升级及 ZTE ONU 工具 | 设计入口使用模拟数据，其他工具保持各自入口。既有高频窗口预览复用正式升级布局。 |

## 实施文件

以下源码位于 `src/ui/qt/`。界面标题和布局没有新增业务接口。

- 公共组件与主题：`showcase_components.py`、`theme.py`。
- AI：`workspace_ai_window.py`、`ai_chat_dialog.py`、`ai_session_manager_dialog.py`、`ai_report_dialog.py`、`ai_case_dialog.py`、`ai_monitor_dialog.py`、`model_settings_dialog.py`。
- 串口与项目执行：`serial_terminal_dialog.py`、`serial_observation_dialog.py`、`firmware_upgrade_dialog.py`、`parameter_writer_dialog.py`、`onu_query_dialog.py`、`onu_provision_page.py`、`single_power_dialog.py`、`pipeline_dialog.py`、`power_setup_dialog.py`、`module_visual_preview.py`。
- 项目与配置：`project_detail.py`、`project_wizard.py`、`configuration_dialog.py`、`channel_configuration_dialog.py`、`dut_configuration_dialog.py`、`property_consistency_page.py`、`test_type_panel.py`、`device_inventory_dialog.py`、`imported_connection_dialog.py`、`platform_configuration_dialog.py`、`peer_configuration_dialog.py`、`remote_project_scope.py`、`controlled_extensions_dialog.py`、`app_update_dialog.py`。
- 历史与监测：`log_history_dialog.py`、`archived_logs_dialog.py`、`channel_history_dialog.py`、`power_metric_detail.py`、`service_aging_history_dialog.py`、`aging_inspection_preview.py`。
- 验证：`tests/qt_workbench_probe.py`、`tests/qt_module_visual_preview_probe.py`、`scripts/verify_qt_migration.py`、`scripts/capability_gui_actions.json`。迁移专项补登记套件已实际执行的授权对端比较用例；监控回归夹具使用真实控制器初始化和模拟工作区。
- 文档：根目录的 GUI 规范、开发记录、项目状态及主源码目录的操作员说明。

## 验证边界

实窗截图使用 Windows 私有桌面、正式 Qt 窗口组件和模拟数据。1040 × 660 的串口终端按日志视口高度和字体行距估算可容纳 26 行；同数据的原版记录为 23 行。六张对照及细节图保留供人工比对。实体桌面和样机结论沿用原验收记录。

## 标题与布局专项

- 样机升级全包表单在 [100%](alignment/1/firmware-full.png)、[125%](alignment/1.25/firmware-full.png)、[150%](alignment/1.5/firmware-full.png) 显示时沿用相同逻辑尺寸。
- 紧凑标题、业务入口及旧评审工具的 Windows 私有桌面专项在 [100%](compact/1.txt)、[125%](compact/1.25.txt)、[150%](compact/1.5.txt) 各通过 6 项。覆盖 310、390、900 像素宽窗的按钮完整性、折行恢复、长项目名提示，以及实际升级与串口功能窗口。
- GUI 动作清单为 911 项，已核对按钮和信号表达式与改前一致，刷新了受影响的源码指纹和标题显示回调指纹。能力覆盖专项 3 项通过。

## 写样机参数与样机升级的标题对齐

100% 源码版中，写参数外层布局原有 11 像素上边距，使字形上方留白为 22 像素、下方为 11 像素。共用标题现在负责窗口顶部的留白，同一项目的两窗标题与分隔线在三档缩放下对齐。[两窗改前、改后对照](screens/06-module-title-alignment.png)

| 显示缩放 | 写样机参数字形上/下间距 | 样机升级字形上/下间距 | 分隔线距内容区顶部 |
| --- | --- | --- | --- |
| 100% | 11 / 11 px | 11 / 11 px | 39 px |
| 125% | 14 / 13 px | 14 / 13 px | 49 px |
| 150% | 18 / 15 px | 18 / 15 px | 59 px |

以上数字取自原生截图中的深色字形像素。标题组件上下布局边距均为 3 个逻辑像素。最终间距专项在 [100%](alignment/1/tests.txt)、[125%](alignment/1.25/tests.txt)、[150%](alignment/1.5/tests.txt) 各通过 10 项，包含 7 个代表窗口的起点、标题文字中心、带图钉标题栏的串口例外，以及升级、串口、写参、ONU、模型与通道配置的真实入口回归。

## 阶段回归与交接

功能窗口统一与紧凑标题阶段的 [Qt 迁移专项](final/results.json) 在 100%、125%、150% 各通过 192 项，三档共 576 次，指定用例无缺失，隔离违规为 0。随后针对外层重复上边距的最终源码执行了上节三档专项，每档 10 项。使用锁定 Qt 环境编译本次涉及的 42 个 Python 文件。完整 Git 基线只在提交阶段执行。本轮按源码修改交付。

阶段完成后核对 Git 与报告引用，将 725 张过程 PNG 移入回收站。保留 6 张实施对照图、6 张正式入口及缩放证据图和各档验证记录。
