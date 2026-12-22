"""Offline Windows interface, DNS and TLS coverage for Feishu notifications."""
from io import BytesIO
import json
import socket
import ssl
import struct
import threading
import unittest
from unittest.mock import patch

from src.core import feishu_network as net
from src.core.feishu_client import FeishuApi


def nic(index=3, name='办公网', metric=10):
    ip = f'10.0.{index}.10'
    return dict(name=name, guid=f'{{NIC-{index}}}', description='Ethernet', metric=metric,
                addresses=[ip], sources=[ip], index=index, wireless=False)


def snapshot(row):
    return dict(name=row['name'], guid=row['guid'], up=True, index=row['index'],
                addresses=[(ip, 24) for ip in row['addresses']])


def reply(data, status=200):
    body = json.dumps(data).encode()
    return BytesIO(f'HTTP/1.1 {status} Reply\r\nContent-Length: {len(body)}\r\n\r\n'.encode() + body)


class AdapterTests(unittest.TestCase):
    def test_active_physical_route_order_and_all_occupancy_keys(self):
        for text in ('Get-NetAdapter -Physical', 'HardwareInterface', 'Get-NetRoute', 'ActiveStore',
                     'RouteMetric + $route.InterfaceMetric', 'InterfaceType -eq 71', 'Preferred', 'SkipAsSource'):
            self.assertIn(text, net._QUERY)
        used = nic(4)
        used['addresses'].append('10.19.0.2')
        rows = [nic(), nic(5, '上网口', 2), used, nic(6, 'USB'), nic(7, '业务网'),
                nic(8, '测试网'), nic(9, 'Mihomo'), nic(10, 'VLAN101'), nic(11, 'Meta Tunnel'),
                nic(12, '串口服务器'), dict(nic(13), sources=['169.254.1.2', '198.18.0.1'])]
        with patch.object(net, '_query', return_value=rows):
            self.assertEqual(net.list_adapters(threading.Event(), ['10.19.0.2', 'nic-6', '业务网']), [
                dict(name='上网口', guid='nic-5', ip='10.0.5.10', index=5, wireless=False),
                dict(name='办公网', guid='nic-3', ip='10.0.3.10', index=3, wireless=False)])

    def test_unreadable_inventory_and_cancel_do_not_expose_system_errors(self):
        stop = threading.Event()
        with patch.object(net.subprocess, 'Popen', side_effect=OSError('sensitive')) as process:
            with self.assertRaises(net.FeishuNetworkError) as caught:
                net.list_adapters(stop)
            self.assertNotIn('sensitive', str(caught.exception))
            stop.set()
            with self.assertRaisesRegex(net.FeishuNetworkError, '取消'):
                net.list_adapters(stop)
            self.assertEqual(process.call_count, 1)


class DirectTests(unittest.TestCase):
    def setUp(self):
        def replace(owner, name, **options):
            patcher = patch.object(owner, name, **options)
            self.addCleanup(patcher.stop)
            return patcher.start()

        self.stop, self.log, self.excluded = threading.Event(), [], []
        self.rows = [nic(), nic(4, '备用网卡', 20)]
        self.query = replace(net, '_query', return_value=self.rows)
        self.snapshot = replace(net, 'adapters_ipv4', return_value=list(map(snapshot, self.rows)))
        self.resolve = replace(net, 'resolve_ipv4', return_value=('1.1.1.1',))
        self.socket_factory = replace(socket, 'socket')
        self.raw = self.socket_factory.return_value.__enter__.return_value
        self.context = replace(ssl, 'create_default_context').return_value
        self.tls = self.context.wrap_socket.return_value
        self.tls.__enter__.return_value = self.tls
        for owner, key in ((socket, 'create_connection'), (socket, 'getaddrinfo'), (net.requests, 'request')):
            blocked = replace(owner, key, side_effect=AssertionError('系统网络回退'))
            self.addCleanup(blocked.assert_not_called)
        self.client = self.requester()

    def requester(self, mode='auto', guid=''):
        return net.DirectRequester(mode, guid, self.stop, self.log.append, lambda: self.excluded)

    def post(self, client=None):
        return (client or self.client)('POST', 'https://open.feishu.cn' + net._PATHS[1],
                                       json={'text': 'hidden-body'}, headers={'Authorization': 'Bearer private'})

    def test_fixed_probe_locks_source_interface_dns_and_sni_without_http(self):
        chosen = self.requester('fixed', '{NIC-4}').probe()
        self.assertEqual(chosen['name'], '备用网卡')
        self.assertEqual(self.resolve.call_args.args[:2], ('open.feishu.cn', 4))
        self.raw.bind.assert_called_once_with(('10.0.4.10', 0))
        self.raw.setsockopt.assert_called_once_with(socket.IPPROTO_IP, getattr(socket, 'IP_UNICAST_IF', 31),
                                                   struct.pack('!I', 4))
        self.context.wrap_socket.assert_called_once_with(
            self.raw, server_hostname='open.feishu.cn', do_handshake_on_connect=False)
        self.tls.connect.assert_called_once_with(('1.1.1.1', 443))
        self.tls.do_handshake.assert_called_once()
        self.tls.sendall.assert_not_called()

    def test_binding_expires_during_tls_no_http_or_credentials_written(self):
        self.client.guard = lambda: False
        with self.assertRaises(net.FeishuNetworkError) as error:
            self.client('POST', 'https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal',
                        json={'app_secret': 'not-on-wire'}, headers={})
        self.assertTrue(error.exception.cancelled)
        self.tls.do_handshake.assert_called_once()
        self.tls.sendall.assert_not_called()

    def test_real_http_serialization_token_then_message_same_adapter(self):
        self.tls.makefile.side_effect = [reply(dict(code=0, tenant_access_token='token-only', expire=72)),
                                         reply(dict(code=0, data={'message_id': 'accepted'}))]
        api = FeishuApi('app', 'private', requester=self.client)
        result = api.send_text('some-group', 'hidden-body', 'my-uuid')
        self.assertEqual(result['data']['message_id'], 'accepted')
        self.assertEqual(self.query.call_count, 1)
        self.assertEqual([call.args[1] for call in self.resolve.call_args_list], [3, 3])
        data = b''.join(call.args[0] for call in self.tls.sendall.call_args_list)
        self.assertEqual(data.count(b'Host: open.feishu.cn\r\n'), 2)
        self.assertIn(b'Authorization: Bearer token-only', data)
        self.assertIn(b'my-uuid', data)
        for secret in ('private', 'token-only', 'hidden-body', 'some-group'):
            self.assertNotIn(secret, str(self.log))

    def test_fixed_missing_or_occupied_never_uses_another_adapter(self):
        self.excluded.append('NIC-3')
        for guid in ('nic-3', 'nic-7', ''):
            with self.assertRaises(net.FeishuNetworkError):
                self.requester('fixed', guid).probe()
        self.resolve.assert_not_called()
        self.raw.bind.assert_not_called()

    def test_host_wifi_lease_excludes_renamed_wireless_in_both_modes(self):
        self.rows[0]['wireless'] = True
        self.excluded.append('wifi:host')
        with self.assertRaisesRegex(net.FeishuNetworkError, '指定直连网卡'):
            self.requester('fixed', 'nic-3').probe()
        self.assertEqual(self.client.probe()['guid'], 'nic-4')
        self.assertEqual([call.args[1] for call in self.resolve.call_args_list], [4])

    def test_new_host_wifi_lease_between_dns_and_write_blocks_credentials(self):
        self.rows[0]['wireless'] = True
        self.tls.do_handshake.side_effect = lambda: self.excluded.append('wifi:host')
        for mode, guid in (('auto', ''), ('fixed', 'nic-3')):
            self.excluded.clear()
            with self.assertRaisesRegex(net.FeishuNetworkError, '占用') as caught:
                self.post(self.requester(mode, guid))
            self.assertFalse(caught.exception.unknown)
        self.tls.sendall.assert_not_called()

    def test_automatic_candidate_fallback_only_before_post(self):
        self.resolve.side_effect = [TimeoutError('private'), ('1.1.1.1',)]
        self.assertEqual(self.client.probe()['guid'], 'nic-4')
        self.assertEqual(self.resolve.call_count, 2)
        self.tls.sendall.assert_not_called()

    def test_unreachable_first_interface_cannot_consume_second_interfaces_budget(self):
        self.resolve.return_value = ('1.1.1.1', '1.1.1.2', '1.1.1.3', '1.1.1.4')
        with patch.object(net.time, 'monotonic', return_value=0.0) as clock:
            def connect(_address):
                if self.raw.bind.call_args.args[0][0] == '10.0.3.10':
                    clock.return_value += self.tls.settimeout.call_args.args[0]
                    raise socket.timeout()

            self.tls.connect.side_effect = connect
            self.assertEqual(self.client.probe(timeout=4)['name'], '备用网卡')
            self.assertEqual(clock.return_value, 2)

    def test_fake_mixed_private_and_invalid_dns_never_connected(self):
        for bad in ('198.18.1.2', '198.19.1.7', '127.0.0.1', '10.1.0.1', '224.1.1.1', 'bad'):
            self.resolve.return_value = ('1.1.1.1', bad)
            with self.assertRaisesRegex(net.FeishuNetworkError, 'DNS'):
                self.post()
        self.raw.bind.assert_not_called()

    def test_recheck_when_adapter_changes_or_becomes_reserved(self):
        self.client.probe()
        self.snapshot.return_value[0]['guid'] = 'replacement'
        with self.assertRaisesRegex(net.FeishuNetworkError, '归属'):
            self.post()
        self.snapshot.return_value = list(map(snapshot, self.rows))
        self.tls.do_handshake.side_effect = lambda: self.excluded.append('10.0.3.10')
        with self.assertRaisesRegex(net.FeishuNetworkError, '占用'):
            self.post()
        self.tls.sendall.assert_not_called()

    def test_bind_failure_never_connects_and_bad_certificate_is_terminal(self):
        self.raw.setsockopt.side_effect = OSError('private')
        with self.assertRaisesRegex(net.FeishuNetworkError, '绑定'):
            self.post()
        self.tls.connect.assert_not_called()
        self.raw.setsockopt.side_effect = None
        self.tls.do_handshake.side_effect = ssl.SSLCertVerificationError('private')
        with self.assertRaisesRegex(net.FeishuNetworkError, '证书') as caught:
            self.post()
        self.assertFalse(caught.exception.retryable)
        self.assertFalse(caught.exception.unknown)
        self.tls.sendall.assert_not_called()

    def test_disallowed_urls_and_redirects_never_followed(self):
        for url in ('https://open.feishu.cn.evil.example/', 'http://open.feishu.cn' + net._PATHS[0],
                    'https://open.feishu.cn/open-apis/another'):
            with self.assertRaises(net.FeishuNetworkError):
                self.client('POST', url, json={}, headers={})
        self.raw.bind.assert_not_called()
        self.tls.makefile.return_value = reply({'raw': 'private'}, 302)
        with self.assertRaisesRegex(net.FeishuNetworkError, '重定向') as caught:
            self.post()
        self.assertFalse(caught.exception.retryable)
        self.tls.connect.assert_called_once()

    def test_disconnect_after_write_no_local_resend_or_payload_leak(self):
        self.tls.makefile.side_effect = OSError('Bearer private hidden-body')
        with self.assertRaises(net.FeishuNetworkError) as caught:
            self.post()
        self.assertTrue(caught.exception.retryable)
        self.assertTrue(caught.exception.unknown)
        self.assertNotIn('private', str(caught.exception))
        self.tls.connect.assert_called_once()

    def test_short_or_oversized_response_is_not_a_receipt(self):
        self.tls.makefile.side_effect = [
            BytesIO(b'HTTP/1.1 200 OK\r\nContent-Length: 70\r\n\r\n{}'),
            reply({'data': 'x' * net._MAX_RESPONSE})]
        for text in ('不完整', '超出'):
            with self.assertRaisesRegex(net.FeishuNetworkError, text) as caught:
                self.post()
            self.assertTrue(caught.exception.unknown)

    def test_stopped_after_write_has_unknown_outcome(self):
        def interrupt(*args):
            self.stop.set()
            raise OSError('sensitive')

        self.tls.makefile.side_effect = interrupt
        with self.assertRaises(net.FeishuNetworkError) as caught:
            self.post()
        self.assertTrue(caught.exception.cancelled)
        self.assertTrue(caught.exception.unknown)
        self.assertFalse(caught.exception.retryable)

    def test_pre_cancel_and_cancellation_during_tls(self):
        self.stop.set()
        with self.assertRaisesRegex(net.FeishuNetworkError, '取消'):
            self.post()
        self.query.assert_not_called()
        self.stop.clear()
        closed = threading.Event()
        self.socket_factory.shutdown.side_effect = lambda _sock, _how: closed.set()

        def handshake():
            self.stop.set()
            closed.wait(2)

        self.tls.do_handshake.side_effect = handshake
        with self.assertRaisesRegex(net.FeishuNetworkError, '取消') as caught:
            self.post()
        self.assertTrue(closed.is_set())
        self.socket_factory.shutdown.assert_called_once_with(self.tls, socket.SHUT_RDWR)
        self.tls.shutdown.assert_not_called()
        self.assertFalse(caught.exception.retryable)
        self.assertTrue(caught.exception.cancelled)
        self.assertFalse(caught.exception.unknown)
        self.tls.sendall.assert_not_called()
