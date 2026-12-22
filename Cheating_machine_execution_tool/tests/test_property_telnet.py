"""Offline transcripts for the property checker's restricted Telnet channel."""
from dataclasses import replace
import re
import time
import unittest
from unittest.mock import Mock, patch

from line_check_assistant.test_item_config_store import TelnetSettings
from src.core.property_telnet import PropertyTelnetClient, PropertyTelnetError


VERSION = 'Device.DeviceInfo.SoftwareVersion'
REQUEST = """ubus call bbf.shell get '{"path":"Device.DeviceInfo.SoftwareVersion","optional":{"proto":"web"}}'"""
OK = (0, '{\r\n "SoftwareVersion": "v2 # > { }"\r\n}')
MISSING = (4, 'Command failed: Not found')


class Transcript:
    """Simulate a shell echo, prompts and fragmented output without opening a socket."""
    def __init__(self, settings, responses):
        self.settings = settings
        self.responses = list(responses)
        self.text = 'Login:' if settings.login_success_flag == '>' else ''
        self.sent = []
        self.commands = []
        self.fragments = []
        self.error = None
        self.closed = 0
        self.reject = False
        self.incomplete = False

    def cursor(self):
        return len(self.text.encode())

    def wait_for_any(self, markers, timeout, cursor):
        assert 0 < timeout <= .05
        history = self.text.encode()[cursor:].decode().lower()
        return next((marker for marker in markers if marker.lower() in history), None)

    def write(self, data):
        self.sent.append(data)
        self.text += self.settings.login_success_flag if self.settings.telnet_no_user_password_flag else 'Login:'

    def send_line(self, line, sensitive=False):
        self.sent.append(line)
        if sensitive:
            if line == self.settings.user:
                self.text += 'Password:'
            elif line == self.settings.password:
                self.text += 'Login incorrect' if self.reject else self.settings.login_success_flag
            else:
                raise AssertionError('unexpected credential')
        elif line in ('sh', ''):
            self.text += '#'
        else:
            packet = re.fullmatch(
                r"""printf '\\n(DP[0-9a-f]+)B\\n'; (ubus [^;]+); printf '\\n\1E:%s\\n' """ + re.escape('"$?"'),
                line)
            assert packet is not None
            tag, command = packet.groups()
            self.commands.append(command)
            status, response = self.responses.pop(0)
            self.text += line + '\r\n{"stale":"old"}\r\n' + tag + 'B\r\n'
            self.text += response
            if not self.incomplete:
                self.fragments = ['\r\n' + tag + 'E:', str(status) + '\r\nroot@dut:# ']

    def peek_since(self, cursor):
        if self.fragments:
            self.text += self.fragments.pop(0)
        return self.text.encode()[cursor:].decode()

    def close(self):
        self.closed += 1


class PropertyTelnetTests(unittest.TestCase):
    def make_client(self, *responses, **changes):
        settings = replace(TelnetSettings(user='fixture-user', password='fixture-password', port=10023), **changes)
        self.wire = Transcript(settings, responses)
        self.factory = Mock(return_value=self.wire)
        self.budget = Mock()
        self.budget.remaining.return_value = 2.5
        self.logs = []
        self.client = PropertyTelnetClient('192.0.2.2', '192.0.2.1', settings, self.budget,
                                           self.logs.append, session_factory=self.factory)
        self.addCleanup(self.client.close)
        self.factory.assert_not_called()
        return self.client

    def test_bound_login_and_precisely_framed_multiline_json(self):
        client = self.make_client(OK)
        self.assertEqual(client.bbfdm_get(client.login(), VERSION, {'proto': 'web'}),
                         [0, {'SoftwareVersion': 'v2 # > { }'}])
        self.factory.assert_called_once_with(bind_ip='192.0.2.2', device_host='192.0.2.1',
                                             device_port=10023, connect_timeout=2.5)
        self.assertEqual(self.wire.sent[:3], [b'\r', 'fixture-user', 'fixture-password'])
        self.assertEqual(self.wire.commands, [REQUEST])
        self.assertIn(REQUEST, '\n'.join(self.logs))
        for token in ('fixture-user', 'fixture-password', 'v2 #', 'stale', 'root@dut'):
            self.assertNotIn(token, '\n'.join(self.logs))
        client.close()
        client.close()
        self.assertEqual(self.wire.closed, 1)

    def test_no_auth_and_cms_post_login_are_limited(self):
        client = self.make_client(telnet_no_user_password_flag=1, timeout=1, login_after_input_str='ignored')
        client.login()
        self.assertEqual(self.factory.call_args.kwargs['connect_timeout'], 1)
        self.assertEqual(self.wire.sent, [b'\r'])
        for post in ('  sh ', ''):
            client = self.make_client(login_success_flag='>', login_after_input_str=post)
            with patch('src.core.property_telnet.time.monotonic', side_effect=[0, 1]):
                client.login()
            self.assertEqual(self.wire.sent, ['fixture-user', 'fixture-password', post.strip()])
        for post in ('busybox sh', 'sh;other', 'sh\r\n'):
            client = self.make_client(login_success_flag='>', login_after_input_str=post)
            with self.assertRaisesRegex(PropertyTelnetError, 'telnet_post_login_unsupported'):
                client.login()
            self.factory.assert_not_called()

    def test_login_rejected_or_interrupted_sends_no_ubus_command(self):
        client = self.make_client()
        self.wire.reject = True
        with self.assertRaisesRegex(PropertyTelnetError, 'telnet_login_failed'):
            client.login()
        with self.assertRaisesRegex(PropertyTelnetError, 'telnet_login_failed'):
            client.bbfdm_get('', VERSION)
        self.assertFalse(self.wire.commands)
        client = self.make_client()
        self.budget.remaining.side_effect = [1, 1, .5, TimeoutError()]
        with self.assertRaises(TimeoutError):
            client.login()
        self.assertEqual(self.wire.sent, [b'\r'])
        client = self.make_client()
        self.factory.side_effect = RuntimeError('fixture-password')
        with self.assertRaises(PropertyTelnetError) as caught:
            client.login()
        self.assertEqual(caught.exception.reason, 'connection_failed')
        self.assertNotIn('fixture-password', str(caught.exception) + str(self.logs))

    def test_only_registered_paths_and_fixed_web_option_can_be_sent(self):
        client = self.make_client()
        session = client.login()
        for path in ("Device.DeviceInfo.SerialNumber';other", 'Device.WiFi.SSID.0.BSSID',
                     'Device.WiFi.SSID.1.BSSID\n', 'Device.PPP.Interface.',
                     'Device.WiFi.AccessPoint.1.Security.X_SDMC_Key', 'Device.WiFi.SSID.1234567.BSSID'):
            with self.assertRaisesRegex(PropertyTelnetError, 'telnet_path_forbidden'):
                client.bbfdm_get(session, path)
        with self.assertRaisesRegex(PropertyTelnetError, 'telnet_path_forbidden'):
            client.bbfdm_get(session, VERSION, {'other': 'value'})
        self.assertFalse(self.wire.commands)

    def test_service_fallback_requires_evidence_and_is_per_session(self):
        for missing in ([(4, "Object 'bbf.shell' not found")], [MISSING, MISSING]):
            with self.subTest(missing=missing):
                client = self.make_client(*missing, OK, (0, '{"BSSID":"AA:BB:CC:DD:EE:FF"}'))
                session = client.login()
                self.assertIn('SoftwareVersion', client.bbfdm_get(session, VERSION)[1])
                self.assertIn('BSSID', client.bbfdm_get(session, 'Device.WiFi.SSID.11.BSSID')[1])
                self.assertEqual(self.wire.commands[0], REQUEST)
                if len(missing) == 2:
                    self.assertEqual(self.wire.commands[1], 'ubus list bbf.shell')
                self.assertEqual(self.wire.commands[-2], REQUEST.replace('bbf.shell', 'bbfdm'))
                self.assertIn('ubus call bbfdm get', self.wire.commands[-1])
        client = self.make_client((4, 'Service bbf.shell not found'), (4, 'Service bbfdm not found'))
        with self.assertRaisesRegex(PropertyTelnetError, 'telnet_service_missing'):
            client.bbfdm_get(client.login(), VERSION)
        self.assertEqual(len(self.wire.commands), 2)

    def test_missing_field_or_unconfirmed_service_never_changes_name(self):
        client = self.make_client(MISSING, (0, 'bbf.shell'), OK, MISSING)
        session = client.login()
        self.assertEqual(client.bbfdm_get(session, VERSION), [0, {}])
        self.assertIn('SoftwareVersion', client.bbfdm_get(session, VERSION)[1])
        self.assertEqual(client.bbfdm_get(session, VERSION), [0, {}])
        self.assertEqual(self.wire.commands, [REQUEST, 'ubus list bbf.shell', REQUEST, REQUEST])
        for listing in ((6, 'Command failed: Permission denied'), (0, ''), (0, '  \r\n')):
            client = self.make_client(MISSING, listing)
            with self.assertRaises(PropertyTelnetError):
                client.bbfdm_get(client.login(), VERSION)
            self.assertEqual(self.wire.commands, [REQUEST, 'ubus list bbf.shell'])

    def test_healthy_status_codes_do_not_hide_valid_properties(self):
        client = self.make_client((0, '{"error":0,"error_code":"0","FaultCode":0,"SoftwareVersion":"a"}'))
        self.assertEqual(client.bbfdm_get(client.login(), VERSION)[1]['SoftwareVersion'], 'a')

    def test_graceful_eof_ends_prompt_and_response_wait(self):
        client = self.make_client(input_user_flag='never')
        self.wire._closed = True
        with self.assertRaisesRegex(PropertyTelnetError, 'connection_failed'):
            client.login()
        client = self.make_client(OK)
        session = client.login()
        self.wire._closed = True
        with self.assertRaisesRegex(PropertyTelnetError, 'connection_failed'):
            client.bbfdm_get(session, VERSION)

    def test_no_failover_for_denial_garbage_error_json_or_other_object(self):
        for failure in ((6, 'Command failed: Permission denied'), (4, 'Object other not found'),
                        (3, 'Command failed: Method not found'), (0, '{"error":"Object bbf.shell not found"}'),
                        (0, '[]'), (0, '{} {}'), (0, '{"a":0,"a":1}'), (0, '{"a":NaN}'),
                        (0, '{"a":"fixture-raw'), (0, '{"x":"' + 'x' * 262144 + '"}')):
            client = self.make_client(failure)
            with self.assertRaises(PropertyTelnetError) as caught:
                client.bbfdm_get(client.login(), VERSION)
            self.assertEqual(self.wire.commands, [REQUEST])
            self.assertNotIn('fixture-raw', str(caught.exception) + str(self.logs))

    def test_incomplete_frame_cannot_be_reused_after_timeout(self):
        client = self.make_client(OK)
        session = client.login()
        self.wire.incomplete = True
        deadline = time.monotonic() + .06

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError()
            return left

        self.budget.remaining.side_effect = remaining
        with self.assertRaises(TimeoutError):
            client.bbfdm_get(session, VERSION)
        self.assertEqual(self.wire.commands, [REQUEST])
