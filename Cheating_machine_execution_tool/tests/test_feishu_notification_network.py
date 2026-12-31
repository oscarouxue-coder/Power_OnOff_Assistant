"""Offline replay of the four-channel outage, network selection and notification lifetimes."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

from src.core.feishu_network import FeishuNetworkError
from src.services.batch_power_notifications import BatchPowerNotifications
from src.services.feishu_notification_network import read_settings, save_settings, workspace_network
from src.services.feishu_notifications import FeishuNotificationService, destination
from src.services.qt_feishu_notifications import QtFeishuNotifications


NIC = dict(name='办公有线', guid='81a70a0e-d901-413e-a35d-c6c818452fd1', ip='192.0.2.10', index=9)


class NotificationDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / 'test_project_config.ini'
        self.project.write_text('[project_info]\nproject_name=原项目\n', encoding='utf-8')
        self.config = dict(push_enabled=True, push_revision=1, app_id='app', app_secret='fixture-secret',
                           group='group', corp='tenant')
        self.store = SimpleNamespace(load=lambda: dict(self.config))
        self.logs = []
        self.ws = SimpleNamespace(directory=self.root, projects=SimpleNamespace(opened={}),
            resources=SimpleNamespace(lease_entries=lambda: ()), platform_config=lambda _: self.store)
        self.network = self.ws.feishu_notification_network = workspace_network(self.ws)
        self.now = 0
        self.api = Mock()
        self.worker = FeishuNotificationService(self.store, self.project, self.logs.append,
            autostart=False, clock=lambda: self.now, api_factory=lambda *_: self.api)
        self.worker.bind_workspace(self.ws)
        self.addCleanup(self.close_service)
        no_system = patch('src.core.feishu_client.requests.request', side_effect=AssertionError('no real HTTP'))
        self.system = no_system.start()
        self.addCleanup(no_system.stop)
        no_direct = patch('src.core.feishu_network.DirectRequester')
        self.direct = no_direct.start()
        self.addCleanup(no_direct.stop)
        self.direct.return_value.adapter = None

    def close_service(self):
        self.worker.begin_close()
        if self.worker.thread.ident is not None:
            self.worker.thread.join(2)
        self.assertTrue(self.worker.idle)

    def wait_for(self, check):
        limit = time.monotonic() + 5
        while not check():
            if time.monotonic() >= limit:
                self.fail(str(self.logs))
            time.sleep(.01)

    def advance(self, seconds):
        self.now += seconds
        self.worker.wake.set()

    def test_four_dut_outage_and_recovery_freezes_body_and_id(self):
        from src.core.feishu_client import FeishuApi
        self.worker.api_factory = FeishuApi
        online, sent = threading.Event(), []

        def request(method, url, **kw):
            if not online.is_set():
                raise FeishuNetworkError('指定网卡 DNS 解析飞书域名失败或超时')
            if '/auth/' in url:
                return Mock(status_code=200, json=lambda: dict(code=0, tenant_access_token='secret-token', expire=7200))
            sent.append(kw['json'])
            return Mock(status_code=200, json=lambda: dict(code=0))

        self.direct.return_value.side_effect = request
        self.direct.return_value.adapter = NIC
        for dut in range(5, 9):
            event = dict(id=f'event-{dut}', channel=dut, message='unsafe-original', cycle=dut + 10,
                         reason='command', verification_count=dut, command_interface='wl2',
                         command_cause='interface_missing', command_cause_uniform=True, command_rule='link_up')
            self.assertTrue(self.worker.enqueue(event))
            event.update(reason='ping', cycle=100, command_interface='wl0', command_cause='no_reply')
        self.worker.thread.start()
        self.wait_for(lambda: self.worker.pending_retries == 4)
        self.assertFalse(sent)
        self.assertEqual(self.direct.call_count, 4)
        self.assertEqual(self.direct.call_args.args[:2], ('auto', ''))
        self.assertTrue(any('DUT08' in line and 'DNS' in line and '5秒' in line for line in self.logs))
        self.project.write_text('[project_info]\nproject_name=新项目', encoding='utf-8')
        online.set()
        self.advance(5)
        self.wait_for(lambda: not self.worker.busy)
        self.assertEqual([x['uuid'] for x in sent], [f'event-{i}' for i in range(5, 9)])
        for index, item in enumerate(sent, 5):
            text = json.loads(item['content'])['text']
            self.assertIn(f'原项目 | DUT{index:02d}', text)
            self.assertIn(f'第 {index + 10} 轮', text)
            self.assertIn(f'异常原因：指令验证 {index} 次均未通过', text)
            self.assertIn('失败项：ifconfig wl2', text)
            self.assertIn(f'实际结果：{index} 次均返回 Device not found', text)
            self.assertIn('通过条件：回显包含 UP BROADCAST', text)
            self.assertIn('发生时间', text)
            self.assertNotIn('unsafe-original', text)
        self.assertEqual(self.worker.pending_retries, 0)
        self.assertIn(NIC['name'], read_settings(self.ws, enumerate_adapters=False)['actual'])
        self.assertFalse(self.system.called)
        self.assertNotIn('secret', str(self.logs))

    def test_backoff_unknown_delivery_same_payload_expiry_and_no_replay(self):
        self.api.send_text.side_effect = requests.ReadTimeout('private')
        self.worker.enqueue(dict(id='event-id', channel=1))
        job = self.worker._next()
        for delay in (5, 15, 30, 60, 60):
            self.assertTrue(self.worker._attempt(job))
            self.assertEqual(job.due, self.now + delay)
            self.now = job.due
        self.assertEqual(len(set(call.args for call in self.api.send_text.call_args_list)), 1)
        self.assertIn('待核实', str(self.logs))
        self.assertNotIn('private', str(self.logs))
        self.now = 55 * 60
        self.assertFalse(self.worker._attempt(job))
        self.assertEqual(self.api.send_text.call_count, 5)
        self.assertIn('55分钟', self.logs[-1])
        self.assertFalse(self.worker.enqueue(dict(id='event-id')))

    def test_property_recovery_waits_for_failure_but_other_channel_continues(self):
        self.api.send_text.side_effect = [requests.Timeout(), None, None, None]
        key = 'a' * 55
        for action in ('opened', 'recovered'):
            self.worker.enqueue(dict(id=key + ':' + action, kind='property', normal=action == 'recovered', channel=4))
        self.worker.enqueue(dict(id='other', channel=8))
        self.worker.thread.start()
        self.wait_for(lambda: self.api.send_text.call_count >= 2)
        self.assertIn('DUT08', self.api.send_text.call_args.args[1])
        self.advance(5)
        self.wait_for(lambda: not self.worker.busy)
        calls = self.api.send_text.call_args_list
        self.assertEqual(calls[0], calls[2])
        self.assertNotEqual(calls[0].args[2], calls[3].args[2])
        self.assertIn('确认恢复', calls[3].args[1])

    def test_trial_timeout_and_permanent_rejection_never_retried(self):
        self.api.send_text.side_effect = [requests.Timeout(), requests.exceptions.SSLError('secret')]
        self.worker.enqueue(dict(id='trial'), test=True)
        self.worker.enqueue(dict(id='automatic'))
        self.worker.thread.start()
        self.wait_for(lambda: not self.worker.busy)
        self.assertEqual(self.worker.last_result_state, 'unknown')
        self.assertNotIn('发生时间', self.api.send_text.call_args_list[0].args[1])
        self.assertEqual(self.worker.pending_retries, 0)
        self.assertEqual(self.api.send_text.call_count, 2)

    def test_destination_or_credential_changes_cancel_due_retry(self):
        self.api.send_text.side_effect = requests.Timeout()
        for field in ('app_id', 'app_secret', 'corp', 'group', 'push_enabled', 'push_revision'):
            with self.subTest(field=field):
                self.worker.enqueue(dict(id=field))
                job = self.worker.queue.get_nowait()
                self.assertTrue(self.worker._attempt(job))
                with patch.dict(self.config, {field: False if field == 'push_enabled' else 'changed'}):
                    self.assertFalse(self.worker._attempt(job))
                self.worker.queue.task_done()
        self.assertEqual(self.api.send_text.call_count, 6)

    def test_disable_between_token_and_send_stops_worker_delivery(self):
        self.api.token.side_effect = lambda: self.worker.set_auto_blocked(True)
        self.worker.enqueue(dict(id='first'))
        self.worker.enqueue(dict(id='second'))
        self.worker.thread.start()
        self.wait_for(lambda: not self.worker.busy)
        self.api.send_text.assert_not_called()
        self.worker.set_auto_blocked(False)
        self.assertFalse(self.worker.pending_retries)

    def test_batch_events_use_project_sender_and_confirmed_target(self):
        self.api.send_text.side_effect = [requests.Timeout(), None]
        qt = QtFeishuNotifications(SimpleNamespace(_log=self.logs.append))
        qt.service = self.worker
        self.worker.thread.start()
        for target in ('old-group', destination(self.config)):
            batch = BatchPowerNotifications(self.ws, self.root, dict(destination='feishu', failure=True, target=target),
                                            'job', self.logs.append, feishu_notify=qt.observe)
            batch.observe('failure', 6, 2)
            batch.observe('failure', 6, 2)
            batch.close()
            batch.thread.join(1)
        self.wait_for(lambda: self.worker.pending_retries == 1)
        self.assertFalse(qt.busy)
        self.advance(5)
        self.wait_for(lambda: not self.worker.busy)
        calls = self.api.send_text.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertIn('开关机最终失败 · 第 2 轮', calls[1].args[1])
        self.assertIn('DUT06', calls[1].args[1])
        self.assertIn('通知目标已变化', str(self.logs))

    def test_save_rechecks_guid_and_applies_to_pending_retry(self):
        self.api.send_text.side_effect = [requests.Timeout(), None]
        self.worker.enqueue(dict(id='one'))
        self.worker.thread.start()
        self.wait_for(lambda: self.worker.pending_retries == 1)
        with patch('src.core.feishu_network.list_adapters', return_value=[NIC]):
            opened = read_settings(self.ws)
        self.assertEqual(opened['mode'], 'auto')
        self.assertEqual(opened['pending'], 1)
        with patch('src.core.feishu_network.adapters_ipv4', return_value=[]):
            with self.assertRaises(ValueError):
                save_settings(self.ws, opened['revision'], 'fixed', NIC['guid'])
        nic = dict(NIC, up=True, addresses=((NIC['ip'], 24),))
        with patch('src.core.feishu_network.adapters_ipv4', return_value=[nic]):
            saved = save_settings(self.ws, opened['revision'], 'fixed', NIC['guid'])
        with self.assertRaises(ValueError):
            save_settings(self.ws, opened['revision'], 'system', '')
        self.advance(5)
        self.wait_for(lambda: not self.worker.busy)
        self.assertEqual(self.direct.call_args.args[:2], ('fixed', NIC['guid']))
        self.assertEqual(saved['mode'], 'fixed')
        self.assertNotIn('secret', self.network.path.read_text(encoding='utf-8'))
        save_settings(self.ws, saved['revision'], 'system', '')
        self.assertIsNone(self.network.request(threading.Event(), self.logs.append))
        self.assertEqual(self.direct.call_count, 2)

    def test_batch_retry_receipt_precedes_final_failure_and_never_reexecutes(self):
        self.api.send_text.side_effect = [requests.Timeout(), None, None]
        for kind in ('retry', 'failure'):
            self.worker.enqueue(dict(kind=kind, batch='batch1', id=kind, channel=7),
                                target=destination(self.config))
        self.worker.thread.start()
        self.wait_for(lambda: self.worker.pending_retries == 1)
        self.advance(5)
        self.wait_for(lambda: not self.worker.busy)
        self.assertEqual([call.args[-1] for call in self.api.send_text.call_args_list],
                         ['retry', 'retry', 'failure'])

    def test_wireless_test_started_after_open_cannot_capture_notifications(self):
        with patch('src.core.feishu_network.list_adapters', return_value=[dict(NIC, wireless=True)]):
            opened = read_settings(self.ws)
        self.ws.resources.lease_entries = lambda: [SimpleNamespace(resource_key='wifi:host')]
        with patch('src.core.feishu_network.adapters_ipv4',
                   return_value=[dict(NIC, up=True, addresses=((NIC['ip'], 24),))]):
            with self.assertRaises(ValueError):
                save_settings(self.ws, opened['revision'], 'fixed', NIC['guid'])
        self.assertFalse(self.network.path.exists())

    def test_wiring_and_cross_project_reservations_excluded(self):
        path = self.root / 'Auto_power_on_off_tool/config'
        path.mkdir(parents=True)
        (path / 'network_card_ip.ini').write_text(
            '[channel_1]\nnetwork_card_ip=192.0.2.21\nadapter_alias=DUT上联 [test]\n', encoding='utf-8')
        self.ws.projects.opened['first'] = SimpleNamespace(saved_root=self.root)
        self.ws.resources.lease_entries = lambda: [SimpleNamespace(resource_key='adapter:nic2'),
                                                   SimpleNamespace(resource_key='wifi:reserved')]
        self.assertTrue({'DUT上联', '192.0.2.21', 'nic2', 'reserved'} <= set(self.network.excluded()))

    def test_project_close_clears_deferred_job_and_no_disk_spool(self):
        self.api.send_text.side_effect = requests.Timeout()
        self.worker.enqueue(dict(channel=5))
        self.worker.thread.start()
        self.wait_for(lambda: self.worker.pending_retries == 1)
        self.worker.begin_close()
        self.worker.thread.join(2)
        self.assertTrue(self.worker.idle)
        self.assertFalse(self.worker.busy)
        self.assertEqual(self.worker.pending_retries, 0)
        self.assertEqual(list(self.root.iterdir()), [self.project])
