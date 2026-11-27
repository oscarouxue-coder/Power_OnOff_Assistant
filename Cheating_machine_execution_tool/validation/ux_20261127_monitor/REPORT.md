# 开关机与全业务老化工作台验收记录

2026-11-27。在隔离 Windows 桌面上以两组固定模拟快照重放正式 MainWindow，另用临时项目和 Fake 执行器核验真实入口。改前源码为 `4920ddf40e4bfc94fbfc6288dbe0f1573329b979`。

## Phase 0 对照

已逐张对照设计图 02、03。起点已有最慢 DUT 完成轮次进度、逐台表格、六张老化指标、独立在线观测、矩阵/列表、日志、配置栏以及失败续跑。原界面将独立业务窗口画成连续页签，进度排在四张统计卡后。老化表中最近观测在第十四列，单条采样变化会重建所有行；历史重开时右栏可读到当前草稿。改前正式窗口证据见[开关机](before/power.png)和[老化](before/aging.png)。

## Phase 3 开关机

- 标出独立项目工具。把完成轮次、原进度环、进度条、运行时长、成功、失败与当前异常集中展示，再按原回执显示阶段。存在匹配的原批次通道事件时显示最近回执时间。
- 矩阵与列表共享已选/全部通道范围。相同项目、相同通道在更新期间复用卡片，保留焦点。项目切换时释放原项目控件。逐通道详情和提示显示已验证的独立电源物理输出。
- 右边栏优先采用原任务冻结的配置、版本、任务与批次编号。查看完整配置从本机打开原批次目录，后台再次核对已打开项目、原任务、批次、版本和目录位置。映射缺失或原批次文件不可读时显示缺证状态。历史重开时物理输出可在原批次配置栏查看，通道卡保留当前项目通道含义。
- 复用 ProjectDetail、ChannelMatrix、ChannelTableModel、OverviewMetrics、CircularProgress、PowerMetricDetailDialog、QtWorkspaceAdapter 及原打开目录命令。开关机结果、进度算法、停止及资源释放均走原执行路径。原记录没有时间戳时省略回执时间。截图保留原环形百分比和额外逐 DUT 详情表。[改后开关机](after/power.png) · [Fake 原任务与完整快照入口](frozen-snapshot/snapshot.png)

## Phase 4 全业务老化

- 在监测指标下显示异常 DUT、业务、原始原因、来源、已记录的持续时长及最近观测。定位异常选择当前批次的明确业务行或设备离线行，并滚动至对应表格。过期批次不会自动定位。健康区另列未接入数量，在线表继续使用独立心跳与启动观测。
- 逐台业务表优先呈现 DUT、业务、状态、来源、有效次数、成功率、最近观测、异常时长和最近结果。完整十五列及原有检查/历史操作均可访问。无检查时连续失败及异常时长显示“—”。已有计划时长、业务观察和单独记录/导出入口继续使用现有数据。
- 同一项目、批次、测试类型和对象顺序下只更新变化行及单元格，保留手工列宽、选择和滚动位置。范围或行身份改变会重新绑定；原始观测与历史均保留。CPU、内存和进程采集继续由原系统检测入口显示真实接入状态。图 03 中的额外采集器与趋势无对应数据时不生成样例。[改后老化](after/aging.png)

## Phase 8 原生与性能

相同的 16 台模拟 DUT × 4 项业务，共 64 行。200 帧各更新一个已有观测行，每帧处理 Qt 事件并核对计数和现有选中行。进程 CPU 为这段工作量实际消耗的 CPU 秒，RSS 为相对本次重放起点的差。此表衡量短时单行刷新。

| 指标 | 改前 | 改后 |
| --- | ---: | ---: |
| 200 帧墙钟时间 | 2.645 秒 | 0.147 秒 |
| 进程 CPU 时间 | 2.578 秒 | 0.125 秒 |
| 单帧中位数 | 12.87 ms | 0.61 ms |
| 单帧 P95 | 15.45 ms | 1.09 ms |
| 最长一帧 | 29.90 ms | 6.70 ms |
| 50 / 100 / 150 / 200 帧 RSS 增量 | 76 / 76 / 76 / 76 KiB | 48 / 48 / 48 / 52 KiB |

[基准输入及断言](monitor_probe.py) · [改前测量](before/metrics.json) · [改后测量](after/metrics.json)

原生专项使用 `run_gui_child(framework='qt', native_render=True)` 和 `scripts/run_tests.py`。按 1366×768、1920×1080、2560×1440 及 1024×720 对应的逻辑窗口尺寸，核对两页停止控件在可视区域、无隐藏横向内容、定位、选择、配置折叠和项目上下文。三档为同一台 Windows 主机的 Qt 进程缩放。现场实屏、真实 Windows DPI 切换、DUT、电源及七天挂测均待现场验证。

| 专项 | 实测 |
| --- | --- |
| Qt 100% | 10 项通过，包括基准、尺寸、身份与详情窗口。[测试回执](after/tests.txt) · [尺寸](after/geometry.json) |
| Qt 125%、150% | 各 6 项通过。[125%](scale125/tests.txt) · [150%](scale150/tests.txt) |
| 正式控制入口，100% | 7 项通过，包括并行项目、项目级停止、等待原任务结束、续跑、矩阵/列表及跨项目编辑期间刷新。[测试回执](controls/tests.txt) |
| 正式 Fake 任务快照入口 | 1 项通过。从按钮到后台重验全程执行，Fake Explorer 核对准确原批次目录，任务继续运行。[测试回执](frozen-snapshot/tests.txt) |
| 业务专项 | `python scripts/run_tests.py test_qt_workspace_adapter test_power_run_overview test_power_channel_mapping -v` 通过 99 项。历史重开校验故意使用不同草稿和原版电源映射，错误批次不会打开目录。[测试回执](final-model.txt) |

复跑时使用锁定的 Qt Python 从源码根执行 `validation/ux_20261127_monitor/replay.py <新验证目录> monitor_probe.MonitorReplay monitor_probe.MonitorChecks`；其余专项名称见各目录的 tests.txt。

## 文件与交付

源码涉及 `src/ui/qt/project_detail.py`、`test_type_panel.py`、`workspace_controller.py` 的快照目录绑定，`src/models/workbench_presentation.py` 的展示字段，`src/services/power_run_overview.py` 的原回执时间投影及 `src/services/qt_workspace_adapter.py` 的冻结配置读取。回归在 `tests/test_qt_workspace_adapter.py`，重放脚本和原生证据在本目录。改动集中在读模型、显示和本机查看路径。后续阶段依赖全局异常入口连接只读定位并完成统一门禁。

本目录五张 PNG 均已在报告引用并保留，待清理过程 PNG 为零。与共享主题合并后的完整基线、三档全套原生验证及整体压力结果以总报告为准。
