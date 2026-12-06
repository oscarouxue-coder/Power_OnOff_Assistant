"""Replay the local native skill workflows with real temporary stores and synthetic observations."""
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_qt_workspace_chat as workspace_fixture
from test_qt_channel_evidence import EvidenceFixture
from src.models.qt_ai_chat import WorkspaceChatRoute
from src.services.native_skill_catalog import history, save_revision
from src.services.qt_channel_evidence import EvidenceTarget
from src.services.service_aging_history import ServiceAgingHistory


class NativeSkillReplayTests(unittest.TestCase):
    setUp = workspace_fixture.WorkspaceChatTests.setUp
    close = workspace_fixture.WorkspaceChatTests.close
    wait = workspace_fixture.WorkspaceChatTests.wait
    command = workspace_fixture.WorkspaceChatTests.command
    model = workspace_fixture.WorkspaceChatTests.model
    wait_reply = workspace_fixture.WorkspaceChatTests.wait_reply
    project = workspace_fixture.WorkspaceChatTests.project
    power_project = workspace_fixture.WorkspaceChatTests.power_project
    action = staticmethod(workspace_fixture.WorkspaceChatTests.action)
    ask = workspace_fixture.WorkspaceChatTests.ask

    @staticmethod
    def last(view):
        if isinstance(view, WorkspaceChatRoute):
            view = view.workspace_view
        return view.messages[-1].text

    def test_teaching_from_project_chat_confirm_reopen_other_project_undo(self):
        self.model()
        a = self.power_project('甲台架', 'a')
        b = self.power_project('乙台架', 'b')
        route = self.command('workspace_chat_new', a, 'native')
        chat = self.adapter._workspace_chat
        teach = '以后我问「晨会小结」，先报掉线次数，没采到数据的单列，追问再展开日志。'
        preview = self.command('workspace_chat_project_send', a, route.project_view.selected, teach, None)
        self.assertIn('示例（模拟数据）', self.last(preview))
        self.assertEqual(chat.skills.recognize(chat._row(route.root), '晨会小结'), '')
        self.assertIn('已保存本项目', self.last(self.command('workspace_chat_send', route.root, '确认保存技能')))
        second = self.command('workspace_chat_new', a, 'native')
        learned = chat.skills.skills(a)[0]
        self.assertTrue(learned.concise)
        self.assertEqual(chat.skills.recognize(chat._row(second.root), '晨会小结'), 'night-review')
        self.assertIn('教法回放 · 通过', self.last(self.command('workspace_chat_send', second.root, '回放技能 夜间掉线复盘')))
        self.assertNotIn('晨会小结', chat.skills.skills(b)[0].examples)
        for cmd, scope in [('停用技能 夜间掉线复盘', '内置'), ('恢复上一版技能 夜间掉线复盘', '本项目')]:
            self.command('workspace_chat_send', second.root, cmd)
            self.command('workspace_chat_send', second.root, '确认保存技能')
            self.assertEqual(chat.skills.skills(a)[0].scope, scope)
        self.command('workspace_chat_send', second.root, '以后我问「早上简报」，先看掉线次数，本机通用')
        self.command('workspace_chat_send', second.root, '确认保存技能')
        self.assertEqual(chat.skills.skills(b)[0].scope, '本机通用')
        self.assertNotIn('晨会小结', chat.skills.skills(b)[0].examples)
        self.assertEqual(chat.skills.skills(a)[0].scope, '本项目')

    def test_conflicting_revision_and_project_switch_cannot_apply_draft(self):
        self.model()
        a, b = self.project('甲台架', 'a'), self.project('乙台架', 'b')
        sid = self.command('workspace_chat_new', a, 'native').root
        self.command('workspace_chat_send', sid, '以后我问「查看晨报」，先报掉线次数')
        manager = self.adapter._workspace_chat
        draft = manager._row(sid)['skill_draft']
        project_store = self.adapter._models().store(self.adapter._context(a))
        save_revision(project_store, draft['name'], 0, draft['data'])
        self.command('workspace_chat_send', sid, '确认保存技能', error=True)
        self.assertEqual(len(history(project_store, 'night-review')), 1)
        self.command('workspace_chat_link', sid, '切换项目 乙台架')
        self.assertIn('项目已切换', self.last(self.command('workspace_chat_send', sid, '确认保存技能')))
        self.assertEqual(manager.skills.skills(b)[0].scope, '内置')

    def test_missing_trigger_question_cancel_and_scope(self):
        self.model()
        project = self.project('技能台架', 'skill')
        route = self.command('workspace_chat_new', project, 'native')
        root = route.root
        chat = self.adapter._workspace_chat
        local = self.adapter._models().store(self.adapter._context(project))

        def send(question):
            return self.last(self.command('workspace_chat_project_send', project, route.project_view.selected, question, None))

        self.assertIn('哪句问法', send('以后都先报掉线次数，再列观测不足'))
        self.assertIn('还缺少触发问法', send('确认保存技能'))
        preview = send('问法是「交接清单」')
        self.assertIn('触发问法：交接清单', preview)
        draft = chat._row(root)['skill_draft']
        self.assertEqual(draft['data']['sections'][:2], ['掉线次数', '观测不足'])
        self.assertIn('当前项目', send('我能教你吗？'))
        self.assertEqual(chat._row(root)['skill_draft'], draft)
        self.assertIn('已取消', send('取消技能草稿'))
        self.assertFalse(history(local, 'night-review'))
        self.assertIsNone(chat._row(root).get('skill_trigger_request'))
        self.assertIn('触发问法：夜班交接', send('以后夜班交接都先报掉线次数'))
        self.assertIn('已保存本项目', send('确认保存技能'))
        self.assertEqual(len(history(local, 'night-review')), 1)

        unbound = self.command('workspace_chat_new', '', 'native').selected
        self.command('workspace_chat_send', unbound, '以后都先列逐台版本')
        preview = self.last(self.command('workspace_chat_send', unbound, '问法是「升级交班」，本机通用'))
        self.assertIn('本机通用', preview)
        self.assertIn('触发问法：升级交班', preview)
        self.assertFalse(history(chat.store, 'upgrade-check'))
        self.command('workspace_chat_send', unbound, '确认保存技能')
        self.assertIn('升级交班', chat.skills.skills(project)[2].examples)

    def test_heldout_readiness_and_wrong_start_proposal_never_launch(self):
        self.model()
        key = self.power_project('台架甲', 'rack')
        root = self.command('workspace_chat_new', key, 'native').root
        execution = self.adapter._execution(self.adapter._context(key))
        original = execution.pending
        with patch.object(execution, 'power_configuration_status', return_value='需保存供电映射') as read, \
             patch.object(execution, 'prepare') as start:
            for question, model in [('今晚能不能开跑？', self.action('power_preview')),
                                    ('先帮忙过一下开跑所需的条件', self.action('use_skill', skill='run-readiness'))]:
                text = self.last(self.ask(root, question, model))
                self.assertIn('需保存供电映射', text)
                self.assertIn('当前任务', text)
            self.assertEqual(read.call_count, 2)
            start.assert_not_called()
            self.assertIs(execution.pending, original)
            unknown = self.last(self.ask(root, '《台架甲备份》今晚能不能开跑？', self.action('power_preview')))
            self.assertIn('尚未打开', unknown)
            self.assertEqual(read.call_count, 2)
        self.ask(root, '从头准备挂测', self.action('setup'))
        manager = self.adapter._workspace_chat
        setup = manager._setup_view(manager._row(root))
        self.assertTrue(setup)
        stage = setup['stage']
        prompt = self.last(self.ask(root, '今晚能不能开跑？', self.action('power_preview')))
        self.assertEqual(prompt, setup['prompt'])
        held = self.last(self.ask(root, '昨晚挂测稳不稳？', self.action('power_preview')))
        self.assertIn('完成或暂停当前准备步骤', held)
        self.assertEqual(manager._setup_view(manager._row(root))['stage'], stage)

    def aging(self):
        self.model()
        created = self.wait(self.adapter.submit('create_typed', self.root / 'rack', '持续台架', {
            'test_type': 'service_aging', 'duts': [], 'type_config': {
                'collectors': ['dut_presence'], 'feed_collectors': ['dut_presence']}}), 'create_typed')
        self.assertFalse(created.error, created.error)
        key = created.project_id
        context = self.adapter._context(key)
        f = SimpleNamespace(dut=str(uuid4()), other=str(uuid4()), context=context)
        f.target = EvidenceTarget(key, uuid4().hex, uuid4().hex, context.identity.revision, f.dut, 3)
        yesterday = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=6)
        start = yesterday.timestamp()
        f.history = ServiceAgingHistory(context, lambda: start - 120)
        record = EvidenceFixture.seed_run(f, f.target)
        ledger = self.adapter._service.status
        with ledger.lock:
            ledger.records[f.target.job_id] = dict(record, state='running')
        self.addCleanup(ledger.records.pop, f.target.job_id, None)
        for offset, state in ((0, 'healthy'), (20, 'abnormal'), (28, 'abnormal'), (40, 'healthy'),
                              (50, 'abnormal'), (58, 'healthy')):
            EvidenceFixture.row(f, 'dut_presence', state, '模拟心跳', at=start + offset)
        root = self.command('workspace_chat_new', key, 'native').root
        return key, root, f

    def test_confirmed_alias_runs_real_night_reader_cites_only_verified_events(self):
        project, root, f = self.aging()
        owner = self.adapter._project_chat(f.context)
        self.command('workspace_chat_send', root, '以后我问「值班交接」，先报掉线次数，没采到数据的单列，追问再展开日志')
        self.command('workspace_chat_send', root, '确认保存技能')
        root = self.command('workspace_chat_new', project, 'native').root
        with patch.object(owner, 'incident_peer_channels', return_value=(3, 4)):
            notice = self.last(self.ask(root, '值班交接', self.action('project_request')))
            self.assertIn('已核实 2 次掉线', notice)
            self.assertIn('DUT04 · 时段覆盖不足', notice)
            self.assertIn(f.target.run_id, notice)
            self.assertNotIn('共同原因', notice)
            import re
            ref = re.search(r'可回查观测 #(\d+)', notice)[1]
            original = self.last(self.ask(root, '查看观测 #' + ref, self.action('project_request')))
            self.assertIn('模拟心跳', original)
            details = self.last(self.ask(root, '展开复盘明细', self.action('project_request')))
            self.assertIn('共同原因', details)
            compare = self.last(self.ask(root, 'DUT03 昨晚掉线三次，是不是只有它掉了？', self.action('project_request')))
            self.assertIn('已核实 2 次掉线', compare)
            self.assertIn('DUT04', compare)
        with patch.object(owner, 'incident_peer_channels', return_value=(4,)):
            self.ask(root, '昨晚 DUT03 掉了几次线？', self.action('use_skill', skill='night-review'))
            last = self.adapter._workspace_chat.store.chat_items(root)[-1]
            self.assertIn('授权范围', last['text'])
        self.assertEqual(self.adapter._service.status.records[f.target.job_id]['state'], 'running')

    def test_night_presentation_followup_preserves_evidence_and_saved_order(self):
        project, root, f = self.aging()
        chat = self.adapter._workspace_chat
        local = self.adapter._models().store(f.context)
        owner = self.adapter._project_chat(f.context)
        self.command('workspace_chat_send', root, '以后我问「夜班回顾」，先列观测不足，再报掉线次数')
        self.command('workspace_chat_send', root, '确认保存技能')
        revisions = history(local, 'night-review')
        with patch.object(owner, 'incident_peer_channels', return_value=(3, 4)):
            first = self.last(self.ask(root, '夜班回顾', self.action('project_request')))
            self.assertLess(first.index('观测不足'), first.index('核实结果'))
            original = chat._row(root)['qt_incident_review']
            second = self.last(self.ask(root, '这次先报掉线次数', self.action('power_preview')))
            self.assertLess(second.index('核实结果'), second.index('观测不足'))
            replay = chat._row(root)['qt_incident_review']
            for key in ('binding', 'range', 'observations'):
                self.assertEqual(replay[key], original[key])
            self.assertEqual(history(local, 'night-review'), revisions)
            fresh = self.command('workspace_chat_new', project, 'native').root
            again = self.last(self.ask(fresh, '夜班回顾', self.action('project_request')))
            self.assertLess(again.index('观测不足'), again.index('核实结果'))

    def test_saved_peer_preference_cites_overlap_and_current_turn_can_narrow(self):
        _, root, f = self.aging()
        start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=6)
        ref = EvidenceFixture.row(f, 'dut_presence', 'abnormal', '同批离线采样',
                                  at=start.timestamp() + 25, dut=f.other)
        self.command('workspace_chat_send', root, '以后我问「夜班回顾」，先做同批对照，再报掉线次数')
        self.command('workspace_chat_send', root, '确认保存技能')
        owner = self.adapter._project_chat(f.context)
        with patch.object(owner, 'incident_peer_channels', return_value=(3, 4)):
            result = self.last(self.ask(root, '当前项目 DUT03 昨晚掉线几次', self.action('project_request')))
            self.assertIn('有同期离线观测', result)
            self.assertIn(f'#{ref}', result)
            detail = self.last(self.ask(root, f'查看观测 #{ref}', self.action('project_request')))
            self.assertIn('同批离线采样', detail)
            one = self.last(self.ask(root, 'DUT03 昨晚掉线几次，这次只看这台', self.action('project_request')))
            self.assertIn('已核实 2 次掉线', one)
            self.assertNotIn('DUT04', one)

    def test_cancel_slow_skill_read_keeps_original_run(self):
        _, root, f = self.aging()
        owner = self.adapter._project_chat(f.context)
        entered, release = Event(), Event()
        def wait_for_cancel(context, record, targets, stop, *args):
            entered.set()
            if not stop.wait(4):
                raise AssertionError('未收到本次读取的停止信号')
            release.set()
            raise InterruptedError()
        with patch.object(owner, 'incident_peer_channels', return_value=(3,)), \
             patch('src.services.native_skill_evidence.run_review', side_effect=wait_for_cancel), \
             patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=self.action('use_skill', skill='night-review')):
            self.command('workspace_chat_send', root, '昨晚挂测稳不稳？')
            for _ in range(32):
                self.command('workspace_chat_poll')
                if entered.wait(.03):
                    break
            self.assertTrue(entered.is_set())
            self.command('workspace_chat_stop', root, self.adapter._workspace_chat.pending[root].request_id)
            self.assertTrue(release.wait(2))
            self.wait_reply()
        self.assertEqual(self.adapter._workspace_chat.store.chat_items(root)[-1]['operation_state'], 'cancelled')
        self.assertEqual(self.adapter._service.status.records[f.target.job_id]['state'], 'running')

    def test_version_clarification_is_bound_to_original_and_partial_evidence(self):
        self.model()
        key = self.project('升级台架', 'upgrade')
        root = self.command('workspace_chat_new', key, 'native').root
        original = dict(job_id='a'*32, capability_id='firmware.upgrade', state='unknown', created=1, updated=2,
                        request=dict(arguments=dict(channel_ids=[1, 2, 3])))
        def read(n, actual, order):
            return (dict(job_id=str(order)*32, capability_id='device.version', state='succeeded',
                         created=order, request=dict(arguments=dict(channel_ids=[n])),
                         result=dict(items=[dict(channel=f'vlan_{n:02d}', status='succeeded', software_version=actual)])),
                    {str(n): str(n)})
        rows = [(original, {'1':'1', '2':'2', '3':'3'}), read(1,'V2',3), read(2,'V1',4),
                (read(3,'V2',5)[0], {'3':'另一映射'})]
        with patch('src.services.workspace_skills.upgrade_receipts', return_value=rows):
            first = self.last(self.ask(root, '刚才升级的三台到目标版本了吗？', self.action('use_skill', skill='upgrade-check')))
            self.assertIn('补充预期', first)
            later = dict(original, job_id='b'*32, created=9, updated=10)
            rows.append((later, {}))
            second = self.last(self.ask(root, '目标版本 V2', self.action('project_request')))
            for item in (original['job_id'], 'DUT01 · 一致', 'DUT02 · 不一致', 'DUT03 · 待核实'):
                self.assertIn(item, second)
            self.assertNotIn(later['job_id'], second)
        self.assertEqual(original['state'], 'unknown')

    def test_fake_upgrade_and_readback_use_real_job_ownership_and_original_target(self):
        from src.models.capabilities import CapabilityAuthority, fingerprint
        self.model()
        key = self.project('回执台架', 'receipts')
        route = self.command('workspace_chat_new', key, 'native')
        sid = route.project_view.selected
        execution = self.adapter._execution(self.adapter._context(key))
        execution.instance_registry()
        jobs = execution.capabilities.jobs
        def record(capability, reply, session=sid):
            auth = CapabilityAuthority(fingerprint(('local', route.root, key)), session, uuid4().hex, (1,),
                approved=True, target_endpoints=((1, '192.0.2.10', '192.0.2.1', 23),))
            receipt = jobs.start(capability, {'channel_ids':[1]}, auth, (), lambda _: reply)
            with jobs.lock:
                thread = jobs.threads.get(receipt['job_id'])
            if thread:
                thread.join(4)
                self.assertFalse(thread.is_alive())
            return receipt['job_id']
        original = record('firmware.upgrade', {'ok':True})
        data = dict(ok=True, items=[dict(channel='channel_01', status='succeeded', software_version='V2')])
        verified = record('device.version', data)
        foreign = record('device.version', data, uuid4().hex)
        with patch.object(jobs, 'start', side_effect=AssertionError('技能重复派发了任务')):
            for _ in range(2):
                note = self.last(self.ask(route.root, '升级后的版本对上了吗，目标版本 V2', self.action('use_skill', skill='upgrade-check')))
                for expected in (original, verified, 'DUT01 · 一致'):
                    self.assertIn(expected, note)
                self.assertNotIn(foreign, note)

    def test_readiness_uses_saved_service_aging_plan_without_start_and_disambiguates_projects(self):
        self.model()
        self.power_project('重名台架', 'first')
        created = self.wait(self.adapter.submit('create_typed', self.root / 'second', '重名台架', {
            'test_type':'service_aging', 'duts':[], 'type_config':{'collectors':['voice']}}), 'create_typed')
        self.assertFalse(created.error, created.error)
        sid = self.command('workspace_chat_new', '', 'native').selected
        prompt = self.last(self.ask(sid, '重名台架今晚能不能开跑', self.action('use_skill', skill='run-readiness')))
        self.assertIn('回复名称或序号', prompt)
        pending = self.adapter._workspace_chat._row(sid)['pending_business']
        choice = pending['choices'].index(created.project_id) + 1
        monitor = self.adapter._execution(self.adapter._context(created.project_id)).aging_monitor()
        with patch.object(monitor.service, 'prepare', return_value=dict(channel_ids=[2], duts=[dict(channel=2)],
                target_hours=8, collectors=['voice'])) as plan, \
             patch.object(monitor, '_start') as start:
            note = self.last(self.ask(sid, str(choice), self.action('select_candidate', choice=choice)))
        self.assertIn('8 小时', note)
        self.assertIn('DUT02', note)
        plan.assert_called_once_with(require_legacy_identity=True)
        start.assert_not_called()
