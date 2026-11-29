"""Qt local requests through the existing approval and durable job paths, with Fake devices."""
from types import SimpleNamespace
import json
from functools import partial
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

import test_ai_version_query as version_fixture
from test_ai_core import call, chat
from src.models.capabilities import CapabilityAuthority, CapabilityError
from src.services.qt_ai_chat import QtAiChat, QtLocalConversation
from src.services.qt_device_diagnostics import QtDevicePermissions, QtDiagnosticToolExecutor
from src.services.qt_native_business import local_business_request
from src.services.project_diagnostic_transport import ProjectDiagnosticTransport


class NativeBusinessTests(unittest.TestCase):
    stop_services = version_fixture.VersionQueryTests.stop_services
    close_capabilities = version_fixture.VersionQueryTests.close_capabilities
    device = version_fixture.VersionQueryTests.device

    def setUp(self):
        version_fixture.VersionQueryTests.setUp(self)
        self.native = QtAiChat.__new__(QtAiChat)
        self.native.store, self.native.diagnostic = self.store, self.diag
        self.native.conversation = self.service
        self.native.handoff = SimpleNamespace(configured_targets=lambda: self.targets)
        self.native._intent = None
        self.native.access = self.service.access = SimpleNamespace(profile=self.profile, permission_revision='confirmed',
            permission_mode='ask',
            active=lambda target: target in self.targets)
        self.diag.monitor.mode = 'ask'
        self.service.permissions = QtDevicePermissions(self.service)
        self.service.execution = SimpleNamespace(instance_registry=lambda: self.capabilities.registry,
            capabilities=self.capabilities, closing=False, workspace_close_requested=lambda: False)
        self.service.direct_authority = None
        for name in ('local_mode', 'local_business_active', 'capabilities_for'):
            setattr(self.service, name, getattr(QtLocalConversation, name).__get__(self.service))
        self.native.selected = self.service.create_blank_session(self.profile)

    def pending(self):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            actions = self.store.actions(self.native.selected, ('waiting_approval',))
            if actions:
                return actions[0]
            time.sleep(.01)
        self.fail('no approval: ' + str(self.logs[-8:]))

    def test_qt_send_requires_approval_then_reads_one_original_multichannel_job(self):
        with patch(version_fixture.MODULE + 'query_device_project_info', side_effect=self.device):
            self.native._send(self.native.selected, '查询 DUT01 和 DUT03 的版本')
            sid = self.native.selected
            action = self.pending()
            self.assertEqual(self.seen, [])
            self.assertEqual(action['params']['channel_ids'], [1, 3])
            self.assertEqual(action['assessment']['risk'], 'unknown')
            self.assertEqual(self.capabilities.registry.get('device.version').risk, 'active_read')
            self.service.actions.decide(sid, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            end = time.monotonic() + 5
            while not self.capabilities.jobs.idle and time.monotonic() < end:
                time.sleep(.01)
            adapter = self.service.local_business_adapter
            self.native.selected = self.service.create_blank_session(self.profile)
            self.native._pending_job_sessions = {sid}
            with patch.object(self.native, 'snapshot', return_value='refreshed'):
                self.assertEqual(self.native._poll(), 'refreshed')
            self.assertNotEqual(sid, self.native.selected)
            self.assertIn('DUT01、DUT03 · 查询版本 · 已完成', self.store.chat(sid)['qt_job_label'])
            self.assertEqual(self.capabilities.jobs.operator_summaries()[0][1:], ('device.version', 'succeeded', [1, 3]))
            self.native.selected = sid
            self.assertTrue(adapter.publish_terminal(sid))
            self.native._send(sid, '查看任务结果')
            self.assertIn('S23', self.store.chat_items(sid)[-1]['text'])
            self.assertIn('| DUT01 |', self.store.chat_items(sid)[-1]['text'])
            self.assertIn('| DUT03 |', self.store.chat_items(sid)[-1]['text'])
            self.assertEqual(self.seen, [self.targets[0].bind_ip, self.targets[2].bind_ip])
            self.assertEqual(len(self.capabilities.jobs.runtime_states()), 1)
            self.assertEqual(len([m for m in self.store.chat_items(sid) if m['kind'].startswith('native_job:')]), 1)
            with self.assertRaisesRegex(CapabilityError, '处理过'):
                adapter.execute(sid, 'query_device_version', {'channel_ids': [1, 3]}, None, None, None)
        self.assertFalse(self.requests)

    def test_version_followup_switches_default_but_temporary_query_does_not(self):
        root = self.native.selected
        cases = [('查询DUT01的软件版本', [1], ('1',)),
                 ('再查询DUT02的', [2], ('2',)),
                 ('再查一下DUT03的', [3], ('3',)),
                 ('换成 DUT2 查一下', [2], ('2',)),
                 ('DUT03的呢？', [3], ('3',)),
                 ('查一下版本', [3], ('3',)),
                 ('本次 只查 DUT01 的版本', [1], ('3',)),
                 ('查询DUT01和DUT02的版本', [1, 2], ('1', '2'))]
        with patch(version_fixture.MODULE + 'query_device_project_info', side_effect=self.device), \
                patch.object(self.service.router, '_resolve', side_effect=AssertionError('unexpected model routing')):
            for text, channels, selection in cases:
                with self.subTest(text=text):
                    self.native._send(self.native.selected, text)
                    sid = self.native.selected
                    action = self.pending()
                    self.assertEqual(action['params']['channel_ids'], channels)
                    self.service.actions.decide(sid, action['id'], action['fingerprint'], True)
                    self.service.jobs.join()
                    end = time.monotonic() + 5
                    while not self.capabilities.jobs.idle and time.monotonic() < end:
                        time.sleep(.01)
                    self.assertTrue(self.service.local_business_adapter.publish_terminal(sid))
                    self.assertEqual(self.store.chat(sid)['thread_root'], root)
                    self.assertEqual(tuple(self.store.chat(root)['dut_selection']), selection)
                    self.assertIn(text, [m['text'] for m in self.store.chat_items(sid) if m['role'] == 'user'])
                    if channels == [1] and selection == ('1',):
                        with self.assertRaisesRegex(ValueError, 'DUT17'):
                            self.native._send(sid, '再查询DUT17的')
                        with patch.object(self.native.access, 'active', side_effect=lambda target: target.channel == 1):
                            with self.assertRaisesRegex(ValueError, 'DUT02.*授权'):
                                self.native._send(sid, '再查询DUT02的')
                        self.assertEqual(tuple(self.store.chat(root)['dut_selection']), ('1',))
        self.assertEqual(self.seen, [self.targets[n - 1].bind_ip for _, channels, _ in cases for n in channels])
        self.assertFalse(self.requests)

    def test_incomplete_version_followup_requires_verified_same_thread_context(self):
        root = self.native.selected
        with patch.object(self.native, '_dispatch_local_business') as dispatch:
            for text in ('再查询DUT02的', 'CH02 的呢？', '继续查通道2', '换成 dut02 查一下'):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, '请明确本次要查询'):
                    self.native._send(root, text)
            dispatch.assert_not_called()
        self.assertEqual(self.seen, [])
        self.assertFalse(self.store.chat(root).get('dut_selection'))

    def test_selection_changes_during_approval_keep_original_task_and_next_default(self):
        root = self.native.selected
        self.native._send(root, '切到 DUT01')
        self.native._send(self.native.selected, '加上 DUT03')
        self.native._send(self.native.selected, '查一下版本')
        first = self.native.selected
        action = self.pending()
        self.assertEqual(action['params']['channel_ids'], [1, 3])
        self.native._send(first, '切到 DUT02')
        self.assertEqual(self.store.chat(first)['thread_root'], root)
        self.assertEqual(tuple(self.store.chat(root)['dut_selection']), ('2',))
        self.assertEqual(action['session_id'], first)
        self.service.actions.decide(first, action['id'], action['fingerprint'], False)
        self.service.jobs.join()
        self.native._send(first, '这次只查 DUT03 的版本')
        second = self.native.selected
        second_action = self.pending()
        self.assertEqual(second_action['params']['channel_ids'], [3])
        self.assertEqual(tuple(self.store.chat(root)['dut_selection']), ('2',))
        self.service.actions.decide(second, second_action['id'], second_action['fingerprint'], False)
        self.service.jobs.join()
        self.native._send(second, '查一下版本')
        last_action = self.pending()
        self.assertEqual(last_action['params']['channel_ids'], [2])
        self.assertEqual(self.store.chat(self.native.selected)['thread_root'], root)
        self.service.actions.decide(self.native.selected, last_action['id'], last_action['fingerprint'], False)
        self.service.jobs.join()
        self.assertFalse(self.seen)

    def test_power_rejection_and_target_denial_dispatch_nothing(self):
        self.native.access.active = lambda t: t.channel == 2
        with self.assertRaisesRegex(ValueError, '全部通道'):
            self.native._send(self.native.selected, '/业务 下电 CH01')
        with patch.object(self.capabilities, 'execute', side_effect=AssertionError('unexpected hardware')) as execute:
            self.native._send(self.native.selected, '/业务 下电 CH02')
            action = self.pending()
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], False)
            self.service.jobs.join()
            execute.assert_not_called()
            self.assertFalse(self.capabilities.jobs.runtime_states())
        self.assertFalse(self.requests)

    def test_confirmed_full_access_dispatches_once_with_monitor_off(self):
        self.native.access.permission_mode = 'full_access'
        self.assertFalse(self.diag.trigger.enabled)
        self.native.access.active = lambda target: target.channel == 3
        with patch.object(self.capabilities, 'execute', return_value={'job_id': 'mock-power'}) as execute:
            with self.assertRaisesRegex(ValueError, '全部通道'):
                self.native._send(self.native.selected, '/业务 上电 DUT03、DUT01')
            self.native._send(self.native.selected, '/业务 上电 DUT03')
            self.service.jobs.join()
            execute.assert_called_once()
            name, arguments, authority = execute.call_args.args
            self.assertEqual((name, arguments, authority.mode), ('power.on', {'channel_ids': [3]}, 'full_access'))
            self.assertTrue(authority.grant_id)
            self.assertFalse(authority.approved)
            self.assertFalse(self.store.actions(self.native.selected, ('waiting_approval',)))
            self.native.access.permission_revision = 'confirmed-again'
            with self.assertRaisesRegex(CapabilityError, '授权已变化'):
                self.service.local_business_adapter.authority(self.native.selected)

    def test_invalid_dut_never_submits(self):
        with self.assertRaisesRegex(ValueError, '目标无效'):
            self.native._send(self.native.selected, '查询 DUT17')
        with self.assertRaisesRegex(ValueError, '目标无效'):
            self.native._send(self.native.selected, '查询 DUT04 的版本')
        self.assertFalse(self.requests)
        self.assertFalse(self.capabilities.jobs.runtime_states())

    def test_unknown_job_requires_specific_review_even_with_full_access(self):
        jobs = self.capabilities.jobs
        jobs.require_job_review = self.capabilities.require_job_review = False
        self.native.access.permission_mode = 'full_access'
        args = {'channel_ids': [3]}
        authority = CapabilityAuthority('fixture', 'fixture', 'original', (3,), approved=True)
        previous = jobs.start('device.version', args, authority, (), lambda _: {'state': 'unknown'})
        deadline = time.monotonic() + 5
        while not jobs.idle and time.monotonic() < deadline:
            time.sleep(.01)
        grant = CapabilityAuthority('fixture', 'fixture', 'retry', (3,), mode='full_access', grant_id='grant')
        with self.assertRaisesRegex(CapabilityError, '上次同类业务'):
            jobs.start('device.version', args, grant, (), lambda _: self.fail('unapproved retry'))
        with patch(version_fixture.MODULE + 'query_device_project_info', side_effect=self.device):
            self.native._send(self.native.selected, '查询 DUT03 的版本')
            action = self.pending()
            self.assertIn(previous['job_id'], action['assessment']['reason'])
            self.assertEqual(self.seen, [])
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            deadline = time.monotonic() + 5
            while not jobs.idle and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(self.seen, [self.targets[2].bind_ip])
            self.assertEqual(jobs.unknown_retries('device.version', (3,)), ())

    def test_version_preflight_reports_missing_channel_and_model_mismatch(self):
        self.native.access.active = lambda t: t.channel == 2
        with self.assertRaisesRegex(ValueError, 'DUT01 未取得当前诊断授权'):
            self.native._send(self.native.selected, '帮我查 CH01 软件版本')
        self.native.access.profile = None
        with self.assertRaisesRegex(ValueError, '当前会话模型与诊断授权不一致'):
            self.native._send(self.native.selected, '帮我查 CH02 软件版本')
        self.assertFalse(self.capabilities.jobs.runtime_states())
        self.assertFalse(self.requests)

    def test_firmware_and_configuration_model_tools_require_bound_args_and_real_action_receipts(self):
        scenarios = [
            ('固件升级', 'start_firmware_upgrade', 'firmware.upgrade',
             dict(channel_ids=[2], firmware_path='fake-image.bin', upgrade_type='页面升级')),
            ('配置WAN', 'configure_wan', 'dut.wan.configure', dict(channel_ids=[2], settings={'vlan_id': '230'})),
        ]
        for label, name, capability, params in scenarios:
            with self.subTest(capability=capability), patch.object(self.capabilities, 'validate', return_value={'ok': True}), \
                    patch.object(self.capabilities, 'execute', return_value={'job_id': 'synthetic-job'}) as engine:
                self.responses.extend([chat('', [call(name, json.dumps(params))]), chat('已受理，等待原任务回执。')])
                self.native._send(self.native.selected, f'/业务 {label} CH02 参数采用测试夹具')
                action = self.pending()
                self.assertEqual(action['name'], name)
                engine.assert_not_called()
                schema_names = {t['function']['name'] for t in self.requests[-1]['tools']}
                self.assertIn(name, schema_names)
                self.assertFalse({'execute_capability', 'run_dut_command', 'power_off'} & schema_names)
                self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
                self.service.jobs.join()
                engine.assert_called_once()
                chosen, arguments, authority = engine.call_args.args
                self.assertEqual((chosen, arguments, authority.channels, authority.approved), (capability, params, (2,), True))
                self.assertEqual(self.store.chat(self.native.selected)['native_job_id'], 'synthetic-job')

    def test_named_telnet_query_pins_capability_and_channels_for_zcode(self):
        from src.core.zcode_client import ZCodeClient
        from src.models.ai_actions import ActionAssessment
        from src.utils.ai_redaction import DiagnosticRedactor
        args = dict(capability_id='dut.telnet.query', arguments=dict(channel_ids=[2]))
        self.responses.extend([chat('', [call('execute_capability', json.dumps(args))]), chat('收到回执。')])
        with patch.object(self.service, '_review_action', return_value=ActionAssessment('ordinary', '模拟审阅')), \
                patch.object(self.capabilities, 'execute', return_value={'job_id': 'fixture'}) as engine:
            self.native._send(self.native.selected, '/业务 查询Telnet CH02')
            action = self.pending()
            adapter = self.service.local_business_adapter
            offered = self.requests[-1]['tools']
            definitions = [t['function'] for t in offered if t['function']['name'] == 'execute_capability']
            cli = ZCodeClient(self.profile, DiagnosticRedactor())
            self.assertEqual(cli.request_payload([], definitions)['tools'], definitions)
            cli_context = cli.request_payload(self.requests[-1]['messages'], definitions)['messages']
            self.assertIn('DUT01', cli_context[0]['content'])
            self.assertEqual(json.loads(cli_context[-1]['content'])['dut_mapping'], [{'dut': 'DUT02', 'channel': 2}])
            self.assertEqual(definitions[0]['parameters']['properties']['capability_id']['enum'], ['dut.telnet.query'])
            with self.assertRaises(CapabilityError):
                adapter.execute(self.native.selected, 'execute_capability', dict(args, capability_id='dut.telnet.enable'),
                                None, None, None)
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            engine.assert_called_once()
            self.assertEqual(engine.call_args.args[:2], ('dut.telnet.query', {'channel_ids': [2]}))

    def test_fixed_serial_query_uses_original_read_template_and_does_not_switch_an_open_transport(self):
        from src.services.ai_debug_service import DiagnosticToolExecutor
        executor = QtDiagnosticToolExecutor.__new__(QtDiagnosticToolExecutor)
        executor.transport_factory = Mock()
        executor.transport = SimpleNamespace(kind='Telnet')
        with self.assertRaisesRegex(ValueError, '其他连接'):
            executor.execute('read_serial_system', {})
        executor.transport = None
        original = executor.transport_factory
        with patch.object(DiagnosticToolExecutor, 'execute', side_effect=lambda *a: executor.transport_factory()) as fixed:
            executor.execute('read_serial_system', {})
            fixed.assert_called_once_with('read_dut_state', {'category': 'system'}, False)
            original.assert_called_once_with(serial_only=True)
        self.assertIs(executor.transport_factory, original)
        with self.assertRaises(ValueError):
            executor.execute('read_serial_system', {'command': 'ignored'})

    def test_only_explicit_whole_request_opens_business(self):
        self.assertIsNone(local_business_request('为什么 CH03 会下电？'))
        self.assertIsNone(local_business_request('不要查询 CH01 软件版本'))
        self.assertIsNone(local_business_request('查询 CH01 软件版本后重启'))
        self.assertEqual(local_business_request('查一下 Dut01 的版本'), ('query_device_version', (1,)))
        self.assertEqual(local_business_request('查一下DUT01的软版本'), ('query_device_version', (1,)))
        self.assertIsNone(local_business_request('不要查询DUT01的软版本'))
        self.assertEqual(local_business_request('查询 DUT 01 和 dut3 的版本'), ('query_device_version', (1, 3)))
        with self.assertRaisesRegex(ValueError, '目标无效'):
            local_business_request('查询 DUT17 的版本')
        self.assertEqual(local_business_request('帮我查 CH03 的软件版本'), ('query_device_version', (3,)))
        self.assertEqual(local_business_request('查询通道3样机的软件版本'), ('query_device_version', (3,)))
        self.assertEqual(local_business_request('再查询DUT02的软件版本'), ('query_device_version', (2,)))
        self.assertEqual(local_business_request('继续查一下 DUT 03 的版本'), ('query_device_version', (3,)))
        self.assertIsNone(local_business_request('再查询DUT02的'))
        self.assertIsNone(local_business_request('不要再查询DUT02的版本'))
        self.assertIsNone(local_business_request('再查询DUT02的版本后重启'))
        with self.assertRaises(ValueError):
            local_business_request('/业务 下电 CH03 如果升级失败')
        self.assertEqual(local_business_request('/业务 配置WAN CH01 选择已有配置'), ('configure_wan', (1,)))

    def test_serial_template_uses_shared_owner_and_sends_only_the_fixed_system_query(self):
        from test_ai_debug import Clock, FastStop, Session, TARGET
        from src.services.ai_debug_service import READ_COMMANDS
        from src.utils.ai_redaction import DiagnosticRedactor

        resources, telnet, release = Mock(), Mock(side_effect=AssertionError('unexpected Telnet')), Mock()
        ctx = SimpleNamespace(identity=SimpleNamespace(project_id='project', name='project'))
        factory = partial(ProjectDiagnosticTransport, resources=resources, project_context=ctx, clock=Clock(),
                          telnet_factory=telnet)
        session = Session()
        serial = Mock(return_value=(session, release, Event()))
        stop, emit = FastStop(), Mock()
        executor = QtDiagnosticToolExecutor(TARGET, stop, emit, self.store, DiagnosticRedactor(),
                                          serial, Mock(), transport_factory=factory)
        try:
            result = executor.execute('read_serial_system', {})
            self.assertIn('query output', result['evidence'])
            self.assertEqual([s for s, _ in session.writes if s], [READ_COMMANDS['system']])
            serial.assert_called_once_with(TARGET, stop)
            telnet.assert_not_called()
        finally:
            executor.close()
        resources.acquire.assert_called_once()
        resources.release.assert_called_once()
        release.assert_called_once()
        self.assertFalse(session.closed)
