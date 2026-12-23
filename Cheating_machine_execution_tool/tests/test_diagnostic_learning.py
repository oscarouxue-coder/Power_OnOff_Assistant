"""Isolated incident and teaching lifecycle with synthetic DUT and model observations."""
from pathlib import Path
import unittest
from unittest.mock import Mock

import test_ai_integration as fixtures
from src.models.project_profile import normalize_project_profile
from src.services.diagnostic_incidents import DiagnosticIncidents, evaluate
from src.services.diagnostic_methods import DiagnosticMethods
from src.services.diagnostic_teaching import IncidentTeaching


class LearningTests(unittest.TestCase):
    stop_service = fixtures.ServiceTests.stop_service
    finish = fixtures.ServiceTests.finish

    def setUp(self):
        fixtures.ServiceTests.setUp(self)
        self.methods = DiagnosticMethods(Path(self.temp.name))
        self.incidents = self.service.incidents = DiagnosticIncidents(self.service, self.methods)
        self.teaching = IncidentTeaching(self.incidents)
        self.service.serial_receiver.on_signal = self.service.observe
        self.service.enable_monitor(True)
        self.send('diagnostic_start', diagnostic_scope={'software_platform': 'openWRT', 'model': 'Fixture'})
        self.send('channel_started', completed=0)
        self.store.create_chat(dict(id='operator', created='today'))

    def send(self, kind, **fields):
        self.service.observe(dict(dict(type=kind, channel=1, run_id='batch'), **fields))
        self.finish()

    def check(self, cycle, matched, output, attempt=1):
        self.send('ra0_check', cycle=cycle, check=attempt, command='ifconfig ra0', expected='UP BROADCAST',
                  output=output, matched=matched)

    def operator(self, text):
        return self.teaching.handle(self.store.chat('operator'), text)

    def learn(self):
        self.check(1, True, 'ra0 UP BROADCAST')
        self.check(2, False, 'ra0: No such device')
        self.check(2, True, 'ra0 UP BROADCAST', 2)
        rid, _, report = self.store.reports()[0]
        self.store.update_chat('operator', source_report_id=rid)
        self.assertTrue(report['incident']['recovered'])
        self.assertIn('未找到', self.operator('整理排查方法') + self.operator('回放排查方法'))
        self.assertIn('独立对照', self.operator('回放排查方法'))
        self.assertIn('v1', self.operator('确认启用方法'))
        return rid

    def test_platform_history_and_version_pinning(self):
        rid = self.learn()
        self.check(3, False, 'ra0 MAC 00:00:00:00:00:00')
        newer = next(r for i, _, r in self.store.reports() if i != rid)
        self.assertEqual(newer['incident']['method']['version'], 1)
        self.assertIn('全零', evaluate('ra0', newer['incident']['rows']))
        self.assertIn('已停用', self.operator('停用方法'))
        self.assertEqual(self.store.report(newer['job'])['incident']['method']['version'], 1)
        self.assertIn('已启用', self.operator('恢复上一版方法'))
        other_project = DiagnosticMethods(Path(self.temp.name))
        self.assertTrue(other_project.latest('OpenWrt', 'ra0')['active'])
        self.assertIsNone(other_project.latest('Linux', 'ra0'))
        self.assertEqual(self.requests, [])

    def test_operator_correction_during_model_reply_is_applied_at_next_safe_point(self):
        import threading
        self.check(1, False, 'ra0: No such device')
        rid = self.incidents.events[1, 'ra0'][1]
        self.store.update_chat('operator', source_report_id=rid)
        in_model, resume = threading.Event(), threading.Event()
        factory = self.service.client_factory
        def delayed_factory(*args):
            client = factory(*args)
            complete = client.complete
            def delayed(*params):
                if not in_model.is_set():
                    in_model.set()
                    if not resume.wait(10):
                        raise TimeoutError('模拟模型等待带教超时')
                return complete(*params)
            client.complete = delayed
            return client
        with unittest.mock.patch.object(self.service, 'client_factory', delayed_factory), unittest.mock.patch.object(
                self.service.monitor, 'execute', return_value={'status': 'fixture'}) as execute:
            self.service.observe(dict(type='channel_result', channel=1, run_id='batch', ok=False))
            try:
                self.assertTrue(in_model.wait(10))
                self.assertIn('监控队列', self.operator('先核对接口状态'))
                self.assertFalse(execute.called)
            finally:
                resume.set()
            self.finish()
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(len(self.store.reports()), 1)
        report = self.store.report(rid)
        self.assertEqual(report['incident']['notes_version'], report['applied_notes'])
        self.assertEqual(report['checked_steps'], ['接口状态'])

    def test_eight_synthetic_streams_retain_target_incidents_without_normal_alarms(self):
        from scripts.replay_diagnostic_incidents import samples

        for enabled, expected in [(False, {'D'}), (True, set('ABCDF'))]:
            self.service.incidents = self.incidents if enabled else None
            detected = set()
            for i, (sample, _, _, rows, _) in enumerate(samples(), 1):
                self.send('channel_started', completed=i - 1)
                before = {key for key, _, _ in self.store.reports()}
                for index, row in enumerate(rows, 1):
                    kind = row['kind']
                    if kind == 'check':
                        self.send('ra0_check', cycle=i, check=index, command='ifconfig ra0',
                                  expected='UP BROADCAST', output=row['output'], matched=row['matched'],
                                  observed_at=row['time'])
                    elif kind == 'serial':
                        self.send('serial_signal', text=row['text'], observed_at=row['time'])
                    elif kind == 'power':
                        self.send('power_dispatch', enabled=row['enabled'], observed_at=row['time'])
                    else:
                        self.send('log', message=row['text'])
                if sample == 'D':
                    self.send('channel_result', ok=False)
                elif sample in 'AEFH':
                    self.send('channel_result', ok=True)
                after = {key for key, _, _ in self.store.reports()}
                self.assertLessEqual(len(after - before), 1)
                if after - before:
                    detected.add(sample)
            self.assertEqual(detected, expected)

    def test_recovered_incidents_are_not_running_jobs_or_final_failures(self):
        from src.services.ai_record_titles import AiRecordTitles
        from src.services.qt_ai_reports import QtAiReports
        viewer = QtAiReports(self.service, AiRecordTitles(self.store, self.service.emit))
        for cycle in range(229, 239):
            self.check(cycle, False, 'ra0: No such device')
            self.check(cycle, True, 'ra0 UP BROADCAST', 2)
        view = viewer.execute('ai_report_open', ('',))
        self.assertEqual(self.requests, [])
        self.assertEqual(len(view.rows), 10)
        self.assertIsNone(view.detail)
        self.assertTrue(all(row.recovered_only and not row.stage for row in view.rows))
        current, = [row for row in view.rows if row.busy]
        self.assertEqual((current.cycle, current.display_status), (238, '已恢复 · 留证完成'))
        with self.assertRaisesRegex(ValueError, '补充证据'):
            self.service.delete_reports([current.identifier])
        with unittest.mock.patch.object(self.store, 'report_index', side_effect=AssertionError):
            self.assertIsNone(viewer.execute('ai_report_poll', ('', view.version)))
        self.check(239, False, 'ra0: No such device')
        updated = viewer.execute('ai_report_poll', ('', view.version))
        visible, = [row for row in updated.rows if not row.recovered_only]
        self.assertEqual((visible.cycle, visible.display_status), (239, '已保存事件现场'))
        self.assertEqual(updated.detail.identifier, visible.identifier)
        self.send('channel_result', ok=False)
        self.send('channel_result', ok=False)
        final = viewer.execute('ai_report_open', (visible.identifier,))
        self.assertEqual(len(final.rows), 11)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(next(row for row in final.rows if row.identifier == visible.identifier).display_status, '完成')

    def test_first_failure_without_model_and_replay_requires_pair(self):
        self.check(1, False, None)
        rid, _, report = self.store.reports()[0]
        self.assertEqual(self.requests, [])
        self.assertIsNone(report['incident']['rows'][0]['output'])
        self.store.update_chat('operator', source_report_id=rid)
        self.operator('整理排查方法')
        with self.assertRaisesRegex(ValueError, '缺少正常'):
            self.operator('确认启用方法')
        self.service.enable_monitor(False)
        self.check(1, True, 'ra0 UP')
        self.assertFalse(self.store.report(rid)['incident'].get('recovered'))

    def test_one_failed_attempt_uses_existing_event_and_calls_scoped_read_once(self):
        self.learn()
        self.operator('整理排查方法')
        self.operator('修订步骤 接口状态、接口回显')
        self.operator('回放排查方法')
        self.operator('确认启用方法')
        self.check(3, False, 'ra0: No such device')
        current_id = self.incidents.events[1, 'ra0'][1]
        with unittest.mock.patch.object(self.service.monitor, 'execute', return_value={'value': 'fixture'}) as execute:
            self.send('channel_result', ok=False)
        self.assertEqual(len(self.store.reports()), 2)
        self.assertEqual(execute.call_count, 1)
        context, name, arguments, _, executor = execute.call_args.args
        self.assertEqual(executor.target.channel, 1)
        self.assertEqual(self.service.monitor.get(context)['report_id'], current_id)
        self.assertEqual((name, arguments), ('read_dut_state', {'category': 'network'}))
        self.assertIn('接口状态', self.store.report(current_id)['checked_steps'])

    def test_panic_then_boot_and_recovery_stay_in_same_report(self):
        def serial(line):
            self.service.observe_serial('vlan101', Mock(port='COM1', direction='RX', text=line + '\n'))
            self.finish()
        self.send('power_dispatch', enabled=True)
        serial('U-Boot 2020')
        serial('watchdog initialized')
        self.assertFalse(self.store.reports())
        serial('Kernel panic - not syncing: fatal exception')
        serial('Call Trace: synthetic_frame')
        serial('Starting kernel')
        self.send('channel_result', ok=True)
        self.assertEqual(len(self.store.reports()), 1)
        rid, _, report = self.store.reports()[0]
        self.assertEqual(self.requests, [])
        self.assertEqual(report['status'], '已恢复 · 留证完成')
        self.assertTrue(report['incident']['recovered'])
        self.assertIn('随后观察到启动', evaluate('reboot', report['incident']['rows']))
        self.assertIn('synthetic_frame', str(report['incident']['rows']))
        self.assertTrue(report['incident']['normal'])

    def test_crash_keyword_can_start_light_analysis_then_final_uses_saved_timeline_once(self):
        from dataclasses import replace
        self.service.trigger.policy = replace(self.service.trigger.policy, keywords=('panic',))
        self.send('serial_signal', text='Kernel panic - not syncing: fatal exception')
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(any('命中关键词' in line for line in self.output))
        self.send('channel_result', ok=False)
        self.send('channel_result', ok=False)
        self.assertEqual(len(self.requests), 2)
        _, rid = self.incidents.events[1, 'reboot']
        report = self.store.report(rid)
        self.assertTrue(report['incident_job'])
        self.assertEqual(report['event']['status'], 'failed')

    def test_completed_batch_blocks_late_incident_reads(self):
        from src.services.diagnostic_incidents import IncidentAnalysis
        self.check(1, False, 'ra0: No such device')
        rid = self.incidents.events[1, 'ra0'][1]
        self.send('diagnostic_end')
        analysis = IncidentAnalysis(self.service, rid, 'expired', Mock(), Mock())
        with unittest.mock.patch.object(self.service.monitor, 'execute') as execute:
            result = analysis.read('read_dut_state', {'category': 'network'})
        self.assertIn('批次已结束', result['reason'])
        execute.assert_not_called()
        self.assertFalse(self.store.report(rid)['incident'].get('recovered'))

    def test_checked_revision_and_no_cross_platform_or_model(self):
        self.learn()
        self.operator('整理排查方法')
        self.operator('适用范围 本型号')
        self.operator('修订步骤 启动时序、接口回显')
        self.operator('如果接口缺失，先看串口现场')
        preview = self.operator('回放排查方法')
        self.assertIn('串口现场', preview.split('独立对照')[0])
        self.assertNotIn('串口现场', preview.split('独立对照')[1])
        self.operator('回放排查方法')
        current = self.methods.latest('openWRT', 'ra0')
        self.methods.change_state(current, False)
        with self.assertRaisesRegex(ValueError, '其他项目'):
            self.operator('确认启用方法')
        self.operator('整理排查方法')
        self.operator('适用范围 本型号')
        self.operator('回放排查方法')
        self.operator('确认启用方法')
        self.incidents.reset({'software_platform': 'openWRT', 'model': 'Other'})
        self.check(3, False, 'unknown')
        incident = next(r['incident'] for _, _, r in self.store.reports() if r['incident']['cycle'] == 3)
        self.assertIsNone(incident['method'])

    def test_platform_deduplicates_and_old_profile_stays_unclassified(self):
        self.methods.remember_platform('OpenWrt')
        self.methods.remember_platform('Example OS')
        self.methods.remember_platform('example os')
        self.assertEqual(self.methods.platforms(), ['openWRT', 'Example OS'])
        self.assertNotIn('software_platform', normalize_project_profile({'test_type': 'power_cycle'}))
        self.assertEqual(normalize_project_profile({'test_type': 'power_cycle',
                         'software_platform': ' OPENWRT '})['software_platform'], 'openWRT')
