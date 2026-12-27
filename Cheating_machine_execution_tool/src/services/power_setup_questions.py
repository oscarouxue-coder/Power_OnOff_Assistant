"""Operator-facing questions over the effective, redacted configuration draft."""
from dataclasses import dataclass

from src.services.power_setup_plan import DOMAINS


FIELDS = {
    'telnet': [('only_power_off_on', '挂测方式'), ('telnet_default_on', '设备默认开启 Telnet'),
               ('request_url', '请求地址'), ('port', 'Telnet 端口'), ('timeout', '连接超时（秒）'),
               ('telnet_no_user_password_flag', '免用户名密码登录'), ('user', '用户名'),
               ('input_user_flag', '用户名提示符'), ('input_password_flag', '密码提示符'),
               ('login_success_flag', '登录成功提示符'), ('login_after_input_str', '登录后命令')],
    'order': [('items', '每轮测试命令'), ('command_fail_retry_interval_time', '全局重试间隔（秒）')],
    'connect_wifi': [('enable', 'WiFi 测试'), ('product_solution', 'ONU 方案'),
                     ('choose_wireless_card', '指定无线网卡'), ('wireless_card_name', '无线网卡名称'),
                     ('connection_test_mode', '频段测试模式'), ('test_2g_enable', '测试 2.4 GHz'),
                     ('test_5g_enable', '测试 5 GHz'), ('security_source', '认证参数来源'),
                     ('auth_mode', '认证模式'), ('cipher', '加密算法'),
                     ('wireless_ping_enable', '无线 Ping'), ('wireless_ping_target', '无线 Ping 目标')],
    'project_info': [('project_name', '项目名称'), ('software_version', '软件版本基准'),
                     ('internal_software_version', '内部软件版本基准'), ('onu_compile_time', '编译时间基准')],
    'runtime': [('communication_method', '通信方式'), ('number_of_tests', '测试轮次'),
                ('startup_time', '启动等待（秒）'), ('interval_time', '断电间隔（秒）'),
                ('wait_command_done', '命令完成后等待（秒）')],
    'property_consistency': [('items', '已启用的属性检测项'), ('login_method', '属性检测登录方式'),
                             ('retry_count', '重试次数（含首次）'),
                             ('aging_interval_seconds', '老化检测间隔（秒）'), ('timeout_seconds', '查询超时（秒）')],
}

CHOICES = {'only_power_off_on': {0: '完整挂测', 1: '仅上下电'},
           'login_method': {'ubus': 'UBUS', 'telnet': 'Telnet（使用本项目的 Telnet 设置）'},
           'connection_test_mode': {'per_band': '分频测试', 'unified': '双频合一'},
           'security_source': {'manual': '手动设置', 'auto': '自动获取'},
           'destination': {'webhook': '项目群机器人', 'feishu': '飞书应用已绑定群'}}
FLAGS = {'telnet_default_on', 'telnet_no_user_password_flag', 'enable', 'enabled', 'choose_wireless_card',
         'test_2g_enable', 'test_5g_enable', 'wireless_ping_enable', 'at_all'}
NOTICE = {'retry': '重试时', 'failure': '最终失败时', 'destination': '通知接收途径'}
PUSH_ANSWERS = dict.fromkeys(('不推送', '不用推送', '不要推送', '不发', '不用', '不需要', '不要', '否'), False)
PUSH_ANSWERS.update(dict.fromkeys(('推送', '要推送', '需要', '要', '是'), True))


@dataclass(frozen=True)
class Question:
    domain: str
    key: str
    label: str
    display: str

    @property
    def id(self):
        return self.domain + '.' + self.key

    @property
    def needs_value(self):
        return self.display == '未填写' and (self.domain == 'runtime' or self.key == 'wireless_ping_target')

    @property
    def prompt(self):
        if self.needs_value:
            return f'本批的{self.label}要设置为什么？'
        if self.domain == 'notice' and self.key in ('retry', 'failure'):
            return self.label + '要推送吗？'
        return f'{self.label}当前为「{self.display}」，沿用吗？'


def _display(domain, key, value):
    if key == 'items' and domain == 'order':
        lines = []
        for row in value or ():
            checks = '、'.join(('排除 ' if s['negate'] else '包含 ') + s['text'] for s in row['expected_segments'])
            lines.append(f"{row['command']}（尝试 {row['retry_times']} 次，{checks or '无期望片段'}）")
        return '\n'.join(lines) or '无命令'
    if key == 'items' and domain == 'property_consistency':
        lines = []
        for item in value or ():
            if item.get('enabled'):
                targets = '、'.join(item['dut_ids']) or '全部参测 DUT'
                source = {'first_valid': '首次有效值', 'reference': '可信参考', 'pretest_capture': '挂测前采集',
                          'manual': '逐 DUT 手动期望'}[item['baseline_source']]
                rule = {'equal': '精确一致', 'strip': '修剪空白', 'casefold': '忽略大小写',
                        'strip_casefold': '修剪空白并忽略大小写', 'tolerance': '数值容差'}[item['comparison']]
                actions = {'record': '记录', 'alert': '告警', 'fail_property': '标记属性项失败'}
                parts = [targets, item['selector'], '基准 ' + source, '比较 ' + rule]
                if item['baseline_source'] == 'pretest_capture' and item['history_run']:
                    parts.append('已确认采集批次')
                for dut, expected in item['expected'].items():
                    if isinstance(expected, dict):
                        expected = ' / '.join(str(v) for v in expected.values())
                    parts.append(f'{dut} 期望 {expected}')
                parts.append('不一致时' + actions[item['on_mismatch']])
                lines.append(item['label'] + '（' + '，'.join(filter(None, parts)) + '）')
        return '\n'.join(lines) or '无已启用检测项'
    if key in FLAGS:
        return '启用' if value in (1, '1', True) else '关闭'
    if value in ('', None):
        return '未填写'
    return str(CHOICES[key].get(value, value) if key in CHOICES else value)


def _active_fields(domain, values):
    fields = FIELDS[domain]
    if domain == 'telnet' and values.get('only_power_off_on'):
        return fields[:1]
    if domain == 'property_consistency' and not values.get('enabled'):
        return fields[:1]
    if domain == 'connect_wifi':
        if not values.get('enable'):
            return fields[:1]
        hidden = set()
        if not values.get('choose_wireless_card'):
            hidden.add('wireless_card_name')
        if values.get('connection_test_mode') == 'unified':
            hidden.update(('test_2g_enable', 'test_5g_enable'))
        if values.get('security_source') != 'manual':
            hidden.update(('auth_mode', 'cipher'))
        if not values.get('wireless_ping_enable'):
            hidden.add('wireless_ping_target')
        return [(k, label) for k, label in fields if k not in hidden]
    return fields


def questions(settings, draft):
    notice = draft.get('notice', {})
    for key in ('retry', 'failure'):
        display = ('推送' if notice[key] else '不推送') if key in notice else '待明确'
        yield Question('notice', key, NOTICE[key], display)
    if notice.get('retry') or notice.get('failure'):
        yield Question('notice', 'destination', NOTICE['destination'],
                       _display('notice', 'destination', notice.get('destination', 'webhook')))
        if notice.get('destination', 'webhook') == 'webhook':
            yield Question('push', 'at_all', '群通知 @所有人', _display('push', 'at_all', settings['push'].get('at_all')))
    for domain in FIELDS:
        values = settings.get(domain, {})
        for key, label in _active_fields(domain, values):
            if domain == 'order' and key == 'items' and 'enabled_command_checks' in values:
                continue
            yield Question(domain, key, label, _display(domain, key, values.get(key)))


def next_question(settings, draft):
    reviewed = draft.get('reviewed', ())
    checked = draft.get('checked', {})
    for item in questions(settings, draft):
        if item.needs_value:
            return item
        if item.domain == 'notice':
            if item.key in draft.get('notice', {}) or item.key == 'destination' and 'push' in reviewed:
                continue
        elif (item.domain in reviewed or checked.get(item.id) == item.display
              or item.key in draft.get('values', {}).get(item.domain, {})):
            continue
        return item
    return None


def configuration_summary(settings, draft):
    sections = {key: [] for key in DOMAINS}
    count = settings.get('order', {}).get('enabled_command_checks')
    if count is not None:
        sections['order'].append(f'已启用 {count} 项命令检测' if count else '本次跳过命令检测')
    displayed = set()
    for item in questions(settings, draft):
        domain = 'push' if item.domain == 'notice' else item.domain
        sections[domain].append(item.label + ' ' + item.display)
        displayed.add(item.id)
    # Edits to inactive fields are also saved by the editor and belong in the preview.
    for domain, edits in draft.get('values', {}).items():
        labels = dict(FIELDS.get(domain, ()))
        labels.update(dingtalk_flag='项目自动推送', at_all='群通知 @所有人', baud_rate='波特率',
                      selected_profile='电源配置', telnet_enable='Telnet 开启方式')
        for key in edits:
            if domain == 'order' and key == 'items' and count is not None:
                continue
            if domain + '.' + key not in displayed:
                sections[domain].append(labels.get(key, key) + ' ' + _display(domain, key, settings[domain][key]))
    return '\n'.join(DOMAINS[key].split('：')[0] + '：' + '，'.join(values) for key, values in sections.items())
