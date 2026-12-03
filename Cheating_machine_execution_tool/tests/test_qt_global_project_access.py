"""Real conversation worker, registered product handlers and approvals with offline fixtures."""
import json
from functools import partial
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_qt_native_business as fixture
from test_ai_core import call, chat
from src.models.ai_permissions import ASK, AUTO, FULL
from src.models.capabilities import CapabilityError, CapabilitySpec, object_schema
from src.services.qt_ai_chat import QtLocalConversation
from src.services.qt_global_project_access import GlobalProjectAccess
from src.services.qt_device_diagnostics import QtDiagnosticToolExecutor, QtDeviceDiagnostics
from src.services.qt_chat_operations import QtChatOperations
from src.core.ai_debug_transport import DiagnosticTransport


class GlobalProjectAccessTests(unittest.TestCase):
    stop_services = fixture.NativeBusinessTests.stop_services
    close_capabilities = fixture.NativeBusinessTests.close_capabilities
    pending = fixture.NativeBusinessTests.pending

    def setUp(self):
        fixture.NativeBusinessTests.setUp(self)
        self.service.__class__ = QtLocalConversation
        self.service.global_access = GlobalProjectAccess(self.service)
        self.service.reply_display, self.service.aborted_reply_display, self.service.direct_requests = {}, {}, {}
        self.service.local_display = Mock()
        self.service.observe_reply_usage = Mock()
        self.service.execution.workspace = SimpleNamespace(maintenance=SimpleNamespace(active=False))
        self.service.execution._binding = lambda: 'configuration revision'
        self.capabilities.project_context = SimpleNamespace(identity=SimpleNamespace(project_id='project-a'))
        self.native.closing = False
        self.root = self.native.selected
        self.permission = [FULL, 'grant1']
        self.native.bind_global_thread(self.root, 'global-thread', lambda: tuple(self.permission))
        self.history = []
        for operation in ('logs.power', 'serial.monitor.open'):
            self.capabilities.registry.register(CapabilitySpec(operation, operation, 'test handler',
                object_schema(dict(channel_ids=dict(type='array', items=dict(type='integer'))), ('channel_ids',)),
                lambda args, auth, name=operation: self.record(name, args, auth),
                risk='modify' if operation.startswith('serial') else 'read'))

    def record(self, operation, args, authority):
        self.history.append((operation, tuple(args['channel_ids']), authority.mode, authority.approved))
        return {'recorded': True}

    @staticmethod
    def request(operation, channels):
        args = json.dumps(dict(capability_id=operation, arguments=dict(channel_ids=channels)))
        return chat('', [call('execute_capability', args)])

    def test_one_turn_two_operations_and_subsequent_target_switch(self):
        self.responses.extend((self.request('serial.monitor.open', [1]), self.request('logs.power', [1]), chat('已完成')))
        self.native._send(self.root, '查询 DUT01 的当前日志并打开串口')
        self.service.jobs.join()
        self.assertEqual(self.history, [('serial.monitor.open', (1,), FULL, False), ('logs.power', (1,), FULL, False)],
                         self.logs[-12:])
        self.responses.extend((self.request('logs.power', [2]), chat('已读取')))
        self.native._send(self.native.selected, '查询 DUT02 的日志')
        self.service.jobs.join()
        self.assertEqual(self.history[-1], ('logs.power', (2,), FULL, False))
        self.assertEqual(self.store.chat(self.native.selected)['thread_root'], self.root)
        authority = self.service.global_capabilities.authority(self.native.selected)
        self.assertEqual(authority.grant_id, 'grant1')
        self.assertIn('已完成', str(self.requests[-1]['messages']))
        self.assertNotIn(self.targets[0].password, str(self.requests))

    def test_telnet_login_is_bound_and_only_uses_requested_protocol(self):
        connection = Mock()
        connection.cursor.return_value = 0
        socket_factory = Mock(return_value=connection)
        self.diag.serial_acquire = Mock(side_effect=AssertionError('Telnet must not use the serial port'))
        self.diag.tool_factory = partial(QtDiagnosticToolExecutor,
            transport_factory=partial(DiagnosticTransport, telnet_factory=socket_factory))
        with patch.object(DiagnosticTransport, '_login') as login:
            self.responses.extend((chat('', [call('connect_dut_telnet')]), chat('连接成功')))
            self.native._send(self.root, '通过 Telnet 连接 DUT02')
            self.service.jobs.join()
            login.assert_called_once()
        target = self.targets[1]
        endpoint = socket_factory.call_args.kwargs
        self.assertEqual((endpoint['bind_ip'], endpoint['device_host'], endpoint['device_port']),
                         (target.bind_ip, target.host, target.telnet_port))
        connection.close.assert_called()
        socket_factory.side_effect = OSError('socket refused')
        self.responses.extend((chat('', [call('read_dut_state', json.dumps(dict(category='system')))]), chat('连接失败')))
        self.native._send(self.native.selected, '使用 Telnet 读取当前样机状态')
        self.service.jobs.join()
        self.assertEqual(socket_factory.call_count, 2)
        self.diag.serial_acquire.assert_not_called()
        self.responses.extend((self.request('serial.monitor.open', [2]), chat('已打开')))
        self.native._send(self.native.selected, '打开当前目标样机串口')
        self.service.jobs.join()
        self.assertEqual(self.history, [('serial.monitor.open', (2,), FULL, False)])

    def test_global_project_checks_actual_shared_resources_during_other_project_job(self):
        service = QtDeviceDiagnostics.__new__(QtDeviceDiagnostics)
        execution = self.service.execution
        execution.closed = execution.editor_open = False
        execution.idle, execution.manager = True, None
        execution.context = SimpleNamespace(identity=SimpleNamespace(project_id='project-b'))
        execution.other_jobs_active = lambda: True
        resources = execution.workspace.resources = Mock()
        service.store, service.chat, service.execution = self.store, self.native, execution
        access = self.service.global_access
        access.freeze(self.store.chat(self.root), (self.targets[0],), '查询 DUT01')
        access.worker.identifier = self.root
        resources.block_reason_for.return_value = ''
        self.assertEqual(service.busy_reason(self.targets[0]), '')
        resources.block_reason_for.return_value = '目标资源与其他项目的资源登记或活动租约冲突'
        self.assertIn('冲突', service.busy_reason(self.targets[0]))
        self.assertIn('serial:' + self.targets[0].port, resources.block_reason_for.call_args.args[1])

    def test_operator_capability_uses_root_permission_without_an_execution_model(self):
        self.native._send(self.root, '/执行业务 serial.monitor.open {"channel_ids":[2]}')
        self.service.jobs.join()
        self.assertEqual(self.history, [('serial.monitor.open', (2,), FULL, False)])
        self.assertFalse(self.requests)

    def test_exact_serial_input_is_local_only_and_revalidated(self):
        execution = self.service.execution
        execution.context = SimpleNamespace(identity=SimpleNamespace(name='A', project_id='a'))
        execution.terminal, execution.serial_command = Mock(), Mock()
        execution.terminal.send_operator_line.return_value = {'state': 'sent'}
        self.native.access.power_port_conflict = lambda target: False
        self.native.access.busy_reason = lambda target, **kw: ''
        commands = QtChatOperations(self.native, execution)
        self.native._send(self.root, '切换到 DUT02')
        current = self.native.selected
        self.assertIsNone(commands.handle(current, '/串口 DUT02 echo selected'))
        target, original, dispatch = execution.terminal.send_operator_line.call_args.args
        self.assertEqual((target.channel, original), (2, 'echo selected'))
        with self.assertRaises(ValueError):
            commands.handle(current, '/串口 DUT01 echo other')
        self.permission[:] = [ASK, 'new-grant']
        with self.assertRaises(ValueError):
            dispatch('send', {})
        self.assertIsNotNone(commands.handle(current, '/串口 DUT02'))
        self.assertEqual(execution.terminal.send_operator_line.call_count, 1)
        self.assertFalse(self.requests)

    def test_previous_project_context_is_read_only_one_turn_input(self):
        self.native.set_global_history(self.root, (('assistant', '【甲项目】上一次结果 V2.3'),))
        self.responses.extend((self.request('logs.power', [2]), chat('请明确乙项目的目标')))
        self.native._send(self.root, '和上一台比较')
        self.service.jobs.join()
        self.assertIn('上一次结果 V2.3', str(self.requests[-1]['messages']))
        self.assertNotIn('上一次结果 V2.3', str(self.store.chat_items(self.root, group=True)))
        self.assertEqual(self.history, [])

    def test_spoken_target_switch_uses_intent_and_keeps_original_on_failure(self):
        from concurrent.futures import ThreadPoolExecutor
        self.native._intent_worker = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.native._intent_worker.shutdown)
        self.native._route_errors = {}
        self.service.route_display = {}
        self.service.resolve_intent = Mock(return_value=dict(intent='switch', scope='device', channel=2, question=''))
        self.native._send(self.root, '请把排查对象换到二号测试位')
        self.native._intent.future.result(timeout=2)
        self.native.finish_intent()
        selected = self.native.selected
        self.assertEqual(self.store.chat(selected)['target']['channel'], 2)
        self.service.resolve_intent.side_effect = ValueError('识别失败')
        self.native._send(selected, '请把排查对象换到另一台测试位')
        with self.assertRaises(ValueError):
            self.native._intent.future.result(timeout=2)
        self.native.finish_intent()
        self.assertEqual(self.native.selected, selected)
        self.assertIn(selected, self.native._route_errors)
        self.assertFalse(self.requests)

    def test_completed_version_followup_requires_original_durable_job(self):
        self.service.execution.context = self.capabilities.project_context
        self.native.operator_actions = QtChatOperations(self.native, self.service.execution)
        self.native._route_errors = {}
        with patch(fixture.version_fixture.MODULE + 'query_device_project_info',
                   side_effect=fixture.NativeBusinessTests.device.__get__(self)):
            self.native._send(self.root, '查询DUT01的软件版本')
            self.service.jobs.join()
            deadline = time.monotonic() + 5
            while not self.capabilities.jobs.idle and time.monotonic() < deadline:
                time.sleep(.01)
            first = self.native.selected
            self.native._send(first, '再查询DUT02的')
            self.service.jobs.join()
        self.assertEqual(self.store.chat(first)['qt_global_version_result']['state'], 'succeeded', self.logs[-12:])
        self.assertEqual(self.store.chat(self.native.selected)['target']['channel'], 2)
        self.assertEqual(self.store.chat(self.native.selected)['last_product_job']['capability'], 'device.version')

    def test_ask_requires_specific_approval_and_revocation_cancels_it(self):
        self.permission[:] = [ASK, 'grant2']
        self.responses.extend((self.request('serial.monitor.open', [1]),
                               chat(json.dumps(dict(risk='ordinary', reason='打开被动监控'))), chat('操作未下发')))
        self.native._send(self.root, '查询 DUT01 的串口状态并打开日志')
        action = self.pending()
        self.assertEqual(action['permission_mode'], ASK)
        self.permission[:] = [FULL, 'grant3']
        with self.assertRaises(ValueError):
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
        self.service.jobs.join()
        self.assertEqual(self.history, [])

    def test_auto_reviews_and_unselected_dut_or_shell_cannot_dispatch(self):
        self.permission[:] = [AUTO, 'auto-revision']
        self.responses.extend((self.request('serial.monitor.open', [2]),
                               chat(json.dumps(dict(risk='ordinary', reason='打开监控'))),
                               self.request('logs.power', [1]), chat('完成')))
        self.native._send(self.root, '查询 DUT02 的串口状态并打开日志')
        self.service.jobs.join()
        self.assertEqual(self.history, [('serial.monitor.open', (2,), AUTO, True)], self.logs[-12:])
        adapter = self.service.global_capabilities
        with self.assertRaises(CapabilityError):
            adapter.execute(self.native.selected, 'describe_capability', dict(capability_id='run_local_command'),
                            None, None, None)
