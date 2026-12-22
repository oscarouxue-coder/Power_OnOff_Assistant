"""Native assistant intent boundaries using the existing offline project fixtures."""
from types import SimpleNamespace
from unittest.mock import patch
import json
import unittest

import test_qt_workspace_chat as workspace
import test_qt_global_project_access as access
from line_check_assistant.test_item_config_store import TelnetSettings
from qt_execution_fakes import configure_project
from src.models.qt_ai_chat import WorkspaceChatRoute
from src.services.chat_business_inputs import PASSWORD_REPLY, reply_control
from src.services.qt_workspace_chat import explicit_power_start


class LaunchIntentTests(unittest.TestCase):
    def setUp(self):
        self.chat = workspace.WorkspaceChatTests()
        self.addCleanup(self.chat.doCleanups)
        self.chat.setUp()
        self.chat.model()
        self.project = self.chat.power_project('供电试验', 'intent')
        service = self.chat.adapter
        configure_project(service._service, service._context(self.project), (1, 7))
        service._publish()
        route = self.chat.command('workspace_chat_new', self.project, 'native')
        self.root = route.root
        self.chat.command('workspace_chat_set_permission', self.root, route.workspace_view.permission_revision, 'full_access')
        self.agent = service._ai_chats[self.project]
        self.execution = service._execution(service._context(self.project))

    def test_bad_model_launch_cannot_promote_readiness_or_polite_request(self):
        with patch.object(self.agent, 'start_global_power', return_value='job-id') as start, patch.object(
                self.execution, 'power_configuration_status', return_value='核对了配置') as check:
            for text in ('现在能启动挂测吗？', '现在可以启动开关机挂测吗？', '能不能开始挂测？',
                         '可以开始挂测吗？', '先别执行，看看还缺什么'):
                with self.subTest(text=text):
                    self.assertFalse(explicit_power_start(text, self.execution.context.identity))
                    view = self.chat.ask(self.root, text, self.chat.action('power_preview'))
                    if isinstance(view, WorkspaceChatRoute):  # A bound readiness skill can display the project panel.
                        self.assertFalse(view.power_preview)
                        self.assertFalse(view.forward_text)
                        view = view.workspace_view
                    self.assertIn('核对了配置', view.messages[-1].text)
                    self.assertIsNone(view.setup_view)
            self.assertEqual(check.call_count, 5)
            text = '可以帮我执行挂测吗？'
            self.assertFalse(explicit_power_start(text, self.execution.context.identity))
            preview = self.chat.ask(self.root, text, self.chat.action('power_preview'))
            self.assertTrue(preview.power_preview)
            self.assertEqual(preview.power_channels, (1, 7))
            start.assert_not_called()
            text = '请立即启动挂测'
            result = self.chat.ask(self.root, text, self.chat.action('power_preview'))
            self.assertFalse(result.power_preview)
            start.assert_called_once()
            self.assertEqual(start.call_args.args[-2:], ((1, 7), text))

    def test_conditional_question_cannot_open_setup_with_an_empty_project(self):
        project = self.chat.power_project('待接线', 'empty')
        route = self.chat.command('workspace_chat_new', project, 'native')
        with patch.object(self.chat.adapter._workspace_chat, '_start_setup') as setup:
            result = self.chat.ask(route.root, '现在能启动挂测吗？', self.chat.action('power_preview'))
            self.assertIsNone(result.setup_view)
            setup.assert_not_called()


class PendingInputIntentTests(unittest.TestCase):
    def setUp(self):
        self.ctx = access.GlobalProjectAccessTests()
        self.addCleanup(self.ctx.doCleanups)
        self.ctx.setUp()
        self.module = access.fixture.version_fixture.MODULE
        self.manager = self.ctx.service.business_inputs

    def open_request(self, login):
        loader = patch(self.module + 'TestItemConfigStore.load', return_value=SimpleNamespace(telnet=login))
        self.addCleanup(loader.stop)
        loader.start()
        self.device = patch(self.module + 'query_device_project_info',
                            return_value=access.fixture.version_fixture.DeviceProjectInfo('v', 't', 'offline'))
        self.addCleanup(self.device.stop)
        self.read = self.device.start()
        self.ctx.native._send(self.ctx.root, '查询 DUT01 软件版本')
        self.ctx.service.jobs.join()
        req = self.manager.pending(self.ctx.root)
        self.assertIsNotNone(req)
        return req

    def test_asking_another_question_pauses_and_explicit_password_resumes_once(self):
        req = self.open_request(TelnetSettings(password=''))
        self.assertTrue(req.wants_password)
        self.assertTrue(self.manager.local(req.root, '这是普通文字'))
        self.assertTrue(self.manager.local(req.root, '密码是什么？'))
        self.assertFalse(req.overrides)
        text = '先别查了，看看挂测进度'
        self.assertTrue(reply_control(text))
        self.assertFalse(self.manager.local(req.root, text))
        self.assertTrue(req.paused)
        self.assertFalse(req.wants_password)
        self.assertTrue(self.manager.local(req.root, '密码=obsolete'))
        self.assertFalse(req.overrides)
        self.read.assert_not_called()
        self.ctx.store.update_chat(req.session, capability_turn='intervening-read')
        self.assertTrue(self.manager.local(req.root, '恢复原任务'))
        self.assertTrue(req.wants_password)
        secret = 'private-fixture 密码=literal, 记住到当前项目 '
        packet = f'/补参 {req.token} ' + PASSWORD_REPLY + json.dumps(secret)
        self.assertTrue(self.manager.local(req.root, packet))
        self.ctx._wait_version_result()
        self.assertTrue(self.manager.local(req.root, packet))
        self.read.assert_called_once()
        self.assertEqual(self.read.call_args.args[0].telnet.password, secret)
        self.assertFalse(req.remember)
        self.assertNotIn('private-fixture', str((self.ctx.store.chat_items(req.session), self.ctx.store.actions(req.session),
                                                 self.ctx.requests, self.ctx.logs)))

    def test_username_cannot_absorb_a_question_or_unlabelled_text(self):
        req = self.open_request(TelnetSettings(user=''))
        self.assertTrue(self.manager.local(req.root, '普通文字'))
        self.assertEqual(req.overrides, {})
        self.assertFalse(self.manager.local(req.root, '为什么需要补充资料？'))
        self.assertTrue(req.paused)
        self.assertTrue(self.manager.local(req.root, '取消原任务'))
        self.assertIsNone(self.manager.pending(req.root))
        self.read.assert_not_called()

    def test_resume_cannot_bypass_a_revoked_grant(self):
        req = self.open_request(TelnetSettings(password=''))
        self.assertTrue(self.manager.local(req.root, '暂时搁置'))
        self.assertTrue(req.paused)
        self.ctx.permission[:] = [access.ASK, 'revoked']
        self.assertTrue(self.manager.local(req.root, '继续原任务'))
        self.assertIsNone(self.manager.pending(req.root))
        self.read.assert_not_called()

    def test_changing_the_request_discards_the_old_ticket(self):
        req = self.open_request(TelnetSettings(password=''))
        self.assertFalse(self.manager.local(req.root, '改查 DUT02 软件版本'))
        self.assertIsNone(self.manager.pending(req.root))
        self.assertTrue(self.manager.local(req.root, f'/补参 {req.token} 密码=stale'))
        self.read.assert_not_called()
