"""Opt-in Qt peer mode. Only the owning project creates sessions and business jobs."""
import json
import os
from pathlib import Path
import threading

from src.core.project_peer_transport import ProjectPeerTransport
from src.models.remote_gateway import identifier
from src.services.project_peer_router import ProjectPeerRouter
from src.services.project_peer_platforms import PeerPlatforms
from src.services.project_peer_store import PeerPlatformStore, validate_peer_scopes
from src.services.remote_instance_identity import RemoteInstanceIdentity
from src.services.workspace_gateway import WorkspaceGatewayBridge


class ProjectPeerRuntime:

    def __init__(self, workspace, path):
        value = path if isinstance(path, dict) else json.loads(Path(path).read_text(encoding='utf-8-sig'))
        validate_peer_scopes(value['scopes'])
        channels, capabilities = value['channel_ids'], value['capability_ids']
        if (not isinstance(channels, list) or not channels or any(type(v) is not int or not 1 <= v <= 16 for v in channels)
                or not isinstance(capabilities, list) or not capabilities or
                any(not isinstance(v, str) or not v.strip() for v in capabilities)):
            raise ValueError('须明确本机允许的通道和能力')
        if type(value['vpn']) is not bool or not isinstance(value['platforms'], list) or not value['platforms']:
            raise ValueError('请核对 VPN 和接入平台')
        if type(value['port']) is not int or not 1 <= value['port'] <= 65535:
            raise ValueError('请核对本机监听端口')
        if any(p not in ('dingtalk', 'feishu') for p in value['platforms']):
            raise ValueError('平台须为钉钉或飞书')
        peers = {}
        for item in value['peers']:
            peer_id = identifier(item['instance_id'])
            key = item['local_key'] if isinstance(path, dict) else os.environ.get(item['key_env'], '')
            if peer_id in peers or len(key) < 32 or any(p['key'] == key for p in peers.values()):
                raise ValueError('须为每个可信对端配置独立的至少32字符密钥')
            tls = item.get('tls', False)
            if type(tls) is not bool or type(item['port']) is not int or not 1 <= item['port'] <= 65535:
                raise ValueError('对端端口或 TLS 选项无效')
            peers[peer_id] = dict(host=item['host'], port=item['port'], key=key, tls=tls)
        configs = {}
        for platform in value['platforms']:
            cfg = workspace.platform_config(platform).load()
            if cfg.get('enabled') or not cfg.get('corp') or not cfg.get('group'):
                raise ValueError('请先保存机器人群绑定并停用直接接入')
            configs[platform] = dict(cfg, enabled=True, group_enabled=True,
                                     p2p_enabled=platform == 'feishu' and value.get('feishu_private') is True)
        for scope in value['scopes']:
            cfg = configs.get(scope['platform'], {})
            robot_key = 'app_id' if scope['platform'] == 'feishu' else 'robot_code'
            private = scope['chat_type'] == 'p2p'
            if (scope['robot'] != cfg.get(robot_key) or scope['corp'] != cfg.get('corp')
                    or (private and not cfg.get('p2p_enabled'))
                    or (not private and scope['chat'] != cfg.get('group'))):
                raise ValueError('项目允许范围须对应本机已绑定的机器人、企业和群')
        self.identity = RemoteInstanceIdentity(workspace.source_root, slot=value.get('slot', 1))
        self.bridge = self.router = self.transport = self.platforms = self.store = None
        self.shutdown_thread = None
        self.stop_presence = threading.Event()
        self.announcer = None
        self.started = False
        self.emit = workspace.emit
        try:
            if identifier(value['instance_id']) != self.identity.instance_id or self.identity.instance_id in peers:
                raise ValueError('配置的本机/对端 ID 与本机槽位不符')
            self.bridge = WorkspaceGatewayBridge(workspace, self.identity, value)
            readers = [item['instance_id'] for item in value['peers'] if item.get('host_inventory') is True]
            self.router = ProjectPeerRouter(self.identity, peers, self.bridge, value['scopes'], self.emit, host_readers=readers)
            if isinstance(path, dict):
                from src.services.qt_peer_settings import _read, settings_path
                if settings_path(workspace).exists():
                    self.router.full_access_config = lambda: _read(workspace)
            else:
                self.router.full_access_config = lambda: json.loads(Path(path).read_text(encoding='utf-8-sig'))
            self.transport = ProjectPeerTransport(self.identity.instance_id, peers, (value['host'], value['port']),
                vpn=value['vpn'], dispatch=self.router.rpc, certificate=value.get('certificate'), private_key=value.get('private_key'))
            self.router.computer = value.get('alias') or self.router.computer
            self.router.call_peer = self.transport.call
            self.store = PeerPlatformStore(self.identity.directory / 'peer_platform')
            self.platforms = PeerPlatforms(self.store, configs, self.router, self.emit)
            self.transport.start()
            self.platforms.start()
            self.started = True
            self.announcer = threading.Thread(target=self._announce, name='project-peer-directory', daemon=True)
            self.announcer.start()
            self.emit('[项目路由] 已启动，实例 ' + self.identity.instance_id)
        except BaseException:
            self.close()
            raise

    def _announce(self):
        while not self.stop_presence.is_set():
            packet = self.router.presence()
            for peer in self.router.peers:
                if self.stop_presence.is_set():
                    break
                try:
                    self.transport.call(peer, packet)
                except Exception:
                    continue
            self.stop_presence.wait(5)

    def _shutdown(self):
        self.stop_presence.set()
        if self.announcer and self.announcer.ident is not None:
            self.announcer.join()
        if self.platforms:
            self.platforms.stop.set()
            self.platforms.close()
            # Queued network calls and platform callbacks still own the stores.
            if self.platforms.worker and self.platforms.worker.ident is not None:
                self.platforms.worker.join()
            for transport in self.platforms.transports:
                while not transport.idle:
                    threading.Event().wait(.1)
            for lease in self.platforms.leases:
                lease.close()
            self.platforms.leases.clear()
        if self.transport:
            self.transport.close()
            if self.router and self.started:
                for peer in self.router.peers:
                    try:
                        self.router.announce_departure(peer)
                    except Exception:
                        self.emit('[项目路由] 对端未确认实例退出 ' + peer)

    def begin_close(self):
        if self.shutdown_thread is None:
            if self.bridge:
                self.bridge.set_enabled(False)
            self.shutdown_thread = threading.Thread(target=self._shutdown, name='project-peers-close', daemon=True)
            self.shutdown_thread.start()

    @property
    def idle(self):
        return self.shutdown_thread is None or not self.shutdown_thread.is_alive()

    def close(self):
        self.begin_close()
        self.shutdown_thread.join()
        if self.bridge:
            self.bridge.close()
        if self.router:
            self.router.close()
        if self.store:
            self.store.close()
        self.identity.close()

