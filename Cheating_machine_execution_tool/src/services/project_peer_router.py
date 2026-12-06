"""Member-scoped project discovery, durable message claims and direct delivery."""
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import threading
import time
import uuid

from src.models.remote_gateway import RemotePrincipal, allows, canonical, digest, identifier
from src.services.project_route_selection import computer_name, match_project, project_label
from src.services.platform_chat_permissions import PlatformChatPermissions, permits_full, principal_from_source
from src.services.remote_endpoint_grants import (DeviceReadApprovals, TEMPORARY_DEVICE, endpoint_key, external_serial_text,
                                                member_keys, permits_endpoint, query_key, request_for_key)


class ScopedPeerReply(str):
    """The sending queue must recheck every owner that supplied the reply."""
    def __new__(cls, body, targets):
        result = super().__new__(cls, body)
        result.targets = targets
        return result


class ProjectPeerRouter:
    def __init__(self, identity, peers, bridge, scopes, emit, *, host_readers=()):
        self.identity, self.peers, self.bridge = identity, tuple(peers), bridge
        self.scopes, self.emit = scopes, emit
        self.host_readers = set(host_readers)
        self.full_access_config = lambda: dict(self.bridge.config, scopes=self.scopes)
        self.read_approvals = DeviceReadApprovals()
        self.local = identity.instance_id
        self.computer = computer_name()
        self.call_peer = None
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(identity.directory / 'project_peers.sqlite3'), check_same_thread=False)
        self.permissions = PlatformChatPermissions(self.db, self.lock)
        self.bridge.member_permission = self.business_permission
        self.bridge.permits_project_member = self.permits_project
        self.bridge.history_references = self.history_references
        self.bridge.conversation_for_request = self.conversation_for_request
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS selections(member TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS claims(message TEXT PRIMARY KEY, fingerprint TEXT);
            CREATE TABLE IF NOT EXISTS catalogs(member TEXT, peer TEXT, value TEXT, PRIMARY KEY(member,peer));
            CREATE TABLE IF NOT EXISTS departures(peer TEXT PRIMARY KEY, run TEXT);
            CREATE TABLE IF NOT EXISTS presence(peer TEXT PRIMARY KEY, run TEXT, projects TEXT, scopes TEXT);
            CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY, member TEXT, project TEXT, name TEXT, run TEXT);
            CREATE TABLE IF NOT EXISTS delivered_threads(id TEXT PRIMARY KEY,root TEXT);
            CREATE TABLE IF NOT EXISTS results(id TEXT PRIMARY KEY, receipt TEXT);
            CREATE TABLE IF NOT EXISTS latest(member TEXT PRIMARY KEY, value TEXT);
        ''')
        # An offline acknowledgement from a previous local boot cannot establish
        # which messages an absent peer accepted while this node was stopped.
        with self.db:
            if 'observed' not in {r[1] for r in self.db.execute('PRAGMA table_info(presence)')}:
                self.db.execute('ALTER TABLE presence ADD COLUMN observed REAL DEFAULT 0')
            self.db.execute('DELETE FROM departures')

    def _host_inventory(self, source):
        from src.services.workspace_public_tools import host_inventory
        self.emit('[电脑清单] 已授权 ' + source + ' 查询本机网卡和串口')
        return host_inventory()

    def rpc(self, sender, packet):
        op = packet['op']
        if op in ('business_input_probe', 'business_input_reply'):
            from src.services.chat_business_inputs import peer_input
            return peer_input(self, sender, packet)
        if op in ('peer_host_info', 'peer_host_inventory', 'peer_device'):
            keys = self._peer_keys(sender)
            if sender not in self.peers or not keys or not self.bridge.enabled:
                raise ValueError('目标电脑机主未向此对端开放电脑查询')
            if op == 'peer_device':
                if set(packet) != {'op', 'endpoint'}:
                    raise ValueError('只读连接不接受额外参数')
                key = endpoint_key(packet['endpoint'])
                return self._read_endpoint(key, lambda: self.bridge.enabled and permits_endpoint(self._peer_keys(sender), key))
            if set(packet) != {'op'}:
                raise ValueError('本机清单不接受命令或参数')
            if op == 'peer_host_info':
                return self.computer
            if 'host.inventory' not in keys:
                raise ValueError('对端没有设备清单授权')
            return self._host_inventory('对端 ' + sender)
        if op == 'merge_history':
            with self.lock, self.db:
                self.db.executemany('INSERT OR IGNORE INTO claims VALUES(?,?)', packet['claims'])
                for member, encoded in packet['selections']:
                    self._remember(member, json.loads(encoded))
            return True
        if op == 'presence':
            with self.lock, self.db:
                self.db.execute('INSERT OR REPLACE INTO presence VALUES(?,?,?,?,?)',
                    (sender, identifier(packet['run']), canonical(packet['projects']), canonical(packet['scopes']), time.time()))
                self.db.execute('DELETE FROM departures WHERE peer=?', (sender,))
            return True
        if op == 'depart':
            with self.lock, self.db:
                self.db.execute('INSERT OR REPLACE INTO departures VALUES(?,?)', (sender, identifier(packet['run'])))
            return True
        if op == 'diagnose':
            platform = packet['platform']
            scopes = [s for s in self._owner_config().get('scopes', ()) if s['platform'] == platform]
            catalog = [p for p in self.bridge.project_catalog()
                       if any(s['chat_type'] == 'group' or p['id'] in s['projects'] for s in scopes)]
            return dict(computer=self.computer, projects=catalog)
        principal = RemotePrincipal.parse(packet['principal'])
        granted_keys = self._member_keys(principal)
        owner_scopes = self._owner_config().get('scopes', ())
        permitted = allows(owner_scopes, principal) or bool(granted_keys)
        thread = self.permissions.thread(principal)
        if op == 'start_thread':
            if packet['thread'][0] > thread[0]:
                with self.lock, self.db:
                    self.permissions.start_thread(principal, packet['thread'])
                    self.db.execute('DELETE FROM selections WHERE member=?', (principal.key,))
                    self.db.execute('DELETE FROM latest WHERE member=?', (principal.key,))
            return True
        if op == 'member_mode':
            if thread[1] != packet['root'] or sender not in (self.local,) + self.peers:
                return False
            source = self._call(sender, dict(op='saved_member_mode', principal=asdict(principal)))
            if source != [thread[1], packet['mode']]:
                return False
            self.permissions.save(principal, packet['mode'])
            return True
        if op == 'saved_member_mode':
            return [thread[1], self.permissions.get(principal)]
        if op == 'permits_result':
            target = packet['target']
            if target.startswith('device:'):
                return self.bridge.enabled and permits_endpoint(self._member_keys(principal), target[7:])
            return self.permits_inventory(principal) if target == 'host.inventory' else self.permits_project(principal, target)
        if op == 'platform_inventory':
            if not self.permits_inventory(principal) or set(packet) != {'op', 'principal'}:
                raise ValueError('本机未向该成员授权查询设备清单')
            return self._host_inventory('成员会话 ' + principal.conversation_id)
        if op in ('platform_device', 'confirm_device'):
            field = 'endpoint' if op == 'platform_device' else 'token'
            if set(packet) != {'op', 'principal', field}:
                raise ValueError('只读连接不接受额外参数')
            key = endpoint_key(packet['endpoint']) if field == 'endpoint' else self.read_approvals.consume(thread[1], packet['token'])
            authorized = lambda: self.bridge.enabled and permits_endpoint(self._member_keys(principal), key)
            if not authorized():
                raise ValueError('机主未开放此目标')
            mode = self.permissions.business_permission(principal, self._allows_full(principal))
            if field == 'endpoint' and (mode or {}).get('mode') != 'full_access':
                token = self.read_approvals.request(thread[1], key)
                body = '只读连接 ' + key + ' 需要确认。请发送“确认只读连接 ' + self.local + ' ' + token + '”。'
            else:
                body = self._read_endpoint(key, authorized)
            return dict(body=body, key=key)
        if op == 'conversation_history':
            if not permitted or not self.bridge.enabled:
                return []
            with self.lock:
                rows = self.db.execute('SELECT deliveries.rowid,project,name,id,receipt FROM deliveries '
                    'LEFT JOIN results USING(id) LEFT JOIN delivered_threads USING(id) WHERE member=? '
                    'AND COALESCE(root,?)=? ORDER BY deliveries.rowid DESC LIMIT 32',
                    (canonical(asdict(principal)), principal.conversation_id, thread[1])).fetchall()
            return [dict(project=project, name=name, request=req, excerpt=(receipt or '等待结果')[:700])
                    for _, project, name, req, receipt in rows if self.permits_project(principal, project)][:6]
        if op == 'history_references':
            if not permitted:
                return []
            with self.lock:
                rows = self.db.execute('SELECT project,name,id FROM deliveries LEFT JOIN delivered_threads USING(id) '
                    'WHERE member=? AND COALESCE(root,?)=? ORDER BY deliveries.rowid DESC LIMIT 24',
                    (canonical(asdict(principal)), principal.conversation_id, thread[1])).fetchall()
            return [dict(project=name, request=req) for project, name, req in rows
                    if self.permits_project(principal, project)][:6]
        if op == 'remember_request':
            item = packet['item']
            with self.lock, self.db:
                row = self.db.execute('SELECT value FROM latest WHERE member=?', (principal.key,)).fetchone()
                if not row or item > json.loads(row[0]):
                    self.db.execute('INSERT OR REPLACE INTO latest VALUES(?,?)', (principal.key, canonical(item)))
            return True
        if op == 'receipt':
            if not permitted:
                return ''
            request_id = identifier(packet['request_id'])
            with self.lock:
                row = self.db.execute('SELECT project,name,run,receipt FROM deliveries LEFT JOIN results USING(id) '
                    'WHERE id=? AND member=?', (request_id, canonical(asdict(principal)))).fetchone()
            if not row or not self.permits_project(principal, row[0]):
                return ''
            detail = row[3] or '已登记，业务结果待确认。'
            if row[2] != self.identity.run_id:
                detail = '上次启动留存的回执：' + detail
            body = '项目 ' + row[1] + ' · ' + self.computer + ' · 请求 ' + request_id + '\n' + detail
            return dict(project=row[0], body=body) if packet.get('include_target') is True else body
        if op == 'snapshot':
            with self.lock:
                row = self.db.execute('SELECT value FROM selections WHERE member=?', (principal.key,)).fetchone()
                claimed = self.db.execute('SELECT 1 FROM claims WHERE message=?', (packet['message'],)).fetchone()
                latest = self.db.execute('SELECT value FROM latest WHERE member=?', (principal.key,)).fetchone()
            catalog = self.bridge.project_catalog() if permitted else []
            return dict(run=self.identity.run_id, authorized=permitted, latest=json.loads(latest[0]) if latest else [],
                        host_inventory=self.permits_inventory(principal), computer=self.computer,
                        has_devices=bool(granted_keys),
                        thread=thread, member_mode=self.permissions.get(principal), full=permitted and self._allows_full(principal),
                        projects=[dict(p, computer=self.computer) for p in catalog if allows(owner_scopes, principal, p['id'])],
                        selection=json.loads(row[0]) if row else [], claimed=bool(claimed))
        if op == 'claim':
            with self.lock, self.db:
                return bool(self.db.execute('INSERT OR IGNORE INTO claims VALUES(?,?)',
                                            (packet['message'], packet['fingerprint'])).rowcount)
        if op == 'select':
            selection = packet['selection']
            with self.lock, self.db:
                self._remember(principal.key, selection)
            return True
        if op != 'deliver' or not permitted:
            return dict(notice='未找到可访问的目标项目，本次请求未执行。')
        project = identifier(packet['project'])
        request = packet['request']
        from src.models.remote_gateway import validate_request
        validate_request(request, self.local, self.identity.run_id, time.time())
        if request['principal'] != asdict(principal):
            raise ValueError('项目请求来源不一致')
        if packet.get('root', principal.conversation_id) != thread[1]:
            raise ValueError('会话已切换，未转交原请求')
        with self.bridge.lock:
            catalog = {item['id']: item for item in self.bridge.project_catalog()}
            target = catalog.get(project)
            if not target or not self.permits_project(principal, project):
                return dict(notice='未找到可访问的目标项目，本次请求未执行。')
            if target['state'] != 'ready':
                return dict(notice=self._status(target))
            if target['epoch'] != packet['epoch'] or packet['event_time'] < target['since']:
                return dict(notice='项目 ' + target['name'] + ' 已重新开放，本次旧请求未执行。')
            with self.lock, self.db:
                self.db.execute('INSERT OR IGNORE INTO delivered_threads VALUES(?,?)', (request['request_id'], thread[1]))
                fresh = self.db.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?,?,?,?)',
                    (request['request_id'], canonical(asdict(principal)), project, target['name'], self.identity.run_id))
            if not fresh.rowcount:
                return dict(notice='原请求已登记，请核对原回执。')
            # The explicit project ID is part of the durable request. Never read a member's
            # mutable selection again on the target side.
            receipt = self.bridge.receive(dict(request, text='项目 ' + project + ' ' + request['text']))
            if receipt.get('notice'):
                self.record_result(request['request_id'], receipt['notice'])
        self.emit('[项目路由] 项目 ' + project + ' 接收请求 ' + request['request_id'] + '，状态 ' + receipt['state'])
        return dict(notice='项目 ' + target['name'] + ' · ' + self.computer + ' · ' +
                    (receipt.get('notice') or '已接收，请求 ' + request['request_id']))

    def _remember(self, member, selection):
        row = self.db.execute('SELECT value FROM selections WHERE member=?', (member,)).fetchone()
        if not row or selection > json.loads(row[0]):
            self.db.execute('INSERT OR REPLACE INTO selections VALUES(?,?)', (member, canonical(selection)))

    def presence(self):
        return dict(op='presence', run=self.identity.run_id, scopes=self._owner_config().get('scopes', ()),
                    projects=[dict(p, computer=self.computer) for p in self.bridge.project_catalog()])

    def announce_departure(self, peer):
        # Only certify departure after the peer has all missed decisions. A
        # failure halfway leaves it unable to mistake a partition for shutdown.
        for table, columns in (('claims', 'message,fingerprint'), ('selections', 'member,value')):
            cursor = 0
            while True:
                with self.lock:
                    rows = self.db.execute(f'SELECT rowid,{columns} FROM {table} WHERE rowid>? ORDER BY rowid LIMIT 128',
                                           (cursor,)).fetchall()
                if not rows:
                    break
                packet = dict(op='merge_history', claims=[], selections=[])
                packet[table] = [row[1:] for row in rows]
                self.call_peer(peer, packet)
                cursor = rows[-1][0]
        self.call_peer(peer, self.presence())
        self.call_peer(peer, dict(op='depart', run=self.identity.run_id))

    @staticmethod
    def _status(project):
        state = project['state']
        reason = {'offline': '当前离线，本次请求未执行。', 'unready': '已在线，业务服务尚未就绪，本次请求未执行。',
                  'unknown': '当前状态暂时无法确认，本次请求未转交。'}
        return '项目 ' + project_label(project) + ' ' + reason[state]

    def check_peer(self, peer, platform):
        return self._call(peer, dict(op='diagnose', platform=platform))

    def _call(self, peer, packet):
        return self.rpc(self.local, packet) if peer == self.local else self.call_peer(peer, packet)

    def _snapshot(self, peer, principal, packet):
        try:
            value = self._call(peer, packet)
        except Exception as error:
            with self.lock:
                row = self.db.execute('SELECT value FROM catalogs WHERE member=? AND peer=?', (principal.key, peer)).fetchone()
                departure = self.db.execute('SELECT run FROM departures WHERE peer=?', (peer,)).fetchone()
                presence = self.db.execute('SELECT run,projects,scopes,observed FROM presence WHERE peer=?', (peer,)).fetchone()
            last = json.loads(row[0]) if row else {}
            if presence and presence[3] >= last.get('observed', 0):
                scopes = json.loads(presence[2])
                permitted = allows(scopes, principal)
                catalog = [p for p in json.loads(presence[1]) if permitted and allows(scopes, principal, p['id'])]
                last.update(run=presence[0], projects=catalog, authorized=permitted)
            offline = isinstance(error, ConnectionRefusedError) or (departure and departure[0] == last.get('run'))
            state = 'offline' if offline else 'unknown'
            return dict(projects=[dict(p, state=state) for p in last.get('projects', [])],
                        selection=last.get('selection', []), latest=last.get('latest', []), reachable=False, uncertain=state == 'unknown',
                        authorized=last.get('authorized', False),
                        selection_uncertain=not (departure and departure[0] == last.get('run')))
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO catalogs VALUES(?,?,?)',
                            (principal.key, peer, canonical(dict(value, observed=time.time()))))
            self.db.execute('DELETE FROM departures WHERE peer=? AND run!=?', (peer, value['run']))
        return dict(value, reachable=True, uncertain=False)

    def permits_project(self, principal, project):
        return self.bridge.enabled and project in self.bridge.workspace.remote_projects and allows(
            self._owner_config().get('scopes', ()), principal, project)

    def permits_inventory(self, principal):
        cfg = self._owner_config()
        return self.bridge.enabled and (allows(cfg.get('scopes', ()), principal, host_inventory=True)
            or 'host.inventory' in member_keys(cfg, principal))

    def _owner_config(self):
        try:
            cfg = self.full_access_config()
            return cfg if isinstance(cfg, dict) and cfg.get('enabled', True) is True else {}
        except (OSError, TypeError, ValueError):
            return {}

    def _peer_keys(self, peer):
        try:
            cfg = self._owner_config()
            if not cfg:
                return ()
            if 'peers' in cfg:
                record = next((p for p in cfg['peers'] if p['instance_id'] == peer), {})
                endpoints = tuple(key for key in record.get('read_endpoints', ()) if key != 'host.inventory')
                if record.get('temporary_devices') is True:
                    endpoints += (TEMPORARY_DEVICE,)
                return endpoints + (('host.inventory',) if record.get('host_inventory') is True else ())
            return ('host.inventory',) if peer in self.host_readers else ()
        except (OSError, KeyError, TypeError, ValueError):
            return ()

    def _member_keys(self, principal):
        try:
            return member_keys(self._owner_config(), principal)
        except (OSError, TypeError, ValueError):
            return ()

    def _read_endpoint(self, key, authorized):
        if key == 'host.inventory' or not authorized():
            raise ValueError('机主未向该来源开放此临时设备')
        from src.services.workspace_public_tools import read_temporary_endpoint
        request = request_for_key(key)
        body = read_temporary_endpoint(self.bridge.workspace, request, authorized)
        if request.action == 'serial_open':
            from src.services.feishu_output import sanitize
            body = external_serial_text(body)
            with self.bridge.lock:
                bridges = tuple(self.bridge.bridges.values())
            for bridge in bridges:
                if getattr(bridge, 'project_path', None) is not None:
                    body = sanitize(body, bridge.project_path, (), bridge.owner)
        if not authorized():
            raise ValueError('读取时机主撤销了授权')
        return body

    def _allows_full(self, principal):
        try:
            return permits_full(self._owner_config(), principal)
        except (OSError, TypeError, ValueError):
            return False

    def conversation_for_request(self, req, source):
        principal = principal_from_source(source)
        with self.lock:
            row = self.db.execute('SELECT root FROM delivered_threads JOIN deliveries USING(id) WHERE id=? AND member=?',
                                  (req, canonical(asdict(principal)))).fetchone()
        return row[0] if row else principal.conversation_id

    def business_permission(self, source, root=''):
        principal = principal_from_source(source)
        if root and root != self.permissions.thread(principal)[1]:
            raise ValueError('原平台会话已结束，未执行新的业务操作')
        return self.permissions.business_permission(principal, self._allows_full(principal))

    def history_references(self, source):
        principal = principal_from_source(source)
        refs = []
        for peer in (self.local,) + self.peers:
            try:
                refs.extend(self._call(peer, dict(op='history_references', principal=asdict(principal))))
            except Exception:
                continue
        return refs[:12]

    def _resolve_peer(self, peer):
        if peer not in self.peers:
            names = []
            for candidate in self.peers:
                try:
                    if self._call(candidate, dict(op='peer_host_info')) == peer:
                        names.append(candidate)
                except Exception:
                    # A transport may report authentication failure by closing its socket.
                    continue
            if len(names) != 1:
                raise ValueError('请填写已配对且机主授权的唯一电脑名称或永久 ID')
            peer = names[0]
        return peer

    def host_inventory_for_peer(self, peer):
        return self._call(self._resolve_peer(peer), dict(op='peer_host_inventory'))

    def read_endpoint_for_peer(self, peer, request):
        key = request.target if request.action == 'serial_open' else (
            request.source + '>' + request.target if request.action == 'telnet_open' else '')
        return self._call(self._resolve_peer(peer), dict(op='peer_device', endpoint=endpoint_key(key)))

    def may_deliver_targets(self, principal, targets):
        return all(owner in (self.local,) + self.peers and self._call(owner, dict(
            op='permits_result', principal=asdict(principal), target=target)) is True for owner, target in targets)

    def conversation_history(self, principal, nodes, *, omit=''):
        rows, required = [], set()
        for owner in nodes:
            if owner == omit:
                continue
            try:
                records = self._call(owner, dict(op='conversation_history', principal=asdict(principal)))
            except Exception:
                continue
            for record in records:
                required.add((owner, record['project']))
                rows.append(record['name'] + ' · ' + record['request'] + '\n' + record['excerpt'])
        return ScopedPeerReply('会话 ' + self.permissions.thread(principal)[1] + '\n' +
                               ('\n\n'.join(rows[:12]) or '暂无可访问的已完成请求。'), sorted(required))

    def can_reply_to_member(self, principal):
        if allows(self._owner_config().get('scopes', ()), principal) or self._member_keys(principal):
            return True
        packet = dict(op='snapshot', principal=asdict(principal), message='')
        return any(self._snapshot(peer, principal, packet).get('authorized') for peer in self.peers)

    def handle(self, principal, message_id, text, event_time=None):
        RemotePrincipal.parse(asdict(principal))
        event_time = time.time() if event_time is None else event_time
        member = asdict(principal)
        message = digest((principal.key, message_id))
        packet = dict(principal=member, message=message)
        nodes = sorted((self.local,) + self.peers)
        with ThreadPoolExecutor(max_workers=min(8, len(nodes))) as pool:
            values = pool.map(lambda peer: self._snapshot(peer, principal, dict(packet, op='snapshot')), nodes)
            snapshots = dict(zip(nodes, values))
        if not any(v.get('authorized') for v in snapshots.values()):
            return None
        if any(item.get('claimed') for item in snapshots.values()):
            return None
        active = [peer for peer in nodes if snapshots[peer]['reachable']]
        # All active recipients reserve in the same order before replying or forwarding.
        for peer in active:
            if not self._call(peer, dict(packet, op='claim', fingerprint=digest(text))):
                return None
        projects = [dict(project, peer=peer) for peer, value in snapshots.items() for project in value['projects']]
        uncertain = any(v['uncertain'] for v in snapshots.values())
        text = text.strip()
        original = [0, principal.conversation_id]
        thread = max((snapshots[peer].get('thread', original) for peer in active), default=original)
        starting = text == '新会话'
        if starting:
            thread = [max(time.time_ns(), thread[0] + 1), str(uuid.uuid4())]
        for peer in active:
            if snapshots[peer].get('thread', original) != thread:
                self._call(peer, dict(packet, op='start_thread', thread=thread))
        if starting:
            return '已新建会话 ' + thread[1] + '。'
        selection = max((v['selection'] for v in snapshots.values()
                         if v.get('thread', original) == thread), default=[])
        mode = max((snapshots[peer].get('member_mode', []) for peer in active
                    if snapshots[peer].get('thread', original) == thread), default=[])
        if text == '会话权限' or text.startswith(('会话权限 ', '确认完全访问 ')):
            changed = self.permissions.choice(text, mode, any(snapshots[peer].get('full') for peer in active))
            updated, notice = changed or (None, '可选：会话权限 请求批准、会话权限 帮我批准、会话权限 完全访问。')
            if updated:
                self.permissions.save(principal, updated)
                for peer in (p for p in active if p != self.local):
                    if not self._call(peer, dict(packet, op='member_mode', root=thread[1], mode=updated)):
                        return '会话权限在同步时已变化，请发送“会话权限”核对当前设置。'
                if len(active) < len(nodes):
                    notice += ' 离线电脑重连后核对会话权限。'
            return notice
        if mode:
            if self.permissions.get(principal) != mode:
                source = next(peer for peer in active if snapshots[peer].get('thread', original) == thread
                              and snapshots[peer].get('member_mode') == mode)
                if self._call(source, dict(op='saved_member_mode', principal=member)) != [thread[1], mode]:
                    return '成员会话权限正在更新，请重新发送本次请求。'
                self.permissions.save(principal, mode)
            for peer in active:
                if peer != self.local and snapshots[peer].get('member_mode', []) != mode:
                    if not self._call(peer, dict(packet, op='member_mode', root=thread[1], mode=mode)):
                        return '成员会话权限正在更新，请重新发送本次请求。'
        if text in ('会话历史', '查看会话历史', '当前会话历史'):
            return self.conversation_history(principal, active)
        if text.startswith('确认只读连接 '):
            fields = text.split()
            if len(fields) != 3 or fields[1] not in active:
                return '请使用原回复中的电脑 ID 与确认编号。'
            result = self._call(fields[1], dict(op='confirm_device', principal=member, token=fields[2]))
            return ScopedPeerReply(str(result['body']), [(fields[1], 'device:' + result['key'])])
        hosts = [dict(id=peer, name=snapshots[peer]['computer']) for peer in active
                 if snapshots[peer].get('host_inventory') or snapshots[peer].get('has_devices')]
        if text in ('电脑列表', '可访问电脑'):
            return '已授权只读查询的电脑：\n' + ('\n'.join(p['name'] + ' · ' + p['id'] for p in hosts) or '暂无')
        switching = text.startswith('切换电脑 ')
        if switching or text.startswith('电脑 '):
            _, matches, question = match_project(text.partition(' ')[2].strip(), hosts)
            if len(matches) != 1 or (switching and question):
                return '请用“电脑列表”核对机主授权的电脑名称或永久 ID。'
            host = matches[0]
            if not question:
                selected = [int(event_time * 1_000_000_000), message, host['id'], 'host.inventory']
                for peer in active:
                    self._call(peer, dict(packet, op='select', selection=selected))
                return '已选择电脑 ' + host['name'] + '，后续只读查询使用此电脑。'
            return self._read_inventory(principal, host, question)
        if text == '查我上一条请求':
            latest = max((v.get('latest', []) for v in snapshots.values()
                          if v.get('thread', original) == thread), default=[])
            if not latest:
                return '当前会话没有可确认的本人业务请求。'
            _, query_id, owner, project = latest[:4]
            target = next((p for p in projects if p['id'] == project and p['peer'] == owner), None)
            if not target:
                return '上条请求的目标当前不可访问。'
            if owner in active:
                receipt = self._call(owner, dict(packet, op='receipt', request_id=query_id))
                if receipt:
                    return ScopedPeerReply(receipt, [(owner, project)])
            detail = latest[4] if len(latest) > 4 and latest[4] else '接收或完成状态待确认。'
            return ScopedPeerReply(project_label(target) + ' · 请求 ' + query_id + ' · ' + detail, [(owner, project)])
        if text.startswith('查询请求 '):
            try:
                query_id = identifier(text.split(maxsplit=1)[1])
            except ValueError:
                return '请填写原回复中的完整请求 ID。'
            for peer in active:
                receipt = self._call(peer, dict(packet, op='receipt', request_id=query_id, include_target=True))
                if isinstance(receipt, dict):
                    return ScopedPeerReply(receipt['body'], [(peer, receipt['project'])])
            return '当前在线实例没有可供本成员查看的该请求回执。'
        choices = '\n'.join(project_label(p) + ' · ' + p['id'] for p in projects if p['state'] in ('ready', 'unready'))
        if text == '项目列表':
            return '可访问项目：\n' + (choices or '暂无已确认在线的项目')
        explicit, matches, question = match_project(text, projects)
        if matches:
            if len(matches) != 1:
                return '项目名称或身份有重复，请核对目标：\n' + choices
            target = matches[0]
            expression = text.partition(' ')[2] if explicit else text
            if uncertain and target['state'] == 'ready' and expression.split()[0] != target['id']:
                return '部分实例状态待确认，请用项目 ID 明确指定目标。\n' + choices
        elif explicit or text.startswith('项目') or not selection:
            if uncertain:
                return '有实例状态暂时无法确认，请核对项目 ID。本次请求未转交。'
            return '请指定可访问的项目名称或 ID。\n' + choices
        else:
            if int(event_time * 1_000_000_000) < selection[0]:
                return '这条消息早于最近一次切换项目，请明确指定项目后重新发送。'
            if selection[-1] == 'host.inventory':
                host = next((item for item in hosts if item['id'] == selection[2]), None)
                if not host or any(v.get('selection_uncertain') for v in snapshots.values()):
                    return '原电脑已离线、授权变化或目标尚未同步，请用“电脑列表”重新明确目标。'
                return self._read_inventory(principal, host, text)
            target = next((p for p in projects if (p['peer'], p['id']) == tuple(selection[2:])), None)
            if not target:
                return '原项目当前不可访问，本次请求未执行。'
            if any(v.get('selection_uncertain') for v in snapshots.values()) and target['state'] == 'ready':
                return '成员最近的项目选择尚未同步，请明确指定项目名称或 ID。'
            question = text
        if not question:
            if target['state'] != 'ready':
                return self._status(target)
            selected = [int(event_time * 1_000_000_000), message, target['peer'], target['id']]
            for peer in active:
                self._call(peer, dict(packet, op='select', selection=selected))
            return '已选择项目 ' + project_label(target) + '，后续查询使用此项目。'
        request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, message))
        status = '' if target['state'] == 'ready' else self._status(target)
        item = [event_time, request_id, target['peer'], target['id'], status]
        for peer in active:
            self._call(peer, dict(packet, op='remember_request', item=item))
        if status:
            return status
        now = time.time()
        request = dict(version=1, instance_id=target['peer'], run_id=snapshots[target['peer']]['run'],
                       request_id=request_id, message_id=message_id, principal=member, text=question,
                       created=now, expires=now + 60)
        self.emit('[项目路由] 转交项目 ' + target['id'] + '，请求 ' + request_id)
        try:
            return self._call(target['peer'], dict(packet, op='deliver', project=target['id'], root=thread[1],
                              epoch=target['epoch'], event_time=event_time, request=request))['notice']
        except Exception:
            return '项目 ' + target['name'] + ' 接收状态待确认，请求 ' + request_id + '。'

    def _read_inventory(self, principal, host, question):
        key = query_key(question)
        if not key:
            return '请明确查询电脑清单，或指定已授权的只读串口或 Telnet 目标。'
        packet = dict(op='platform_inventory', principal=asdict(principal))
        if key != 'host.inventory':
            packet.update(op='platform_device', endpoint=key)
        result = self._call(host['id'], packet)
        target = key if key == 'host.inventory' else 'device:' + key
        body = result if key == 'host.inventory' else result['body']
        return ScopedPeerReply(host['name'] + '\n' + str(body), [(host['id'], target)])

    def deliveries(self):
        with self.lock:
            return self.db.execute('SELECT id,member,project,name FROM deliveries WHERE run=?',
                                   (self.identity.run_id,)).fetchall()

    def record_result(self, request_id, body):
        with self.lock, self.db:
            self.db.execute('INSERT INTO results VALUES(?,?) ON CONFLICT(id) DO UPDATE SET receipt=excluded.receipt '
                            'WHERE receipt!=excluded.receipt', (request_id, body))

    def close(self):
        self.db.close()

