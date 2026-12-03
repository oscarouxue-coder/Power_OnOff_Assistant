"""Input and review projections for guided, local power-test preparation."""
from copy import deepcopy
import re

from src.models.capabilities import object_schema
from src.utils.ai_redaction import DiagnosticRedactor


DOMAINS = {
    'telnet': 'Telnet：完整挂测或仅上下电、开启方式、端口、超时、免密、提示符及登录后命令',
    'order': '测试项：每轮命令顺序、期望及排除片段、尝试次数和全局重试间隔',
    'connect_wifi': 'WiFi：启用、ONU 方案、网卡、频段或合一、认证、无线 Ping 及目标',
    'project_info': '项目信息：项目名称和三项版本基准（软件、内部软件、编译时间）',
    'runtime': '开关机运行参数：通信方式、轮次、启动等待、断电间隔和命令等待',
    'push': '消息推送：重试和最终失败分别是否启用、送达途径和接收群',
    'property_consistency': '属性一致性：是否启用、检测项与 DUT、基准、比较规则及异常处理',
}
STEPS = {'upgrade': '升级', 'parameters': '写参', 'dut': 'DUT 配置', 'onu': 'ONU 注册上线'}
ROW_FIELDS = {'number', 'enabled', 'vlan_name', 'serial_port', 'power_com', 'power_channel'}
DETAIL_FIELDS = {'label', 'target_firmware', 'adb_serial', 'other_devices'}
COMMANDS = {
    'upgrade': ('firmware.upgrade',),
    'parameters': ('parameters.write',),
    'dut': tuple('dut.' + key + '.configure' for key in
                 ('wan', 'wifi_2g', 'wifi_5g', 'voice', 'tr069')) + ('dut.telnet.enable',),
    'onu': ('onu.register',),
}

NOTICE_SCHEMA = object_schema(
    dict(retry=dict(type='boolean'), failure=dict(type='boolean'),
         destination=dict(type='string', enum=['webhook', 'feishu'])),
    ('retry', 'failure', 'destination'))

# These keys belong in the original local editor. Do not accept or preserve them in the model draft.
PRIVATE_NAMES = re.compile(r'password|secret|webhook|credential|api[_-]?key|access[_-]?token|口令|密码|密钥', re.I)
REDACTOR = DiagnosticRedactor()


def public_value(value):
    if isinstance(value, dict):
        return {key: public_value(item) for key, item in value.items()
                if not PRIVATE_NAMES.search(key) or key in ('telnet_no_user_password_flag',
                   'telnet_need_enter_password_flag', 'input_password_flag')}
    if isinstance(value, list):
        return [public_value(item) for item in value]
    return REDACTOR.object(value)


def merge_settings(base, changes):
    result = deepcopy(base)
    for key, item in changes.items():
        if key not in result:
            raise ValueError('测试配置包含未知字段：' + key)
        # A saved property page can have a nullable value in old projects.
        if isinstance(result[key], dict) and isinstance(item, dict):
            result[key] = merge_settings(result[key], item)
        else:
            result[key] = deepcopy(item)
    return result


def environment_request(draft, proposal):
    from line_check_assistant.network_ops import adapter_alias_from_display

    values = draft.values
    row_changes = proposal.get('rows', [])
    edits = {row['number']: row for row in row_changes}
    if len(edits) != len(row_changes) or any(type(n) is not int or not 1 <= n <= 16 for n in edits):
        raise ValueError('请为每台 DUT 提供唯一的 1–16 通道编号')
    rows, details = [], []
    for source in values['channels']:
        number = int(source['section'].split('_')[-1])
        edit = edits.get(number)
        row = dict(number=number, **{k: source[k] for k in ('enabled', 'vlan_name', 'serial_port')})
        row.update(power_com=source.get('power_com') or '', power_channel=source.get('power_channel') or '')
        if proposal.get('replace_selection'):
            row['enabled'] = False
        if edit:
            unknown = edit.keys() - ROW_FIELDS - DETAIL_FIELDS
            if unknown:
                raise ValueError('环境配置包含未知的 DUT 字段')
            row.update({key: str(value) if key == 'power_channel' and type(value) is int else value
                        for key, value in edit.items() if key in ROW_FIELDS})
            if isinstance(row['power_channel'], str):
                match = re.fullmatch(r'(?:CH\s*)?0*([1-9]|1[0-6])', row['power_channel'].strip(), re.I)
                if match:
                    row['power_channel'] = match[1]
            if 'enabled' not in edit:
                row['enabled'] = True
            if edit.keys() & DETAIL_FIELDS:
                details.append(dict(number=number, **{k: edit[k] for k in edit.keys() & DETAIL_FIELDS}))
        rows.append(row)
    selected = [row for row in rows if row['enabled']]
    if not selected:
        raise ValueError('请逐台确认本批要启用的 DUT 和实际接线')
    power_port = values['power_serial_port']
    if any(row['power_com'] or row['power_channel'] for row in rows):
        power_port = ''
    missing = []
    seen_adapters, seen_ports = {}, {}
    for row in selected:
        absent = [title for key, title in (('vlan_name', 'VLAN / 网卡'), ('serial_port', '样机 COM'),
                  ('power_com', '电源 COM'), ('power_channel', '电源物理输出口'))
                  if not row[key] and (key != 'serial_port' or row['number'] not in edits
                                        or 'serial_port' not in edits[row['number']])
                  and (key not in ('power_com', 'power_channel') or not power_port)]
        if absent:
            missing.append(f"DUT{row['number']:02d} 缺少" + '、'.join(absent))
        for name, value, seen in (
            ('网卡', adapter_alias_from_display(row['vlan_name']).casefold(), seen_adapters),
            ('样机串口', row['serial_port'].strip().upper(), seen_ports),
        ):
            if value:
                other = seen.setdefault(value, row['number'])
                if other != row['number']:
                    missing.append(f"DUT{other:02d} 和 DUT{row['number']:02d} 使用同一个{name}，请核对接线")
    ip = proposal.get('device_ip', values['device_ip'])
    if not ip:
        missing.append('样机管理 IPv4 待确认')
    if missing:
        raise ValueError('\n'.join(missing))
    if power_port:
        for row in rows:
            row.pop('power_com')
            row.pop('power_channel')
    return dict(token=draft.token, revision=draft.revision, rows=rows, device_ip=ip,
                power_serial_port=power_port, dut_details=details)


def check_steps(rows, targets):
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError('请核对本批准备步骤')
    coverage = {step: {} for step in STEPS}
    for row in rows:
        step, state, channels = row['kind'], row['state'], row['channels']
        if step not in STEPS or state not in ('run', 'done', 'skip') or not channels:
            raise ValueError('请逐台选择执行、已完成或跳过')
        for channel in channels:
            if type(channel) is not int or channel not in targets:
                raise ValueError('准备步骤包含本批范围之外的 DUT')
            previous = coverage[step].setdefault(channel, state)
            if previous != state:
                raise ValueError(f"DUT{channel:02d} 的{STEPS[step]}存在冲突的选择")
        if state == 'run' and row.get('action') and row['action'] not in COMMANDS[step]:
            raise ValueError('请确认' + STEPS[step] + '的具体操作')
    return [f'DUT{channel:02d} {STEPS[step]}' for step, included in coverage.items()
            for channel in targets if channel not in included]
