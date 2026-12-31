import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from line_check_assistant.config_store import ChannelConfigStore
from qt_execution_fakes import ControlledPipeline, install_native_fixture_locks
from src.models.network_adapter import AdapterIdentity
from src.services.batch_power_notifications import BatchPowerNotifications
from src.services.power_setup_plan import DOMAINS, STEPS
from src.services.qt_workspace_adapter import QtWorkspaceAdapter


SOURCE = Path(__file__).resolve().parents[1]


class QtPowerSetupTests(unittest.TestCase):
    def setUp(self):
        install_native_fixture_locks(self)
        temporary = TemporaryDirectory(prefix='qt-power-setup-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.engine = ControlledPipeline()
        self.identities = (AdapterIdentity('vlan101', 'fixture-guid-1', 'Up'),
                           AdapterIdentity('vlan102', 'fixture-guid-2', 'Up'))
        for handle in (patch('src.core.network_adapter.read_adapter_identities', return_value=self.identities),
                       patch('src.services.line_check_resources.adapters_ipv4', return_value=[])):
            handle.start()
            self.addCleanup(handle.stop)
        self.adapter = QtWorkspaceAdapter(SOURCE, directory=self.root / 'workspace')
        self.results = {}
        self.addCleanup(self.cleanup_worker)
        self.wait_for(0, 'ready')
        self.view = self.command('setup_open', '').payload

    def cleanup_worker(self):
        self.engine.finish.set()
        self.engine.release_stop.set()
        self.adapter.begin_close({p.project_id: 'discard' for p in self.adapter.take_updates()[0]})
        self.assertTrue(self.adapter.wait_closed(7))

    def wait_for(self, identifier, name):
        end = monotonic() + 7
        while monotonic() < end:
            _, _, results = self.adapter.take_updates()
            self.results.update({(r.identifier, r.operation): r for r in results})
            if (identifier, name) in self.results:
                return self.results[identifier, name]
            sleep(.01)
        self.fail('Missing workspace result ' + name)

    def command(self, name, *args, error=False):
        result = self.wait_for(self.adapter.submit(name, *args), name)
        self.assertEqual(bool(result.error), error, result.error or result.payload)
        return result

    def action(self, name, *args, error=False):
        result = self.command('setup_' + name, self.view['id'], *args, error=error)
        if not error:
            self.view = result.payload
        return result

    def send(self, **values):
        return self.action('send', json.dumps(values, ensure_ascii=False))

    def approve(self):
        self.action('review')
        token = self.view['review']['token']
        self.action('confirm', token)
        return token

    def create_and_map(self):
        self.send(create=dict(name='样机接线模拟', directory=str(self.root)))
        token = self.approve()
        self.assertEqual(self.view['stage'], 'environment')
        before = self.view['draft']
        self.send()
        self.assertEqual(self.view['draft'], before)
        self.assertIn('尚未提取', self.view['note'])
        self.action('send', '{"rows":[{"number":true}]}', error=True)
        self.action('confirm', token, error=True)
        self.send(device_ip='192.168.2.1', replace_selection=True,
                  rows=[dict(number=1, vlan_name='vlan101', serial_port='COM11',
                             power_com='COM101', power_channel='CH01'),
                        dict(number=2, vlan_name='vlan102', serial_port='COM12',
                             power_com='COM102', power_channel='1')])
        self.approve()
        return self.adapter._service.projects.opened[self.view['project']]

    def approve_settings(self):
        self.send(reviewed=list(DOMAINS), notice=dict(retry=False),
                  values={'connect_wifi': {'enable': 0, 'wireless_ping_enable': 0}})
        before = self.view['draft']
        self.action('send', '{"values":[]}', error=True)
        self.action('poll')
        self.assertEqual(self.view['draft'], before)
        self.assertIn('最终失败', self.action('review', error=True).error)
        self.send(notice=dict(failure=False))
        self.approve()

    def test_old_draft_keeps_explicit_false_and_asks_for_missing_enabled_wifi_target(self):
        from src.services.power_setup_questions import next_question

        saved = {'runtime': dict(communication_method='telnet', number_of_tests='5', startup_time='1',
                                  interval_time='1', wait_command_done='1'),
                 'connect_wifi': {'enable': 1, 'wireless_ping_enable': 1, 'wireless_ping_target': ''}}
        draft = {'values': {}, 'reviewed': list(DOMAINS), 'notice': {'retry': False}}
        self.assertEqual(next_question(saved, draft).id, 'notice.failure')
        draft['notice']['failure'] = False
        item = next_question(saved, draft)
        self.assertEqual(item.id, 'connect_wifi.wireless_ping_target')
        self.assertTrue(item.needs_value)
        saved['connect_wifi']['wireless_ping_target'] = '192.0.2.3'
        self.assertIsNone(next_question(saved, draft))

    def test_empty_workspace_to_guarded_original_job(self):
        context = self.create_and_map()
        path = context.saved_root / 'Auto_power_on_off_tool/config/network_card_ip.ini'
        bindings = ChannelConfigStore(path).load_power_bindings()
        self.assertEqual([(b.port, b.physical_channel) for b in bindings], [('COM101', 1), ('COM102', 1)])
        self.approve_settings()
        self.send(steps=[dict(kind=kind, channels=[1, 2], state='done' if kind == 'onu' else 'skip')
                         for kind in STEPS])
        self.approve()
        self.action('review')
        self.assertEqual(self.view['stage'], 'start')
        self.assertIn('线路检查', self.view['review']['summary'])
        self.assertIn('重试通知 关闭', self.view['review']['summary'])
        execution = self.adapter._executions[self.view['project']]
        execution.capabilities.devices.pipeline_factory = self.engine.factory
        with patch('serial.Serial', side_effect=AssertionError('no physical serial access')):
            self.action('confirm', self.view['review']['token'])
            self.assertTrue(self.engine.started.wait(3))
            job = self.view['job']
            self.engine.finish.set()
            end = monotonic() + 5
            while self.view['active'] and monotonic() < end:
                self.action('poll')
                sleep(.02)
        self.assertIn('succeeded', self.view['note'])
        self.assertEqual(self.engine.calls[0][1], {'env_check', 'legacy_power_test'})
        self.assertTrue(self.engine.calls[0][0].suppress_legacy_push)
        self.assertEqual(len(self.engine.calls), 1)
        self.view = self.command('setup_open', context.identity.project_id).payload
        self.assertEqual(self.view['job'], job)

    def test_chat_previews_through_start_and_stops_only_the_confirmed_job(self):
        view = self.command('workspace_chat_setup', '').payload
        session = view.selected

        def send(text, current=None):
            token = current.setup_view['review']['token'] if current else ''
            return self.command('workspace_chat_send', session, text, None, token).payload

        view = send(json.dumps(dict(create=dict(name='对话挂测', directory=str(self.root)))))
        view = send('确认本步', view)
        view = send(json.dumps(dict(device_ip='192.168.2.1', rows=[dict(number=1, vlan_name='vlan101',
                         serial_port='COM11', power_com='COM101', power_channel='CH1')])))
        self.assertIn('COM101/CH1', view.setup_view['review']['summary'])
        view = send('确认本步', view)
        view = send(json.dumps(dict(reviewed=list(DOMAINS), notice=dict(retry=False, failure=False),
                                    values={'connect_wifi': {'enable': 0, 'wireless_ping_enable': 0}})))
        view = send('确认本步', view)
        view = send(json.dumps(dict(steps=[dict(kind=kind, channels=[1], state='skip') for kind in STEPS])))
        view = send('确认本步', view)
        self.assertEqual(view.setup_view['stage'], 'start')
        self.assertIn('线路检查', view.setup_view['review']['summary'])
        execution = self.adapter._executions[view.setup_view['project']]
        execution.capabilities.devices.pipeline_factory = self.engine.factory
        with patch('serial.Serial', side_effect=AssertionError('no physical serial access')):
            running = send('确认本步', view)
            self.assertTrue(self.engine.started.wait(3))
            job = running.setup_view['job']
            self.assertTrue(job)
            self.assertIn('不可退出', send('退出准备').messages[-1].text)
            first = send('安全停止挂测')
            self.assertIn(job, first.setup_view['review']['summary'])
            self.assertIn('对话挂测', first.setup_view['review']['summary'])
            send('取消', first)
            stop = send('安全停止挂测')
            send('确认本步', first)
            self.assertFalse(self.engine.stop_observed.is_set())
            send('确认本步', stop)
            self.assertTrue(self.engine.stop_observed.wait(3))
            self.engine.release_stop.set()
        self.assertEqual(len(self.engine.calls), 1)

    def test_no_save_on_incomplete_mapping_or_stale_approval(self):
        self.send(create=dict(name='接线不全', directory=str(self.root)))
        self.approve()
        self.send(device_ip='192.168.2.1', rows=[dict(number=1, vlan_name='vlan101', serial_port='COM11')])
        self.assertIn('电源', self.action('review', error=True).error)
        self.send(rows=[dict(number=1, power_com='COM101', power_channel='1')])
        self.action('review')
        context = self.adapter._service.projects.opened[self.view['project']]
        with (context.config_dir / 'network_card_ip.ini').open('ab') as stream:
            stream.write(b'\n# External change\n')
        result = self.action('confirm', self.view['review']['token'], error=True)
        self.assertIn('配置已变化', result.error)
        self.assertFalse(ChannelConfigStore(context.config_dir / 'network_card_ip.ini').load())

    def test_existing_project_uses_confirmed_identity_and_keeps_environment(self):
        context = self.create_and_map()
        path = context.config_dir / 'network_card_ip.ini'
        before = path.read_bytes()
        self.action('reset')
        self.send(open=context.identity.project_id)
        self.approve()
        self.assertEqual(self.view['project'], context.identity.project_id)
        self.assertEqual(self.view['stage'], 'environment')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(self.adapter._service.projects.opened), 1)
        self.action('read')
        self.send(rows=[dict(number=1, power_channel='CH3')])
        self.assertIn('核对本批接线', self.view['prompt'])
        self.assertIn('DUT01\tvlan101\tCOM11\tCOM101\tCH3', self.view['wiring'])
        self.assertIn('DUT02\tvlan102\tCOM12\tCOM102\tCH1', self.view['wiring'])
        self.send(replace_selection=True, rows=[dict(number=1)])
        self.assertIn('COM101\tCH3', self.view['wiring'])
        self.assertNotIn('DUT02', self.view['wiring'])
        self.assertEqual(path.read_bytes(), before)

    def test_actual_preparation_failure_pauses_batch_and_retains_receipt(self):
        self.create_and_map()
        self.approve_settings()
        self.send(steps=[
            dict(kind='dut', channels=[1], state='run'),
            dict(kind='dut', channels=[2], state='done'),
            *[dict(kind=kind, channels=[1, 2], state='skip') for kind in STEPS if kind != 'dut'],
        ])
        self.approve()
        self.assertIn('补充DUT 配置', self.action('review', error=True).error)
        self.send(steps=[dict(kind='dut', action='dut.telnet.enable', channels=[1], state='run')])
        execution = self.adapter._executions[self.view['project']]
        execution.instance_registry()
        dispatched = []

        def fake_configuration(args, authority, feature, query):
            dispatched.append((args['channel_ids'], feature, query))
            return execution.capabilities.jobs.start('dut.telnet.enable', args, authority, (),
                lambda _: dict(ok=False, state='failed', error='fixture failure'))

        with patch.object(execution, '_verify_nics', return_value={}), \
                patch.object(execution.capabilities.devices, '_dut', side_effect=fake_configuration):
            self.approve()
            end = monotonic() + 5
            while monotonic() < end:
                self.action('poll')
                if json.loads(self.view['steps'])[0]['status'] == 'failed':
                    break
                sleep(.02)
        steps = json.loads(self.view['steps'])
        self.assertTrue(steps[0]['job'])
        self.assertEqual(steps[0]['status'], 'failed')
        self.assertEqual(steps[1]['status'], 'done')
        self.assertEqual(dispatched, [([1], 'telnet', False)])
        self.assertIn('整批等待', self.action('review', error=True).error)
        self.assertFalse(self.view['job'])
        view = self.command('workspace_chat_setup', self.view['project']).payload
        with patch.object(execution, '_verify_nics', return_value={}):
            view = self.command('workspace_chat_send', view.selected, '重试失败步骤').payload
        self.assertEqual(json.loads(view.setup_view['steps'])[0]['status'], 'ready')
        self.assertIn('DUT01', view.setup_view['review']['summary'])
        self.assertEqual(len(dispatched), 1)


class BatchPowerNotificationsTests(unittest.TestCase):
    def test_independent_event_toggles_and_deduplication(self):
        for retry, failure in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(retry=retry, failure=failure):
                sent, messages = [], []
                notifier = BatchPowerNotifications(None, None, dict(retry=retry, failure=failure),
                    'job', messages.append, send=lambda *args: sent.append(args[-2]))
                for _ in range(2):
                    notifier.observe('retry', 2, 3, 'first attempt')
                    notifier.observe('failure', 2, 3)
                    notifier.observe('failure')
                notifier.close()
                notifier.thread.join(3)
                self.assertEqual(len(sent), int(retry) + int(failure))
                self.assertEqual(len(messages), len(sent))

    def test_notification_transport_failure_is_recorded_independently(self):
        messages = []

        def fail(*_):
            raise RuntimeError('Secret platform detail')

        with TemporaryDirectory() as directory:
            notifier = BatchPowerNotifications(None, directory, dict(retry=True, failure=False),
                                                'job', messages.append, send=fail)
            notifier.observe('retry', 1, 3)
            notifier.close()
            notifier.thread.join(3)
        self.assertIn('待核实', messages[0])
        self.assertNotIn('Secret', messages[0])
