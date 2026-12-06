"""Render anonymous pages in an owned Chromium profile with mediated GET requests."""
import base64
from contextlib import ExitStack
import http.client
import json
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, quote_plus, urlsplit

from websockets.sync.client import connect

from src.core.ai_web_search import SearchUnavailable, public_url
from src.core.gateway_browser import browser_command, find_gateway_browser
from src.core.public_web import Page, checked_page, fetch, readable_status


_SNAPSHOT = """(() => ({
 url:location.href, title:document.title, ready:document.readyState,
 text:(document.body?.innerText || '').slice(0,700000),
 truncated:(document.body?.innerText || '').length>700000,
 links:Array.from(document.querySelectorAll('a[href]')).slice(0,300)
       .map(a=>[a.innerText.trim().slice(0,160),a.href])
}))()"""


def _target(profile, process, check):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and process.poll() is None:
        check()
        try:
            port = int((Path(profile) / 'DevToolsActivePort').read_text().splitlines()[0])
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
            try:
                conn.request('GET', '/json/list')
                targets = json.loads(conn.getresponse().read(65536))
                return next(t['webSocketDebuggerUrl'] for t in targets if t['type'] == 'page')
            finally:
                conn.close()
        except (OSError, ValueError, IndexError, StopIteration):
            time.sleep(.08)
    raise SearchUnavailable('独立浏览器启动失败。')


class RenderSession:
    def __init__(self, ws, first, check, search_results=False):
        self.search_results = search_results
        self.ws, self.first, self.check = ws, first, check
        self.serial = self.total = self.requests = 0
        self.deadline = time.monotonic() + 25

    def send(self, method, params=None):
        self.serial += 1
        self.ws.send(json.dumps(dict(id=self.serial, method=method, params=params or {})))
        return self.serial

    def resource(self, event):
        req = event['request']
        identifier = event['requestId']
        self.requests += 1
        if self.requests > 150 or self.total > 12 * 1024 * 1024:
            raise SearchUnavailable('动态网页超过单次读取限额。')
        permitted = (req['method'] == 'GET' and public_url(req['url'])
                     and event['resourceType'] in ('Document', 'Stylesheet', 'Script', 'Fetch', 'XHR'))
        if self.search_results and event['resourceType'] != 'Document':
            permitted = False
        if permitted:
            try:
                self.check()
                resource = self.first if req['url'] == self.first.url else fetch(req['url'], self.check, follow=False)
                if event['resourceType'] == 'Document' and resource.status >= 400:
                    readable_status(resource.status)
                headers = [dict(name=k, value=v) for k, v in resource.headers if k.lower() not in
                           ('set-cookie', 'content-length', 'transfer-encoding', 'connection', 'upgrade',
                            'alt-svc', 'link', 'report-to', 'reporting-endpoints')]
                self.total += len(resource.data)
                self.check()
                self.send('Fetch.fulfillRequest', dict(requestId=identifier, responseCode=resource.status,
                          responseHeaders=headers, body=base64.b64encode(resource.data).decode('ascii')))
                return
            except InterruptedError:
                raise
            except (SearchUnavailable, OSError, http.client.HTTPException):
                if event['resourceType'] == 'Document':
                    raise
        self.send('Fetch.failRequest', dict(requestId=identifier, errorReason='BlockedByClient'))

    def call(self, method, params=None):
        wanted = self.send(method, params)
        while time.monotonic() < self.deadline:
            self.check()
            try:
                msg = json.loads(self.ws.recv(timeout=.2))
            except TimeoutError:
                continue
            if msg.get('method') == 'Fetch.requestPaused':
                self.resource(msg['params'])
            elif msg.get('id') == wanted:
                if 'error' in msg:
                    raise SearchUnavailable('独立浏览器未能执行页面读取。')
                return msg.get('result', {})
        raise SearchUnavailable('动态网页渲染超时。')

    def read(self):
        self.call('Network.setBypassServiceWorker', {'bypass': True})
        self.call('Fetch.enable', {'patterns': [{'urlPattern': '*'}]})
        expression = _SNAPSHOT
        if self.search_results:
            expression = expression.replace('a[href]', 'li.b_algo h2 a[href]').replace('a.innerText', 'a.textContent')
        self.call('Page.navigate', {'url': self.first.url})
        since = time.monotonic()
        previous = None
        first_content = None
        while time.monotonic() < self.deadline:
            value = self.call('Runtime.evaluate', dict(expression=expression, returnByValue=True))
            snapshot = value.get('result', {}).get('value') or {}
            body = snapshot.get('text', '').strip()
            if snapshot.get('ready') == 'complete' and body and public_url(snapshot.get('url')):
                now = time.monotonic()
                first_content = first_content or now
                if previous != body:
                    previous, since = body, now
                if now - since >= 1 or now - first_content >= 3:
                    links = tuple(dict.fromkeys((label, url) for label, url in snapshot.get('links', ())
                                                if label and public_url(url)))
                    if snapshot.get('truncated'):
                        body += '\n（动态页面超过读取上限，仅取得前 700000 字。）'
                    return checked_page(Page(snapshot['url'], snapshot.get('title', ''), body, links))
            time.sleep(.12)
        raise SearchUnavailable('动态页面未加载出可读取的正文。')


def render(resource, check, *, search_results=False):
    try:
        executable = find_gateway_browser()
    except RuntimeError:
        raise SearchUnavailable('读取此动态页面需要安装 Microsoft Edge 或 Google Chrome。') from None
    with ExitStack() as stack:
        profile = stack.enter_context(tempfile.TemporaryDirectory(prefix='dutpilot-public-web-'))
        # A reserved, non-listening proxy port makes every unmediated browser request fail closed.
        blocker = stack.enter_context(socket.socket())
        blocker.bind(('127.0.0.1', 0))
        args = browser_command(executable, profile, blocker.getsockname()[1], headless=True)
        args[-1:-1] = ['--disable-component-update', '--disable-breakpad', '--disable-crash-reporter',
                       '--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
                       '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost']
        check()
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            target = _target(profile, process, check)
            if urlsplit(target).hostname != '127.0.0.1':
                raise SearchUnavailable('独立浏览器未建立本地控制连接。')
            with connect(target, proxy=None, open_timeout=3, close_timeout=1, max_size=6 * 1024 * 1024) as ws:
                try:
                    return RenderSession(ws, resource, check, search_results).read()
                finally:
                    ws.send(json.dumps(dict(id=0, method='Browser.close')))
        finally:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


def browser_search(query, check):
    result = fetch('https://www.bing.com/search?q=' + quote_plus(query), check)
    readable_status(result.status)
    page = render(result, check, search_results=True)
    sources = []
    for title, url in page.links:
        host = urlsplit(url).hostname
        if host == 'bing.com' or host.endswith('.bing.com'):
            if urlsplit(url).path != '/ck/a':
                continue
            encoded = parse_qs(urlsplit(url).query).get('u', [''])[0]
            if not encoded.startswith('a1'):
                continue
            try:
                url = base64.urlsafe_b64decode(encoded[2:] + '===').decode('utf-8')
            except (ValueError, UnicodeError):
                continue
        if public_url(url) and not any(existing == url for _, existing in sources):
            sources.append((re.sub(r'〔来源\d+〕', '', title), url))
        if len(sources) == 5:
            break
    if not sources:
        raise SearchUnavailable('公开搜索页没有返回可核实的结果链接。')
    return 'Bing 公开搜索页结果\n' + '\n'.join(f'{name}〔来源{i}〕' for i, (name, _) in enumerate(sources, 1)), tuple(sources)
