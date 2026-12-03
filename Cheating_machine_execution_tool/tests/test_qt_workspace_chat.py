"""Unified chat project identity and preparation tests; no real model or DUT."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import json
import unittest
from unittest.mock import patch

from qt_execution_fakes import block_live_model_transport, install_native_fixture_locks
from src.models.ai_diagnostics import ModelReply, ProviderProfile
from src.models.qt_ai_chat import WorkspaceChatRoute
from src.services.qt_workspace_adapter import QtWorkspaceAdapter


class WorkspaceChatTests(unittest.TestCase):
    def setUp(self):
        block_live_model_transport(self)
        install_native_fixture_locks(self)
        directory = TemporaryDirectory(prefix='dutpilot-workspace-chat-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = Path(__file__).resolve().parents[1]
        self.adapter = QtWorkspaceAdapter(self.source, directory=self.root / 'workspace')
        self.addCleanup(self.close)
        self.results = {}
        self.wait(0, 'ready')

    def close(self):
        if not self.adapter.closed.is_set():
            projects = self.adapter.take_updates()[0]
            self.adapter.begin_close({p.project_id: 'discard' for p in projects})
            self.assertTrue(self.adapter.wait_closed(7))

    def wait(self, identifier, operation):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            _, _, results = self.adapter.take_updates()
            self.results.update({(r.identifier, r.operation): r for r in results})
            if (identifier, operation) in self.results:
                return self.results[identifier, operation]
            sleep(.02)
        self.fail('worker did not return ' + operation)

    def command(self, operation, *args, error=False):
        result = self.wait(self.adapter.submit(operation, *args), operation)
        self.assertEqual(bool(result.error), error, result.error)
        return result.payload

    def model(self):
        profile = self.adapter._service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', '', profile.id)
        return profile

    def wait_reply(self):
        deadline = monotonic() + 4
        while monotonic() < deadline:
            view = self.command('workspace_chat_poll')
            if isinstance(view, WorkspaceChatRoute) or not view.running:
                return view
            sleep(.02)
        self.fail('workspace reply did not finish')

    def project(self, name, directory):
        result = self.wait(self.adapter.submit('create', self.root / directory, name), 'create')
        self.assertFalse(result.error, result.error)
        return result.project_id

    def power_project(self, name, directory):
        result = self.wait(self.adapter.submit('create_typed', self.root / directory, name,
            dict(model='fixture', test_type='power_cycle', optional_steps=[], type_config={'target_cycles': 10})), 'create_typed')
        self.assertFalse(result.error, result.error)
        return result.project_id

    @staticmethod
    def action(name, **arguments):
        return ModelReply('', [dict(name='workspace_request', arguments=json.dumps(dict(action=name, **arguments)))], [])

    def ask(self, root, question, reply):
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=reply) as model:
            self.command('workspace_chat_send', root, question)
            result = self.wait_reply()
            self.assertEqual(model.call_count, 1)
            return result

    def test_workspace_power_request_routes_to_original_preview_after_model(self):
        self.model()
        project = self.power_project('挂测项目', 'power')
        root = self.command('workspace_chat_new', '', 'native').selected
        route = self.ask(root, '样机连接好线路了，你可以帮我执行开关机挂测吗？', self.action('power_preview'))
        self.assertIsInstance(route, WorkspaceChatRoute)
        self.assertEqual(route.project, project)
        self.assertTrue(route.power_preview)
        self.assertFalse(route.forward_text)
        self.assertEqual(route.workspace_view.activity.source, 'model_reply')
        self.assertFalse(self.adapter._execution(self.adapter._context(project)).jobs)

    def test_delete_mixed_workspace_history_and_project_children(self):
        from src.core.host_resource_lock import HostResourceLock
        self.model()
        one = self.project('Project A', 'one')
        two = self.project('Project B', 'two')
        linked = self.command('workspace_chat_new', one, 'native')
        second = self.command('workspace_chat_link', linked.root, '切换项目 ' + two)
        first_id = linked.project_view.selected
        first = self.adapter._ai_chats[one]
        store = first.store
        original = store.chat(first_id)
        store.create_chat(dict(original, id='other'))
        store.create_chat(dict(original, id='execution', thread_root=first_id))
        store.create_chat(dict(original, id='child', batch_parent='execution'))
        store.append_chat('child', dict(role='assistant', text='child evidence'))
        store.save_report('report', {'note': 'fixture'})
        store.recovery('task', {'note': 'fixture'})
        with store.lock, store.db:
            store.db.execute("INSERT INTO cases(title, active) VALUES ('fixture', 1)")
        log = self.adapter._context(one).root / 'original.log'
        log.write_bytes(b'fixture')
        store.update_chat('child', status='排队中')
        ordinary = self.command('workspace_chat_new', '', 'native').selected
        later = self.command('workspace_chat_new', '', 'native').selected
        result = self.command('workspace_chat_delete', (ordinary, linked.root))
        self.assertEqual(result.removed, (ordinary,))
        self.assertIn('已保留', result.notice)
        self.assertEqual(store.chat(first_id)['id'], first_id)
        self.assertEqual(result.view.selected, later)
        store.update_chat('child', status='可继续')
        self.command('close', two)
        with HostResourceLock(['project:' + two], reentrant=False):
            result = self.command('workspace_chat_delete', (linked.root,))
            self.assertIn('其他实例', result.notice)
            self.assertFalse(result.removed)
            self.assertEqual(store.chat('child')['id'], 'child')
        result = self.command('workspace_chat_delete', (linked.root,))
        self.assertEqual(set(result.removed_links), {(one, first_id), (two, second.project_view.selected)})
        self.assertEqual([r['id'] for r in store.chats()], ['other'])
        self.assertFalse(store.chat_items('child'))
        self.assertTrue(store.db.execute("SELECT 1 FROM reports WHERE id='report'").fetchone())
        self.assertTrue(store.db.execute("SELECT 1 FROM recovery WHERE id='task'").fetchone())
        self.assertTrue(store.db.execute("SELECT 1 FROM cases WHERE title='fixture'").fetchone())
        self.assertEqual(log.read_bytes(), b'fixture')
        self.assertNotIn(two, self.adapter._service.projects.opened)
        entries, links = self.command('workspace_chat_index')
        self.assertEqual([(p, r.identifier) for p, _, r in entries], [(one, 'other')])
        self.assertFalse(links)
        self.assertEqual([s.identifier for s in result.view.sessions], [later])

    def test_delete_setup_checks_actual_state_and_releases_owner(self):
        self.model()
        root = self.command('workspace_chat_setup', '', '').selected
        setup = self.adapter._power_setup
        setup.state['start_pending'] = True
        result = self.command('workspace_chat_delete', (root,))
        self.assertFalse(result.removed)
        self.assertEqual(self.adapter._workspace_chat.setup_owner, root)
        setup.state['start_pending'] = False
        result = self.command('workspace_chat_delete', (root,))
        self.assertEqual(result.removed, (root,))
        self.assertFalse(self.adapter._workspace_chat.store.setting('workspace_chat_setup_owner'))
        self.assertFalse(result.view.selected)
        self.assertNotEqual(self.command('workspace_chat_setup', '', '').selected, root)

    def test_delete_mixed_selection_preserves_active_turn_and_operator_preview(self):
        self.model()
        waiting = self.command('workspace_chat_new', '', 'native').selected
        idle = self.command('workspace_chat_new', '', 'native').selected
        active = self.command('workspace_chat_new', '', 'native').selected
        release = Event()

        def reply(*args, **kwargs):
            release.wait(5)
            return ModelReply('done', [], [])

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=reply):
            self.command('workspace_chat_send', active, 'hello')
            try:
                result = self.command('workspace_chat_delete', (active, waiting, idle), {waiting: '等待启动预览'})
                self.assertEqual(result.removed, (idle,))
                self.assertIn('模型正在回复', result.notice)
                self.assertIn('等待启动预览', result.notice)
                self.assertTrue(result.view.running)
                self.assertFalse(self.adapter._workspace_chat.pending[active].stop.is_set())
            finally:
                release.set()
            self.wait_reply()

    def test_interrupted_workspace_delete_recovers_only_frozen_targets(self):
        import sqlite3
        from unittest.mock import Mock
        from src.services import workspace_chat_deletion as deletion
        self.model()
        project = self.project('Project', 'one')
        other = self.project('Other project', 'two')
        route = self.command('workspace_chat_new', project, 'native')
        self.command('workspace_chat_link', route.root, '切换项目 ' + other)
        independent = self.command('workspace_chat_new', '', 'native').selected
        original = deletion._project_database
        first, second = sorted((project, other))

        def interrupt(owner, key, stack):
            db, chat = original(owner, key, stack)
            if key == second:
                db = Mock(wraps=db)
                db.commit.side_effect = sqlite3.OperationalError('simulated interruption')
            return db, chat

        with patch.object(deletion, '_project_database', side_effect=interrupt):
            result = self.command('workspace_chat_delete', (route.root,))
        self.assertFalse(result.removed)
        self.assertIn('删除待重试', result.notice)
        self.assertIn('workspace_delete_members', self.adapter._workspace_chat.store.chat(route.root))
        self.assertFalse(self.adapter._ai_chats[first].store.chats())
        self.assertTrue(self.adapter._ai_chats[second].store.chats())
        self.close()
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(self.source, directory=self.root / 'workspace')
        self.wait(0, 'ready')
        recovered = self.command('workspace_chat_open')
        self.assertEqual([s.identifier for s in recovered.sessions], [independent])
        entries, links = self.command('workspace_chat_index')
        self.assertFalse(entries)
        self.assertFalse(links)

    def test_workspace_power_select_project_continues_original_request(self):
        self.model()
        one = self.power_project('挂测甲', 'power-one')
        two = self.power_project('挂测乙', 'power-two')
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.ask(root, '按当前配置跑起来', self.action('power_preview'))
        self.assertIn(one, view.messages[-1].text)
        self.assertIn(two, view.messages[-1].text)
        choices = self.adapter._workspace_chat._row(root)['pending_project_choices']
        route = self.ask(root, '就第二个', self.action('select_candidate', choice=2))
        self.assertEqual(route.project, choices[1])
        self.assertTrue(route.power_preview)

    def test_workspace_power_consult_and_invalid_target_do_not_prepare(self):
        self.model()
        self.power_project('挂测项目', 'power')
        root = self.command('workspace_chat_new', '', 'native').selected
        for question, reply in [('怎么开始开关机挂测', ModelReply('请先保存配置。', [], [])),
                                ('先别执行，看看缺什么', self.action('readiness')),
                                ('开始 DUT99 开关机挂测', self.action('power_preview'))]:
            view = self.ask(root, question, reply)
            self.assertNotIsInstance(view, WorkspaceChatRoute)
            self.assertEqual(view.activity.state, 'completed')
        self.assertFalse(self.adapter._ai_chats)

    def test_late_power_result_and_duplicate_send_cannot_open_preview(self):
        self.model()
        project = self.power_project('已选项目', 'late')
        root = self.command('workspace_chat_new', '', 'native').selected
        release = Event()

        def delayed(*args, **kwargs):
            release.wait(4)
            return self.action('power_preview')

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=delayed) as model:
            try:
                self.command('workspace_chat_send', root, '帮我跑一下', 4)
                self.command('workspace_chat_send', root, '帮我跑一下', 4, error=True)
            finally:
                release.set()
            deadline = monotonic() + 3
            while monotonic() < deadline:
                view = self.command('workspace_chat_poll', 5)
                if not view.running:
                    break
            self.assertEqual(view.activity.state, 'cancelled')
            self.assertEqual(model.call_count, 1)
        self.assertFalse(self.adapter._ai_chats)
        self.assertFalse(self.adapter._execution(self.adapter._context(project)).jobs)

    def test_existing_preparation_offer_keeps_original_draft_and_owner(self):
        self.model()
        owner = self.command('workspace_chat_new', '', 'native').selected
        self.ask(owner, '从头准备', self.action('setup', fields={'create': {'name': '第一批'}}))
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.ask(root, '线路接好了，可以帮我挂测吗？', self.action('power_preview'))
        self.assertEqual(view.resume_setup_session, owner)
        self.assertIn('保存在哪个文件夹', view.messages[-1].text)
        resumed = self.command('workspace_chat_select', view.resume_setup_session)
        self.assertEqual(json.loads(resumed.setup_view['draft']), {'create': {'name': '第一批'}})

    def test_invalid_initial_fields_leave_original_conversation_available(self):
        self.model()
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.ask(root, '从头准备', self.action('setup', fields={'invalid': True}))
        self.assertEqual(view.activity.state, 'failed')
        self.assertIsNone(view.setup_view)
        self.assertFalse(self.adapter._workspace_chat.setup_owner)
        self.assertFalse(self.adapter._service.projects.opened)

    def test_running_project_returns_progress_and_readiness_does_not_replace_confirmation(self):
        from dataclasses import replace

        self.model()
        project = self.power_project('原项目', 'existing')
        root = self.command('workspace_chat_new', '', 'native').selected
        execution = self.adapter._execution(self.adapter._context(project))
        original = execution.pending = object()
        self.ask(root, '先别启动，帮我看看还缺什么', self.action('readiness'))
        self.assertIs(execution.pending, original)
        service = self.adapter._workspace_chat
        current = replace(service.projects()[0], active_task_count=1, run_id='batch-A', progress_text='3 / 10')
        with patch.object(service, 'projects', return_value=(current,)):
            view = self.ask(root, '可以帮我执行开关机挂测吗？', self.action('power_preview'))
        self.assertIn('batch-A', view.messages[-1].text)
        self.assertIn('3 / 10', view.messages[-1].text)
        self.assertFalse(execution.jobs)
        execution.pending = None

    def test_project_ordinary_answer_keeps_original_session_and_one_receipt(self):
        self.model()
        project = self.power_project('项目甲', 'ordinary')
        route = self.command('workspace_chat_new', project, 'native')
        session = route.project_view.selected
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=ModelReply(
                '会话答复', [], [], {'prompt_tokens': 10, 'completion_tokens': 2})) as model:
            self.command('workspace_chat_project_send', project, session, '你好', None)
            deadline = monotonic() + 3
            while monotonic() < deadline:
                result = self.command('workspace_chat_poll')
                if isinstance(result, WorkspaceChatRoute) and not result.project_view.running:
                    break
            self.assertEqual(model.call_count, 1)
        self.assertEqual(result.project_view.selected, session)
        self.assertEqual(result.project_view.messages[-1].text, '会话答复')
        self.assertEqual(result.workspace_view.context_usage.used, 12)
        self.assertEqual(sum(m.text == '会话答复' for m in result.workspace_view.messages), 1)
        self.assertFalse(any(m.text == '会话答复' for m in result.prior_messages))

    def test_browsing_during_project_reply_keeps_receipt_on_original_session(self):
        self.model()
        project = self.project('后台回复项目', 'background')
        unbound = self.command('workspace_chat_new', '', 'native').selected
        route = self.command('workspace_chat_new', project, 'native')
        child = route.project_view.selected
        release = Event()

        def reply(*args, **kwargs):
            if not release.wait(5):
                raise TimeoutError('测试未释放模型回复')
            return ModelReply('原项目的后台回复', [], [])

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=reply):
            try:
                self.command('workspace_chat_project_send', project, child, '测试后台回复', 1)
                self.assertEqual(self.command('workspace_chat_open_scope').root, route.root)
                restored = self.command('workspace_chat_open_scope', project)
                self.assertTrue(restored.project_view.running)
                self.assertEqual(restored.project_view.selected, child)
                self.command('workspace_chat_select', unbound)
            finally:
                release.set()
            deadline = monotonic() + 4
            while route.root in self.adapter._workspace_chat.pending and monotonic() < deadline:
                view = self.command('workspace_chat_poll', 4)
                self.assertEqual(view.selected, unbound)
                self.assertFalse(view.activity)
            self.assertNotIn(route.root, self.adapter._workspace_chat.pending)
        restored = self.command('workspace_chat_select', route.root)
        self.assertEqual(restored.project_view.messages[-1].text, '原项目的后台回复')
        self.assertEqual(restored.workspace_view.activity.state, 'completed')

    def test_workspace_project_query_and_configuration_use_real_project_context(self):
        self.model()
        project = self.power_project('挂测项目', 'power')
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.ask(root, '看看这个项目的通道配置', self.action('configuration'))
        self.assertTrue(any(project in m.text for m in view.messages))
        view = self.ask(root, '刚才跑到哪了', self.action('progress'))
        self.assertIn('批次：', view.messages[-1].text)
        route = self.ask(root, '帮我查 DUT 2 的版本', self.action('project_request'))
        self.assertEqual(route.project, project)
        self.assertEqual(route.forward_text, '帮我查 DUT 2 的版本')
        self.assertFalse(route.power_preview)

    def test_empty_workspace_ordinary_chat_and_local_history(self):
        self.model()
        self.command('workspace_chat_open')
        root = self.command('workspace_chat_new', '', 'native').selected
        with patch('src.core.ai_client.DiagnosticModelClient.complete',
                   return_value=ModelReply('普通问答模拟完成', [], [], {'prompt_tokens': 123, 'completion_tokens': 45})) as complete:
            self.command('workspace_chat_send', root, '你好')
            view = self.wait_reply()
            self.assertFalse(view.running)
            self.assertIn('普通问答模拟完成', [m.text for m in view.messages])
            self.assertEqual(view.context_usage.used, 168)
            self.assertFalse(view.context_usage.estimated)
            self.assertIsNone(view.context_usage.capacity)
            self.assertEqual(view.activity.state, 'completed')
            receipt = view.activity.request_id
            self.assertTrue(receipt)
            self.assertFalse(view.source_run or view.source_report)
            self.assertEqual(complete.call_count, 1)
            self.assertEqual(complete.call_args.kwargs['tools'][0]['name'], 'workspace_request')
        view = self.command('workspace_chat_open')
        self.assertEqual(view.selected, root)
        self.assertEqual(view.activity.request_id, receipt)
        self.assertEqual(view.context_usage.used, 168)
        self.close()
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(self.source, directory=self.root / 'workspace')
        self.wait(0, 'ready')
        view = self.command('workspace_chat_open')
        self.assertEqual(view.selected, root)
        self.assertEqual(view.activity.request_id, receipt)
        self.assertEqual(view.context_usage.used, 168)

    def test_workspace_reply_activity_failure_cancel_and_history(self):
        self.model()
        root = self.command('workspace_chat_new', '', 'native').selected
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=RuntimeError('fixture')):
            self.command('workspace_chat_send', root, '第一次问答')
            failed = self.wait_reply()
        self.assertEqual(failed.activity.state, 'failed')
        self.assertIsNone(failed.context_usage.used)
        entered, release = Event(), Event()

        def reply(*args, **kwargs):
            entered.set()
            release.wait(4)
            return ModelReply('完成', [], [])

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=reply):
            try:
                self.command('workspace_chat_send', root, '第二次问答')
                self.assertTrue(entered.wait(2))
                active = self.command('workspace_chat_poll')
                self.assertEqual(active.activity.state, 'running')
                self.assertTrue(active.context_usage.estimated)
                self.assertGreater(active.context_usage.used, 0)
                self.assertNotEqual(active.activity.request_id, failed.activity.request_id)
                self.assertIsNone(active.latest_status)
                cancelled = self.command('workspace_chat_stop', root)
                self.assertEqual(cancelled.activity.state, 'cancelling')
            finally:
                release.set()
            cancelled = self.wait_reply()
        self.assertEqual(cancelled.activity.state, 'cancelled')
        self.assertEqual(cancelled.activity.request_id, active.activity.request_id)
        self.assertIsNone(cancelled.context_usage.used)
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=ModelReply('完成', [], [])):
            self.command('workspace_chat_send', root, '第三次问答')
            done = self.wait_reply()
        self.assertEqual(done.activity.state, 'completed')
        self.assertTrue(done.context_usage.estimated)
        self.assertGreater(done.context_usage.used, 0)
        self.assertIsNone(done.latest_status)
        local = self.ask(root, '有哪些项目', self.action('list_projects'))
        self.assertEqual(local.activity.source, 'model_reply')
        older = self.command('workspace_chat_new', '', 'native').selected
        service = self.adapter._workspace_chat
        service._message(older, 'user', '旧问题')
        service._message(older, 'assistant', '旧正文')
        history = self.command('workspace_chat_poll')
        self.assertEqual(history.context_usage.heading, '历史模型用量未记录')
        self.assertIsNone(history.context_usage.used)
        self.assertFalse(history.activity.request_id)
        self.assertIn('未记录请求回执', history.activity.detail)
        self.assertEqual(self.command('workspace_chat_select', root).context_usage.used, local.context_usage.used)

    def test_same_logical_session_switches_two_projects_without_copying_authority(self):
        profile = self.model()
        one = self.project('样机项目甲', 'one')
        two = self.project('样机项目乙', 'two')
        route = self.command('workspace_chat_new', one, 'native')
        self.assertIsInstance(route, WorkspaceChatRoute)
        root, old_session = route.root, route.project_view.selected
        first = self.adapter._ai_chats[one]
        first.conversation.message(old_session, 'user', '项目甲历史')
        first.conversation.message(old_session, 'assistant', '项目甲留存材料')
        with patch('src.core.ai_client.DiagnosticModelClient.complete') as model:
            route = self.command('workspace_chat_link', root, '切换项目 ' + two)
            self.assertIsInstance(route, WorkspaceChatRoute)
            self.assertEqual((route.root, route.project), (root, two))
            self.assertTrue(any(m.text == '项目甲留存材料' for m in route.prior_messages))
            second = self.adapter._ai_chats[two]
            child = second.store.chat(route.project_view.selected)
            self.assertEqual(child['profile']['id'], profile.id)
            self.assertFalse(second.conversation.collection_status(child['id'])['enabled'])
            self.assertFalse(any(m['role'] in ('user', 'assistant') for m in second.store.chat_items(child['id'])))
            self.assertEqual(first.store.chat(old_session)['id'], old_session)
            view = self.command('workspace_chat_local', root, '查看样机项目甲的测试进度')
            self.assertEqual(view.selected, root)
            self.assertIn(one, '\n'.join(m.text for m in view.messages))
            model.assert_not_called()
        entries, links = self.command('workspace_chat_index')
        self.assertEqual(links[(one, old_session)], root)
        self.assertEqual(links[(two, route.project_view.selected)], root)
        self.assertEqual(len({r[2].identifier for r in entries}), 2)
        back = self.command('workspace_chat_link', root, '切换项目 ' + one)
        self.assertEqual(back.project_view.selected, old_session)
        self.assertEqual(back.root, root)
        self.command('close', two, 'discard')
        self.command('workspace_chat_unbind', root)
        closed_config = self.command('workspace_chat_local', root, '查询' + two + '项目的环境配置')
        self.assertTrue(any('已保存版本' in m.text and two in m.text for m in closed_config.messages))
        entries, links = self.command('workspace_chat_index')
        self.assertTrue(any(key == two for key, _, _ in entries))
        self.assertIn((two, route.project_view.selected), links)

    def test_global_entry_restores_same_root_after_restart(self):
        self.model()
        one = self.project('工作台范围项目', 'scope-one')
        self.assertFalse(self.command('workspace_chat_open_scope').selected)
        linked = self.command('workspace_chat_new', one, 'native')
        self.assertIsInstance(linked, WorkspaceChatRoute)
        root, child = linked.root, linked.project_view.selected
        self.assertEqual(linked.workspace_view.workspace_project_id, one)
        restored = self.command('workspace_chat_open_scope')
        self.assertEqual(restored.root, root)
        self.assertEqual(len(restored.workspace_view.sessions), 1)

        older = self.command('workspace_chat_new', '', 'native').selected
        newer = self.command('workspace_chat_new', '', 'native').selected
        self.assertNotEqual(older, newer)
        self.command('workspace_chat_select', older)
        self.command('workspace_chat_select', root)
        restored = self.command('workspace_chat_open_scope')
        self.assertEqual(restored.root, root)
        self.assertEqual(len(restored.workspace_view.sessions), 3)
        _, links = self.command('workspace_chat_index')
        self.assertEqual(links[(one, child)], root)
        original = self.command('workspace_chat_select', root)
        self.assertEqual((original.root, original.project_view.selected), (root, child))
        self.assertEqual(self.command('workspace_chat_open_scope').root, root)
        self.command('workspace_chat_select', older)
        self.close()
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(self.source, directory=self.root / 'workspace')
        self.wait(0, 'ready')
        self.assertEqual(self.command('workspace_chat_open_scope').selected, older)

    def test_legacy_project_chat_is_adopted_once_and_can_change_target(self):
        self.model()
        one = self.project('同名', 'scope-a')
        two = self.project('同名', 'scope-b')
        unbound = self.command('workspace_chat_new', '', 'native').selected
        self.command('ai_chat_open', one)
        local = self.command('ai_chat_new', one, 'native', 'workspace-model').selected
        first = self.command('workspace_chat_new', one, 'native')
        moved = self.command('workspace_chat_link', first.root, '切换项目 ' + two)
        service = self.adapter._workspace_chat
        links = service._row(first.root)['links']
        with patch.object(service, '_link', side_effect=AssertionError('browsing changed a binding')):
            a = self.command('workspace_chat_open_scope', one, first.root)
            self.assertEqual((a.project, a.root, a.project_view.selected), (two, first.root, moved.project_view.selected))
            b = self.command('workspace_chat_open_scope', two)
            self.assertEqual((b.root, b.project_view.selected), (first.root, moved.project_view.selected))
            owners = {r.identifier: r.workspace_project_id for r in b.workspace_view.sessions}
            self.assertEqual(owners, {first.root: two, unbound: ''})
            self.assertEqual(self.command('workspace_chat_open_scope').root, first.root)
            self.assertEqual(service._row(first.root)['links'], links)
            legacy = self.command('workspace_chat_open_scope', one, local)
            self.assertEqual(legacy.project_view.selected, local)
            for _ in range(2):
                a = self.command('workspace_chat_open_scope', one, local)
                self.assertEqual(a.root, legacy.root)
            self.assertEqual({r['id'] for r in service._rows()}, {first.root, unbound, legacy.root})
        self.assertEqual(self.command('workspace_chat_link', legacy.root, '切换项目 ' + two).root, legacy.root)

    def test_project_scope_restores_workspace_only_history_and_newest_after_delete(self):
        project = self.project('未配置模型的项目', 'scope-without-model')
        older = self.command('workspace_chat_new', project, 'native').selected
        newer = self.command('workspace_chat_new', project, 'native').selected
        unbound = self.command('workspace_chat_new', '', 'native').selected
        self.assertEqual(self.command('workspace_chat_open_scope', project, older).selected, older)
        self.assertEqual(self.command('workspace_chat_open_scope').selected, older)
        self.assertEqual(self.command('workspace_chat_open_scope', project).selected, older)
        self.command('workspace_chat_delete', (older,))
        restored = self.command('workspace_chat_open_scope')
        self.assertEqual((restored.selected, restored.workspace_project_id), (unbound, ''))
        self.assertFalse(restored.workspace_links)

    def test_ambiguous_project_does_not_create_a_target_session(self):
        self.model()
        one = self.project('同名', 'one')
        two = self.project('同名', 'two')
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.ask(root, '切换项目 同名', self.action('switch_project'))
        self.assertEqual(view.selected, root)
        self.assertIn(one, view.messages[-1].text)
        self.assertIn(two, view.messages[-1].text)
        self.assertFalse(self.adapter._ai_chats)

    def test_named_project_action_shares_history_and_permission_but_keeps_execution_target(self):
        self.model()
        one = self.project('测试一组', 'history-a')
        two = self.project('测试二组', 'history-b')
        route = self.command('workspace_chat_new', one, 'native')
        service = self.adapter._workspace_chat
        root = route.root
        old_revision = service.permission(root)[1]
        updated = self.command('workspace_chat_set_permission', root, old_revision, 'full_access')
        mode, revision = service.permission(root)
        self.assertEqual(mode, 'full_access')
        self.assertNotEqual(revision, old_revision)
        self.assertEqual(updated.workspace_view.project_permission, mode)
        self.command('workspace_chat_set_permission', root, old_revision, 'ask', error=True)
        self.adapter._ai_chats[one].conversation.message(route.project_view.selected, 'assistant', '一组结果是版本 3.5')
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=self.action('project_request')) as model:
            self.command('workspace_chat_send', root, '查询测试二组 DUT01 版本')
            moved = self.wait_reply()
            self.assertEqual((moved.root, moved.project, moved.forward_text), (root, two, '查询测试二组 DUT01 版本'))
            self.assertIn('【测试一组】一组结果是版本 3.5', str(model.call_args.args[0]))
        self.assertEqual(service.permission(root), (mode, revision))
        project_chat = self.adapter._ai_chats[two]
        submitted, history = project_chat.conversation.global_access.next_history[moved.project_view.selected]
        self.assertEqual(submitted, moved.forward_text)
        self.assertIn(('assistant', '【测试一组】一组结果是版本 3.5'), history)
        self.assertFalse(any('查询测试二组 DUT01 版本' in text for _, text in history))
        self.ask(root, '回忆上一组的版本', ModelReply('3.5', [], []))
        self.assertEqual(self.command('workspace_chat_open_scope', one).root, root)

    def test_switching_target_during_model_reply_keeps_the_original_receipt(self):
        self.model()
        one = self.project('目标甲', 'delayed-a')
        two = self.project('目标乙', 'delayed-b')
        initial = self.command('workspace_chat_new', one, 'native')
        root = initial.root
        release = Event()
        def delayed(*args, **kwargs):
            release.wait(5)
            return ModelReply('目标甲的延迟结果', [], [])
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=delayed):
            try:
                self.command('workspace_chat_send', root, '当前项目状态概要')
                moved = self.command('workspace_chat_link', root, '切换项目 ' + two)
                self.assertEqual((moved.root, moved.project), (root, two))
                self.assertFalse(moved.workspace_view.running)
            finally:
                release.set()
            deadline = monotonic() + 4
            while monotonic() < deadline:
                self.command('workspace_chat_poll')
                if not self.adapter._workspace_chat.detached:
                    break
        view = self.command('workspace_chat_open_scope').workspace_view
        self.assertEqual(view.workspace_project_id, two)
        results = [m for m in view.messages if m.text == '目标甲的延迟结果']
        self.assertEqual([m.project_id for m in results], [one])

    def test_one_turn_foreign_project_never_changes_the_default(self):
        self.model()
        one = self.project('项目甲组', 'default-a')
        two = self.project('项目乙组', 'override-b')
        initial = self.command('workspace_chat_new', one, 'native')
        root = initial.root
        original = initial.project_view.selected
        once = self.ask(root, '这次只查项目乙组的 DUT01 版本', self.action('project_request'))
        self.assertTrue(once.temporary_target)
        self.assertEqual((once.project, once.workspace_view.workspace_project_id), (two, one))
        b = self.adapter._ai_chats[two]
        b.conversation.message(once.project_view.selected, 'user', once.forward_text)
        b.conversation.message(once.project_view.selected, 'assistant', '乙组版本 2.5')
        resumed = self.ask(root, '再查当前目标的软件版本', self.action('project_request'))
        self.assertFalse(resumed.temporary_target)
        self.assertEqual((resumed.project, resumed.project_view.selected), (one, original))
        self.assertTrue(any(m.project_id == two and m.text == '乙组版本 2.5' for m in resumed.prior_messages))
        visible = [m.text for m in resumed.prior_messages]
        self.assertEqual(visible.count(once.forward_text), 1)
        self.assertLess(visible.index(once.forward_text), visible.index('乙组版本 2.5'))

    def test_closed_temporary_target_has_priority_until_explicit_project_switch(self):
        self.model()
        project = self.project('布线项目', 'public-target')
        route = self.command('workspace_chat_new', project, 'native')
        root = route.root
        service = self.adapter._workspace_chat
        service.store.update_chat(root, public_target=dict(kind='serial', target='COM70', source='', label='串口 COM70'))
        restored = self.command('workspace_chat_open_scope', project)
        self.assertFalse(restored.workspace_project_id)
        self.assertIn('COM70（连接已关闭）', restored.sessions[0].target)
        current = self.command('workspace_chat_send', root, '查看当前目标')
        self.assertIn('COM70（连接已关闭）', current.messages[-1].text)
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=self.action('project_request')) as model:
            self.command('workspace_chat_send', root, '获取当前设备版本')
            view = self.wait_reply()
            self.assertIn('"connection_live": false', model.call_args.args[0][0]['content'])
            self.assertIn('COM70', view.messages[-1].text)
        chosen = self.command('workspace_chat_link', root, '切换项目 ' + project)
        self.assertEqual(chosen.workspace_view.workspace_project_id, project)
        self.assertFalse(service._row(root).get('public_target'))

    def test_operator_command_is_routed_verbatim_without_a_model_request(self):
        self.model()
        project = self.project('本地指令组', 'operator-tools')
        root = self.command('workspace_chat_new', '', 'native').selected
        command = '/任务列表'
        with patch('src.core.ai_client.DiagnosticModelClient.complete') as model:
            unresolved = self.command('workspace_chat_send', root, command)
            self.assertIn('请先选择', unresolved.messages[-1].text)
            self.command('workspace_chat_link', root, '切换项目 ' + project)
            routed = self.command('workspace_chat_send', root, command)
            self.assertEqual((routed.project, routed.forward_text), (project, command))
            model.assert_not_called()

    def test_exact_mixed_management_selection_preserves_busy_and_unselected_records(self):
        self.model()
        project = self.project('旧项目', 'manage')
        self.command('ai_chat_open', project)
        legacy = self.command('ai_chat_new', project, 'native', 'workspace-model').selected
        retained = self.command('ai_chat_new', project, 'native', 'workspace-model').selected
        root = self.command('workspace_chat_new', '', 'native').selected
        other = self.command('workspace_chat_new', '', 'native').selected
        selected = ((project, legacy, '旧记录'), ('', root, '待确认'))
        result = self.command('workspace_chat_delete_selected', selected, {root: '等待确认'})
        self.assertIn('已删除 1 条，保留 1 条', result.notice)
        self.assertIn('等待确认', result.notice)
        self.assertEqual(result.view.selected, other)
        self.assertEqual({s.identifier for s in result.view.sessions}, {root, other})
        self.assertEqual({s.identifier for s in result.project_views[project].sessions}, {retained})

    def test_model_inventory_reply_is_visible_after_selecting_a_project(self):
        self.model()
        project = self.project('设备组', 'inventory')
        root = self.command('workspace_chat_new', '', 'native').selected
        question = '本机可供接线的接口具体有哪些呢？'
        with patch('src.services.workspace_public_tools.host_inventory', return_value='本机有测试接口 COM12') as inventory:
            self.ask(root, question, self.action('public_operation', fields={'operation': 'host.inventory'}))
            deadline = monotonic() + 4
            while monotonic() < deadline:
                view = self.command('workspace_chat_poll')
                if any('测试接口 COM12' in m.text for m in view.messages):
                    break
        inventory.assert_called_once_with()
        self.assertEqual(sum(m.text == question for m in view.messages), 1)
        self.assertTrue(any('测试接口 COM12' in m.text and m.reply_id == view.activity.request_id for m in view.messages))
        moved = self.command('workspace_chat_link', root, '切换项目 ' + project)
        self.assertTrue(any('测试接口 COM12' in m.text for m in moved.prior_messages))

    def test_full_power_submits_only_an_explicit_request_on_saved_channels(self):
        from qt_execution_fakes import configure_project
        self.model()
        project = self.power_project('供电测试组', 'direct-power')
        configure_project(self.adapter._service, self.adapter._context(project), (1, 7))
        self.adapter._publish()
        route = self.command('workspace_chat_new', project, 'native')
        root = route.root
        self.command('workspace_chat_set_permission', root, route.workspace_view.permission_revision, 'full_access')
        chat = self.adapter._ai_chats[project]
        with patch.object(chat, 'start_global_power', return_value='fixture-power-job') as start:
            for question in ('如何启动开关机挂测', '不要启动开关机挂测', '假设现在启动开关机挂测',
                             '给我翻译“启动开关机挂测”', '现在开始 DUT01 开关机挂测'):
                self.ask(root, question, self.action('power_preview'))
                start.assert_not_called()
            question = '请立即启动供电测试组的开关机挂测'
            result = self.ask(root, question, self.action('power_preview'))
        self.assertEqual(start.call_args.args, (route.project_view.selected, result.workspace_view.activity.request_id,
                                              (1, 7), question))
        self.assertFalse(result.power_preview)
        self.assertIn('fixture-power-job', result.workspace_view.messages[-1].text)

    def test_preparation_is_in_same_workspace_conversation_and_requires_original_review(self):
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.command('workspace_chat_setup', '', '', root)
        self.assertEqual(view.selected, root)
        self.assertEqual(view.setup_view['stage'], 'project')
        view = self.command('workspace_chat_send', root, json.dumps({
            'create': {'name': '准备候选', 'directory': str(self.root)}
        }, ensure_ascii=False))
        self.assertIn('准备候选', view.setup_view['draft'])
        self.assertFalse(self.adapter._service.projects.opened)
        view = self.command('workspace_chat_setup_action', root, 'setup_review')
        self.assertIn('准备候选', view.setup_view['review']['summary'])
        self.assertFalse(self.adapter._service.projects.opened)
        self.command('workspace_chat_setup_action', root, 'setup_confirm', 'stale', error=True)
        self.assertFalse(self.adapter._service.projects.opened)

    def test_preparation_question_lists_names_and_accepts_existing_project(self):
        self.model()
        project = self.power_project('开关机_NP7287XGS', 'power')
        root = self.command('workspace_chat_new', '', 'native').selected
        request = '从头准备开关机挂测'
        view = self.ask(root, request, self.action('setup'))
        self.assertEqual(view.messages[-2].role, 'user')
        self.assertEqual(view.messages[-2].text, request)
        self.assertIn('哪个项目', view.setup_view['prompt'])
        self.assertIn('开关机_NP7287XGS', view.setup_view['project_material'])
        self.assertNotIn(project, view.setup_view['project_material'])
        self.assertFalse(view.setup_view['note'])
        view = self.ask(root, '使用已有项目 开关机_NP7287XGS', self.action('setup_fields'))
        self.assertIn('已选项目：开关机_NP7287XGS', view.setup_view['project_material'])
        self.assertEqual(json.loads(view.setup_view['draft']), {'open': project})
        view = self.command('workspace_chat_setup_action', root, 'setup_review')
        self.assertIn('开关机_NP7287XGS', view.setup_view['review']['summary'])
        self.assertFalse(view.setup_view['project'])

    def test_preparation_new_project_asks_for_missing_fields(self):
        self.model()
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.ask(root, '从头准备开关机挂测', self.action('setup'))
        self.assertIn('名称和保存位置', view.setup_view['prompt'])
        view = self.ask(root, '新建项目', self.action('setup_fields'))
        self.assertIn('叫什么名字', view.setup_view['prompt'])
        view = self.ask(root, '项目名称：新挂测', self.action('setup_fields'))
        self.assertIn('保存在哪个文件夹', view.setup_view['prompt'])
        self.assertIn('新挂测', view.setup_view['project_material'])
        self.command('workspace_chat_setup_action', root, 'setup_review', error=True)
        view = self.ask(root, str(self.root), self.action('setup_fields'))
        self.assertIn('预览本步', view.setup_view['prompt'])
        self.assertEqual(json.loads(view.setup_view['draft']), {
            'create': {'name': '新挂测', 'directory': str(self.root)}})
        view = self.command('workspace_chat_setup_action', root, 'setup_review')
        self.assertIn('新挂测', view.setup_view['review']['summary'])
        self.assertFalse(self.adapter._service.projects.opened)

    def test_preparation_duplicate_names_use_directory_to_disambiguate(self):
        self.model()
        first = self.power_project('同名项目', 'one')
        second = self.power_project('同名项目', 'two')
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.ask(root, '从头准备开关机挂测', self.action('setup'))
        material = view.setup_view['project_material']
        self.assertEqual(material.count('同名项目（'), 2)
        self.assertNotIn(first, material)
        self.assertNotIn(second, material)
        view = self.ask(root, '同名项目', self.action('setup_fields'))
        self.assertIn('多个同名项目', view.setup_view['note'])
        self.assertEqual(json.loads(view.setup_view['draft']), {})
        choice = next(line.removeprefix('• ') for line in material.splitlines() if 'two' in line)
        view = self.ask(root, choice, self.action('setup_fields'))
        self.assertEqual(json.loads(view.setup_view['draft']), {'open': second})

    def test_preparation_model_partial_fields_and_reply_errors(self):
        from src.core.ai_client import ModelServiceError

        self.model()
        root = self.command('workspace_chat_new', '', 'native').selected

        def send_and_wait(message):
            self.command('workspace_chat_send', root, message)
            return self.wait_reply()

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=[
            self.action('setup', fields={'create': {'name': '自然语言项目'}}),
            self.action('unknown'),
            ModelServiceError('fixture request failed'),
            self.action('setup_fields', fields={'create': {'directory': str(self.root)}}),
        ]):
            view = send_and_wait('从头准备开关机挂测，新项目叫自然语言项目')
            self.assertIn('保存在哪个文件夹', view.setup_view['prompt'])
            view = send_and_wait('保存到刚才的目录')
            self.assertIn('动作无效', view.messages[-1].text)
            self.assertNotIn('模型连接', view.messages[-1].text)
            view = send_and_wait('我再说一遍保存目录')
            self.assertIn('模型请求失败', view.messages[-1].text)
            view = send_and_wait('保存到我的测试目录')
            self.assertEqual(json.loads(view.setup_view['draft']), {'create': {
                'name': '自然语言项目', 'directory': str(self.root)}})
            self.assertIn('预览本步', view.setup_view['prompt'])
