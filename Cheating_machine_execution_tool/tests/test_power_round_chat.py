"""Cycle evidence through the native workspace, backed by isolated project archives."""
from datetime import datetime
from types import SimpleNamespace
import json
from threading import Event
import unittest
from unittest.mock import patch

from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
from src.models.capabilities import CapabilityAuthority
from src.services.power_round_evidence import read_rounds
from src.services.qt_log_history import read_channel_history
from src.services.workspace_power_rounds import METHOD
from src.services.native_skill_catalog import history
import test_qt_workspace_chat as workspace_fixture
from src.models.ai_diagnostics import ModelReply


class PowerRoundChatTests(unittest.TestCase):
    setUp = workspace_fixture.WorkspaceChatTests.setUp
    close = workspace_fixture.WorkspaceChatTests.close
    wait = workspace_fixture.WorkspaceChatTests.wait
    command = workspace_fixture.WorkspaceChatTests.command
    model = workspace_fixture.WorkspaceChatTests.model
    power_project = workspace_fixture.WorkspaceChatTests.power_project
    ask = workspace_fixture.WorkspaceChatTests.ask
    action = staticmethod(workspace_fixture.WorkspaceChatTests.action)
    wait_reply = workspace_fixture.WorkspaceChatTests.wait_reply

    def sample(self, *, other_channel=7, other_cycle=1):
        devices = (3, 4, other_channel)
        profile = dict(model='fixture', test_type='power_cycle', type_config=dict(target_cycles=max(4, other_cycle)),
                       duts=[dict(channel=n, label=f'DUT{n:02d}', hardware_id=f'cycle-{n}') for n in devices])
        result = self.wait(self.adapter.submit('create_typed', self.root / 'cycle', '循环样本', profile), 'create_typed')
        self.assertFalse(result.error, result.error)
        project = result.project_id
        context = self.adapter._context(project)
        store = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
        store.save([ChannelConfig(f'channel_{n}', enabled=True, vlan_name='',
                    serial_port='' if n == 7 else f'COM{n}', network_card_ip=f'192.0.2.{n}',
                    device_manage_ip='192.0.2.254') for n in devices])
        self.command('save', project)
        route = self.command('workspace_chat_new', project, 'native')
        execution = self.adapter._execution(context)
        jobs = execution.capabilities.jobs
        ledger = jobs.project_status
        self.assertIs(ledger, self.adapter._service.status)
        for job, channels, state, principal in [('earlier', [3], 'succeeded', 'chat'), ('gui-original', [3, 4], 'running', 'gui'),
                                                ('other-device', [other_channel], 'succeeded', 'gui')]:
            run = self.adapter._service.projects.snapshot(context)
            ledger.begin(context, job, run, 'aging.start')
            ledger.update(job, state)
            with jobs.lock, jobs.db:
                jobs.db.execute('INSERT INTO jobs(id,principal,capability,payload,state,created,updated) VALUES(?,?,?,?,?,?,?)',
                                (job, principal, 'aging.start', json.dumps(dict(arguments=dict(channel_ids=channels))), state, 10, 10))
                def event(at, stage, number, **fields):
                    jobs.db.execute('INSERT INTO job_events(job_id,created,stage,message) VALUES(?,?,?,?)',
                                    (job, 1796504400 + at, stage, json.dumps(dict(channel=number, **fields))))
                if job == 'gui-original':
                    event(101, 'aging', 3, stage_text='unused', detail='第1轮完成')
                    for i in range(65):
                        event(110+i/100, 'history', 3, cycle=2, status='retry', detail='登录失败，重试')
                    event(112, 'aging', 3, detail='第2轮测试正常')
                    event(113, 'history', 3, cycle=3, status='failed', detail='续跑失败：Ping 检测失败')
                    event(114, 'aging', 3, detail='第4轮执行中')
                    event(115, 'history', 4, cycle=4, status='failed', detail='DUT04-private')
                    event(115, 'history', 3, cycle=2, status='error', detail='DUT04 password private')
                elif job == 'other-device' and other_cycle > 1:
                    event(201, 'history', other_channel, cycle=other_cycle, status='failed', detail='ifconfig 5次验证失败')
                else:
                    event(201, 'aging', channels[0], detail='第1轮完成')
                folder=run/'Auto_power_on_off_tool'/'test_results'/f'device_{channels[0]}'
                folder.mkdir(parents=True)
                (folder/f'device_{channels[0]}_command_results_sample.log').write_text(
                    f'通道 {channels[0]} ping 通\n无关设备内容\n', encoding='utf-8')
        return project, route.root, execution

    def answer(self, root, text, decision):
        self.ask(root, text, decision)
        return self.adapter._workspace_chat._recent_messages(root)[-1]['text']

    def test_project_correction_keeps_round_query_on_read_only_route(self):
        self.model()
        _, sid, _ = self.sample()
        query = {'target': 'DUT03', 'cycle': 2}
        chat = self.adapter._workspace_chat
        replies = [self.action('project_request', fields={'rounds': query, 'operation': 'query'}),
                   self.action('project_request', fields={'rounds': dict(reversed(query.items()))})]
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=replies) as model, \
             patch.object(chat, '_business', wraps=chat._business) as business:
            self.command('workspace_chat_send', sid, '查这个项目 DUT03 第2轮的记录')
            self.wait_reply()
            business.assert_called_once()
            self.assertEqual(business.call_args.args[2], 'power_rounds')
            self.assertEqual(business.call_args.kwargs['fields'], query)
            self.assertEqual(model.call_count, 2)
        self.assertIn('第2轮', chat._recent_messages(sid)[-1]['text'])

    def test_correct_compare_confirm_and_reopen(self):
        self.model()
        project, sid, execution = self.sample()
        chat = self.adapter._workspace_chat
        with patch.object(execution, 'prepare', side_effect=AssertionError('unexpected control')), \
             patch.object(execution.capabilities.jobs, 'start', side_effect=AssertionError('unexpected dispatch')):
            self.answer(sid, 'DUT03 为什么离线？', ModelReply('链路故障可能导致离线。', [], []))
            answer = self.answer(sid, '我指刚才开关机测试中的那一次', self.action('project_request', fields=dict(rounds={})))
            self.assertIn('第4轮 执行中', answer)
            self.assertNotIn('DUT04', answer)
            previous = self.answer(sid, '此前的三次结果如何？', self.action('power_rounds', fields=dict(previous_rounds=True, count=3)))
            for marker in ('第1轮 成功', '第2轮 成功 · 有重试', '第3轮 失败'):
                self.assertIn(marker, previous)
            self.assertIn('事件 #', previous)
            filtered = self.answer(sid, '只对照登录检测', self.action('power_rounds', fields=dict(check='login')))
            self.assertIn('第2轮 成功 · 有重试', filtered)
            self.assertNotIn('第4轮', filtered)
            self.assertNotIn('过程异常（Ping）', filtered)
            draft = self.answer(sid, '把这次排查的做法保存下来', self.action('round_method', fields=dict(operation='draft')))
            self.assertIn('草稿', draft)
            store = chat.skills.stores(project)[0][1]
            self.assertEqual(history(store, METHOD), [])
            self.command('workspace_chat_send', sid, '确认入库')
            self.assertEqual(len(history(store, METHOD)), 1)
            fresh = self.command('workspace_chat_new', project, 'native').root
            answer = self.answer(fresh, '帮我按已存方法看看 DUT07 测试情况', self.action('use_skill', skill=METHOD))
            self.assertIn('DUT07', answer)
            self.assertIn('第1轮 成功', answer)
            self.assertIn('未配置调试串口', answer)
            self.assertIn('最近一次归档', answer)
            self.assertNotIn('DUT03', answer)
            self.command('workspace_chat_select', sid)
            self.command('workspace_chat_send', sid, '确认入库')
            self.assertEqual(len(history(store, METHOD)), 1)
            self.command('workspace_chat_send', sid, '技能列表')
            self.assertIn('循环开关机轮次排查', chat._recent_messages(sid)[-1]['text'])
            self.answer(sid, '以后优先看异常', self.action('round_method', fields=dict(operation='revise', first='过程异常')))
            self.command('workspace_chat_send', sid, '取消草稿')
            self.assertEqual(len(history(store, METHOD)), 1)
            self.command('workspace_chat_send', sid, '停用技能 循环开关机轮次排查')
            self.command('workspace_chat_send', sid, '确认入库')
            self.assertFalse(history(store, METHOD)[-1]['enabled'])
            self.command('workspace_chat_send', sid, '恢复上一版技能 循环开关机轮次排查')
            self.command('workspace_chat_send', sid, '确认入库')
            self.assertTrue(history(store, METHOD)[-1]['enabled'])
            other = self.power_project('另一个项目', 'unrelated')
            from src.services.workspace_power_rounds import active_method
            self.assertIsNone(active_method(chat.skills, other))
            self.assertEqual(active_method(chat.skills, project)['version'], 3)
            self.answer(sid, '再存一份本机通用方法', self.action('round_method', fields=dict(operation='draft', shared=True)))
            self.command('workspace_chat_send', sid, '确认入库')
            shared = active_method(chat.skills, other)
            self.assertEqual(shared['scope'], '本机通用')
            self.assertIn('power.rounds.read', shared['requires'])
            self.assertGreater(shared['basis']['reference_count'], 0)
            self.assertTrue(shared['basis']['proof'])
            self.answer(sid, '恢复本项目第二版的停用状态', self.action('round_method', fields=dict(operation='restore', version=2)))
            self.command('workspace_chat_send', sid, '确认入库')
            self.assertFalse(history(store, METHOD)[-1]['enabled'])
            for private in ('DUT03', 'gui-original', '192.0.2.', 'COM3', 'password'):
                self.assertNotIn(private, repr(shared))
            registry = execution.capabilities.registry
            with patch.dict(registry._specs):
                del registry._specs['power.rounds.read']
                missing = self.answer(sid, '查 DUT03 的开关机证据', self.action('use_skill', skill=METHOD))
                self.assertIn('映射和读权限已核对', missing)
                self.assertIn('未提供轮次查询接口', missing)

    def test_archived_serial_needs_open_file_job_and_time(self):
        from src.services.power_round_evidence import aligned_serial
        self.model()
        _, _, execution = self.sample()
        context = execution.context
        at = 1796504514
        stamp = datetime.fromtimestamp(at).strftime('%Y-%m-%d_%H:%M:%S')
        path = context.root / 'logs/serial' / 'vlan103_COM3_20261206.log'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'{stamp} RX private raw bytes\n', encoding='utf-8')
        info = path.stat()
        binding = ('original', 'vlan103', 'COM3', SimpleNamespace(log_path=path), path, (info.st_dev, info.st_ino, 0))
        evidence = dict(job='original', rows=[dict(cycle=4, at=at)])
        match = aligned_serial(context, evidence, binding, lambda: None)
        self.assertIn(stamp, match)
        old_bytes = (*binding[:-1], (info.st_dev, info.st_ino, info.st_size))
        self.assertIsNone(aligned_serial(context, evidence, old_bytes, lambda: None))
        self.assertNotIn('private', match)
        for different in (dict(evidence, job='another'), dict(evidence, rows=[dict(cycle=4, at=at+60)])):
            self.assertIsNone(aligned_serial(context, different, binding, lambda: None))

    def test_qt_device_evidence_refresh_is_scoped_and_idempotent(self):
        from src.services.ai_evidence_context import AiEvidenceContext
        from src.services.qt_ai_chat import QtLocalConversation
        from unittest.mock import Mock
        context = AiEvidenceContext()
        store = self.adapter._service.models
        session = dict(id='typed-fixture', created=1, scope='device', run_id='diagnostic', target=dict(channel=3))
        store.create_chat(session)
        conversation = SimpleNamespace(store=store, context=context,
            collection_status=Mock(return_value=dict(enabled=True, fixed_device=True)),
            redactor=SimpleNamespace(object=lambda item: item))
        context.observe(dict(type='diagnostic_start', run_id='diagnostic'))
        for n in (3, 4):
            context.observe(dict(type='channel_started', channel=n, completed=2, message='private text'))
        for _ in range(2):
            QtLocalConversation.refresh_evidence(conversation, session['id'])
        rows = store.chat_evidence(session['id'])
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]['text']), dict(channel=3, completed=2))
        context.observe(dict(type='diagnostic_start', run_id='new'))
        self.assertFalse(context.round_snapshot('diagnostic', 3))
        context.observe(dict(type='channel_started', channel=3, completed=99))
        QtLocalConversation.refresh_evidence(conversation, session['id'])
        self.assertEqual(store.chat_evidence(session['id']), rows)


    def test_gui_and_chat_admissions_publish_the_same_round_evidence(self):
        from qt_execution_fakes import configure_project, mock_power_interfaces
        from src.services.pipeline_orchestrator import SubTaskResult
        from time import monotonic, sleep
        self.model()
        profile = dict(model='fixture', test_type='power_cycle', type_config=dict(target_cycles=100),
                       duts=[dict(channel=n, label=f'DUT{n:02d}', hardware_id=f'fixture-{n}') for n in (3, 4)])
        created = self.wait(self.adapter.submit('create_typed', self.root / 'two-starts', '同源挂测', profile), 'create_typed')
        self.assertFalse(created.error, created.error)
        project = created.project_id
        context = self.adapter._context(project)
        configure_project(self.adapter._service, context, (3, 4))
        self.adapter._publish()
        route = self.command('workspace_chat_new', project, 'native')
        self.command('workspace_chat_set_permission', route.root, route.workspace_view.permission_revision, 'full_access')
        worker_calls, worker_stops = [], []
        published, finish_worker = Event(), Event()
        def factory(config, emit):
            def run(tasks):
                worker_calls.append(tuple(tasks))
                for number in (3, 4):
                    config.app._set_power_test_channel_progress(number, 0, 4, '第1轮执行中')
                    config.app._record_power_test_channel_history(number, 1, 'retry', '登录重试')
                    config.app._set_power_test_channel_progress(number, 1, 4, '第1轮测试正常')
                worker_stops.append(config.stop_event)
                if len(worker_calls) == 1:
                    published.set()
                    if not finish_worker.wait(15):
                        raise RuntimeError('设备桩等待结束超时')
                return [SubTaskResult(next(iter(tasks)), True)]
            return SimpleNamespace(run=run)
        execution = self.adapter._execution(context)
        execution.instance_registry()
        with mock_power_interfaces(context), patch.object(execution.capabilities.devices, 'pipeline_factory', factory), \
                patch('serial.Serial', side_effect=AssertionError('physical hardware')):
            gui = self.command('prepare_execution', project, 'aging.start')
            self.command('confirm_execution', project, gui.token)
            try:
                self.assertTrue(published.wait(5))
                with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=TimeoutError('fixture-timeout')):
                    self.command('workspace_chat_send', route.root, 'DUT03 这轮发生了什么？')
                    self.wait_reply()
                chat = self.adapter._workspace_chat
                self.assertFalse(chat.pending)
                self.assertFalse(worker_stops[0].is_set())
                entered, release = Event(), Event()
                from src.services.qt_log_history import channel_event_page
                def held_page(*args, **kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError('读取桩等待结束超时')
                    return channel_event_page(*args, **kwargs)
                with patch('src.services.power_round_evidence.channel_event_page', held_page), patch(
                        'src.core.ai_client.DiagnosticModelClient.complete', return_value=self.action('power_rounds')):
                    self.command('workspace_chat_send', route.root, '查看 DUT03 本轮依据')
                    deadline = monotonic() + 4
                    try:
                        while not entered.is_set() and monotonic() < deadline:
                            self.command('workspace_chat_poll')
                            sleep(.01)
                        self.assertTrue(entered.is_set())
                        self.command('workspace_chat_stop', route.root, chat.pending[route.root].request_id)
                    finally:
                        release.set()
                    self.wait_reply()
                self.assertEqual(len(worker_calls), 1)
                self.assertFalse(worker_stops[0].is_set())
            finally:
                finish_worker.set()
            execution = self.adapter._execution(context)
            def idle():
                deadline = monotonic() + 8
                while monotonic() < deadline:
                    self.command('refresh')
                    current = next(p for p in self.adapter._workspace_chat.projects() if p.project_id == project)
                    if worker_calls and execution.idle and not (current.active_task_count or current.observed_active_task_count):
                        return
                    sleep(.025)
                self.fail('模拟挂测未收尾')
            idle()
            first = self.answer(route.root, 'DUT03 最近一批如何？', self.action('power_rounds'))
            self.assertIn('第1轮 成功 · 有重试', first)
            self.assertNotIn('DUT04', first)
            chat_result = self.answer(route.root, '请立即启动同源挂测的开关机挂测', self.action('power_preview'))
            idle()
            self.assertEqual(len(worker_calls), 2, chat_result)
            second = self.answer(route.root, 'DUT03 最新一批如何？', self.action('power_rounds', fields=dict(batch='latest')))
            self.assertIn('第1轮 成功 · 有重试', second)
            self.assertNotEqual(first, second)
            self.assertEqual(len(worker_calls), 2)

    def test_chat_grant_limits_a_gui_batch_to_one_channel(self):
        profile = self.model()
        project, sid, execution = self.sample()
        self.command('ai_model_select', project, profile.id)
        owner = self.adapter._project_chat(execution.context)
        settings = owner.access.view(chat_scope=True)
        self.command('ai_chat_monitor_apply', project, settings['token'], (3,), (), 60, (), (), False, 'ask')
        with patch.object(owner.access, 'probe', side_effect=AssertionError('unexpected probe')), \
                patch.object(execution.manager, 'acquire_control', side_effect=AssertionError('unexpected serial')), \
                patch.object(execution.capabilities.jobs, 'start', side_effect=AssertionError('unexpected job')):
            actual = self.answer(sid, '查 DUT03 最近挂测', self.action('power_rounds'))
            self.assertIn('第4轮 执行中', actual)
            self.assertNotIn('DUT04', actual)
            denied = self.answer(sid, '改看 DUT04 那一轮', self.action('power_rounds'))
            self.assertIn('超出', denied)
            self.assertNotIn('private', denied)
            self.assertFalse(self.adapter._workspace_chat._row(sid).get('round_evidence'))

    def test_prefilled_dut06_distinguishes_chat_grant_failures(self):
        from dataclasses import replace
        profile = self.model()
        project, sid, execution = self.sample(other_channel=6, other_cycle=187)
        self.command('ai_model_select', project, profile.id)
        owner = self.adapter._project_chat(execution.context)
        access = owner.access
        settings = access.view(chat_scope=True)
        self.command('ai_chat_monitor_apply', project, settings['token'], (6,), (), 60, (), (), False, 'ask')
        chat = self.adapter._workspace_chat
        current = next(p for p in chat.projects() if p.project_id == project)
        run_id = execution.capabilities.jobs.project_status.records['other-device']['run_id']
        snapshot = replace(current, history_job='other-device', run_id=run_id)
        projects = patch.object(chat, 'projects', return_value=(snapshot,))
        projects.start()
        self.addCleanup(projects.stop)
        question = ('请只读分析当前项目的 DUT06 · 2026-12-23 19:19:04 · 第187轮执行中 · '
                    f'第187轮 · 执行指令：ifconfig 5次验证失败。任务或批次 {run_id}。')
        decision = self.action('power_rounds', fields=dict(target='DUT06', cycle=187))
        with patch.object(access, 'probe', side_effect=AssertionError('unexpected probe')), \
             patch.object(execution.capabilities.jobs, 'start', side_effect=AssertionError('unexpected job')):
            actual = self.answer(sid, question, decision)
            self.assertIn('第187轮 未知 · 过程异常', actual)
            self.assertIn('事件 #', actual)
            self.assertEqual(self.adapter._workspace_chat._row(sid)['round_evidence']['channel'], 6)
            for change, reason in (
                (patch.object(access, 'targets', ()), 'DUT06 超出当前诊断授权范围'),
                (patch.object(access, 'run_id', 'previous-run'), '批次已变化'),
                (patch.object(access, 'profile', replace(profile, model='other-fixture')), '模型与诊断授权不匹配'),
                (patch.object(access, 'targets', (replace(access.targets[0], port='COM99'),)), 'DUT06 映射已变化'),
                (patch.object(owner.conversation, 'target_current', return_value=False), '目标不可用：DUT06'),
            ):
                with self.subTest(reason=reason), change, patch.object(execution.capabilities, 'execute') as read:
                    denied = self.answer(sid, question, decision)
                    self.assertIn(reason, denied)
                    self.assertNotIn('事件 #', denied)
                    read.assert_not_called()

    def test_workbench_context_pins_job_despite_old_selection_and_missing_model_fields(self):
        from dataclasses import replace
        from src.models.qt_ai_chat import PowerAnalysisRequest
        from src.services.workspace_power_rounds import mentioned
        self.model()
        project, sid, execution = self.sample(other_channel=6, other_cycle=187)
        chat = self.adapter._workspace_chat
        owner = self.adapter._project_chat(execution.context)
        child = chat._row(sid)['links'][project]
        selection = owner.conversation.router.chat_targets.validate((3,), owner.handoff.configured_targets())
        owner.store.update_chat(child, dut_selection=selection)
        jobs = execution.capabilities.jobs
        with jobs.lock, jobs.db:
            jobs.db.execute('UPDATE jobs SET payload=? WHERE id=?',
                (json.dumps(dict(arguments=dict(channel_ids=[3, 4, 6]))), 'gui-original'))
            jobs.db.execute('INSERT INTO job_events(job_id,created,stage,message) VALUES(?,?,?,?)',
                ('gui-original', 1796504700, 'history', json.dumps(dict(channel=6, cycle=187, status='failed', detail='Ping 检测失败'))))
            expected = jobs.db.execute('SELECT id FROM job_events WHERE job_id=?', ('other-device',)).fetchone()[0]
        self.answer(sid, '查 DUT06 第187轮', self.action('power_rounds', fields=dict(batch='gui-original', cycle=187)))
        self.assertEqual(chat._row(sid)['round_evidence']['job'], 'gui-original')
        original = next(p for p in chat.projects() if p.project_id == project)
        target = replace(original, history_job='other-device', run_id='other-device')
        text = '请只读分析当前项目的 DUT06 · 第 187 轮 · 日志提到 DUT03。任务或批次 other-device。'
        request = PowerAnalysisRequest(project, target.saved_revision, target.run_id, target.history_job, 6, 187, text)
        self.assertEqual(mentioned('查询 DUT06 · batch03'), [6])
        with patch.object(chat, 'projects', return_value=(target,)), patch.object(execution.capabilities.jobs, 'start') as start:
            for decision in (self.action('project_request'), self.action('power_rounds', fields={})):
                with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=decision):
                    self.command('workspace_chat_send', sid, text, None, '', None, request)
                    self.wait_reply()
                receipt = chat._row(sid)['round_evidence']
                self.assertEqual((receipt['job'], receipt['channel'], receipt['anchor']), ('other-device', 6, 187))
                self.assertEqual(receipt['refs'], [expected])
                activity, _, _ = chat._request_details(sid, chat._recent_messages(sid))
                self.assertIn('DUT06 · 批次 ' + receipt['batch'] + ' · 第187轮 · 任务事件', activity.detail)
                self.assertEqual(owner.store.chat(child)['dut_selection'], selection)
            with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=self.action('power_rounds', fields=dict(cycle=188))):
                self.command('workspace_chat_send', sid, text, None, '', None, request)
                self.wait_reply()
            self.assertIn('与原异常不一致', chat._recent_messages(sid)[-1]['text'])
            self.assertIsNone(chat._row(sid)['round_evidence'])
            self.command('workspace_chat_send', sid, text, None, '', None, replace(request, run_id='changed'), error=True)
            start.assert_not_called()

    def test_permission_change_or_stop_discards_a_late_archive_page(self):
        from src.services.qt_log_history import channel_event_page
        from time import monotonic, sleep
        self.model()
        project, sid, execution = self.sample()
        chat = self.adapter._workspace_chat
        for mode in ('permission', 'stop'):
            reading, release = Event(), Event()
            def page(*args, **kwargs):
                reading.set()
                if not release.wait(5):
                    raise RuntimeError('fixture reader timeout')
                return channel_event_page(*args, **kwargs)
            with patch('src.services.power_round_evidence.channel_event_page', page), \
                    patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=self.action('power_rounds')), \
                    patch.object(execution.capabilities.jobs, 'start', side_effect=AssertionError('device control')):
                self.command('workspace_chat_send', sid, '查询 DUT03 这轮记录')
                deadline = monotonic() + 4
                while not reading.is_set() and monotonic() < deadline:
                    self.command('workspace_chat_poll')
                    sleep(.01)
                try:
                    self.assertTrue(reading.is_set())
                    if mode == 'permission':
                        self.command('workspace_chat_set_permission', sid, chat.permission(sid)[1], 'ask')
                    else:
                        self.command('workspace_chat_stop', sid, chat.pending[sid].request_id)
                finally:
                    release.set()
                self.wait_reply()
                self.assertFalse(chat._row(sid).get('round_evidence'))
                self.assertNotIn('第4轮 执行中', chat._recent_messages(sid)[-1]['text'])

    def test_channel_filter_batch_ownership_paging_and_cancel(self):
        self.model()
        project, sid, execution = self.sample()
        jobs = execution.capabilities.jobs
        context = execution.context
        auth = CapabilityAuthority('viewer', sid, 'read', (3,))
        prompt = self.answer(sid, '查看最近那轮的重试记录', self.action('power_rounds'))
        self.assertIn('哪一台 DUT', prompt)
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=AssertionError('重复识别已补齐的通道')):
            self.command('workspace_chat_send', sid, '03')
            self.wait_reply()
        self.assertIn('第4轮 执行中', self.adapter._workspace_chat._recent_messages(sid)[-1]['text'])
        fresh = self.command('workspace_chat_new', project, 'native').root
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=TimeoutError('fixture')):
            self.command('workspace_chat_send', fresh, 'DUT03 离线的原因呢？')
            self.wait_reply()
        recovered = self.answer(fresh, '我问刚刚那次开关机', self.action('power_rounds'))
        self.assertIn('DUT03', recovered)
        self.assertIn('第4轮 执行中', recovered)
        args = dict(channel_ids=[3], batch='gui-original', count=4)
        archive = read_rounds(context, jobs.project_status, args, auth)
        self.assertEqual([r['cycle'] for r in archive['rows']], [4, 3, 2, 1])
        self.assertNotIn('DUT04', json.dumps(archive, ensure_ascii=False))
        self.assertEqual(archive['rows'][2]['result'], '成功')
        from src.services.power_round_evidence import RoundReadAuthority
        diagnostic = RoundReadAuthority(**vars(auth), diagnostic_batch=('ai-run', 'gui-original'))
        for selector in ('diagnostic:ai-run', 'job:gui-original', 'run:' + archive['batch']):
            result = read_rounds(context, jobs.project_status, dict(args, batch=selector), diagnostic)
            self.assertEqual(result['job'], 'gui-original')
        with self.assertRaisesRegex(ValueError, '诊断批次'):
            read_rounds(context, jobs.project_status, dict(args, batch='diagnostic:gui-original'), diagnostic)
        self.assertTrue(archive['log_refs'])
        from src.services.power_round_evidence import project_log_summary
        summary = project_log_summary(context, jobs.project_status, jobs, 3, auth)
        self.assertEqual(summary['batch'], archive['batch'])
        self.assertEqual(summary['observations'], archive['log_refs'])
        self.assertNotIn('DUT04', repr(summary))
        from src.services.power_run_overview import PowerRunOverview
        overview = PowerRunOverview().snapshot(context, jobs.project_status.records['gui-original'], None)
        gui_row = next(row for row in overview['rows'] if row['channel'] == 3)
        self.assertEqual(gui_row['cycle'], archive['rows'][0]['cycle'])
        self.assertEqual(gui_row['success'], sum(row['result'] == '成功' for row in archive['rows']))
        self.assertEqual(gui_row['failure'], sum(row['result'] == '失败' for row in archive['rows']))
        self.assertEqual(gui_row['retries'], 65)
        page = read_channel_history(context, 'gui-original', 3, None)
        self.assertIsNotNone(page.next_cursor)
        self.assertEqual(read_rounds(context, jobs.project_status, dict(args, batch='previous'), auth)['job'], 'earlier')
        with self.assertRaisesRegex(ValueError, '超出'):
            read_rounds(context, jobs.project_status, dict(args, channel_ids=[4]), auth)
        with self.assertRaisesRegex(ValueError, '未参测'):
            read_rounds(context, jobs.project_status, dict(args, batch='other-device'), auth)
        stop = Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            read_rounds(context, jobs.project_status, args, auth, stop=stop)
        with self.assertRaises(InterruptedError):
            project_log_summary(context, jobs.project_status, jobs, 3, RoundReadAuthority(**vars(auth), read_stop=stop))
        self.assertEqual(read_rounds(context, jobs.project_status, dict(args, cycle=9), auth)['rows'][0]['result'], '未知')
        records = jobs.project_status.records
        with patch.dict(records['earlier'], created_at=records['gui-original']['created_at']):
            with self.assertRaisesRegex(ValueError, '记录时间相同'):
                read_rounds(context, jobs.project_status, dict(args, batch='latest'), auth)
            self.assertEqual(read_rounds(context, jobs.project_status, dict(args, batch='current'), auth)['job'], 'gui-original')
        self.assertTrue(all(r['duration_seconds'] is None for r in archive['rows']))
        with jobs.lock, jobs.db:
            for at, detail in ((100, '第2轮执行中'), (112, '第2轮完成')):
                jobs.db.execute('INSERT INTO job_events(job_id,created,stage,message) VALUES(?,?,?,?)',
                                ('earlier', at, 'aging', json.dumps(dict(channel=3, detail=detail))))
        timed = read_rounds(context, jobs.project_status, dict(args, batch='earlier', cycle=2), auth)['rows'][0]
        self.assertEqual(timed['duration_seconds'], 12)
        self.assertEqual(len(timed['events']), 2)
