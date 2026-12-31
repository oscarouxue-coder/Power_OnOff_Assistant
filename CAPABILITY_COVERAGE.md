# Capability Coverage Matrix

本表由 scripts/verify_capability_coverage.py 生成；登记、自动化验证和现场验收分别判断。

业务清单 138 项；已有接口 83 项；部分接入 16 项；待接入 5 项；人工控制面 34 项。
现有诊断/交互接口不代表该组所有管理动作已开放；部分接入见限制列，不将分组数字称为最终覆盖率。

| 功能ID | GUI业务 | 真实入口 | 业务实现 | AI接口 | 状态/限制 | 资源/风险 | 自动化测试入口 |
|---|---|---|---|---|---|---|---|
| channels.refresh | 刷新串口/网卡 | _refresh_resources | serial_inventory/network_adapter | resources.refresh | connected：已有受控接口，真实Windows/模型/DUT验收另列 | host/read | test_capability_devices.py；Windows/真实模型及设备待验收 |
| channels.list | 查询通道配置/状态 | _collect_ai_targets | ChannelConfigStore | channels.list | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/read | test_capability_devices.py；Windows/真实模型及设备待验收 |
| channels.select | 通道勾选/全选/清除 | _set_all_channels_enabled | ChannelConfigStore | channels.select | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_channels.py；Windows/真实模型及设备待验收 |
| channels.configure | 通道VLAN/COM/IP/电源绑定 | _persist_config | ChannelConfigStore | channels.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_channels.py；Windows/真实模型及设备待验收 |
| network.rename | 网卡重命名 | _on_adapter_renamed | AdapterRenameService | network.rename | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/configuration/dangerous | test_capability_channels.py；Windows/真实模型及设备待验收 |
| network.line_check | 环境线路检查 | _start_all_checks | run_line_check | network.line_check | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/channel/modify | test_capability_devices.py；Windows/真实模型及设备待验收 |
| power.on | 自动上电 | _launch_power_on | turn_on_selected_channels | power.on | connected：已有受控接口，真实Windows/模型/DUT验收另列 | power/channel/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| power.off | 自动下电 | _launch_power_on | turn_off_selected_channels | power.off | connected：已有受控接口，真实Windows/模型/DUT验收另列 | power/channel/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| pipeline.start | 所选三项全流程 | _start_all_checks | PipelineOrchestrator | pipeline.start | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/wifi/power/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| aging.start | 启动老化/开关机测试 | _start_all_checks | run_legacy_power_test | aging.start | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/wifi/power/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| aging.stop | 停止测试 | _stop_power_test | PipelineOrchestrator.request_stop | cancel_job | partial：本机会话按项目查询原任务并可确认安全停止；旧GUI独立批次仍由原入口管理 | job/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| aging.resume | 失败轮次续跑 | _show_power_test_channel_detail | PowerTestResumeSession.submit | aging.resume | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/wifi/power/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| aging.status | 通道进度和重试失败历史 | _show_power_test_channel_detail | PowerTestResumeSession | get_job_status | partial：本机会话按项目查询原任务并可确认安全停止；旧GUI独立批次仍由原入口管理 | job/read | test_capability_devices.py；Windows/真实模型及设备待验收 |
| logs.power | 本次开关机结果日志 | _open_selected_power_test_log | latest_power_test_result_log | logs.power | connected：已有受控接口，真实Windows/模型/DUT验收另列 | file/read | test_capability_application.py；Windows/真实模型及设备待验收 |
| logs.wifi | 本次WiFi日志/连接历史 | _open_selected_power_test_wifi_log | current_wifi_log | logs.wifi | connected：已有受控接口，真实Windows/模型/DUT验收另列 | file/read | test_capability_application.py；Windows/真实模型及设备待验收 |
| config.telnet | Telnet配置/登录后命令 | _build_test_item_telnet_tab | TestItemConfigStore | configuration.telnet.patch | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| config.commands | 测试项/预期分段/重试配置 | _build_test_item_order_tab | TestItemConfigStore | configuration.order.patch | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| config.defaults | 恢复默认测试项 | _build_test_item_order_tab | TestItemConfigStore | configuration.defaults.prepare | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| pretest.start | 执行预备测试 | _capture_pretest_request | run_pretest | pretest.start | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| pretest.stop | 停止预备测试 | _capture_pretest_request | PretestControls | cancel_job | partial：本机会话按项目查询原任务并可确认安全停止；旧GUI独立批次仍由原入口管理 | job/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| config.runtime | 开关机运行参数 | _build_test_item_ui_defaults_tab | LegacyUiDefaultsStore | configuration.runtime.patch | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| config.wifi | WiFi测试配置 | _build_test_item_wifi_tab | TestItemConfigStore | configuration.connect_wifi.patch | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| config.project | 项目信息和版本基准 | _build_test_item_project_info_tab | TestItemConfigStore | configuration.project_info.patch | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| device.version | 查询当前样机版本 | _start_project_info_query | query_device_project_info | device.version | connected：原生对话先询问缺少的连接资料，补齐后复核原授权并逐台查询。确认同机后可沿用另一授权项目的登录资料，默认仅本次使用。现场验收待确认 | adapter/device/active_read | test_capability_devices.py, test_ai_version_query.py, test_ai_multichannel_dispatch.py, test_qt_native_business.py, test_qt_global_project_access.py；Windows/真实模型及设备待验收 |
| config.reload_save | 配置保存/重新加载 | _open_test_item_config | TestItemConfigStore | configuration.read | partial：Qt 本机会话可按原配置修订重载、核对字段后保存；编辑中的草稿仍由原编辑器管理 | configuration/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| notifications.config | 消息推送配置 | _open_test_item_config | MessagePushConfigService | notifications.read / notifications.patch | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| notifications.test | 发送测试消息 | _open_test_item_config | send_test_message | notifications.test | connected：已有受控接口，真实Windows/模型/DUT验收另列 | external/dangerous | test_capability_application.py；Windows/真实模型及设备待验收 |
| firmware.full_command | 全包Tftp指令升级 | _start_full_package_upgrade | run_parallel_tftp_command_upgrades | firmware.upgrade | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/serial/adapter/power/tftp/dangerous | test_capabilities.py, test_capability_upgrade_equivalence.py；Windows/真实模型及设备待验收 |
| firmware.full_put | 全包Tftp Put升级 | _start_full_package_upgrade | run_parallel_tftp_put_upgrades | firmware.upgrade | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/serial/adapter/power/tftp/dangerous | test_capabilities.py, test_capability_upgrade_equivalence.py；Windows/真实模型及设备待验收 |
| firmware.full_web | 全包Web网关升级 | _start_full_package_upgrade | run_parallel_web_gateway_upgrades | firmware.upgrade | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/serial/adapter/power/browser/dangerous | test_capabilities.py, test_capability_upgrade_equivalence.py；Windows/真实模型及设备待验收 |
| firmware.page | 页面UBUS升级 | _start_page_upgrade | run_page_upgrade_batch | firmware.upgrade | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/adapter/dangerous | test_capabilities.py, test_capability_upgrade_equivalence.py；Windows/真实模型及设备待验收 |
| firmware.stop | 安全停止升级 | _stop_sample_upgrade | UpgradeStopControl | cancel_job | partial：本机会话按项目查询原任务并可确认安全停止；旧GUI独立批次仍由原入口管理 | job/dangerous | test_capabilities.py, test_capability_upgrade_equivalence.py；Windows/真实模型及设备待验收 |
| firmware.settings | 升级选项保存 | _save_sample_upgrade_settings | SampleUpgradeSettingsStore | settings.read / firmware.settings.patch | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_settings.py；Windows/真实模型及设备待验收 |
| parameters.generate | 生成参数表 | _open_parameter_generator | generate_parameter_records | parameters.generate | partial：生成规则共用，当前AI仅保存受控工作区；任意输出目录授权尚待接入 | file/modify | test_capability_devices.py；Windows/真实模型及设备待验收 |
| parameters.preflight | 导入/预检参数表 | _refresh_parameter_preflight | preflight_parameter_targets | parameters.preflight | connected：已有受控接口，真实Windows/模型/DUT验收另列 | file/read | test_capability_devices.py；Windows/真实模型及设备待验收 |
| parameters.write | 批量写样机参数 | _start_sample_parameter_write | run_parallel_sample_parameter_writes | parameters.write | connected：已有受控接口，真实Windows/模型/DUT验收另列 | device/serial/adapter/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| parameters.stop | 停止写参 | _cancel_sample_parameter_write | cancel_event | cancel_job | partial：本机会话按项目查询原任务并可确认安全停止；旧GUI独立批次仍由原入口管理 | job/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| onu.connection | OLT登录测试 | _on_onu_telnet_test_clicked | OnuRegistrationService.test_connection | onu.connection | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.unregistered | 查询未注册ONU | _on_onu_query_unregistered_clicked | query_unregistered | onu.unregistered | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/pon/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.templates | 查询业务模板 | _on_onu_template_query_clicked | query_templates | onu.templates | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.settings | 连接/PON/ID/业务配置 | _save_onu_registration_config | OnuRegistrationStore | settings.read / onu.settings.patch | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/modify | test_capability_settings.py；Windows/真实模型及设备待验收 |
| onu.preview | 生成只读命令预览 | _on_onu_preview_clicked | build_preview | onu.preview | connected：已有受控接口，真实Windows/模型/DUT验收另列 | configuration/read | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.register | 单台/批量ONU注册 | _on_onu_register_selected_clicked | OnuRegistrationService.register | onu.register | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/pon/onu/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.cleanup_query | 查询C300离线清理候选 | _on_c300_cleanup_candidates_clicked | query_c300_cleanup_candidates | onu.cleanup_query | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/pon/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.cleanup_retry | 明确单台清理后重试 | _on_onu_register_selected_clicked | OnuRegistrationService.register | onu.register | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/pon/onu/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.registered | 查询已注册ONU | _on_onu_manage_query_clicked | query_registered_candidates | onu.registered | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/pon/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.delete | 删除选中ONU | _on_onu_manage_delete_clicked | OnuBatchDeleteService.delete | onu.delete | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/pon/onu/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.save | 保存OLT配置write | _onu_save_olt_configuration_worker | save_configuration | onu.save | connected：已有受控接口，真实Windows/模型/DUT验收另列 | olt/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| onu.stop | 停止ONU操作 | _on_onu_stop_clicked | cancel_event | cancel_job | partial：本机会话按项目查询原任务并可确认安全停止；旧GUI独立批次仍由原入口管理 | job/dangerous | test_capability_onu.py；Windows/真实模型及设备待验收 |
| dut.telnet_query | 查询Telnet状态 | _query_dut_telnet_status | run_dut_status_query_batch | dut.telnet.query | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/modify | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.telnet_enable | 开启Telnet | _start_dut_telnet_enable | run_dut_telnet_enable_batch | dut.telnet.enable | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.wan_query | 查询WAN | _query_dut_wan_connections | run_dut_wan_query_batch | dut.wan.query | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/modify | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.wan_add | 新增WAN | _start_dut_wan_config | run_dut_advanced_config_batch | dut.wan.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.wan_modify | 修改WAN | _start_dut_wan_config | run_dut_advanced_config_batch | dut.wan.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.wan_delete | 删除WAN | _start_dut_wan_config | run_dut_advanced_config_batch | dut.wan.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.wifi2_query | 查询2.4G WiFi | _query_dut_wifi_2g_status | run_dut_status_query_batch | dut.wifi_2g.query | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/modify | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.wifi2_config | 配置2.4G WiFi | _start_dut_wifi_2g_config | run_dut_advanced_config_batch | dut.wifi_2g.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py, test_qt_dut_wifi.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| dut.wifi5_query | 查询5G WiFi | _query_dut_wifi_5g_status | run_dut_status_query_batch | dut.wifi_5g.query | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/modify | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.wifi5_config | 配置5G WiFi | _start_dut_wifi_5g_config | run_dut_advanced_config_batch | dut.wifi_5g.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py, test_qt_dut_wifi.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| dut.wifi6_query | 查询6G WiFi | preview | run_dut_status_query_batch | dut.wifi_6g.query | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/modify | test_capability_devices.py, test_qt_dut_wifi.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| dut.wifi6_config | 配置6G WiFi | preview | run_dut_advanced_config_batch | dut.wifi_6g.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py, test_qt_dut_wifi.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| dut.voice_query | 查询语音 | _query_dut_voice_status | run_dut_status_query_batch | dut.voice.query | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/modify | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.voice_config | 配置语音 | _start_dut_voice_config | run_dut_advanced_config_batch | dut.voice.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.tr069_query | 查询TR069 | _query_dut_tr069_status | run_dut_status_query_batch | dut.tr069.query | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/modify | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.tr069_config | 配置TR069 | _start_dut_tr069_config | run_dut_advanced_config_batch | dut.tr069.configure | connected：已有受控接口，真实Windows/模型/DUT验收另列 | adapter/device/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| dut.stop | 停止DUT配置/查询 | _stop_dut_telnet_enable | stop_event | cancel_job | partial：本机会话按项目查询原任务并可确认安全停止；旧GUI独立批次仍由原入口管理 | job/dangerous | test_capability_devices.py；Windows/真实模型及设备待验收 |
| serial.open | 打开指定/全部串口日志 | _open_serial_log_module | SerialSessionManager.acquire_monitor | serial.monitor.open | connected：已有受控接口，真实Windows/模型/DUT验收另列 | serial/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| serial.close | 停止监控/关闭标签 | _open_serial_log_module | SerialSessionManager.release | serial.monitor.close | partial：关闭自己取得的被动监控，不关闭其它GUI标签/所有权 | serial/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| serial.send | 串口文本/回车发送 | _open_serial_log_module | SerialTerminal.send | 待接入 | pending：Qt 已授权通道可申请固定系统查询。两种引擎的本机会话可由操作员键入原文或回车并逐次确认，复用原终端发送与占用检查 | serial/device/dangerous | 待接入/人工控制，无执行验收 |
| serial.read | 被动串口日志 | _open_serial_log_module | read_serial_log | read_serial_log | connected：已有受控接口，真实Windows/模型/DUT验收另列 | serial/read | test_capability_application.py；Windows/真实模型及设备待验收 |
| serial.status | 实时串口状态 | _open_serial_log_module | read_serial_status | serial.status | connected：已有受控接口，真实Windows/模型/DUT验收另列 | serial/read | test_capability_application.py；Windows/真实模型及设备待验收 |
| serial.directory | 串口日志目录 | _on_serial_log_directory_changed | SerialTerminal | 待接入 | pending：Qt 本机会话可由操作员确认后调用原串口终端保存目录，已打开日志保留原归属 | configuration/modify | 待接入/人工控制，无执行验收 |
| ai.profiles | 模型配置增改复制删除选择 | _open_ai_assistant | DiagnosticStore | ai.profiles.list | partial：仅查询模型元数据；模型/密钥配置写入与选择仍须本地控制面，尚未开放自动化适配 | configuration/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.source_ip | 模型出口IP枚举与设置 | _open_ai_assistant | list_source_ips / DiagnosticStore | ai.source_ip.list / ai.profiles.list | partial：共用本机IPv4枚举及已保存配置；设置/保存仍为本地模型配置控制面，AI写入尚未开放 | configuration/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.models_test | 模型列表/连接测试 | _open_ai_assistant | DiagnosticClient | ai.models.query / ai.models.test | connected：已有受控接口，真实Windows/模型/DUT验收另列 | external/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.conversation | 对话/连续诊断/停止/进展 | _open_ai_assistant | AiConversationService | existing_interaction | partial：已有受控接口，真实Windows/模型/DUT验收另列 | conversation/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.evidence | 文本导入/证据检索 | _open_ai_assistant | AiEvidenceContext | ai.evidence.import / read_test_evidence | partial：已有受控接口，真实Windows/模型/DUT验收另列 | file/read | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.sessions | 会话查询/重命名/删除清空 | _open_ai_assistant | DiagnosticStore | ai.sessions.list/read/rename/delete | connected：已有受控接口，真实Windows/模型/DUT验收另列 | data/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.sessions_create | 创建空白新会话 | _open_ai_assistant | AiConversationService.create_blank_session | ai.sessions.create | connected：已有受控接口，真实Windows/模型/DUT验收另列 | conversation/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.reports | 报告查询/重命名/删除清空 | _open_ai_assistant | DiagnosticStore | ai.reports.list/read/rename/delete | connected：已有受控接口，真实Windows/模型/DUT验收另列 | data/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.continue_report | 报告接手排查 | _open_ai_assistant | create_session_from_report | ai.reports.continue | connected：已有受控接口，真实Windows/模型/DUT验收另列 | conversation/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.cases | 案例创建/修订/启停/删除 | _open_ai_assistant | SharedCaseStore | ai.cases.query / ai.cases.set_active / ai.cases.delete | partial：可查询/按版本启停/删除；新增和内容修订中的根因/复测确认保留真实人工控制面 | data/modify | test_capability_ai_data.py；Windows/真实模型及设备待验收 |
| ai.case_confirmation | 人工确认根因及复测 | _open_ai_assistant | confirm_case | local_confirmation | manual_control：必须由真实操作员确认，AI可准备材料但不能自我批准 | human_control/manual | 待接入/人工控制，无执行验收 |
| ai.monitor | 监控设置/启停/状态 | _open_ai_assistant | AiMonitorService | 待接入 | pending：Tk 与 Qt 复用本地监控授权和逐操作审批；Qt 通道诊断与批量范围由操作员确认，Agent 不得自行签发或扩大范围 | monitor/modify | 待接入/人工控制，无执行验收 |
| ai.permissions | 权限切换/批准/拒绝 | _open_ai_assistant | AiPermissionService | local_confirmation | manual_control：必须由真实操作员确认，AI可准备材料但不能自我批准 | human_control/manual | 待接入/人工控制，无执行验收 |
| remote.dingtalk | 钉钉配置/启停/绑定/取消 | _configure_dingtalk_remote | DingTalkRemoteService | 待接入 | pending：远程业务调用已校验真实来源；接入配置/启停及AI卡片模板仍属本地授权控制面，尚需专用适配；流式为已有会话的显示投影 | external/configuration/modify | 待接入/人工控制，无执行验收 |
| remote.feishu | 飞书配置/启停/绑定/取消/试发 | _configure_feishu_remote | FeishuRemoteService | 待接入 | pending：远程业务调用已校验真实来源；接入配置/启停及卡片权限仍属本地授权控制面，尚需专用适配；流式为已有会话的显示投影 | external/configuration/modify | 待接入/人工控制，无执行验收 |
| remote.feishu_sdk_repair | 安装飞书SDK并重启源码 | open | FeishuDependencyRepair | local_confirmation | manual_control：仅本机缺包弹窗由操作员选择安装；修改运行环境并重启，AI不可触发或代确认 | python-environment/process/manual | test_feishu_dependency_repair.py, test_qt_workspace_adapter.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| remote.binding_confirm | 群身份绑定确认 | _build_ai_remote_management | remote.confirm_binding | local_confirmation | manual_control：必须由真实操作员确认，AI可准备材料但不能自我批准 | human_control/manual | 待接入/人工控制，无执行验收 |
| updates.check | 检查更新 | _build_ui | AppUpdateService.check_for_update | updates.check | connected：已有受控接口，真实Windows/模型/DUT验收另列 | external/read | test_capability_application.py；Windows/真实模型及设备待验收 |
| updates.download | 下载更新/取消 | _build_ui | AppUpdateService.download_update | updates.download | partial：原更新服务校验及取消共用；AI仅下载到受控工作区，任意目标目录授权待接入 | external/file/modify | test_capability_application.py；Windows/真实模型及设备待验收 |
| updates.activate | 重启并更新工作台 | _primary | PortableUpdate.queue_activation | local_confirmation | manual_control：切换正在使用的程序并重启工作台，须由本机操作员在空闲时明确发起 | process/file/manual | test_portable_update.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| projects.list | 查询已打开项目 | _update_menu | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.list | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/read | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.create | 新建项目 | new_project | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.create | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/dangerous | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.open | 打开或切换项目 | open_project | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.open | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/dangerous | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.save | 保存项目及页面草稿 | save_project | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.save | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/dangerous | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.duplicate | 另存为独立项目 | duplicate_project | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.duplicate | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/dangerous | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.rename | 重命名项目 | rename_project | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.rename | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/dangerous | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.import | 备份并导入旧配置及历史 | import_project | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.import | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/dangerous | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.close | 安全关闭项目 | close_project | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.close | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/dangerous | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.forget | 从最近列表移除 | forget_project | ChatProjectManagement / WorkspaceService / ProjectStore | project.manage.forget | connected：Qt 项目聊天复用工作区服务。项目变更核对身份和版本，外部目录由本机操作员审阅。 | project/configuration/dangerous | test_qt_workspace_adapter.py, test_project_management.py；Windows/真实模型及设备待验收 |
| projects.remote_scope | 本机确认远程项目范围 | remote_project_range | WorkspaceService / ProjectStore | local_confirmation | manual_control：涉及本地目录所有权、配置版本、运行生命周期或远程授权，限本机操作员；AI不可模拟GUI或自行确认 | project/configuration/manual | test_project_management.py, test_project_workspace.py, test_workspace_platforms.py, test_project_completion.py, test_multi_project_business_validation.py；Windows/真实模型及设备待验收 |
| projects.resolve_unknown | 本机核实GUI未知任务 | resolve_unknown | WorkspaceService / ProjectStore | local_confirmation | manual_control：涉及本地目录所有权、配置版本、运行生命周期或远程授权，限本机操作员；AI不可模拟GUI或自行确认 | project/configuration/manual | test_project_management.py, test_project_workspace.py, test_workspace_platforms.py, test_project_completion.py, test_multi_project_business_validation.py；Windows/真实模型及设备待验收 |
| projects.imported_connection | 选择导入的接入配置 | imported_connection | WorkspaceService / ProjectStore | local_confirmation | manual_control：涉及本地目录所有权、配置版本、运行生命周期或远程授权，限本机操作员；AI不可模拟GUI或自行确认 | project/configuration/manual | test_project_management.py, test_project_workspace.py, test_workspace_platforms.py, test_project_completion.py, test_multi_project_business_validation.py；Windows/真实模型及设备待验收 |
| projects.review_interruption | 现场核对中断任务 | _confirm_review | interrupted_task_review.save_task_review | local_confirmation | manual_control：现场情况由本机操作员确认，按原中断回执登记核对记录。 | project/run/manual | test_power_run_overview.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| ai.native_skills | 原生助手只读技能查询 | submit | WorkspaceSkills / run_review / QtExecutionAdapter / CapabilityJobs | native.skills.use | connected：本机原生会话在原项目、授权通道与批次范围内复盘、核对配置和读回，不提交设备写操作。 | project/run/read | test_native_skills.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| ai.native_skill_teaching | 教助手、修订和恢复操作习惯 | submit | WorkspaceSkills / native_skill_catalog | local_confirmation | manual_control：技能用法咨询只返回当前保存范围和教学说明。操作员确认草稿后，教法按本项目或本机通用分别保存。 | project/run/manual | test_native_skills.py, test_qt_workspace_chat.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| ai.power_setup | 本机开关机挂测准备 | open_setup | WorkspaceChat / QtPowerSetup / QtConfigurationService / QtExecutionAdapter | local_confirmation | manual_control：本机操作员在原对话核对自动预览并明确回复确认，修改、取消、失败重试及安全停止沿用原项目和任务 | project/run/manual | test_qt_power_setup.py, test_qt_workspace_chat.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| ai.workspace_chat | 全局 AI 会话、权限与目标选择 | select_workspace_session | WorkspaceChat / QtAiChat / WorkspacePublicTools | local_confirmation | manual_control：本机操作者设置会话权限或改变后续请求的目标。已受理任务保留原执行目标，各项目执行服务返回真实回执。公共操作接口见下方清单。 | project/run/manual | test_qt_workspace_chat.py, test_workspace_public_tools.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| remote.platform_direct | 本机启停钉钉和飞书直连排障 | change_direct | QtDirectPlatforms / WorkspacePlatformPool / 原平台服务 | local_confirmation | manual_control：启用要求本机授权项目，进入已绑定群或飞书企业单聊，实时核对原平台身份和权限。 | project/configuration/manual | test_qt_workspace_adapter.py；Windows/真实模型及设备待验收 |
| remote.feishu_notification_network | 选择飞书应用通知网络出口 | open_notification_network | QtPlatformConfiguration / feishu_notification_network | local_confirmation | manual_control：仅本机操作员确认工作区通知出口，涉及网卡选择及代理策略，禁止远程或模型代改。 | project/configuration/manual | test_feishu_notification_network.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| remote.feishu_automatic_notifications | 启停飞书挂测通知 | change_notifications | QtFeishuNotifications / FeishuNotificationService | local_confirmation | manual_control：使用已绑定群和保存的项目名称，停用会阻止后续自动通知。 | project/configuration/manual | test_qt_workspace_adapter.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| jobs.local_safe_stop | 本机请求选中任务安全停止 | _request_stop | QtJobControl / CapabilityJobs | local_confirmation | manual_control：仅接受本进程当前项目内的活跃任务，选定任务独立收尾。 | project/run/manual | test_qt_workspace_adapter.py；Windows/真实模型及设备待验收 |
| extensions.review | 本机审阅登记或启停受控扩展 | import_template | QtControlledExtensions / CapabilityExtensions | local_confirmation | manual_control：绑定项目与审阅哈希，继承目标操作原授权与资源范围。 | project/run/manual | test_qt_workspace_adapter.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| remote.platform_credentials | 本机编辑钉钉或飞书应用配置 | save | QtPlatformConfiguration / RemoteConfigStore / FeishuConfigStore | local_confirmation | manual_control：只保存平台应用配置，凭据交由原加密存储，保存后保持停用。 | project/configuration/manual | test_qt_workspace_adapter.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| remote.peer_configuration | 本机配置可信电脑及私聊成员项目授权 | confirm | QtPlatformConfiguration / qt_peer_settings | local_confirmation | manual_control：涉及本机连接密钥与远程授权变更，须由操作员核对电脑、成员和项目。 | project/configuration/manual | test_qt_peer_settings.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| remote.peer_check | 核对平台连接及可信测试电脑的项目状态 | _binding_request | QtPlatformConfiguration / ProjectPeerRouter | local_confirmation | manual_control：连接设置内由本机操作员检查可信对端，不向远程模型暴露电脑清单。 | project/configuration/manual | test_qt_peer_settings.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| remote.platform_binding | 本机开始、确认或取消机器人群绑定 | change_binding | QtPlatformConfiguration / WorkspacePlatformPool / 原平台服务 | local_confirmation | manual_control：只启用临时群绑定连接，确认当前项目及群身份，结束后回收连接。 | project/configuration/manual | test_qt_workspace_adapter.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| remote.feishu_trial | 向绑定群发送一条飞书测试消息 | start_trial | QtPlatformConfiguration / FeishuNotificationService | local_confirmation | manual_control：先确认已保存项目和群 ID，再调用原固定消息队列。平台受理和群收到分别核对。 | project/configuration/manual | test_qt_workspace_adapter.py；Windows/真实模型及设备待验收 |
| projects.model_presets | 保存和应用产品型号模板 | _save_preset | QtProjectWizardService / ProjectModelPresets | local_confirmation | manual_control：操作员选择已保存版本并确认跨项目共享的型号方案 | project/run/manual | test_qt_workspace_adapter.py, qt_project_wizard_probe.py；Windows/真实模型及设备待验收 |
| projects.test_profile | 创建或恢复测试项目档案 | _save | ProjectStore / QtProjectWizardService | local_confirmation | manual_control：本机选择目录和测试类型，逐步采用或跳过环境及类型专属测试配置，由操作员确认创建 | project/run/manual | test_project_profile_store.py, qt_project_wizard_probe.py；Windows/真实模型及设备待验收 |
| service_aging.start | 开始持续供电业务老化 | start_test | QtServiceAging / ServiceAging | service_aging.monitor | connected：核对保存的计划、完整批次通道和资源后，共用原老化任务。 | project/run/dangerous | test_qt_execution_adapter.py, test_service_aging.py；Windows/真实模型及设备待验收 |
| service_aging.record | 记录现场观察、日检或期末检查 | _record | QtServiceAging / ServiceAging | service_aging.record | manual_control：仅 GUI，本机操作人提供实际观测和结果 | project/run/manual | test_service_aging.py；Windows/真实模型及设备待验收 |
| service_aging.history | 查看及导出指定批次业务证据 | _export | ServiceAgingHistory | service_aging.history.read / project.manage.export | connected：本机按项目分页查询批次或观测，导出文件由本机确认。 | project/run/read | test_service_aging.py, qt_project_wizard_probe.py；Windows/真实模型及设备待验收 |
| service_aging.channel_evidence | 聊天查询指定 DUT 的掉线证据 | _send_chat_evidence | read_channel_evidence / ServiceAgingHistory | service_aging.channel_evidence | manual_control：仅本机 GUI 在冻结的项目、批次和通道内读取已有观测。普通聊天通过 _send_chat_evidence 核对明确 DUT 并读取历史或近期观测，带请求编号的结果仅当前窗口显示；停止本轮仅取消该本地读请求 | project/run/manual | test_qt_channel_evidence.py, qt_channel_evidence_probe.py；Windows/真实模型及设备待验收 |
| service_aging.incident_review | 按次数或昨晚时段核对掉线及业务观测 | _send_chat_evidence | incident_channel / ServiceAgingHistory | service_aging.incident_review | connected：本地普通问答按冻结批次和明确通道读取，可恢复同一会话的检查点。原生 Agent 可对照已授权同批通道及查看引用；已授权通道诊断可读取本通道报告 | project/run/read | test_qt_channel_evidence.py, qt_channel_evidence_probe.py；Windows/真实模型及设备待验收 |
| ai.zcode_connection | 选择 ZCode 模型来源并测试本机 CLI | _browse_zcode | QtModelSettings / ZCodeClient | local_confirmation | manual_control：仅本机操作员可选择程序和项目模型来源。项目模型复用加密配置与指定出口。双引擎测试分别记录结果，本地会话按创建时的引擎使用连接 | project/run/manual | test_qt_workspace_adapter.py, test_zcode_bridge.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| ai.chat_targets | 查看和选择当前会话的 DUT | _toggle_target | ChatTargets.control / AiSessionRouter | ai.sessions.targets | connected：操作员文字与 Qt 多选共用目标服务，仅更新当前会话选择。受控接口按可信身份与通道范围核对 | project/run/modify | test_ai_session_router.py, test_qt_native_business.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| ai.chat_operator | 本机会话手动发送串口、配置及任务操作 | confirm_operator_action | QtChatOperations / QtSerialTerminal / QtJobControl | local_confirmation | manual_control：斜杠候选只回填本机会话草稿，实际操作沿用原核对及审批。两种引擎按原任务编号显示回执 | project/run/manual | test_qt_workspace_adapter.py；Windows/真实模型及设备待验收 |
| ai.native_business | Qt 本地明确通道的业务请求与原任务回执 | submit | QtNativeBusinessAdapter / CapabilityService | device.version / firmware.upgrade / dut.* / power.on / power.off / aging.start / pipeline.start / pretest.start / parameters.write | connected：原生和 ZCode 可在同一会话识别已开放业务、补参和查看原任务回执。原生 Agent 可核对原任务与同会话的版本或 WAN 查询回执；沿用原审批及现场核实 | project/run/dangerous | test_qt_native_business.py；Windows/真实模型及设备待验收 |
| history.power_rounds | 按 DUT 查询循环开关机轮次和证据 | submit | WorkspaceChat / power_round_evidence | power.rounds.read | connected：本机原生聊天按冻结目标、原任务和归档通道读取；每次查询重新校验授权。 | project/run/read | test_power_round_chat.py；Windows/真实模型及设备待验收 |
| history.material_summary | 汇总选定批次通道的本地留存结果文件 | _request_summary | summarize_history_materials / summarize_history_materials_batch / qt_power_logs | history.material_summary | manual_control：仅本机 GUI 从同一已核对历史批次选择一至十六个原通道，逐通道复用既有有界只读能力；原文正文不展开，不提供模型或远端能力 | project/run/manual | test_qt_log_history.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| history.material_report_save | 保存当前已生成的本地历史报告 | _request_save_report | save_material_report / qt_power_logs | history.material_report_save | manual_control：仅本机 GUI 明确保存已核对批次的生成回执，不接受任意正文、路径或重跑，不提供模型或远端能力 | project/run/manual | test_qt_log_history.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| history.material_reports | 查看选定历史批次已保存报告 | _request_saved_reports | read_material_reports / qt_power_logs | history.material_reports | manual_control：仅本机 GUI 在所选项目任务及原运行范围中查看保存的历史报告，不读取原资料或执行任务 | project/run/manual | test_qt_log_history.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| independent_tools.configure | 选择独立工具目标和加载已保存项目配置 | apply | ToolContext / ToolPreferences / QtExecutionAdapter | local_confirmation | manual_control：本机操作员选择物理目标、项目来源及凭据留存。六项设备操作复用原业务服务和确认流程，独立配置不向模型或远端开放。 | configuration/serial/adapter/power/olt/manual | test_qt_workspace_adapter.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| projects.configuration | 查询当前或指定项目的环境与测试配置 | open_channels | ChatProjectConfiguration | project.configuration.read | connected：按项目 ID、类型及版本读取已保存配置、磁盘草稿或运行快照，直连读取受远程项目范围限制。 | project/configuration/read | test_qt_workspace_adapter.py；Windows/真实模型及设备待验收 |
| projects.layout_migration | 整理已关闭的旧项目目录 | migrate_project_layout | migrate_project_layout | local_confirmation | manual_control：本机选择项目清单并确认后取得独占保护，整理或恢复项目内的目录。模型和远程入口不移动原始项目数据。 | project/configuration/run/manual | test_project_layout_migration.py, test_qt_workspace_adapter.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |
| projects.recycle | 将当前项目移入回收站 | delete_project | ProjectRecycle / QtWorkspaceAdapter | local_confirmation | manual_control：本机操作员在项目菜单核对项目和完整路径并确认后，才可移动整个项目目录。 | project/configuration/run/manual | test_qt_workspace_adapter.py, qt_workbench_probe.py；Windows/真实模型及设备待验收 |

## GUI动作审查

当前审查快照包含 1051 个按钮/菜单/绑定/变量回调。新增或改变入口会使门禁失败。
界面辅助动作（窗口显隐/最小化/置顶/滚动/复制/显密/清屏等）不计业务覆盖；动态控件须结合运行测试复核。
Qt 拦截提示的「前往确认」是本机定位动作，使用原请求项目与结构化目标打开配置、对象或任务视图。保存、执行和人工批准继续使用原业务入口及权限检查。
Qt 原生助手的遮挡输入由本机操作员填写，只补当前请求缺失的登录资料。版本续查复用原项目的 device.version 能力与逐次准入。诊断补充消息只更新当前任务，不授予取证或操作权限。

## 当前阶段

固件升级与基础设施是首批；待接入条目保持，不能将首批通过表述为Full Capability Agent已经完成。
暂停/恢复不是已存在的通用测试接口；SSH目前属于旧挂测路径。原始字节归档及A7有界缓冲不在本轮。

## Qt迁移入口审查

独立工具和项目工具共用六项原业务入口。独立模式的目标选择、已保存版本读取、密码留存和更换配置由本机操作员确认，不新增远程能力或授权。
工作台统计筛选、模板索引、交接摘要复制和新文件导出属于本机人工操作，依赖当前窗口选择和本地剪贴板或文件对话框。型号模板复用原项目向导与 ProjectModelPresets，项目复制仍用原独立项目服务。
Qt 项目阶段切换、异常定位、日志跟随和任务状态提示属于本机阅读操作。「记录与交接」菜单的「任务与日志」使用当前项目的任务库，复用原任务定位和日志查询。运行监控区的「历史失败」和「当前异常」详情读取当前项目及批次的回执。准备页工具和交接摘要复用已有动作。逐台启动核对、草稿选择、安全停止和资源刷新保持原业务准入及人工确认。
紧凑卡片、日志收起预览、任务详细信息和向导返回修改属于本机展示及草稿导航。异常详情快捷操作复用下述原项目入口，不直接执行设备操作。
通道及异常快捷入口只定位原窗口、历史库或准备未发送的问题。任务回执按原项目和任务查询，不改变配置、审批、任务停止和资源准入。AI 业务继续使用原受控能力。
界面字号属于本机显示偏好，由操作员从全局设置选择。两处菜单共享选择，只更新 Qt 排版与本机偏好。
Qt 信号、菜单及子目录界面纳入动作快照。本机双引擎和项目直连的普通项目管理复用 WorkspaceService 与 ProjectStore。打开、另存和导入的工作台错误提示只供本机确认，关闭提示不会接管锁或重新执行请求。旧配置导入沿用原备份与转换，启用平台和授权远程项目仍由本机操作员确认。
独立组件展示页（--showcase）中的控件只操作窗口内的示例数据。该预览没有项目上下文或业务绑定，属于本机展示交互。
工作台改版预览（--visual-preview）以同一组模拟快照对比当前版与改版。切页、确认和日志筛选属于本机展示交互，模拟起停只显示窗口反馈。
高频业务窗口评审从独立工作台预览打开。串口、升级、DUT、测试项和通道配置窗口使用示例快照，窗口交互不接入真实项目或业务控制器。
持续供电老化的本机向导可将已选业务配置成现场采集来源。service_aging.start 绑定保存的计划与本批 DUT，按清单读取本地观测文件；人工检查仍走 service_aging.record。
Qt自动开关机、环境检查与三项全流程复用aging.start、network.line_check及pipeline.start，通过原CapabilityService、Jobs和资源准入。单独环境检查按网卡、本机源 IP、样机和串口占用核实并行条件，确认后重新核验。全流程本机明确选择三项，复用Qt串口终端逐个预启动已确认通道，日志目录和工序绑定项目。停止只取消当前Qt准入的原任务，不接管旧GUI批次。
Qt单次自动上/下电通过仅本机界面可用的power.qt_single和一次确认令牌绑定项目、通道、已保存的实际电源 COM/物理 CH 及方向，沿用原Jobs资源准入和单次电源服务，不允许临时切换电源。全空绑定仅记录人工重启确认。通用power.on/off复用同一项目映射与资源准入。Qt channels.editor.preview/save 接收每行映射，旧统一 COM 写入能力不能覆盖独立映射，未扩展设备访问权限。
Qt 单次上/下电入口按已登记的同工作区设备任务类型准入；空闲项目可独立选择参数表，保存写参、升级和 ONU 本地配置。实际设备操作分别保留本机确认和原业务准入。
最近项目菜单和聊天使用原工作区记录，移除仅改记录文件，项目仍保持打开。新建、打开、保存快捷键复用原菜单动作。在 Windows 中显示项目目录由本机操作员触发。
Qt选择导入的接入配置沿用 projects.imported_connection 本机人工控制面。只展示来源标签，保存前复核候选、当前配置和停用状态，沿用原加密存储和连接占用保护。
Qt任务历史保留原结果、事件和原有核实依据，可对本进程运行中的原任务请求安全停止。Tk 兼容入口保留 projects.resolve_unknown 和 jobs.resolve_unknown。
Qt工作台、本机 AI 和项目群内明确发起的业务复用同一资源准入。程序确认旧进程已退出及相关锁已释放后自动清理旧占用。新请求继续走原权限、审批和业务确认，同一请求仍关联原任务。
Qt任务历史可以分页查看旧工作台运行记录。只读取已打开项目的原 GUI 运行记录，历史页没有设备控制操作，业务任务和事件继续使用原项目 Job 库。
Qt AI 模型连接复用 ai.profiles、ai.source_ip、ai.models_test 对应的原共享模型存储、全局选择、出口枚举与模型客户端。本机配置编辑及加密密钥写入只出现在人工控制面。模型连接页分别测试原生和 ZCode 的无项目资料样例。本地聊天按所选引擎直接请求，执行设备工具时核对原有授权。
通过工作台顶栏打开 Qt AI 助手，可通过对话切换或清除默认项目。会话能引用已有项目回执，目标项目内的对话与证据复用 AiConversationService，工作区公共操作见下表。本机环境读取调用 PcConversationExecutor，项目监控和多通道排查分别使用 AiMonitorService 和 AiBatchService。
Qt 实时 AI 日志复用既有主界面摘要规则，在显示交接缓冲前压缩已知正常过程并保留可辨识异常。工作区归档仍保存原服务已过滤模型密钥的原文。显示处理不授予采集、执行或远程权限。
Qt AI 会话与 Tk 共用原 Markdown 展示解析，链接和未支持标记保持为文字。会话状态与正文独立刷新。Enter / Ctrl+Enter 复用现有发送入口，Alt+Enter 插入换行；模型与设备权限沿用原入口。
Qt 排查进展沿用当前项目及所选会话的留存记录，使用与 Tk 共用的只读展示逻辑。查看进展属于本地人工查阅，不启动诊断和采集。
Qt 会话权限查询由本机操作员发起，通过原会话权限服务核对偏好、有效模式和取证资格，归入人工控制面。
本地原生会话的公开互联网授权属于人工控制面。web.search、web.open、web.time 共用会话与模型连接授权，公开检索、原文和授时回执分别显示实际来源。
原生全局会话由操作者选择三档权限，跨项目沿用同一会话授权。项目监控独立使用 diagnostics.qt.configure。项目操作在执行前复核实际目标、授权版本和资源状态。
全局会话对明确的 DUT 请求使用当前会话权限，在原项目服务核对目标与配置。确认只恢复对应请求。历史独立项目聊天沿用原有诊断授权入口，项目监控保持自己的策略。
Qt 具体操作审批由本机操作员核对所选项目会话、操作编号与指纹，然后调用原审批服务。
Qt 统一会话管理列出全局会话和独立项目历史。删除全局会话时，关联项目均可访问且空闲则同步删除关联聊天。任一项目目录不可用时只删除工作台记录，保留各项目聊天。项目历史和跨来源多选先核对名单，再按原归属逐条办理。“清空当前来源”只作用于一个选定来源。此管理入口属于本机人工控制面。
Qt 诊断报告复用 ai.reports 对应的项目报告库、标题服务、删除保护和原报告接手服务。状态同步和已恢复留证折叠仅供本机阅读，不启动诊断。全选限可见条目，清空包含折叠项，批量删除复核确认名单。旧报告由本机确认同通道目标并复核当前快照，接手只创建留存会话，主动诊断通过本机确认的当前通道会话进入。
软件平台由本机项目向导保存，随批次档案冻结。实时异常可通过 ai.reports.read 读取带时间的观测；监控和带教查询使用 diagnostics.qt.configure 已确认的当前授权。diagnostics.qt.incident_teaching 绑定报告会话与通道，方法发布、停用和回退属于本机操作员控制面，依据独立回放和版本确认。
Qt 已确认案例沿用 ai.cases 的共享库、版本检查和启停/删除服务。从报告仅关联来源，新增和修订需操作者填写五项事实并本机确认，属于 ai.case_confirmation 人工控制面。
安装版工作台每次启动及运行期间每 24 小时通过 AppUpdateService 仅读取正式版清单，源码调试时停用。角标、已读和提示属于本机显示状态，后台检查不创建 AI 下载授权。保留「全局设置 → 检查更新…」入口，测试见 test_app_update_schedule.py、test_update_manifest.py 和 qt_workbench_probe.py。
Qt 检查与下载共用 updates.check / updates.download 的更新服务。普通检查优先读取版本清单，共享短时缓存与限流等待。Qt「重新检查」额外核对 Latest。AI 下载沿用同一身份的成功检查结果，保留清单与校验文件的对应关系。安装版支持缓存和另存已核验的安装包，兼容历史 ZIP。AI 只能按权限检查和下载到受控工作区，不执行安装器。重启切换、首次配置迁移与项目重新定位由本机操作员确认。
Qt 设备管理复用 resources.refresh 的只读主机枚举，并显示已有通道和资源保护记录。逐 DUT 的 ADB 标识由本机向导声明，租约使用冻结的配置。
Qt 网卡改名从通道选择触发，channels.editor.rename_* 只供本机 GUI。确认绑定网卡 GUID、项目通道草稿及新名称，复用原单次 Windows 改名和回读，复核后同步所有打开项目。确认未知时保留原资源保护。本机 AI 和远程的 network.rename 权限未扩大。
Qt失败轮次续跑以原PowerTestResumeSession判定通道资格。aging.qt_resume.confirm仅限本机逐条确认。运行中复用原批次，结束后按确认顺序逐条复核并由aging.resume任务取得原通道资源。安全停止或关闭时取消等待项，等待项不自动恢复。沿用原提交、版本预检、控制队列和停止服务。保留原批次结论及其他通道进度。
Qt 新项目的「测试项」列表为空，添加按钮打开统一表单，按查询类型选择模板，默认使用 LAN MAC。手填命令选择「自定义命令」，添加或复制经表单确认后直接启用，保存后写入项目。configuration.editor.*仅供本机界面保存、恢复和校验草稿，新命令检测随项目版本和运行快照保存，旧命令仅用于兼容入口与旧批次。确认后的开关机任务在 Ping 和登录成功后按已保存的适用 DUT 执行命令检测。pretest.editor.*冻结命令和 Telnet 草稿、属性项草稿、已保存 DUT 通道映射及本次选择，每个适用检测项执行一次。命令判断复用原服务，关闭先停并等待收尾。属性项复用只读查询和固定判据，按本次所选 DUT 核对已确认并保存的基准，任一适用项缺少有效基准时整批拦截。属性结果仅写入预备测试任务回执和执行日志。pretest.editor.* 仍是本机确认入口，通用 pretest.start 保留已保存命令的入口。与其他项目正式挂测并行时，预备测试按本次有适用检测项的通道核对并锁定样机、网卡、串口和本机源 IP，执行前复核。新增、编辑、排序及属性设置使用本机界面。自定义命令可按 DUT 填写不同期望值，同一判断服务在两种执行入口按快照解析。Excel 粘贴仅更新本机编辑草稿，预备确认可查看所选 DUT 的期望值。AI 准备挂测仅核对启用项数量，不把旧命令改写为新规则。version.editor.* 及 notifications.editor.* 沿用相同的草稿、范围及确认。
测试项空白区域的「加载默认检查项」和「保存为默认检查项」通过 configuration.editor.check_defaults_load / check_defaults_save 访问本机用户共用模板，仅本机 GUI 可操作。保存模板采纳当前列表定义，加载只替换项目草稿。逐 DUT 模板保留命令与判据，补齐 DUT 和期望值后才可保存项目或执行预备测试。其他项初始适用于全部 DUT，属性项使用新的标识及基准。专项验证见 test_qt_configuration_service.py 和 qt_workbench_probe.py。
属性一致性配置使用 configuration.editor.*，在两类正式挂测和本机预备测试中按各自任务执行。属性登录方式和总尝试次数常驻于添加和编辑表单，启用按检测项设置。UBUS 使用独立凭据，Telnet 使用项目快照并限于只读属性查询。保存、采集和启动均校验所选方式。新任务、基准采集与预检共用模板固定判据和已确认的挂测前采集基准，未知结果沿用记录处置。主表默认显示已启用项，按检测项和 DUT 展示最近属性记录摘要。右键「查看属性记录」共用检测项和 DUT 筛选。当前基准从已保存项目版本读取，核对项目、DUT、检测项和基准批次。检测记录通过 configuration.editor.property_history 筛选、分页，property_export 导出项目记录，两者仅供本机操作。属性一致性检测项右键「获取基准值」发起项目级挂测前采集。property.editor.capture/stop/confirm 仅供本机操作员确认，复用原 Job、通道和网卡租约。
Qt测试配置页面恢复草稿由本机configuration.editor.checkpoint保存，按项目和版本加密。恢复或清除需本机选择。恢复只回填窗口，沿用现有保存校验和准入。
Qt通道编辑通过channels.editor.*仅gui来源预览/确认，数据投影复用原ChannelCapabilities.prepare/commit及ChannelConfigStore，仍只写已选通道。添加DUT及点击编号切换勾选均为本机窗口内的草稿编辑，保存时补齐原16槽位，沿用同一预览与确认。主工具栏和通道编辑器共用本机只读串口/网卡枚举，串行读取独立于项目控制队列，保留选择和失败来源的上次清单。工作区空闲时核对身份登记，活动租约由原任务和准入服务维护。常规保存只提交授权范围内的配置；矩阵/列表共用实际快照。
主界面环境配置中的旧 DUT 绑定、移出本批和通道 DUT 信息编辑仅供本机操作员使用。它们随 channels.editor.preview/save 核对并同版提交，保留原历史和资源范围。
Qt串口窗口通过serial.terminal.*仅gui来源共享原SerialSessionManager/PySerialSession：显示不打开COM，监控/手动发送/停止由后台执行；选中标签直接按Enter复用原preview_send/send流程，未打开时先打开当前串口，危险命令本机确认；关闭只释放自己的所有权，升级控制锁及实际收尾保护保留。显示缓冲有界，原日志独立落盘。诊断快照通过serial.terminal.diagnostics读取原会话的近期接收数据及程序内占用状态。升级和写参串口路径已接入本机自动只读观察，模型会话实时串口联动待接入。
Qt 串口正文和底部命令框各自编辑草稿。按 Enter 仅从当前入口整行提交到 serial.terminal.preview_send / send，继续执行端口占用检查和危险命令确认。
Qt串口标签右键打开日志保存路径复用serial.terminal.folder本机人工控制面，核对窗口令牌及目标VLAN/COM后定位实际日志目录，无落盘文件时使用当前配置目录；不允许AI/远程调用，不改变串口监控及日志写入。
Qt 串口和 DUT 的窗口状态由当前项目的本机界面保存，复用原 UI 状态文件。包含尺寸、位置和 DUT 各页状态区高度。保存偏好不调用设备执行、AI 或远程控制能力。
Qt 的全流程、测试项配置、样机升级、写样机参数、ONU 注册和通道重试历史沿用当前项目原 module_windows.json 的宽高记录。窗口偏好通过已有后台工作线程合并保存。
Qt日志范围根据实际项目、完整Job ID和原结构化通道字段筛选。实时批次仅追加匹配行及移除超出显示上限的记录。导出由本机文件选择发起，使用触发时的筛选快照，只写入用户选定的新TXT，原日志、任务和AI访问范围保持。
Qt 通道右键菜单打开开关机结果日志或本次 WiFi 日志。定位沿用 latest_power_test_result_log / current_wifi_log，只将已校验的项目日志路径交给 Windows 文件关联。本机打开动作不授予 AI 或远程桌面操作能力，日志读取仍由原受控入口处理。
Qt 通道详情和右键菜单允许本机分页查看当前开关机批次的原重试/失败事件及续跑记录。按项目、任务和授权通道绑定，只读任务库，沿用原业务状态和原因。
Qt 运行概览卡片展示当前项目与任务快照。重新读取任务回执复用工作台只读刷新；现场核对仅由本机操作员确认，独立留存审阅记录，原回执与资源保护继续生效。
总览关注项按项目及批次定位原异常和观测。定位、工具页切换、查看运行配置与日志范围属于本机阅读操作。AI 任务详情展示当前会话的请求及已有执行回执，审批入口关联原确认对象。通道配置复核窗口提交原预览令牌，沿用 channels.editor.* 权限和保存校验。
Qt 任务历史的批次结果文件仅供本机操作员。使用原任务库、项目运行快照和原通道范围定位，浏览不读取正文，打开交给 Windows 文件关联。历史 WiFi 文件保持所选批次归属，不登记为当前尝试或扩大 AI / 远程权限。
Qt 挂测历史的日期和状态筛选、原任务定位与结果目录打开属于本机操作员查阅动作。复用原任务和运行快照校验。Windows 文件夹打开保持人工控制，目录浏览可能包含项目原始日志及敏感数据。
Qt任务历史通过本机只读窗口预筛当前页，并可按通道、级别、关键词查询选定项目的完整任务事件。按匹配记录分页，导出只写用户选定的新TXT。
Qt 项目和设置菜单共用 projects.remote_scope 本机人工控制面。按完整项目 ID 显示新增和撤销，以默认取消确认；后台复核已打开项目身份及原范围后调用 WorkspaceService.set_remote_projects。AI 和平台没有授权编辑入口。
Qt归档日志是本机人工阅读入口。工作区原文、当前项目串口、主执行日志和资源监测文件按页只读。筛选导出沿用现有本机保存方式，不授予 AI 或远程访问。
Qt系统状态面板只读展示工作区响应、日志写入、显示积压、任务日志和现有资源租约。展开与收起只影响显示，不新增业务能力。
Qt DUT 配置与 ONU 注册的「连接配置」仅控制本机表单显示。任务提交回执可收起表单，手动切换只调整布局，不下发命令，也不增加 AI 或远程操作权限。
工作台的全局统计和日志按项目 ID 筛选。侧栏项目、历史和设置复用原有操作及权限。测试模板仅导航到已打开的源项目，设备侧栏读取缓存，显式刷新沿用原资源枚举。
Qt DUT 配置通过 dut.editor.* 仅向本机 GUI 提供查询、预览和执行。保留确认、版本、网卡、查询绑定和安全停止。私有字段只供本机回填，任务结果和日志隐藏密码。SSID 递增位置由共享服务识别，多个候选由本机操作员选择，dut.editor.preview 校验并冻结逐台名称。WiFi双频/60秒等待、语音线路/编码顺序、TR069能力过滤和手动Inform均沿用原服务。真实设备验收另列。
Qt 2.4G、5G WiFi 按实际 SSID 索引、协议、带宽和信道联动，双频合一分别校验两个频段，共同认证和功率必须两边都支持。保留手填直发。dut.editor.preview 与 dut.wifi_2g.configure、dut.wifi_5g.configure 共用按项配置规则，写入前逐台复核，冲突设备不下发。运行值与能力表仅供查询。
Qt 6G WiFi 可手填直接提交。可选查询按已核实的共同 SSID 索引显示类型和开关，联动协议、带宽及信道。dut.editor.preview 与 dut.wifi_6g.configure 共用逐台组合校验，写入前自动核实。
Qt 三个 WiFi 页的「按 DUT 配置信道」先将双频或单频分配应用到页面草稿，底部执行由 dut.editor.preview 合并逐台信道和表单参数。三个频段的 dut.wifi_*.configure 共用 channel_assignments 及受控审批，按最终组合逐台校验。多台统一等待后逐台回读。
Qt 三个 WiFi 页、语音和 TR069 经 dut.editor.preview 冻结本次非空字段，原配置服务按项校验、下发与回读。多台查询仅回填一致项。「清空本页配置」保留本页查询和索引，只清除本机编辑值。
Qt「批量配置语音账号」按 DUT 编号展开独立递增规则和逐台覆盖。dut.editor.preview 校验并冻结逐台字段，dut.editor.execute 复用语音批量服务与确认、资源准入和安全停止。逐台密码由本机操作员填写，确认、日志和回执只显示密码处理方式。该编辑入口为本机人工控制，通用 dut.voice.configure 继续接收共用参数。
Qt样机升级通过firmware.editor.*本机界面控制，任务和执行仍使用firmware.upgrade和原四套引擎。项目升级选项沿用原配置文件和项目版本，编辑凭据仅在本机GUI回填。固件哈希、网卡、安全停止及只读串口观察使用原任务链。缺少程控电源时由Qt本机确认已手动重启；通用能力参数和原远程准入保持。
Qt写样机参数通过parameters.editor.*本机入口，沿用原参数表预检、生成、受控parameters.write任务及停止。表格、目标及项目版本绑定于本机确认；本机选定路径另存和项目凭据保持本地，外部来源的文件输出与写参范围不扩大。DUT 和写参共用当前项目的本机登录草稿，凭据走原写参显式保存，仅本机显示。串口路径沿原回调，使用和升级共用的只读观察逻辑。Telnet仍使用任务文本日志。
Qt ONU 通过onu.editor.*本机入口接入双型号配置、查询、注册、当前PON精确删除及独立保存OLT启动配置。「配置业务 → 模板查询」通过 onu.templates（kind=both）在同一只读会话查询 ONU 类型和 DBA，保留原单类接口。Qt 与 onu.preview 共用 C300/C600 只读查号，按 PON 从起始值避开占用和手填编号，注册复核预览中的编号。C300单台注册的可选离线清理先只读查询，临时确认绑定本次候选接口和SN，执行由原服务复核仍离线及身份后仅重试一次。保存按原双型号策略，权限绑定原操作和整台OLT，任务结果可独立核对。
AI及其余未迁移控制面仍待实施；本表connected表示既有共享后端能力，不表示所有Qt页面已完成。独立Qt原生验证使用scripts/verify_qt_migration.py，原Tk完整基线不能代替该验证。


## 全局会话公共操作

下表来自原生助手实际分发的接口。电脑清单与指定临时设备的远程访问分别由目标机主开放。

| 接口 | 操作 | 必填参数 |
|---|---|---|
| web.open | 读取公开网页、动态正文或公开 API | target |
| web.time | 查询当前网络时间 | 无 |
| web.search | 检索公开互联网资料 | query |
| host.inventory | 枚举本机网卡与串口 | 无 |
| host.environment | 读取本机 Windows 地址、路由与无线状态 | 无 |
| file.read_result | 读取操作员指定的本地测试日志或报告 | target |
| report.save_result | 将上一条结果保存为工作区的新报告文件 | target |
| peer.inventory | 查看机主开放的对等电脑网卡与串口 | target |
| peer.serial.observe | 读取机主开放的指定临时串口 | computer、target |
| peer.telnet.check | 由指定电脑核对单台样机的 Telnet 连接 | computer、target、source |
| telnet.connect | 按源 IP 连接一台指定样机的 Telnet 端口 | target |
| serial.observe | 打开或复用指定 COM 口的接收日志 | target |
| serial.after_stop | 按操作员原话安全停止占用该串口的挂测，再打开被动日志 | target |
| connection.read | 读取本会话当前临时连接的输出 | 无 |
| connection.close | 释放本会话的临时连接 | 无 |

## 本机双引擎及项目直连聊天

下表按默认模块的注册信息生成。实际对话还会核对当前模型、项目类型、来源、通道和资源权限。人工项由操作员在对应入口完成，任务查询和安全停止复用原任务编号。

项目对等入口另取目标机 capability_ids 和 channel_ids 的交集。表内列出可申请的业务接口，实际调用逐项复核目标项目、平台和本机授权。

| 业务 | 原生 Agent / ZCode | 钉钉直连 | 飞书直连 | 项目对等入口（须在白名单内） | 本机办理位置 |
|---|---|---|---|---|---|
| channels.refresh | resources.refresh | resources.refresh | resources.refresh | resources.refresh | 项目详情 → 环境配置 |
| channels.list | project.configuration.read / channels.list | project.configuration.read / channels.list | project.configuration.read / channels.list | project.configuration.read / channels.list | 项目详情 → 环境配置 |
| channels.select | channels.select | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 环境配置 |
| channels.configure | channels.configure | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 环境配置 |
| network.rename | network.project.rename | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 环境配置 |
| network.line_check | network.line_check | network.line_check | network.line_check | network.line_check | 项目详情 → 环境配置 |
| power.on | power.on | power.on | power.on | power.on | 项目详情 → 项目工具 → 自动上/下电 |
| power.off | power.off | power.off | power.off | power.off | 项目详情 → 项目工具 → 自动上/下电 |
| pipeline.start | pipeline.start | pipeline.start | pipeline.start | pipeline.start | 项目详情 → 全流程 |
| aging.start | aging.start | aging.start | aging.start | aging.start | 项目详情 → 开关机测试 |
| aging.stop | cancel_job | cancel_job | cancel_job | cancel_job | 项目详情 → 开关机测试 |
| aging.resume | aging.resume | aging.resume | aging.resume | aging.resume | 项目详情 → 开关机测试 |
| aging.status | get_job_status | get_job_status | get_job_status | get_job_status | 项目详情 → 开关机测试 |
| logs.power | logs.power | logs.power | logs.power | logs.power | 项目详情 → 记录与交接 → 任务与日志 |
| logs.wifi | logs.wifi | logs.wifi | logs.wifi | logs.wifi | 项目详情 → 记录与交接 → 任务与日志 |
| config.telnet | configuration.telnet.patch | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 测试项配置 |
| config.commands | configuration.order.patch | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 测试项配置 |
| config.defaults | configuration.defaults.prepare | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 测试项配置 |
| pretest.start | pretest.start | pretest.start | pretest.start | pretest.start | 项目详情 → 预备测试 |
| pretest.stop | cancel_job | cancel_job | cancel_job | cancel_job | 项目详情 → 预备测试 |
| config.runtime | configuration.runtime.patch | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 测试项配置 |
| config.wifi | configuration.connect_wifi.patch | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 测试项配置 |
| config.project | configuration.project_info.patch | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 测试项配置 |
| device.version | device.version | device.version | device.version | device.version | 项目详情 → 版本查询 |
| config.reload_save | project.configuration.read / project.manage.save | project.configuration.read / project.manage.save | project.configuration.read / project.manage.save | project.configuration.read / project.manage.save | 项目详情 → 测试项配置 |
| notifications.config | notifications.read / notifications.patch | 原入口办理 | 原入口办理 | 原入口办理 | 测试项配置 → 消息推送 |
| notifications.test | notifications.test | 原入口办理 | 原入口办理 | 原入口办理 | 测试项配置 → 消息推送 |
| firmware.full_command | firmware.upgrade | firmware.upgrade | firmware.upgrade | firmware.upgrade | 项目详情 → 项目工具 → 样机升级 |
| firmware.full_put | firmware.upgrade | firmware.upgrade | firmware.upgrade | firmware.upgrade | 项目详情 → 项目工具 → 样机升级 |
| firmware.full_web | firmware.upgrade | firmware.upgrade | firmware.upgrade | firmware.upgrade | 项目详情 → 项目工具 → 样机升级 |
| firmware.page | firmware.upgrade | firmware.upgrade | firmware.upgrade | firmware.upgrade | 项目详情 → 项目工具 → 样机升级 |
| firmware.stop | cancel_job | cancel_job | cancel_job | cancel_job | 项目详情 → 项目工具 → 样机升级 |
| firmware.settings | settings.read / firmware.settings.patch | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 项目工具 → 样机升级 |
| parameters.generate | parameters.generate | parameters.generate | parameters.generate | parameters.generate | 项目详情 → 项目工具 → 写样机参数 |
| parameters.preflight | parameters.preflight | parameters.preflight | parameters.preflight | parameters.preflight | 项目详情 → 项目工具 → 写样机参数 |
| parameters.write | parameters.write | parameters.write | parameters.write | parameters.write | 项目详情 → 项目工具 → 写样机参数 |
| parameters.stop | cancel_job | cancel_job | cancel_job | cancel_job | 项目详情 → 项目工具 → 写样机参数 |
| onu.connection | onu.connection | onu.connection | onu.connection | onu.connection | 项目详情 → 项目工具 → ONU注册 |
| onu.unregistered | onu.unregistered | onu.unregistered | onu.unregistered | onu.unregistered | 项目详情 → 项目工具 → ONU注册 |
| onu.templates | onu.templates | onu.templates | onu.templates | onu.templates | 项目详情 → 项目工具 → ONU注册 |
| onu.settings | settings.read / onu.settings.patch | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 项目工具 → ONU注册 |
| onu.preview | onu.preview | onu.preview | onu.preview | onu.preview | 项目详情 → 项目工具 → ONU注册 |
| onu.register | onu.register | onu.register | onu.register | onu.register | 项目详情 → 项目工具 → ONU注册 |
| onu.cleanup_query | onu.cleanup_query | onu.cleanup_query | onu.cleanup_query | onu.cleanup_query | 项目详情 → 项目工具 → ONU注册 |
| onu.cleanup_retry | onu.register | onu.register | onu.register | onu.register | 项目详情 → 项目工具 → ONU注册 |
| onu.registered | onu.registered | onu.registered | onu.registered | onu.registered | 项目详情 → 项目工具 → ONU注册 |
| onu.delete | onu.delete | onu.delete | onu.delete | onu.delete | 项目详情 → 项目工具 → ONU注册 |
| onu.save | onu.save | onu.save | onu.save | onu.save | 项目详情 → 项目工具 → ONU注册 |
| onu.stop | cancel_job | cancel_job | cancel_job | cancel_job | 项目详情 → 项目工具 → ONU注册 |
| dut.telnet_query | dut.telnet.query | dut.telnet.query | dut.telnet.query | dut.telnet.query | 项目详情 → 项目工具 → DUT配置 |
| dut.telnet_enable | dut.telnet.enable | dut.telnet.enable | dut.telnet.enable | dut.telnet.enable | 项目详情 → 项目工具 → DUT配置 |
| dut.wan_query | dut.wan.query | dut.wan.query | dut.wan.query | dut.wan.query | 项目详情 → 项目工具 → DUT配置 |
| dut.wan_add | dut.wan.configure | dut.wan.configure | dut.wan.configure | dut.wan.configure | 项目详情 → 项目工具 → DUT配置 |
| dut.wan_modify | dut.wan.configure | dut.wan.configure | dut.wan.configure | dut.wan.configure | 项目详情 → 项目工具 → DUT配置 |
| dut.wan_delete | dut.wan.configure | dut.wan.configure | dut.wan.configure | dut.wan.configure | 项目详情 → 项目工具 → DUT配置 |
| dut.wifi2_query | dut.wifi_2g.query | dut.wifi_2g.query | dut.wifi_2g.query | dut.wifi_2g.query | 项目详情 → 项目工具 → DUT配置 |
| dut.wifi2_config | dut.wifi_2g.configure | dut.wifi_2g.configure | dut.wifi_2g.configure | dut.wifi_2g.configure | 项目详情 → 项目工具 → DUT配置 |
| dut.wifi5_query | dut.wifi_5g.query | dut.wifi_5g.query | dut.wifi_5g.query | dut.wifi_5g.query | 项目详情 → 项目工具 → DUT配置 |
| dut.wifi5_config | dut.wifi_5g.configure | dut.wifi_5g.configure | dut.wifi_5g.configure | dut.wifi_5g.configure | 项目详情 → 项目工具 → DUT配置 |
| dut.wifi6_query | dut.wifi_6g.query | dut.wifi_6g.query | dut.wifi_6g.query | dut.wifi_6g.query | 项目详情 → 项目工具 → DUT配置 |
| dut.wifi6_config | dut.wifi_6g.configure | dut.wifi_6g.configure | dut.wifi_6g.configure | dut.wifi_6g.configure | 项目详情 → 项目工具 → DUT配置 |
| dut.voice_query | dut.voice.query | dut.voice.query | dut.voice.query | dut.voice.query | 项目详情 → 项目工具 → DUT配置 |
| dut.voice_config | dut.voice.configure | dut.voice.configure | dut.voice.configure | dut.voice.configure | 项目详情 → 项目工具 → DUT配置 |
| dut.tr069_query | dut.tr069.query | dut.tr069.query | dut.tr069.query | dut.tr069.query | 项目详情 → 项目工具 → DUT配置 |
| dut.tr069_config | dut.tr069.configure | dut.tr069.configure | dut.tr069.configure | dut.tr069.configure | 项目详情 → 项目工具 → DUT配置 |
| dut.stop | cancel_job | cancel_job | cancel_job | cancel_job | 项目详情 → 项目工具 → DUT配置 |
| serial.open | serial.monitor.open | serial.monitor.open | serial.monitor.open | serial.monitor.open | 项目详情 → 项目工具 → 串口日志 |
| serial.close | serial.monitor.close | serial.monitor.close | serial.monitor.close | serial.monitor.close | 项目详情 → 项目工具 → 串口日志 |
| serial.send | /串口 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 项目工具 → 串口日志 |
| serial.read | read_serial_log | read_serial_log | read_serial_log | 原入口办理 | 项目详情 → 项目工具 → 串口日志 |
| serial.status | serial.status | serial.status | serial.status | serial.status | 项目详情 → 项目工具 → 串口日志 |
| serial.directory | /串口目录 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 项目工具 → 串口日志 |
| ai.profiles | ai.profiles.list | 原入口办理 | 原入口办理 | 原入口办理 | Ai助手 → 模型连接… |
| ai.source_ip | ai.source_ip.list / ai.profiles.list | 原入口办理 | 原入口办理 | 原入口办理 | Ai助手 → 模型连接… |
| ai.models_test | ai.models.query / ai.models.test | 原入口办理 | 原入口办理 | 原入口办理 | Ai助手 → 模型连接… |
| ai.conversation | 项目对话 | 项目对话 | 项目对话 | 原入口办理 | 工作台 → Ai助手 |
| ai.evidence | ai.evidence.import | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.sessions | ai.sessions.list / ai.sessions.read / ai.sessions.rename / ai.sessions.delete | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.sessions_create | ai.sessions.create | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.reports | ai.reports.list / ai.reports.read / ai.reports.rename / ai.reports.delete | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.continue_report | ai.reports.continue | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.cases | ai.cases.query / ai.cases.set_active / ai.cases.delete | ai.cases.query | ai.cases.query | ai.cases.query | 工作台 → Ai助手 |
| ai.case_confirmation | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | Ai助手 → 案例库 |
| ai.monitor | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | Ai助手 → 监控设置 |
| ai.permissions | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | Ai助手 → 会话权限 |
| remote.dingtalk | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.feishu | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.feishu_sdk_repair | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.binding_confirm | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| updates.check | updates.check | updates.check | updates.check | updates.check | 工作台 → 检查更新 |
| updates.download | updates.download | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 检查更新 |
| updates.activate | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 检查更新 |
| projects.list | project.manage.list | project.manage.list | project.manage.list | project.manage.list | 工作台 → 项目 |
| projects.create | project.manage.create | project.manage.create | project.manage.create | project.manage.create | 工作台 → 项目 |
| projects.open | project.manage.open | project.manage.open | project.manage.open | project.manage.open | 工作台 → 项目 |
| projects.save | project.manage.save | project.manage.save | project.manage.save | project.manage.save | 工作台 → 项目 |
| projects.duplicate | project.manage.duplicate | project.manage.duplicate | project.manage.duplicate | project.manage.duplicate | 工作台 → 项目 |
| projects.rename | project.manage.rename | project.manage.rename | project.manage.rename | project.manage.rename | 工作台 → 项目 |
| projects.import | project.manage.import | project.manage.import | project.manage.import | project.manage.import | 工作台 → 项目 |
| projects.close | project.manage.close | project.manage.close | project.manage.close | project.manage.close | 工作台 → 项目 |
| projects.forget | project.manage.forget | project.manage.forget | project.manage.forget | project.manage.forget | 工作台 → 项目 |
| projects.remote_scope | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 项目 |
| projects.resolve_unknown | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 项目 |
| projects.imported_connection | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 项目 |
| projects.review_interruption | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 项目 |
| ai.native_skills | 本机原生会话 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.native_skill_teaching | 本机原生会话 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.power_setup | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.workspace_chat | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| remote.platform_direct | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.feishu_notification_network | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.feishu_automatic_notifications | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| jobs.local_safe_stop | /停止任务 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 记录与交接 → 任务与日志 |
| extensions.review | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 受控扩展 |
| remote.platform_credentials | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.peer_configuration | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.peer_check | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.platform_binding | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| remote.feishu_trial | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 远程接入设置 |
| projects.model_presets | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 项目 |
| projects.test_profile | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 项目 |
| service_aging.start | service_aging.monitor | service_aging.monitor | service_aging.monitor | service_aging.monitor | 项目详情 → 全业务老化 |
| service_aging.record | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 全业务老化 |
| service_aging.history | service_aging.history.read / project.manage.export | project.manage.export | project.manage.export | project.manage.export | 项目详情 → 全业务老化 |
| service_aging.channel_evidence | 按 DUT 查询证据 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 全业务老化 |
| service_aging.incident_review | 按批次核对掉线 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 全业务老化 |
| ai.zcode_connection | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | Ai助手 → 模型连接… |
| ai.chat_targets | ai.sessions.targets | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.chat_operator | /业务目录 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → Ai助手 |
| ai.native_business | device.version / firmware.upgrade / power.on / power.off / aging.start / pipeline.start / pretest.start / parameters.write | device.version / firmware.upgrade / power.on / power.off / aging.start / pipeline.start / pretest.start / parameters.write | device.version / firmware.upgrade / power.on / power.off / aging.start / pipeline.start / pretest.start / parameters.write | device.version / firmware.upgrade / power.on / power.off / aging.start / pipeline.start / pretest.start / parameters.write | 工作台 → Ai助手 |
| history.power_rounds | power.rounds.read | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 记录与交接 → 任务与日志 |
| history.material_summary | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 记录与交接 → 任务与日志 |
| history.material_report_save | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 记录与交接 → 任务与日志 |
| history.material_reports | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 项目详情 → 记录与交接 → 任务与日志 |
| independent_tools.configure | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 设备工具 |
| projects.configuration | project.configuration.read | project.configuration.read | project.configuration.read | project.configuration.read | 工作台 → 项目 |
| projects.layout_migration | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 项目 |
| projects.recycle | 原入口办理 | 原入口办理 | 原入口办理 | 原入口办理 | 工作台 → 项目 |
