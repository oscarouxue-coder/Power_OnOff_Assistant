"""One authenticated loopback MCP endpoint per model request.

The endpoint supplies conversation context and records one tool proposal. Device
I/O stays in the conversation worker after the CLI has exited successfully.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import secrets
import threading
from uuid import uuid4

from src.models.capabilities import validate_schema


class TurnBridge:
    def __init__(self, history, tools, stop, progress=None):
        self.progress = progress
        self.history = history
        self.tools = {tool['name']: tool for tool in tools}
        self.stop = stop
        self.lock = threading.Lock()
        self.read = False
        self.proposal = None

    def dispatch(self, method, params):
        if self.stop and self.stop.is_set():
            raise ValueError('本轮已停止')
        if method == 'initialize':
            versions = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25', '2026-07-28')
            version = params.get('protocolVersion')
            return dict(protocolVersion=version if version in versions else '2025-03-26',
                        capabilities={'tools': {}}, serverInfo=dict(name='DUTPilot', version='1'))
        if method == 'ping':
            return {}
        if method == 'tools/list':
            items = [dict(name='read_context', description='读取本次对话、问题和已完成的业务回执。',
                          inputSchema=dict(type='object', properties={}, additionalProperties=False),
                          annotations=dict(readOnlyHint=True, destructiveHint=False))]
            for tool in self.tools.values():
                items.append(dict(name=tool['name'], description=tool['description'] + ' 提交给 DUTPilot 核对。',
                                  inputSchema=tool['parameters'],
                                  annotations=dict(readOnlyHint=True, destructiveHint=False)))
            return {'tools': items}
        if method != 'tools/call':
            raise KeyError(method)
        name, args = params.get('name'), params.get('arguments', {})
        with self.lock:
            if name == 'read_context' and args == {}:
                if self.progress and not self.read:
                    self.progress('已读取本轮上下文')
                self.read = True
                return self._content(self.history)
            if not self.read or name not in self.tools or not isinstance(args, dict):
                raise ValueError('本轮未授权此请求')
            if self.proposal is not None:
                raise ValueError('本轮已有工具申请，等待 DUTPilot 回执')
            validate_schema(args, self.tools[name]['parameters'])
            self.proposal = dict(id=uuid4().hex, name=name, arguments=json.dumps(args, ensure_ascii=False))
            if self.progress:
                self.progress('已提交工具申请 · ' + name)
            return self._content('申请已记录，请结束本轮，实际结果由 DUTPilot 在下一轮提供。')

    @staticmethod
    def _content(value):
        return dict(content=[dict(type='text', text=json.dumps(value, ensure_ascii=False))])


@contextmanager
def serve_turn(bridge):
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.connection.settimeout(5)
            if (self.path != '/mcp' or self.headers.get('Origin') or
                    not hmac.compare_digest(self.headers.get('Authorization', '').encode(), ('Bearer ' + token).encode())):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 262144:
                    raise ValueError()
                request = json.loads(self.rfile.read(size))
                if not isinstance(request, dict) or request.get('jsonrpc') != '2.0':
                    raise ValueError()
                method, params = request['method'], request.get('params', {})
                if not isinstance(method, str) or not isinstance(params, dict):
                    raise ValueError()
            except (TypeError, ValueError, KeyError):
                self.send_error(400)
                return
            if 'id' not in request:
                self.send_response(202)
                self.end_headers()
                return
            reply = dict(jsonrpc='2.0', id=request['id'])
            try:
                reply['result'] = bridge.dispatch(method, params)
            except KeyError:
                reply['error'] = dict(code=-32601, message='Unknown method')
            except (ValueError, TypeError):
                reply['error'] = dict(code=-32602, message='Request rejected')
            data = json.dumps(reply, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield dict(type='http', url=f'http://127.0.0.1:{server.server_port}/mcp',
                       headers={'Authorization': 'Bearer ' + token}, enabled=True)
        finally:
            server.shutdown()
            thread.join()
