"""飞书挂测通知专用的 Windows IPv4 直连。只读网卡，不改全局 DNS、代理或路由。"""
from contextlib import ExitStack, contextmanager
import http.client
import ipaddress
import json as jsonlib
import re
import socket
import ssl
import struct
import subprocess
import threading
import time

import certifi
import requests

from line_check_assistant.subprocess_window import hidden_window_kwargs
from src.core.wireless_ip import adapters_ipv4, resolve_ipv4


_HOST = 'open.feishu.cn'
_PATHS = ('/open-apis/auth/v3/tenant_access_token/internal',
          '/open-apis/im/v1/messages?receive_id_type=chat_id')
_MAX_RESPONSE = 1024 * 1024
_SYNTHETIC = ipaddress.ip_network('198.18.0.0/15')
_NON_INTERNET = re.compile(
    r'clash|mihomo|tun(?:nel)?(?:\b|\d)|wintun|tap-windows|vpn|virtual|vlan|loopback|'
    r'虚拟|回环|隧道|测试|串口|(?:^|[ _-])(?:dut|test)(?:\d|[ _-]|$)', re.I)

# 固定脚本，不拼接任何配置、项目名或凭据。物理网卡也可能是有默认网关的测试专网。
_QUERY = """$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)
$ips=@(Get-NetIPAddress -AddressFamily IPv4 -PolicyStore ActiveStore)
$routes=@(Get-NetRoute -AddressFamily IPv4 -PolicyStore ActiveStore | Where-Object {
    $_.DestinationPrefix -eq '0.0.0.0/0' -and $_.State -eq 'Alive' -and
    $_.NextHop -ne '0.0.0.0' -and $null -ne $_.InterfaceMetric
})
$rows=foreach ($nic in Get-NetAdapter -Physical) {
    if (!$nic.HardwareInterface -or $nic.Virtual -or $nic.InterfaceType -notin @(6,71) -or
        $nic.InterfaceOperationalStatus -ne 1 -or $nic.MediaConnectState -ne 1) {continue}
    $index=$nic.InterfaceIndex
    $route=$routes | Where-Object {$_.InterfaceIndex -eq $index} |
        Sort-Object { [long]$_.RouteMetric + $_.InterfaceMetric } | Select-Object -First 1
    if (!$route) {continue}
    $local=@($ips | Where-Object {$_.InterfaceIndex -eq $index})
    [PSCustomObject]@{
        guid=[string]$nic.InterfaceGuid; index=$index; name=[string]$nic.Name
        description=[string]$nic.InterfaceDescription
        wireless=($nic.InterfaceType -eq 71)
        metric=([long]$route.RouteMetric + $route.InterfaceMetric)
        addresses=@($local | ForEach-Object { [string]$_.IPAddress })
        sources=@($local | Where-Object {$_.AddressState -eq 'Preferred' -and !$_.SkipAsSource} |
            ForEach-Object { [string]$_.IPAddress })
    }
}
ConvertTo-Json -Compress -Depth 4 -InputObject @($rows)
"""


class FeishuNetworkError(RuntimeError):
    """仅向上层传递安全原因，原始 HTTP、系统错误及密钥不进入日志。"""
    def __init__(self, message, retryable=True, *, unknown=False, cancelled=False):
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.unknown = unknown
        self.cancelled = cancelled


def _remaining(stop, deadline, *, unknown=False):
    if stop.is_set():
        raise FeishuNetworkError('飞书直连已取消', retryable=False, cancelled=True, unknown=unknown)
    left = deadline - time.monotonic()
    if left <= 0:
        raise FeishuNetworkError('飞书直连超时', unknown=unknown)
    return left


def _query(stop, deadline):
    deadline = min(deadline, time.monotonic() + 6)
    _remaining(stop, deadline)
    with subprocess.Popen(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', _QUERY],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **hidden_window_kwargs()) as process:
        try:
            while True:
                try:
                    output, _ = process.communicate(timeout=min(.15, _remaining(stop, deadline)))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    if process.returncode or len(output) > 1024 * 1024:
        raise FeishuNetworkError('无法读取 Windows 物理网卡和默认路由')
    return jsonlib.loads(output.decode('utf-8-sig'))


def _key(value):
    return value.strip().strip('{}').casefold()


def _excluded(row, addresses, excluded):
    blocked = {_key(value) for value in excluded}
    if row.get('wireless') and 'wifi:host' in blocked:
        return True
    return bool(blocked.intersection({_key(row['guid']), _key(row['name']), *addresses}))


def list_adapters(stop, excluded=(), *, deadline=float('inf')):
    """按活动默认路由的综合跃点数排序。用 GUID 标识网卡，每次重新取得索引与地址。"""
    try:
        rows = _query(stop, deadline)
        result = []
        for row in sorted(rows, key=lambda r: (r['metric'], r['index'])):
            name, guid = row['name'].strip(), _key(row['guid'])
            if (not guid or not name or row['index'] <= 0 or _NON_INTERNET.search(name + ' ' + row['description'])
                    or _excluded(row, row['addresses'], excluded)):
                continue
            for source in row['sources']:
                ip = ipaddress.IPv4Address(source)
                if (ip.is_unspecified or ip.is_link_local or ip.is_loopback or ip.is_multicast
                        or ip.is_reserved or ip in _SYNTHETIC):
                    continue
                result.append(dict(guid=guid, name=name, ip=source, index=row['index'], wireless=row['wireless']))
                break
        return result
    except FeishuNetworkError:
        raise
    except Exception:
        raise FeishuNetworkError('无法核实 Windows 物理网卡和默认路由') from None


def verify_adapter(adapter, excluded):
    # 网卡可能在排队、DNS 查询或获取令牌后被禁用、被测试占用或被重用索引。
    owners = [row for row in adapters_ipv4() if any(ip == adapter['ip'] for ip, _ in row['addresses'])]
    if len(owners) == 1:
        nic = owners[0]
        if (nic['up'] and _key(nic['guid']) == adapter['guid'] and nic['index'] == adapter['index']
                and nic['name'] == adapter['name']
                and not _excluded(adapter, [ip for ip, _ in nic['addresses']], excluded)):
            return
    raise FeishuNetworkError('直连网卡或源地址已变化、被占用或归属不唯一')


def _resolve(adapter, stop, deadline):
    try:
        ips = resolve_ipv4(_HOST, adapter['index'], stop, lambda: None,
                           timeout=min(3, _remaining(stop, deadline)))
        addresses = [ipaddress.IPv4Address(ip) for ip in ips]
    except Exception:
        _remaining(stop, deadline)
        raise FeishuNetworkError('指定网卡 DNS 解析飞书域名失败或超时') from None
    if not addresses or any(ip in _SYNTHETIC or not ip.is_global or ip.is_multicast or ip.is_reserved
                            for ip in addresses):
        raise FeishuNetworkError('指定网卡 DNS 返回虚拟或非公网地址，已拒绝连接')
    return [str(ip) for ip in addresses]


@contextmanager
def _interruptible(sock, stop, deadline):
    # socket 超时按每次读写计算，另设整次请求的截止时间，避免缓慢响应拖住退出。
    done = threading.Event()

    def watch():
        while not done.wait(.1):
            if stop.is_set() or time.monotonic() >= deadline:
                try:
                    # 只中断底层 TCP。SSLSocket.shutdown 会先解除 TLS 封装，不能与写线程并发。
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                except OSError:
                    pass
                return

    thread = threading.Thread(target=watch, name='feishu-direct-deadline', daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


@contextmanager
def _channel(context, adapter, address, stop, deadline, connect_deadline):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
            raw.bind((adapter['ip'], 0))
            raw.setsockopt(socket.IPPROTO_IP, getattr(socket, 'IP_UNICAST_IF', 31),
                           struct.pack('!I', adapter['index']))
            sock = context.wrap_socket(raw, server_hostname=_HOST, do_handshake_on_connect=False)
    except OSError:
        raise FeishuNetworkError('飞书直连绑定指定网卡失败') from None
    with sock, _interruptible(sock, stop, deadline):
        try:
            sock.settimeout(min(2, _remaining(stop, connect_deadline)))
            sock.connect((address, 443))
        except OSError:
            raise FeishuNetworkError('飞书直连 TCP 连接失败或超时') from None
        try:
            sock.settimeout(min(3, _remaining(stop, connect_deadline)))
            sock.do_handshake()
        except ssl.SSLCertVerificationError:
            raise FeishuNetworkError('飞书 TLS 证书校验失败', retryable=False) from None
        except OSError:
            raise FeishuNetworkError('飞书直连 TLS 握手失败或超时') from None
        yield sock


def _post(sock, path, body, headers):
    conn = http.client.HTTPConnection(_HOST, 443)
    conn.auto_open = False  # 只允许在已验证的 TLS 连接上发出请求，禁止库自行解析或重连。
    conn.sock = sock
    try:
        conn.request('POST', path, body=body, headers={
            'Host': _HOST, 'Content-Type': 'application/json', 'Connection': 'close', **headers})
        with conn.getresponse() as raw:
            if 300 <= raw.status < 400:
                raise FeishuNetworkError('飞书直连拒绝 HTTP 重定向', retryable=False)
            content = raw.read(_MAX_RESPONSE + 1)
            if len(content) > _MAX_RESPONSE:
                raise FeishuNetworkError('飞书直连响应超出大小限制', retryable=False, unknown=True)
            if raw.length:
                raise FeishuNetworkError('飞书直连响应不完整', unknown=True)
            result = requests.Response()
            result.status_code = raw.status
            result.encoding = 'utf-8'
            result._content, result._content_consumed = content, True
            return result
    finally:
        conn.close()


class DirectRequester:
    """仅供单次通知使用。令牌和消息使用同一物理出口，禁止回退系统代理。"""
    def __init__(self, mode, guid, stop, emit, excluded=lambda: (), guard=lambda: True):
        self.mode, self.guid = mode, _key(guid or '')
        self.stop, self.emit, self.excluded = stop, emit, excluded
        self.guard = guard
        self.adapter = None

    def _candidates(self, deadline):
        if self.adapter is not None:
            return [self.adapter]
        if self.mode not in ('auto', 'fixed') or (self.mode == 'fixed' and not self.guid):
            raise FeishuNetworkError('飞书直连方式或指定网卡无效', retryable=False)
        rows = list_adapters(self.stop, self.excluded(), deadline=deadline)
        if self.mode == 'fixed':
            rows = [r for r in rows if r['guid'] == self.guid]
            if len(rows) != 1:
                raise FeishuNetworkError('指定直连网卡不可用或已被测试占用')
        if not rows:
            raise FeishuNetworkError('未找到可用的物理上网网卡')
        return rows

    def _open(self, stack, deadline):
        candidates = self._candidates(deadline)
        context = ssl.create_default_context(cafile=certifi.where())
        error = FeishuNetworkError('飞书直连失败')
        for i, adapter in enumerate(candidates):
            # 失联的首选网卡可能有很多 A 记录，须给后续物理网卡留出机会。
            left = _remaining(self.stop, deadline)
            connect_deadline = min(deadline, time.monotonic() + left / (len(candidates) - i))
            try:
                verify_adapter(adapter, self.excluded())
                if self.adapter is None:
                    mode = '自动直连' if self.mode == 'auto' else '指定网卡直连'
                    self.emit(f"{mode}，通过 {adapter['name']}（{adapter['ip']}）解析飞书域名")
                addresses = _resolve(adapter, self.stop, connect_deadline)
            except FeishuNetworkError as exc:
                error = exc
                continue
            for address in addresses:
                _remaining(self.stop, deadline)
                if time.monotonic() >= connect_deadline:
                    error = FeishuNetworkError('飞书直连建立连接超时')
                    break
                try:
                    sock = stack.enter_context(_channel(context, adapter, address, self.stop,
                                                        deadline, connect_deadline))
                except FeishuNetworkError as exc:
                    if not exc.retryable:
                        raise
                    error = exc
                    continue
                _remaining(self.stop, deadline)
                verify_adapter(adapter, self.excluded())
                self.adapter = adapter
                self.emit(f"直连网卡 {adapter['name']}（{adapter['ip']}），飞书 TLS 证书校验通过")
                return sock
        _remaining(self.stop, deadline)
        raise error

    def _request(self, timeout, post=None):
        deadline = time.monotonic() + min(10, timeout)
        _remaining(self.stop, deadline)
        writing = False
        try:
            with ExitStack() as stack:
                sock = self._open(stack, deadline)
                sock.settimeout(_remaining(self.stop, deadline))
                if post is None:
                    return dict(self.adapter)
                # DNS and TLS may outlive the original binding or delivery window.
                if not self.guard():
                    raise FeishuNetworkError('通知已取消或过期，未发送请求', retryable=False, cancelled=True)
                _remaining(self.stop, deadline)
                # 一旦开始写请求，绝不在本层重发或改用其他地址。
                writing = True
                return post(sock)
        except FeishuNetworkError:
            _remaining(self.stop, deadline, unknown=writing)
            raise
        except Exception:
            _remaining(self.stop, deadline, unknown=writing)
            raise FeishuNetworkError('飞书直连请求失败或响应异常', unknown=writing) from None

    def probe(self, timeout=10):
        """只验证指定出口的 DNS 和 TLS，既不发送 HTTP 请求，也不使用应用凭据。"""
        return self._request(timeout)

    def __call__(self, method, url, *, json, headers, timeout=10, allow_redirects=False):
        path = next((p for p in _PATHS if url == 'https://' + _HOST + p), None)
        if (method != 'POST' or not path or allow_redirects or set(headers) - {'Authorization'}):
            raise FeishuNetworkError('只允许直连飞书通知接口，禁止重定向', retryable=False)
        try:
            body = jsonlib.dumps(json, ensure_ascii=False, allow_nan=False).encode('utf-8')
        except (ValueError, TypeError):
            raise FeishuNetworkError('飞书通知请求内容无法编码', retryable=False) from None
        return self._request(timeout, lambda sock: _post(sock, path, body, headers))
