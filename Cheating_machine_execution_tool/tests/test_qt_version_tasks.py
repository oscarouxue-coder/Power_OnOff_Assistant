"""No network. Exercise the real native job, history, and authority checks with a fake DUT."""
from dataclasses import replace
from threading import Event
import time
import unittest
from unittest.mock import patch

import test_qt_global_project_access as fixture
from src.services.qt_chat_operations import QtChatOperations
from src.services.qt_version_tasks import advance, _retry_channels, batch_request, control
from src.models.ai_permissions import FULL


class VersionTaskTests(unittest.TestCase):
    def setUp(self):
        self.f = f = fixture.GlobalProjectAccessTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.chat = f.native
        f.service.execution.context = f.capabilities.project_context
        self.chat.operator_actions = QtChatOperations(self.chat, f.service.execution)
        self.chat._route_errors = {}
        f.targets = tuple(replace(f.targets[0], channel=n, port='COM' + str(n),
                                  bind_ip='192.168.1.' + str(20+n)) for n in range(1, 9))
        f.diag.configure(f.profile, f.targets)
        f.service.access.targets = f.targets
        f.snapshot['channels'] = [dict(section='channel_'+str(t.channel), vlan_name='vlan'+str(20+t.channel),
            adapter_alias='vlan'+str(20+t.channel), serial_port=t.port, network_card_ip=t.bind_ip,
            device_manage_ip=t.host, enabled=True) for t in f.targets]
        self.calls, self.started, self.release = [], Event(), Event()
        self.release.set()
        fake = patch(fixture.fixture.version_fixture.MODULE + 'query_device_project_info', side_effect=self.device)
        fake.start()
        self.addCleanup(fake.stop)
        self.addCleanup(self.release.set)

    def device(self, request, emit):
        n = int(request.bind_ip.split('.')[-1]) - 20
        self.calls.append(n)
        self.started.set()
        if not self.release.wait(6):
            raise RuntimeError('fixture timed out')
        if n == 2 and self.calls.count(n) == 1:
            raise TimeoutError('模拟超时')
        if n == 7 and self.calls.count(n) == 1:
            raise RuntimeError('模拟登录失败')
        return fixture.fixture.version_fixture.DeviceProjectInfo('X' if n != 8 else 'Y', 'A', 'simulated')

    def send(self, text):
        self.chat._send(self.chat.selected, text)
        self.f.service.jobs.join()

    def drain(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.f.service.jobs.join()
            if self.f.capabilities.jobs.idle:
                self.f.service.global_access.next_check = 0
                advance(self.chat)
                if not self.f.service.global_access.version_watch and not self.chat._is_running():
                    return
            time.sleep(.01)
        self.fail(self.f.logs[-9:])

    def last(self):
        return self.f.store.chat_items(self.chat.selected)[-1]['text']

    def test_only_failed_are_retried_and_latest_values_are_merged(self):
        self.send('帮我查询这个项目八台样机的软件版本，看看有没有不一致的。')
        self.drain()
        self.assertEqual(self.calls, list(range(1,9)), self.f.logs[-12:])
        self.assertIn('已核实 6/8 台', self.last())
        self.send('只重试失败的')
        self.drain()
        self.assertEqual(self.calls[8:], [2, 7], self.f.logs[-15:])
        self.assertIn('重试后汇总 · 已核实 8/8 台 · 版本不一致', self.last())
        self.assertIn('DUT08 的软件版本是 Y', self.last())
        self.send('只重试失败的')
        self.assertIn('未发起重试', self.last())
        self.assertFalse(self.f.requests)

    def test_explicit_selection_never_expands_to_all_configured_targets(self):
        self.send('查询已选样机版本')
        self.assertIn('未选择', self.last())
        self.assertFalse(self.calls)
        selected = self.f.service.router.chat_targets.validate((1, 8), self.f.targets)
        self.f.store.update_chat(self.chat.selected, dut_selection=selected)
        for text in ('查询当前已选的版本', '查询已勾选的两台样机版本', '查一下软件版本', '查询已选择的通道版本',
                     '查询所有已勾选的通道版本', '查询全部已选中设备版本'):
            before = len(self.calls)
            self.send(text)
            self.drain()
            self.assertEqual(self.calls[before:], [1, 8])
        self.send('查询已选三台设备版本')
        self.assertIn('请明确', self.last())
        self.send('7')
        self.assertIn('候选目标', self.last())
        self.send('查询已选 DUT07 版本')
        self.assertIn('请明确', self.last())
        self.assertNotIn(7, self.calls)

    def test_default_and_checked_queries_reject_changed_selection_fingerprint(self):
        selected = self.f.service.router.chat_targets.validate((1,), self.f.targets)
        self.f.store.update_chat(self.chat.selected, dut_selection=selected)
        self.f.targets = (replace(self.f.targets[0], host='192.168.1.55'), *self.f.targets[1:])
        self.f.diag.configure(self.f.profile, self.f.targets)
        for text in ('查询当前已选的版本', '查询已勾选样机版本', '查一下软件版本'):
            self.send(text)
            self.assertIn('重新选择', self.last())
        self.assertFalse(self.calls)
        self.assertFalse(self.f.requests)

    def test_version_wording_retries_only_receipted_failures(self):
        self.send('查询所有设备版本')
        self.drain()
        self.send('只重试版本查询失败的，不要查 DUT07')
        self.assertIn('核对版本任务范围', self.last())
        self.assertEqual(len(self.calls), 8)
        self.send('只重试版本查询失败的')
        self.drain()
        self.assertEqual(self.calls[8:], [2, 7])
        self.assertFalse(self.f.requests)
        self.assertEqual(control('把刚才查询软件版本超时的设备重试一次'), '超时')
        self.assertEqual(control('只重试失败的版本查询'), '失败')
        self.assertEqual(control('只重试版本查询失败的 DUT'), '失败')
        self.assertEqual(control('只重试失败的版本查询，排除 DUT02'), '核对重试范围')
        self.assertEqual(control('只重试失败的，不要查 DUT07'), '核对重试范围')
        for text in ('请重试升级失败的设备', '重试失败的升级任务', 'Ping 超时后重试', '上次挂测失败了，重试一下',
                     '把失败的接线再查一次', '查询版本，失败的重试一次'):
            self.assertFalse(control(text), text)

    def test_pause_wins_against_completed_job_waiting_to_publish(self):
        self.send('查询所有设备版本，失败的重试一次')
        self.f._wait_version_result()
        self.assertTrue(self.f.service.global_access.version_watch)
        self.send('暂停后续规划')
        self.drain()
        self.assertEqual(len(self.calls), 8)
        self.send('跳过 DUT07')
        self.send('继续后续规划')
        self.drain()
        self.assertEqual(self.calls[8:], [2])

    def test_pre_requested_timeout_only_runs_once_and_excludes_login_failure(self):
        self.send('请查全部样机版本，超时的再试一次')
        self.drain()
        self.assertEqual(self.calls[8:], [2], self.f.logs[-14:])
        self.assertIn('已核实 7/8 台', self.last())
        self.assertIn('模拟登录失败', self.last())
        self.send('把刚才失败的那几台再查一次')
        self.drain()
        self.assertEqual(self.calls[8:], [2, 7])
        self.assertIn('已核实 8/8 台', self.last())

    def test_admitted_job_independent_of_pause_and_corrections(self):
        self.release.clear()
        self.send('查看所有样机版本')
        self.assertTrue(self.started.wait(2))
        self.send('版本查询进度')
        self.assertIn('已提交', self.last())
        self.send('只重试失败的')
        self.send('暂停后续规划')
        self.send('DUT07 暂时不用查')
        self.assertIn('已提交的查询保持不变', self.last())
        self.release.set()
        self.drain()
        self.assertEqual(len(self.calls), 8)
        self.send('继续后续规划')
        self.drain()
        self.assertEqual(self.calls[8:], [2])

    def test_queued_comparison_only_counts_valid_receipts_and_survives_retry(self):
        self.release.clear()
        self.send('查看所有样机版本')
        self.assertTrue(self.started.wait(2))
        self.send('排队：核对目标版本 X')
        self.assertIn('已排队', self.last())
        self.release.set()
        self.drain()
        self.assertEqual(len(self.calls), 8)
        self.assertIn('符合 5 台 · 不符 1 台 · 待核实 2 台', self.last())
        self.assertIn('版本不符　DUT08', self.last())
        self.send('只重试失败的')
        self.drain()
        self.assertIn('符合 7 台 · 不符 1 台 · 待核实 0 台', self.last())
        self.send('比对目标版本 x')
        self.assertIn('符合 0 台 · 不符 8 台', self.last())
        self.assertEqual(self.calls[8:], [2, 7])
        self.assertFalse(self.f.requests)

    def test_mapping_or_permission_change_blocks_retry(self):
        self.send('查所有样机版本')
        self.drain()
        self.f.targets = (replace(self.f.targets[0], host='192.168.1.55'), *self.f.targets[1:])
        self.send('只重试失败的')
        self.assertIn('变化', self.last())
        self.f.permission[:] = [FULL, 'changed']
        self.send('只重试失败的')
        self.assertIn('授权已变化', self.last())
        self.assertEqual(len(self.calls), 8)

    def test_change_of_selection_prevents_silent_retry(self):
        self.send('查询所有设备版本')
        self.drain()
        self.f.store.update_chat(self.chat.selected, dut_selection={})
        self.send('只重试失败的')
        self.assertIn('变化', self.last())
        self.assertEqual(len(self.calls), 8)

    def test_missing_dut_asks_then_short_answer_continues(self):
        self.send('查一下软件版本')
        self.assertIn('请明确', self.last())
        self.assertFalse(self.calls)
        self.send('1')
        self.drain()
        self.assertEqual(self.calls, [1])
        self.assertFalse(self.f.requests)

    def test_restart_observes_receipt_without_replaying_pending_retry(self):
        self.send('查看所有样机版本，失败的重试一次')
        self.f.service.global_access.version_watch.clear()
        self.drain()
        self.chat.operator_actions.publish_jobs(self.chat.selected, self.f.store.chat(self.chat.selected))
        self.assertEqual(len(self.calls), 8)
        self.assertIn('6/8', self.last())

    def test_ambiguous_receipts_never_enlarge_retry(self):
        row = dict(state='failed', request=dict(arguments=dict(channel_ids=[1, 2, 3, 4, 5])),
                   result=dict(items=[dict(channel=n, status=s) for n,s in (
                       (1,'succeeded'),(2,'unknown'),(3,'not_executed'),(4,'failed'),(4,'failed'),(5,'failed'),(9,'failed'))]))
        self.assertEqual(_retry_channels(row, dict(omit=[]), '失败'), (5,))
        for state in ('stopped', 'unknown', 'skipped'):
            self.assertFalse(_retry_channels(dict(row, state=state), dict(omit=[]), '失败'))
        for text in ('先别查所有设备版本', '查询版本后重启', '查所有样机版本，超时的再试十次'):
            self.assertIsNone(batch_request(text))
