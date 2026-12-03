"""Machine-owner grants for fixed read-only platform and paired-computer queries."""
from ipaddress import IPv4Address
import re
import secrets
import threading
import time

TEMPORARY_DEVICE = 'temporary.read'
_SECRET_FIELD = re.compile(r'(?i)(?:passw(?:or)?d|passwd|passphrase|(?:access[_-]?)?token|secret|authorization|'
                           r'private[_ -]?key|(?:api[_-]?)?key|psk|密码|口令)\s*["\']?\s*[:=]')


def external_serial_text(value):
    """Omit credential-bearing terminal lines before returning a remote observation."""
    text = re.sub(r'-----BEGIN [^-\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\n]*PRIVATE KEY-----|$)',
                  '<凭据已隐藏>', value, flags=re.I)
    return '\n'.join('<凭据已隐藏>' if _SECRET_FIELD.search(line) else line for line in text.splitlines())


def permits_endpoint(keys, key):
    if key in keys:
        return True
    if TEMPORARY_DEVICE not in keys or key in ('host.inventory', TEMPORARY_DEVICE):
        return False
    try:
        return endpoint_key(key) == key
    except (AttributeError, ValueError):
        return False


class DeviceReadApprovals:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = {}

    def request(self, root, key):
        now = time.monotonic()
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if v[1] > now}
            token = secrets.token_hex(5)
            self.pending[root, token] = (key, now + 300)
        return token

    def consume(self, root, token):
        with self.lock:
            record = self.pending.pop((root, token), None)
        if not record or record[1] <= time.monotonic():
            raise ValueError('设备连接确认已过期或不属于本成员')
        return record[0]

def endpoint_key(value):
    value = value.strip()
    if value in ('清单', 'host.inventory'):
        return 'host.inventory'
    if re.fullmatch(r'COM[1-9]\d{0,3}', value, re.I):
        return value.upper()
    addresses = value.split('>')
    if len(addresses) == 2:
        try:
            source, target = (IPv4Address(v.strip()) for v in addresses)
            if source != target and all(not (ip.is_unspecified or ip.is_multicast or int(ip) == 0xffffffff)
                                       for ip in (source, target)):
                return str(source) + '>' + str(target)
        except ValueError:
            pass
    raise ValueError('请填写明确的 COM 号或“源IPv4>目标IPv4”，例如 COM5、192.168.1.20>192.168.1.1。')


def request_for_key(key):
    from src.services.workspace_public_tools import PublicRequest
    key = endpoint_key(key)
    if key == 'host.inventory':
        return PublicRequest('inventory')
    if '>' in key:
        source, target = key.split('>')
        return PublicRequest('telnet_open', target, source)
    return PublicRequest('serial_open', key)


def query_key(text):
    text = text.strip().rstrip('。?!？！').strip()
    if text in ('查网卡和串口', '查看网卡和串口', '查询网卡和串口', '查看设备清单', '设备清单', '网卡和串口', 'host.inventory'):
        return 'host.inventory'
    serial = re.fullmatch(r'(?:读取|查看|检查)\s*(?:临时)?串口\s*(COM\d+)', text, re.I)
    if serial:
        return endpoint_key(serial[1])
    telnet = re.fullmatch(r'(?:检查|连接)\s*Telnet\s+([\d.]+)\s+源\s*IP\s*([\d.]+)', text, re.I)
    if telnet:
        return endpoint_key(telnet[2] + '>' + telnet[1])
    return ''


def parse_member_rules(text, platform):
    rules = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.strip().split(None, 2)
        if (len(fields) != 3 or fields[0] not in ('群', '私聊') or fields[1] == '*' or
                fields[0] == '私聊' and platform != 'feishu'):
            raise ValueError('每行填写“群 成员ID 目标列表”或“私聊 成员ID 目标列表”。')
        kind = 'group' if fields[0] == '群' else 'p2p'
        grants = rules.setdefault(kind, {}).setdefault(fields[1], [])
        for raw in fields[2].replace('，', ',').split(','):
            key = endpoint_key(raw)
            if key not in grants:
                grants.append(key)
    return rules


def member_rules_text(grants):
    return '\n'.join(('群' if chat == 'group' else '私聊') + ' ' + member + ' ' + ', '.join(keys)
        for chat in ('group', 'p2p') for member, keys in grants.get(chat, {}).items())


def member_keys(config, principal):
    rule = config.get('remote_device_access', {}).get(principal.platform, {})
    if (rule.get('robot'), rule.get('corp')) != (principal.robot, principal.corp):
        return ()
    if principal.chat_type == 'group' and rule.get('chat') != principal.chat:
        return ()
    keys = tuple(rule.get('members', {}).get(principal.chat_type, {}).get(principal.member, ()))
    named = rule.get('temporary', {}).get(principal.chat_type, ())
    if principal.member != '*' and isinstance(named, list) and principal.member in named:
        keys += (TEMPORARY_DEVICE,)
    return keys
