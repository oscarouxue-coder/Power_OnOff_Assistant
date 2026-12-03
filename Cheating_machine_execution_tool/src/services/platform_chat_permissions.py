"""Structured product access chosen by a real platform member for their own chat."""
import time
import uuid

from src.models.ai_permissions import ASK, AUTO, FULL, PERMISSION_LABELS
from src.models.remote_gateway import RemotePrincipal


def principal_from_source(source):
    return RemotePrincipal.parse(dict(platform=source['kind'], robot=source['robot'], corp=source['corp'],
        chat_type=source.get('chat_type', 'group'), chat=source['group'], member=source['sender']))


def permits_full(config, principal):
    rule = config.get('remote_full_access', {}).get(principal.platform, {})
    if (rule.get('robot'), rule.get('corp')) != (principal.robot, principal.corp):
        return False
    if principal.chat_type == 'group' and rule.get('group') != principal.chat:
        return False
    members = rule.get('p2p' if principal.chat_type == 'p2p' else 'group_members', [])
    return isinstance(members, list) and principal.member != '*' and principal.member in members


class PlatformChatPermissions:
    def __init__(self, db, lock):
        self.db, self.lock = db, lock
        self.db.execute('CREATE TABLE IF NOT EXISTS member_permission(root TEXT PRIMARY KEY,'
                        'updated INTEGER,mode TEXT,revision TEXT,pending TEXT,expires REAL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS platform_threads(identity TEXT PRIMARY KEY,'
                        'updated INTEGER,root TEXT)')

    def thread(self, principal):
        with self.lock:
            row = self.db.execute('SELECT updated,root FROM platform_threads WHERE identity=?',
                                  (principal.key,)).fetchone()
        return list(row) if row else [0, principal.conversation_id]

    def start_thread(self, principal, record):
        stamp, root = record
        if type(stamp) is not int or stamp <= 0 or str(uuid.UUID(root)) != root:
            raise ValueError('远程会话编号无效')
        with self.lock, self.db:
            self.db.execute('INSERT INTO platform_threads VALUES(?,?,?) ON CONFLICT(identity) DO UPDATE SET '
                'updated=excluded.updated,root=excluded.root WHERE platform_threads.updated < excluded.updated',
                (principal.key, stamp, root))

    def get(self, principal):
        with self.lock:
            row = self.db.execute('SELECT updated, mode, revision, pending, expires FROM member_permission '
                                  'WHERE root=?', (self.thread(principal)[1],)).fetchone()
        return list(row) if row else []

    def save(self, principal, state):
        if (not isinstance(state, list) or len(state) != 5 or type(state[0]) is not int or
                state[1] not in ('', ASK, AUTO, FULL) or not all(isinstance(v, str) for v in state[2:4])
                or type(state[4]) not in (int, float)):
            raise ValueError('会话权限记录无效')
        with self.lock, self.db:
            self.db.execute('INSERT INTO member_permission VALUES(?,?,?,?,?,?) ON CONFLICT(root) DO UPDATE SET '
                'updated=excluded.updated,mode=excluded.mode,revision=excluded.revision,pending=excluded.pending,'
                'expires=excluded.expires WHERE member_permission.updated < excluded.updated',
                (self.thread(principal)[1], *state))

    @staticmethod
    def choice(text, state, can_full):
        """Only called on a parsed platform event, before text can be routed to a model."""
        confirm = text.startswith('确认完全访问 ')
        options = {'会话权限 ' + v: k for k, v in PERMISSION_LABELS.items()}
        if text not in options and not confirm and text != '会话权限':
            return None
        old = state[1] if state else ''
        if text == '会话权限':
            return None, '当前会话业务权限：' + (PERMISSION_LABELS[old] if old else '使用此入口默认设置')
        if confirm:
            if not state or not state[3] or text != '确认完全访问 ' + state[3] or state[4] <= time.time():
                return None, '确认编号已失效或不属于本成员会话。'
            mode = FULL
        else:
            mode = options[text]
        if mode == FULL and not can_full:
            return None, '机主尚未为此成员开放完全访问。'
        updated = max(time.time_ns(), state[0] + 1 if state else 0)
        if mode == FULL and not confirm:
            code = uuid.uuid4().hex[:10]
            return [updated, old, state[2] if state else '', code, time.time() + 300], (
                '完全访问会自动执行机主已向你开放的设备业务，包括修改操作。确认请在五分钟内发送“确认完全访问 ' + code + '”。')
        return [updated, mode, uuid.uuid4().hex, '', 0], '当前会话业务权限已设为' + PERMISSION_LABELS[mode] + '。'

    def business_permission(self, principal, can_full):
        state = self.get(principal)
        if not state or not state[1]:
            return None
        mode = state[1]
        if mode == FULL and not can_full:
            mode = ASK
        return dict(mode=mode, grant_id=state[2] if mode == FULL else '')
