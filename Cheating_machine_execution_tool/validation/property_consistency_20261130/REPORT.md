# DUTPilot 设备属性一致性检测实施与验收

## P0 · 开发前基线

基准为 `feature/pyside6-migration` 的工作区，HEAD `027f8ff8`。开工时已有 Qt 执行、老化、平台配置等未提交差异。环境为 Windows、CPython 3.9.10 x64、PySide6 6.8.3，使用仓库的 Qt 开发解释器和窗口隔离运行器。业务口径来自 [任务书](../../../docs/DUTPilot_Property_Consistency_Implementation_Plan.md)及[两份指导书的审计](../../../docs/GUI_UPGRADE_EXECUTION_PLAN.md#业务依据与流程)。

| 能力 | 实际复用点 | 本次最小增量 |
| --- | --- | --- |
| GUI | `ConfigurationDialog.set_draft/capture`、`WorkspaceController` | 追加属性标签，沿用本机提交和草稿恢复，读取独立历史 |
| 项目配置 | `QtConfigurationService.save`、`ProjectStore._copy_config/snapshot` | 同一保存事务纳入可选 JSON，保留配置版本及未知字段 |
| DUT 身份 | `read_project_profile`、`active_project_duts`、`ChannelConfigStore` | 对照已启用通道、稳定 DUT ID、实物标识及连接指纹 |
| 设备查询 | `UbusHttpClient`、现有 DeviceInfo、Ethernet Link/IP Interface、Wi-Fi 映射查询 | 固定只读字段、已保存的网页凭据、绝对截止时间及响应上限 |
| 资源和权限 | `CapabilityJobs`、`ResourceLeaseService`、`WorkspaceResources` | 使用原任务已有适配器租约，核对实时网卡归属，属性队列有界 |
| 开关机 | `PipelineOrchestrator._run_legacy_power_test`、`_legacy_start_all_worker`、原 Telnet/SSH 执行器 | 在原有业务结束的上电等待内提交观察，或复用原命令当轮结果 |
| 持续老化 | `QtServiceAging`、`ServiceAging.run` | 原循环投递属性观察，单调时钟合并错过的周期 |
| 记录和通知 | 原主执行日志、`QtFeishuNotifications` 的有界发送队列 | 属性事件单独展示，告警和恢复按事件 ID 去重 |
| 持久化和恢复 | 原任务快照及项目历史目录、原续跑会话 | 事务冻结基准和结果，按项目、运行、DUT、检测项、周期去重 |
| 测试 | `scripts/run_tests.py`、`run_gui_child`、`verify_qt_migration.py` | 属性专项、两类挂测前后对照、Windows 三档截图和资源采样 |

开发前以 `scripts/run_tests.py` 执行 `test_legacy_power_test_service test_power_test_resume test_service_aging test_service_aging_feed test_test_item_config_store test_qt_execution_adapter test_ui_lifecycle_runtime`，184 项通过，退出码 0。用 `run_gui_child(framework='qt', native_render=True)` 在 100% 私有桌面运行原配置保存回显、取消重载、切项目保存、后台保存关闭、并行项目停止，5 项通过，退出码 0，共 38 个受管窗口，隔离违规 0。原 Tk 界面、线程生命周期回归和退出守卫继续保留。

## P1–P3 · 实现与行为对照

- `property_consistency.json` 版本 1 随项目保存和运行快照管理。缺失时关闭，正常保存旧项目无需生成默认空文件。损坏或未知版本显示原因并保留原文件。运行数据在项目 `history/property_consistency.sqlite3`，由一个 SQLite 事务保存基准、观察和异常变更。
- 首次有效值只计建立基准，逐 DUT 手动值及明确选择的静态参考可立即比较。继续原批次读取原基准。主动复用历史时，匹配同项目、同 DUT、同检测项、设备连接及相关配置指纹。MAC/SN 保存可比较的摘要和遮蔽值，导出和通知只用脱敏值。
- 模板支持 LAN/WAN MAC、整机 SN、软件/硬件版本、2.4G/5G BSSID 和选定 WAN VLAN/模式。产品缺字段时显示未知。Wi-Fi 只用射频到 SSID 的现有映射读取 BSSID，WAN 读取接口与必要 VLAN 叶字段。业务原命令输出只复用精确匹配且已经验证的 `cat /etc/config/deviceinfo` 软件版本。
- Telnet/SSH Fake 前后对照逐一核对电源帧、等待、原事件与判定。观察窗口结束取消请求，迟到的输出不会产生通过或覆盖后续轮次。持续老化在相同的三轮 ICMP 成功、失败、成功轨迹下，启用前后业务事件、统计、心跳、90 秒时长与终态一致。停用后新批次没有属性观察，旧历史仍可读。[前后及停用对照](lifecycle-parity.json)
- 每批观察一个工作线程、一个在途采集批次、最多 32 个排队条目。电源窗口设安全余量，查询按绝对时间预算关闭自有连接。关闭预算内优先落盘终态，超出预算的条目在主日志说明数量。属性结果、异常、告警和 CSV 都独立于原有报告列、原任务心跳和业务判定。

## P4 · 自动化结果与证据

- [专项回归日志](regression-focused.txt)记录 341 项通过、退出码 0，包含命令和隔离回执。局部编译通过 32 个文件，编译清单覆盖 435 个源码文件，GUI 隔离预检与能力覆盖通过。[静态核对](verification.txt) 仓库八类完整基线是提交门禁，本轮未发起 Git 提交。
- 三档 Windows 私有桌面专项各 6 项通过，总计 18 项，退出码均为 0，窗口隔离违规均为 0。[专项回执](native-focused/results.json)
- 启用并保存回显、两条合成属性记录及项目切换均用 Qt 真实控件验证。截图数据来自 Fake。100% [配置](native-focused/scale-1/property-settings.png)和[异常](native-focused/scale-1/property-history.png) · 125% [配置](native-focused/scale-1.25/property-settings.png)和[异常](native-focused/scale-1.25/property-history.png) · 150% [配置](native-focused/scale-1.5/property-settings.png)和[异常](native-focused/scale-1.5/property-history.png)
- 完整 Qt 迁移专项每档执行 178 项、174 项通过、4 项失败，整项退出码 1。两项 AI 失败在干净 HEAD 复现，两项启动失败在干净 HEAD 仅覆盖开工前已有的启动与便携更新源码后复现。后者的 Mock 在测试中误进入便携更新分支并查找源码无须具备的版本文件。三档均无窗口隔离违规。[完整专项](native-full/results.json) · [对照回执](native-head-diagnostic.txt)
- [隔离回退验证](rollback.txt)用旧源码打开并重新保存项目副本，再用新版确认属性侧文件、原基准和历史仍可读取。一小时 Windows 模拟采样于 2026-12-01 00:20 完成，退出码 0。

### 改动文件

以下路径以主源码目录为基准。

- 模型及属性服务：`src/models/property_consistency.py`、`src/models/qt_configuration.py`、`src/services/property_consistency_config.py`、`src/services/property_consistency_history.py`、`src/services/property_consistency_query.py`、`src/services/property_consistency_run.py`。
- 任务及资源接入：`src/services/capability_device_services.py`、`src/services/pipeline_orchestrator.py`、`src/services/legacy_power_test_service.py`、`src/services/service_aging.py`、`src/services/qt_service_aging.py`、`src/services/feishu_notifications.py`、`src/core/ubus_http_client.py`、`src/core/dut_wifi_config.py`。
- 原开关机接口：`Auto_power_on_off_tool/test_case/powe_on_off_telnet.py`、`Auto_power_on_off_tool/test_case/power_on_off_ssh.py`、`Auto_power_on_off_tool/clients/telnet_client.py`、`Auto_power_on_off_tool/clients/ssh.py`。
- Qt 配置及历史：`src/ui/qt/property_consistency_page.py`、`src/ui/qt/configuration_dialog.py`、`src/ui/qt/workspace_controller.py`、`src/ui/qt/visual_preview_data.py`、`src/services/qt_configuration_service.py`、`src/services/qt_execution_adapter.py`、`src/services/qt_workspace_adapter.py`。
- 测试及门禁清单：`tests/test_property_consistency.py`、`tests/test_legacy_power_initialization.py`、`tests/test_service_aging.py`、`tests/qt_workbench_probe.py`、`scripts/verify_baseline.py`、`scripts/verify_qt_migration.py`、`scripts/verify_capability_coverage.py`、`scripts/capability_gui_actions.json`。
- 文档及证据：本目录、`line_check_assistant_README.md` 及仓库根目录的 `CAPABILITY_COVERAGE.md`、`DEVELOPMENT_LOG.md`、`PROJECT_STATUS.md`、`ACCEPTANCE_BASELINE.md`。三档成功专项中 24 张未引用过程图已移入回收站，保留 6 张属性验收截图。

### 任务书验证矩阵

| 项目 | 自动化证据 |
| --- | --- |
| T01、T02 | 旧配置默认关闭且不创建检测记录，16 通道原请求、原开关机和老化轨迹保持 |
| T03 | 保存、取消、非法项提示、回显、项目切换与三档原生布局 |
| T04–T06 | 不同 DUT 的独立 MAC、首次冻结、手动和可信参考、格式归一及字段缺失 |
| T07、T08 | 变化、未知区间和确认恢复、忙、未支持字段、超时和被截断传输 |
| T09 | 两种原开关机模式的帧和结果对照、跨轮拒收、末轮复用及重试去重 |
| T10 | Fake 业务连续监测、周期跳变合并、心跳和时长保持 |
| T11、T12 | 工作线程与连接取消回收、冻结基准重新读取、写入异常时事务回滚 |
| T13、T14 | 切换快照、身份不匹配的历史基准、两项目和多 DUT 并行隔离 |
| T15、T16 | 脱敏日志和导出、事件 ID、未知区间和恢复去重 |
| T17 | 缺少版本字段或不兼容配置的诊断、未知扩展字段保留、损坏处理 |
| T18 | Windows 上 120 秒及一小时连续模拟通过，长期真实 DUT 资源待现场验证 |
| T19 | 安全停止后停用、旧基准保留、旧源码副本读存与回退 |
| T20 | 两类挂测相关回归及三档原生专项，完整 Qt 迁移专项的既有失败单列 |

### 资源与停用

120.078 秒 Windows 模拟包含 600 个电源窗口、1,880 次 Fake 读取、短故障与恢复，查询旁路使用本机套接字对和截止时间线程。每个项目同时在途上限 1，队列峰值 1。停用回收耗时约 78 ms，采集线程和队列全部退出。句柄从热身后 181 到回收后 182，线程从 5 到 4，试验期间私有内存跨度约 1.7 MiB。模拟业务定时唤醒延迟 P95 为关闭 13 ms、启用 12 ms，属于本轮 Fake 数据。[120 秒原始采样](resources-2min.json)

一小时模拟实测 3,600.078 秒和 360 个资源采样点，包含 18,000 个电源窗口和 56,155 次 Fake 读取。每个项目在途数峰值和队列深度峰值均为 1。运行中句柄在 195–205、线程在 4–9 之间，停止后所有属性工作线程和队列在约 78 ms 内回收。进程句柄从热身后 181 回落至 180，线程从 5 回落至 2。采样期间私有内存跨度约 4.63 MiB，结束后比热身基准多约 3.45 MiB，包含模拟采样保留的数据。平均 CPU 2.96%，模拟业务定时唤醒 P95 为关闭 13.00 ms、启用 13.01 ms。[一小时原始采样](resources-1h.json)

使用项目 Qt 开发解释器，在主源码目录运行资源验证：

```powershell
python -B validation/property_consistency_20261130/soak.py --seconds 3600 --sample-every 10 --output validation/property_consistency_20261130/resources-1h.json
```

当前任务走原「停止」流程，待原任务和工作线程释放后关闭功能并保存。重新发起新任务时核对主日志无附加属性查询，旧批次在属性历史中仍可查看。回退代码前备份整个项目目录，特别是配置草稿、项目修订、运行快照和属性历史。保留工作区其它改动，使用项目副本验证旧版读取行为。

### 待现场验证

真实 DUT 的字段支持、既有网页账号的只读权限、实际设备查询延迟、物理上电窗口、飞书群回执、目标 Windows 人工目视和真实长时资源均待现场。开关机按指导书每台完成 500 轮，持续老化按 7 天业务口径验收，并分开记录 48 小时语音、LAN 核对及任务关闭资源回收。现场结论由负责人提供后登记。[操作说明](../../line_check_assistant_README.md#属性一致性检测)
