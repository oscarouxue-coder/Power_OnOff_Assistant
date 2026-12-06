import tempfile
import time
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.models.ai_actions import ActionAssessment
from src.models.ai_permissions import ASK, AUTO, FULL
from src.services.workspace_public_tools import PublicRequest, WorkspacePublicTools, public_request, read_temporary_endpoint
from src.services.workspace_resources import WorkspaceResources
from src.services.workspace_serial_handoff import PortOwner, port_owner, request_stop
from src.utils.ai_redaction import DiagnosticRedactor


MODULE = 'src.services.workspace_public_tools.'


class PublicConnectionTests(unittest.TestCase):
    def setUp(self):
        self.resources = Mock()
        self.resources.serial_managers.return_value = ()
        self.chat = Mock()
        self.chat.permission.return_value = (FULL, 'rev1')
        self.chat.redactor = DiagnosticRedactor()
        self.chat.host._service.resources = self.resources
        self.tools = WorkspacePublicTools(self.chat)
        self.addCleanup(self.tools.close)
        self.nic = dict(name='vlan101', guid='1234', up=True, addresses=[('192.168.1.20', 24)])
        self.interfaces = self.enter_patch('adapters_ipv4', return_value=[self.nic])
        self.socket = self.enter_patch('open_bound_telnet_socket')
        self.session = '1' * 32

    def enter_patch(self, name, **kwargs):
        p = patch(MODULE + name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def send(self, text):
        self.assertTrue(self.tools.handle(self.session, text))
        limit = time.monotonic() + 3
        while self.session in self.tools.active and time.monotonic() < limit:
            self.tools.poll()
            time.sleep(.001)
        self.assertNotIn(self.session, self.tools.active)
        return self.chat._message.call_args.args[2]

    def test_explicit_endpoint_and_actual_socket_lifecycle(self):
        self.assertIsNone(public_request('我怎么打开 COM5？'))
        self.assertIsNone(public_request('先别打开 COM5'))
        self.assertIsNone(public_request('Telnet 192.168.1.1 然后扫描网段'))
        self.assertIn('Telnet 已连接', self.send('Telnet 连接 192.168.1.1 源IP 192.168.1.20'))
        self.socket.assert_called_once_with('192.168.1.20', '192.168.1.1', 23, 5)
        self.send('用 Telnet 连 192.168.1.1')
        self.socket.assert_called_once()
        self.socket.return_value.recv.return_value = b'login:'
        self.assertIn('login:', self.send('读取当前连接输出'))
        self.assertIn('已断开', self.send('关闭当前连接'))
        self.socket.return_value.close.assert_called_once()
        self.resources.release.assert_called_once()

    def test_ambiguous_source_and_occupied_adapter_never_open(self):
        self.interfaces.return_value = [self.nic, dict(self.nic, name='vlan102', guid='2222')]
        self.assertIn('明确唯一', self.send('telnet 192.168.1.1'))
        self.interfaces.return_value = [self.nic]
        self.resources.acquire.side_effect = ValueError('项目A占用')
        self.assertIn('项目A占用', self.send('telnet 192.168.1.1'))
        self.assertEqual(self.chat._message.call_args.kwargs['operation_state'], 'failed')
        self.socket.assert_not_called()

    def test_switching_temporary_devices_keeps_previous_connection_on_failure(self):
        first, second = Mock(), Mock()
        self.socket.side_effect = (first, OSError('连接失败'), second)
        self.send('Telnet 连接 192.168.1.1')
        self.assertIn('连接失败', self.send('Telnet 连接 192.168.1.2'))
        first.close.assert_not_called()
        first.recv.return_value = b'first device'
        self.assertIn('first device', self.send('读取当前连接输出'))
        self.assertIn('192.168.1.2', self.send('Telnet 连接 192.168.1.2'))
        first.close.assert_called_once()
        second.recv.return_value = b'second device'
        self.assertIn('second device', self.send('读取当前连接输出'))
        self.send('关闭当前连接')
        second.close.assert_called_once()

    def test_approval_freezes_endpoint_and_cannot_be_replayed(self):
        self.chat.permission.return_value = (ASK, 'rev2')
        self.send('telnet 192.168.1.1')
        self.assertEqual(self.chat._message.call_args.kwargs['operation_state'], 'waiting_approval')
        token = self.tools.pending[self.session][0]
        self.socket.assert_not_called()
        self.interfaces.return_value = [dict(self.nic, guid='changed')]
        self.assertIn('发生变化', self.send('批准连接 ' + token))
        self.assertIn('已失效', self.send('批准连接 ' + token))
        self.socket.assert_not_called()

    def test_auto_review_and_revocation_while_waiting(self):
        self.chat.permission.return_value = (AUTO, 'rev1')
        with patch.object(self.tools, '_review', return_value=ActionAssessment('unknown', '需人工核对')):
            self.assertIn('需人工核对', self.send('telnet 192.168.1.1'))
        token = self.tools.pending[self.session][0]
        self.chat.permission.return_value = (FULL, 'rev2')
        self.assertIn('已失效', self.send('批准连接 ' + token))
        self.socket.assert_not_called()
        self.chat.permission.return_value = (AUTO, 'rev3')
        with patch.object(self.tools, '_review', return_value=ActionAssessment('ordinary', '仅连接')):
            self.assertIn('Telnet 已连接', self.send('telnet 192.168.1.1'))

    def test_borrow_existing_serial_read_only_without_second_reader(self):
        manager = Mock()
        manager.diagnostic_state.return_value = {'opened_in_program': True}
        serial = manager.passive_session.return_value
        serial.cursor.return_value = 5020
        serial.peek_since.return_value = '已接收样机日志'
        self.resources.serial_managers.return_value = (manager,)
        self.assertIn('复用原串口', self.send('打开串口 COM5'))
        self.assertIn('已接收样机日志', self.send('读取当前串口输出'))
        serial.peek_since.assert_called_once_with(924)
        self.send('关闭当前连接')
        manager.acquire_control.assert_not_called()
        manager.release.assert_not_called()
        self.resources.acquire.assert_not_called()

    def test_temporary_serial_releases_only_its_own_monitor(self):
        self.enter_patch('list_serial_port_names', return_value=['COM5'])
        manager = self.enter_patch('SerialSessionManager').return_value
        self.assertIn('COM5 已打开', self.send('打开 COM5'))
        owner, settings = manager.acquire_monitor.call_args.args
        self.assertEqual(settings.port, 'COM5')
        self.tools.close_session(self.session)
        manager.release.assert_called_once_with(owner, 'COM5')

    def test_model_request_cannot_substitute_a_target_or_approve_a_connection(self):
        fields = dict(operation='telnet.connect', target='192.168.1.11')
        for text in ('连接 192.168.1.110', '如何连接 192.168.1.11', '不要连接 192.168.1.11'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.tools.handle_model(self.session, text, fields, 'req')
        with self.assertRaises(ValueError):
            self.tools.handle_model(self.session, '批准连接', dict(operation='approve'), 'req')
        self.socket.assert_not_called()

    def test_host_inventory_never_substitutes_local_computer_for_peer(self):
        peer = self.chat.host._service.peer_runtime.router
        peer.host_inventory_for_peer.side_effect = ValueError('目标电脑未开放')
        with patch(MODULE + 'host_inventory') as inventory:
            self.assertIn('目标电脑未开放', self.send('电脑 台架B 查看网卡和串口'))
            inventory.assert_not_called()
        peer.host_inventory_for_peer.assert_called_once_with('台架B')

    def test_approval_for_an_old_target_does_not_replace_new_selection(self):
        self.chat.permission.return_value = (ASK, 'rev2')
        self.send('telnet 192.168.1.1')
        token = self.tools.pending[self.session][0]
        self.tools.leave_target(self.session)
        self.chat.store.update_chat.reset_mock()
        self.assertIn('Telnet 已连接', self.send('批准连接 ' + token))
        self.socket.assert_called_once()
        self.chat.store.update_chat.assert_not_called()

    def test_saving_a_reply_freezes_the_content_before_approval(self):
        self.chat.permission.return_value = (ASK, 'rev2')
        previous = SimpleNamespace(role='assistant', kind='text', created='today', text='原始结果')
        self.chat._history.return_value = [previous]
        self.send('把上一条结果保存为 A.txt')
        token = self.tools.pending[self.session][0]
        previous.text = '新项目结果'
        with patch('src.services.workspace_chat_files.save_result_file', return_value='A.txt') as save:
            self.assertIn('报告已保存', self.send('批准保存 ' + token))
        save.assert_called_once_with(self.chat.host._service, 'A.txt', '原始结果')

    def test_remote_connection_revalidates_owner_and_closes_before_return(self):
        workspace = self.chat.host._service
        workspace.maintenance.active = False
        request = PublicRequest('telnet_open', '192.168.1.1', '192.168.1.20')
        with self.assertRaisesRegex(ValueError, '授权已撤回'):
            read_temporary_endpoint(workspace, request, lambda: False)
        self.socket.assert_not_called()
        with self.assertRaisesRegex(ValueError, '授权已撤回'):
            read_temporary_endpoint(workspace, request, Mock(side_effect=[True, True, True, False]))
        self.socket.return_value.close.assert_called_once()
        self.resources.release.assert_called_once()
        self.socket.return_value.sendall.assert_not_called()

    def test_specific_stop_waits_for_the_original_job_before_opening(self):
        owner = PortOwner('project-a', 'a' * 32, 'COM5')
        self.enter_patch('list_serial_port_names', return_value=['COM5'])
        manager = self.enter_patch('SerialSessionManager').return_value
        self.assertIsNone(public_request('怎么停止占用 COM5 的挂测再打开串口'))
        with (patch(MODULE + 'handoff.port_owner', return_value=owner) as resolve,
              patch(MODULE + 'handoff.request_stop') as stop,
              patch(MODULE + 'handoff.finished', return_value=False) as finished):
            self.assertIn('安全停止', self.send('停止占用 COM5 的挂测再打开串口'))
            stop.assert_called_once_with(self.chat.host, owner)
            with self.assertRaisesRegex(ValueError, '正在等待'):
                self.send('停止占用 COM5 的挂测再打开串口')
            manager.acquire_monitor.assert_not_called()
            finished.return_value = True
            self.tools.next_wait_check = 0
            self.tools.poll()
            self.tools.active[self.session][0].result(timeout=2)
            self.tools.poll()
            manager.acquire_monitor.assert_called_once()
            resolve.assert_called_once_with(self.chat.host, 'COM5')
            stop.assert_called_once()

    def test_target_change_cancels_waiting_port_open(self):
        owner = PortOwner('project-a', 'a' * 32, 'COM5')
        self.tools.waiting[self.session, 'token'] = (owner, self.chat.permission(), 0, {'workspace_request_id': 'original'})
        self.tools.leave_target(self.session)
        self.tools.poll()
        self.assertFalse(self.tools.waiting)
        self.assertEqual(self.chat._message.call_args.kwargs['workspace_request_id'], 'original')
        self.assertFalse(self.tools.active)
        self.assertIn('当前目标已切换', self.chat._message.call_args.args[2])

    def test_empty_file_and_terminal_control_sequences_produce_readable_receipts(self):
        with patch('src.services.workspace_chat_files.read_result_file', return_value=''):
            self.assertIn('空文件', self.send('读取测试日志 A.log'))
        self.send('Telnet 连接 192.168.1.1')
        self.socket.return_value.recv.return_value = b'\x1b[32mready\x1b[0m\r\npassword=example12345'
        receipt = self.send('读取当前连接输出')
        self.assertIn('ready', receipt)
        self.assertNotIn('\x1b', receipt)
        self.assertNotIn('example12345', receipt)

    def test_stop_resolves_a_single_actual_lease_and_never_an_unrelated_job(self):
        job = 'b' * 32
        lease = SimpleNamespace(resource_key='serial:com5', owner_id=job, project_id='A', state='held')
        self.resources.lease_entries.return_value = [lease]
        execution = Mock()
        execution.resume.series_jobs = set()
        jobs = execution.capabilities.jobs
        jobs.lock = threading.RLock()
        jobs._row.return_value = {'state': 'running', 'capability_id': 'aging.start'}
        self.chat.host._executions = {'A': execution}
        owner = port_owner(self.chat.host, 'COM5')
        self.assertEqual(owner, PortOwner('A', job, 'COM5'))
        self.resources.lease_entries.return_value = []
        with self.assertRaisesRegex(ValueError, '占用已变化'):
            request_stop(self.chat.host, owner)
        execution.stop.assert_not_called()
        jobs.cancel.assert_not_called()

    def test_temporary_lease_after_crash_has_no_project_to_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            leases = WorkspaceResources(directory)
            try:
                group = 'a' * 32 + ':public-chat-' + self.session
                with leases.fence.db:
                    leases.fence.db.execute("INSERT INTO fence(resource, owner, state) VALUES(?,?,'active')",
                                            ('adapter:fake-unit-test-only', group))
                leases.recovery_context = Mock(side_effect=AssertionError('project lookup'))
                leases.recover_stale('a-project', ('adapter:fake-unit-test-only',), strict=True)
                self.assertFalse(leases.fence.db.execute('SELECT 1 FROM fence WHERE owner=?', (group,)).fetchone())
                leases.recovery_context.assert_not_called()
            finally:
                leases.close()
