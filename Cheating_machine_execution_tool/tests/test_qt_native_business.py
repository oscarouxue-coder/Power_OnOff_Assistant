"""Qt local requests through the existing approval and durable job paths, with Fake devices."""
from types import SimpleNamespace
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
from functools import partial
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

import test_ai_version_query as version_fixture
from qt_execution_fakes import install_native_fixture_locks
from test_ai_core import call, chat
from src.models.capabilities import CapabilityAuthority, CapabilityError
from src.services.qt_ai_chat import QtAiChat, QtLocalConversation
from src.services.qt_device_diagnostics import QtDevicePermissions, QtDiagnosticToolExecutor
from src.services.qt_native_business import business_list_entry, local_business_request
from src.services.project_diagnostic_transport import ProjectDiagnosticTransport


class NativeBusinessTests(unittest.TestCase):
    stop_services = version_fixture.VersionQueryTests.stop_services
    close_capabilities = version_fixture.VersionQueryTests.close_capabilities
    device = version_fixture.VersionQueryTests.device

    def setUp(self):
        # Keep simulated COM1–COM3 on a separate bench from live tasks.
        install_native_fixture_locks(self)
        version_fixture.VersionQueryTests.setUp(self)
        self.native = QtAiChat.__new__(QtAiChat)
        self.native.model_store = self.store
        self.store.set_setting('selected_profile', self.profile.id)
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

    def enable_natural_routing(self):
        self.route_replies = deque()
        self.native.closing = False
        self.native._route_errors = {}
        self.service.route_display = {}
        self.service.local_display = Mock()
        self.service.resolve_intent = QtLocalConversation.resolve_intent.__get__(self.service)
        self.native._intent_worker = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.native._intent_worker.shutdown)

    def natural(self, text, action, operation='', arguments=None, *, usage=None, **overrides):
        result = dict(intent='switch', scope='device', channel=1, question=text, clarification='',
                      workflow='business', business_action=action, operation=operation, arguments=arguments or {})
        result.update(overrides)
        response = chat(json.dumps(result, ensure_ascii=False))
        if usage is not None:
            response['usage'] = usage
        self.route_replies.append(response)
        self.native._send(self.native.selected, text)
        self.native._intent.future.result(timeout=5)
        self.native.finish_intent()
        self.assertFalse(self.native._route_errors)

    def test_natural_version_upgrade_and_bare_path_keep_target_and_approval(self):
        self.enable_natural_routing()
        root = self.native.selected
        with patch(version_fixture.MODULE + 'query_device_project_info', side_effect=self.device):
            self.native._send(root, '帮我查询DUT01的软件版本')
            action = self.pending()
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
        with patch.object(self.capabilities, 'execute') as engine, patch.object(self.capabilities, 'validate'):
            self.natural('帮我升级一下DUT01的软件版本，你需要什么信息可以问我', 'start', 'start_firmware_upgrade',
                         {'firmware_path': 'guessed.bin', 'upgrade_type': '全包升级'})
            self.assertIn('固件的本机路径', self.store.chat(root)['business_draft']['question'])
            self.assertFalse(self.store.chat(root)['business_draft']['arguments'])
            self.natural('页面升级', 'supplement', arguments={'upgrade_type': '页面升级'})
            self.assertEqual(self.store.chat(root)['business_draft']['arguments'], {'upgrade_type': '页面升级'})
            self.natural('sample.bin', 'supplement', arguments={'firmware_path': 'sample.bin'})
            action = self.pending()
            self.assertEqual(action['params'], dict(channel_ids=[1], firmware_path='sample.bin', upgrade_type='页面升级'))
            self.assertEqual(self.store.chat(self.native.selected)['thread_root'], root)
            engine.assert_not_called()
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], False)
            self.service.jobs.join()
            self.natural('升级怎么样了？', 'status', 'start_firmware_upgrade')
            self.assertIn('未获得具体业务批准', self.store.chat_items(self.native.selected)[-1]['text'])
            engine.assert_not_called()

    def test_explicit_receipt_id_never_falls_back_to_another_job(self):
        from src.services.qt_business_intent import receipt_notice
        root = self.store.chat(self.native.selected)
        self.store.update_chat(root['id'], native_dispatch={'capability': 'power.on'},
                               qt_business_tool='power_on', native_job_id='a' * 32,
                               batch_targets=[{'channel': 1}], last_product_job=dict(
                                   job='b' * 32, capability='power.on', channels=[1]))
        root = self.store.chat(root['id'])
        with patch.object(self.native, '_local_business_adapter') as adapter:
            for text in ('任务编号 ' + 'C' * 32, '任务编号 1234', 'DUT02 的任务 ' + 'a' * 32):
                self.assertIn('没有匹配', receipt_notice(self.native, root, 'power_on', text))
            adapter.assert_not_called()
            receipt_notice(self.native, root, 'power_on', '任务 ' + 'A' * 32)
            adapter.return_value.status_text.assert_called_once_with(root['id'])

    def test_natural_wan_changes_and_progress_read_original_jobs(self):
        from src.models.ai_actions import ActionAssessment
        self.enable_natural_routing()
        root = self.native.selected
        self.native._send(root, '切到 DUT01')
        def record(capability, args, authority):
            if capability == 'dut.wan.configure':
                result = {'state': 'unknown'}
            else:
                result = {'state': 'succeeded', 'items': [dict(ok=True, connections=[dict(index='2', vlan_id='230')])]}
            return self.capabilities.jobs.start(capability, args, authority, (), lambda _: result)
        with patch.object(self.capabilities, 'execute', side_effect=record) as engine, patch.object(
                self.service, '_review_action', return_value=ActionAssessment('ordinary', 'Fake review')):
            self.natural('看看它的 WAN', 'start', 'query_wan')
            action = self.pending()
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            self.natural('帮我改一下 WAN', 'start', 'configure_wan', {'settings': {'operation': 'modify'}})
            self.assertIn('WAN 连接编号', self.store.chat(root)['business_draft']['question'])
            self.natural('连接 2 的 VLAN 改为 230', 'supplement', arguments={
                'settings': {'connection_index': '2', 'vlan_id': '230'}})
            action = self.pending()
            self.assertEqual(engine.call_count, 1)
            self.assertEqual(action['params'], {'channel_ids': [1], 'preserve_existing': True, 'settings': {
                'operation': 'modify', 'connection_index': '2', 'vlan_id': '230'}})
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            self.natural('任务怎么样了？', 'status')
            self.assertEqual(len(self.store.chat(root)['qt_receipt_choices']), 2)
            self.native._send(self.native.selected, '1')
            self.assertIn('原任务', self.store.chat_items(self.native.selected)[-1]['text'])
            self.assertEqual(engine.call_count, 2)
            self.native._send(self.native.selected, '核对上一笔任务结果')
            note = self.store.chat_items(self.native.selected)[-1]['text']
            self.assertIn('原任务', note)
            self.assertIn('缺少原任务结束后、目标一致的成功WAN 查询回执', note)
            self.assertIn('原任务保留待核实', note)
            self.assertEqual(engine.call_count, 2)
            self.natural('再次查询它的 WAN', 'start', 'query_wan')
            action = self.pending()
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            self.native._send(self.native.selected, '核对上一笔任务结果')
            note = self.store.chat_items(self.native.selected)[-1]['text']
            self.assertIn('vlan_id · 一致', note)
            self.assertIn('原任务保留待核实', note)
            self.assertEqual(engine.call_count, 3)

    def test_reconciliation_checks_only_supported_readback_fields(self):
        from src.services.qt_native_business import _readback_lines

        wan = dict(capability_id='dut.wan.configure', request=dict(arguments=dict(channel_ids=[3], settings=dict(
            operation='modify', connection_index='2', vlan_id='230', nat_enabled=False, pppoe_password='fake-secret'))))
        read = dict(result=dict(items=[dict(ok=True, connections=[dict(index='2', vlan_id='234', nat_enabled=False)])]))
        self.assertEqual(_readback_lines(wan, read, None), ['vlan_id · 不一致', 'nat_enabled · 一致'])
        upgrade = dict(capability_id='firmware.upgrade', request=dict(arguments=dict(channel_ids=[3, 4])))
        read = dict(result=dict(items=[dict(status='succeeded', channel='VLAN_03', software_version='V2')]))
        self.assertEqual(_readback_lines(upgrade, read, 'V2'), [
            'DUT03 · 当前软件版本 V2，与提供的目标版本 V2 一致', 'DUT04 · 软件版本未读到'])

    def test_natural_upgrade_corrects_failed_preflight_and_consumes_confirmation_once(self):
        self.enable_natural_routing()
        root = self.native.selected
        confirmation = '确认固件适配 abcd1234'
        results = [CapabilityError('firmware_not_found', '未找到固件'),
            CapabilityError('compatibility_confirmation_required', '请核对固件',
                firmware={'path': 'new.bin', 'sha256': 'fixture-hash'}, confirmation=confirmation), {'ok': True}]
        with patch.object(self.capabilities, 'validate', side_effect=results), patch.object(
                self.capabilities.upgrades, 'confirm') as confirm, patch.object(
                self.capabilities, 'execute', return_value={'job_id': 'fixture'}) as execute:
            self.natural('给 DUT01 页面升级，用 old.bin', 'start', 'start_firmware_upgrade',
                         {'firmware_path': 'old.bin', 'upgrade_type': '页面升级'})
            self.service.jobs.join()
            self.assertEqual(self.store.chat(root)['business_draft']['arguments'], {'upgrade_type': '页面升级'})
            def entry():
                return business_list_entry(self.store.chat(root), self.store.chat(self.native.selected))
            self.assertEqual(entry(), ('DUT01 · 固件升级', '等待补充参数'))
            self.natural('new.bin', 'supplement', arguments={'firmware_path': 'new.bin'},
                         usage=dict(prompt_tokens=210, completion_tokens=14))
            self.service.jobs.join()
            route = self.store.chat(root)['qt_route_usage']
            self.assertEqual((route['request_kind'], route['source'], route['total_tokens']),
                             ('intent_route', 'api', 224))
            calls_before_confirmation = len(self.requests)
            self.assertIn('fixture-hash', self.store.chat_items(self.native.selected)[-1]['text'])
            self.assertEqual(entry(), ('DUT01 · 固件升级', '等待固件适配确认'))
            with self.assertRaisesRegex(ValueError, '没有对应'):
                self.native._send(self.native.selected, '确认固件适配 12345678')
            self.assertEqual(entry()[1], '等待固件适配确认')
            execute.assert_not_called()
            self.native._send(self.native.selected, confirmation)
            action = self.pending()
            execute.assert_not_called()
            self.assertEqual(action['params']['firmware_path'], 'new.bin')
            self.service.reply_display = {}
            usage = self.native._context_view(self.store.chat(self.native.selected), True,
                                              members=self.store.chats())
            self.assertEqual(usage.heading, '本步未调用模型\n上次请求 · 目标识别')
            self.assertEqual(usage.used, 224)
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            self.assertEqual(entry()[1], '已受理')
            adapter = self.service.local_business_adapter
            sid = self.native.selected
            def reply():
                rows = [m for m in self.store.chat_items(sid) if m['kind'] == 'native_job:fixture']
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['role'], 'assistant')
                return rows[0]
            self.assertIn('已接到DUT01 的页面升级任务', reply()['text'])
            stamp = reply()['created']
            for state, stage, expected, message in [
                    ('queued', 'preparing', '排队中', '正在准备执行'), ('running', 'preparing', '执行中', '正在准备升级'),
                    ('running', 'transferring', '执行中', '正在传输固件'), ('running', 'waiting_reboot', '执行中', '正在等待设备重启'),
                    ('stop_requested', 'waiting_reboot', '正在停止', '正在等待安全停止'), ('succeeded', 'succeeded', '已完成', '已完成')]:
                row = dict(job_id='fixture', state=state, stage=stage, capability_id='firmware.upgrade')
                with patch.object(adapter, 'receipt', return_value=row):
                    self.assertTrue(adapter.publish_terminal(self.native.selected))
                    if state != 'succeeded':
                        self.assertFalse(adapter.publish_terminal(self.native.selected))
                self.assertEqual(reply()['created'], stamp)
                self.assertIn(message, reply()['text'])
                self.assertEqual(entry()[1], expected)
            self.assertFalse(self.store.save_job_reply(sid, 'fixture', '迟到的受理回执', initial=True))
            self.assertIn('已完成', reply()['text'])
            from test_qt_ai_turn_display import TurnDisplayTests
            from src.services.ai_record_titles import AiRecordTitles
            conversation, _ = TurnDisplayTests._cancel_conversation(self.store)
            view = TurnDisplayTests._cancel_view(self.store, conversation, sid)
            view.titles = AiRecordTitles(self.store, conversation.emit)
            for cursor in (None, 1):
                view.cursor = cursor
                usage = view.snapshot().context_usage
                self.assertEqual(usage.heading, '本步未调用模型\n上次请求 · 目标识别')
                self.assertEqual(usage.used, 224)
            for row in self.store.chats():
                if row.get('qt_route_usage'):
                    self.store.update_chat(row['id'], qt_route_usage=None)
            legacy = view.snapshot().context_usage
            self.assertEqual(legacy.heading, '本步未调用模型\n历史模型用量未记录')
            self.assertIsNone(legacy.used)
            self.assertEqual(len(self.requests), calls_before_confirmation)
            with self.assertRaisesRegex(ValueError, '没有对应'):
                self.native._send(self.native.selected, confirmation)
            confirm.assert_called_once()
            execute.assert_called_once()

    def test_terminal_upgrade_bubble_recovers_original_job_without_dispatch(self):
        from src.services.ai_store import DiagnosticStore
        adapter = self.native._local_business_adapter()
        reopened = DiagnosticStore(self.store.directory)
        self.addCleanup(reopened.close)
        for state, expected in [('failed', '失败'), ('unknown', '结果待核实'), ('stopped', '已停止')]:
            sid = self.service.create_blank_session(self.profile)
            self.store.update_chat(sid, qt_business_tool='start_firmware_upgrade', batch_targets=[dict(channel=1)])
            args = dict(upgrade_type='全包升级', transfer_method='Tftp指令', channel_ids=[1])
            row = dict(job_id='saved-job', capability_id='firmware.upgrade', state=state, stage=state,
                       request=dict(arguments=args), result=dict(items=[dict(vlan='vlan116', message='原引擎原因')]))
            with patch.object(adapter, 'receipt', return_value=row):
                adapter.publish_terminal(sid)
                adapter.publish_terminal(sid)
            replies = [m for m in reopened.chat_items(sid) if m['kind'] == 'native_job:saved-job']
            self.assertEqual(len(replies), 1)
            self.assertIn('DUT01 的TFTP 指令全包升级 · ' + expected, replies[0]['text'])
            self.assertIn('原引擎原因', replies[0]['text'])
        self.assertFalse(any(m['kind'] == 'native_job:saved-job' for m in self.store.chat_items(self.native.selected)))

    def test_full_access_upgrade_preflight_failure_waits_for_firmware_confirmation(self):
        self.enable_natural_routing()
        self.native.access.permission_mode = 'full_access'
        receipt = CapabilityError('compatibility_confirmation_required', '请核对固件',
                                  firmware={'path': 'test.bin', 'sha256': 'sample'}, confirmation='确认固件适配 12345678')
        with patch.object(self.capabilities, 'execute', side_effect=receipt):
            self.natural('给 DUT01 页面升级，用 test.bin', 'start', 'start_firmware_upgrade',
                         {'firmware_path': 'test.bin', 'upgrade_type': '页面升级'})
            self.service.jobs.join()
        row = self.store.chat(self.native.selected)
        self.assertEqual(row['native_terminal'], 'failed')
        self.assertEqual(business_list_entry({}, row), ('DUT01 · 固件升级', '等待固件适配确认'))
        self.assertFalse(self.capabilities.jobs.runtime_states())

    def test_business_list_uses_saved_job_and_preflight_evidence(self):
        base = dict(qt_business_tool='start_firmware_upgrade', batch_targets=[{'channel': 1}])
        for fields, expected in [
                (dict(native_terminal='failed', qt_firmware_confirmation='确认固件适配 00000012'), '等待固件适配确认'),
                (dict(native_terminal='failed', qt_admission_code='resource_busy'), '资源占用'),
                (dict(native_terminal='failed', qt_admission_code='previous_result_unknown'), '待核实'),
                (dict(native_terminal='failed', qt_business_notice='预检错误'), '未启动'),
                (dict(native_terminal='blocked'), '未获批准'), (dict(native_terminal='cancelled'), '已取消'),
                (dict(native_terminal='failed', native_job_id='real-job', qt_firmware_confirmation='old'), '失败'),
                (dict(native_terminal='unknown', native_job_id='real-job'), '待核实'),
                (dict(native_terminal='skipped', native_job_id='real-job'), '已跳过'),
                (dict(native_terminal='stopped', native_job_id='real-job'), '已停止')]:
            with self.subTest(fields=fields):
                self.assertEqual(business_list_entry({}, dict(base, **fields))[1], expected)
        self.assertEqual(business_list_entry(dict(qt_receipt_choices=['a', 'b']), base)[1], '等待选择任务')
        self.assertEqual(business_list_entry({}, dict(qt_operator_jobs={'job': '查询版本'})), ('查询版本', '等待任务回执'))
        self.assertEqual(business_list_entry(dict(business_draft=dict(operation='power_off', targets={})), base),
                         ('下电', '等待选择设备'))

    def test_natural_ambiguity_cancel_consult_and_catalogue(self):
        from src.services.qt_business_intent import available_operations, capability_id
        from src.services.qt_native_business import BUSINESS_OPERATIONS
        self.enable_natural_routing()
        root = self.native.selected
        self.native._send(root, '切到 DUT01、DUT02')
        with patch.object(self.native, '_dispatch_local_business') as dispatch:
            self.natural('给它上电', 'start', 'power_on')
            self.assertIn('哪台', self.store.chat(root)['business_draft']['question'])
            self.natural('好的', 'supplement', scope='batch', channel=None, channels=[1, 2])
            self.assertFalse(self.store.chat(root)['business_draft']['targets'])
            self.natural('先不办了', 'cancel')
            self.assertIsNone(self.store.chat(root)['business_draft'])
            self.natural('怎么升级？', 'consult', clarification='请先选择固件。')
            self.natural('帮我做个未开放的业务', 'unsupported')
            self.assertIn('尚未接入', self.store.chat_items(self.native.selected)[-1]['text'])
            self.natural('给 DUT02 上电', 'start', 'power_on', channel=1)
            self.assertIn('不一致', self.store.chat_items(self.native.selected)[-1]['text'])
            dispatch.assert_not_called()
            from src.services.capability_parameter_services import ParameterCapabilities
            ParameterCapabilities(self.capabilities)
            operations = available_operations(self.capabilities.registry)
            for name, tool in BUSINESS_OPERATIONS.items():
                with self.subTest(name=name):
                    self.assertEqual(operations[tool]['label'], name)
                    self.natural('请办理' + name + ' DUT01', 'start', tool)
                    self.assertEqual(capability_id(tool), self.capabilities.registry.get(capability_id(tool)).capability_id)
                    if (self.store.chat(root).get('business_draft') or {}).get('operation') == tool:
                        self.natural('取消准备', 'cancel')
                    else:
                        self.assertEqual(dispatch.call_args.args[3], (tool, (1,)))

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
            reply = self.store.chat_items(sid)[-1]['text']
            self.assertIn('DUT01 的软件版本是 S21。', reply)
            self.assertIn('DUT03 的软件版本是 S23。', reply)
            self.assertEqual(reply.count('内部软件版本 T1，编译时间 synthetic time。'), 2)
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
            session = self.store.chat(self.native.selected)
            self.assertEqual(business_list_entry({}, session), ('DUT02 · 下电', '已拒绝'))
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

    def test_5g_password_is_private_across_approval_execution_and_receipt(self):
        from qt_wifi_fakes import WifiHarness
        wifi = WifiHarness()
        self.snapshot['upgrade_settings'].update(parameter_initial_username='fixture-user',
                                                 parameter_initial_password='fixture-password')
        key = 'private-wifi-change'
        args = dict(capability_id='dut.wifi_5g.configure',
                    arguments=dict(channel_ids=[2], settings=dict(password=key)))
        self.responses.extend([chat('', [call('execute_capability', json.dumps(args))]), chat('已提交。')])
        with patch('src.services.capability_device_services.run_dut_advanced_config_batch', wifi.configure_batch):
            self.native._send(self.native.selected, '/业务 配置5G DUT02 修改密码')
            action = self.pending()
            self.assertNotIn(key, str(action))
            self.assertEqual(action['params']['arguments']['settings'], {'password': '<已隐藏>'})
            self.assertFalse(wifi.calls)
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            end = time.monotonic() + 5
            while not self.capabilities.jobs.idle and time.monotonic() < end:
                time.sleep(.01)
            self.assertTrue(self.capabilities.jobs.idle)
        self.assertEqual(self.capabilities.jobs.operator_summaries()[0][1:],
                         ('dut.wifi_5g.configure', 'succeeded', [2]))
        self.assertEqual(list(wifi.states), ['通道 2'])
        writes = [c[4]['paths'] for c in wifi.states['通道 2'].calls if c[0] == 'call']
        self.assertEqual(writes, [[{'addr': 'Device.WiFi.AccessPoint.22.Security.', 'obj_path': {'X_SDMC_Key': key}}]])
        with self.capabilities.jobs.lock:
            rows = self.capabilities.jobs.db.execute('SELECT payload,result FROM jobs').fetchall()
            rows.extend(self.capabilities.jobs.db.execute('SELECT message FROM job_events').fetchall())
        self.assertNotIn(key, str(rows))
        self.assertTrue(all(session.closed for session in wifi.sessions))

    def test_6g_configuration_uses_only_approved_target_and_returns_verified_ssid(self):
        from qt_wifi_fakes import WifiHarness
        from src.models.ai_actions import ActionAssessment
        wifi = WifiHarness()
        self.snapshot['upgrade_settings'].update(parameter_initial_username='fixture-user',
                                                 parameter_initial_password='fixture-password')
        args = dict(capability_id='dut.wifi_6g.configure',
                    arguments=dict(channel_ids=[2], settings=dict(ssid='Lab02_6G')))
        self.responses.extend([chat('', [call('execute_capability', json.dumps(args))]), chat('已提交。')])
        with patch.object(self.service, '_review_action', return_value=ActionAssessment('ordinary', '模拟审阅')), \
                patch('src.services.capability_device_services.run_dut_status_query_batch', wifi.query_batch), \
                patch('src.services.capability_device_services.run_dut_advanced_config_batch', wifi.configure_batch):
            self.native._send(self.native.selected, '/业务 配置6G DUT02 将名称改为 Lab02_6G')
            action = self.pending()
            self.assertEqual(action['params'], args)
            self.assertFalse(wifi.calls)
            self.service.actions.decide(self.native.selected, action['id'], action['fingerprint'], True)
            self.service.jobs.join()
            end = time.monotonic() + 5
            while not self.capabilities.jobs.idle and time.monotonic() < end:
                time.sleep(.01)
            self.assertTrue(self.capabilities.jobs.idle)
        self.assertEqual(self.capabilities.jobs.operator_summaries()[0][1:],
                         ('dut.wifi_6g.configure', 'succeeded', [2]))
        self.assertEqual(list(wifi.states), ['通道 2'])
        self.assertEqual(wifi.states['通道 2'].ssids['Device.WiFi.SSID.13.']['SSID'], 'Lab02_6G')
        self.assertTrue(all(session.closed for session in wifi.sessions))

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
