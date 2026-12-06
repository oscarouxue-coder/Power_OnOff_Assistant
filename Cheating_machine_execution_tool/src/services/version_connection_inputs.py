"""Connection settings for one version read. Overrides are held only by the host."""
from dataclasses import dataclass, field, replace
from ipaddress import IPv4Address

LABELS = {'bind_ip': '电脑网卡 IP', 'device_host': '样机管理 IP', 'user': 'Telnet 用户名',
          'password': 'Telnet 密码', 'input_user_flag': '用户名提示符',
          'input_password_flag': '密码提示符', 'login_success_flag': '登录成功提示符'}
ENDPOINTS = {'bind_ip': 'network_card_ip', 'device_host': 'device_manage_ip'}


@dataclass(frozen=True)
class VersionConnectionInputs:
    values: tuple = field(default=(), repr=False)

    def effective(self, number, channel, telnet):
        addresses, settings = {}, {}
        for target, key, value in self.values:
            if key in ENDPOINTS and target == number:
                addresses[ENDPOINTS[key]] = value
            elif target == 0 and key in LABELS and key not in ENDPOINTS:
                settings[key] = value
        return replace(channel, **addresses), replace(telnet, **settings)


def valid_ip(value):
    try:
        ip = IPv4Address(value)
        return not (ip.is_unspecified or ip.is_multicast or ip.is_loopback or int(ip) == 0xffffffff)
    except ValueError:
        return False


def required_inputs(channels, telnet, overrides=None):
    overrides = overrides or VersionConnectionInputs()
    missing = {}
    for channel in channels:
        number = int(channel.section.rsplit('_', 1)[1])
        effective, login = overrides.effective(number, channel, telnet)
        for key, attribute in ENDPOINTS.items():
            if not valid_ip(getattr(effective, attribute)):
                missing[number, key] = f'DUT{number:02d} {LABELS[key]}'
        if valid_ip(effective.device_manage_ip) and effective.device_manage_ip == effective.network_card_ip:
            for key in ENDPOINTS:
                missing[number, key] = f'DUT{number:02d} {LABELS[key]}（两个地址须不同）'
        required = ('login_success_flag',) if login.telnet_no_user_password_flag else (
            'user', 'password', 'input_user_flag', 'input_password_flag', 'login_success_flag')
        for key in required:
            value = getattr(login, key)
            if not (value if key == 'password' else value.strip()) and not (
                    key == 'password' and (0, key, '') in overrides.values):
                missing[0, key] = LABELS[key]
    return missing
