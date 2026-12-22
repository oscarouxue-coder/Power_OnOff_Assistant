"""Workspace-local network selection for Feishu application notifications only."""
from pathlib import Path
import json
import threading
from weakref import WeakSet

from src.models.capabilities import fingerprint
from src.services.project_store import atomic_json


MODES = {'auto': '自动直连', 'fixed': '指定网卡直连', 'system': '跟随系统网络'}


def _excluded(workspace):
    """Include reservations of other projects/processes as well as saved DUT wiring."""
    from line_check_assistant.config_store import ChannelConfigStore
    result = set()
    for lease in workspace.resources.lease_entries():
        kind, _, value = lease.resource_key.partition(':')
        if lease.resource_key == 'wifi:host':
            result.add('wifi:host')
        elif kind in ('adapter', 'wifi'):
            result.add(value)
    for project in tuple(workspace.projects.opened.copy().values()):
        path = project.saved_root / 'Auto_power_on_off_tool/config/network_card_ip.ini'
        for row in ChannelConfigStore(path).load():
            if row.enabled:
                result.update((row.vlan_name, row.adapter_alias.split(' [', 1)[0],
                               row.network_card_ip, row.factory_bind_ip))
    return tuple(value.strip() for value in result if value.strip())


def _read(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return dict(mode='auto', guid='')
    except (OSError, ValueError):
        raise ValueError('飞书通知网络设置读取失败，请检查配置文件。') from None
    if (not isinstance(data, dict) or not isinstance(data.get('mode'), str) or data['mode'] not in MODES
            or not isinstance(data.get('guid'), str) or bool(data['guid']) != (data['mode'] == 'fixed')):
        raise ValueError('飞书通知网络设置无效，请检查配置文件。')
    return dict(mode=data['mode'], guid=data['guid'])


class NotificationNetwork:
    """Shared display status. Credentials and notification bodies stay out of this store."""
    def __init__(self, directory, excluded=lambda: ()):
        self.path = Path(directory) / 'feishu_notification_network.json'
        self.excluded = excluded
        self.lock = threading.RLock()
        self.services = WeakSet()
        self.actual = ''
        self.adapters = []

    def register(self, service):
        with self.lock:
            self.services.add(service)

    def cancel_automatic(self):
        with self.lock:
            services = tuple(self.services)
        for service in services:
            service.set_auto_blocked(True)

    def request(self, stop, emit, *, guard=lambda: True):
        from src.core.feishu_network import DirectRequester
        config = _read(self.path)
        if config['mode'] == 'system':
            emit('跟随系统网络')
            with self.lock:
                self.actual = MODES['system']
            return None
        return DirectRequester(config['mode'], config['guid'], stop, emit, excluded=self.excluded, guard=guard)

    def record(self, requester):
        if requester is not None and requester.adapter:
            adapter = requester.adapter
            with self.lock:
                self.actual = f"{adapter['name']}（{adapter['ip']}）"

    def view(self, enumerate_adapters):
        from src.core.feishu_network import list_adapters
        error = ''
        if enumerate_adapters:
            try:
                rows = list_adapters(threading.Event(), self.excluded())
            except Exception:
                rows = []
                error = '物理网卡查询失败，请检查网卡及测试占用后重试。'
            with self.lock:
                self.adapters = [dict(row) for row in rows]
        with self.lock:
            config = _read(self.path)
            services = tuple(self.services)
            result = dict(config, revision=fingerprint(config), actual=self.actual or '尚未发送',
                          adapters=[dict(row) for row in self.adapters], error=error)
        result['pending'] = sum(service.pending_retries for service in services)
        return result

    def save(self, revision, mode, guid):
        from src.core.feishu_network import FeishuNetworkError, verify_adapter
        if (not isinstance(mode, str) or mode not in MODES or not isinstance(guid, str)
                or bool(guid) != (mode == 'fixed')):
            raise ValueError('请选择有效的通知网络出口。')
        with self.lock:
            if fingerprint(_read(self.path)) != revision:
                raise ValueError('通知网络设置已变化，请重新打开后再保存。')
            if mode == 'fixed':
                row = next((a for a in self.adapters if a['guid'] == guid), None)
                if not row:
                    raise ValueError('指定网卡已变化，请重新打开后再选择。')
                try:
                    verify_adapter(row, self.excluded())
                except FeishuNetworkError as error:
                    raise ValueError(str(error)) from None
            atomic_json(self.path, dict(mode=mode, guid=guid))
        return self.view(False)


def read_settings(workspace, *, enumerate_adapters=True):
    return workspace.feishu_notification_network.view(enumerate_adapters)


def save_settings(workspace, revision, mode, guid):
    return workspace.feishu_notification_network.save(revision, mode, guid)


def workspace_network(workspace):
    return NotificationNetwork(workspace.directory / 'platforms', lambda: _excluded(workspace))
