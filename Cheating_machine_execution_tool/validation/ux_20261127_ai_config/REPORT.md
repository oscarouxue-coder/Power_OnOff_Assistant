# AI 助手与通道配置阶段报告

## 改造前

核对分支 `feature/pyside6-migration` 的 `4920ddf40e4bfc94fbfc6288dbe0f1573329b979`，对照已确认的 04、05 设计稿。AI 窗口原先把项目会话和对话分作两栏，最近回执只显示一行。通道窗口在宽窗中每行重复五个字段标题，原保存确认通过消息框展示服务生成的文字预览。

基准来自 Windows 原生 Qt 私有桌面。使用内存中的模拟项目、会话、请求和 16 个通道槽位，对照截图保留了相同尺寸和内容。报告中的项目及地址均为隔离夹具。[AI 宽窗](before/ai-wide.png) · [AI 窄窗](before/ai-compact.png) · [配置宽窗](before/configuration-wide.png) · [配置窄窗](before/configuration-compact.png) · [守卫记录](before/native.txt)

## Phase 5 · AI 助手

- 宽窗左侧保留项目会话，中间保留消息、增量 Markdown 渲染、输入框及停止入口，右侧展示目标上下文、请求类型、状态、编号、详情及会话来源批次和报告。窄窗默认保留正文，通过“任务详情”和“返回对话”切换同一组数据。正式键盘输入、消息分页、选区与滚动行为沿用原控件。
- 原模型请求和只读证据请求各有独立回执。当前项目、会话和冻结目标决定显示的 DUT、通道、任务或批次。本地查询先核对映射，目标尚未核实时显示原失败原因。保存的会话批次和报告读取现有身份字段。
- 工具列表仅接收原执行器 `DiagnosticTask.record` 已留存的检查，最多 12 项。每行含工具名、回执状态、证据编号。“已回执”仅表示执行器留下结果，失败或受阻按原标记呈现。模型拟定的步骤、观察笔记和结束原因仍可通过“会话操作 → 查看本会话排查进展”查看。“查看留存证据”打开原材料。
- 有真实审批对象时，消息区出现返回原确认窗口的入口。窗口继续使用原目标、实际参数、原因、请求 ID 和指纹，拒绝、批准均提交原回调。停止当前回复继续使用原模型请求或本地证据取消路径。
- 正式界面使用 Qt 原生标题栏、已有对话气泡和增量文本组件。设计稿中的百分比、示例步骤和独立任务完成状态仅在原执行器有可信来源时才可呈现。

证据见 [三栏对话](after/ai-wide.png)、[真实回执模型的原生夹具](after/ai-receipts.png)、[窄窗正文](after/ai-compact.png)、[125%](scale125/ai-receipts.png)、[150%](scale150/ai-receipts.png)。

## Phase 6 · 配置与确认

- 通道窗口宽窗共用列头，窄窗为每项输入恢复字段标题。16 行仍保留原控件实例、值、全选和清除选择、占用拦截、每行电源 COM 及物理通道联动。服务老化模式继续隐藏电源列。页头反馈实际已选数量，反馈区依次呈现载入、待保存、生成预览、保存或取消回执。
- 服务把已有预检的 before/after 与实际绑定投影为表格和差异。独立确认窗提供逐通道映射、变更前后值及完整原预览。完整原预览保留旧 DUT 分配和逐项 DUT 资料变化，有这些修改时优先展示。确认才提交原服务保存令牌，返回修改保留输入。
- 补齐已复现的关闭缺口。原实现中，尚有修改时 Escape 可直接退出。私有桌面原生探针在 `dialog.isVisible()` 断言失败。2026-11-27 00:59:36（UTC+8）后，Escape 与标题栏关闭使用相同的原放弃确认，忙碌期间继续等待。复验分别覆盖拒绝两种关闭方式及明确同意关闭。[修复后结果](close-after/native.txt)
- 运行快照保持在项目详情，编辑窗展示本项目配置。原有独立测试配置草稿恢复、重新加载及实际保存回执仍由其原编辑器管理。此处复用 Qt 卡片、标题、输入控件、表格和按钮，其他窗口通过主任务公共主题接入。

证据见 [宽窗映射](after/configuration-wide.png)、[窄窗逐项输入](after/configuration-compact.png)、[保存前核对](after/configuration-review.png)、[125%](scale125/configuration-review.png)、[150%](scale150/configuration-review.png)。

## 源码与验证

生产文件包括 `src/models/qt_ai_chat.py`、`src/services/qt_ai_chat.py`、`src/services/qt_channel_configuration.py`、`src/ui/qt/ai_chat_controller.py`、`src/ui/qt/ai_chat_dialog.py`、`src/ui/qt/ai_chat_transcript.py`、`src/ui/qt/channel_configuration_dialog.py` 和 `src/ui/qt/workspace_controller.py` 中的通道确认接线。正式原生回归在 `tests/qt_workbench_probe.py` 与 `tests/qt_project_wizard_probe.py` 上通过实际返回或确认按钮验证映射。原文件、版本、物理通道、旧 DUT 历史及跨项目隔离断言均保留，并核验默认按钮、物理映射、完整预览及 Escape。

| 验证 | 实测结果 |
| --- | --- |
| 原生编辑、跨项目、审批、Markdown、原会话历史、证据拒收、取消与迟到回执 | 21 项通过，私有桌面 95 个窗口，零隔离违规。[结果](regression/native.txt) |
| 会话展示、Markdown 与通道配置服务专项 | 73 项通过。[结果](service-tests.txt) |
| 源码原生截图、窄窗详情返回、不完整回执、异会话回执隔离、长标题、配置宽窄布局 | 100% 的两个独立探针、125% 和 150% 的布局探针通过，Windows 插件与私有桌面身份经运行时核验。[100%](after/native.txt) · [125%](scale125/native.txt) · [150%](scale150/native.txt) |
| 关闭保护和正式通道保存复验 | 两项通过，8 个原生窗口，零隔离违规。[结果](close-after/native.txt) |
| 整合专项补验 | 全量原生专项首次运行发现两个用例仍模拟旧消息框。更新这两个测试中的三次确认交互，保留冻结任务目标及旧 DUT 历史断言。两项复验通过，13 个窗口，零隔离违规。[结果](integrated-confirm/native.txt) |

同一模拟负载在 700 × 520 窗口放入 100 条历史消息，再提交 100 次递增流式片段。每次处理 GUI 事件，最后断言历史及流式正文完整。改造前中位 3.37 ms、P95 4.33 ms、进程 CPU 0.328 s。改造后中位 2.43 ms、P95 3.12 ms、进程 CPU 0.234 s。相同状态标签直接复用上次绘制结果，原流式正文始终实时处理。测量属于本机短负载单次观测。[改造前](before/stream.json) · [改造后](after/stream.json)

重放命令（主源码目录）：

```powershell
python validation/ux_20261127_ai_config/run.py replay
python validation/ux_20261127_ai_config/run.py replay-close close_probe
python scripts/run_tests.py test_ai_chat_presentation test_ai_chat_markdown test_qt_channel_configuration -v
```

三档缩放采用进程 `QT_SCALE_FACTOR`。现场系统 DPI、真实 DUT、程控电源、模型服务和连续七天运行仍需独立现场验收。各档截图共 14 张，全部被本报告用于视觉验收和对照，清理无用途的 PNG 为 0 张。完整业务基线和全量 Qt 迁移专项结果见本轮总报告。
