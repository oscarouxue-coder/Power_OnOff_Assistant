"""Input and review projections for guided, local power-test preparation."""
from copy import deepcopy
import re

from src.models.capabilities import object_schema, validate_schema
from src.utils.ai_redaction import DiagnosticRedactor


DOMAINS = {
    'telnet': 'Telnet：完整挂测或仅上下电、开启方式、端口、超时、免密、提示符及登录后命令',
    'order': '测试项：全局重试间隔与已启用的命令检测项数量，添加或修改命令检测请使用本机窗口',
    'connect_wifi': 'WiFi：启用、ONU 方案、网卡、频段或合一、认证、无线 Ping 及目标',
    'project_info': '项目信息：项目名称和三项版本基准（软件、内部软件、编译时间）',
    'runtime': '开关机运行参数：通信方式、轮次、启动等待、断电间隔和命令等待',
    'push': '消息推送：重试和最终失败分别是否启用、送达途径和接收群',
    'property_consistency': '属性一致性：逐项启用、适用 DUT、挂测前采集基准及异常处理',
}
STEPS = {'upgrade': '升级', 'parameters': '写参', 'dut': 'DUT 配置', 'onu': 'ONU 注册上线'}
ROW_FIELDS = {'number', 'enabled', 'vlan_name', 'serial_port', 'power_com', 'power_channel'}
ENVIRONMENT_FIELDS = {'rows', 'device_ip', 'replace_selection'}
WIRING_COLUMNS = (('vlan_name', 'VLAN / 网卡'), ('serial_port', '调试串口'),
                  ('power_com', '电源 COM'), ('power_channel', '物理输出'))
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


def validate_draft_patch(stage, patch):
    if stage == 'environment':
        unknown = patch.keys() - ENVIRONMENT_FIELDS
        if unknown:
            raise ValueError('fields.' + min(unknown) + ' 不属于接线字段。')
        if public_value(patch) != patch:
            raise ValueError('接线信息包含本机凭据字段。')
        rows = patch.get('rows', [])
        if not isinstance(rows, list):
            raise ValueError('fields.rows 需要 DUT 行列表。')
        if 'device_ip' in patch and not isinstance(patch['device_ip'], str):
            raise ValueError('fields.device_ip 需要文本形式的管理 IPv4。')
        seen = set()
        for index, row in enumerate(rows):
            path = f'fields.rows[{index}]'
            if not isinstance(row, dict) or type(row.get('number')) is not int or not 1 <= row['number'] <= 16:
                raise ValueError(path + '.number 需要 1–16 的整数 DUT 编号。')
            if row['number'] in seen:
                raise ValueError(path + '.number 的 DUT 编号重复。')
            seen.add(row['number'])
            unknown = row.keys() - ROW_FIELDS - DETAIL_FIELDS
            if unknown:
                raise ValueError(path + '.' + min(unknown) + ' 是未知接线字段。')
            for key, value in row.items():
                if key == 'number' or key == 'power_channel' and type(value) is int:
                    continue
                if type(value) is not (bool if key == 'enabled' else str):
                    raise ValueError(path + '.' + key + ' 的接线字段类型无效。')
        if 'replace_selection' in patch and patch['replace_selection'] is not True:
            raise ValueError('fields.replace_selection 只允许明确替换参测范围。')
        if patch.get('replace_selection') and not rows:
            raise ValueError('请提供要替换的参测通道。')
    elif stage == 'configuration':
        edits, reviewed = patch.get('values', {}), patch.get('reviewed', [])
        if (not isinstance(edits, dict) or any(k not in DOMAINS or not isinstance(v, dict) for k, v in edits.items())
                or not isinstance(reviewed, list) or any(not isinstance(k, str) or k not in DOMAINS for k in reviewed)):
            raise ValueError('values 需要按配置标签提供对象，reviewed 需要提供标签列表。')
        if 'notice' in patch:
            validate_schema(patch['notice'], dict(NOTICE_SCHEMA, required=[]), 'notice')
    elif stage == 'steps' and 'replace_steps' in patch:
        if type(patch['replace_steps']) is not bool or patch['replace_steps'] and not patch.get('steps'):
            raise ValueError('请提供要重排的完整准备步骤。')


def wiring_comparison(fields):
    """Compare the meaning of supported model format repairs, including row ownership."""
    if not isinstance(fields, dict):
        return None
    if set(fields) == {'environment'}:
        fields = fields['environment']
    if not isinstance(fields, dict):
        return None
    aliases = {'channels': 'rows', 'duts': 'rows', 'management_ip': 'device_ip',
               'dut': 'number', 'dut_id': 'number', 'dut_number': 'number', 'vlan': 'vlan_name',
               'debug_com': 'serial_port', 'power_serial_port': 'power_com', 'power_ch': 'power_channel'}

    def rename(values, allowed):
        normalized = {}
        for key, value in values.items():
            key = aliases.get(key, key)
            if key in normalized or key not in allowed:
                return None
            normalized[key] = value
        return normalized

    fields = dict(fields)
    for key in ('dut_count', 'count'):
        if key in fields:
            rows = next((fields[k] for k in ('rows', 'channels', 'duts') if k in fields), None)
            if not isinstance(rows, list) or type(fields[key]) is not int or fields.pop(key) != len(rows):
                return None
    result = rename(fields, ENVIRONMENT_FIELDS)
    if result is None or not isinstance(result.get('rows', []), list):
        return None
    if 'rows' in result:
        indexed = {}
        for raw in result['rows']:
            row = rename(raw, ROW_FIELDS | DETAIL_FIELDS) if isinstance(raw, dict) else None
            number = re.fullmatch(r'(?:DUT)?0*([1-9]|1[0-6])', str(row.get('number')), re.I) if row else None
            if not number or number[1] in indexed:
                return None
            row['number'] = int(number[1])
            if 'power_channel' in row:
                channel = re.fullmatch(r'(?:CH\s*)?0*([1-9]|1[0-6])', str(row['power_channel']), re.I)
                if channel:
                    row['power_channel'] = channel[1]
            indexed[number[1]] = row
        result['rows'] = [indexed[key] for key in sorted(indexed)]
    return result


def check_explicit_wiring(text, patch):
    """Cross-check unambiguous labelled lines; free-form prose still goes through the model."""
    rows = {row['number']: row for row in patch.get('rows', [])}
    labels = ((r'(VLAN\d+)\s*(?:网卡)?', 'vlan_name'),
              (r'(?:样机)?(?:调试)?串口\s*(?:是|为)?[：:]?\s*(COM\d+)', 'serial_port'),
              (r'(?:程控)?电源(?:\s*COM)?\s*(?:是|为)?[：:]?\s*(COM\d+)', 'power_com'),
              (r'CH\s*0*([1-9]|1[0-6])', 'power_channel'))
    for line in text.splitlines():
        line = line.strip().rstrip('。')
        shared = re.fullmatch(r'(?:样机)?管理\s*IP\s*(?:全部|全|都|均|是|为|\s)*[：:]?\s*([\d.]+)', line, re.I)
        if shared and patch.get('device_ip') != shared[1]:
            raise ValueError('fields.device_ip 与原文的共享管理 IP 不一致。')
        match = re.fullmatch(r'(DUT\s*\d{1,2}(?:\s*(?:、|和|与)\s*DUT\s*\d{1,2})*)\s*(?:的|[：:]|\s)\s*(.+)', line, re.I)
        if not match:
            continue
        numbers = [int(n) for n in re.findall(r'DUT\s*(\d+)', match[1], re.I)]
        for part in re.split('[，,；;]', match[2]):
            for pattern, key in labels:
                stated = re.fullmatch(pattern, part.strip(), re.I)
                if not stated:
                    continue
                for number in numbers:
                    value = str(rows.get(number, {}).get(key, '')).strip().upper()
                    if key == 'power_channel':
                        value = re.sub(r'^(?:CH\s*)?0*', '', value)
                    if value != stated[1].upper():
                        raise ValueError(f'DUT{number:02d} 的{dict(WIRING_COLUMNS)[key]}与原文标明的接线不一致。')


def wiring_material(proposal, environment=None):
    """Operator projection of the collected draft, without guessing physical wiring."""
    lines, missing = [], []
    edits = {row['number']: row for row in proposal.get('rows', [])}
    rows = list(edits.values())
    ip = proposal.get('device_ip', '')
    if environment is not None:
        rows, _ = _environment_rows(environment, proposal)
        power_port = _shared_power_port(environment, rows)
        for row in rows:
            if power_port:
                row.update(power_com=power_port, power_channel=str(row['number']))
            if not row['serial_port'] and 'serial_port' not in edits.get(row['number'], {}):
                row.pop('serial_port')
        ip = proposal.get('device_ip', environment['device_ip'])
    active = [row for row in rows if row.get('enabled', True)]
    if active:
        lines.append('DUT\t' + '\t'.join(label for _, label in WIRING_COLUMNS))
    for row in sorted(active, key=lambda item: item['number']):
        label = f"DUT{row['number']:02d}"
        values, absent = [], []
        for key, title in WIRING_COLUMNS:
            value = str(row.get(key, '')).strip()
            if key == 'power_channel' and value.isdecimal():
                value = 'CH' + value
            if not value and key == 'serial_port' and key in row:
                value = '无'
            if not value:
                absent.append(title)
            values.append(' '.join(value.split()) or '待补充')
        lines.append(label + '\t' + '\t'.join(values))
        if absent:
            missing.append(label + ' 的' + '、'.join(absent))
    if not active:
        missing.append('本批参测 DUT 和实际接线')
    if ip:
        lines.append('共享管理 IP：' + ip)
    else:
        missing.append('共享管理 IP')
    prompt = '请补充' + '；'.join(missing) + '。' if missing else '接线已收集，请核对本批接线。'
    return '\n'.join(lines), prompt


def _environment_rows(values, proposal):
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
    return rows, details


def _shared_power_port(values, rows):
    return '' if any(row['power_com'] or row['power_channel'] for row in rows) else values['power_serial_port']


def environment_request(draft, proposal):
    from line_check_assistant.network_ops import adapter_alias_from_display

    values = draft.values
    edits = {row['number']: row for row in proposal.get('rows', [])}
    rows, details = _environment_rows(values, proposal)
    selected = [row for row in rows if row['enabled']]
    if not selected:
        raise ValueError('请逐台确认本批要启用的 DUT 和实际接线')
    power_port = _shared_power_port(values, rows)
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
        if (not isinstance(row, dict) or row.keys() - {'kind', 'state', 'channels', 'action', 'args'}
                or not isinstance(row.get('args', {}), dict) or not isinstance(row.get('action', ''), str)):
            raise ValueError('准备步骤需要操作、通道和对应参数。')
        step, state, channels = row.get('kind'), row.get('state'), row.get('channels')
        if not isinstance(step, str) or step not in STEPS or state not in ('run', 'done', 'skip') or not isinstance(channels, list) or not channels:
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
