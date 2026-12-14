"""One authenticated platform connection routes to authorized open projects.

Per-project remote services retain their original inboxes, permissions, approvals,
reply correlation and jobs. The pool does not manufacture device authority.
"""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid


from src.services.project_route_selection import computer_name, match_project, project_label
from src.models.remote_gateway import RemotePrincipal
from src.services.platform_chat_permissions import PlatformChatPermissions
from src.services.remote_endpoint_grants import DeviceReadApprovals, permits_endpoint, query_key


def _project_prompt(catalog, reason):
    counts = Counter(project['name'] for project in catalog)
    rows = [reason]
    for number, project in enumerate(catalog, 1):
        name = project['name']
        if counts[name] > 1:
            # An ambiguous name cannot be used as a switch command. Keep ID compatibility.
            folder = project.get('folder')
            hint = f"文件夹 {folder}" if folder and folder != name else '同名'
            rows.append(f"{number}. {project_label(project)}（{hint}）\n切换项目 {project['id']}")
        else:
            rows.append(f"{number}. {name}")
    example = next((p['name'] for p in catalog if counts[p['name']] == 1), None)
    if example:
        rows.append(f'发送“切换项目 {example}”即可选择。')
    return '\n'.join(rows)


class PooledLease:
    def __init__(self, *identities):
        pass

    def acquire(self):
        return self

    def close(self):
        pass


class ProjectPlatformConfig:
    def __init__(self, shared, directory):
        self.shared, self.directory = shared, Path(directory)
        self.path = shared.path

    def load(self):
        return self.shared.load()

    def save(self, value):
        return self.shared.save(value)

    def validate(self, value):
        return self.shared.validate(value)


class PooledTransport:
    def __init__(self, pool, project_id, credentials, receive, status, options=None):
        self.pool, self.project_id = pool, project_id
        self.credentials, self.receive, self.status = credentials, receive, status
        self.closed = False
        self.stop = threading.Event()
        self.options = dict(options or {})

    def start(self):
        self.pool.add(self)

    def begin_close(self):
        self.closed = True
        self.stop.set()
        self.pool.remove(self)

    @property
    def idle(self):
        return self.closed


class WorkspacePlatformPool:
    def __init__(self, kind, directory, projects, *, transport_factory=None, lease_factory=None, allowed=lambda: (), config_provider=None):
        self.kind, self.projects = kind, projects
        self.transport_factory, self.lease_factory = transport_factory, lease_factory
        Path(directory).mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(Path(directory) / (kind + '_projects.sqlite3')), check_same_thread=False)
        self.db.execute('CREATE TABLE IF NOT EXISTS selected(identity TEXT PRIMARY KEY,project_id TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS received(id TEXT PRIMARY KEY,project_id TEXT,state TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS latest(identity TEXT PRIMARY KEY,project_id TEXT,message_id TEXT)')
        self.db.execute('CREATE TABLE IF NOT EXISTS chat_turns(conversation TEXT,message_id TEXT,project TEXT,'
                        'execution TEXT,cursor INTEGER,PRIMARY KEY(conversation,message_id))')
        self.db.execute('CREATE TABLE IF NOT EXISTS message_threads(identity TEXT,message_id TEXT,root TEXT,'
                        'PRIMARY KEY(identity,message_id))')
        self.db.commit()
        self.connection_status = '尚未连接'
        self.computer = computer_name()
        self.lock = threading.RLock()
        self.permissions = PlatformChatPermissions(self.db, self.lock)
        self.allows_full = lambda principal: False
        self.device_keys = lambda principal: ()
        self.read_device = None
        self.read_approvals = DeviceReadApprovals()
        self.members = {}
        self.transport = self.lease = None
        self.credentials = None
        self.allowed = allowed
        self.config_provider = config_provider

    def factory(self, project_id):
        def make(first, second, receive, status, **options):
            return PooledTransport(self, project_id, (first, second), receive, status, options)
        return make

    def add(self, member):
        with self.lock:
            if self.transport is not None:
                if self.transport.idle:
                    self.transport = None
                    if self.lease:
                        self.lease.close()
                        self.lease = None
                elif getattr(self.transport, 'stop', None) is not None and self.transport.stop.is_set():
                    raise RuntimeError('原平台连接正在退出，请等待收尾后重新连接')
                elif self.credentials != member.credentials:
                    raise ValueError('平台账号已改变，请先停用该平台接入并等待连接退出')
            self.members[member.project_id] = member
            if self.transport is not None:
                return
            if self.kind == 'dingtalk':
                from src.core.dingtalk_stream import DingTalkStream, InstanceLease
                factory, lease_factory = self.transport_factory or DingTalkStream, self.lease_factory or InstanceLease
                identity = 'client:' + member.credentials[0]
            else:
                from src.core.feishu_stream import FeishuStream, FeishuInstanceLease
                factory, lease_factory = self.transport_factory or FeishuStream, self.lease_factory or FeishuInstanceLease
                identity = member.credentials[0]
            lease = lease_factory(identity)
            lease.acquire()
            try:
                transport = factory(*member.credentials, self.receive, self.status, **member.options)
                transport.start()
            except BaseException:
                lease.close()
                self.members.pop(member.project_id, None)
                raise
            self.transport, self.lease, self.credentials = transport, lease, member.credentials

    def remove(self, member):
        with self.lock:
            if self.members.get(member.project_id) is member:
                self.members.pop(member.project_id)
            if not self.members and self.transport:
                self.transport.begin_close()

    def status(self, message):
        with self.lock:
            self.connection_status = message
            members = tuple(self.members.values())
        for member in members:
            member.status(message)

    def _parse(self, data, bot_id):
        if self.kind == 'dingtalk':
            from src.models.dingtalk_remote import RemoteMessage
            return RemoteMessage.parse(data)
        from src.models.feishu_remote import FeishuMessage
        return FeishuMessage.parse(data, self.credentials[0], bot_id)

    def register_turn(self, project, message, execution, cursor):
        principal = RemotePrincipal.from_message(self.kind, message)
        with self.lock, self.db:
            root = self.message_root(principal, message.id)
            row = self.db.execute('SELECT project_id FROM received WHERE id=?', (message.id,)).fetchone()
            if row and row[0] == project:
                self.db.execute('INSERT OR IGNORE INTO chat_turns VALUES(?,?,?,?,?)',
                                (root, message.id, project, execution, cursor))
        return root

    def message_root(self, principal, mid):
        with self.lock:
            row = self.db.execute('SELECT root FROM message_threads WHERE identity=? AND message_id=?',
                                  (principal.key, mid)).fetchone()
            return row[0] if row else self.permissions.thread(principal)[1]

    def history_references(self, principal):
        with self.lock:
            rows = self.db.execute('SELECT project,message_id FROM chat_turns WHERE conversation=? '
                                   'ORDER BY rowid DESC LIMIT 24', (self.permissions.thread(principal)[1],)).fetchall()
        allowed = set(self.allowed())
        with self.projects.lock:
            return [dict(project=self.projects.opened[k].identity.name, request=mid)
                    for k, mid in rows if k in allowed and k in self.projects.opened][:6]

    def _show_history(self, message, eligible):
        principal = RemotePrincipal.from_message(self.kind, message)
        root = self.permissions.thread(principal)[1]
        by_id = {m.project_id: m.receive.__self__ for m in eligible}
        with self.lock:
            rows = self.db.execute('SELECT project,execution,cursor FROM chat_turns WHERE conversation=? '
                'ORDER BY rowid DESC LIMIT 80', (root,)).fetchall()
        included = 0
        newer = {}
        for project, execution, cursor in rows:
            end = newer.get((project, execution))
            newer[project, execution] = cursor
            remote = by_id.get(project)
            if not remote or project not in self.allowed() or not self._allowed(remote, message, self.kind):
                continue
            try:
                session = remote.store.chat(execution)
                source = session.get('source') or {}
                if (source.get('kind'), source.get('robot'), source.get('corp'), source.get('group'),
                        source.get('sender'), source.get('chat_type', 'group')) != (
                        self.kind, principal.robot, principal.corp, principal.chat, principal.member, principal.chat_type):
                    continue
                items = remote.store.chat_items(execution)[cursor:end]
                question = next((v['text'] for v in items if v.get('role') == 'user'), '')
                answer = next((v['text'] for v in reversed(items) if v.get('role') == 'assistant' and
                               v.get('kind') not in ('action', 'context')), '')
                if question or answer:
                    remote.reply(message, '会话 ' + root + '\n' +
                                 question[:300] + '\n' + (answer[:900] or '等待结果'))
                    included += 1
                    if included == 6:
                        break
            except (KeyError, ValueError):
                continue
        if not included:
            eligible[0].receive.__self__.reply(message, '会话 ' + root + '\n暂无可访问的聊天记录。')

    def _device_message(self, message, instance, principal, identity):
        text = message.text.strip()
        command = ''
        with self.lock:
            row = self.db.execute('SELECT project_id FROM selected WHERE identity=?', (identity,)).fetchone()
        confirm = text.startswith('确认只读连接 ')
        switch = text in ('切换电脑 本机', '切换电脑 ' + self.computer)
        prefix = next((p for p in ('电脑 本机 ', '电脑 ' + self.computer + ' ') if text.startswith(p)), '')
        if prefix:
            command = text[len(prefix):]
        elif text.startswith(('查看本机网卡和串口', '查询本机网卡和串口')):
            command = text.replace('本机', '', 1)
        elif row and row[0] == '@host':
            command = text
        if not (confirm or switch or command):
            return False
        try:
            key = query_key(command) if command else ''
        except ValueError as error:
            instance.reply(message, str(error))
            return True
        if not key and not confirm and not switch:
            return False
        with self.lock, self.db:
            if not self.db.execute("INSERT OR IGNORE INTO received VALUES(?, '', 'device')", (message.id,)).rowcount:
                return True
        try:
            allowed = self.device_keys(principal)
            root = self.permissions.thread(principal)[1]
            if switch:
                if not allowed:
                    raise ValueError('机主尚未开放本机只读资源')
                with self.lock, self.db:
                    self.db.execute('INSERT OR REPLACE INTO selected VALUES(?,?)', (identity, '@host'))
                instance.reply(message, '已选择电脑 ' + self.computer + '。')
                return True
            if confirm:
                key = self.read_approvals.consume(root, text.partition(' ')[2].strip())
            if not permits_endpoint(allowed, key) or self.read_device is None:
                raise ValueError('机主尚未向此成员开放该电脑资源')
            scoped_message = replace(message, required_endpoint=key)
            mode = self.permissions.business_permission(principal, self.allows_full(principal))
            if key != 'host.inventory' and not confirm and (mode or {}).get('mode') != 'full_access':
                token = self.read_approvals.request(root, key)
                body = '只读连接 ' + key + ' 需要确认。请发送“确认只读连接 ' + token + '”。'
            else:
                def authorized():
                    guard = getattr(instance, 'authorized_reply', None)
                    return (permits_endpoint(self.device_keys(principal), key) and self._allowed(instance, message, self.kind)
                            and (guard is None or guard(scoped_message)))
                body = self.read_device(key, authorized)
                if not authorized():
                    raise ValueError('读取期间机主撤销了授权')
            instance.reply(scoped_message, self.computer + '\n' + body)
        except Exception as error:
            instance.reply(message, str(error) if isinstance(error, ValueError) else '只读查询未完成，请核对原设备与授权。')
        return True

    @staticmethod
    def _allowed(service, message, kind):
        if kind == 'feishu':
            return service._allowed(message)
        config = service.config
        return (not service.stop_event.is_set() and config.get('enabled') and message.robot == config.get('robot_code')
                and message.group == config.get('group') and message.corp == config.get('corp'))

    def receive(self, data, bot_id=''):
        try:
            message = self._parse(data, bot_id)
        except ValueError:
            return
        with self.lock:
            members = tuple(m for m in self.members.values() if m.project_id is not None)
            machine = self.members.get(None)
        current = self.config_provider() if self.config_provider else None
        if current is not None:
            credentials = (current.get('client_id'), current.get('client_secret')) if self.kind == 'dingtalk' else (current.get('app_id'), current.get('app_secret'))
            if credentials != self.credentials:
                return
        from src.services.chat_business_inputs import remote_reply
        private = str(data.get('conversationType')) == '1' if self.kind == 'dingtalk' else message.chat_type == 'p2p'
        if remote_reply(self.kind, message, private and (not current or self.kind == 'dingtalk' or current.get('p2p_enabled'))):
            return
        # Binding keeps the existing local confirmation and token scope.
        for member in members:
            service = member.receive.__self__
            if service.binding_code and message.text == '绑定 ' + service.binding_code:
                self._deliver(member, data, bot_id)
                return
        with self.projects.lock:
            opened = [dict(id=k, name=c.identity.name, computer=self.computer,
                           folder=c.root.name if hasattr(c, 'root') else '')
                      for k, c in self.projects.opened.items()]
        open_ids = {p['id'] for p in opened}
        eligible = [m for m in members if m.project_id in open_ids and m.project_id in self.allowed()
                    and self._allowed(m.receive.__self__, message, self.kind)
                    and (current is None or m.receive.__self__.config == current)]
        observer = machine.receive.__self__ if machine and machine.receive.__self__._allowed(message) else None
        if not eligible and not observer:
            return
        recipient = observer or eligible[0].receive.__self__
        key = json.dumps([self.kind, message.robot, message.corp, message.group, message.sender,
                          getattr(message, 'chat_type', 'group')], ensure_ascii=False)
        text = message.text.strip()
        principal = RemotePrincipal.from_message(self.kind, message)
        if text == '新会话':
            with self.lock, self.db:
                if not self.db.execute("INSERT OR IGNORE INTO received VALUES(?, '', 'new_chat')", (message.id,)).rowcount:
                    return
                root = str(uuid.uuid4())
                self.permissions.start_thread(principal, [time.time_ns(), root])
                self.db.execute('DELETE FROM selected WHERE identity=?', (key,))
                self.db.execute('DELETE FROM latest WHERE identity=?', (key,))
            recipient.reply(message, '已新建会话 ' + root + '。')
            return
        if self._device_message(message, recipient, principal, key):
            return
        if text == '会话权限' or text.startswith(('会话权限 ', '确认完全访问 ')):
            with self.lock, self.db:
                if not self.db.execute("INSERT OR IGNORE INTO received VALUES(?, '', 'permission')", (message.id,)).rowcount:
                    return
                chosen = self.permissions.choice(text, self.permissions.get(principal), self.allows_full(principal))
                state, notice = chosen or (None, '可选：会话权限 请求批准、会话权限 帮我批准、会话权限 完全访问。')
                if state:
                    self.permissions.save(principal, state)
            recipient.reply(message, notice)
            return
        if text in ('会话历史', '查看会话历史', '当前会话历史'):
            with self.lock, self.db:
                if not self.db.execute("INSERT OR IGNORE INTO received VALUES(?, '', 'history')", (message.id,)).rowcount:
                    return
            if eligible:
                self._show_history(message, eligible)
            else:
                recipient.reply(message, '会话 ' + self.permissions.thread(principal)[1] + '，当前没有可访问的项目回执。')
            return
        if not eligible:
            recipient.reply(message, '本机电脑已接入。可发送“电脑 本机 查看网卡和串口”或明确指定临时只读目标。')
            return
        by_id = {m.project_id: m for m in eligible}
        catalog = [p for p in opened if p['id'] in by_id]
        if text == '查我上一条请求':
            with self.lock:
                row = self.db.execute('SELECT project_id,message_id FROM latest WHERE identity=?', (key,)).fetchone()
                with self.db:
                    if not self.db.execute("INSERT OR IGNORE INTO received VALUES(?, '', 'lookup')", (message.id,)).rowcount:
                        return
            target = next((p for p in catalog if row and p['id'] == row[0]), None)
            detail = '当前会话没有可访问的本人业务请求。'
            service = eligible[0].receive.__self__ if not target else by_id[target['id']].receive.__self__
            if target:
                detail = project_label(target) + ' · 请求 ' + row[1] + ' · ' + service.mailbox.request_status(row[1])
            service.reply(message, detail)
            return
        chosen = None
        direct_text = text
        automatic = False
        reason = '当前有多个可用项目，请选择项目。'
        with self.lock:
            previous = self.db.execute('SELECT project_id,state FROM received WHERE id=?', (message.id,)).fetchone()
            if previous:
                return  # Routing/unknown receipt never implies safe replay.
            control = text.split(maxsplit=1)
            decision = bool(control and control[0] in ('批准', '拒绝'))
            if decision and len(control) == 2:
                token = control[1].upper()
                owners = [m for m in eligible if token in m.receive.__self__.tokens]
                if len(owners) == 1:
                    chosen = owners[0]
            # Recognize a named but inaccessible target without listing it or falling back.
            explicit, matches, question = match_project(text, opened)
            candidates = [p for p in matches if p['id'] in by_id]
            selection_only = False
            if text == '项目列表':
                reason = '当前可用项目如下，请选择项目。'
            elif chosen is None and (explicit or matches or text == '项目' or text.startswith('切换项目')):
                if len(candidates) == 1:
                    chosen = by_id[candidates[0]['id']]
                    direct_text = question
                    selection_only = not question
                else:
                    reason = '指定项目不可用或存在同名项目，请重新选择项目。'
            elif chosen is None:
                row = self.db.execute('SELECT project_id FROM selected WHERE identity=?', (key,)).fetchone()
                if row:
                    chosen = by_id.get(row[0])
                    if chosen is None:
                        reason = '原选择当前不可用，请重新选择项目。'
                elif decision:
                    reason = '未找到唯一匹配的待审批操作，请核对原项目和审批编号。'
                elif text in ('停止', '状态'):
                    reason = '请先选择项目，再查看状态或停止对应会话。'
                elif len(catalog) == 1:
                    chosen = by_id[catalog[0]['id']]
                    automatic = True
            with self.db:
                self.db.execute('INSERT INTO received VALUES(?,?,?)', (message.id, chosen.project_id if chosen else '', 'routed'))
                if chosen:
                    self.db.execute('INSERT OR IGNORE INTO message_threads VALUES(?,?,?)',
                                    (principal.key, message.id, self.permissions.thread(principal)[1]))
                if chosen and selection_only:
                    self.db.execute('INSERT OR REPLACE INTO selected VALUES(?,?)', (key, chosen.project_id))
                elif chosen and text != '项目列表':
                    self.db.execute('INSERT OR REPLACE INTO latest VALUES(?,?,?)', (key, chosen.project_id, message.id))
        if chosen is None:
            responder = eligible[0].receive.__self__
            responder.emit('已收到消息，返回项目选择提示，未提交 AI 对话')
            responder.reply(message, _project_prompt(catalog, reason))
            return
        if selection_only:
            chosen.receive.__self__.reply(message, '已选择项目：' + project_label(candidates[0]) + '，后续查询使用此项目。')
            return
        if automatic:
            chosen.receive.__self__.emit('本次消息已自动匹配唯一可用项目：' + catalog[0]['name'])
        outgoing = deepcopy(data)
        if direct_text != text:
            if self.kind == 'dingtalk':
                outgoing['text']['content'] = direct_text
            else:
                # Preserve the trusted @ mention required by the platform parser.
                prefix = ''.join(m.get('key', '') + ' ' for m in outgoing['event']['message'].get('mentions', []))
                outgoing['event']['message']['content'] = json.dumps(dict(text=prefix + direct_text), ensure_ascii=False)
        self._deliver(chosen, outgoing, bot_id)

    def _deliver(self, member, data, bot_id):
        if self.kind == 'dingtalk':
            member.receive(data)
        else:
            member.receive(data, bot_id)

    def begin_close(self):
        if self.transport:
            self.transport.begin_close()

    @property
    def idle(self):
        return self.transport is None or self.transport.idle

    def close(self):
        if not self.idle:
            raise RuntimeError('平台连接仍在收尾')
        if self.lease:
            self.lease.close()
        self.db.close()
