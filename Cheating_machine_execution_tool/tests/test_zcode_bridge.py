from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from src.core.zcode_client import ZCodeClient
from src.core.zcode_mcp import TurnBridge, serve_turn
from src.core.zcode_model_relay import serve_model
from src.models.ai_diagnostics import ProviderProfile
from src.utils.ai_redaction import DiagnosticRedactor


class ZCodeBridgeTests(unittest.TestCase):
    def test_model_relay_pins_protocol_model_credential_and_source(self):
        seen = []
        release = threading.Event()
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                seen.append((self.path, self.client_address[0], self.headers['Authorization'], data))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(b'data: first\n\n')
                if release.wait(4):
                    self.wfile.write(b'data: second\n\n')

        with ThreadingHTTPServer(('127.0.0.1', 0), Upstream) as upstream:
            worker = threading.Thread(target=upstream.serve_forever, daemon=True)
            worker.start()
            try:
                for protocol, path in (('chat_completions', 'chat/completions'), ('responses', 'responses')):
                    with self.subTest(protocol=protocol):
                        release.clear()
                        source = ProviderProfile(model='fixture', protocol=protocol, source_ip='127.0.0.1')
                        upstream_url = f'http://127.0.0.1:{upstream.server_port}/fixture/{path}'
                        with patch('src.core.zcode_model_relay.request_url', return_value=upstream_url) as resolve, \
                                serve_model(source, 'fixture-upstream-key', threading.Event()) as config:
                            provider = config['config']['providerConfigRules']['providerRules'][0]['config']
                            self.assertNotIn('fixture-upstream-key', str(config))
                            self.assertEqual(provider['api']['type'], 'openai-' + protocol.replace('_', '-'))
                            url = provider['api']['baseUrl'] + '/' + path
                            headers = {'Authorization': 'Bearer ' + provider['access']['apiKey']}
                            def request(model, authorized=True):
                                return Request(url, json.dumps(dict(model=model)).encode(),
                                               headers=headers if authorized else {})
                            with self.assertRaises(HTTPError) as denied:
                                urlopen(request('fixture', authorized=False), timeout=2)
                            self.assertEqual(denied.exception.code, 403)
                            with self.assertRaises(HTTPError) as wrong_model:
                                urlopen(request('not-fixture'), timeout=2)
                            self.assertEqual(wrong_model.exception.code, 400)
                            with urlopen(request('fixture'), timeout=2) as response:
                                self.assertEqual(response.readline(), b'data: first\n')
                                release.set()
                                self.assertIn(b'data: second', response.read())
                            resolve.assert_called_once_with(source.base_url, path)
                        with self.assertRaises(URLError):
                            urlopen(request('fixture'), timeout=2)
            finally:
                release.set()
                upstream.shutdown()
                worker.join()
        self.assertEqual(seen, [
            ('/fixture/chat/completions', '127.0.0.1', 'Bearer fixture-upstream-key', {'model': 'fixture'}),
            ('/fixture/responses', '127.0.0.1', 'Bearer fixture-upstream-key', {'model': 'fixture'}),
        ])

    def test_cancelling_model_relay_disconnects_a_streaming_upstream(self):
        disconnected = threading.Event()

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(b'data: first\n\n')
                self.connection.settimeout(3)
                if self.rfile.read(1) == b'':
                    disconnected.set()

        with ThreadingHTTPServer(('127.0.0.1', 0), Upstream) as upstream:
            worker = threading.Thread(target=upstream.serve_forever, daemon=True)
            worker.start()
            try:
                stop = threading.Event()
                source = ProviderProfile(model='fixture')
                with patch('src.core.zcode_model_relay.request_url',
                           return_value=f'http://127.0.0.1:{upstream.server_port}/chat/completions'):
                    with serve_model(source, 'fixture-key', stop) as config:
                        provider = config['config']['providerConfigRules']['providerRules'][0]['config']
                        request = Request(provider['api']['baseUrl'] + '/chat/completions', b'{"model":"fixture"}',
                                          headers={'Authorization': 'Bearer ' + provider['access']['apiKey']})
                        with urlopen(request, timeout=2) as response:
                            self.assertEqual(response.readline(), b'data: first\n')
                            stop.set()
                    self.assertTrue(disconnected.wait(2), 'upstream stream did not close when the turn ended')
            finally:
                upstream.shutdown()
                worker.join()

    def test_unavailable_source_prevents_starting_model_relay(self):
        source = ProviderProfile(model='fixture', source_ip='192.0.2.8')
        with patch('src.core.ai_source_ip.list_source_ips', return_value=[]), \
                patch('src.core.zcode_model_relay.ThreadingHTTPServer') as server:
            with self.assertRaisesRegex(ValueError, '不在已启用'):
                with serve_model(source, 'fixture-key', threading.Event()):
                    self.fail('relay opened without its configured source address')
        server.assert_not_called()

    def test_process_failure_and_progress_have_safe_diagnostics(self):
        import sys
        from unittest.mock import patch
        from src.core.ai_client import ModelServiceError
        from src.core.zcode_client import _stderr_summary
        profile = ProviderProfile(protocol='zcode', base_url=sys.executable, model='fixture')
        logs, stages = [], []
        client = ZCodeClient(profile, DiagnosticRedactor(), logs.append, lambda _, stage: stages.append(stage))
        command = [sys.executable, '-c', 'import sys;print("401 private-fixture-token", file=sys.stderr);sys.exit(2)']
        with patch('src.core.zcode_client.make_profile', return_value=profile), patch(
                'src.core.zcode_client.launch_command', return_value=command):
            with self.assertRaisesRegex(ModelServiceError, '认证失败.*CLI 进程已启动.*workspace.log') as error:
                client.complete([])
            self.assertNotIn('private-fixture-token', str(error.exception) + str(logs))
            self.assertIn('CLI 进程已启动', stages)
        self.assertNotIn('private', _stderr_summary(b'unrecognized private message'))
        stages.clear()
        bridge = TurnBridge([], [], threading.Event(), stages.append)
        bridge.dispatch('tools/call', dict(name='read_context'))
        bridge.dispatch('tools/call', dict(name='read_context'))
        self.assertEqual(stages, ['已读取本轮上下文'])
        client.tool_result(dict(id='fake', name='read_serial_system'), {'error': 'blocked'})
        self.assertIn('受阻回执', stages[-1])

    def test_worker_stages_follow_real_bridge_events_and_timeout_or_cancel(self):
        import sys
        from unittest.mock import patch
        from src.core.ai_client import ModelServiceError
        profile = ProviderProfile(protocol='zcode', base_url=sys.executable, model='fixture', timeout=5)
        stages = []
        client = ZCodeClient(profile, DiagnosticRedactor(), progress=lambda _, value: stages.append(value))
        fixture = """import json, os
from pathlib import Path
from urllib.request import Request, urlopen
cfg = json.loads((Path(os.environ['HOME'])/'.zcode/cli/config.json').read_text())
ep = cfg['mcp']['servers']['dutpilot']
for tool in ('read_context','read_serial_system'):
    data = json.dumps(dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name=tool, arguments={}))).encode()
    with urlopen(Request(ep['url'], data=data, headers=ep['headers']), timeout=2) as reply:
        assert 'result' in json.load(reply)
print(json.dumps(dict(type='result',response='ok')))
"""
        schema = dict(type='object', properties={}, additionalProperties=False)
        def launch(script):
            return patch('src.core.zcode_client.launch_command', return_value=[sys.executable, '-c', script])
        with patch('src.core.zcode_client.make_profile', return_value=profile):
            with launch(fixture):
                reply = client.complete([], [dict(name='read_serial_system', description='', parameters=schema)])
                self.assertEqual(reply.calls[0]['name'], 'read_serial_system')
                self.assertEqual(stages[1:4], ['CLI 进程已启动', '已读取本轮上下文', '已提交工具申请 · read_serial_system'])
            with launch("import json;print(json.dumps(dict(type='result', response='ok')))"):
                with self.assertRaisesRegex(ModelServiceError, '未读取本轮 MCP'):
                    client.complete([])
            from dataclasses import replace
            client.profile = replace(profile, timeout=.2)
            with launch('import time;time.sleep(20)'):
                with self.assertRaisesRegex(ModelServiceError, '请求超时.*CLI 进程已启动'):
                    client.complete([])
                stopped = threading.Event()
                client.progress = lambda _, label: stopped.set() if label == 'CLI 进程已启动' else None
                with self.assertRaises(InterruptedError):
                    client.complete([], stop=stopped)

    def test_dut_mapping_reaches_zcode_read_context(self):
        from src.models.ai_session_scope import DUT_DISPLAY_INSTRUCTIONS, dut_mapping
        client = ZCodeClient(ProviderProfile(), DiagnosticRedactor())
        history = [dict(role='system', content=DUT_DISPLAY_INSTRUCTIONS),
                   dict(role='user', content=json.dumps({'dut_mapping': dut_mapping([1, 3])}))]
        payload = client.request_payload(history, [])
        self.assertIn('CH01', payload['messages'][0]['content'])
        self.assertEqual(json.loads(payload['messages'][1]['content'])['dut_mapping'],
                         [{'dut': 'DUT01', 'channel': 1}, {'dut': 'DUT03', 'channel': 3}])

    def test_only_bound_tools_and_sanitized_context_reach_cli(self):
        client = ZCodeClient(ProviderProfile(), DiagnosticRedactor(('fixture-api',)))
        history = [dict(role='user', content=json.dumps(dict(telnet_password='fixture-login',
                    message='fixture-login fixture-api')))]
        schema = dict(type='object', properties={}, additionalProperties=False)
        offered = [dict(name=n, parameters=schema, description=n)
                   for n in ('read_serial_system', 'run_dut_command')]
        payload = client.request_payload(history, offered)
        self.assertNotIn('fixture-', str(payload))
        self.assertEqual([t['name'] for t in payload['tools']], ['read_serial_system'])
        stop = threading.Event()
        bridge = TurnBridge(payload['messages'], payload['tools'], stop)
        call = dict(name='read_serial_system', arguments={})
        with self.assertRaises(ValueError):
            bridge.dispatch('tools/call', call)
        with serve_turn(bridge) as endpoint:
            request = Request(endpoint['url'], data=json.dumps(dict(jsonrpc='2.0', id=1,
                              method='tools/call', params=dict(name='read_context'))).encode())
            with self.assertRaises(HTTPError) as error:
                urlopen(request, timeout=2)
            self.assertEqual(error.exception.code, 403)
            for key, value in endpoint['headers'].items():
                request.add_header(key, value)
            with urlopen(request, timeout=2) as response:
                self.assertIn('result', json.load(response))
            with self.assertRaises(ValueError):
                bridge.dispatch('tools/call', dict(call, arguments={'command': 'other'}))
            bridge.dispatch('tools/call', call)
            self.assertEqual(bridge.proposal['name'], 'read_serial_system')
            with self.assertRaises(ValueError):
                bridge.dispatch('tools/call', call)
            stop.set()
            with self.assertRaises(ValueError):
                bridge.dispatch('tools/call', dict(name='read_context'))
