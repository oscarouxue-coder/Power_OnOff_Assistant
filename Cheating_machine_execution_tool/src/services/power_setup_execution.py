"""Approved previews and dispatch for the guided preparation flow."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path

from line_check_assistant.test_item_config_store import TestItemConfigStore
from src.models.capabilities import CapabilityAuthority, CapabilityError, fingerprint
from src.services.device_project_info_service import (DEVICEINFO_COMMAND, PROC_VERSION_COMMAND,
    power_test_version_precheck_required)
from src.services.power_setup_plan import COMMANDS, STEPS, public_value
from src.services.property_consistency_config import load_property_settings


def _authority(execution, channels, operation_id='review'):
    return CapabilityAuthority('local-operator:' + execution.context.identity.project_id,
                               execution.session, operation_id, tuple(channels), source='gui')


def _file_digest(path):
    source = Path(path)
    if not source.is_absolute() or not source.is_file():
        raise ValueError('请提供本机绝对文件路径')
    with source.open('rb') as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def prepare_device_step(execution, item):
    execution._prepare_guard()
    registry = execution.instance_registry()
    service = execution.capabilities
    action = item['action']
    if action not in COMMANDS[item['kind']]:
        raise ValueError('当前准备步骤不支持此业务')
    args = dict(item.get('args', {}))
    channels = tuple(item['channels'])
    target_note = ''
    if action == 'onu.register':
        if args.keys() & {'preview_digest', 'cleanup_onu_interface', 'channel_ids'}:
            raise ValueError('ONU 步骤仅允许原注册预览和明确目标注册')
        if not args.get('serial_numbers') or len(args['serial_numbers']) != len(channels):
            raise ValueError('请核对每台选定 DUT 对应的 ONU SN，以及 OLT 和 PON')
        target_note = '\nONU 绑定 · ' + '、'.join(
            f'DUT{number:02d} → {serial}' for number, serial in zip(channels, args['serial_numbers']))
        if not item.get('onu_digest'):
            action = 'onu.preview'
        else:
            args['preview_digest'] = item['onu_digest']
    else:
        args['channel_ids'] = list(channels)
        if action == 'dut.wan.configure' and args.get('settings', {}).get('operation') == 'modify':
            args['preserve_existing'] = True
    authority = _authority(execution, channels)
    execution._verify_nics(channels, execution._binding())
    spec = registry.validate(action, args)
    if authority.source not in spec.sources:
        raise ValueError('此业务须在原设备窗口处理')
    scope = spec.resource_scope(args) if spec.resource_scope else None
    binding = dict(scope=fingerprint(scope))
    detail_note = ''
    if action == 'firmware.upgrade':
        prepared = service.upgrades.validate(args, authority, require_confirmation=False)
        binding['file'] = prepared['firmware']['sha256']
        detail_note = '\n固件 SHA256 ' + binding['file'] + '\n请核实型号与固件适配后批准本次升级。'
    elif action == 'parameters.write':
        binding['file'] = _file_digest(args['table_path'])
        preflight = {key: value for key, value in args.items()
                     if key in execution.instance_registry().get('parameters.preflight').input_schema['properties']}
        preview = service.execute('parameters.preflight', preflight, authority)
        if not preview.get('ok', True):
            raise ValueError('参数表预检失败，请核对原表和 DUT 对应关系')
        detail_note = '\n参数表预检目标\n' + json.dumps(public_value(preview['targets']), ensure_ascii=False)
    elif action == 'onu.register':
        detail_note = '\n实际注册命令预览\n' + json.dumps(public_value(item['onu_plans']), ensure_ascii=False, indent=2)
    summary = STEPS[item['kind']] + ' · ' + spec.name + '\n' + '、'.join(f'DUT{n:02d}' for n in channels)
    summary += '\n' + json.dumps(public_value({k: v for k, v in args.items() if k != 'preview_digest'}),
                                   ensure_ascii=False, indent=2) + target_note + detail_note
    return dict(summary=summary, action=action, args=args, channels=channels, snapshot=binding)


def dispatch_device_step(execution, review, operation_id):
    execution._prepare_guard()
    service = execution.capabilities
    name, args = review['action'], review['args']
    original = review['snapshot']
    authority = _authority(execution, review['channels'], operation_id)
    execution._verify_nics(review['channels'], review['binding'])
    spec = service.registry.validate(name, args)
    scope = spec.resource_scope(args) if spec.resource_scope else None
    if fingerprint(scope) != original['scope']:
        raise ValueError('设备操作范围已变化，请重新预览')
    if name == 'firmware.upgrade':
        prepared = service.upgrades.validate(args, authority, require_confirmation=False)
        if prepared['firmware']['sha256'] != original['file']:
            raise ValueError('固件内容已变化，请重新核对')
        try:
            service.validate(name, args, authority, check_scope=False)
        except CapabilityError as error:
            if error.code != 'compatibility_confirmation_required' or error.details['firmware']['sha256'] != original['file']:
                raise
            service.upgrades.confirm(authority.principal, error.details['confirmation'].split()[-1])
    elif name == 'parameters.write' and _file_digest(args['table_path']) != original['file']:
        raise ValueError('参数表内容已变化，请重新核对')
    if scope:
        service.scopes.grant(authority.principal, scope, 'local-operator')
    return service.execute(name, args, replace(authority, approved=True))


def run_preview(execution, notice):
    from src.services.batch_power_notifications import destination_binding
    from src.services.legacy_power_test_service import LegacyPowerChannel, prepare_legacy_power_test_request
    target_binding = destination_binding(execution.workspace, execution.context.config_dir, notice)
    binding = execution._binding()
    saved = execution.context.saved_root / 'Auto_power_on_off_tool'
    snapshot = execution._snapshot()
    request = prepare_legacy_power_test_request(saved,
        [LegacyPowerChannel(int(row['section'].split('_')[-1]), row['network_card_ip'])
         for row in snapshot['channels'] if row['enabled']], allow_independent_power=True)
    cfg = TestItemConfigStore(saved / 'config' / request.profile_filename).load(required=True)
    lines = ['项目配置版本 ' + execution.context.identity.revision,
             '线路检查 · 绑定各 PC 源 IP 检查管理地址，失败则停止',
             '电源循环 · 按各 DUT 已保存的电源 COM 和物理输出执行']
    if power_test_version_precheck_required(cfg.project_info):
        lines.append('版本预检 · ' + DEVICEINFO_COMMAND + ' / ' + PROC_VERSION_COMMAND + ' · 核对三项已保存基准')
        lines.append('  软件 ' + cfg.project_info.software_version + ' · 内部 ' +
                     cfg.project_info.internal_software_version + ' · 编译 ' + cfg.project_info.onu_compile_time)
    if request.communication_method == 'telnet' and cfg.telnet.only_power_off_on:
        lines.append('每轮模式 · 仅上下电')
    else:
        lines.append('每轮 · 开机等待 → 锁源有线 Ping → ' + request.communication_method.upper() + ' 登录 → 已保存测试项')
        if request.communication_method == 'telnet':
            lines.append('按登录配置发送登录后指令 ' + (cfg.telnet.login_after_input_str or '（空）'))
        from src.services.command_check_service import command_scope_summary, enabled_checks, resolve_command_dut_channels
        checks = enabled_checks(saved / 'config')
        mapping = resolve_command_dut_channels(saved / 'config', checks)
        numbers = (int(row['section'].rsplit('_', 1)[1]) for row in snapshot['channels'] if row['enabled'])
        lines.append(command_scope_summary(checks, numbers, mapping))
        lines.append(f'全局命令重试间隔 {cfg.order.command_fail_retry_interval_time} 秒')
        if request.communication_method == 'telnet' and request.connect_wifi_enable:
            from src.services.legacy_power_test_service import wifi_request_summary
            lines.append('WiFi · ' + wifi_request_summary(request))
            if request.wireless_ping_enable:
                lines.append('无线 Ping · ' + request.wireless_ping_target)
    attributes = load_property_settings(saved / 'config', current_rules=True)
    if attributes['enabled']:
        lines.extend(f"属性 · {item['label']} · {item['template']} / {item['selector']} · "
                     f"{item['comparison']} / {item['baseline_source']}"
                     for item in attributes['items'] if item['enabled'])
    lines.append('重试通知 ' + ('启用' if notice['retry'] else '关闭') +
                 '，最终失败通知 ' + ('启用' if notice['failure'] else '关闭') +
                 (' · ' + target_binding['label'] if target_binding else ''))
    confirmation = execution.prepare('pipeline.start', ('env_check', 'legacy_power_test'))
    # Carry only the public choices plus an identity fingerprint into the original job snapshot.
    confirmation = replace(confirmation, notice=dict(notice, target=target_binding['digest'] if target_binding else ''))
    if execution.pending is None or execution.pending[1] != binding or execution._binding() != binding:
        execution.discard_confirmation(confirmation.token)
        raise ValueError('准备期间项目配置已变化，请重新预览')
    _, _, when, parameters = execution.pending
    execution.pending = (confirmation, binding, when, parameters)
    from src.utils.ai_redaction import DiagnosticRedactor
    summary = DiagnosticRedactor((cfg.telnet.password,)).text(confirmation.summary + '\n\n' + '\n'.join(lines))
    return confirmation, summary
