"""Controlled adapters to existing power, pipeline, pretest and DUT services.

No device commands or test verdict logic live here. The pipeline projection owns
only data and events; it is intentionally not a Tk application or GUI callback.
"""
from contextlib import nullcontext
from dataclasses import asdict, fields, is_dataclass, MISSING, replace
from pathlib import Path
import json
import re
import threading
import time


from line_check_assistant.config_store import ChannelConfig
from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettings
from line_check_assistant.onu_registration_store import OnuRegistrationConfig
from line_check_assistant.paths import resolve_config_dir
from line_check_assistant.test_item_config_store import TestItemConfigStore
from line_check_assistant.network_ops import adapter_alias_from_display
from src.models.ai_session_scope import dut_label
from src.models.capabilities import CapabilitySpec, CapabilityError, object_schema, fingerprint
from src.models.dut_config_models import (DUT_WIFI_BANDS, DutTelnetEnableRequest, DutAdvancedConfigRequest, DutWanSettings,
    DutVoiceSettings, DutTr069Settings, DutWifiSettings, DutWifiRadioSettings)
from src.models.dut_wifi_6g import SECURITY_6G, validate_6g_target
from src.models.serial_models import SerialSettings
from src.services.pipeline_orchestrator import PipelineContext, PipelineOrchestrator, PipelineError
from src.services.physical_resource_guards import PowerAdmissionError
from src.services.power_on_service import turn_on_selected_channels, turn_off_selected_channels
from src.services.device_project_info_service import DeviceProjectInfoQueryRequest, query_device_project_info
from src.services.test_item_pretest_service import prepare_pretest_request, run_pretest
from src.services.dut_config_service import run_dut_telnet_enable_batch
from src.services.dut_wan_query_service import run_dut_wan_query_batch
from src.services.dut_status_query_service import run_dut_status_query_batch
from src.services.dut_advanced_config_service import (build_dut_wifi_settings_sequence, run_dut_advanced_config_batch,
    validate_dut_advanced_request, validate_wifi_settings, wifi_channel_result, wifi_channel_result_message,
    WIFI_CHANNEL_ASSIGNMENTS_SCHEMA)
from src.models.power_channel_mapping import index_power_bindings, resolve_power_bindings
from src.services.power_on_service import set_mapped_channels_power
from src.services.project_power_plan import check_project_power_plan, check_project_power_resume
from src.services.project_profile_store import project_profile_digest, read_project_profile
from src.services.project_store import configuration_digest


# The original orchestrator wraps both a negative test verdict and a graceful
# stop receipt in PipelineError. Keep unrelated failures and forcibly terminated
# workers distinguishable even when the operator requested a stop.
_POWER_STOP_ERRORS = frozenset('子任务 legacy_power_test 失败:' + detail for detail in (
    '开关机版本预检已停止，未启动开关机测试',
    '开关机测试已停止，未启动开关机测试',
    '用户已停止初始化断电，未启动开关机测试',
    '用户已停止执行开关机测试',
))


CHANNEL_PROPERTIES = {"channel_ids": dict(type="array", minItems=1, maxItems=16, uniqueItems=True,
    items=dict(type="integer", minimum=1, maximum=16))}


def settings_schema(model):
    properties = {}
    for item in fields(model):
        if item.name.startswith("supported_") or item.name in ("wifi_6g_info", "wifi_info", "original"):
            continue  # Device-reported support lists are never supplied by the model.
        value = item.default if item.default is not MISSING else ""
        if item.name == "peer_radio":
            properties[item.name] = settings_schema(DutWifiRadioSettings)
        elif isinstance(value, bool):
            properties[item.name] = dict(type="boolean")
        elif isinstance(value, int):
            properties[item.name] = dict(type="integer")
        elif isinstance(value, tuple):
            properties[item.name] = dict(type="array", maxItems=64, items=dict(type="string", maxLength=500))
        else:
            properties[item.name] = dict(type="string", maxLength=4096)
    return object_schema(properties)


def merge_live_wan_settings(requests, changes, reads):
    """The device expects a complete WAN form even for a one-field modification."""
    index = changes.get('connection_index', '').split('_', 1)[0]
    if changes.get('operation') != 'modify' or not index.isdigit():
        raise CapabilityError('invalid_parameters', '按字段修改 WAN 需要有效的连接编号。')
    result = []
    by_request = {row.request: row for row in reads if row.ok}
    for request in requests:
        row = by_request.get(request)
        matches = [item for item in row.connections if item.index == index] if row else []
        if len(matches) != 1:
            raise CapabilityError('wan_readback', f'{request.channel} 无法唯一核实 WAN 连接 {index}，未修改。')
        current = asdict(matches[0])
        del current['name'], current['index']
        current.update(changes)
        if current['nat_enabled'] is None:
            raise CapabilityError('wan_readback', f'{request.channel} 未读到 NAT 状态，请明确该值。')
        if current['access_type'] == 'PPPoE' and re.fullmatch(r'[*•]+', current['pppoe_password']):
            raise CapabilityError('wan_readback', f'{request.channel} PPPoE 密码已遮盖，无法沿用。')
        result.append(DutAdvancedConfigRequest(**asdict(request), feature='wan', settings=DutWanSettings(**current)))
    return result


def _wifi_6g_requests(requests, reads, arguments):
    """Keep each target's own unchanged fields, including its private key."""
    changes = arguments["settings"]
    index = changes.get("ssid_index", "1")
    if not changes.keys() - {"band", "ssid_index"}:
        raise CapabilityError("invalid_parameters", "请明确要修改的 6G WiFi 参数")
    if len(reads) != len(requests):
        raise CapabilityError("query_incomplete", "6G WiFi 查询结果不完整，未下发配置")
    targets = []
    for request, row in zip(requests, reads):
        current = row.settings
        if (row.request != request or not row.ok or row.feature != "wifi_6g"
                or not isinstance(current, DutWifiSettings) or current.band != "6G" or current.ssid_index != index):
            raise CapabilityError("query_incomplete", f"{request.channel} 未能核实 6G WiFi，整批未下发配置")
        # Raw support lists can omit the current value (e.g. 'auto'). The
        # shared 6G validator below uses the same choices as the editor.
        editable = {k: v for k, v in asdict(current).items()
                    if not k.startswith("supported_") and k not in ("wifi_6g_info", "wifi_info")}
        expected = DutWifiSettings(**dict(editable, **changes))
        if expected.security_mode == "OWE":
            if changes.get("password"):
                raise CapabilityError("invalid_parameters", "OWE 模式无需提供 WiFi 密码")
            expected = replace(expected, password="")
        elif "password" not in changes and (current.security_mode != expected.security_mode
                                             or not current.password.strip("*•●")):
            raise CapabilityError("invalid_parameters", f"{request.channel} 无法沿用原密码，请明确新密码")
        targets.append(DutAdvancedConfigRequest(**asdict(request), feature="wifi_6g", settings=expected))
    if arguments.get("increment_ssid"):
        if not changes.get("ssid"):
            raise CapabilityError("invalid_parameters", "启用 SSID 递增时请明确起始 WiFi 名称")
        names = build_dut_wifi_settings_sequence(targets[0].settings, len(targets), increment_enabled=True,
                                                increment_segment=arguments.get("ssid_increment_segment"))
        targets = [replace(item, settings=replace(item.settings, ssid=name.ssid))
                   for item, name in zip(targets, names)]
    for item, row in zip(targets, reads):
        errors = validate_dut_advanced_request(item) + validate_6g_target(item.settings, row.settings)
        if errors:
            raise CapabilityError("invalid_parameters", item.channel + "：" + "；".join(errors))
    return targets


def _run_wifi(context, requests, arguments, feature, query, *, channel_write=None):
    """Run WiFi in the admitted job. Only redacted projections enter the job store."""
    band = DUT_WIFI_BANDS[feature]
    settings = arguments.get("settings", {})
    index = arguments.get("ssid_index", "1") if query else settings.get("ssid_index", "1")
    secrets = {requests[0].password, settings.get("password", "")}

    def clean(line):
        text = str(line)
        # Raw UBUS responses can contain keys that were not in the request.
        if "RX UBUS" in text:
            text = text.partition("：")[0] + "（已接收）"
        text = re.sub(r'''(?i)(['"]?(?:password|X_SDMC_Key|KeyPassphrase|PreSharedKey)['"]?\s*[:=]\s*).*''',
                      r'\1<已隐藏>', text, flags=re.DOTALL)
        for secret in sorted(filter(None, secrets), key=len, reverse=True):
            text = text.replace(secret, "<已隐藏>")
        return text

    def output(line):
        context.event("dut", clean(line))

    kwargs = dict(max_workers=arguments.get("parallel_count", 1), stop_event=context.stop.event, on_output=output)
    try:
        if query or (feature == "wifi_6g" and channel_write is None):
            output(f"只读查询 {band} WiFi，SSID 索引 {index}")
            rows = run_dut_status_query_batch(requests, feature, ssid_index=index, **kwargs)
            secrets.update(row.settings.password for row in rows if isinstance(row.settings, DutWifiSettings))
        if not query:
            context.stop.checkpoint()
            if channel_write is not None:
                sequence, fields = channel_write
                targets = tuple(DutAdvancedConfigRequest(**asdict(request), feature=feature, settings=expected,
                    write_fields=fields) for request, expected in zip(requests, sequence))
            elif feature == "wifi_6g":
                targets = _wifi_6g_requests(requests, rows, arguments)
            else:
                from src.services.qt_dut_wifi import wifi_editor_settings
                # Do not turn absent fields into dataclass defaults. Each DUT
                # checks its retained settings in its own bound session before set.
                expected, write_fields = wifi_editor_settings(settings, band, index)
                targets = [DutAdvancedConfigRequest(**asdict(r), feature=feature, settings=expected,
                                                    write_fields=write_fields) for r in requests]
                errors = dict.fromkeys(e for item in targets for e in validate_dut_advanced_request(item))
                if errors:
                    raise CapabilityError("invalid_parameters", "；".join(errors))
                output(f"{band} WiFi 仅下发已指定的 {len(write_fields)} 项参数，写入前逐台复核能力")
            for item in targets:
                if channel_write is not None:
                    text = f'{band} 信道 {item.settings.channel}'
                    if 'peer_channel' in item.write_fields:
                        peer = item.settings.peer_radio
                        text += f' · {peer.band} 信道 {peer.channel}'
                    context.event('dut', f'信道分配 {item.channel} / {item.vlan} → {text}')
                if item.settings.ssid:
                    output(f"{band} WiFi {item.channel} / {item.vlan} → SSID={item.settings.ssid}")
            context.stop.checkpoint()
            context.dispatched = True
            rows = run_dut_advanced_config_batch(targets,
                shared_wifi_settle=bool((channel_write or arguments.get("increment_ssid")) and len(targets) > 1), **kwargs)
    except Exception as exc:
        context.stop.checkpoint()
        raise CapabilityError(feature + "_failed", clean(exc)) from None
    items = []
    for channel, row in zip(arguments["channel_ids"], rows):
        item = dict(channel=channel, ok=row.ok, stage=row.stage, message=clean(row.message))
        if query and row.ok and isinstance(row.settings, DutWifiSettings):
            item["settings"] = asdict(row.settings)
            item["settings"].pop("password")
        elif channel_write is not None:
            item.update(wifi_channel_result(row))
            item['message'] = wifi_channel_result_message(item['message'], item)
            if row.ok and row.request.settings.ssid:
                item['ssid'] = row.request.settings.ssid
            context.event('dut_item', f'{row.request.channel} · {item["message"]}', channel=channel)
        elif not query and row.ok and row.request.settings.ssid:
            item["ssid"] = row.request.settings.ssid
        items.append(item)
    ok = len(rows) == len(requests) and all(row.ok for row in rows)
    state = "stopped" if context.stop.is_set() else "succeeded" if ok else "failed" if query else "unknown"
    return dict(ok=ok and state == "succeeded", state=state, items=items)


class PipelineProjection:
    """Data-only implementation of the existing orchestrator's application protocol."""
    def __init__(self, context, channels, manager, log_directory, *, serial_prestart=None, notices=None):
        self.context, self.channels, self.manager = context, channels, manager
        self.log_directory = Path(log_directory)
        self.power_test_resume_session = None
        self.monitors = []
        self.serial_prestart = serial_prestart
        self.notices = notices

    def _open_pipeline_serial_logs(self):
        if self.serial_prestart is not None:
            return self.serial_prestart(self.context, self.channels, self.log_directory)
        self.log_directory.mkdir(parents=True, exist_ok=True)
        for channel in self.channels:
            port = channel.serial_port
            if not port:
                from src.core.serial_transport import vlan_to_serial_port
                port = vlan_to_serial_port(channel.vlan_name.lower())
            owner = "business-log:" + self.context.job_id + ":" + channel.section
            self.manager.acquire_monitor(owner, SerialSettings(port),
                self.log_directory / (channel.vlan_name.lower() + "_" + self.context.job_id[:8] + ".log"))
            self.monitors.append((owner, port))

    def _reset_power_test_channel_states(self, numbers):
        self.context.event("aging", "初始化目标通道：" + ",".join(map(str, numbers)))

    def _set_power_test_progress(self, completed, total):
        self.context.event("aging", json.dumps(dict(completed=completed, total=total)))

    def _set_power_test_channel_state(self, channel, status, detail):
        self.context.event("aging", json.dumps(dict(channel=channel, status=status, detail=detail), ensure_ascii=False))

    def _record_power_test_channel_history(self, channel, cycle, status, detail):
        self.context.event("history", json.dumps(dict(channel=channel, cycle=cycle, status=status, detail=detail), ensure_ascii=False))
        if self.notices and status == 'retry':
            self.notices.observe('retry', channel, cycle, detail)

    def _notify_terminal_power_failure(self, channel, cycle):
        if self.notices:
            self.notices.observe('failure', channel, cycle)

    def _set_power_test_channel_progress(self, channel, completed, total, stage):
        self.context.event("aging", json.dumps(dict(channel=channel, completed=completed, total=total, stage=stage), ensure_ascii=False))

    def close(self):
        for owner, port in self.monitors:
            self.manager.release(owner, port)
        self.monitors.clear()


class DeviceCapabilities:
    def __init__(self, service, tool_root):
        self.service, self.root = service, Path(tool_root)
        self.config_path = resolve_config_dir(self.root) / "test_project_config.ini"
        self.pipeline_factory = PipelineOrchestrator
        self.latest_aging = None
        self.gui_pipeline_serial_prestart = None
        self.gui_diagnostic_observer = None
        self.gui_pipeline_power_scope = None
        self.gui_batch_workspace = None
        self.use_command_checks = False
        self.current_property_rules = False
        self.gui_batch_feishu_notify = None
        self.gui_batch_feishu_blocked = lambda: False
        self._register()

    def _add(self, identifier, name, handler, properties=None, risk="dangerous"):
        required = ["channel_ids"] + (["settings"] if identifier.endswith(".configure") else
            ["tasks"] if identifier == "pipeline.start" else ["parent_job_id"] if identifier == "aging.resume" else [])
        schema = object_schema(dict(CHANNEL_PROPERTIES, **(properties or {})), required)
        self.service.registry.register(CapabilitySpec(identifier, name, name + "；直接调用现有业务服务，异步返回任务编号。",
            schema, handler, risk=risk, execution_mode="job", resource_requirements=("device-business",), cancellation="cooperative"))

    def _register(self):
        from src.services.power_setup_plan import NOTICE_SCHEMA
        self._add("power.on", "自动上电", lambda a, auth: self._power(a, auth, True))
        self._add("power.off", "自动下电", lambda a, auth: self._power(a, auth, False))
        self._add("network.line_check", "环境线路检查", lambda a, auth: self._pipeline(a, auth, ("env_check",)), risk="modify")
        self._add("aging.start", "启动老化/开关机测试", lambda a, auth: self._pipeline(a, auth, ("legacy_power_test",)))
        self._add("pipeline.start", "执行所选三项全流程", self._pipeline_start, {
            "tasks": dict(type="array", minItems=1, maxItems=3, uniqueItems=True,
                          items=dict(type="string", enum=["env_check", "serial_terminal", "legacy_power_test"])),
            "batch_notice": object_schema(dict(NOTICE_SCHEMA['properties'], target=dict(type='string', maxLength=64)),
                                          (*NOTICE_SCHEMA['required'], 'target'))})
        self._add("aging.resume", "失败轮次续跑", self._resume, {"parent_job_id": dict(type="string", minLength=1)})
        # The requested values are read-only. Login can execute a configured
        # post-login command, so the existing action approval still applies.
        self._add("device.version", "查询当前样机版本", self._version, risk="active_read")
        self._add("pretest.start", "执行已配置预备测试命令", self._pretest)
        self._add("dut.telnet.enable", "开启DUT Telnet", lambda a, auth: self._dut(a, auth, "telnet", False))
        self._add("dut.wan.query", "查询DUT WAN", lambda a, auth: self._dut(a, auth, "wan", True), risk="modify")
        for feature, model in (("wan", DutWanSettings), ("voice", DutVoiceSettings), ("tr069", DutTr069Settings),
                               ("wifi_2g", DutWifiSettings), ("wifi_5g", DutWifiSettings)):
            self._add("dut." + feature + ".configure", "配置DUT " + feature,
                lambda a, auth, f=feature: self._dut(a, auth, f, False),
                {"settings": settings_schema(model), "parallel_count": dict(type="integer", minimum=1, maximum=8),
                 **({"channel_assignments": WIFI_CHANNEL_ASSIGNMENTS_SCHEMA} if feature in DUT_WIFI_BANDS else {}),
                 **({"preserve_existing": dict(type="boolean")} if feature == "wan" else {})})
        for feature in ("telnet", "voice", "tr069", "wifi_2g", "wifi_5g"):
            self._add("dut." + feature + ".query", "查询DUT " + feature,
                lambda a, auth, f=feature: self._dut(a, auth, f, True),
                {"line_index": dict(type="string", minLength=1), "ssid_index": dict(type="string", minLength=1)}, risk="modify")
        wifi_index = dict(type="string", enum=[str(i) for i in range(1, 9)])
        parallel = dict(type="integer", minimum=1, maximum=8)
        wifi_fields = settings_schema(DutWifiSettings)["properties"]
        del wifi_fields["dual_band_enabled"], wifi_fields["peer_radio"]
        wifi_fields.update(band=dict(type="string", enum=["6G"]), ssid_index=wifi_index,
                           security_mode=dict(type="string", enum=list(SECURITY_6G)))
        self._add("dut.wifi_6g.query", "查询 DUT 6G WiFi", lambda a, auth: self._dut(a, auth, "wifi_6g", True),
                  dict(ssid_index=wifi_index, parallel_count=parallel), risk="modify")
        self._add("dut.wifi_6g.configure", "配置 DUT 6G WiFi，自动先查询并保留未指定参数。聊天请省略密码，修改密码请使用本机 DUT 配置",
                  lambda a, auth: self._dut(a, auth, "wifi_6g", False),
                  dict(settings=object_schema(wifi_fields), parallel_count=parallel, increment_ssid=dict(type="boolean"),
                       ssid_increment_segment=dict(type="integer", minimum=1),
                       channel_assignments=WIFI_CHANNEL_ASSIGNMENTS_SCHEMA))

    def selected(self, arguments, authority, snapshot=None):
        authority.check(arguments["channel_ids"])
        snapshot = snapshot or self.service.snapshot()
        indexed = {int(c["section"].split("_")[-1]): c for c in snapshot["channels"]}
        result = []
        for number in arguments["channel_ids"]:
            item = indexed.get(number)
            if not item or not item.get("enabled", True):
                raise CapabilityError("invalid_target", "目标通道不存在或未启用")
            result.append(ChannelConfig(**item))
        return snapshot, result

    def _job(self, identifier, arguments, authority, run, *, recorded_extra=None, precheck=lambda: None,
             power_test=False, verified_resources=None):
        snapshot, channels = self.selected(arguments, authority)
        project = self.service.project_context
        resume = identifier == 'aging.resume'
        profile = (read_project_profile(project.saved_root / 'Auto_power_on_off_tool/config')
                   if project is not None and (power_test or resume or identifier == 'property.editor.capture') else None)
        parent = (self.latest_aging[2] if resume and self.latest_aging and
                  self.latest_aging[:2] == (arguments['parent_job_id'], authority.principal) else None)
        local_confirmation = authority.source == 'gui' and authority.approved
        verified_chat_plan = authority.source == 'local' and authority.verified_power_plan
        enabled_only = bool(profile and identifier == 'aging.start' and (local_confirmation or verified_chat_plan))
        approved_digest = configuration_digest(project.saved_root / 'Auto_power_on_off_tool/config') if enabled_only else None

        def check_plan(current_snapshot, current, root=None):
            if power_test:
                check_project_power_plan(project, current, config_root=root, expected_profile=profile,
                                         enabled_only=enabled_only)
                if project is not None:
                    from src.services.property_consistency_run import check_pretest_baselines
                    directory = (root or project.saved_root) / 'Auto_power_on_off_tool/config'
                    try:
                        check_pretest_baselines(project.identity.project_id, project.history, directory,
                            arguments['channel_ids'], current_rules=self.current_property_rules)
                        if self.use_command_checks:
                            from src.services.command_check_service import enabled_checks, resolve_command_dut_channels
                            resolve_command_dut_channels(directory, enabled_checks(directory))
                    except (OSError, ValueError) as error:
                        raise CapabilityError('configuration_incomplete', str(error)) from None
                if enabled_only:
                    directory = (root or project.saved_root) / 'Auto_power_on_off_tool/config'
                    if configuration_digest(directory) != approved_digest:
                        raise CapabilityError('configuration_changed', '开关机配置与已确认的快照不一致，请重新确认')
            elif resume:
                if profile and (not self.latest_aging or self.latest_aging[2] is not parent):
                    raise CapabilityError('resume_unavailable', '可续跑的原批次已变化，请重新确认')
                check_project_power_resume(project, parent, profile, current,
                                           current_snapshot.get('power_serial_port', ''), config_root=root,
                                           local_confirmation=local_confirmation)
                if parent is not None:
                    original = getattr(parent.power_test_resume_session.request, 'power_bindings', ())
                    if original:
                        requested = set(arguments['channel_ids'])
                        actual = resolve_power_bindings([ChannelConfig(**row) for row in current_snapshot['channels']],
                                                        current_snapshot.get('power_serial_port', ''))
                        if {b for b in original if b.project_channel in requested} != {b for b in actual if b.project_channel in requested}:
                            raise CapabilityError('target_changed', '续跑电源与原批次映射不一致')
        def identity(current_snapshot, current_channels):
            return fingerprint(dict(channels=[asdict(c) for c in current_channels],
                power=current_snapshot.get('power_serial_port', ''),
                power_rows=[(c['section'], c.get('enabled'), c.get('power_com'), c.get('power_channel'))
                            for c in current_snapshot['channels']],
                profile=current_snapshot.get('upgrade_settings', {})))
        binding = identity(snapshot, channels)
        from src.services.line_check_resources import (
            channel_resource_keys, power_resource_keys, verify_line_check,
        )
        from src.services.workspace_resources import WorkspaceResources
        coordinator = self.service.resources.coordinator
        line_keys = ()
        if (identifier == 'network.line_check' and authority.source == 'gui' and project is not None
                and isinstance(coordinator, WorkspaceResources)):
            aliases = dict(coordinator.aliases)
            line_keys = verify_line_check(project, channels, coordinator, aliases)

        def recheck():
            current_snapshot, current = self.selected(arguments, authority)
            if identity(current_snapshot, current) != binding:
                raise CapabilityError("target_changed", "准入前目标通道配置已变化")
            check_plan(current_snapshot, current)
            if line_keys:
                if set(verify_line_check(project, current, coordinator, aliases)) != set(line_keys):
                    raise CapabilityError('target_changed', '环境检查网卡地址已变化，请重新确认')
                self.service.emit('[环境检查] 已锁定全部通道资源，准备检查')
            precheck()
        resources = ["device-business", *line_keys]
        if verified_resources is not None:
            resources.extend(verified_resources)
        else:
            resources.extend("channel:" + str(number) for number in arguments['channel_ids'])
            if not line_keys:
                overrides = authority.version_inputs if identifier == 'device.version' else None
                serial_only = identifier == 'pipeline.start' and set(arguments.get('tasks', ())) == {'serial_terminal'}
                resources.extend(channel_resource_keys(self.service.jobs.project_context, channels, profile=profile,
                    serial_only=serial_only, factory=identifier == 'parameters.write', overrides=overrides))
        if power_test or resume or identifier.startswith('power.'):
            resources.extend(power_resource_keys(project, coordinator, snapshot, arguments['channel_ids']))
        if power_test or resume:
            if resume and parent is not None:
                session = parent.power_test_resume_session
                wifi_enabled = bool(getattr(getattr(session, 'request', None), 'connect_wifi_enable', False))
            elif power_test:
                from src.services.project_execution import power_test_needs_wifi
                wifi_enabled = power_test_needs_wifi(self.config_path.parent, channels)
            else:
                wifi_enabled = bool(TestItemConfigStore(self.config_path).load().connect_wifi.enable)
            if wifi_enabled:
                resources.append('wifi:host')
        def run_admitted(context):
            root = getattr(context, 'configuration_root', None)
            check_plan(snapshot, channels, root)
            if power_test and profile:
                context.power_enabled_only = enabled_only
                context.power_profile_digest = project_profile_digest(profile)
                context.power_serial_port = snapshot.get('power_serial_port', '')
                context.power_config_digest = configuration_digest(root / 'Auto_power_on_off_tool/config')
            if power_test and project is not None and root is not None:
                from src.models.property_consistency import FILE_NAME as PROPERTY_CONFIG
                directory = root / 'Auto_power_on_off_tool/config'
                if (directory / PROPERTY_CONFIG).exists():
                    from src.services.property_consistency_config import load_property_settings
                    try:
                        enabled = load_property_settings(directory, current_rules=self.current_property_rules)['enabled']
                    except (OSError, ValueError):
                        context.event('pipeline', '[属性一致性] UNKNOWN · configuration_unavailable')
                        enabled = False
                    if enabled:
                        from src.services.property_consistency_run import PropertyRunSource
                        context.property_run_source = PropertyRunSource(project.identity.project_id, context.job_id,
                            project.history, tuple(sorted({key.casefold() for key in resources if key.startswith('adapter:')})),
                            current_rules=self.current_property_rules)
            if power_test and 'wifi:host' not in resources:
                from src.services.project_execution import power_test_needs_wifi
                root = getattr(context, 'configuration_root', self.root)
                if power_test_needs_wifi(resolve_config_dir(root), channels):
                    raise CapabilityError('configuration_changed', '挂测方案的无线资源已变化，请重新确认')
            return run(context, snapshot, channels)
        request = dict(arguments, **(recorded_extra or {}), target_binding=binding)
        if identifier in ("dut.wifi_2g.configure", "dut.wifi_5g.configure", "dut.wifi_6g.configure"):
            # A changed private key must not reuse a prior job for the same operation.
            request["target_binding"] = fingerprint((binding, arguments["settings"]))
            request["settings"] = {key: value for key, value in arguments["settings"].items() if key != "password"}
        if profile:
            request['project_profile_digest'] = project_profile_digest(profile)
        return self.service.jobs.start(identifier, request, authority, resources,
            run_admitted, recheck=recheck,
            risk=self.service.registry.get(identifier).risk)

    def _power(self, arguments, authority, enabled):
        def run(context, snapshot, channels):
            rows = [ChannelConfig(**row) for row in snapshot['channels']]
            indexed = index_power_bindings(resolve_power_bindings(rows, snapshot.get('power_serial_port', '')))
            mappings = tuple(indexed[number] for number in arguments['channel_ids'] if number in indexed)
            if not mappings:
                raise CapabilityError("missing_power_port", "未配置程控电源COM，不会自动选择")
            context.stop.checkpoint()
            context.event("power", "按现有电源业务执行明确目标")
            def mark_write_attempt():
                if not context.dispatched:
                    context.event('power', '开始写入程控电源指令', dispatched=True)
            # Complete an admitted power sequence; do not kill a half-finished combination.
            options = dict(on_output=lambda line: context.event('power', line), on_write_attempt=mark_write_attempt,
                           stopped=context.stop.is_set)
            if any(row.power_com is not None or row.power_channel is not None for row in rows):
                result = set_mapped_channels_power(mappings, powered_on=enabled, **options)
            else:
                result = (turn_on_selected_channels if enabled else turn_off_selected_channels)(
                    snapshot['power_serial_port'], arguments['channel_ids'], **options)
            state = 'succeeded' if result.ok else 'unknown' if context.dispatched else 'stopped' if context.stop.is_set() else 'failed'
            return dict(ok=result.ok, state=state, message=result.message)
        return self._job("power.on" if enabled else "power.off", arguments, authority, run)

    def _pipeline_start(self, arguments, authority):
        if "tasks" not in arguments:
            raise CapabilityError("invalid_parameters", "必须明确全流程子任务，不能默认开启全部")
        if 'batch_notice' in arguments and (not self.gui_batch_workspace or authority.source != 'gui'
                                            or set(arguments['tasks']) != {'env_check', 'legacy_power_test'}):
            raise CapabilityError('source_forbidden', '批次推送仅可由本机挂测准备确认入口设置')
        return self._pipeline(arguments, authority, arguments["tasks"])

    def _pipeline(self, arguments, authority, tasks):
        identifier = "aging.start" if tasks == ("legacy_power_test",) else "network.line_check" if tasks == ("env_check",) else "pipeline.start"
        def run(context, snapshot, channels):
            policy = arguments.get('batch_notice')
            notifier = None
            if policy and (policy['retry'] or policy['failure']):
                from src.services.batch_power_notifications import BatchPowerNotifications
                notifier = BatchPowerNotifications(self.gui_batch_workspace,
                    Path(context.configuration_root) / 'Auto_power_on_off_tool/config', policy, context.job_id,
                    lambda message: self.service.emit('[挂测通知] ' + message),
                    blocked=self.gui_batch_feishu_blocked, feishu_notify=self.gui_batch_feishu_notify)
            projection = PipelineProjection(context, channels, self.service.manager,
                snapshot.get("serial_log_dir") or self.service.jobs.directory / "serial",
                serial_prestart=self.gui_pipeline_serial_prestart if authority.source == "gui" else None,
                notices=notifier)
            observing_run = None
            if authority.source == "gui" and self.gui_diagnostic_observer is not None:
                observer = self.gui_diagnostic_observer
                def observe(message):
                    nonlocal observing_run
                    if message.get('type') == 'diagnostic_start':
                        from src.services.project_profile_store import read_project_profile
                        try:
                            profile = read_project_profile(Path(getattr(context, 'configuration_root', self.root)) / 'Auto_power_on_off_tool/config') or {}
                        except (OSError, ValueError):
                            profile = {}
                        scope = {k: profile.get(k, '') for k in ('software_platform', 'model', 'software_version', 'test_type')}
                        scope['dut_firmware'] = {str(row['channel']): row['target_firmware']
                            for row in profile.get('duts', ()) if row.get('channel') and row.get('target_firmware')}
                        observing_run = message.get('run_id')
                        message = dict(message, job_owner=context.job_id, diagnostic_scope=scope)
                    elif message.get('type') in ('diagnostic_stop', 'diagnostic_end'):
                        observing_run = None
                    observer(message)
                projection._observe_ai_power_event = observe
            config = PipelineContext(projection, channels, SampleUpgradeSettings(**snapshot["upgrade_settings"]),
                OnuRegistrationConfig(), legacy_tool_root=getattr(context, 'configuration_root', self.root) / "Auto_power_on_off_tool", stop_event=context.stop.event,
                allow_independent_power=True)
            config.property_source = getattr(context, 'property_run_source', None)
            config.use_command_checks = self.use_command_checks
            config.suppress_legacy_push = policy is not None
            if 'legacy_power_test' in tasks:
                leases = self.service.resources
                from src.services.workspace_resources import power_registration_enabled
                if leases.coordinator is not None or leases.fence is not None:
                    config.power_resource_owner = (leases.coordinator or leases.fence, context.job_id)
                config.shared_power = bool(leases.coordinator is not None and leases.coordinator.automatic_recovery
                                           and self.service.project_context is not None and power_registration_enabled(
                                               self.service.project_context.saved_root / 'Auto_power_on_off_tool/config'))
            try:
                context.event("pipeline", "复用原编排器，保留版本预检/WiFi/停止/测试判据", dispatched=True)
                hold = self.gui_pipeline_power_scope if authority.source == "gui" and "legacy_power_test" in tasks else None
                with hold(projection) if hold is not None else nullcontext():
                    results = self.pipeline_factory(config, lambda line: context.event("pipeline", line)).run(set(tasks))
                    stopped = context.stop.is_set()
                if projection.power_test_resume_session is not None:
                    self.latest_aging = (context.job_id, authority.principal, projection)
                if notifier and not stopped and any(not row.ok for row in results):
                    notifier.observe('failure')
                return dict(ok=all(r.ok for r in results) and not stopped,
                            state="stopped" if stopped else "succeeded" if all(r.ok for r in results) else "failed",
                            items=[asdict(r) for r in results])
            except (PowerAdmissionError, PipelineError) as exc:
                if projection.power_test_resume_session is not None:
                    self.latest_aging = (context.job_id, authority.principal, projection)
                error = str(exc)
                stopped = context.stop.is_set() and error in _POWER_STOP_ERRORS
                if notifier and not stopped:
                    notifier.observe('failure')
                return dict(ok=False, state="stopped" if stopped else "failed", error=error)
            finally:
                if observing_run:
                    observe(dict(type='diagnostic_stop' if context.stop.is_set() else 'diagnostic_end', run_id=observing_run))
                projection.close()
                if notifier:
                    notifier.close()
        return self._job(identifier, arguments, authority, run, power_test='legacy_power_test' in tasks)

    def _resume(self, arguments, authority):
        parent = arguments.get("parent_job_id")
        if not self.latest_aging or self.latest_aging[:2] != (parent, authority.principal):
            raise CapabilityError("resume_unavailable", "仅当前进程最近原批次的同身份任务可续跑；重启不自动恢复")
        session = self.latest_aging[2].power_test_resume_session
        for number in arguments["channel_ids"]:
            if not session.can_resume(number):
                raise CapabilityError("resume_unavailable", f"通道{number}当前不满足原失败续跑条件")
        def run(context, snapshot, channels):
            for number in arguments["channel_ids"]:
                if not session.submit(number):
                    raise CapabilityError("resume_unavailable", "续跑状态已变化，未重复启动")
            while session.is_recovering:
                if context.stop.is_set():
                    session.stop()
                time.sleep(.05)
            return dict(ok=all(c not in session.failed for c in arguments["channel_ids"]),
                        state="stopped" if context.stop.is_set() else "failed" if any(c in session.failed for c in arguments["channel_ids"]) else "succeeded")
        return self._job("aging.resume", arguments, authority, run)

    def _version(self, arguments, authority):
        from src.services.version_connection_inputs import required_inputs
        def check_endpoints(channels, telnet):
            missing = required_inputs(channels, telnet, authority.version_inputs)
            if missing:
                raise CapabilityError("missing_input", "请补充" + "、".join(missing.values()) + "。", dispatched=False)
            expected = {row[0]: row[1:] for row in authority.target_endpoints}
            if expected and any(expected.get(int(c.section.rsplit('_', 1)[1])) !=
                                (c.network_card_ip, c.device_manage_ip, int(telnet.port or 23)) for c in channels):
                raise CapabilityError("target_changed", "版本查询端点与原会话快照不一致，未下发")
        def precheck():
            _, channels = self.selected(arguments, authority)
            check_endpoints(channels, TestItemConfigStore(self.config_path).load(required=True).telnet)
        precheck()
        def run(context, snapshot, channels):
            config = TestItemConfigStore(self.config_path).load(required=True)
            check_endpoints(channels, config.telnet)
            values = []
            halted = ""
            for channel in channels:
                saved_channel = channel
                telnet = config.telnet
                if authority.version_inputs:
                    number = int(channel.section.rsplit('_', 1)[1])
                    channel, telnet = authority.version_inputs.effective(number, saved_channel, telnet)
                row = dict(channel=channel.section, bind_ip=channel.network_card_ip,
                           device_host=channel.device_manage_ip)
                if not halted and context.stop.is_set():
                    halted = "业务已请求停止"
                if not halted:
                    try:
                        current, selected = self.selected(arguments, authority)
                        if (selected != channels or current.get('upgrade_settings') != snapshot.get('upgrade_settings')
                                or TestItemConfigStore(self.config_path).load(required=True).telnet != config.telnet):
                            halted = "目标或登录配置已变化"
                    except Exception as exc:
                        halted = "无法复核目标配置：" + str(exc)
                if halted:
                    row.update(status="not_executed", error=halted)
                else:
                    try:
                        value = query_device_project_info(DeviceProjectInfoQueryRequest(channel.network_card_ip,
                            channel.device_manage_ip, telnet), emit=lambda line: context.event("version", line))
                        row.update(asdict(value), status="succeeded")
                    except Exception as exc:
                        row.update(status="failed", error=str(exc))
                        if isinstance(exc, TimeoutError) or (type(exc) is RuntimeError and
                                str(exc).startswith(("登录超时：", "免密登录超时：", "命令执行超时："))):
                            row["failure_kind"] = "timeout"
                values.append(row)
                context.event("version_item", json.dumps(row, ensure_ascii=False))
            ok = all(row["status"] == "succeeded" for row in values)
            return dict(ok=ok, state="stopped" if context.stop.is_set() else "succeeded" if ok else "failed", items=values)
        return self._job("device.version", arguments, authority, run, precheck=precheck)

    def _pretest(self, arguments, authority):
        def run(context, snapshot, channels):
            root = getattr(context, 'configuration_root', None)
            directory = resolve_config_dir(root) if root is not None else self.config_path.parent
            config = TestItemConfigStore(directory / self.config_path.name).load(required=True)
            checks = None
            dut_channels = {}
            if self.use_command_checks:
                from src.services.command_check_service import enabled_checks, resolve_command_dut_channels
                checks = enabled_checks(directory)
                dut_channels = resolve_command_dut_channels(directory, checks)
            request = prepare_pretest_request(channels, config.order, config.telnet, command_checks=checks,
                                              dut_channels=dut_channels)
            context.event("pretest", "执行已配置命令，不修改正式挂测判据", dispatched=True)
            result = run_pretest(request, context.stop.event, lambda text, tag: context.event("pretest", text))
            ok = not (context.stop.is_set() or result.failed or result.device_errors)
            return dict(ok=ok, state="stopped" if context.stop.is_set() else "succeeded" if ok else "failed", result=asdict(result))
        return self._job("pretest.start", arguments, authority, run)

    def _dut(self, arguments, authority, feature, query):
        identifier = "dut." + feature + (".query" if query else ".enable" if feature == "telnet" else ".configure")
        channel_write = None
        if feature in DUT_WIFI_BANDS:
            arguments = dict(arguments, channel_ids=list(arguments["channel_ids"]))
            if not query:
                settings = arguments['settings'] = dict(arguments.get('settings', {}))
                if 'peer_radio' in settings:
                    settings['peer_radio'] = dict(settings['peer_radio'])
                if 'channel_assignments' in arguments:
                    from src.services.qt_dut_wifi import wifi_write_sequence
                    _, sequence, fields = wifi_write_sequence(arguments, feature, settings.get('ssid_index', '1'))
                    for number, expected in zip(arguments['channel_ids'], sequence):
                        errors = validate_wifi_settings(expected, write_fields=fields)
                        if errors:
                            raise CapabilityError('invalid_parameters', f'{dut_label(number)} · ' + '，'.join(errors))
                    channel_write = sequence, fields
                elif not settings:
                    raise CapabilityError('invalid_parameters', '请明确要修改的 WiFi 参数')
        def run(context, snapshot, channels):
            options = snapshot["upgrade_settings"]
            requests = [DutTelnetEnableRequest(channel=c.label, vlan=adapter_alias_from_display(c.vlan_name or c.adapter_alias).lower(),
                adapter_alias=adapter_alias_from_display(c.adapter_alias or c.vlan_name), bind_ip=c.network_card_ip,
                device_host=c.device_manage_ip, subnet_mask=c.subnet_mask,
                username=options.get("parameter_initial_username", ""), password=options.get("parameter_initial_password", "")) for c in channels]
            kwargs = dict(stop_event=context.stop.event, on_output=lambda line: context.event("dut", line))
            context.event("dut", "准备调用原DUT业务服务")
            if feature in DUT_WIFI_BANDS:
                return _run_wifi(context, requests, arguments, feature, query, channel_write=channel_write)
            if query and feature == "wan":
                values = run_dut_wan_query_batch(requests, **kwargs)
            elif query:
                values = run_dut_status_query_batch(requests, feature, line_index=arguments.get("line_index", "1"),
                                                    ssid_index=arguments.get("ssid_index", "1"), **kwargs)
            elif feature == "telnet":
                context.dispatched = True
                values = run_dut_telnet_enable_batch(requests, **kwargs)
            else:
                if "settings" not in arguments:
                    raise CapabilityError("invalid_parameters", "必须明确配置参数，不能自动提交空白表单")
                model = {"wan": DutWanSettings, "voice": DutVoiceSettings, "tr069": DutTr069Settings}[feature]
                settings = dict(arguments["settings"])
                if feature == 'wan' and arguments.get('preserve_existing'):
                    context.event('dut', '回读各目标现有 WAN，仅合并本次明确修改的字段')
                    advanced = merge_live_wan_settings(requests, settings, run_dut_wan_query_batch(requests, **kwargs))
                else:
                    advanced = [DutAdvancedConfigRequest(**asdict(r), feature=feature, settings=model(**settings)) for r in requests]
                errors = [e for request in advanced for e in validate_dut_advanced_request(request)]
                if errors:
                    raise CapabilityError("invalid_parameters", "; ".join(errors))
                context.dispatched = True
                values = run_dut_advanced_config_batch(advanced, max_workers=arguments.get("parallel_count", 1), **kwargs)
            items = []
            for value in values:
                item = asdict(value)
                item.pop("request", None)  # Do not duplicate execution credentials in tool results.
                items.append(item)
            ok = bool(values) and all(value.ok for value in values)
            return dict(ok=ok, state="stopped" if context.stop.is_set() else "succeeded" if ok else "failed" if query else "unknown", items=items)
        return self._job(identifier, arguments, authority, run)
