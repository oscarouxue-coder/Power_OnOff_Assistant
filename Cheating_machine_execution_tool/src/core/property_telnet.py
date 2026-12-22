"""属性检测专用的锁源 Telnet 会话，只允许读取指定的 UBUS 属性。"""
import json
import re
import secrets
import time

from .telnet_transport import TelnetSession
from .ubus_http_client import UBUS_SERVICE_BBFDM


_PATHS = frozenset((
    'Device.DeviceInfo.SoftwareVersion', 'Device.DeviceInfo.HardwareVersion',
    'Device.DeviceInfo.SerialNumber', 'Device.Ethernet.Link.', 'Device.IP.Interface.',
    'Device.WiFi.X_SDMC_Mapping_2G', 'Device.WiFi.X_SDMC_Mapping_5G', 'Device.WiFi.SSID.',
))
_INSTANCE_PATH = re.compile(
    r'Device\.(?:WiFi\.SSID\.[1-9][0-9]{0,5}\.BSSID|Ethernet\.VLANTermination\.[1-9][0-9]{0,5}\.VLANID)')
_LOGIN_FAILURES = ('login incorrect', 'login failed', 'authentication failed', 'access denied', 'permission denied')
_NOT_FOUND = re.compile(r'(?:Command failed:\s*)?(?:Object )?Not found\.?', re.I)
_MAX_RESPONSE = 262144


class PropertyTelnetError(RuntimeError):
    """仅向属性服务传递固定原因码，避免原始连接异常或回显进入日志。"""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _object(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError('duplicate JSON field')
    return result


def _invalid_constant(_):
    raise ValueError('invalid JSON number')


def _payload(body):
    try:
        result = json.loads(body, object_pairs_hook=_object, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise PropertyTelnetError('protocol_error') from None
    if not isinstance(result, dict) or '\ufffd' in body:
        raise PropertyTelnetError('protocol_error')
    for name, value in result.items():
        if name.casefold().replace('_', '') in ('error', 'errors', 'fault', 'faultcode', 'errorcode'):
            if value not in (None, 0, '0', '', [], {}):
                raise PropertyTelnetError('telnet_command_failed')
    return result


def _missing_service(body, service):
    name = r"""['"]?""" + re.escape(service) + r"""['"]?"""
    return re.fullmatch(
        r'(?:ubus:\s*|Command failed:\s*)?(?:service|object)\s+(?:'
        + name + r'\s+(?:not found|does not exist)|not found:\s*' + name + r')\.?', body, re.I)


class PropertyTelnetClient:
    def __init__(self, bind_ip, device_host, telnet, budget, emit, *, session_factory=TelnetSession):
        self.bind_ip, self.device_host = bind_ip, device_host
        self.telnet, self.budget, self.emit = telnet, budget, emit
        self._factory = session_factory
        self._session = None
        self._ready = False
        self._service = UBUS_SERVICE_BBFDM
        self._resolved = False

    def _ensure_connected(self):
        # TelnetSession 的 reader 遇到正常 EOF 时只标记关闭，error 仍为空。
        if getattr(self._session, 'error', None) or getattr(self._session, '_closed', False) is True:
            raise PropertyTelnetError('connection_failed')

    def _expect(self, prompt, cursor):
        while True:
            marker = self._session.wait_for_any(
                (*_LOGIN_FAILURES, prompt), min(.05, self.budget.remaining()), cursor)
            self.budget.remaining()
            if self._session.cursor() - cursor > 65536 or marker in _LOGIN_FAILURES:
                raise PropertyTelnetError('telnet_login_failed')
            self._ensure_connected()
            if marker == prompt:
                return

    def login(self):
        settings = self.telnet
        cms = settings.login_success_flag == '>'
        post = settings.login_after_input_str.strip(' ') if cms else ''
        if post not in ('', 'sh'):
            raise PropertyTelnetError('telnet_post_login_unsupported')
        if self._session is not None:
            raise PropertyTelnetError('telnet_login_failed')
        self._service = UBUS_SERVICE_BBFDM
        self._resolved = False
        self.emit(f'连接 Telnet {self.device_host}:{settings.port}，锁定源 IP {self.bind_ip}')
        try:
            self._session = self._factory(
                bind_ip=self.bind_ip, device_host=self.device_host, device_port=settings.port,
                connect_timeout=min(settings.timeout, self.budget.remaining()))
            self.budget.remaining()
            cursor = 0
            if settings.telnet_no_user_password_flag:
                self._session.write(b'\r')
            else:
                # CMS 已经发来的 Login: 也有效。初始回车会被视为空用户名。
                if not cms:
                    cursor = self._session.cursor()
                    self._session.write(b'\r')
                self._expect(settings.input_user_flag, cursor)
                cursor = self._session.cursor()
                self._session.send_line(settings.user, sensitive=True)
                self._expect(settings.input_password_flag, cursor)
                cursor = self._session.cursor()
                self._session.send_line(settings.password, sensitive=True)
            self._expect(settings.login_success_flag, cursor)
            self.emit('Telnet 登录成功')
            if cms:
                self.budget.remaining()
                self._session.send_line(post)
                self.emit('Telnet 登录后已下发：' + (post or '仅回车'))
                until = time.monotonic() + 1
                while (left := until - time.monotonic()) > 0:
                    self._ensure_connected()
                    time.sleep(min(.025, self.budget.remaining(), left))
            self.budget.remaining()
            self._ready = True
            return ''
        except (TimeoutError, PropertyTelnetError):
            raise
        except (OSError, RuntimeError):
            raise PropertyTelnetError('connection_failed') from None

    def _command(self, command):
        """首尾标志独占一行，过滤命令回显、提示符和上一条命令的迟到数据。"""
        tag = 'DP' + secrets.token_hex(8)
        packet = f"printf '\\n{tag}B\\n'; {command}; printf '\\n{tag}E:%s\\n' \"$?\""
        cursor = self._session.cursor()
        self.budget.remaining()
        self._session.send_line(packet)
        self.emit('下发 Telnet 只读命令：' + command)
        while True:
            self.budget.remaining()
            if self._session.cursor() - cursor > _MAX_RESPONSE + 4096:
                raise PropertyTelnetError('protocol_error')
            text = self._session.peek_since(cursor)
            if len(text) > _MAX_RESPONSE + 4096:
                raise PropertyTelnetError('protocol_error')
            end = re.search(r'(?m)^' + tag + r'E:([0-9]{1,3})\r*\n', text)
            if end:
                start = re.search(r'(?m)^' + tag + r'B\r*\n', text)
                if not start or start.end() >= end.start():
                    raise PropertyTelnetError('protocol_error')
                body = text[start.end():end.start()].rstrip('\r\n')
                if len(body.encode('utf-8')) > _MAX_RESPONSE:
                    raise PropertyTelnetError('protocol_error')
                self.budget.remaining()
                return int(end[1]), body.strip()
            self._ensure_connected()
            time.sleep(min(.025, self.budget.remaining()))

    def _absent(self, body):
        if _missing_service(body, self._service):
            return True
        if not _NOT_FOUND.fullmatch(body):
            if re.search(r'permission denied|access denied|not permitted', body, re.I):
                raise PropertyTelnetError('telnet_permission_denied')
            raise PropertyTelnetError('telnet_command_failed')
        # CLI 的 Not found 也可能指属性路径，不能以此认定服务缺失。
        if self._resolved:
            return False
        status, listing = self._command('ubus list ' + self._service)
        if not status and listing == self._service:
            return False
        if status and (_NOT_FOUND.fullmatch(listing) or _missing_service(listing, self._service)):
            return True
        if re.search(r'permission denied|access denied|not permitted', listing, re.I):
            raise PropertyTelnetError('telnet_permission_denied')
        raise PropertyTelnetError('telnet_command_failed')

    def bbfdm_get(self, session_id, path, optional=None):
        """保持 HTTP 只读适配器的返回格式。Telnet 不需要 RPC session。"""
        if not isinstance(path, str) or (path not in _PATHS and not _INSTANCE_PATH.fullmatch(path)):
            raise PropertyTelnetError('telnet_path_forbidden')
        if optional is not None and optional != {'proto': 'web'}:
            raise PropertyTelnetError('telnet_path_forbidden')
        if not self._ready:
            raise PropertyTelnetError('telnet_login_failed')
        request = json.dumps({'path': path, 'optional': {'proto': 'web'}}, separators=(',', ':'))
        try:
            while True:
                status, body = self._command(f"ubus call {self._service} get '{request}'")
                if not status:
                    payload = _payload(body)
                    self._resolved = True
                    self.budget.remaining()
                    return [0, payload]
                if not self._absent(body):
                    self._resolved = True
                    return [0, {}]
                if self._service == 'bbfdm':
                    raise PropertyTelnetError('telnet_service_missing')
                self.emit('UBUS 服务 bbf.shell 不存在，本次 Telnet 会话改用 bbfdm')
                self._service = 'bbfdm'
                self._resolved = False
        except (TimeoutError, PropertyTelnetError):
            raise
        except (OSError, RuntimeError):
            raise PropertyTelnetError('connection_failed') from None

    def close(self):
        session, self._session = self._session, None
        self._ready = False
        if session is not None:
            session.close()
