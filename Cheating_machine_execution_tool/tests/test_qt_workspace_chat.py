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
            workspace = view.workspace_view if isinstance(view, WorkspaceChatRoute) else view
            if not workspace.running:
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

    def test_skill_question_after_inventory_and_unmatched_paraphrase_context(self):
        self.model()
        root = self.command('workspace_chat_new', '', 'native').selected
        chat = self.adapter._workspace_chat
        with patch('src.services.workspace_public_tools.host_inventory', return_value='模拟接口 COM12') as inventory:
            self.ask(root, '查询本机网卡/串口或指定电脑的串口快照',
                     self.action('public_operation', fields={'operation': 'host.inventory'}))
            deadline = monotonic() + 4
            while '模拟接口 COM12' not in chat._recent_messages(root)[-1]['text'] and monotonic() < deadline:
                self.command('workspace_chat_poll')
            self.assertIn('模拟接口 COM12', chat._recent_messages(root)[-1]['text'])
            with patch.object(chat, '_business') as business, patch.object(chat.public_tools, 'handle_model') as dispatch:
                for question in ('你会记录已经学会的技能吗？', '你能记住我的习惯吗？', '我能教你吗？', '那下次新开会话还记得吗？'):
                    answer = self.command('workspace_chat_send', root, question).messages[-1].text
                    for fact in ('确认保存技能', '新会话', '当前未选项目', '本机通用'):
                        self.assertIn(fact, answer)
                    self.assertNotIn('串口', answer)
                    self.assertIsNone(chat._row(root).get('skill_draft'))
                business.assert_not_called()
                dispatch.assert_not_called()
            inventory.assert_called_once()
        self.assertEqual(chat.store.setting('native_skill:night-review', []), [])
        # A paraphrase outside the local grammar still receives the same product facts.
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=self.action('skill_help')) as model:
            self.command('workspace_chat_send', root, '换个聊天窗口还能沿用我定的交接格式不？')
            self.assertIn('当前未选项目', self.wait_reply().messages[-1].text)
        system = model.call_args.args[0][0]['content']
        self.assertIn(chat.skills.teaching_guide(chat._row(root)), system)

    def test_existing_thread_uses_global_model_on_next_turn_and_keeps_admitted_handoff(self):
        first = self.project('甲', 'first')
        second = self.project('乙', 'second')
        a = self.model()
        b = self.adapter._service.models.save_profile(ProviderProfile(model='second-model'), 'fixture-b')
        for project, obsolete in ((first, b), (second, a)):
            local = self.adapter._models().store(self.adapter._context(project))
            local.set_setting('selected_profile', obsolete.id)
        root = self.command('workspace_chat_new', first, 'native').root
        chat = self.adapter._workspace_chat
        started, finish = Event(), Event()
        calls = []

        def delayed(client, *args, **kwargs):
            calls.append(client.profile.id)
            started.set()
            if not finish.wait(4):
                raise TimeoutError('test did not release model A')
            return self.action('project_request')

        with patch('src.core.ai_client.DiagnosticModelClient.complete', autospec=True, side_effect=delayed):
            self.command('workspace_chat_send', root, '这次只查乙的 DUT01 版本')
            try:
                self.assertTrue(started.wait(3))
                self.command('ai_model_select', '', b.id)
            finally:
                finish.set()
            route = self.wait_reply()
        self.assertEqual(calls, [a.id])
        self.assertEqual((route.root, route.project, route.forward_profile.id), (root, second, a.id))
        self.assertEqual(chat._row(root)['project'], first)
        self.assertEqual(route.forward_text, '这次只查乙的 DUT01 版本')
        self.command('workspace_chat_send', root, '清除默认项目')
        self.assertEqual(chat._row(root)['project'], '')

        def answer(client, *args, **kwargs):
            calls.append(client.profile.id)
            return ModelReply('新模型的回复', [], [], {'prompt_tokens': 12, 'completion_tokens': 3})

        with patch('src.core.ai_client.DiagnosticModelClient.complete', autospec=True, side_effect=answer):
            self.command('workspace_chat_send', root, '接着聊')
            self.wait_reply()
        restored = self.command('workspace_chat_open_scope')
        self.assertEqual((restored.selected, calls), (root, [a.id, b.id]))
        receipts = [m for m in chat._recent_messages(root) if m.get('context_usage')]
        self.assertEqual({m['context_usage']['model'] for m in receipts}, {a.model, b.model})
        from src.services.ai_store import profile_fingerprint
        self.assertEqual({m['context_usage']['identity']['profile'] for m in receipts},
                         {profile_fingerprint(a), profile_fingerprint(b)})
        self.command('ai_model_delete', '', b)
        self.command('workspace_chat_send', root, '下一条', error=True)
        self.assertEqual(chat._row(root)['id'], root)

    def test_inflight_plain_reply_keeps_original_usage_after_editing_same_account(self):
        from dataclasses import replace
        model = self.model()
        project = self.project('本组', 'bench')
        linked = self.command('workspace_chat_new', project, 'native')
        started, release = Event(), Event()

        def reply(client, *args, **kwargs):
            started.set()
            if not release.wait(4):
                raise TimeoutError('test did not release original reply')
            return ModelReply('原模型的回答', [], [], {'prompt_tokens': 9, 'completion_tokens': 2})

        with patch('src.core.ai_client.DiagnosticModelClient.complete', autospec=True, side_effect=reply):
            self.command('workspace_chat_send', linked.root, '继续上次的话题')
            try:
                self.assertTrue(started.wait(3))
                self.adapter._service.models.save_profile(replace(model, model='edited-model'))
            finally:
                release.set()
            result = self.wait_reply()
        self.assertEqual(result.root, linked.root)
        self.assertIn('原模型的回答', [message.text for message in result.project_view.messages])
        store = self.adapter._ai_chats[project].store
        self.assertEqual(store.chat(linked.project_view.selected)['context_usage']['model'], model.model)

    def test_web_search_requires_separate_local_grant_and_sends_only_public_topic(self):
        from test_ai_web_search import gateway_reply
        from src.models.ai_permissions import FULL
        profile = self.model()
        view = self.command('workspace_chat_new', '', 'native')
        root = view.selected
        chat = self.adapter._workspace_chat
        chat._message(root, 'assistant', '故障日志 192.168.1.33 private-fixture-pass')
        view = self.command('workspace_chat_set_permission', root, view.permission_revision, FULL)
        question = '帮我总结一下最近的 AI 热点事件'
        with patch('src.core.ai_client.DiagnosticModelClient._request', return_value=gateway_reply()) as network:
            denied = self.command('workspace_chat_send', root, question)
            self.assertFalse(denied.web_search_enabled)
            self.assertIn('允许访问公开互联网', denied.messages[-1].text)
            view = self.command('workspace_chat_set_web_search', root, view.web_search_revision, True)
            self.assertTrue(view.web_search_enabled)
            for origin in ('feishu', 'dingtalk'):
                remote = dict(chat._row(root), source={'kind': origin, 'sender': 'fixture'})
                self.assertEqual(chat.web_search.permission(remote), (False, ''))
            self.command('workspace_chat_send', root, '搜一下刚才日志里的故障')
            network.assert_not_called()
            self.command('workspace_chat_send', root, question)
            result = self.wait_reply()
            network.assert_called_once()
            payload = network.call_args.args[2]
            self.assertEqual(payload['messages'][-1]['content'], '最近的 AI 热点事件')
            self.assertFalse(any(secret in json.dumps(payload, ensure_ascii=False)
                                 for secret in ('private-fixture-pass', '192.168.1.33', 'fixture-key')))
            self.assertEqual(result.messages[-1].kind, 'web_search')
            self.assertIn('厂商公告', result.messages[-1].sources[0])
            self.assertIn('检索范围', result.messages[-1].text)
            other = self.command('workspace_chat_new', '', 'native')
            self.assertFalse(other.web_search_enabled)
            self.command('workspace_chat_set_web_search', root, view.web_search_revision, False, error=True)
            self.close()
            self.results.clear()
            self.adapter = QtWorkspaceAdapter(self.source, directory=self.root / 'workspace')
            self.wait(0, 'ready')
            restored = self.command('workspace_chat_select', root)
            self.assertTrue(restored.web_search_enabled)
            self.assertEqual(restored.messages[-1].sources, result.messages[-1].sources)
            alternative = self.adapter._service.models.save_profile(ProviderProfile(model='another-model'), 'other-key')
            self.command('ai_model_select', '', alternative.id)
            self.assertFalse(self.command('workspace_chat_open').web_search_enabled)
            self.command('ai_model_select', '', profile.id)
            back = self.command('workspace_chat_open')
            self.assertFalse(back.web_search_enabled)
            self.command('workspace_chat_set_web_search', root, restored.web_search_revision, True, error=True)
            self.command('workspace_chat_set_web_search', root, back.web_search_revision, True)
            self.adapter._service.models.save_profile(profile, 'replacement-key')
            changed = self.command('workspace_chat_open')
            self.assertFalse(changed.web_search_enabled)
            self.command('workspace_chat_send', root, question)
            network.assert_called_once()

    def test_public_web_open_source_continuation_and_legacy_scope(self):
        from src.core.public_web import Page, SLICE
        self.model()
        view = self.command('workspace_chat_new', '', 'native')
        root = view.selected
        chat = self.adapter._workspace_chat
        _, binding, _ = chat.web_search._connection_state(chat._row(root))
        chat.store.update_chat(root, web_search_grant=binding.split(':', 1)[1])
        self.assertFalse(chat.web_search.permission(chat._row(root))[0])
        view = self.command('workspace_chat_set_web_search', root, view.web_search_revision, True)
        url, next_url = 'https://example.com/doc', 'https://example.com/next'
        page = Page(url, '手册', '甲' * SLICE + '末段内容', (('下一页', next_url),))
        with patch('src.core.public_web.read_page', return_value=page) as read:
            self.command('workspace_chat_send', root, '打开 ' + url)
            answer = self.wait_reply().messages[-1]
            self.assertIn('已读原文', answer.text)
            self.assertIn('继续阅读', answer.text)
            self.assertNotIn('末段内容', answer.text)
            self.command('workspace_chat_send', root, '继续阅读')
            self.assertIn('末段内容', self.wait_reply().messages[-1].text)
            self.command('workspace_chat_send', root, '打开刚才第二条来源')
            self.wait_reply()
            self.assertEqual(read.call_args.args[0], next_url)
            self.command('workspace_chat_set_web_search', root, view.web_search_revision, False)
            denied = self.command('workspace_chat_send', root, '打开 ' + url)
            self.assertIn('请在当前会话菜单开启', denied.messages[-1].text)
            self.assertEqual(read.call_count, 3)

    def test_network_clock_failure_returns_no_local_time_or_search_result(self):
        self.model()
        view = self.command('workspace_chat_new', '', 'native')
        root = view.selected
        self.command('workspace_chat_set_web_search', root, view.web_search_revision, True)
        with patch('src.core.public_web.network_time', side_effect=OSError('offline')), patch(
                'src.core.ai_client.DiagnosticModelClient.search_web') as search:
            self.command('workspace_chat_send', root, '现在北京时间几点？')
            view = self.wait_reply()
            self.assertEqual(view.activity.state, 'failed')
            self.assertIn('公网请求失败', view.messages[-1].text)
            self.assertFalse(view.messages[-1].sources)
            search.assert_not_called()

    def test_public_url_revocation_prevents_summarizing_late_body(self):
        from src.core.public_web import Page
        self.model()
        view = self.command('workspace_chat_new', '', 'native')
        root = view.selected
        view = self.command('workspace_chat_set_web_search', root, view.web_search_revision, True)
        entered, release = Event(), Event()

        def delayed(url, check, **kwargs):
            entered.set()
            if not release.wait(3):
                raise AssertionError('expected release of webpage fixture')
            return Page(url, '旧页面', '不得投递的迟到正文', ())

        with patch('src.core.public_web.read_page', side_effect=delayed), patch(
                'src.core.ai_client.DiagnosticModelClient.complete') as model:
            try:
                self.command('workspace_chat_send', root, '打开 https://example.com/doc 并总结')
                self.assertTrue(entered.wait(2))
                self.command('workspace_chat_set_web_search', root, view.web_search_revision, False)
            finally:
                release.set()
            answer = self.wait_reply()
            self.assertEqual(answer.activity.state, 'cancelled')
            self.assertFalse(any(m.sources for m in answer.messages))
            model.assert_not_called()

    def test_search_fallback_opens_verified_source_and_summarizes_only_public_excerpt(self):
        from src.core.public_web import Page
        from src.core.ai_web_search import SearchUnavailable
        from src.models.ai_diagnostics import ModelReply
        self.model()
        view = self.command('workspace_chat_new', '', 'native')
        root = view.selected
        self.command('workspace_chat_set_web_search', root, view.web_search_revision, True)
        self.adapter._workspace_chat._message(root, 'assistant', 'private-history-marker')
        url = 'https://example.com/announcement'
        with patch('src.core.ai_client.DiagnosticModelClient.search_web',
                   side_effect=SearchUnavailable('当前网关或模型不支持联网检索。')), patch(
                   'src.core.public_web_browser.browser_search', return_value=('摘要', (('公告', url),))) as search, patch(
                   'src.core.public_web.read_page', return_value=Page(url, '厂商公告', '公告版本是 3.1', ())) as read, patch(
                   'src.core.ai_client.DiagnosticModelClient.complete',
                   return_value=ModelReply('版本为 3.1', [], [])) as summarize:
            self.command('workspace_chat_send', root, '查一下厂商最新公告，再打开原文核对')
            answer = self.wait_reply().messages[-1]
            self.assertEqual(search.call_args.args[0], '厂商最新公告')
            self.assertEqual(read.call_args.args[0], url)
            self.assertEqual(answer.sources, (('厂商公告', url),))
            self.assertIn('版本为 3.1', answer.text)
            messages, tools, _ = summarize.call_args.args
            self.assertIn('公告版本是 3.1', str(messages))
            self.assertNotIn('private-history-marker', str(messages))
            self.assertFalse(tools)

    def test_named_platform_queries_bypass_model_router_and_keep_per_turn_citations(self):
        from test_ai_web_search import gateway_reply
        self.model()
        view = self.command('workspace_chat_new', '', 'native')
        root = view.selected
        questions = ['x上有什么关于openai公司人员发表的推文吗？', '百度上有什么关于openai公司人员发表的推文吗？',
                     'bilibili的今天热门视频有哪些?', 'github上有什么好玩的项目?']
        with patch('src.core.ai_client.DiagnosticModelClient.complete') as router, patch(
                'src.core.ai_client.DiagnosticModelClient._request', return_value=gateway_reply()) as network:
            for question in questions:
                denied = self.command('workspace_chat_send', root, question)
                self.assertIn('允许访问公开互联网', denied.messages[-1].text)
            network.assert_not_called()
            self.command('workspace_chat_set_web_search', root, view.web_search_revision, True)
            for count, question in enumerate(questions, 1):
                self.command('workspace_chat_send', root, question)
                answer = self.wait_reply().messages[-1]
                self.assertIn('未找到可核实原帖' if '推文' in question else '厂商公布模型更新', answer.text)
                self.assertEqual(answer.kind, 'web_search')
                self.assertEqual('当前模型网关' in answer.text, question.startswith('百度'))
                self.assertEqual(network.call_count, count)
                self.assertEqual(network.call_args.args[2]['messages'][-1]['content'], question[:-1])
            router.assert_not_called()

    def test_legacy_multiple_call_receipts_are_visible_per_question_after_reopening(self):
        self.model()
        view = self.command('workspace_chat_new', '', 'native')
        chat = self.adapter._workspace_chat
        root = view.selected
        for request, question in (('first', 'X 上有什么推文？'), ('second', '百度上有什么推文？')):
            chat._message(root, 'user', question, workspace_request_id=request)
            for _ in range(2):
                chat._message(root, 'system', '模型动作无效，本次操作尚未提交。模型返回了多个工具调用。', 'error',
                              workspace_request_id=request, context_usage={'state': 'completed'}, operation_state='not_started')
        self.close()
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(self.source, directory=self.root / 'workspace')
        self.wait(0, 'ready')
        with patch('src.core.ai_client.DiagnosticModelClient._request') as network:
            restored = self.command('workspace_chat_select', root)
            self.assertEqual([(m.role, m.reply_id) for m in restored.messages],
                             [('user', 'first'), ('assistant', 'first'), ('user', 'second'), ('assistant', 'second')])
            self.assertTrue(all('这次请求没有执行' in m.text for m in restored.messages if m.role == 'assistant'))
            self.assertIn('模型动作无效', restored.activity.detail)
            network.assert_not_called()

    def test_model_routed_web_search_rejects_historical_query_and_keeps_current_time_filter(self):
        from test_ai_web_search import gateway_reply
        self.model()
        view = self.command('workspace_chat_new', '', 'native')
        root = view.selected
        self.command('workspace_chat_set_web_search', root, view.web_search_revision, True)
        chat = self.adapter._workspace_chat
        chat._message(root, 'assistant', 'history-only-value')
        lookup = self.action('public_operation', fields={'operation': 'web.search', 'query': 'history-only-value'})
        rejected = self.ask(root, '能找点 Wi-Fi 的公开资料吗', lookup)
        self.assertIn('可公开的检索词', rejected.messages[-1].text)
        permitted = self.action('public_operation', fields={'operation': 'web.search', 'query': 'Wi-Fi'})
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=permitted), \
                patch('src.core.ai_client.DiagnosticModelClient._request', return_value=gateway_reply()) as search:
            self.command('workspace_chat_send', root, '想了解本周 Wi-Fi 的公开资料')
            view = self.wait_reply()
            self.assertEqual(view.messages[-1].kind, 'web_search')
            payload = search.call_args.args[2]
            self.assertNotIn('history-only-value', str(payload))
            self.assertIn('本周', payload['messages'][0]['content'])
            self.assertEqual(payload['messages'][-1]['content'], 'Wi-Fi')

    def test_unlisted_platform_intents_use_one_router_turn_and_only_the_public_topic(self):
        from test_ai_web_search import gateway_reply
        self.model()
        project = self.project('同名仓库', 'intent')
        route = self.command('workspace_chat_new', project, 'native')
        root = route.root
        child = route.project_view.selected
        self.command('workspace_chat_set_web_search', root, route.workspace_view.web_search_revision, True)
        chat = self.adapter._workspace_chat
        topic = 'Codeberg 上这几天有什么值得看的开源项目'
        lookup = self.action('public_operation', fields=dict(operation='web.search', query=topic))
        question = '你指本地测试项目，还是公开仓库？'
        local = self.action('project_request')
        with patch('src.core.ai_client.DiagnosticModelClient._request', return_value=gateway_reply()) as network:
            with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=lookup) as router:
                self.command('workspace_chat_project_send', project, child, topic + '？', None)
                self.assertEqual(self.wait_reply().workspace_view.messages[-1].kind, 'web_search')
                router.assert_called_once()
            network.assert_called_once()
            payload = network.call_args.args[2]
            self.assertEqual(payload['messages'][-1]['content'], topic)
            self.assertNotIn('同名仓库', str(payload))
            history = chat._model_history(chat._row(root), chat.redactor)
            self.assertTrue(any('来源标题' in content and '厂商公告' in content for _, content in history))
            self.assertFalse(any('厂商公布模型更新' in content for _, content in history))
            with patch.object(chat, '_business') as business:
                for text in ('Codeberg 怎么用？', '不用联网，解释 Codeberg 的用途'):
                    answer = self.ask(root, text, ModelReply('可以用它托管代码。', [], []))
                    self.assertEqual(answer.workspace_view.messages[-1].text, '可以用它托管代码。')
                for reply in (self.action('clarify', question=question),
                              ModelReply('', lookup.calls + local.calls, [])):
                    answer = self.ask(root, '这个项目有什么更新？', reply)
                    view = answer.workspace_view
                    self.assertIn('本地', view.messages[-1].text)
                    self.assertIn('公开', view.messages[-1].text)
                    self.assertEqual(view.activity.state, 'waiting_input' if len(reply.calls) == 1 else 'not_started')
                denied = self.ask(root, '仅用本地资料，' + topic, lookup)
                self.assertEqual(denied.workspace_view.activity.state, 'not_started')
                business.assert_not_called()
            network.assert_called_once()
            question = '本地项目最近有什么动态？查一下上次的挂测记录'
            followup = self.ask(root, question, local)
            self.assertEqual(followup.forward_text, question)
            network.assert_called_once()

    def test_web_search_late_result_discarded_after_revocation_and_stop(self):
        from test_ai_web_search import gateway_reply
        self.model()
        project = self.project('测试项目', 'one')
        route = self.command('workspace_chat_new', project, 'native')
        root = route.root
        for cancel in ('revoke', 'stop'):
            enabled = self.command('workspace_chat_set_web_search', root, route.workspace_view.web_search_revision, True)
            entered, release = Event(), Event()
            def in_flight(*args, may_dispatch):
                self.assertTrue(may_dispatch())
                entered.set()
                if not release.wait(4):
                    raise AssertionError('release network fixture')
                return gateway_reply()
            with patch('src.core.ai_client.DiagnosticModelClient._request', side_effect=in_flight) as network:
                try:
                    active = self.command('workspace_chat_project_send', project, enabled.project_view.selected, '联网搜索 AI 动态', 1)
                    self.assertTrue(entered.wait(2))
                    if cancel == 'revoke':
                        self.command('workspace_chat_set_web_search', root, enabled.workspace_view.web_search_revision, False)
                    else:
                        self.command('workspace_chat_stop', *active.workspace_view.workspace_turn)
                finally:
                    release.set()
                for _ in range(30):
                    route = self.command('workspace_chat_poll', 1)
                    view = route.workspace_view if isinstance(route, WorkspaceChatRoute) else route
                    if not view.running:
                        break
                self.assertFalse(view.running)
                self.assertEqual(view.activity.state, 'cancelled')
                self.assertFalse(any(m.sources for m in view.messages))
                network.assert_called_once()
            route = self.command('workspace_chat_select', root)

    def test_workspace_power_request_routes_to_original_preview_after_model(self):
        self.model()
        project = self.power_project('挂测项目', 'power')
        root = self.command('workspace_chat_new', '', 'native').selected
        with patch('src.services.qt_execution_adapter.QtExecutionAdapter.missing_power_setup', return_value=''):
            route = self.ask(root, '样机连接好线路了，你可以帮我执行开关机挂测吗？', self.action('power_preview'))
        self.assertIsInstance(route, WorkspaceChatRoute)
        self.assertEqual(route.project, project)
        self.assertTrue(route.power_preview)
        self.assertFalse(route.forward_text)
        self.assertEqual((route.workspace_view.activity.source, route.workspace_view.activity.state),
                         ('conversation', 'preview'))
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

    def test_delete_unavailable_project_keeps_all_linked_histories_after_restart(self):
        self.model()
        missing = self.project('离线项目', 'missing')
        available = self.project('在线项目', 'available')
        route = self.command('workspace_chat_new', missing, 'native')
        linked = self.command('workspace_chat_link', route.root, '切换项目 ' + available)
        offline_id, online_id = route.project_view.selected, linked.project_view.selected
        workspace = self.adapter._workspace_chat.store
        self.adapter._workspace_chat._message(route.root, 'user', '工作台消息')
        for project, sid in ((missing, offline_id), (available, online_id)):
            self.adapter._ai_chats[project].store.append_chat(sid, dict(role='user', text='项目消息'))
        path = self.adapter._context(missing).root
        self.command('close', missing)
        moved = path.rename(self.root / 'offline')
        online_store = self.adapter._ai_chats[available].store
        online_store.update_chat(online_id, status='等待操作员批准')
        result = self.command('workspace_chat_delete', (route.root,))
        self.assertFalse(result.removed)
        self.assertTrue(workspace.chat_items(route.root))
        online_store.update_chat(online_id, status='可继续')
        protected = self.command('workspace_chat_new', '', 'native').selected
        result = self.command('workspace_chat_delete_selected',
            (('', route.root, '跨项目会话'), ('', protected, '保留项')), {protected: '等待确认'})
        self.assertIn('已删除 1 条，保留 1 条', result.notice)
        self.assertIn('已从工作台删除，原项目聊天记录保留', result.notice)
        self.assertEqual(result.removed, (route.root,))
        self.assertEqual(result.unavailable_links, ((missing, offline_id),))
        self.assertFalse(result.removed_links)
        self.assertFalse(result.view.workspace_links)
        self.assertFalse(workspace.chat_items(route.root))
        self.assertEqual([row.identifier for row in result.view.sessions], [protected])
        self.close()
        moved.rename(path)
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(self.source, directory=self.root / 'workspace')
        self.wait(0, 'ready')
        view = self.command('workspace_chat_open')
        self.assertEqual([row.identifier for row in view.sessions], [protected])
        entries, links = self.command('workspace_chat_index')
        self.assertFalse(links)
        self.assertEqual({(p, r.identifier) for p, _, r in entries}, {(missing, offline_id), (available, online_id)})
        for project, sid in ((missing, offline_id), (available, online_id)):
            if project not in self.adapter._service.projects.opened:
                self.command('open', self.root / ('missing' if project == missing else 'available'))
            self.command('ai_chat_open', project)
            self.assertEqual(self.adapter._ai_chats[project].store.chat_items(sid)[-1]['text'], '项目消息')

    def test_delete_keeps_closing_project_and_invalid_identity(self):
        from src.models.project import PROJECT_FILE
        self.model()
        project = self.project('关闭中项目', 'closing')
        route = self.command('workspace_chat_new', project, 'native')
        with patch.object(self.adapter._ai_chats[project], 'begin_close', return_value=False):
            closing = self.adapter.submit('close', project)
            result = self.command('workspace_chat_delete', (route.root,))
            self.assertFalse(result.removed)
            self.assertIn('正在关闭', result.notice)
        self.assertFalse(self.wait(closing, 'close').error)
        manifest = self.root / 'closing' / PROJECT_FILE
        manifest.write_text('{}', encoding='utf-8')
        result = self.command('workspace_chat_delete', (route.root,))
        self.assertFalse(result.removed)
        self.assertIn('身份无法核实', result.notice)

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
        original_path = self.adapter._context(second).root
        self.command('close', second)
        offline = original_path.rename(self.root / 'offline')
        result = self.command('workspace_chat_delete', (route.root,))
        self.assertFalse(result.removed)
        self.assertIn('恢复原项目后重试', result.notice)
        self.assertIn('workspace_delete_members', self.adapter._workspace_chat.store.chat(route.root))
        offline.rename(original_path)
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
        self.assertIn('挂测甲', view.messages[-1].text)
        self.assertIn('挂测乙', view.messages[-1].text)
        original = view.activity.request_id
        self.assertEqual(view.activity.state, 'waiting_project')
        choices = self.adapter._workspace_chat._row(root)['pending_project_choices']
        for text, action in (('我说的是 DUT01，项目还没选', self.action('select_candidate', choice=1)),
                             ('不要选第一个', self.action('switch_project')),
                             ('先不选', self.action('cancel_choice')),
                             ('就第二个', self.action('select_candidate', choice=1))):
            waiting = self.ask(root, text, action)
            self.assertEqual(waiting.activity.state, 'waiting_project')
            self.assertEqual(self.adapter._workspace_chat._row(root)['pending_business']['request_id'], original)
            self.assertFalse(self.adapter._ai_chats)
        with patch('src.services.qt_execution_adapter.QtExecutionAdapter.missing_power_setup', return_value=''):
            route = self.ask(root, '就第二个', self.action('select_candidate', choice=2))
        self.assertEqual(route.project, choices[1])
        self.assertTrue(route.power_preview)
        self.assertEqual(route.operation_request_id, original)
        self.assertEqual(route.workspace_view.activity.request_id, original)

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

    def test_empty_power_project_asks_for_wiring_without_submitting(self):
        self.model()
        project = self.power_project('挂测项目', 'empty-power')
        root = self.command('workspace_chat_new', '', 'native').selected
        view = self.ask(root, '开始挂测项目的开关机测试', self.action('power_preview'))
        self.assertEqual(view.activity.state, 'waiting_input')
        self.assertIn('等待补充信息', view.activity.status_message().text)
        self.assertIn('接线', view.messages[-1].text)
        self.assertEqual(view.setup_view['project'], project)
        setup_id = view.setup_view['id']
        view = self.ask(root, 'DUT01 的样机串口是 COM11', self.action('setup_fields',
                        fields={'rows': [dict(number=1, serial_port='COM11')]}))
        self.assertEqual(view.setup_view['id'], setup_id)
        self.assertIn('COM11', view.setup_view['draft'])
        self.assertFalse(self.adapter._execution(self.adapter._context(project)).jobs)

    def test_wiring_message_corrects_format_and_previews_exact_physical_outputs(self):
        from line_check_assistant.config_store import ChannelConfigStore

        self.model()
        project = self.power_project('接线复现', 'wiring')
        root = self.command('workspace_chat_setup', project).selected
        question = ('DUT01：VLAN116网卡，样机调试串口：COM16，CH1\n'
                    'DUT02：VLAN115网卡，样机调试串口：COM15，CH2\n'
                    'DUT03：VLAN127网卡，样机调试串口：COM27，CH10\n'
                    '样机管理ip全部都是：192.168.1.1\nDUT01、DUT02的程控电源是：COM102\n'
                    'DUT03的程控电源是：COM104')
        rows = [dict(number=n, vlan_name=vlan, serial_port=serial, power_com=port, power_channel=ch)
                for n, vlan, serial, port, ch in [(1, 'VLAN116', 'COM16', 'COM102', 1),
                    (2, 'VLAN115', 'COM15', 'COM102', 2), (3, 'VLAN127', 'COM27', 'COM104', 10)]]
        fields = dict(device_ip='192.168.1.1', rows=rows)
        wrapped = dict(environment=dict(dut_count=3, rows=[dict(r, number=f"DUT{r['number']:02d}") for r in rows],
                                        management_ip=fields['device_ip']))
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=[
                self.action('setup_fields', fields=wrapped), self.action('setup_fields', fields=fields)]) as model:
            self.command('workspace_chat_send', root, question)
            view = self.wait_reply()
            self.assertEqual(model.call_count, 2)
            self.assertEqual(model.call_args.args[0][-1]['content'], question)
        self.assertEqual(json.loads(view.setup_view['draft']), fields)
        self.assertIn('确认本步', view.setup_view['prompt'])
        self.assertEqual(view.setup_view['wiring'].count('192.168.1.1'), 1)
        for row in rows:
            self.assertIn('\t'.join([f"DUT{row['number']:02d}", row['vlan_name'], row['serial_port'],
                                       row['power_com'], f"CH{row['power_channel']}"]), view.setup_view['wiring'])
        context = self.adapter._context(project)
        store = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
        review = view.setup_view['review']
        self.assertFalse(store.load())
        self.assertEqual(review['wiring_summary'].count('192.168.1.1\n'), 1)
        for row in rows:
            self.assertIn(f"DUT{row['number']:02d} → {row['power_com']}/CH{row['power_channel']}", review['summary'])
            self.assertIn('\t'.join((f"DUT{row['number']:02d}", row['vlan_name'], row['serial_port'],
                                     row['power_com'], f"CH{row['power_channel']}")), review['wiring_summary'])
        changed = self.ask(root, '把 DUT02 的电源口改成 CH3', self.action('setup_fields',
                           fields={'rows': [dict(number=2, power_channel=3)]}))
        new_review = changed.setup_view['review']
        self.assertIn('DUT02 → COM102/CH3', new_review['summary'])
        self.command('workspace_chat_send', root, '确认本步', None, review['token'])
        self.assertFalse(store.load())
        self.command('workspace_chat_send', root, '确认本步', None, new_review['token'])
        self.assertEqual([(b.port, b.physical_channel) for b in store.load_power_bindings()],
                         [('COM102', 1), ('COM102', 3), ('COM104', 10)])
        self.assertFalse(self.adapter._execution(context).jobs)

    def test_configuration_conversation_advances_only_answered_fields_and_resumes(self):
        self.model()
        project = self.power_project('逐项核对', 'one-question')
        root = self.command('workspace_chat_setup', project).selected

        def send(text, token=''):
            return self.command('workspace_chat_send', root, text, None, token)

        wiring = {'device_ip': '192.168.1.1', 'rows': [dict(number=1, vlan_name='VLAN101',
                  serial_port='COM11', power_com='COM102', power_channel=1)]}
        review = send(json.dumps(wiring)).setup_view['review']
        view = send('确认本步', review['token'])
        self.assertTrue(view.messages[-1].text.endswith('重试时要推送吗？'))
        first = view.setup_view['question_id']
        view = send('不推送', first)
        self.assertEqual(view.messages[-1].text, '已记下，重试时不推送。\n最终失败时要推送吗？')
        stale = send('不推送', first)
        self.assertNotIn('failure', json.loads(stale.setup_view['draft'])['notice'])
        self.assertIn('问项已变化', stale.messages[-1].text)
        view = self.ask(root, '最终失败也不用推送，Telnet 端口用 2323',
                        self.action('setup_fields', fields=dict(notice={'retry': True, 'failure': False},
                        values={'telnet': {'port': 2323}}, reviewed=['telnet'])))
        self.assertIn('挂测方式', view.setup_view['prompt'])
        self.assertNotIn('telnet', json.loads(view.setup_view['draft'])['reviewed'])
        self.assertEqual(json.loads(view.setup_view['draft'])['notice'], dict(retry=False, failure=False))
        view = send('沿用当前值', view.setup_view['question_id'])
        self.assertNotIn('挂测方式', view.setup_view['prompt'])
        self.assertIn('telnet.only_power_off_on', json.loads(view.setup_view['draft'])['checked'])
        self.adapter._power_setup = None
        resumed = self.command('workspace_chat_poll')
        self.assertEqual(resumed.setup_view['question_id'], view.setup_view['question_id'])
        self.assertEqual(resumed.messages[-1].text, view.messages[-1].text)
        view = self.ask(root, '端口改成 2424', self.action('setup_fields', fields={'values': {'telnet': {'port': 2424}}}))
        questions = set()
        while not view.setup_view['review']:
            prompt = view.setup_view['prompt']
            self.assertEqual(prompt.count('？'), 1)
            self.assertNotIn(prompt, questions)
            self.assertNotIn('Telnet 端口', prompt)
            questions.add(prompt)
            view = send('确认', view.setup_view['question_id'])
            self.assertEqual(view.setup_view['stage'], 'configuration')
            self.assertTrue(view.messages[-1].text.endswith(view.setup_view['prompt']))
        self.assertGreater(len(questions), 5)
        review = view.setup_view['review']
        self.assertIn('Telnet 端口 2424', review['summary'])
        self.assertNotIn('"reviewed"', view.messages[-1].text)
        self.assertIn('确认本步', view.messages[-1].text)
        self.assertEqual(send('确认', review['token']).setup_view['stage'], 'configuration')
        self.assertEqual(send('确认本步', review['token']).setup_view['stage'], 'steps')

    def test_failed_wiring_reparse_preserves_draft_and_only_updates_original_session(self):
        self.model()
        project = self.power_project('分轮接线', 'partial')
        root = self.command('workspace_chat_setup', project).selected
        initial = dict(device_ip='192.168.1.1', rows=[dict(number=3, serial_port='', vlan_name='VLAN127')])
        view = self.ask(root, 'DUT03 用 VLAN127，无调试串口，管理 IP 192.168.1.1',
                        self.action('setup_fields', fields=initial))
        self.assertNotIn('调试串口', view.setup_view['prompt'])
        self.assertIn('无', view.setup_view['wiring'])
        invalid = self.action('setup_fields', fields=dict(environment=dict(rows=[dict(number=3, power_com='COM104')])))
        question = 'DUT03 的电源是 COM104'
        for second in (invalid, self.action('setup_fields', fields=dict(rows=[dict(number=3, power_com='COM102')]))):
            with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=[invalid, second]) as model:
                self.command('workspace_chat_send', root, question)
                failed = self.wait_reply()
                self.assertEqual(model.call_count, 2)
            self.assertEqual(json.loads(failed.setup_view['draft']), initial)
            self.assertIn('本条接线未录入', failed.messages[-1].text)
        token = failed.setup_view['wiring_retry']
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=ConnectionError('fixture offline')):
            self.command('workspace_chat_setup_action', root, 'setup_reparse', token)
            unavailable = self.wait_reply()
        self.assertIn('模型连接失败', unavailable.messages[-1].text)
        self.assertEqual(json.loads(unavailable.setup_view['draft']), initial)
        token = unavailable.setup_view['wiring_retry']
        release = Event()
        def replay(history, **kwargs):
            release.wait(3)
            self.assertEqual(history[-1]['content'], question)
            return self.action('setup_fields', fields=dict(rows=[dict(number=3, power_com='COM104')]))
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=replay) as model:
            try:
                self.command('workspace_chat_setup_action', root, 'setup_reparse', token)
                self.command('workspace_chat_setup_action', root, 'setup_reparse', token, error=True)
            finally:
                release.set()
            recovered = self.wait_reply()
            model.assert_called_once()
        self.assertEqual(recovered.setup_view['prompt'], '请补充DUT03 的物理输出。')
        self.assertNotIn('wiring_retry', recovered.setup_view)
        self.command('workspace_chat_setup_action', root, 'setup_reparse', token, error=True)

    def test_wiring_conflict_and_late_replay_cannot_modify_either_project(self):
        self.model()
        project = self.power_project('原接线项目', 'original-wiring')
        other = self.power_project('另一个项目', 'other-wiring')
        root = self.command('workspace_chat_setup', project).selected
        text = 'DUT01、DUT02的程控电源是：COM102\nDUT03的程控电源是：COM104'
        rows = [dict(number=n, power_com=p) for n, p in enumerate(('COM102', 'COM102', 'COM104'), 1)]
        swapped = [rows[0], dict(rows[1], power_com='COM104'), dict(rows[2], power_com='COM102')]
        failed = self.ask(root, text, self.action('setup_fields', fields=dict(rows=swapped)))
        self.assertIn('DUT02 的电源 COM', failed.messages[-1].text)
        token = failed.setup_view['wiring_retry']
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=self.action('power_preview')):
            self.command('workspace_chat_setup_action', root, 'setup_reparse', token)
            blocked = self.wait_reply()
        self.assertEqual(blocked.setup_view['draft'], '{}')
        token = blocked.setup_view['wiring_retry']
        release, started = Event(), Event()
        def delayed(history, **kwargs):
            started.set()
            release.wait(4)
            return self.action('setup_fields', fields=dict(rows=rows))
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=delayed):
            try:
                self.command('workspace_chat_setup_action', root, 'setup_reparse', token)
                self.assertTrue(started.wait(2))
                self.command('workspace_chat_link', root, '切换项目 ' + other)
            finally:
                release.set()
            self.wait_reply()
        self.command('workspace_chat_setup_action', root, 'setup_reparse', token, error=True)
        self.assertEqual(self.adapter._power_setup.state['draft'], {})
        for key in (project, other):
            self.assertFalse(self.adapter._execution(self.adapter._context(key)).jobs)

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
        resumed = self.command('workspace_chat_send', root, '继续原会话')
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

    def test_model_limit_receipt_matches_chat_details_and_request_log(self):
        profile = self.model()
        self._check_model_limit_receipt(profile, f'输出上限：{profile.max_output} Token')

    def test_model_limit_receipt_with_interface_default(self):
        from dataclasses import replace
        profile = self.adapter._service.models.save_profile(replace(self.model(), max_output=None))
        self._check_model_limit_receipt(profile, '输出上限：接口默认')

    def _check_model_limit_receipt(self, profile, limit_text):
        from src.core.ai_client import ModelServiceError
        from src.core.ai_stream import ResponseDetails

        project = self.project('动画项目', 'animation')
        root = self.command('workspace_chat_new', project, 'native').root
        question = '请生成动画，private-prompt'

        def limited(client, *args, **kwargs):
            kwargs['on_text']('private-partial')
            client.last_response = ResponseDetails(status=200, text_chars=15, finish_reason='length')
            raise ModelServiceError('模型回复达到输出上限，本轮未完成。', reason='output_limit')

        with patch('src.core.ai_client.DiagnosticModelClient.complete', autospec=True, side_effect=limited) as send:
            self.command('workspace_chat_send', root, question)
            self.wait_reply()
            view = self.command('workspace_chat_select', root).workspace_view
            send.assert_called_once()
        self.assertEqual(view.activity.state, 'failed')
        self.assertIn('达到输出上限', view.activity.headline)
        self.assertIn('已保留部分回复', view.activity.detail)
        receipt = [m for m in view.messages if m.role == 'assistant' and m.reply_id == view.activity.request_id]
        self.assertEqual(len(receipt), 1)
        self.assertEqual(receipt[0].kind, 'error')
        self.assertTrue(receipt[0].text.startswith('private-partial'))
        self.assertIn(view.activity.headline, receipt[0].text)
        logs = (self.root / 'workspace/workspace.log').read_text(encoding='utf-8')
        lines = [line for line in logs.splitlines() if view.activity.request_id in line]
        summary, = [line for line in lines if '正文字符' in line]
        for token in (profile.model, profile.protocol, '耗时', limit_text, 'HTTP 200', '正文字符 15', '结束原因 length'):
            self.assertIn(token, summary)
        self.assertTrue(any(view.activity.headline in line for line in lines))
        for private in ('private-prompt', 'private-partial', 'fixture-key'):
            self.assertNotIn(private, '\n'.join(lines))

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
                cancelled = self.command('workspace_chat_stop', *active.workspace_turn)
                self.assertEqual(cancelled.activity.state, 'cancelled')
                self.assertFalse(cancelled.running)
                repeated = self.command('workspace_chat_stop', *active.workspace_turn)
                self.assertEqual(repeated.activity, cancelled.activity)
                self.assertEqual(sum(m.kind == 'stopped_reply' for m in repeated.messages), 1)
                self.command('workspace_chat_new', '', 'native')
                reopened = self.command('workspace_chat_select', root)
                self.assertEqual(reopened.activity, cancelled.activity)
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
        service._message(older, 'system', '本轮已取消', 'error', workspace_request_id='older-stop',
                         operation_state='cancelled')
        history = self.command('workspace_chat_poll')
        self.assertEqual(history.activity.state, 'cancelled')
        self.assertEqual(history.activity.request_id, 'older-stop')
        self.assertIsNone(history.context_usage.used)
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
        view = self.command('workspace_chat_send', root, '切换项目 同名')
        self.assertEqual(view.selected, root)
        for key, subdir in ((one, 'one'), (two, 'two')):
            self.assertIn(str(self.root / subdir), view.messages[-1].text)
            self.assertNotIn(key, view.messages[-1].text)
        self.assertFalse(self.adapter._ai_chats)
        waiting = self.ask(root, '同名', self.action('select_candidate', choice=1))
        self.assertEqual(waiting.activity.state, 'waiting_project')
        route = self.ask(root, f'同名（{self.root / "two"}）', self.action('switch_project'))
        self.assertEqual(route.project, two)
        self.assertIn(str(self.root / 'two'), route.workspace_view.messages[-1].text)
        self.assertFalse(any(two in message.text for message in route.workspace_view.messages))

    def test_dut_label_alone_cannot_select_a_project_of_the_same_name(self):
        self.model()
        project = self.project('DUT01', 'same-as-device')
        self.project('实验室', 'lab')
        root = self.command('workspace_chat_new', '', 'native').selected
        self.ask(root, '查看本轮进度', self.action('progress'))
        chat = self.adapter._workspace_chat
        choices = chat._row(root)['pending_project_choices']
        selection = self.action('select_candidate', choice=choices.index(project) + 1)
        self.assertEqual(self.ask(root, 'DUT01', selection).activity.state, 'waiting_project')
        chosen = self.ask(root, '选择项目 DUT01', selection)
        self.assertFalse(chat._row(root)['pending_project_choices'])
        self.assertIn('DUT01', chosen.messages[-1].text)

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

    def test_old_version_receipts_reopen_in_project_and_workspace_without_changing_history(self):
        self.model()
        project = self.project('版本查询', 'version-history')
        route = self.command('workspace_chat_new', project, 'native')
        sid, root = route.project_view.selected, route.root
        chat = self.adapter._ai_chats[project]
        execution = chat.conversation.execution
        execution.instance_registry()
        jobs = execution.capabilities.jobs
        job = 'a' * 32
        chat.store.update_chat(sid, last_product_job=dict(job=job, capability='device.version', channels=[1, 2]))
        args = dict(arguments=dict(channel_ids=[1, 2]))
        result = dict(items=[
            dict(channel='channel_1', status='failed', device_host='', bind_ip='',
                 error='Telnet 连接失败 :23 源 IP ：[WinError 10061]'),
            dict(channel='channel_2', status='failed', device_host='192.0.2.1', bind_ip='192.0.2.2',
                 error='Telnet 连接失败 192.0.2.1:23：[WinError 10061]')])
        with jobs.lock, jobs.db:
            jobs.db.execute('INSERT INTO jobs (id,session_id,capability,state,payload,result) VALUES(?,?,?,?,?,?)',
                            (job, sid, 'device.version', 'failed', json.dumps(args), json.dumps(result)))
        queued = json.dumps(dict(job_id=job, state='queued', reused=False, action_state='succeeded'))
        running = json.dumps(dict(job_id=job, state='running', reused=True, action_state='succeeded'))
        foreign_job = 'b' * 32
        with jobs.lock, jobs.db:
            jobs.db.execute('INSERT INTO jobs (id,session_id,capability,state,payload,result) VALUES(?,?,?,?,?,?)',
                            (foreign_job, 'other-session', 'device.version', 'succeeded', json.dumps(args),
                             json.dumps(dict(items=[dict(channel='channel_1', status='succeeded', software_version='foreign')]))))
        foreign = f'原任务 {foreign_job} · succeeded · engine_result'
        old_result = f'原任务 {job} · failed · failed\n| DUT | 状态 |'
        for role, text, kind in [('user', queued, 'text'), ('assistant', foreign, 'operator_job:' + foreign_job),
                                 ('assistant', queued, 'business_feedback'),
                                 ('assistant', running, 'business_feedback'), ('assistant', old_result, 'operator_job:' + job)]:
            chat.conversation.message(sid, role, text, kind)
        saved = chat.store.chat_items(sid)
        reopened = self.command('workspace_chat_select', root)
        self.assertIn('没查到 DUT01 的软件版本', reopened.project_view.latest_status.text)
        workspace = self.adapter._workspace_chat
        views = [reopened.project_view.messages, workspace._history(workspace._row(root))]
        for view in views:
            answers = [m.text for m in view if m.role == 'assistant']
            self.assertTrue(any('DUT01、DUT02 的软件版本查询，正在排队' in m for m in answers))
            self.assertTrue(any('用的是刚才那次查询' in m for m in answers))
            self.assertEqual(sum('没查到 DUT01 的软件版本' in m for m in answers), 1)
            self.assertIn('样机管理 IP 和电脑网卡 IP 都没填', answers[-1])
            self.assertIn('没查到 DUT02 的软件版本。Telnet 连接被拒绝', answers[-1])
            self.assertFalse(any(job in m for m in answers))
            self.assertIn(foreign, answers)
            self.assertFalse(any('foreign' in m for m in answers))
            self.assertIn(queued, [m.text for m in view if m.role == 'user'])
        self.assertEqual(chat.store.chat_items(sid), saved)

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

    def test_version_qualifier_selects_project_despite_dut_names_or_duplicate_projects(self):
        self.model()
        dut_named = self.project('DUT01', 'device-named')
        first = self.project('老化_DUT03', 'first')
        second = self.project('老化_DUT03', 'second')
        root = self.command('workspace_chat_new', dut_named, 'native').root
        original = '这次只查《老化_DUT03》的DUT01的软件版本'
        waiting = self.ask(root, original, self.action('project_request'))
        service = self.adapter._workspace_chat
        self.assertEqual(set(service._row(root)['pending_project_choices']), {first, second})
        self.assertEqual(waiting.activity.state, 'waiting_project')
        chosen = self.ask(root, f'老化_DUT03（{self.root / "second"}）', self.action('switch_project'))
        self.assertEqual((chosen.project, chosen.forward_text), (second, original))
        self.assertEqual(chosen.workspace_view.workspace_project_id, dut_named)
        missing = self.ask(root, '查一下《不存在的项目》的DUT01的软件版本', self.action('project_request'))
        self.assertNotIsInstance(missing, WorkspaceChatRoute)
        self.assertIn('指定的项目不可用', missing.messages[-1].text)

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
            short = '/业务 查询版本 DUT01'
            routed = self.command('workspace_chat_send', root, short)
            self.assertEqual((routed.project, routed.forward_text), (project, short))
            model.assert_not_called()

    def test_all_workspace_actions_share_the_advertised_field_contract(self):
        from src.services.workspace_model_turn import ACTION_FIELDS, TOOL, interpret

        self.assertEqual(len(ACTION_FIELDS), 17)
        self.assertEqual(ACTION_FIELDS['power_rounds'], ('fields',))
        self.assertEqual(ACTION_FIELDS['round_method'], ('fields',))
        self.assertEqual(ACTION_FIELDS['skill_help'], ())
        for action, fields in ACTION_FIELDS.items():
            with self.subTest(action=action):
                arguments = dict(fields={})
                if 'choice' in fields:
                    arguments['choice'] = 2
                if action == 'clarify':
                    arguments['question'] = '你指的是本地项目还是公开仓库？'
                if action == 'use_skill':
                    arguments['skill'] = 'night-review'
                if action == 'public_operation':
                    arguments['fields'] = dict(operation='host.inventory')
                self.assertEqual(interpret(self.action(action, **arguments)).action, action)
                self.assertIn(action + '：', TOOL['description'])
                with self.assertRaisesRegex(ValueError, '不支持的字段'):
                    interpret(self.action(action, unexpected=True))

    def test_workspace_corrects_only_one_recognized_action_before_forwarding(self):
        self.model()
        self.project('查询项目', 'version')
        root = self.command('workspace_chat_new', '', 'native').selected
        question = '可以帮我查一下DUT01的软件版本吗？'
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=[
                self.action('project_request', target='DUT01'), self.action('project_request')]) as model:
            self.command('workspace_chat_send', root, question)
            route = self.wait_reply()
            self.assertEqual(route.forward_text, question)
            self.assertEqual(model.call_count, 2)
            self.assertEqual(model.call_args.args[0][-1]['content'], question)
        chat = self.adapter._workspace_chat
        record = chat._request_record(root, route.operation_request_id)
        self.assertEqual(len(record['context_usage']['model_attempts']), 2)
        self.assertEqual(record['operation_state'], 'forwarding')
        self.command('workspace_chat_feedback', root, route.operation_request_id, '项目会话暂不可发送。', 'not_started')
        restored = self.command('workspace_chat_select', root).workspace_view
        self.assertEqual((restored.activity.state, restored.activity.request_id), ('not_started', route.operation_request_id))
        self.assertEqual([m.text for m in chat._history(chat._row(root))].count(question), 1)

    def test_upgrade_forwards_original_once_with_or_without_format_correction(self):
        self.model()
        project = self.project('开关机_NP7287XGS', 'upgrade')
        question = '帮我升级开关机_NP7287XGS项目的DUT01'
        valid = self.action('project_request')
        extra = self.action('project_request', fields={'operation': 'upgrade', 'target': 'DUT01'})
        for replies in ([valid], [extra, valid]):
            with self.subTest(attempts=len(replies)):
                root = self.command('workspace_chat_new', project, 'native').root
                chat = self.adapter._workspace_chat
                with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=replies) as model, \
                     patch.object(chat, '_business', wraps=chat._business) as business:
                    self.command('workspace_chat_send', root, question)
                    route = self.wait_reply()
                    self.assertIsInstance(route, WorkspaceChatRoute)
                    self.assertEqual((route.project, route.forward_text), (project, question))
                    self.command('workspace_chat_poll')
                    business.assert_called_once()
                    self.assertEqual(model.call_count, len(replies))
                request = route.operation_request_id
                record = chat._request_record(root, request)
                self.assertEqual(record['operation_state'], 'forwarding')
                self.assertEqual(len(record['context_usage']['model_attempts']), len(replies))
                with patch.object(chat.host, '_emit', wraps=chat.host._emit) as log:
                    self.command('workspace_chat_feedback', root, request, '已转交项目会话。', 'handed_off')
                    log.assert_any_call(f'[AI助手] 请求 {request} · 已转交项目会话。')
                self.assertEqual(chat._request_record(root, request)['operation_state'], 'handed_off')

    def test_project_handoff_failure_is_visible_in_linked_history(self):
        self.model()
        project = self.power_project('开关机_NP7287XGS', 'power')
        linked = self.command('workspace_chat_new', project, 'native')
        text = '①升级类型＝全包升级；②传输方式＝Tftp指令；③不需要恢复出厂。'
        bad = self.action('project_request', fields={'operation': 'upgrade'})
        child = self.adapter._ai_chats[project]
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=[bad, bad]) as router, \
                patch.object(child.conversation, 'send') as send:
            start = self.command('workspace_chat_send', linked.root, text)
            request = start.workspace_view.activity.request_id
            end = self.wait_reply()
            self.assertEqual(router.call_count, 2)
            send.assert_not_called()
        reopened = self.command('workspace_chat_select', linked.root)
        for route in (end, reopened):
            replies = [m for m in route.prior_messages if m.role == 'assistant' and m.reply_id == request]
            self.assertEqual(len(replies), 1)
            self.assertIn('这条消息未送达项目会话', replies[0].text)
            self.assertEqual(route.project_view.activity.state, 'not_started')
            self.assertEqual(route.project_view.activity.request_id, request)

    def test_project_question_rejects_replaced_question_session_or_project(self):
        from dataclasses import replace
        self.model()
        project = self.project('甲', 'first')
        route = self.command('workspace_chat_new', project, 'native')
        backend = self.adapter._ai_chats[project]
        session = route.project_view.selected
        backend.store.update_chat(session, status='等待你回复', pending={'id': 'q2', 'question': '请补充路径'})
        pending = self.command('workspace_chat_select', route.root).project_view.project_question
        self.assertEqual(pending.question_id, 'q2')
        with patch.object(backend.conversation, 'send') as send, \
                patch('src.core.ai_client.DiagnosticModelClient.complete') as router:
            for invalid in (replace(pending, question_id='q1'), replace(pending, project='other'),
                            replace(pending, session='other'), replace(pending, execution='other')):
                self.command('workspace_chat_send', route.root, '原答复', None, '', invalid, error=True)
            send.assert_not_called()
            router.assert_not_called()
        self.assertEqual(backend.store.chat(session)['pending']['id'], 'q2')
        from src.services.qt_workspace_chat import answering_project_question
        other = self.project('项目乙', 'second')
        projects = self.adapter._workspace_chat.projects()
        for command in ('切换项目 项目乙', '/任务状态 test-job', '查询项目乙 DUT01 的版本', '清除默认项目'):
            self.assertFalse(answering_project_question(pending, command, projects), command)
        self.assertTrue(answering_project_question(pending, r'D:\固件\项目乙\sample.bin', projects))
        self.assertNotEqual(other, project)

    def test_old_project_handoff_error_is_visible_without_rewriting_history(self):
        self.model()
        root = self.command('workspace_chat_new', '', 'native').selected
        chat = self.adapter._workspace_chat
        detail = '模型动作无效，本次操作尚未提交。项目转交只接受可选的 rounds 查询参数。'
        chat._message(root, 'system', detail, 'error', workspace_request_id='old', operation_state='not_started')
        restored = self.command('workspace_chat_select', root)
        reply = restored.messages[-1]
        self.assertEqual((reply.role, reply.reply_id), ('assistant', 'old'))
        self.assertIn('这条消息未送达项目会话', reply.text)
        self.assertEqual(chat._recent_messages(root)[-1]['role'], 'system')

    def test_project_correction_preserves_round_query_including_presence_and_types(self):
        self.model()
        project = self.project('循环项目', 'rounds')
        for before, after in (({}, {'rounds': {}}), ({'rounds': {}}, {}),
                              ({'rounds': {'cycle': 1}}, {'rounds': {'cycle': 2}}),
                              ({'rounds': {'cycle': 1}}, {'rounds': {'cycle': True}}),
                              ({'rounds': None}, {})):
            with self.subTest(before=before, after=after):
                root = self.command('workspace_chat_new', project, 'native').root
                chat = self.adapter._workspace_chat
                replies = [self.action('project_request', fields=dict(before, operation='query')),
                           self.action('project_request', fields=after)]
                with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=replies), \
                     patch.object(chat, '_business', wraps=chat._business) as business:
                    self.command('workspace_chat_send', root, '查这个项目 DUT01 的轮次')
                    failed = self.wait_reply().project_view
                    self.assertEqual(failed.activity.state, 'not_started')
                    self.assertIn('轮次查询参数', failed.activity.detail)
                    business.assert_not_called()

    def test_rejected_calls_do_not_link_projects_or_repeat_operations(self):
        self.model()
        self.project('未执行', 'no-device')
        root = self.command('workspace_chat_new', '', 'native').selected
        bad = self.action('project_request', unexpected=True)
        unknown = ModelReply('', [dict(name='other', arguments='{}')], [])
        multiple = ModelReply('', bad.calls * 2, [])
        conflict = self.action('project_request', target='DUT02')
        nested_conflict = self.action('project_request', fields={'operation': 'upgrade', 'target': 'DUT02'})
        duplicate = ModelReply('', [dict(name='workspace_request',
            arguments='{"action":"project_request","action":"power_preview"}')], [])
        for replies, detail in (([unknown], '未识别的工具'), ([multiple], '先做哪一项'),
                                ([conflict], '与本轮原文冲突'), ([duplicate], '重复字段'),
                                ([nested_conflict], '与本轮原文冲突'),
                                ([bad, self.action('power_preview')], '改变了原动作'),
                                ([bad, bad], '不支持的字段')):
            with self.subTest(detail=detail), patch('src.core.ai_client.DiagnosticModelClient.complete',
                                                    side_effect=replies) as model:
                self.command('workspace_chat_send', root, '可以帮我查一下DUT01的软件版本吗？')
                failed = self.wait_reply()
                self.assertIn(detail, failed.messages[-1].text)
                self.assertEqual(failed.activity.state, 'not_started')
                self.assertEqual(model.call_count, len(replies))
                self.assertFalse(self.adapter._ai_chats)

    def test_target_switch_during_format_correction_keeps_usage_and_cancels_dispatch(self):
        self.model()
        one = self.project('原项目', 'old')
        two = self.project('新项目', 'new')
        root = self.command('workspace_chat_new', one, 'native').root
        release, correcting = Event(), Event()
        def reply(messages, **kwargs):
            if '上次工具参数格式不符' not in messages[0]['content']:
                return self.action('project_request', target='DUT01')
            correcting.set()
            release.wait(4)
            fixed = self.action('project_request')
            return ModelReply(fixed.text, fixed.calls, [], usage={'prompt_tokens': 10, 'completion_tokens': 2})
        chat = self.adapter._workspace_chat
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=reply) as model:
            try:
                self.command('workspace_chat_send', root, '查询 DUT01 版本')
                self.assertTrue(correcting.wait(2))
                request_id = chat.pending[root].request_id
                self.command('workspace_chat_link', root, '切换项目 ' + two)
            finally:
                release.set()
            deadline = monotonic() + 4
            while chat.detached and monotonic() < deadline:
                self.command('workspace_chat_poll')
            self.assertFalse(chat.detached)
            self.assertEqual(model.call_count, 2)
        record = chat._request_record(root, request_id)
        self.assertEqual((record['operation_state'], record['context_usage']['total_tokens']), ('cancelled', 12))
        self.assertEqual(record['model_project'], one)
        self.assertNotIn('forwarded_project', record)
        self.assertEqual(chat._row(root)['project'], two)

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

    def test_setup_chat_edit_cancel_stale_and_duplicate_confirmation(self):
        self.model()
        root = self.command('workspace_chat_setup', '').selected
        draft = {'create': {'name': '原项目', 'directory': str(self.root)}}
        view = self.command('workspace_chat_send', root, json.dumps(draft))
        old = view.setup_view['review']['token']
        changed = self.ask(root, '项目名称：修改后的项目', self.action('setup_fields', fields={'create': {'name': '修改后的项目'}}))
        token = changed.setup_view['review']['token']
        self.assertNotEqual(old, token)
        self.assertIn('修改后的项目', changed.setup_view['review']['summary'])
        stale = self.command('workspace_chat_send', root, '确认本步', None, old)
        self.assertEqual(stale.setup_view['review']['token'], token)
        cancelled = self.command('workspace_chat_send', root, '取消', None, token)
        self.assertIsNone(cancelled.setup_view['review'])
        self.assertIn('修改后的项目', cancelled.setup_view['draft'])
        view = self.command('workspace_chat_send', root, '预览本步')
        self.adapter._power_setup.review['expires'] = 0
        expired = self.command('workspace_chat_send', root, '确认本步', None, view.setup_view['review']['token'])
        self.assertIn('有效预览', expired.messages[-1].text)
        self.assertFalse(self.adapter._service.projects.opened)
        token = self.command('workspace_chat_send', root, '重新预览').setup_view['review']['token']
        self.command('workspace_chat_new', '', 'native')
        self.command('workspace_chat_send', root, '确认本步', None, token, error=True)
        self.assertFalse(self.adapter._service.projects.opened)
        self.command('workspace_chat_select', root)
        view = self.command('workspace_chat_send', root, '确认本步', None, token)
        self.assertEqual(view.setup_view['stage'], 'environment')
        repeated = self.command('workspace_chat_send', root, '确认本步', None, token)
        self.assertIn('有效预览', repeated.messages[-1].text)
        self.assertEqual(len(self.adapter._service.projects.opened), 1)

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
        view = self.command('workspace_chat_send', root, '使用已有项目 开关机_NP7287XGS')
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
        self.assertIn('确认本步', view.setup_view['prompt'])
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
        view = self.command('workspace_chat_send', root, '同名项目')
        self.assertIn('多个同名项目', view.setup_view['note'])
        self.assertEqual(json.loads(view.setup_view['draft']), {})
        self.assertEqual(view.setup_view['project_material'].count('同名项目（'), 2)
        self.assertIsNone(view.setup_view['review'])
        choice = next(line.removeprefix('• ') for line in material.splitlines() if 'two' in line)
        view = self.command('workspace_chat_send', root, choice)
        self.assertEqual(json.loads(view.setup_view['draft']), {'open': second})

    def test_choose_closed_recent_project_instead_of_unfinished_creation(self):
        self.model()
        project = self.power_project('开关机_ai辅助', 'existing')
        self.command('close', project)
        root = self.command('workspace_chat_new', '', 'native').selected
        self.ask(root, '准备开关机挂测', self.action('setup', fields={'create': {'name': '20261204'}}))
        send = lambda text: self.command('workspace_chat_send', root, text)
        with patch('src.core.ai_client.DiagnosticModelClient.complete') as model:
            listing = send('现在都有哪些项目？')
            self.assertIn('开关机_ai辅助', listing.messages[-1].text)
            self.assertNotIn('父目录', listing.setup_view['prompt'])
            view = send('开关机_ai辅助')
            self.assertEqual(json.loads(view.setup_view['draft']), {'open': project})
            self.assertFalse(self.adapter._service.projects.opened)
            self.assertIn('打开开关机挂测项目 开关机_ai辅助', view.setup_view['review']['summary'])
            opened = self.command('workspace_chat_send', root, '确认本步', None, view.setup_view['review']['token'])
            self.assertEqual((opened.setup_view['stage'], opened.setup_view['project']), ('environment', project))
            model.assert_not_called()

    def test_discard_creation_survives_session_change_and_restart(self):
        self.model()
        existing = self.power_project('20261204', 'already-saved')
        directory = self.adapter._context(existing).root
        self.command('close', existing)
        root = self.command('workspace_chat_new', '', 'native').selected
        for phrase in ('这个项目不建了', '放弃新建', '20261204 不要了'):
            with self.subTest(phrase=phrase):
                view = self.ask(root, '新建挂测项目', self.action('setup', fields={
                    'create': {'name': '20261204', 'directory': str(self.root)}}))
                self.assertIsNotNone(view.setup_view['review'])
                discarded = self.command('workspace_chat_send', root, phrase)
                self.assertIsNone(discarded.setup_view)
                self.assertEqual(discarded.messages[-1].text, '已放弃新建项目「20261204」。')
                self.assertFalse(self.adapter._service.projects.opened)
                self.assertTrue(directory.is_dir())
                self.assertEqual([p['project_id'] for p in self.adapter._service.recent], [existing])
        self.command('workspace_chat_new', '', 'native')
        self.assertIsNone(self.command('workspace_chat_select', root).setup_view)
        self.close()
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(self.source, directory=self.root / 'workspace')
        self.wait(0, 'ready')
        self.assertIsNone(self.command('workspace_chat_select', root).setup_view)
        fresh = self.ask(root, '从头准备开关机挂测', self.action('setup'))
        self.assertEqual(json.loads(fresh.setup_view['draft']), {})

    def test_unavailable_recent_project_can_be_reselected(self):
        self.model()
        missing = self.power_project('旧位置', 'gone')
        path = self.adapter._context(missing).root
        other = self.power_project('可用项目', 'available')
        self.command('close', missing)
        path.rename(self.root / 'moved')
        root = self.command('workspace_chat_new', '', 'native').selected
        self.ask(root, '从头准备开关机挂测', self.action('setup'))
        failed = self.command('workspace_chat_send', root, '旧位置')
        self.assertIsNone(failed.setup_view['review'])
        self.assertIn('找不到「旧位置」的项目文件', failed.messages[-1].text)
        retry = self.command('workspace_chat_send', root, '可用项目')
        self.assertEqual(json.loads(retry.setup_view['draft']), {'open': other})
        self.assertIsNotNone(retry.setup_view['review'])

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
            self.assertIn('模型回复意外中断', view.messages[-1].text)
            view = send_and_wait('保存到我的测试目录')
            self.assertEqual(json.loads(view.setup_view['draft']), {'create': {
                'name': '自然语言项目', 'directory': str(self.root)}})
            self.assertIn('确认本步', view.setup_view['prompt'])
