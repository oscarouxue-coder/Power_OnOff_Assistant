"""Offline Qt monitor checks for round boundaries, independent incidents and late reads."""
from dataclasses import replace
from threading import Event
from unittest import TestCase
from unittest.mock import patch

import test_ai_integration as offline
from test_ai_core import FakeResponse, call, chat
from src.services.ai_event_adapter import PowerDiagnosticEvents
from src.services.qt_device_diagnostics import QtDiagnosticMonitor


def sample(cycle, output, matched=False, **extra):
    return dict(type='command_check', channel=1, cycle=cycle, check=1,
                command='ponmgr gpon get info', expected='ONU State: O5',
                output=output, matched=matched, **extra)


class RoundBoundaryTests(TestCase):
    def test_prefixed_wifi_preserves_ping_stage_and_recovers_only_same_band(self):
        adapter = PowerDiagnosticEvents()

        def log(text):
            return adapter.consume('run', dict(type='log', channel=1,
                message='[WiFi测试] 通道1 第1轮 网卡=Wi-Fi 2 频段=' + text))

        self.assertFalse(log('5G SSID=失败：错误码=1234'))
        retry, = log('合一网络 第 4/4 次未通过：Ping阶段连接核验失败：错误码=1234')
        self.assertEqual((retry.status, retry.feature, retry.error_code), ('error', 'ping', '1234'))
        exhausted, = log('合一网络 失败：第4/4次连接仍未通过')
        self.assertEqual((exhausted.status, exhausted.stage), ('error', 'wifi_ping'))
        other, = log('5G 成功：本项无线测试通过')
        self.assertEqual((other.stage, other.band), ('wifi', '5G'))
        final, = adapter.consume('run', dict(type='channel_result', channel=1, ok=False))
        self.assertEqual((final.stage, final.band, final.status), ('wifi_ping', '合一网络', 'failed'))
        self.assertEqual([e.stage for e in log('合一网络 成功：本项无线测试通过')], ['wifi', 'wifi_ping'])

    def test_unbanded_wifi_error_uses_current_group_without_leaking_across_rounds(self):
        adapter = PowerDiagnosticEvents()

        def log(text, cycle=1):
            return adapter.consume('run', dict(type='log', channel=1,
                message=f'[WiFi测试] 通道1 第{cycle}轮 网卡=Wi-Fi 2 ' + text))

        self.assertFalse(log('频段=5G 第 1/4 次连接，扫描/连接/核验共约20秒'))
        failed, = log('验证失败：无线Ping全部无有效回复，不重连或重跑整组Ping')
        self.assertEqual((failed.stage, failed.band), ('wifi_ping', '5G'))
        unknown, = log('测试环境异常：未找到无线网卡', 2)
        self.assertEqual((unknown.stage, unknown.band), ('wifi', ''))
        passed, = log('频段=5G 成功：本项无线测试通过', 2)
        self.assertEqual(passed.stage, 'wifi')
        unknown, = log('测试环境异常：读取下组目标失败', 2)
        self.assertEqual(unknown.band, '')

    def test_each_boundary_discards_previous_samples_stage_and_band_attempt(self):
        for boundary in (
                dict(type='log', message='*******通道 【1】 开始第2次测试*******'),
                dict(type='log', message='[WiFi测试] 通道1 第2轮 5G 等待10秒后重试'),
                dict(type='ra0_check', channel=1, cycle=2),
                dict(type='diagnostic_event', channel=1, cycle=2, stage='power', status='success')):
            with self.subTest(boundary=boundary):
                adapter = PowerDiagnosticEvents()
                adapter.observe_check(sample(1, 'ONU State: O5', True))
                adapter.consume('r', dict(type='log', message='[WiFi测试] 通道1 第1轮 5G 第4/4次扫描失败：失败'))
                adapter.consume('r', dict(type='log', message='通道 1 第 2 次连接telnet 失败，等待10s再连接一次；'))
                adapter.consume('r', boundary)
                self.assertNotIn(1, adapter.checks)
                self.assertNotIn((1, '5G'), adapter.attempts)
                adapter.observe_check(sample(2, 'ONU State: O2'))
                adapter.observe_check(sample(1, 'late'))
                adapter.consume('r', dict(type='log', message='*** 通道【1】 开始第1次测试 ***'))
                self.assertEqual([r['cycle'] for r in adapter.checks[1]], [2])
                final, = adapter.consume('r', dict(type='channel_result', channel=1, ok=False))
                self.assertEqual((final.cycle, final.stage, final.band), (2, 'power', ''))

    def test_same_round_resume_is_a_new_attempt(self):
        adapter = PowerDiagnosticEvents()
        adapter.observe_check(sample(1, 'before'))
        adapter.consume('r', dict(type='channel_started', channel=1, completed=0, attempt=2))
        adapter.observe_check(sample(1, 'after', attempt=2))
        adapter.observe_check(sample(1, 'late', attempt=1))
        adapter.consume('r', dict(type='channel_started', channel=1, completed=0, attempt=1))
        self.assertFalse(adapter.consume('r', dict(type='channel_result', channel=1, ok=False, attempt=1)))
        self.assertEqual([r['output'] for r in adapter.checks[1]], ['after'])

    def test_mismatched_channel_in_a_log_never_changes_a_neighbouring_stage(self):
        adapter = PowerDiagnosticEvents()
        events = adapter.consume('run', dict(type='log', channel=2,
            message='通道 1 第 2 次连接telnet 失败，等待10s再连接一次；'))
        self.assertFalse(events)
        self.assertFalse(adapter.stages)


class MonitorScopeTests(TestCase):
    finish = offline.ServiceTests.finish
    stop_service = offline.ServiceTests.stop_service

    def setUp(self):
        offline.ServiceTests.setUp(self)
        self.monitor = self.service.monitor = QtDiagnosticMonitor(self.service, lambda: self.profile)
        self.service.trigger.policy = replace(self.service.trigger.policy, keywords=('失败',))
        self.service.enable_monitor(True)
        self.send(type='diagnostic_start', run_id='batch')
        self.send(type='channel_started', completed=0)

    def send(self, **kwargs):
        self.service.observe(dict({'channel': 1, 'run_id': 'batch'}, **kwargs))
        self.service.events.join()

    def test_real_wifi_log_without_custom_triggers_waits_for_final_failure(self):
        policy = self.service.trigger.policy
        self.service.trigger.policy = replace(policy, features=('wifi',), keywords=(), error_codes=())
        prefix = '[WiFi测试] 通道1 第1轮 网卡=Wi-Fi 2 频段=5G '
        with self.service.operation_lock:
            self.send(type='log', message=prefix + '第1/4次扫描失败：错误码=1234')
            self.send(type='log', message=prefix + '失败：第4/4次连接仍未通过')
            self.assertFalse(self.service.monitor_jobs)
            self.send(type='channel_result', ok=False)
            identifier, = self.service.monitor_jobs
        self.finish()
        scope = self.store.report(identifier)['monitor_scope']
        self.assertEqual((scope['stage'], scope['band']), ('wifi', '5G'))

    def test_ra0_recovery_ends_keyword_job_separate_from_incident(self):
        from pathlib import Path
        from src.services.diagnostic_incidents import DiagnosticIncidents
        from src.services.diagnostic_methods import DiagnosticMethods

        incidents = self.service.incidents = DiagnosticIncidents(self.service, DiagnosticMethods(Path(self.temp.name)))
        self.service.trigger.policy = replace(self.service.trigger.policy, keywords=('错误',))
        check = dict(type='ra0_check', cycle=1, command='ifconfig   ra0', expected='UP BROADCAST')
        with self.service.operation_lock:
            self.send(**check, check=1, output='no such device', matched=False)
            incident = incidents.events[1, 'ra0'][1]
            self.assertFalse(self.service.monitor_jobs)
            self.send(type='log', message='通道 1 执行指令：ifconfig   ra0，在第1次时出现错误；准备第2/4次验证')
            identifier, = self.service.monitor_jobs
            self.assertNotEqual(identifier, incident)
            self.send(**check, check=2, output='UP BROADCAST', matched=True)
            self.assertTrue(self.store.report(incident)['incident']['recovered'])
            self.assertIn('恢复', self.service.retained_reason(identifier))
            self.assertFalse(self.service.monitor_jobs[identifier][1].is_set())
        self.finish()
        report = self.store.report(identifier)
        self.assertEqual(report['status'], '完成')
        self.assertIn('恢复', report['retained_reason'])
        self.assertFalse(any(r['tool'] == 'read_pc_environment' for r in report['diagnostic_task']['trace']))

    def test_real_ping_retry_respects_custom_error_codes_and_band_recovery(self):
        policy = self.service.trigger.policy
        self.service.trigger.policy = replace(policy, features=('ping',), keywords=(), error_codes=('1234',))
        prefix = '[WiFi测试] 通道1 第1轮 网卡=Wi-Fi 2 频段='
        with self.service.operation_lock:
            self.send(type='log', message=prefix + '5G 第 1/4 次未通过：Ping阶段连接核验失败：错误码=1235')
            self.assertFalse(self.service.monitor_jobs)
            self.send(type='log', message=prefix + '5G 第 2/4 次未通过：Ping阶段连接核验失败：错误码=1234')
            identifier, = self.service.monitor_jobs
            self.send(type='log', message=prefix + '2.4G 成功：本项无线测试通过')
            self.assertFalse(self.service.retained_reason(identifier))
            self.send(type='log', message=prefix + '5G 成功：本项无线测试通过')
            self.assertIn('恢复', self.service.retained_reason(identifier))
        self.finish()
        self.assertEqual(self.store.report(identifier)['monitor_scope']['stage'], 'wifi_ping')

    def test_old_success_is_never_reported_as_this_round_or_this_attempt(self):
        self.send(type='log', message='OLD_OBSERVATION')
        self.send(**sample(1, 'ONU State: O5', True))
        self.send(type='log', message='*** 通道【1】 开始第2次测试 ***')
        self.send(**sample(2, 'ONU State: O2'))
        self.send(type='log', message='[WiFi测试] 通道1 第1轮 5G 失败：OLD_DELAYED')
        self.send(type='channel_result', ok=False)
        self.finish()
        report, = [payload for _, _, payload in self.store.reports()]
        self.assertEqual([r['output'] for r in report['check_facts']], ['ONU State: O2'])
        self.assertEqual(report['monitor_scope']['cycle'], 2)
        self.assertNotIn('OLD_', report['evidence'])
        self.assertNotIn('实测 O5', report['report'])
        self.assertIn('实测 O2', report['report'])

    def test_unrelated_band_stage_and_old_cycle_do_not_recover_pending_incident(self):
        with self.service.operation_lock:
            self.send(type='log', message='[WiFi测试] 通道1 第2轮 5G 第1/4次扫描失败：失败')
            identifier, = self.service.monitor_jobs
            stop = self.service.monitor_jobs[identifier][1]
            self.send(type='log', message='[WiFi测试] 通道1 第2轮 2.4G 成功：已连接')
            self.send(type='log', message='192.168.1.1 登录成功')
            self.send(type='log', message='[WiFi测试] 通道1 第1轮 5G 成功：已连接')
            self.send(type='log', message='[WiFi测试] 通道1 第2轮 5G 成功：已连接', run_id='old')
            self.assertFalse(stop.is_set())
            self.assertFalse(self.service.retained_reason(identifier))
            self.send(type='log', message='[WiFi测试] 通道1 第2轮 5G 成功：已连接')
            self.assertIn('恢复', self.service.retained_reason(identifier))
            self.assertFalse(stop.is_set())
        self.finish()
        report = self.store.report(identifier)
        self.assertEqual(report['status'], '完成')
        self.assertEqual(report['monitor_scope']['band'], '5G')
        self.assertIn('恢复', report['retained_reason'])
        self.assertFalse(any(r['tool'] in ('read_pc_environment', 'read_serial_log')
                             for r in report['diagnostic_task']['trace']))
        self.assertFalse(self.service.retained_reason(identifier))

    def test_new_round_cannot_treat_prior_retry_as_recovered_or_read_new_live_state(self):
        with self.service.operation_lock:
            self.send(type='log', message='通道 1 第 2 次连接telnet 失败，等待10s再连接一次；')
            identifier, = self.service.monitor_jobs
            self.send(type='log', message='*** 通道【1】 开始第2次测试 ***')
            self.send(type='log', message='192.168.1.1 登录成功')
        self.finish()
        report = self.store.report(identifier)
        self.assertIn('新轮次', report['retained_reason'])
        self.assertEqual(report['monitor_scope']['stage'], 'telnet_login')
        self.assertEqual(report['monitor_scope']['cycle'], 1)
        self.assertFalse(any(r['tool'] == 'read_pc_environment' for r in report['diagnostic_task']['trace']))

    def test_recovery_between_model_request_and_reply_blocks_new_tools_but_keeps_analysis(self):
        entered, release = Event(), Event()
        original = self.service.client_factory

        def fake(*args):
            client = original(*args)
            client.session.request.side_effect = [
                FakeResponse(chat('', [call('read_network_state', '{"category":"addresses"}')])),
                FakeResponse(chat('仅核对当时材料，原因待核实。'))]
            complete = client.complete

            def delayed(*params):
                entered.set()
                if not release.wait(8):
                    raise TimeoutError('模拟响应等待超时')
                return complete(*params)

            client.complete = delayed
            return client

        with patch.object(self.service, 'client_factory', fake), patch.object(self.monitor, 'execute') as execute:
            try:
                self.send(type='log', message='通道 1 第 2 次连接telnet 失败，等待10s再连接一次；')
                self.assertTrue(entered.wait(8))
                identifier, = self.service.monitor_jobs
                context, = self.monitor.running
                self.send(type='log', message='192.168.1.1 登录成功')
                with self.assertRaisesRegex(ValueError, '已恢复'):
                    self.monitor.before_dispatch(context, 'read_dut_state', offline.TARGET, self.monitor.running[context])
            finally:
                release.set()
            self.finish()
            execute.assert_not_called()
        report = self.store.report(identifier)
        self.assertEqual(report['status'], '完成')
        self.assertIn('恢复', report['retained_reason'])
        self.assertIn('待核实', report['report'])
        self.assertFalse(self.service.monitor_jobs)

    def test_prior_incident_teaching_after_resume_uses_only_original_retained_material(self):
        from pathlib import Path
        from src.models.ai_diagnostics import DiagnosticEvent
        from src.services.diagnostic_incidents import DiagnosticIncidents
        from src.services.diagnostic_methods import DiagnosticMethods

        incidents = self.service.incidents = DiagnosticIncidents(self.service, DiagnosticMethods(Path(self.temp.name)))
        self.send(type='log', message='ORIGINAL_SAMPLE')
        self.send(type='ra0_check', cycle=1, check=1, command='ifconfig ra0', expected='UP BROADCAST',
                  output='no such device', matched=False)
        report_id = incidents.events[1, 'ra0'][1]
        self.send(type='channel_started', completed=0, attempt=2)
        self.send(type='log', message='NEW_ATTEMPT', attempt=2)
        self.send(**sample(1, 'NEW_DATA', attempt=2))
        event = DiagnosticEvent('batch', 1, 'ra0', 'error', '已补充', 1)
        with patch.object(self.monitor, 'execute') as execute:
            self.service.submit('补充现场', 1, 'deep', event, automatic=True, incident_id=report_id)
            self.finish()
            execute.assert_not_called()
        report = self.store.report(report_id)
        self.assertEqual(report['status'], '完成')
        self.assertIn('原事件已结束', report['retained_reason'])
        self.assertEqual(report['monitor_scope']['attempt'], '0')
        self.assertFalse(report['check_facts'])
        self.assertIn('ORIGINAL_SAMPLE', report['evidence'])
        self.assertNotIn('NEW_ATTEMPT', str(report))
        self.assertNotIn('NEW_DATA', str(report))
