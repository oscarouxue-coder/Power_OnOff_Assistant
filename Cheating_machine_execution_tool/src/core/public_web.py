"""Anonymous, bounded retrieval of public web resources and network time."""
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
import http.client
import certifi
import ipaddress
import json
import os
import re
import socket
import ssl
import struct
import zlib
from time import monotonic
from uuid import uuid4
from urllib.parse import quote, urldefrag, urljoin, urlsplit, urlunsplit

from src.core.ai_web_search import SearchUnavailable, public_url


MAX_BYTES = 3 * 1024 * 1024
SLICE = 12000
_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) DUTPilot/1.0'


def public_addresses(host, port, kind, check):
    answers = socket.getaddrinfo(host, port, type=kind)
    # Transparent proxies sometimes synthesize only benchmark addresses for all domains.
    # Obtain real public records over verified TLS, never connect to a synthetic address.
    benchmark = ipaddress.ip_network('198.18.0.0/15')
    if answers and not re.fullmatch(r'[0-9.:]+', host) and all(
            ipaddress.ip_address(item[-1][0]) in benchmark for item in answers):
        reply = fetch('https://8.8.8.8/resolve?name=' + quote(host) + '&type=A', check, follow=False)
        readable_status(reply.status)
        records = json.loads(reply.data)
        if records.get('Status') != 0:
            raise SearchUnavailable('无法取得目标的公开 DNS 记录。')
        answers = [(socket.AF_INET, kind, 0, '', (str(ipaddress.IPv4Address(rr['data'])), port))
                   for rr in records.get('Answer', ()) if rr.get('type') == 1]
        if not answers:
            raise SearchUnavailable('目标没有可核对的公网地址。')
    for _, _, _, _, address in answers:
        ip = ipaddress.ip_address(address[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or
                ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or
                                     ip in ipaddress.ip_network('64:ff9b::/96'))):
            raise SearchUnavailable('目标解析到非公网地址，已停止访问。')
    return answers


@dataclass(frozen=True)
class Resource:
    url: str
    status: int
    headers: tuple
    data: bytes

    def header(self, name):
        return next((v for k, v in self.headers if k.lower() == name), '')

    def unpacked(self):
        encoding = self.header('content-encoding').strip().lower()
        if not encoding or encoding == 'identity':
            return self
        if encoding not in ('gzip', 'deflate'):
            raise SearchUnavailable('网站使用了暂不支持的内容编码。')
        try:
            decoder = zlib.decompressobj(31 if encoding == 'gzip' else zlib.MAX_WBITS)
            data = decoder.decompress(self.data, MAX_BYTES + 1)
        except zlib.error:
            raise SearchUnavailable('网站返回的压缩正文无效。') from None
        if len(data) > MAX_BYTES or decoder.unconsumed_tail or not decoder.eof or decoder.unused_data:
            raise SearchUnavailable('压缩网页超过读取上限或未完整返回。')
        headers = tuple((k, v) for k, v in self.headers if k.lower() not in ('content-encoding', 'content-length'))
        return Resource(self.url, self.status, headers, data)

    def decode(self):
        match = re.search(r'charset=["\']?([\w-]+)', self.header('content-type'), re.I)
        if not match and 'html' in self.header('content-type').lower():
            prefix = self.data[:2048].decode('ascii', 'ignore')
            match = re.search(r'''<meta\b[^>]*?charset\s*=\s*["']?([\w-]+)''', prefix, re.I)
        try:
            return self.data.decode(match[1] if match else 'utf-8-sig', 'replace')
        except LookupError:
            return self.data.decode('utf-8', 'replace')


def fetch(url, check, *, follow=True):
    for _ in range(6):
        check()
        if not public_url(url):
            raise SearchUnavailable('只支持匿名访问的公开 HTTP 或 HTTPS 网址。')
        p = urlsplit(url)
        host = p.hostname.encode('idna').decode()
        port = p.port or (443 if p.scheme == 'https' else 80)
        target = urlunsplit(('', '', quote(p.path or '/', safe="/%:@!$&'()*+,;=-._~"),
                             quote(p.query, safe="/%?:@!$&'()*+,;=-._~"), ''))
        conn = http.client.HTTPConnection(host, port, timeout=6)
        deadline = monotonic() + 15
        try:
            for family, kind, proto, _, address in public_addresses(host, port, socket.SOCK_STREAM, check):
                check()
                sock = socket.socket(family, kind, proto)
                try:
                    sock.settimeout(min(5, max(.1, deadline - monotonic())))
                    sock.connect(address)
                except OSError:
                    sock.close()
                    if monotonic() >= deadline:
                        break
                    continue
                conn.sock = sock
                if p.scheme == 'https':
                    context = ssl.create_default_context()
                    context.load_verify_locations(cafile=certifi.where())
                    conn.sock = context.wrap_socket(sock, server_hostname=host)
                break
            if conn.sock is None:
                raise SearchUnavailable('无法连接到目标公网网站。')
            check()
            conn.request('GET', target, headers={'User-Agent': _AGENT, 'Accept-Encoding': 'identity'})
            with conn.getresponse() as reply:
                headers = tuple(reply.getheaders())
                if follow and reply.status in (301, 302, 303, 307, 308) and reply.getheader('Location'):
                    url = urljoin(url, reply.getheader('Location'))
                    continue
                parts = bytearray()
                while len(parts) <= MAX_BYTES:
                    check()
                    if monotonic() >= deadline:
                        raise SearchUnavailable('网页读取超时。')
                    chunk = reply.read1(min(65536, MAX_BYTES + 1 - len(parts)))
                    if not chunk:
                        return Resource(url, reply.status, headers, bytes(parts)).unpacked()
                    parts.extend(chunk)
                raise SearchUnavailable('网页超过单次读取大小限制。')
        finally:
            conn.close()
    raise SearchUnavailable('网页重定向次数过多。')


def readable_status(status):
    if status in (401, 403, 429):
        raise SearchUnavailable(f'网站限制匿名访问（HTTP {status}），可能需要登录、验证或稍后重试。')
    if not 200 <= status < 300:
        raise SearchUnavailable(f'网站返回 HTTP {status}，未取得正文。')


class HTMLText(HTMLParser):
    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.parts = []
        self.title = []
        self.links = []
        self.ignored = ''
        self.in_title = False
        self.anchor = None
        self.has_script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.ignored:
            return
        if tag == 'script':
            self.has_script = True
        if tag in ('script', 'style', 'noscript', 'template'):
            self.ignored = tag
        elif tag == 'title':
            self.in_title = True
        elif tag == 'a':
            self.anchor = (urljoin(self.url, attrs.get('href') or ''), [])
        elif tag in ('p', 'br', 'div', 'li', 'tr', 'article', 'h1', 'h2', 'h3'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored:
                self.ignored = ''
        elif tag == 'title':
            self.in_title = False
        elif tag == 'a' and self.anchor:
            href, words = self.anchor
            title = ' '.join(''.join(words).split())
            if title and public_url(href):
                self.links.append((title[:160], urldefrag(href).url))
            self.anchor = None

    def handle_data(self, data):
        if not self.ignored:
            if self.in_title:
                self.title.append(data)
            else:
                self.parts.append(data)
                if self.anchor:
                    self.anchor[1].append(data)


@dataclass(frozen=True)
class Page:
    url: str
    title: str
    text: str
    links: tuple


def read_page(url, check, *, dynamic=False):
    response = fetch(url, check)
    readable_status(response.status)
    mime = response.header('content-type').lower().partition(';')[0].strip()
    if mime in ('text/html', 'application/xhtml+xml'):
        doc = HTMLText(response.url)
        doc.feed(response.decode())
        doc.close()
        body = '\n'.join(line for line in (' '.join(x.split()) for x in ''.join(doc.parts).splitlines()) if line)
        if dynamic or doc.has_script and (len(body) < 280 or re.search(r'enable javascript|启用\s*JavaScript', body, re.I)):
            from src.core.public_web_browser import render
            return render(response, check)
        page = Page(response.url, ''.join(doc.title).strip(), body, tuple(dict.fromkeys(doc.links)))
    elif mime.startswith('text/') or mime.endswith(('+json', '/json', '+xml', '/xml')):
        content = response.decode()
        if mime.endswith(('json', '+json')):
            try:
                content = json.dumps(json.loads(content), ensure_ascii=False, indent=2)
            except ValueError:
                pass
        page = Page(response.url, urlsplit(response.url).hostname, content, ())
    else:
        raise SearchUnavailable('该链接返回的文件格式暂不支持正文阅读。')
    return checked_page(page)


def checked_page(page):
    if not page.text.strip():
        raise SearchUnavailable('页面没有可读取的公开正文。')
    if re.search(r'verify (?:you are|that you are) human|checking your browser|just a moment[. …]|百度安全验证|请完成安全验证|登录后(?:继续|查看)|sign in to continue', page.title + '\n' + page.text[:450], re.I):
        raise SearchUnavailable('网页要求登录或人机验证，未取得公开正文。')
    return page


def network_time(check):
    host = 'time.cloudflare.com'
    try:
        for family, kind, proto, _, addr in public_addresses(host, 123, socket.SOCK_DGRAM, check):
            check()
            with socket.socket(family, kind, proto) as sock:
                sock.settimeout(1)
                nonce = os.urandom(8)
                try:
                    sock.connect(addr)
                    check()
                    sock.send(b'\x23' + bytes(39) + nonce)
                    packet = sock.recv(512)
                except OSError:
                    continue
                check()
                if (len(packet) >= 48 and packet[0] & 7 == 4 and packet[0] >> 6 != 3
                        and 1 <= packet[1] <= 15 and packet[24:32] == nonce and any(packet[40:48])):
                    seconds, fraction = struct.unpack('!II', packet[40:48])
                    # NTP era rollover in 2036. Interpret dates in 1968–2104.
                    if seconds < 0x80000000:
                        seconds += 1 << 32
                    return (datetime.fromtimestamp(seconds - 2208988800 + fraction / 2**32, timezone.utc),
                            'Cloudflare NTP', 'https://developers.cloudflare.com/time-services/ntp/usage/')
    except InterruptedError:
        raise
    except (OSError, SearchUnavailable):
        pass
    # HTTPS fallback on networks that filter outbound UDP. A unique query avoids cached readings.
    endpoint = 'https://timeapi.io/api/time/current/zone?timeZone=Etc%2FUTC'
    reply = fetch(endpoint + '&request=' + uuid4().hex, check)
    readable_status(reply.status)
    try:
        value = json.loads(reply.data)
        if value['timeZone'] != 'Etc/UTC' or int(reply.header('age') or 0) > 1:
            raise ValueError
        instant = datetime(value['year'], value['month'], value['day'], value['hour'], value['minute'],
                           value['seconds'], value['milliSeconds'] * 1000, tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        raise SearchUnavailable('授时服务未返回有效的当前 UTC 时间。') from None
    check()
    return instant, 'TimeAPI 网络时间', endpoint
