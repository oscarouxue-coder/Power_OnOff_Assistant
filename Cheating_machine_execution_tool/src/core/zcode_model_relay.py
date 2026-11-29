"""Single-turn model transport for ZCode, using the DUTPilot account and route."""
from contextlib import contextmanager
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
from uuid import uuid4

import requests

from src.core.ai_client import request_url
from src.core.ai_source_ip import SourceIpAdapter, require_source_ip


_PROTOCOLS = {
    'chat_completions': ('openai-chat-completions', 'chat/completions'),
    'responses': ('openai-responses', 'responses'),
}
_BODY_LIMIT = 16 * 1024 * 1024


def provider_config(profile, port, token):
    provider = 'dutpilot-project-model'
    api, _ = _PROTOCOLS[profile.protocol]
    return dict(schemaVersion=1, config=dict(
        providerConfigRules=dict(providerRules=[dict(
            providerId=provider, providerName='DUTPilot', config=dict(
                group='standard-personal', access=dict(type='api-key', apiKey=token),
                api=dict(type=api, baseUrl=f'http://127.0.0.1:{port}/v1'),
                personalModelIds=[profile.model]))]),
        modelConfigRules=dict(providerModelRules=[], manualProviderModelRules=[]),
        defaultModelSelection=dict(providerId=provider, modelId=profile.model)))


def _close_socket(connection):
    if connection is not None:
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _response_socket(response):
    connection = response.raw.connection
    sock = getattr(connection, 'sock', None)
    if sock is not None:
        return sock
    # Closing a urllib3 response from another thread can wait on an active read.
    # The HTTPResponse reader also holds the socket for Connection: close replies.
    reader = getattr(getattr(response.raw, '_fp', None), 'fp', None)
    return getattr(getattr(reader, 'raw', None), '_sock', None)


@contextmanager
def serve_model(profile, key, stop, emit=None):
    _, route = _PROTOCOLS[profile.protocol]
    url = request_url(profile.base_url, route)
    require_source_ip(profile.source_ip)
    token = uuid4().hex
    closing = threading.Event()
    lock = threading.Lock()
    sockets = set()
    in_flight = threading.Lock()

    def stopped():
        return stop.is_set() or closing.is_set()

    def authorize(request):
        request.headers['Authorization'] = 'Bearer ' + key
        return request

    @contextmanager
    def track(connection):
        with lock:
            if stopped():
                raise InterruptedError
            if connection is not None:
                sockets.add(connection)
        try:
            yield
        finally:
            with lock:
                sockets.discard(connection)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *args):
            pass

        def reply(self, status, content_type):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True

        def error(self, status, message):
            self.reply(status, 'application/json')
            self.wfile.write(json.dumps(dict(error=dict(message=message))).encode())

        def do_POST(self):
            try:
                with track(self.connection):
                    if not compare_digest(self.headers.get('Authorization', '').encode(), ('Bearer ' + token).encode()):
                        self.error(403, 'Model request denied')
                        return
                    if self.path != '/v1/' + route:
                        self.error(404, 'Model route unavailable')
                        return
                    try:
                        size = int(self.headers.get('Content-Length', '0'))
                        if not 0 < size <= _BODY_LIMIT or self.headers.get('Transfer-Encoding'):
                            raise ValueError
                        body = json.loads(self.rfile.read(size))
                        if not isinstance(body, dict) or body.get('model') != profile.model:
                            raise ValueError
                    except (ValueError, UnicodeError):
                        self.error(400, 'Invalid bound model request')
                        return
                    if not in_flight.acquire(blocking=False):
                        self.error(429, 'Model request already in progress')
                        return
                    try:
                        self.forward(body)
                    finally:
                        in_flight.release()
            except (InterruptedError, OSError):
                pass

        def forward(self, body):
            try:
                require_source_ip(profile.source_ip)
            except ValueError:
                if emit:
                    emit('[ZCode 模型] 指定出口 IP 已不可用，跳过请求')
                self.error(503, 'Configured source address unavailable')
                return
            if stopped():
                return
            if emit:
                emit(f'[ZCode 模型] 发起 {route} 请求 · 出口 IP {profile.source_ip or "自动选择"}')
            with requests.Session() as session:
                if profile.source_ip:
                    session.mount(url.split(':', 1)[0] + '://', SourceIpAdapter(profile.source_ip))
                try:
                    response = session.post(url, json=body, auth=authorize, headers={'Accept-Encoding': 'identity'},
                        timeout=(min(10, profile.timeout), profile.timeout),
                        allow_redirects=False, stream=True)
                except requests.RequestException:
                    if not stopped():
                        if emit:
                            emit('[ZCode 模型] 上游连接失败')
                        self.error(502, 'Upstream model connection failed')
                    return
                with response, track(_response_socket(response)):
                    status = response.status_code
                    if not 200 <= status < 300:
                        if emit:
                            emit(f'[ZCode 模型] 上游请求失败（HTTP {status}）')
                        self.error(502 if status < 400 else status, f'Upstream model HTTP {status}')
                        return
                    content_type = response.headers.get('Content-Type', 'application/json')
                    streaming = content_type.split(';', 1)[0].strip().lower() == 'text/event-stream'
                    self.reply(status, 'text/event-stream' if streaming else 'application/json')
                    total = 0
                    line = bytearray()
                    unchunked_events = streaming and not response.raw.chunked
                    try:
                        for chunk in response.iter_content(1 if unchunked_events else 8192):
                            if stopped():
                                return
                            total += len(chunk)
                            if total > _BODY_LIMIT:
                                if emit:
                                    emit('[ZCode 模型] 上游回复超出本轮容量')
                                return
                            if unchunked_events:
                                line.extend(chunk)
                                if chunk != b'\n':
                                    continue
                                self.wfile.write(line)
                                line.clear()
                            else:
                                self.wfile.write(chunk)
                        if line:
                            self.wfile.write(line)
                    except requests.RequestException:
                        if emit and not stopped():
                            emit('[ZCode 模型] 上游响应中断')
                        return
                    if emit:
                        emit(f'[ZCode 模型] 上游回复完成（HTTP {status}）')

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield provider_config(profile, server.server_port, token)
        finally:
            with lock:
                closing.set()
                for connection in sockets:
                    _close_socket(connection)
            server.shutdown()
            thread.join()
