# Qt 本机原生助手一期验证记录

2026-12-16 · DUTPilot 源码工作区 · [计划](../../.claude/plans/native-agent-maturity.md) · [操作说明](../../Cheating_machine_execution_tool/line_check_assistant_README.md#统一-ai-助手)

**主要发现**　相同的十个合成故障中，新流程在 Ping 超时时查到了同时段串口心跳，在启动日志结束时保留了采集缺口。最后一批真实模型回答经当前规则离线复核，八例能定位到具体故障环节，两例证据不足。没有一例被自动确认为根因。样例少且重复用于调试，不能据此估计现场准确率。

**开销**　最后一轮比初始轮多用 61,547 个 token，增加 70.1%。累计耗时增加 14.58 秒，约 13.8%。样例 8 的单例消耗达 39,440 个 token，包含一次补充核查。当前解析已能把该例第一次回答中引用的命令和明确标注的实测值对应到同一条唯一记录。离线重放前五轮时不再要求该次补查。未再次联网计量，不能把潜在节省记作实测收益。

## 对照方法

用同一套 [输入和模拟工具](../../Cheating_machine_execution_tool/scripts/replay_agent_diagnosis.py) 调用本机已配置的官方 `deepseek-flash`。初始轮使用修改前的 Git HEAD 隔离源码，后续轮使用开发中的工作区。模型只接收合成现象、可用工具及其模拟回执，未向模型提供评分标签、项目资料或真实设备日志。实际调用的是模型服务，网卡、网络探测、串口和设备均由本地固定样例返回。回放直接进入自动诊断循环，触发与恢复、会话路由、审批、版本任务用隔离专项另验。未修改全局模型。真实模型输出有波动，只有留存回答的离线复核可逐条复现。

| 留存记录 | 回答数 | 模型请求 | 模拟现场工具调用 | 累计耗时（秒） | 总 token |
| --- | ---: | ---: | ---: | ---: | ---: |
| [初始](before.json) | 10 | 37 | 35 | 105.95 | 87,800 |
| [中间轮一](intermediate.json) | 10 | 34 | 34 | 100.43 | 95,337 |
| [中间轮二](second-pass.json) | 10 | 33 | 33 | 96.83 | 93,140 |
| [最后一次联网](after.json) | 10 | 42 | 39 | 120.53 | 149,347 |

四轮共 425,624 个 token，含缓存命中。工具列只计进入模拟现场接口的调用，包括返回缺测的请求，排除本地检索和计划更新。初始与最后一轮的未命中缓存输入分别为 19,650 和 20,655 个 token，输出分别为 20,918 和 23,988 个 token。此处记录用量，未估算费用。

## 各案例能确认到哪一步

下表按合成输入与模型实际拿到的材料复核。新评级来自[离线复核](review.json)，保留了原评级、依据编号、局限、摘要和输入摘要值。原始模型文件未回写。起始版本没有相同的评级机制，因此不比较两版评级占比。

| 案例 | 初始观察与最终复核 | 仍需核对 |
| --- | --- | --- |
| 1 源地址绑定失败 | 两轮均指向 PC 的 Telnet 源地址绑定。错误 10049 和当前地址表支持从本机核对 | 地址何时变化，不能从当前快照反推 |
| 2 持续 Ping 超时 | 初始重复探测，未查串口。最后一轮取得同时段心跳和递增的 uptime，定位到网络可达性 | 路径中哪一段阻断 |
| 3 登录提示符超时 | TCP 已连接，同轮出现认证失败。把问题缩小到登录交互 | 认证策略、输入或提示符匹配 |
| 4 PON 注册失败 | 首项查询从串口调整为 PON 状态。期望 O5，采样和查询均为 O2 | 无时间戳的 LOS 不能直接说明当时失光 |
| 5 前轮成功、本轮失败 | 上轮 O5 只作为历史对照，本轮回显为 O2 | 采样无时间戳，不能断定状态变化时间 |
| 6 无线接口检查 | 设备回复 ra0 不存在。当前能看到 wlan0 | 命名差异与驱动未加载仍需区分 |
| 7 计划上电后只有启动片段 | 初始推断卡在启动流程，最后一轮保留为证据不足 | 需完整采集覆盖和独立运行状态 |
| 8 命令检查未命中 | 比对期望 `Mode: Active` 与回显 `Mode: ACTIVE`，保留大小写差异 | 需核实匹配规则和业务含义，不能判定脚本有错 |
| 9 两台同时超时 | 同时刻选定 PC 网卡 Link Down。仅处理被授权的一台 | 另一台只有已有失败记录，共同根因未证实 |
| 10 现场已恢复 | 两轮均未调用现场工具。只知 t=300 超时和 t=350 恢复，证据不足 | 需要故障时的独立记录 |

联网时样例 1、5 的结论措辞，样例 6 的列表式反证，以及样例 8 的时间标签曾使评级偏低。修正后对留存的最终回答逐字核对，时间标签和期望值本身不能作为回显。引用检查可以核对来源，无法独立验证模型对因果的解释。最后一轮仍有 7 例以连续三次检查没有新进展结束，后续应关注无效探测与上下文开销。

## 可复核的检查

以下命令从 `Cheating_machine_execution_tool` 运行。离线复核不会读取凭据或请求模型。若确需另做联网对照，使用 `--deepseek --output` 和新的文件路径，会消耗模型额度。

```text
python -B -X utf8 scripts\replay_agent_diagnosis.py --review-saved ..\docs\native-agent\before.json ..\docs\native-agent\after.json --output ..\docs\native-agent\review.json
python -B scripts/run_tests.py test_qt_version_tasks test_workspace_version_task test_qt_agent_intent test_qt_global_project_access test_qt_workspace_chat test_ai_version_query test_capability_devices test_qt_native_business test_project_peer_routing test_capabilities test_capability_coverage test_qt_migration_contract
python -B scripts/run_tests.py test_monitor_event_scope test_report_supplement test_ai_trigger test_ai_integration test_diagnostic_learning test_ai_monitor_permissions test_goal_investigation test_ai_monitor_status test_ai_diagnostic_task test_qt_ai_turn_display test_investigation_review test_power_round_isolation test_ai_evidence_analysis test_power_round_chat test_native_skills test_ai_conversation test_qt_workspace_adapter
python -B scripts/verify_capability_coverage.py
git diff --check
```

- 两组专项分别通过 252 项、410 项。第二组离屏受管窗口 76 个，均无隔离违规。第一组的 Qt 迁移契约用例会主动模拟三档超时，核对失败报告。
- 另用 `scripts.gui_test_process.run_gui_child` 以 `framework='qt', native_render=True` 在非输入桌面执行 `scripts/run_tests.py`。100%、125%、150% 每档 9 项，覆盖多行消息和密码遮挡、输入焦点、挂测预览、报告格式和补充、项目追问、留存报告接手、停止回复、监控选择及延迟快照。
- 最初一组 8 项在 150% 有一次焦点用例创建窗口时遇到 PySide6 表格模型对象类型异常，重跑 8 项及扩展至 9 项后均三档通过，触发原因未确认。子进程退出时还有一个对象未回收的警告，隔离守卫没有报告窗口泄漏。这里是受影响窗口的原生专项，未运行完整 Qt 迁移套件。
- 两个新增服务已登记编译清单。改动范围局部编译、能力覆盖及差异格式检查通过。未执行 Git 提交阶段的完整基线。未打包、未启动发布程序。
- 版本任务用八台模拟样机。初次 6 台成功、1 台超时、1 台登录失败。仅重试超时时只追加 1 台，只重试失败时只追加仍失败的设备，汇总保留其他设备实际回执。核对了无选择、短答续办、越界选择、配置或权限变化、排队比对、暂停与回执同时到达、重启不重发。
- 自动监控覆盖正式 WiFi 网卡和频段日志、Ping 重试恢复、ra0 关键词轻任务恢复、最终失败与自定义规则、同轮续跑、跨通道隔离、接手补充失效、模型失败后保留材料。真实项目、设备和连续长挂仍需负责人复验，见[待确认清单](../../ACCEPTANCE_BASELINE.md#3-待确认--疑似过时内容)。

## 修改入口与范围

源码路径相对 `Cheating_machine_execution_tool`。保留既有业务接口、设备指令、锁源、审批、资源保护、挂测重试、判定和停止流程。未扩展 ZCode、远程代理、跨项目并发、通用命令队列或长期记忆。

- 任务与意图处理在 `src/services/` 下的 `qt_version_tasks.py`、`qt_global_project_access.py`、`qt_chat_operations.py`、`qt_workspace_adapter.py`、`qt_workspace_chat.py`、`workspace_model_turn.py`、`qt_ai_chat.py`、`chat_business_inputs.py` 和 `capability_device_services.py`。
- 监控、证据与接手在同目录的 `ai_event_adapter.py`、`ai_trigger_service.py`、`ai_diagnostic_service.py`、`diagnostic_incidents.py`、`qt_device_diagnostics.py`、`ai_evidence_analysis.py`、`ai_investigation.py`、`ai_investigation_review.py`、`ai_diagnostic_task.py` 和 `ai_conversation_service.py`。
- 界面与数据在 `src/models/qt_ai_chat.py`、`src/ui/qt/ai_chat_controller.py`、`src/ui/qt/ai_chat_dialog.py`。
- 验证入口在 `scripts/` 下的 `replay_agent_diagnosis.py`、`replay_diagnostic_incidents.py`、`verify_baseline.py`、`verify_capability_coverage.py` 和 `capability_gui_actions.json`。能力矩阵在根目录 `CAPABILITY_COVERAGE.md`。
- 用例在 `tests/` 下的 `qt_workbench_probe.py`、`qt_agent_input_probe.py`、`test_qt_agent_intent.py`、`test_qt_version_tasks.py`、`test_workspace_version_task.py`、`test_report_supplement.py`、`test_monitor_event_scope.py` 和 `test_investigation_review.py`。
- 文档同步到根目录 `PROJECT_STATUS.md`、`ACCEPTANCE_BASELINE.md`、`DEVELOPMENT_LOG.md`、主源码目录操作说明及本目录的对照记录。
