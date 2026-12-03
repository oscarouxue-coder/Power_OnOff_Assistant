"""Operator settings, local DPAPI storage and cross-machine reachability in isolation."""
import json
import os
import socket
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from src.services.qt_peer_settings import diagnose, edit_settings, save_settings, startup_settings


class PeerSettingsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        env = patch.dict(os.environ, LOCALAPPDATA=str(root))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('DUTPILOT_PROJECT_PEERS', None)
        self.config = dict(enabled=False, group_enabled=False, app_id='app', group='group', corp='tenant')
        self.work = SimpleNamespace(directory=root, source_root=root, peer_runtime=None, remote_access_error='',
            remote_projects={'one'}, projects=SimpleNamespace(opened={'one': SimpleNamespace(identity=SimpleNamespace(name='A'))}),
            platforms={'feishu': SimpleNamespace(idle=True)}, platform_config=lambda kind: SimpleNamespace(load=lambda: self.config))
        self.secret = uuid.uuid4().hex
        self.view = edit_settings(self.work, 'feishu')
        self.draft = dict(self.view, host='127.0.0.1', enabled=True, vpn=True, members=['member'],
                          private_enabled=True, private_members=['alice'], private_projects=['one'],
                          peers=[dict(instance_id=str(uuid.uuid4()), host='127.0.0.2', port=18762, tls=False, key=self.secret)])

    def test_save_restart_preserve_secret_and_disable(self):
        save_settings(self.work, 'feishu', self.view['revision'], self.draft)
        path = self.work.directory / 'project_peer_settings.json'
        self.assertNotIn(self.secret, path.read_text(encoding='utf-8'))
        cfg, source = startup_settings(self.work)
        self.assertEqual((cfg['peers'][0]['local_key'], source), (self.secret, 'Qt 设置'))
        self.assertEqual(cfg['scopes'][-1]['projects'], ['one'])
        reopened = edit_settings(self.work, 'feishu')
        self.assertNotIn(self.secret, repr(reopened))
        save_settings(self.work, 'feishu', reopened['revision'], reopened)
        cfg, _ = startup_settings(self.work)
        self.assertEqual(cfg['peers'][0]['local_key'], self.secret)
        with patch.dict(os.environ, DUTPILOT_PROJECT_PEERS='external.json'):
            self.assertEqual(startup_settings(self.work), ('external.json', '环境变量'))
        reopened = edit_settings(self.work, 'feishu')
        save_settings(self.work, 'feishu', reopened['revision'], dict(reopened, enabled=False))
        self.assertIsNone(startup_settings(self.work)[0])

    def test_invalid_private_grant_does_not_persist(self):
        for update in (dict(private_members=['*']), dict(private_projects=['other']), dict(channels=[17])):
            with self.assertRaises(ValueError):
                save_settings(self.work, 'feishu', self.view['revision'], dict(self.draft, **update))
        self.assertIsNone(startup_settings(self.work)[0])

    def test_direct_member_grants_saved_without_peers_and_exactly_revoked(self):
        from src.models.remote_gateway import RemotePrincipal
        from src.services.qt_peer_settings import _read
        from src.services.remote_endpoint_grants import member_keys, permits_endpoint
        from src.services.platform_chat_permissions import permits_full
        cfg = self.work.platform_config('feishu').load()
        person = RemotePrincipal('feishu', cfg['app_id'], cfg['corp'], 'group', cfg['group'], 'alice')
        draft = dict(self.view, enabled=False, full_group_members=['alice'],
                     device_rules='群 alice 清单, com5, 192.168.1.20>192.168.1.1')
        save_settings(self.work, 'feishu', self.view['revision'], draft)
        saved = _read(self.work)
        self.assertTrue(permits_full(saved, person))
        self.assertEqual(member_keys(saved, person), ('host.inventory', 'COM5', '192.168.1.20>192.168.1.1'))
        view = edit_settings(self.work, 'feishu')
        for invalid in ('群 * COM5', '群 alice COM*', '群 alice 10.0.0.1/24>10.0.0.3'):
            with self.assertRaises(ValueError):
                save_settings(self.work, 'feishu', view['revision'], dict(view, device_rules=invalid))
        save_settings(self.work, 'feishu', view['revision'], dict(view, device_rules='', temporary_group_members=['alice']))
        keys = member_keys(_read(self.work), person)
        self.assertTrue(permits_endpoint(keys, 'COM27'))
        self.assertTrue(permits_endpoint(keys, '192.168.1.20>192.168.1.1'))
        self.assertFalse(permits_endpoint(keys, 'host.inventory'))
        self.assertFalse(permits_endpoint(keys, '192.168.1.0/24'))
        view = edit_settings(self.work, 'feishu')
        save_settings(self.work, 'feishu', view['revision'], dict(view, device_rules='', full_group_members=[], temporary_group_members=[]))
        self.assertFalse(member_keys(_read(self.work), person))
        self.assertFalse(permits_full(_read(self.work), person))

    def test_two_qt_configs_restart_and_deliver_private_message_only_at_owner(self):
        from src.services.project_peer_runtime import ProjectPeerRuntime
        from test_project_peer_routing import VersionInbox

        project = str(uuid.uuid4())
        machines = []
        for name in ('A', 'B'):
            directory = self.work.directory / name
            directory.mkdir()
            context = SimpleNamespace(identity=SimpleNamespace(project_id=project, name='测试项目'),
                                      config_dir=directory, history=directory)
            opened = {project: context} if name == 'B' else {}
            work = SimpleNamespace(directory=directory, source_root=directory, peer_runtime=None, recent=[],
                                   projects=SimpleNamespace(opened=opened), remote_projects=set(opened),
                                   platform_config=self.work.platform_config, remote_access_error='', emit=lambda _: None)
            probe = socket.socket()
            self.addCleanup(probe.close)
            probe.bind(('127.0.0.1', 0))
            machines.append((work, edit_settings(work, 'feishu'), probe))

        with patch('src.services.project_peer_runtime.PeerPlatforms.start'):
            ports = [probe.getsockname()[1] for _, _, probe in machines]
            for index, (work, view, probe) in enumerate(machines):
                _, other, _ = machines[1 - index]
                other_port = ports[1 - index]
                probe.close()
                form = dict(view, enabled=True, alias='测试机' + 'AB'[index], host='127.0.0.1', port=ports[index],
                            vpn=True, members=['group-member'], private_enabled=True,
                            private_members=['alice'] if index else [], private_projects=[project] if index else [],
                            peers=[dict(instance_id=other['instance_id'], host='127.0.0.1', port=other_port,
                                        tls=False, key=self.secret)])
                save_settings(work, 'feishu', view['revision'], form)
                config, _ = startup_settings(work)
                runtime = ProjectPeerRuntime(work, config)
                work.peer_runtime = runtime
                self.addCleanup(runtime.close)
        receiver, owner = [w.peer_runtime for w, _, _ in machines]
        bridge = owner.bridge
        bridge.bridge_factory = VersionInbox
        bridge.attach(SimpleNamespace(conversation='测试项目'), bridge.workspace.projects.opened[project])
        self.assertIn('测试项目 · 就绪', diagnose(machines[0][0], 'feishu', ''))
        event = dict(header=dict(event_type='im.message.receive_v1', app_id='app', tenant_key='tenant'),
                     event=dict(sender=dict(sender_type='user', tenant_key='tenant', sender_id=dict(open_id='alice')),
                                message=dict(message_type='text', chat_type='p2p', chat_id='private-chat',
                                             message_id='private-1', create_time=str(int(time.time() * 1000) + 1),
                                             content=json.dumps(dict(text='测试项目 查版本')))))
        sent = []
        for runtime in (receiver, owner):
            runtime.platforms.senders['feishu'] = lambda person, body, _: sent.append((person.chat, body))
            runtime.platforms.receive_feishu(event, 'bot')
        for runtime in (receiver, owner):
            runtime.platforms.collect_results()
            runtime.platforms.send_one()
        self.assertFalse(receiver.router.deliveries())
        self.assertEqual(bridge.bridges[project].sessions, ['查版本'])
        self.assertEqual({chat for chat, _ in sent}, {'private-chat'})
        self.assertEqual(sum('测试机B' in body and '版本 测试项目' in body for _, body in sent), 1)

    def test_check_reports_no_connection_and_no_local_grant(self):
        detail = diagnose(self.work, 'feishu', 'other')
        self.assertIn('仅本机', detail)
        self.assertIn('尚未授权', detail)
