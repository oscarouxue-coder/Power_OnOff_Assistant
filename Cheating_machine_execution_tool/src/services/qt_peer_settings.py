"""Local operator settings for authenticated project peers; edits apply on next boot."""
import base64
import json
import os
from pathlib import Path
import ssl
import sys

from src.models.project_review import InputRequired
from src.core.ai_credentials import WindowsCredentialCipher
from src.core.project_peer_transport import require_protected_endpoint
from src.models.remote_gateway import digest, identifier
from src.services.project_peer_store import validate_peer_scopes
from src.services.project_route_selection import computer_name
from src.services.project_store import atomic_json
from src.services.remote_instance_identity import RemoteInstanceIdentity
from src.services.remote_endpoint_grants import endpoint_key, member_rules_text, parse_member_rules


def settings_path(workspace):
    return Path(workspace.directory) / 'project_peer_settings.json'


def _read(workspace):
    path = settings_path(workspace)
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def startup_settings(workspace):
    external = os.environ.get('DUTPILOT_PROJECT_PEERS')
    if external:
        cli = any(arg == '--project-peers' or arg.startswith('--project-peers=') for arg in sys.argv[1:])
        return external, '命令行' if cli else '环境变量'
    saved = _read(workspace)
    if not saved.get('enabled'):
        if saved.get('alias'):
            for pool in workspace.platforms.values():
                pool.computer = saved['alias']
        return None, 'Qt 设置'
    for peer in saved['peers']:
        peer['local_key'] = WindowsCredentialCipher().decrypt(base64.b64decode(peer.pop('protected_key')),
                                                              peer['instance_id'])
    return saved, 'Qt 设置'


def _local_identity(workspace):
    runtime = workspace.peer_runtime
    if runtime:
        return runtime.identity.instance_id, runtime.identity.slot
    identity = RemoteInstanceIdentity(workspace.source_root, slot=1)
    try:
        return identity.instance_id, identity.slot
    finally:
        identity.close()


def _revision(workspace, saved, kind):
    config = workspace.platform_config(kind).load()
    binding = [config.get(k) for k in ('app_id', 'client_id', 'robot_code', 'corp', 'group', 'enabled')]
    return digest((saved, kind, binding, sorted(workspace.remote_projects)))


def edit_settings(workspace, kind):
    saved = _read(workspace)
    local, slot = _local_identity(workspace)
    scopes = [s for s in saved.get('scopes', []) if s['platform'] == kind]
    group = next((s for s in scopes if s['chat_type'] == 'group'), {})
    private = next((s for s in scopes if s['chat_type'] == 'p2p'), {})
    full = saved.get('remote_full_access', {}).get(kind, {})
    device = saved.get('remote_device_access', {}).get(kind, {})
    return dict(revision=_revision(workspace, saved, kind), instance_id=local, slot=slot, enabled=saved.get('enabled', False),
                host=saved.get('host', ''), port=saved.get('port', 18762), alias=saved.get('alias', computer_name()),
                vpn=saved.get('vpn', False), certificate=saved.get('certificate', ''), private_key=saved.get('private_key', ''),
                peers=[{k: v for k, v in peer.items() if k != 'protected_key'} for peer in saved.get('peers', [])],
                members=group.get('members', []), group_inventory=group.get('host_inventory', False),
                private_inventory=private.get('host_inventory', False), channels=saved.get('channel_ids', [1]),
                full_group_members=full.get('group_members', []), full_private_members=full.get('p2p', []),
                device_rules=member_rules_text(device.get('members', {})),
                temporary_group_members=device.get('temporary', {}).get('group', []),
                temporary_private_members=device.get('temporary', {}).get('p2p', []),
                capabilities=saved.get('capability_ids', ['device.version']),
                private_enabled=kind == 'feishu' and saved.get('feishu_private', False),
                private_members=private.get('members', []), private_projects=private.get('projects', []),
                projects=[(k, workspace.projects.opened[k].identity.name if k in workspace.projects.opened else '已关闭项目')
                          for k in sorted(workspace.remote_projects)])


def _port(value):
    try:
        number = int(value)
        if 1 <= number <= 65535:
            return number
    except (TypeError, ValueError):
        pass
    raise ValueError('端口须为 1 至 65535')


def save_settings(workspace, kind, revision, draft):
    old = _read(workspace)
    if _revision(workspace, old, kind) != revision:
        raise ValueError('设置已变化，请重新打开后核对')
    group_full, private_full = draft.get('full_group_members', []), draft.get('full_private_members', [])
    temporary_group = draft.get('temporary_group_members', [])
    temporary_private = draft.get('temporary_private_members', []) if kind == 'feishu' else []
    if any(not isinstance(members, list) or any(not isinstance(m, str) or not m.strip() or m == '*'
            for m in members) for members in (group_full, private_full, temporary_group, temporary_private)):
        raise ValueError('会话和临时设备访问须逐个指定真实成员 ID')
    cfg = workspace.platform_config(kind).load()
    if (group_full or private_full) and (not cfg.get('corp') or not cfg.get('group')):
        raise ValueError('请先确认平台企业和群绑定，再指定完全访问成员')
    rules = dict(old.get('remote_full_access', {}))
    rules[kind] = dict(robot=cfg.get('app_id' if kind == 'feishu' else 'robot_code'), corp=cfg.get('corp'),
        group=cfg.get('group'), group_members=group_full, p2p=private_full if kind == 'feishu' else [])
    device_members = parse_member_rules(draft.get('device_rules', ''), kind)
    if (device_members or temporary_group or temporary_private) and (not cfg.get('corp') or not cfg.get('group')):
        raise ValueError('请先确认平台企业和群绑定，再授权设备查询')
    devices = dict(old.get('remote_device_access', {}))
    devices[kind] = dict(robot=rules[kind]['robot'], corp=cfg.get('corp'), chat=cfg.get('group'), members=device_members,
                         temporary=dict(group=temporary_group, p2p=temporary_private))
    old = dict(old, remote_full_access=rules, remote_device_access=devices)
    if not draft['enabled']:
        atomic_json(settings_path(workspace), dict(old, enabled=False))
        return
    local, slot = _local_identity(workspace)
    if local != draft['instance_id']:
        raise ValueError('本机身份已变化，请重新打开')
    value = dict(old, enabled=True, slot=slot, instance_id=local, alias=draft['alias'].strip() or computer_name(),
                 host=draft['host'].strip(), port=_port(draft['port']), vpn=draft['vpn'],
                 certificate=draft['certificate'].strip(), private_key=draft['private_key'].strip())
    if bool(value['certificate']) != bool(value['private_key']):
        raise ValueError('请同时填写本机证书和私钥路径')
    if value['certificate']:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(value['certificate'], value['private_key'])
    require_protected_endpoint(value['host'], bool(value['certificate']), value['vpn'])
    previous = {p['instance_id']: p for p in old.get('peers', [])}
    peers, keys = {}, set()
    cipher = WindowsCredentialCipher()
    for item in draft['peers']:
        peer = identifier(item['instance_id'].strip())
        if peer == local or peer in peers:
            raise ValueError('对端身份重复或与本机相同')
        host = item['host'].strip()
        require_protected_endpoint(host, item['tls'], value['vpn'])
        if not host:
            raise InputRequired('请填写对端地址')
        secret = item.get('key', '')
        protected = previous.get(peer, {}).get('protected_key')
        if not secret and protected:
            secret = cipher.decrypt(base64.b64decode(protected), peer)
        if len(secret) < 32 or secret in keys:
            raise ValueError('每个对端须使用独立的至少 32 字符密钥')
        keys.add(secret)
        read_endpoints = [endpoint_key(v) for v in item.get('read_endpoints', ())]
        if 'host.inventory' in read_endpoints:
            raise ValueError('授权对端查看设备清单请使用“可查本机网卡和串口”')
        peers[peer] = dict(instance_id=peer, host=host, port=_port(item['port']), tls=item['tls'],
                           host_inventory=item.get('host_inventory') is True,
                           temporary_devices=item.get('temporary_devices') is True,
                           read_endpoints=read_endpoints,
                           protected_key=base64.b64encode(cipher.encrypt(secret, peer)).decode('ascii'))
    if not peers or not value['host']:
        raise InputRequired('请填写本机监听地址并添加测试电脑')
    value['peers'] = list(peers.values())
    config = workspace.platform_config(kind).load()
    if config['enabled'] or not config.get('group') or not config.get('corp'):
        raise ValueError('请先绑定群、停用该平台普通直连')
    identity = dict(platform=kind, robot=config['app_id' if kind == 'feishu' else 'robot_code'], corp=config['corp'])
    scopes = [s for s in old.get('scopes', []) if s['platform'] != kind]
    scopes.append(dict(identity, chat_type='group', chat=config['group'], members=draft['members'],
                       host_inventory=draft.get('group_inventory') is True))
    if kind == 'feishu':
        value['feishu_private'] = draft['private_enabled']
        if draft['private_enabled'] and (draft['private_members'] or draft['private_projects']):
            if not set(draft['private_projects']) <= workspace.remote_projects:
                raise ValueError('请先在本机授权远程可访问项目')
            scopes.append(dict(identity, chat_type='p2p', chat='*', members=draft['private_members'],
                               projects=draft['private_projects'], host_inventory=draft.get('private_inventory') is True))
    validate_peer_scopes(scopes)
    try:
        channels = [int(c) for c in draft['channels']]
    except (TypeError, ValueError):
        raise InputRequired('通道请填写 1 至 16 的整数，多个通道用逗号分隔') from None
    if not channels or not all(1 <= c <= 16 for c in channels) or not draft['capabilities']:
        raise ValueError('请明确允许的通道（1 至 16）和业务能力 ID')
    value.update(scopes=scopes, platforms=sorted({s['platform'] for s in scopes}),
                 channel_ids=channels, capability_ids=draft['capabilities'])
    atomic_json(settings_path(workspace), value)


def direct_switches(kind, cfg):
    if kind == 'feishu':
        return {'群聊直连': cfg.get('group_enabled', cfg['enabled']), '单聊直连': cfg.get('p2p_enabled', False)}
    return {'群聊直连': cfg['enabled']}


def connection_summary(workspace, kind, cfg=None):
    runtime = workspace.peer_runtime
    if workspace.remote_access_error:
        return '项目路由启动失败 · ' + workspace.remote_access_error
    if runtime:
        config = runtime.platforms.configs.get(kind, {})
        entries = '群聊' + ('、飞书私聊' if config.get('p2p_enabled') else '') if config else '平台未启用'
        state = runtime.platforms.connection_status.get(kind, '尚未确认连接')
        return f'跨电脑项目 · {entries} · {state}'
    pool = workspace.platforms[kind]
    if cfg is None:
        cfg = workspace.platform_config(kind).load()
    switches = direct_switches(kind, cfg)
    entries = ['仅本机项目']
    if kind == 'feishu' and not any(switches.values()):
        entries.append('直连已停用')
    else:
        entries.extend(name + ('已启用' if active else '已停用') for name, active in switches.items())
    if kind == 'feishu':
        entries.append('挂测通知' + ('已启用' if cfg.get('push_enabled') else '已停用'))
    if any(switches.values()):
        entries.append(getattr(pool, 'connection_status', '') or '尚未确认连接')
    return ' · '.join(entries)


def diagnose(workspace, kind, project):
    rows = [connection_summary(workspace, kind)]
    runtime = workspace.peer_runtime
    labels = dict(ready='就绪', unready='业务尚未就绪', offline='项目已关闭')
    if runtime:
        for peer in (runtime.router.local,) + runtime.router.peers:
            try:
                info = runtime.router.check_peer(peer, kind)
            except (OSError, TimeoutError) as error:
                reason = '证书校验失败' if isinstance(error, ssl.SSLError) else '对端不可达或连接超时'
                rows.append(f'{peer} · {reason}')
                continue
            except (KeyError, TypeError, ValueError):
                rows.append(f'{peer} · 对端身份或协议校验失败')
                continue
            except Exception:
                rows.append(f'{peer} · 连接状态无法确认')
                continue
            host = info['computer']
            rows.append(f'{host} · ' + ('本机' if peer == runtime.router.local else '对端可达'))
            rows.extend(f"  {p['name']} · {labels[p['state']]}" for p in info['projects'])
            if not info['projects']:
                rows.append('  无远程授权项目')
    else:
        rows.append('仅本机项目模式，跨电脑连接未启用。')
    if project and project not in workspace.remote_projects:
        rows.append('当前本机项目尚未授权远程访问。')
    elif project and not runtime:
        pool = workspace.platforms[kind]
        with pool.lock:
            ready = project in pool.members and not pool.idle
        rows.append('当前项目接收服务已启动' if ready else '当前项目已授权，接收服务尚未就绪')
    return '\n'.join(rows)
