"""Exercise Qt adapter messages and the native project job with simulated DUT replies."""
import time
import unittest
from unittest.mock import patch

import test_qt_workspace_chat as workspace
from qt_execution_fakes import configure_project
from src.models.qt_ai_chat import WorkspaceChatRoute
from src.services.device_project_info_service import DeviceProjectInfo


QUERY = '帮我查询这个项目两台样机的软件版本，看看有没有不一致的'
RETRY = '只重试失败的'


class WorkspaceVersionTaskTests(unittest.TestCase):
    def setUp(self):
        self.f = workspace.WorkspaceChatTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.f.model()
        self.adapter = self.f.adapter
        self.command = self.f.command
        self.project = self.make_project('甲组', 'one', (1, 7))
        self.calls = []
        fake = patch('src.services.capability_device_services.query_device_project_info', side_effect=self.device)
        fake.start()
        self.addCleanup(fake.stop)

    def make_project(self, name, folder, channels):
        project = self.f.power_project(name, folder)
        configure_project(self.adapter._service, self.adapter._context(project), channels)
        self.adapter._publish()
        return project

    def device(self, request, emit):
        number = int(request.bind_ip.split('.')[-1])
        self.calls.append(number)
        if number == 7 and self.calls.count(7) == 1:
            raise TimeoutError('模拟版本读取超时')
        return DeviceProjectInfo(f'V-{number}', f'T-{number}', 'offline')

    def start(self, project):
        route = self.command('workspace_chat_new', project, 'native')
        view = route.workspace_view if isinstance(route, WorkspaceChatRoute) else route
        self.root = view.selected
        self.command('workspace_chat_set_permission', self.root, view.permission_revision, 'full_access')
        self.session = route.project_view.selected if project else None

    def handoff(self, route, text):
        self.assertIsInstance(route, WorkspaceChatRoute)
        self.assertEqual((route.root, route.project, route.forward_text), (self.root, self.project, text))
        if self.session:
            self.assertEqual(route.project_view.selected, self.session)
        self.session = route.project_view.selected
        self.assertTrue(route.operation_request_id)
        self.assertFalse(route.power_preview)
        # The UI passes the very same session, original wording, and captured model.
        self.command('ai_chat_send', route.project, self.session, route.forward_text, route.forward_profile)
        self.command('workspace_chat_feedback', self.root, route.operation_request_id, '已转交项目会话。', 'handed_off')
        record = self.adapter._workspace_chat._request_record(self.root, route.operation_request_id)
        self.assertEqual(record.get('operation_state'), 'handed_off')
        self.assertEqual(record['text'], '已转交项目会话。')
        self.assertIsNone(record['context_usage'])

    def result(self, expected):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            self.command('ai_chat_poll', self.project)
            update = self.command('workspace_chat_poll')
            view = update.workspace_view if isinstance(update, WorkspaceChatRoute) else update
            texts = [m.text for m in view.messages if m.role == 'assistant']
            if any(expected in text for text in texts):
                return view
            time.sleep(.05)
        self.fail((self.calls, texts[-6:]))

    def test_workspace_request_then_project_panel_retry_uses_same_receipts(self):
        self.start('')
        self.handoff(self.command('workspace_chat_send', self.root, QUERY), QUERY)
        self.result('已核实 1/2 台')
        self.assertEqual(self.calls, [1, 7])
        self.handoff(self.command('workspace_chat_project_send', self.project, self.session, RETRY, None), RETRY)
        view = self.result('重试后汇总 · 已核实 2/2 台 · 版本不一致')
        self.assertEqual(self.calls, [1, 7, 7])
        reply = next(m.text for m in view.messages if '重试后汇总' in m.text)
        self.assertIn('DUT01 的软件版本是 V-1', reply)
        self.assertIn('DUT07 的软件版本是 V-7', reply)
        for question in (QUERY, RETRY):
            self.assertEqual(sum(m.role == 'user' and m.text == question for m in view.messages), 1)

    def test_bound_project_then_workspace_retry_excludes_other_projects(self):
        other = self.make_project('乙组', 'two', (2, 8))
        self.start(self.project)
        self.handoff(self.command('workspace_chat_project_send', self.project, self.session, QUERY, None), QUERY)
        self.result('已核实 1/2 台')
        self.handoff(self.command('workspace_chat_send', self.root, RETRY), RETRY)
        self.result('重试后汇总 · 已核实 2/2 台 · 版本不一致')
        self.assertEqual(self.calls, [1, 7, 7])
        self.assertNotIn(other, self.adapter._workspace_chat._row(self.root)['links'])

    def test_ambiguous_project_never_chooses_by_device_count(self):
        self.make_project('乙组', 'two', (2,))
        self.start('')
        view = self.command('workspace_chat_send', self.root, QUERY)
        self.assertNotIsInstance(view, WorkspaceChatRoute)
        self.assertIn('甲组', view.messages[-1].text)
        self.assertIn('乙组', view.messages[-1].text)
        self.assertEqual(self.calls, [])
        choices = self.adapter._workspace_chat._row(self.root)['pending_project_choices']
        index = choices.index(self.project) + 1
        route = self.f.ask(self.root, '选择项目 甲组', self.f.action('select_candidate', choice=index))
        self.handoff(route, QUERY)
        self.result('已核实 1/2 台')
        self.assertEqual(self.calls, [1, 7])

    def test_cancelled_handoff_is_visible_without_dispatch(self):
        self.start(self.project)
        route = self.command('workspace_chat_send', self.root, QUERY)
        self.command('workspace_chat_feedback', self.root, route.operation_request_id,
                     '项目或会话已切换，本次操作尚未提交。', 'not_started')
        record = self.adapter._workspace_chat._request_record(self.root, route.operation_request_id)
        self.assertEqual(record.get('operation_state'), 'not_started')
        view = self.command('workspace_chat_poll')
        self.assertTrue(any(m.reply_id == route.operation_request_id and '尚未提交' in m.text for m in view.messages))
        self.assertEqual(self.calls, [])
        self.assertFalse(self.adapter._execution(self.adapter._context(self.project)).capabilities.jobs.operator_summaries())
