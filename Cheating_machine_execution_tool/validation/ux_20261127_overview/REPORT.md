# 多项目总览、日志与异常定位

## Phase 0 · 当前源码基准

2026-11-27，分支 `feature/pyside6-migration`，起点 `4920ddf40e4bfc94fbfc6288dbe0f1573329b979`。从正式 `MainWindow` 装配总览，使用离线多项目快照与原生 Windows Qt 私有桌面取证。对照设计稿 `01_DUTPilot_Overview.png`，原窗口已具备六项统计、卡片和列表、系统资源、实时日志及菜单。原来要先打开详情才能找到异常原因，各项目每次刷新都会重建导航树。Demo 中还留有老化执行服务尚未实现的旧提示。[原生改前画面](before/overview.png) · [改前测试](before/tests.txt)

## Phase 2 · 查看项目与异常

总览将“需关注”放在“运行中”旁，项目操作保留在标题行，视图切换与项目筛选相邻。全局关注条可按项目 ID 选择同名项目。开关机快照可提供通道、事件、原因及记录时间；老化快照可提供 DUT、业务、最近观测和本次未关闭异常的首末观测区间。只有累积异常时长时省略本次区间。纯待核实项目使用“查看项目”；没有关注项时收起整条。[原生改后画面](after/overview.png)

卡片和表格共享 `ProjectTableModel`、`ProjectFilter` 与同一快照。开关机沿用执行器上报轮次、进度和事件，老化显示监测时长、计划时长及按 DUT 和业务统计的健康、异常、未知、未接入。系统摘要沿用现有串口和电源串口合计口径，另显示工作区待处理操作数与队列容量。其可扩展详情在独立区域保留，随项目增减始终可以访问。

项目列表原默认优先级依次为运行、关注、其他活动和其余项目。同一优先级内维持原顺序。任务换类或用户按列排序仍会调整位置。相同项目组、顺序和 ID 下，经过时间和业务观测刷新保留导航节点、展开状态、选中对象与滚动位置；模型仅向变化行发出更新通知。新增、关闭、分组变动走原结构刷新路径。Demo 中修正升级批次处理数、排队项无有效进度、老化未采集的项目状态和打开项目提示。

## Phase 7 · 查看证据

定位入口按原项目 ID 打开详情。开关机使用现有只读异常记录明细；老化按当前批次选择原始检测表中的异常 DUT 与业务，设备离线时可定位设备证据。项目切换或开关机换批次时关闭旧异常窗口；老化快照与当前批次不对应时不自动跳到历史观测。后续可从现有通道右键、检查记录或项目历史访问原批次证据及原处置入口。

实时日志标题随全局、项目、批次、通道筛选切换。标题的工具提示包含来源和范围，清空操作提示显示缓冲与归档的关系。过滤、批量显示、上限、导出、归档读取和持久化沿用原有实现。原工作区重开后的指定结果文件、项目隔离分页以及工作区与串口归档导出已用临时目录验证。[通道日志原生画面](after/project-channel-log.png) · [原工作区重开和日志回归](after/tests.txt)

## Phase 8 · 原生窗口与固定负载

在 100%、125%、150% 的 Qt 进程缩放下分别请求 1366×768、1920×1080、2560×1440，并实测窗口大小、最大化、导航及日志折叠、搜索、视图切换、关注定位和卡片横向滚动。150% 下的 1366×768 对应 911×512 逻辑窗口，首屏可选异常和打开项目，卡片后续内容可纵向滚动。私有桌面物理分辨率为 1920×1080。2560×1440 的窗口请求被系统裁限，在 100% 下实际为 1924×1061，真实 2K 显示器和系统 DPI 切换待现场验收。[窄窗画面](scale-1.5/narrow-overview.png) · [100% 几何](after/geometry.json) · [125% 几何](scale-1.25/geometry.json) · [150% 几何](scale-1.5/geometry.json)

使用相同 6 个项目、240 次状态刷新与每批 16 条日志回放。每轮向 Qt 分发事件，测量含布局、日志写入显示缓冲及绘制处理的主线程更新时间。忙循环仅用于比较完成固定工作量的成本。该窗口单进程的 CPU 数值按一个逻辑核心计算。

| 指标 | 改造前 | 改造后 |
| --- | ---: | ---: |
| 刷新中位耗时 | 10.23 ms | 5.39 ms |
| 刷新 P95 | 13.39 ms | 6.74 ms |
| 总墙钟时间 | 2.53 s | 1.35 s |
| 进程 CPU 时间 | 2.45 s | 1.34 s |
| 忙循环平均单核占用 | 96.9% | 99.9% |
| 负载开始到结束 RSS 增量 | 5.16 MiB | 5.05 MiB |
| 导航模型重置次数 | 240 | 0 |
| 预期日志 / 实际缓冲条数 / 实际显示行 | 3848 / 3848 / 3848 | 3848 / 3848 / 3848 |

此负载覆盖短时高频刷新与日志增长阶段，真实七天内存趋势、真实设备和长期现场挂测待独立验收。[改前原始指标](before/metrics.json) · [改后原始指标](after/metrics.json)

## 文件与复验

生产文件为 `src/ui/qt/dashboard.py`、`main_window.py`、`system_health_panel.py`、`log_panel.py` 与 `demo_data.py`。项目详情联动方法 `ProjectDetail.focus_attention()` 随详情阶段交付。使用 `tests/qt_visual_preview_probe.py` 增补 ID、批次复查、恢复和只读定位场景。本目录的 `overview_probe.py` 与 `run.py` 为本批复现脚本。

100% 原生专项通过 27 项，125% 和 150% 各通过 4 项。最终三档分别管理 111、13、13 个原生窗口，窗口守卫均报告 0 违规。中途并行集成时两项 AI 测试因展示对象字段尚未接入而失败，字段接入后在最终 27 项中通过。合并测试进程退出时 Python 报告一个未回收对象，窗口守卫报告未记录窗口泄漏；七天内存趋势仍需现场采样。[100% 测试](after/tests.txt) · [125% 测试](scale-1.25/tests.txt) · [150% 测试](scale-1.5/tests.txt)

从主源码目录执行 `python -X utf8 validation/ux_20261127_overview/run.py after overview_probe qt_workbench_probe.QtWorkbenchTests qt_visual_preview_probe.DashboardPriorityTests qt_workbench_probe.QtProjectWorkspaceTests.test_qt_archived_logs_pages_original_workspace_and_serial_text_with_local_export qt_workbench_probe.QtProjectWorkspaceTests.test_qt_history_result_files_open_selected_snapshot_after_workspace_restart qt_workbench_probe.QtProjectWorkspaceTests.test_qt_reopens_original_task_history_and_pages_with_project_isolation`。执行其他缩放时设置 `QT_SCALE_FACTOR`，选择 `overview_probe.OverviewEvidence.test_overview_layout_sizes_and_panes` 和 `qt_visual_preview_probe.DashboardPriorityTests`。恢复旧源码比较性能时选择 `overview_probe.OverviewEvidence.test_capture_and_replay` 并指定 `before` 目录。

本目录保留报告引用的 4 张截图。无未引用过程 PNG，清理数量为 0。

### Phase 8 补充 · 同一进程反复打开业务窗口

使用正式主窗与控制器、临时工作区和两个合成项目。60 轮内交替选择原项目，打开 AI 助手和通道配置，在两个窗口保持打开时切换到另一项目，核对窗口绑定的原项目 ID，随后关闭两个窗口并回到总览。使用现有 Qt 私有桌面测试入口和假模型传输，资源枚举来自测试夹具。没有提交配置和模型问题。[生命周期回放](lifecycle_probe.py) · [原生隔离证据](lifecycle-final/desktop.json)

60 轮共打开并关闭 120 个业务窗口，回放耗时 33.31 秒。第 1、5、10、20、30、40、50、60 轮检查 Qt 延迟删除队列、原生实例有效性和 Python 弱引用。8 个采样点均只剩 1 个可见主窗，120 个业务窗口的原生实例与 Python 包装对象均已回收。第 10 至 60 轮间有 16 个顶层对象（含隐藏菜单）、419 个 Qt 控件、851 个进程句柄和 18 个原生线程，Python 线程数为 9，采样值均保持一致。RSS 从 286.66 增至 297.93 MiB，增加 11.27 MiB。停止工作区并结束 Qt 作用域后，RSS 为 284.82 MiB，Qt 顶层与控件均为 0，Python 线程为 1。该短时 RSS 增量与已关闭的对话框实例数量无直接对应关系，较长运行中的内存变化仍需核对。[逐段采样](lifecycle-final/lifecycle.json) · [运行结果](lifecycle-final/tests.txt)

初轮脚本曾在主窗下一次更新工具栏可用状态前触发 AI 按钮，等待窗口超时。复验通过与操作员相同的可用按钮触发，保留原 60 轮和原窗口回收断言。[初轮采样](lifecycle/lifecycle.json)

在独立进程再次运行整个 `QtWorkbenchTests` 和一个只读取 GC 状态的用例，20 项通过，复现相同的退出警告。GC 调试记录显示，警告所指的单一对象为 `PySide6.QtCore.Property`。其地址与进程内 `_ProgressView.paintedProgress` 的类属性描述符地址完全相同，该描述符在改造前的 HEAD 已存在。退出前主动回收时 `gc.garbage` 为空。由此定位了该条警告的具体对象，业务窗口回收结论另由 60 轮原生实例和弱引用检查支持。[原警告](gc-diagnostic/tests.txt) · [退出前快照](gc-types/exit-gc.json) · [同进程地址比对](gc-types/shutdown-types.json)

复验使用 `python -X utf8 validation/ux_20261127_overview/run.py lifecycle-final lifecycle_probe.LifecycleEvidence.test_repeat_workspace_dialogs`。复验退出警告时设置 `DUTPILOT_GC_TYPES=1` 并执行 `python -X utf8 validation/ux_20261127_overview/run.py gc-types qt_workbench_probe.QtWorkbenchTests lifecycle_probe.ExitAudit.test_gc_observer`。本次补测只扩展验证脚本和 JSON 记录，没有生成额外截图。
