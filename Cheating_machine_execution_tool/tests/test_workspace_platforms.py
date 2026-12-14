import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.services.workspace_platforms import WorkspacePlatformPool, PooledLease


class FakeTransport:
    starts = 0

    def __init__(self, *args, **kwargs):
        self.idle = False

    def start(self):
        type(self).starts += 1

    def begin_close(self):
        self.idle = True


class FakeRemote:
    def __init__(self):
        self.stop_event = threading.Event()
        self.binding_code = ''
        self.tokens = {}
        self.messages, self.replies = [], []
        self.logs = []
        self.emit = self.logs.append
        self.mailbox = SimpleNamespace(request_status=lambda _: '项目收件箱已处理')
        self.config = dict(enabled=True, robot_code='bot', group='group', corp='corp')

    def receive(self, data, bot_id=''):
        self.messages.append(data)

    def reply(self, message, text):
        self.replies.append((message.id, text))

    def _allowed(self, message):
        return message.robot == 'client' and message.corp == 'corp'


def message(identifier, text):
    return dict(conversationType='2', isInAtList=True, msgtype='text', msgId=identifier,
                conversationId='group', senderCorpId='corp', senderId='member', robotCode='bot', text=dict(content=text))


class WorkspacePlatformsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        FakeTransport.starts = 0
        self.projects = SimpleNamespace(lock=threading.RLock(), opened={
            'a': SimpleNamespace(identity=SimpleNamespace(name='项目 A', project_id='a')),
            'b': SimpleNamespace(identity=SimpleNamespace(name='项目 B', project_id='b'))})
        self.allowed = {'a', 'b'}
        self.pool = WorkspacePlatformPool('dingtalk', self.temporary.name, self.projects,
            transport_factory=FakeTransport, lease_factory=PooledLease, allowed=lambda: self.allowed)
        self.addCleanup(self.close)
        self.a, self.b = FakeRemote(), FakeRemote()
        for key, remote in (('a', self.a), ('b', self.b)):
            self.pool.factory(key)('client', 'simulated-secret', remote.receive, lambda text: None).start()

    def close(self):
        self.pool.begin_close()
        self.pool.close()

    def test_two_projects_share_one_transport(self):
        self.assertEqual(FakeTransport.starts, 1)

    def test_reenable_waits_for_closing_sdk_before_registering_new_recipient(self):
        previous = self.pool.transport
        previous.stop = threading.Event()
        previous.begin_close = previous.stop.set
        for listener in tuple(self.pool.members.values()):
            listener.begin_close()
        recipient = self.pool.factory('a')('client', 'simulated-secret', self.a.receive, lambda text: None)
        with self.assertRaisesRegex(RuntimeError, '正在退出'):
            recipient.start()
        self.assertFalse(self.pool.members)
        previous.idle = True
        recipient.start()
        self.assertIsNot(self.pool.transport, previous)
        self.assertIs(self.pool.members['a'], recipient)

    def test_no_project_selection_never_executes(self):
        self.pool.receive(message('1', '查询版本'))
        self.assertFalse(self.a.messages or self.b.messages)
        self.assertIn('选择项目', self.a.replies[0][1])
        self.assertIn('切换项目 项目 A', self.a.replies[0][1])

    def test_single_eligible_project_is_per_request_and_never_replays(self):
        self.allowed.remove('b')
        for mid, text in (('1', '你好'), ('1', '你好'), ('2', '项目列表'), ('3', '项目 b 查询版本'),
                          ('4', '切换项目 未知'), ('5', '项目 B 查询版本'), ('6', '批准 UNKNOWN'),
                          ('stop', '停止'), ('status', '状态')):
            self.pool.receive(message(mid, text))
        self.assertEqual([m['msgId'] for m in self.a.messages], ['1'])
        self.assertFalse(self.b.messages)
        self.assertFalse(self.pool.db.execute('SELECT * FROM selected').fetchall())
        self.assertEqual(self.a.logs.count('本次消息已自动匹配唯一可用项目：项目 A'), 1)
        self.assertEqual(self.pool.db.execute('SELECT message_id FROM latest').fetchone(), ('1',))
        self.allowed.add('b')
        self.pool.receive(message('7', '继续'))
        self.assertEqual(len(self.a.messages), 1)
        self.assertIn('选择项目', self.a.replies[-1][1])

    def test_withdrawn_or_closed_selection_never_falls_through_to_remaining_project(self):
        self.pool.receive(message('select', '切换项目 项目 B'))
        self.allowed.remove('b')
        self.pool.receive(message('revoked', '继续'))
        self.allowed.add('b')
        self.projects.opened.pop('b')
        self.pool.receive(message('closed', '继续'))
        self.assertFalse(self.a.messages or self.b.messages)
        self.assertIn('选择项目', self.a.replies[-1][1])
        self.assertNotIn('项目 B', self.a.replies[-1][1])

    def test_feishu_group_and_private_auto_route_only_current_message(self):
        from test_feishu_remote import incoming
        pool = WorkspacePlatformPool('feishu', self.temporary.name, self.projects,
            transport_factory=FakeTransport, lease_factory=PooledLease, allowed=lambda: self.allowed)
        try:
            pool.factory('a')('client', 'secret', self.a.receive, lambda text: None).start()
            for kind in ('group', 'p2p'):
                event = incoming('你好', kind=kind, identifier=kind, tenant='corp', app='client')
                pool.receive(event, 'bot1')
                pool.receive(event, 'bot1')
            self.assertEqual([m['event']['message']['chat_type'] for m in self.a.messages], ['group', 'p2p'])
            self.assertFalse(pool.db.execute('SELECT * FROM selected').fetchall())
        finally:
            pool.begin_close()
            pool.close()

    def test_switch_routes_new_messages_without_replaying_old_message(self):
        for identifier, text in (('1', '切换项目 a'), ('2', '查询版本'), ('3', '切换项目 b'), ('4', '查询版本')):
            self.pool.receive(message(identifier, text))
        self.pool.receive(message('2', '查询版本'))
        self.assertEqual([m['msgId'] for m in self.a.messages], ['2'])
        self.assertEqual([m['msgId'] for m in self.b.messages], ['4'])

    def test_global_history_follows_member_and_rechecks_original_projects(self):
        roots = []
        for project, remote in [('a', self.a), ('b', self.b)]:
            data = message(project, '项目 ' + project + ' 旧问题')
            self.pool.receive(data)
            parsed = self.pool._parse(data, '')
            roots.append(self.pool.register_turn(project, parsed, 'session-' + project, 0))
            source = dict(kind='dingtalk', robot='bot', corp='corp', group='group', sender='member')
            remote.store = SimpleNamespace(chat=lambda _: dict(source=source),
                chat_items=lambda _, name=project: [dict(role='user', text='问题' + name),
                                                     dict(role='assistant', text='结果' + name)])
        self.assertEqual(*roots)
        self.pool.receive(message('history', '会话历史'))
        for name, remote in [('a', self.a), ('b', self.b)]:
            self.assertIn('结果' + name, remote.replies[-1][1])
            self.assertIn(roots[0], remote.replies[-1][1])
        self.allowed.remove('a')
        self.pool.receive(message('history2', '会话历史'))
        self.assertEqual(len(self.a.replies), 1)
        self.assertIn('结果b', self.b.replies[-1][1])
        self.pool.receive(dict(message('other', '会话历史'), senderId='other'))
        self.assertIn('暂无可访问', self.b.replies[-1][1])

    def test_new_platform_root_starts_fresh_from_a_legacy_session_without_root_id(self):
        from src.models.remote_gateway import RemotePrincipal
        from src.services.ai_session_router import dispatch_remote
        parsed = self.pool._parse(message('turn', '继续'), '')
        first_root = RemotePrincipal.from_message('dingtalk', parsed).conversation_id
        fresh = []
        def route(_text, _profile, **kwargs):
            fresh.append(kwargs['fresh'])
            return dict(identifier='old', notice='完成')
        router = SimpleNamespace(current=lambda _: 'old', send=route)
        self.a.conversation = SimpleNamespace(router=router, diagnostic=SimpleNamespace(profile=None))
        self.a.store = SimpleNamespace(chat=lambda _: dict(id='old', scope='general', target=None))
        self.a.reply = lambda *args: None
        self.a.global_message_root = lambda _: first_root
        dispatch_remote(self.a, parsed, '问题', '', 'dingtalk', lambda: True)
        self.a.global_message_root = lambda _: 'new-operator-thread'
        dispatch_remote(self.a, parsed, '问题', '', 'dingtalk', lambda: True)
        self.assertEqual(fresh, [False, True])

    def test_member_confirms_business_permission_for_same_chat_across_projects(self):
        from src.models.remote_gateway import RemotePrincipal
        alice = RemotePrincipal('dingtalk', 'bot', 'corp', 'group', 'group', 'member')
        self.pool.receive(message('denied', '会话权限 完全访问'))
        self.assertIn('机主尚未', self.a.replies[-1][1])
        self.pool.allows_full = lambda principal: principal == alice
        self.pool.receive(message('request', '会话权限 完全访问'))
        token = self.pool.permissions.get(alice)[3]
        self.pool.receive(dict(message('stolen', '确认完全访问 ' + token), senderId='other'))
        self.assertIsNone(self.pool.permissions.business_permission(alice, True))
        self.pool.receive(message('confirm', '确认完全访问 ' + token))
        self.pool.receive(message('select-b', '切换项目 b'))
        self.assertEqual(self.pool.permissions.business_permission(alice, True)['mode'], 'full_access')
        self.assertEqual(self.pool.permissions.business_permission(alice, False)['mode'], 'ask')
        self.pool.receive(message('ask', '会话权限 请求批准'))
        self.assertEqual(self.pool.permissions.business_permission(alice, True)['mode'], 'ask')
        self.pool.receive(message('before-rotation', '项目 b 查版本'))
        self.pool.receive(message('fresh', '新会话'))
        self.assertNotEqual(self.pool.permissions.thread(alice)[1], alice.conversation_id)
        self.assertIsNone(self.pool.permissions.business_permission(alice, True))
        self.assertEqual(self.pool.message_root(alice, 'before-rotation'), alice.conversation_id)

    def test_direct_computer_reads_require_exact_owner_grant_and_member_confirmation(self):
        calls = []
        allowed = ['host.inventory', 'COM7', '192.168.1.20>192.168.1.1']
        self.pool.device_keys = lambda p: allowed if p.member == 'member' else ()
        def read(key, guard):
            self.assertTrue(guard())
            calls.append(key)
            return '模拟只读结果'
        self.pool.read_device = read
        self.pool.receive(message('list', '电脑 本机 查看网卡和串口'))
        self.assertEqual(calls, ['host.inventory'])
        self.pool.receive(message('deny', '电脑 本机 读取临时串口 COM8'))
        self.assertIn('尚未', self.a.replies[-1][1])
        self.pool.receive(message('serial', '电脑 本机 读取临时串口 COM7'))
        code = self.a.replies[-1][1].split('确认只读连接 ')[-1].split('”')[0]
        self.pool.receive(dict(message('other-confirm', '确认只读连接 ' + code), senderId='someone'))
        self.assertEqual(calls, ['host.inventory'])
        self.pool.receive(message('confirm', '确认只读连接 ' + code))
        self.assertEqual(calls[-1], 'COM7')
        self.pool.receive(message('telnet', '电脑 本机 检查 Telnet 192.168.1.1 源IP 192.168.1.20'))
        token = self.a.replies[-1][1].split('确认只读连接 ')[-1].split('”')[0]
        allowed.clear()
        self.pool.receive(message('revoked', '确认只读连接 ' + token))
        self.assertEqual(calls, ['host.inventory', 'COM7'])

    def _machine_observer(self, kind, cfg, rule):
        from src.services.qt_direct_platforms import QtDirectPlatforms
        from src.services.qt_peer_settings import settings_path
        empty = SimpleNamespace(lock=threading.RLock(), opened={})
        directory = Path(self.temporary.name) / ('empty-' + kind)
        pool = WorkspacePlatformPool(kind, directory, empty, transport_factory=FakeTransport,
                                     lease_factory=PooledLease, allowed=lambda: ())
        work = SimpleNamespace(directory=directory, projects=empty, remote_projects=set(), platforms={kind: pool},
            peer_runtime=None, remote_access_error='', maintenance=SimpleNamespace(active=False),
            platform_config=lambda platform: SimpleNamespace(load=lambda: cfg if platform == kind else {'enabled': False}),
            synchronize_platforms=lambda: None, emit=lambda _: None)
        direct = QtDirectPlatforms(work, lambda ctx: self.fail('电脑级请求不能创建项目'), lambda _: False)
        self.addCleanup(pool.close)
        def close():
            limit = time.monotonic() + 2
            while not direct.close_project() and time.monotonic() < limit:
                time.sleep(.02)
            pool.begin_close()
        self.addCleanup(close)
        settings_path(work).write_text(json.dumps(dict(remote_device_access={kind: rule})), encoding='utf-8')
        return direct, pool, empty

    def test_enabled_workspace_robot_serves_trusted_machine_member_with_zero_projects(self):
        cfg = dict(enabled=True, client_id='client', client_secret='opaque-test', robot_code='bot',
                   corp='corp', group='group', webhook='fake-webhook')
        rule = dict(robot='bot', corp='corp', chat='group', members=dict(group=dict(member=['host.inventory'])))
        direct, pool, empty = self._machine_observer('dingtalk', cfg, rule)
        seen = threading.Event()
        outgoing = []
        def record(_webhook, _secret, content, **_):
            outgoing.append(content)
            seen.set()
        with patch('src.core.dingtalk_robot.send_text', side_effect=record), patch(
                'src.services.workspace_public_tools.host_inventory', return_value='模拟清单\nopaque-test\n<凭据已隐藏>') as probe:
            direct.refresh()
            self.assertFalse(direct.active or empty.opened)
            self.assertFalse(outgoing)
            pool.receive(dict(message('outsider', '电脑 本机 查看网卡和串口'), senderId='else'))
            pool.receive(message('authorized', '电脑 本机 查看网卡和串口'))
            self.assertTrue(seen.wait(3))
            probe.assert_called_once_with()
            self.assertIn('模拟清单', outgoing[0])
            self.assertNotIn('opaque-test', outgoing[0])
            self.assertNotIn('已隐藏', outgoing[0])
            seen.clear()
            pool.receive(message('unavailable-project', '项目 A 查版本'))
            self.assertTrue(seen.wait(3))
            self.assertIn('本机电脑', outgoing[-1])
            probe.assert_called_once_with()
            self.assertFalse(direct.active or empty.opened)

    def test_enabled_feishu_private_robot_serves_only_authorized_member_without_project(self):
        cfg = dict(enabled=True, app_id='app', app_secret='fixture', group_enabled=True, p2p_enabled=True,
                   corp='tenant', group='group')
        rule = dict(robot='app', corp='tenant', chat='group', members=dict(p2p=dict(alice=['host.inventory'])))
        direct, pool, empty = self._machine_observer('feishu', cfg, rule)
        def event(kind, chat_id, member):
            return dict(header=dict(event_type='im.message.receive_v1', app_id='app', tenant_key='tenant'),
                event=dict(sender=dict(sender_type='user', tenant_key='tenant', sender_id=dict(open_id=member)),
                    message=dict(message_type='text', chat_type=kind, message_id=member + kind, chat_id=chat_id,
                    content=json.dumps(dict(text='电脑 本机 查看网卡和串口')), mentions=[dict(key='@bot', id=dict(open_id='bot'))])))
        sent = threading.Event()
        with patch('src.core.feishu_client.FeishuApi.send_post', side_effect=lambda *args, **_: sent.set()) as post, patch(
                'src.services.workspace_public_tools.host_inventory', return_value='测试机清单') as probe:
            direct.refresh()
            pool.receive(event('group', 'group', 'alice'), 'bot')
            pool.receive(event('p2p', 'wrong', 'bob'), 'bot')
            pool.receive(event('p2p', 'private', 'alice'), 'bot')
            self.assertTrue(sent.wait(3))
            self.assertEqual(post.call_args.args[0], 'private')
            self.assertIn('测试机清单', str(post.call_args.args[1]))
            probe.assert_called_once()
            self.assertFalse(direct.active or empty.opened)

    def test_approval_after_switch_returns_to_original_project(self):
        self.a.tokens['TOKEN-A'] = dict(session='original')
        self.pool.receive(message('1', '切换项目 b'))
        self.pool.receive(message('2', '批准 TOKEN-A'))
        self.assertEqual(self.a.messages[0]['text']['content'], '批准 TOKEN-A')
        self.assertFalse(self.b.messages)

    def test_explicit_project_message_strips_only_routing_prefix(self):
        self.pool.receive(message('1', '项目 a 查询通道1版本'))
        self.assertEqual(self.a.messages[0]['text']['content'], '查询通道1版本')

    def test_named_question_and_receipt_do_not_change_selection(self):
        for mid, question in (('1', '项目 项目 A'), ('2', '项目 B 临时查版本'), ('3', '查我上一条请求'),
                              ('4', '查我上一条请求'), ('5', '继续查')):
            self.pool.receive(message(mid, question))
        self.assertEqual([m['text']['content'] for m in self.a.messages], ['继续查'])
        self.assertEqual([m['text']['content'] for m in self.b.messages], ['临时查版本'])
        self.assertEqual(self.b.replies[0][1], self.b.replies[1][1])
        self.assertIn('请求 2', self.b.replies[0][1])
        self.pool.receive(message('invalid-switch', '切换项目 b 额外内容'))
        self.pool.receive(message('unknown-project', '项目C 查版本'))
        self.assertEqual(len(self.a.messages), 1)
        self.assertEqual(len(self.b.messages), 1)
        other = message('6', '查我上一条请求')
        other['senderId'] = 'other'
        self.pool.receive(other)
        self.assertIn('没有可访问', self.a.replies[-1][1])

    def test_removed_project_is_not_executed_or_listed(self):
        self.allowed.remove('a')
        self.pool.receive(message('1', '项目 a 查询版本'))
        self.assertFalse(self.a.messages or self.b.messages)
        self.assertNotIn('项目 A', self.b.replies[0][1])

    def test_untrusted_group_does_not_receive_project_listing(self):
        value = message('1', '项目列表')
        value['conversationId'] = 'other-group'
        self.pool.receive(value)
        self.assertFalse(self.a.messages or self.b.messages or self.a.replies or self.b.replies)

    def test_duplicate_names_require_explicit_id(self):
        self.projects.opened['b'].identity.name = '项目 A'
        self.projects.opened['b'].root = Path('private-parent') / '二号工作区'
        self.pool.receive(message('1', '切换项目 项目 A'))
        self.assertFalse(self.a.messages or self.b.messages)
        self.assertIn('选择项目', self.a.replies[0][1])
        self.assertIn('文件夹 二号工作区', self.a.replies[0][1])
        self.assertNotIn('private-parent', self.a.replies[0][1])
        self.pool.receive(message('2', '切换项目 b'))
        self.pool.receive(message('3', '你好'))
        self.assertEqual([m['msgId'] for m in self.b.messages], ['3'])

    def test_feishu_direct_message_project_routing(self):
        pool = WorkspacePlatformPool('feishu', Path(self.temporary.name) / 'feishu', self.projects,
            transport_factory=FakeTransport, lease_factory=PooledLease, allowed=lambda: self.allowed)
        try:
            pool.factory('a')('client', 'secret', self.a.receive, lambda text: None).start()
            value = dict(header=dict(event_type='im.message.receive_v1', app_id='client', tenant_key='corp'),
                event=dict(sender=dict(sender_type='user', tenant_key='corp', sender_id=dict(open_id='member')),
                           message=dict(message_type='text', chat_type='p2p', message_id='fs1', chat_id='chat',
                                        content=json.dumps(dict(text='项目 a 查询版本')))))
            pool.receive(value, 'bot')
            self.assertEqual(json.loads(self.a.messages[0]['event']['message']['content'])['text'], '查询版本')
        finally:
            pool.begin_close()
            pool.close()


if __name__ == '__main__':
    unittest.main()
