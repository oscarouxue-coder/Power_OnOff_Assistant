"""Real conversation worker, registered product handlers and approvals with offline fixtures."""
import json
from functools import partial
from threading import Event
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
        from qt_execution_fakes import install_native_fixture_locks
        install_native_fixture_locks(self)
        fixture.NativeBusinessTests.setUp(self)
        self.service.__class__ = QtLocalConversation
        self.service.global_access = GlobalProjectAccess(self.service)
        self.service.access.targets = tuple(self.targets)
        self.service.reply_display, self.service.aborted_reply_display, self.service.direct_requests = {}, {}, {}
        self.service.local_display = Mock()
        self.service.observe_reply_usage = Mock()
        self.service.execution.workspace = SimpleNamespace(maintenance=SimpleNamespace(active=False))
        self.service.execution._binding = lambda: 'configuration revision'
        self.capabilities.project_context = SimpleNamespace(identity=SimpleNamespace(
            project_id='project-a', name='全业务老化_NP7287XGS'))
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

    def test_missing_version_login_continues_original_job_once_without_retaining_password(self):
        from line_check_assistant.test_item_config_store import TelnetSettings
        module = fixture.version_fixture.MODULE
        login = TelnetSettings(user='', password='')
        sentinel = 'unpublished-local-fixture'
        seen = []
        def device(request, emit):
            seen.append((request.bind_ip, request.device_host, request.telnet.user, request.telnet.password))
            return fixture.version_fixture.DeviceProjectInfo('S-original', 'T-original', 'offline')
        with patch(module + 'TestItemConfigStore.load', return_value=SimpleNamespace(telnet=login)), patch(
                module + 'query_device_project_info', side_effect=device):
            self.native._send(self.root, '查一下《全业务老化_NP7287XGS》的DUT01的软件版本')
            self.service.jobs.join()
            sid = self.native.selected
            req = self.service.business_inputs.pending(self.root)
            self.assertIsNotNone(req, self.logs[-10:])
            self.assertEqual(set(req.missing), {(0, 'user'), (0, 'password')})
            self.assertFalse(self.capabilities.jobs.operator_summaries())
            self.assertFalse(self.store.actions(sid))
            self.native._send(sid, '查询 DUT01 软件版本')
            self.assertIs(self.service.business_inputs.pending(self.root), req)
            self.native._send(sid, '用户名=operator')
            self.assertEqual(set(req.missing), {(0, 'password')})
            answer = f'/补参 {req.token} 密码={sentinel}'
            self.native._send(sid, answer)
            self.service.jobs.join()
            self.native._send(sid, answer)
            until = time.monotonic() + 3
            while not self.capabilities.jobs.idle and time.monotonic() < until:
                time.sleep(.01)
            self.assertEqual(seen, [(self.targets[0].bind_ip, self.targets[0].host, 'operator', sentinel)], self.logs[-14:])
            self.assertEqual(len(self.capabilities.jobs.operator_summaries()), 1)
            self.assertFalse(self.service.business_inputs.pending(self.root))
            self.assertEqual((login.user, login.password), ('', ''))
            self.assertNotIn(sentinel, str((self.store.chat_items(sid), self.store.actions(sid), self.requests, self.logs)))

    def test_missing_version_inputs_do_not_survive_permission_revocation(self):
        from line_check_assistant.test_item_config_store import TelnetSettings
        module = fixture.version_fixture.MODULE
        with patch(module + 'TestItemConfigStore.load', return_value=SimpleNamespace(telnet=TelnetSettings(user='', password=''))):
            self.native._send(self.root, '查询 DUT01 软件版本')
            self.service.jobs.join()
            self.assertIsNotNone(self.service.business_inputs.pending(self.root))
            self.permission[:] = [ASK, 'revoked']
            self.native._send(self.native.selected, '用户名=operator\n密码=temp-only')
            self.assertIsNone(self.service.business_inputs.pending(self.root))
            self.assertEqual(self.capabilities.jobs.operator_summaries(), [])

    def test_reply_arriving_before_question_worker_exits_resumes_without_another_message(self):
        from line_check_assistant.test_item_config_store import TelnetSettings
        original = self.service.message
        def reply_while_running(sid, role, body, *args, **kwargs):
            result = original(sid, role, body, *args, **kwargs)
            if role == 'assistant' and args == ('question',) and 'Telnet 密码' in body:
                self.assertIn(sid, self.service.running)
                self.service.business_inputs.local(self.root, '密码=early-fixture')
            return result
        with patch(fixture.version_fixture.MODULE + 'TestItemConfigStore.load',
                   return_value=SimpleNamespace(telnet=TelnetSettings(password=''))), patch.object(
                   self.service, 'message', side_effect=reply_while_running), patch(
                   fixture.version_fixture.MODULE + 'query_device_project_info',
                   side_effect=fixture.NativeBusinessTests.device.__get__(self)) as read:
            self.native._send(self.root, '查询 DUT01 软件版本')
            self._wait_version_result()
            read.assert_called_once()
            self.assertEqual(len(self.capabilities.jobs.operator_summaries()), 1)

    def _two_version_projects(self):
        from dataclasses import replace, asdict
        from pathlib import Path
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from line_check_assistant.test_item_config_store import TestItemConfigStore
        from src.services.project_store import ProjectStore
        from src.services.qt_ai_report_handoff import QtAiReportHandoff
        from src.services.qt_execution_adapter import QtExecutionAdapter
        self.config_patch.stop()
        projects = ProjectStore(Path(__file__).resolve().parents[1])
        base = Path(self.temp.name)
        source = projects.create(base / 'source', '开关机_NP7287XGS')
        dest = projects.create(base / 'aging', '全业务老化_NP7287XGS')
        def configure(ctx, saved):
            channels = ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini')
            first = ChannelConfig(section='channel_1', enabled=True, vlan_name='vlan116', adapter_alias='vlan116',
                            serial_port='COM16', network_card_ip='192.168.1.116' if saved else '',
                            device_manage_ip='192.168.1.1' if saved else '')
            channels.save([first])
            settings = TestItemConfigStore(ctx.config_dir / 'test_project_config.ini')
            cfg = settings.load()
            settings.save(replace(cfg, telnet=replace(cfg.telnet, user='fixture-user' if saved else '',
                                  password='fixture-private-login' if saved else '', telnet_no_user_password_flag=0)))
            projects.save(ctx)
            return channels, settings
        configure(source, True)
        channels, settings = configure(dest, False)
        execution = self.service.execution
        execution.context = self.capabilities.project_context = dest
        self.capabilities.devices.config_path = settings.config_path
        execution.editor_open, execution.channel_editor = False, None
        execution.workspace.projects, execution.workspace.recent = projects, []
        execution.workspace.guard_project_workers = lambda ctx: None
        execution._binding = QtExecutionAdapter._binding.__get__(execution)
        self.capabilities.snapshot = lambda: dict(self.snapshot, channels=[asdict(c) for c in channels.load()])
        self.native.handoff = QtAiReportHandoff(dest, self.service)
        self.targets = self.native.handoff.configured_targets()
        self.diag.configure(self.profile, self.targets)
        self.service.target_current = lambda t: self.native.handoff._target(t.channel) == t
        return source, dest, channels, settings

    def _wait_version_result(self):
        self.service.jobs.join()
        until = time.monotonic() + 3
        while not self.capabilities.jobs.idle and time.monotonic() < until:
            time.sleep(.01)

    def test_two_projects_ask_four_fields_then_offer_reuse_and_save_only_on_request(self):
        source, dest, channels, settings = self._two_version_projects()
        source_revision, first_revision = source.identity.revision, dest.identity.revision
        seen = []
        def read(request, emit):
            seen.append((request.bind_ip, request.device_host, request.telnet.user, request.telnet.password))
            return fixture.version_fixture.DeviceProjectInfo('S-sample', 'T-sample', 'offline')
        with patch(fixture.version_fixture.MODULE + 'query_device_project_info', side_effect=read):
            self.native._send(self.root, '查一下《全业务老化_NP7287XGS》的DUT1的软件版本')
            self.service.jobs.join()
            sid = self.native.selected
            req = self.service.business_inputs.pending(self.root)
            self.assertEqual(set(req.missing), {(1,'device_host'), (1,'bind_ip'), (0,'user'), (0,'password')})
            self.assertFalse(req.reuse)
            self.native._send(sid, '和《开关机_NP7287XGS》的DUT1是同一台样机')
            self.assertEqual(req.reuse, ('开关机_NP7287XGS', 1))
            self.assertEqual(req.overrides, {})
            self.native._send(sid, '沿用')
            self.assertEqual(set(req.missing), {(1,'device_host'), (1,'bind_ip')})
            self.native._send(sid, '网卡IP=无效IP')
            self.assertEqual(self.capabilities.jobs.operator_summaries(), [])
            self.native._send(sid, '网卡IP=192.168.1.116，样机IP=192.168.1.1\n记住到当前项目')
            self._wait_version_result()
        self.assertEqual(seen, [('192.168.1.116', '192.168.1.1', 'fixture-user', 'fixture-private-login')],
                         (self.logs[-10:], self.store.chat_items(sid)[-2:]))
        self.assertNotEqual(first_revision, dest.identity.revision)
        self.assertEqual(source_revision, source.identity.revision)
        self.assertEqual(channels.load()[0].network_card_ip, '192.168.1.116')
        self.assertEqual(settings.load().telnet.password, 'fixture-private-login')
        self.assertFalse(self.service.execution.workspace.projects.dirty(dest))
        self.assertNotIn('fixture-private-login', str((self.store.chat_items(sid),self.requests,self.logs)))

    def test_configuration_window_answer_resumes_after_only_missing_fields_change(self):
        from dataclasses import replace
        _, ctx, channels, settings = self._two_version_projects()
        with patch(fixture.version_fixture.MODULE + 'query_device_project_info',
                   side_effect=fixture.NativeBusinessTests.device.__get__(self)) as read:
            self.native._send(self.root, '查询 DUT01 软件版本')
            self.service.jobs.join()
            self.assertIsNotNone(self.service.business_inputs.pending(self.root))
            first = channels.load()[0]
            channels.save([replace(first, network_card_ip='192.168.1.116', device_manage_ip='192.168.1.1')])
            cfg = settings.load()
            settings.save(replace(cfg, telnet=replace(cfg.telnet, user='external', password='external-fixture')))
            self.service.execution.workspace.projects.save(ctx)
            self.native._send(self.native.selected, '填好了')
            self._wait_version_result()
            self.assertEqual(read.call_count, 1, (self.logs[-10:], self.store.chat_items(self.native.selected)[-2:]))

    def test_same_dut_statement_in_workspace_history_only_offers_reuse(self):
        self._two_version_projects()
        statement = '《开关机_NP7287XGS》的DUT1和《全业务老化_NP7287XGS》的DUT1是同一台样机'
        self.native.set_global_history(self.root, (('user', statement),))
        self.native._send(self.root, '查一下《全业务老化_NP7287XGS》的DUT1的软件版本')
        self.service.jobs.join()
        req = self.service.business_inputs.pending(self.root)
        self.assertEqual(req.reuse, ('开关机_NP7287XGS', 1))
        self.assertFalse(req.overrides)
        self.native._send(self.native.selected, '不沿用')
        self.assertFalse(req.reuse)
        self.assertFalse(req.overrides)
        self.assertFalse(self.capabilities.jobs.operator_summaries())

    def test_target_switch_and_expired_ticket_cannot_resume_original_version(self):
        from line_check_assistant.test_item_config_store import TelnetSettings
        with patch(fixture.version_fixture.MODULE + 'TestItemConfigStore.load',
                   return_value=SimpleNamespace(telnet=TelnetSettings(password=''))):
            for command in ('切换到 DUT02', 'expire'):
                self.native._send(self.native.selected, '查询 DUT01 软件版本')
                self.service.jobs.join()
                sid = self.native.selected
                req = self.service.business_inputs.pending(self.root)
                if command == 'expire':
                    req.expires = 0
                    self.service.business_inputs.expire()
                else:
                    self.native._send(sid, command)
                self.assertIsNone(self.service.business_inputs.pending(self.root))
                self.native._send(self.native.selected, f'/补参 {req.token} 密码=obsolete-input')
                self.assertFalse(self.capabilities.jobs.operator_summaries())
                self.assertNotIn('obsolete-input', str(self.requests))

    def test_remote_member_can_recheck_saved_inputs_from_original_group(self):
        from dataclasses import replace
        from src.services.chat_business_inputs import remote_reply
        from src.models.ai_actions import ActionAssessment
        _, ctx, channels, settings = self._two_version_projects()
        self.service.direct_authority = lambda src: src.get('kind') == 'feishu'
        source = dict(kind='feishu', robot='bot', corp='corp', sender='member', group='original', chat_type='group')
        with patch(fixture.version_fixture.MODULE + 'query_device_project_info',
                   side_effect=fixture.NativeBusinessTests.device.__get__(self)) as read, patch.object(
                   self.service, '_review_action', return_value=ActionAssessment('ordinary', 'read fixture')):
            query = self.service.router.send('查询 DUT01 软件版本', self.profile, source=source)
            self.service.jobs.join()
            sid = query['identifier']
            req = self.service.business_inputs.pending(query['conversation_id'])
            self.assertIsNotNone(req, self.logs[-10:])
            channels.save([replace(channels.load()[0], network_card_ip='192.168.1.116', device_manage_ip='192.168.1.1')])
            cfg = settings.load()
            settings.save(replace(cfg, telnet=replace(cfg.telnet, user='external', password='external-fixture')))
            self.service.execution.workspace.projects.save(ctx)
            msg = SimpleNamespace(robot='bot', corp='corp', sender='member', group='other', id='status',
                                  text=f'/补参 {req.token} 填好了')
            self.assertTrue(remote_reply('feishu', msg, False))
            self.assertFalse(req.ready)
            msg.group = 'original'
            self.assertTrue(remote_reply('feishu', msg, False))
            self._wait_version_result()
        self.assertEqual(read.call_count, 1, (self.logs[-8:], self.store.chat_items(sid)[-2:]))
        self.assertEqual(self.store.chat(sid)['version_query']['state'], 'completed')

    def test_parameter_table_path_continues_to_original_approval(self):
        from src.models.ai_actions import ActionAssessment
        from src.services.capability_parameter_services import ParameterCapabilities
        ParameterCapabilities(self.capabilities)
        self.permission[0] = ASK
        table = r'C:\fixture\参数 表.xlsx'
        with patch.object(self.service, '_review_action', return_value=ActionAssessment('dangerous', '参数写入')), \
                patch.object(self.capabilities, 'validate') as validate, patch.object(self.capabilities, 'execute') as execute:
            self.native._send(self.root, '/执行业务 parameters.write {"channel_ids":[1]}')
            self.service.jobs.join()
            req = self.service.business_inputs.pending(self.root)
            self.assertEqual(req.missing, {(0, 'table_path'): '参数表路径'})
            self.assertFalse(self.store.actions(self.native.selected))
            self.native._send(self.native.selected, table)
            action = self.pending()
            self.assertEqual(action['params']['arguments'], dict(channel_ids=[1], table_path=table))
            self.assertEqual(validate.call_args.args[:2], ('parameters.write', dict(channel_ids=[1], table_path=table)))
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], False)
            self.service.jobs.join()
            execute.assert_not_called()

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
        self.service.access.targets = self.targets[:1]
        self.responses.extend((self.request('logs.power', [2]), chat('已结束核对')))
        self.native._send(self.native.selected, '再读取 DUT02 的开关机日志')
        self.service.jobs.join()
        self.assertEqual(len(self.history), 3)
        self.assertIn('DUT02 超出当前诊断授权范围', str(self.requests[-1]['messages']))

    def test_read_only_heading_is_temporary_and_ignores_log_references(self):
        from src.services.qt_global_project_access import project_dut_question, requested_project_duts
        question = project_dut_question('请只读分析当前项目的 DUT06 · 第187轮 · 同期日志 DUT03', ())
        self.assertTrue(question.temporary)
        self.assertEqual(requested_project_duts(question.text), (6,))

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
        execution.context = SimpleNamespace(identity=SimpleNamespace(project_id='project-b'), saved_root=self.store.directory)
        execution.other_jobs_active = lambda: True
        execution.check_peer_resources = Mock()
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

    def test_restricted_turn_cannot_acquire_product_authority_before_or_after_revocation(self):
        access = self.service.global_access
        session = self.store.chat(self.root)
        adapter = self.service.global_capabilities
        for scope in ('pc', 'serial'):
            access.freeze(session, (), '本轮只读取证', read_scope=scope)
            self.assertIsNone(self.service.capabilities_for(self.root))
            self.assertIsNotNone(access.valid(session))
            with self.assertRaises(CapabilityError):
                adapter.authority(self.root)
            self.permission[1] += '-changed'
            self.assertIsNone(access.valid(session))
            state = self.service.collection_status(self.root)
            self.assertFalse(state['enabled'])
            self.assertFalse(state['passive_serial'])
            self.assertEqual(self.service.tools_for_turn(state, 'pc'), [])
            with self.assertRaises(CapabilityError):
                adapter.authority(self.root)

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
                   side_effect=fixture.NativeBusinessTests.device.__get__(self)) as read_version:
            self.native._send(self.root, '可以帮我查一下DUT01的软件版本吗？')
            self.service.jobs.join()
            deadline = time.monotonic() + 5
            while not self.capabilities.jobs.idle and time.monotonic() < deadline:
                time.sleep(.01)
            read_version.assert_called_once()
            first = self.native.selected
            self.native._send(first, '再查询DUT02的')
            self.service.jobs.join()
        self.assertEqual(self.store.chat(first)['qt_global_version_result']['state'], 'succeeded', self.logs[-12:])
        self.assertEqual(self.store.chat(self.native.selected)['target']['channel'], 2)
        self.assertEqual(self.store.chat(self.native.selected)['last_product_job']['capability'], 'device.version')

    def test_repeated_version_question_reports_one_running_job_and_one_actual_result(self):
        self.service.execution.context = self.capabilities.project_context
        self.native.operator_actions = QtChatOperations(self.native, self.service.execution)
        self.native._route_errors = {}
        started, release = Event(), Event()

        def delayed(request, emit):
            started.set()
            if not release.wait(5):
                raise RuntimeError('模拟查询未释放')
            return fixture.NativeBusinessTests.device(self, request, emit)

        with patch(fixture.version_fixture.MODULE + 'query_device_project_info', side_effect=delayed) as query:
            try:
                self.native._send(self.root, '可以帮我查一下 DUT01 的软件版本吗？')
                self.service.jobs.join()
                self.assertTrue(started.wait(3))
                sid = self.native.selected
                self.native._send(sid, '帮我查一下 DUT01 的软件版本')
                self.service.jobs.join()
                messages = [m['text'] for m in self.store.chat_items(sid) if m['role'] == 'assistant']
                self.assertEqual(messages, ['已提交 DUT01 的软件版本查询，正在排队。',
                                            '还在查 DUT01 的软件版本，用的是刚才那次查询。结果会显示在这里。'])
            finally:
                release.set()
            deadline = time.monotonic() + 5
            while not self.capabilities.jobs.idle and time.monotonic() < deadline:
                time.sleep(.01)
            jobs = self.store.chat(sid)
            self.native.operator_actions.publish_jobs(sid, jobs)
            self.native.operator_actions.publish_jobs(sid, jobs)
            query.assert_called_once()
        results = [m for m in self.store.chat_items(sid) if m['kind'].startswith('operator_job:')]
        self.assertEqual(len(results), 1)
        expected = 'S' + self.targets[0].bind_ip.rsplit('.', 1)[1]
        self.assertIn(f'DUT01 的软件版本是 {expected}。', results[0]['text'])
        self.assertIn('内部软件版本 T1', results[0]['text'])
        self.assertNotIn(jobs['last_product_job']['job'], results[0]['text'])
        self.assertFalse(self.requests)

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

    def test_named_version_replaces_old_selection_and_rejection_never_reads_device(self):
        self.permission[:] = [ASK, 'ask-version']
        self.native._send(self.root, '切到 DUT02')
        question = '查一下《全业务老化_NP7287XGS》的DUT01的软件版本'
        self.responses.append(chat(json.dumps(dict(risk='ordinary', reason='读取版本'))))
        with patch(fixture.version_fixture.MODULE + 'query_device_project_info') as read:
            self.native._send(self.native.selected, question)
            action = self.pending()
            selected = self.native.selected
            self.assertEqual(action['params'], dict(capability_id='device.version', arguments={'channel_ids': [1]}))
            self.assertEqual(self.service.global_capabilities.authority(selected).channels, (1,))
            self.assertEqual(list(self.store.chat(self.root)['dut_selection']), ['1'])
            self.service.actions.decide(selected, action['id'], action['fingerprint'], False)
            self.service.jobs.join()
            read.assert_not_called()
        self.assertIn(question, [row['text'] for row in self.store.chat_items(selected) if row['role'] == 'user'])
        self.assertEqual(self.capabilities.jobs.operator_summaries(), [])

    def test_temporary_named_batch_keeps_selection_and_rechecks_mapping_before_approval(self):
        self.native._send(self.root, '切到 DUT02')
        self.permission[:] = [ASK, 'ask-version']
        self.responses.append(chat(json.dumps(dict(risk='ordinary', reason='读取版本'))))
        with patch(fixture.version_fixture.MODULE + 'query_device_project_info') as read:
            self.native._send(self.native.selected, '这次只查全业务老化_NP7287XGS项目的DUT01、DUT03的软件版本')
            action = self.pending()
            selected = self.native.selected
            self.assertEqual(action['params']['arguments']['channel_ids'], [1, 3])
            self.assertEqual(self.service.global_capabilities.authority(selected).channels, (1, 3))
            self.assertEqual(list(self.store.chat(self.root)['dut_selection']), ['2'])
            self.service.target_current = lambda target: target.channel != 3
            with self.assertRaises(ValueError):
                self.service.actions.decide(selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            read.assert_not_called()
        self.assertEqual(self.capabilities.jobs.operator_summaries(), [])

    def test_invalid_named_dut_and_quoted_history_cannot_extend_authority(self):
        self.native._send(self.root, '切到 DUT02')
        original = self.native.selected
        with self.assertRaisesRegex(ValueError, 'DUT04'):
            self.native._send(original, '查一下《全业务老化_NP7287XGS》的DUT04的软件版本')
        with self.assertRaisesRegex(ValueError, '执行项目不一致'):
            self.native._send(original, '查一下《其他项目》的DUT01的软件版本')
        self.responses.extend((self.request('logs.power', [1]), chat('没有执行')))
        self.native._send(original, '解释这段历史消息：“查一下《全业务老化_NP7287XGS》的DUT01的软件版本”')
        self.service.jobs.join()
        self.assertEqual(self.service.global_capabilities.authority(original).channels, (2,))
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
