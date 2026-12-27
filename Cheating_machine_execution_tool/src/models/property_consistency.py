"""Validated configuration and value comparison for independent DUT observations."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re


FILE_NAME = 'property_consistency.json'
SCHEMA_VERSION = 1
CAPTURE_SCHEMA_VERSION = 2
PROPERTY_RETRY_COUNT_DEFAULT = 5
PROPERTY_RETRY_COUNT_MIN = 1
PROPERTY_RETRY_COUNT_MAX = 99
LOGIN_METHODS = ('ubus', 'telnet')
TEMPLATES = {
    'lan_mac': ('LAN MAC', 'mac', 'br-lan'),
    'wan_mac': ('WAN MAC', 'mac', ''),
    'wifi_bssid': ('Wi-Fi MAC/BSSID', 'mac', ''),
    'serial_number': ('整机 SN', 'text', ''),
    'software_version': ('软件版本', 'text', ''),
    'hardware_version': ('硬件版本', 'text', ''),
    'wan_service': ('WAN VLAN / 模式', 'fields', ''),
}
SOURCES = ('first_valid', 'manual', 'reference', 'pretest_capture')
ACTIONS = ('record', 'alert', 'fail_property')
COMPARISONS = {'mac': ('equal',), 'text': ('equal', 'strip', 'casefold', 'strip_casefold'),
               'fields': ('equal',), 'number': ('equal', 'tolerance')}
STATES = ('DISABLED', 'PENDING_BASELINE', 'BASELINE_CAPTURED', 'PASS', 'MISMATCH',
          'UNKNOWN', 'SKIPPED', 'CANCELLED')
_IDENTIFIER = re.compile(r'[A-Za-z0-9_.:-]{1,80}\Z')


def template_item(template, item_id=None):
    name, value_type, selector = TEMPLATES[template]
    return dict(id=item_id or template, label=name, enabled=False, template=template, selector=selector,
                value_type=value_type, comparison='equal', baseline_source='first_valid',
                on_mismatch='record', on_unknown='record', dut_ids=[], expected={}, history_run='',
                unit='', tolerance='0')


def defaults(*, include_templates=True):
    return dict(schema_version=SCHEMA_VERSION, enabled=False, retry_count=PROPERTY_RETRY_COUNT_DEFAULT,
                aging_interval_seconds=300,
                timeout_seconds=8, login_method='ubus', ubus_credentials=dict(username='', password=''),
                items=[template_item(key) for key in TEMPLATES] if include_templates else [])


def capture_item(item):
    """Use the template's comparison and retain only a compatible captured baseline."""
    rules = dict(value_type=TEMPLATES[item['template']][1], comparison='equal', baseline_source='pretest_capture',
                 expected={}, unit='', tolerance='0')
    batch = item['history_run'] if item['baseline_source'] == 'pretest_capture' else ''
    return dict(item, **rules, history_run=batch, on_unknown='record')


def simplify_rules(settings):
    """Project a saved configuration onto the current rules without rewriting its revision."""
    legacy_disabled = settings['schema_version'] == SCHEMA_VERSION and not settings['enabled']
    items = [capture_item(dict(item, enabled=item['enabled'] and not legacy_disabled)) for item in settings['items']]
    return dict(settings, schema_version=CAPTURE_SCHEMA_VERSION, items=items,
                enabled=any(item['enabled'] for item in items))


def decimal_value(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError('数值无效') from None
    if not number.is_finite() or abs(number.adjusted()) > 100:
        raise ValueError('数值超出范围')
    return number


def normalize(value, item):
    kind = item['value_type']
    if kind == 'fields':
        if not isinstance(value, dict) or set(value) != {'vlan', 'mode'}:
            raise ValueError('需要 VLAN 与模式')
        vlan, mode = str(value['vlan']), value['mode']
        if not re.fullmatch(r'[0-9]{1,4}', vlan) or not 0 <= int(vlan) <= 4094:
            raise ValueError('VLAN 无效')
        if not isinstance(mode, str) or not mode.strip() or len(mode) > 80:
            raise ValueError('WAN 模式无效')
        return {'vlan': int(vlan), 'mode': mode}
    if kind == 'number':
        return format(decimal_value(value), 'f')
    if not isinstance(value, str) or not value.strip() or len(value) > 512 or any(ord(c) < 32 for c in value):
        raise ValueError('值为空或格式无效')
    if kind == 'mac':
        if not re.fullmatch(r'(?:[0-9a-f]{12}|(?:[0-9a-f]{2}:){5}[0-9a-f]{2}|'
                            r'(?:[0-9a-f]{2}-){5}[0-9a-f]{2}|(?:[0-9a-f]{4}\.){2}[0-9a-f]{4})',
                            value.strip(), re.IGNORECASE):
            raise ValueError('MAC 格式无效')
        mac = re.sub(r'[:.\-]', '', value.strip()).lower()
        if mac == '000000000000' or int(mac[:2], 16) & 1:
            raise ValueError('MAC 不是有效单播地址')
        return ':'.join(mac[i:i + 2] for i in range(0, 12, 2))
    rule = item['comparison']
    if 'strip' in rule:
        value = value.strip()
    if 'casefold' in rule:
        value = value.casefold()
    return value


def equal(expected, actual, item):
    if item['value_type'] == 'number':
        delta = abs(decimal_value(expected) - decimal_value(actual))
        return delta <= decimal_value(item['tolerance']) if item['comparison'] == 'tolerance' else delta == 0
    return expected == actual


def require_ubus_credentials(settings):
    credentials = settings['ubus_credentials']
    if settings['enabled'] and (not credentials['username'].strip() or not credentials['password']):
        raise ValueError('请填写并保存属性一致性检测的 UBUS 登录账号和密码')


def _telnet_fields(telnet):
    return telnet if isinstance(telnet, dict) else getattr(telnet, '__dict__', {})


class PropertyLoginError(ValueError):
    def __init__(self, message, field):
        super().__init__(message)
        self.field = field


def _cms_command(fields):
    command = fields.get('login_after_input_str', '')
    if not isinstance(command, str) or not command.isprintable() or command.strip() not in ('sh', ''):
        raise PropertyLoginError('属性一致性检测仅支持 Telnet 登录成功提示符为 > 时发送 sh 或留空回车，请核对 Telnet 登录后命令',
                                 'login_after_input_str')
    return command.strip()


def require_property_login(settings, telnet=None):
    """Check only the selected login against the current draft or saved snapshot."""
    if not settings['enabled']:
        return
    method = settings.get('login_method', 'ubus')
    if method == 'ubus':
        require_ubus_credentials(settings)
        return
    if method != 'telnet':
        raise ValueError('属性检测登录方式不受支持')
    fields = _telnet_fields(telnet)
    if not fields:
        raise PropertyLoginError('请先在「测试配置 → Telnet」中填写并保存登录设置', 'port')
    for key, high, label in (('port', 65535, '端口'), ('timeout', 600, '连接超时（秒）')):
        number = fields.get(key)
        if type(number) is not int or not 1 <= number <= high:
            raise PropertyLoginError(f'属性一致性检测要求 Telnet {label}为 1–{high} 的整数', key)
    no_auth = fields.get('telnet_no_user_password_flag', 0)
    if type(no_auth) is not int or no_auth not in (0, 1):
        raise PropertyLoginError('属性一致性检测的 Telnet 免用户名密码登录选项无效', 'telnet_no_user_password_flag')
    required = [('login_success_flag', '登录成功提示符')]
    if not no_auth:
        required.extend((('user', '用户名'), ('password', '密码'),
                         ('input_user_flag', '用户名提示符'), ('input_password_flag', '密码提示符')))
    for key, label in required:
        value = fields.get(key)
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise PropertyLoginError(f'请在「测试配置 → Telnet」中填写有效的{label}并保存', key)
    if fields['login_success_flag'].strip() == '>':
        _cms_command(fields)


def property_login_summary(settings, telnet=None):
    """Describe the login without exposing credentials or a free-form command."""
    if not settings['enabled']:
        return ''
    if settings.get('login_method', 'ubus') == 'ubus':
        return '属性一致性检测 · UBUS 只读查询'
    text = '属性一致性检测 · Telnet 登录（使用本项目已保存的 Telnet 设置），只读查询 UBUS'
    fields = _telnet_fields(telnet)
    if fields.get('login_success_flag', '').strip() == '>':
        text += '，登录后' + ('发送 sh' if _cms_command(fields) else '仅回车')
    return text


def validate(value, *, require_credentials=False, telnet=None):
    if (not isinstance(value, dict) or type(value.get('schema_version')) is not int
            or value['schema_version'] not in (SCHEMA_VERSION, CAPTURE_SCHEMA_VERSION)):
        raise ValueError('属性检测配置版本不受支持')
    if type(value.get('enabled')) is not bool:
        raise ValueError('属性检测总开关无效')
    for key, low, high, label in (('aging_interval_seconds', 30, 86400, '老化间隔'),
                                  ('timeout_seconds', 1, 30, '查询超时')):
        if type(value.get(key)) is not int or not low <= value[key] <= high:
            raise ValueError(f'{label}须为 {low}–{high} 秒')
    rows = value.get('items')
    if not isinstance(rows, list) or len(rows) > 40:
        raise ValueError('检测项最多 40 条')
    result = deepcopy(value)
    retry_count = result.setdefault('retry_count', PROPERTY_RETRY_COUNT_DEFAULT)
    if type(retry_count) is not int or not PROPERTY_RETRY_COUNT_MIN <= retry_count <= PROPERTY_RETRY_COUNT_MAX:
        raise ValueError(f'属性一致性检测重试次数须为 {PROPERTY_RETRY_COUNT_MIN}–{PROPERTY_RETRY_COUNT_MAX} 的整数')
    if result.setdefault('login_method', 'ubus') not in LOGIN_METHODS:
        raise ValueError('属性检测登录方式不受支持')
    credentials = result.setdefault('ubus_credentials', dict(username='', password=''))
    if (not isinstance(credentials, dict) or set(credentials) != {'username', 'password'}
            or not all(isinstance(credentials[key], str) for key in credentials)
            or len(credentials['username']) > 500 or len(credentials['password']) > 4096):
        raise ValueError('属性检测 UBUS 登录凭据格式无效')
    credentials['username'] = credentials['username'].strip()
    seen = set()
    for i, row in enumerate(rows, 1):
        try:
            item = validate_item(row)
            if item['id'] in seen:
                raise ValueError('检测项 ID 重复')
        except (TypeError, ValueError) as exc:
            raise ValueError(f'第 {i} 行 · {exc}') from None
        seen.add(item['id'])
        result['items'][i - 1] = item
    if result['schema_version'] == CAPTURE_SCHEMA_VERSION:
        result = simplify_rules(result)
    elif result['enabled'] and not any(item['enabled'] for item in result['items']):
        raise ValueError('请至少启用一个检测项')
    if require_credentials:
        require_property_login(result, telnet)
    return result


def validate_item(row):
    if not isinstance(row, dict):
        raise ValueError('检测项格式无效')
    template = row.get('template')
    if not isinstance(template, str) or template not in TEMPLATES:
        raise ValueError('请选择已有的只读查询模板')
    item = dict(template_item(template), **row)
    if not isinstance(item['id'], str) or not _IDENTIFIER.fullmatch(item['id']):
        raise ValueError('检测项 ID 无效')
    if (type(item['enabled']) is not bool or not isinstance(item['label'], str) or not item['label'].strip()
            or len(item['label']) > 80 or any(ord(c) < 32 for c in item['label'])):
        raise ValueError('启用状态或名称无效')
    kind = item['value_type']
    expected_kind = TEMPLATES[template][1]
    if kind != expected_kind and not (kind == 'number' and template in ('software_version', 'hardware_version')):
        raise ValueError('值类型与查询字段不匹配')
    if item['comparison'] not in COMPARISONS[kind]:
        raise ValueError('比较规则无效')
    if item['baseline_source'] not in SOURCES or any(item[key] not in ACTIONS for key in ('on_mismatch', 'on_unknown')):
        raise ValueError('基准来源或异常处理方式无效')
    selector = item['selector']
    if not isinstance(selector, str) or len(selector) > 80 or any(ord(c) < 32 for c in selector):
        raise ValueError('接口选择无效')
    if item['enabled'] and template in ('lan_mac', 'wan_mac', 'wifi_bssid', 'wan_service') and not selector.strip():
        raise ValueError('请填写明确的接口或 WAN 连接名')
    if item['enabled'] and template == 'wifi_bssid' and not re.fullmatch(r'(2\.4G|5G|6G)/[1-9][0-9]{0,2}', selector):
        raise ValueError('Wi-Fi 接口须为频段/SSID 实例，例如 5G/2')
    if not isinstance(item['dut_ids'], list) or len(item['dut_ids']) > 32 or any(
            not isinstance(key, str) or not _IDENTIFIER.fullmatch(key) for key in item['dut_ids']):
        raise ValueError('适用 DUT 无效')
    if not isinstance(item['expected'], dict) or len(item['expected']) > 32:
        raise ValueError('逐 DUT 期望值无效')
    for key, value in item['expected'].items():
        if not _IDENTIFIER.fullmatch(key):
            raise ValueError('期望值的 DUT ID 无效')
        normalize(value, item)
    if not isinstance(item['history_run'], str) or (item['history_run'] and not _IDENTIFIER.fullmatch(item['history_run'])):
        raise ValueError('历史批次 ID 无效')
    if kind == 'number' and item['comparison'] == 'tolerance':
        if not isinstance(item['unit'], str) or not item['unit'].strip() or decimal_value(item['tolerance']) < 0:
            raise ValueError('请填写数值单位和非负容差')
    return item
