"""Conversation identity and DUT selection, independent of task execution state."""
from dataclasses import asdict
import hashlib
import json
import re

from src.models.ai_session_scope import DUT_PREFIX, dut_labels, source_identity


_LIST = rf'{DUT_PREFIX}\s*\d{{1,2}}(?:\s*[、,，和及与]\s*(?:{DUT_PREFIX}\s*)?\d{{1,2}})*'
_CONTROL = re.compile(rf'(?:请)?\s*(切换到|切到|切回|改查|加上|添加|加入|移除|去掉|选择)\s*({_LIST})[。！!]?', re.I)
_VERSION = re.compile(r'(?:请|帮我|麻烦)?\s*(?:查询|核对|查看|查|读取)(?:一下)?\s*(?:设备|样机)?(?:的)?(?:软件|系统|固件)?版本(?:信息)?[？?。]?')
_DEVICE_QUERY = re.compile(r'(?:请|帮我)?(?:查一下|检查|检测|读取|查询|排查)?(?:设备)?(?:系统状态|网络状态|连通性|Ping)[？?。]?', re.I)
_TEMP = re.compile(rf'(?:这次|本次|本条)\s*只(?:查|查询|检查|排查)\s*({_LIST})(?:\s*的)?\s*(.*)', re.I)
_FOLLOWUP = re.compile(
    rf'(?:请\s*)?(?:再|继续)\s*(?:查询|查)(?:一下)?\s*({_LIST})\s*(?:的)?\s*(?:呢)?[？?。！!]?', re.I)
_FOLLOWUP_TARGET = re.compile(rf'({_LIST})\s*的\s*呢[？?。！!]?', re.I)
_FOLLOWUP_SWITCH = re.compile(rf'换成\s*({_LIST})\s*(?:查询|查)(?:一下)?[？?。！!]?', re.I)


def selection_command(text):
    value = text.strip().rstrip('？?。')
    if value in ('当前目标', '查看当前目标', '当前选了哪些DUT', '当前选了哪些 DUT', '当前有哪些目标'):
        return 'show', ()
    if value in ('清空目标', '清除当前目标'):
        return 'set', ()
    match = _CONTROL.fullmatch(value)
    if match:
        op = {'加上': 'add', '添加': 'add', '加入': 'add', '移除': 'remove', '去掉': 'remove'}.get(match[1], 'set')
        return op, tuple(int(n) for n in re.findall(r'\d+', match[2]))
    return None


def normalize_version_scope(text):
    # Never consume a numbered 通道 reference as part of the selection qualifier.
    compact = re.sub(r'[\s。？！?!]', '', text)
    return re.sub(r'(?:已选择|已选中|选中|已选|已勾选|勾选)(?:的?(?:通道|DUT)(?!\d))?', '已选', compact, flags=re.I)


def checked_version(text):
    return '版本' in text and '已选' in normalize_version_scope(text)


def needs_device_selection(text):
    return bool(_VERSION.fullmatch(text.strip()) or _DEVICE_QUERY.fullmatch(text.strip()))


def explicit_batch_diagnostic(question):
    return bool(_DEVICE_QUERY.fullmatch(question.strip().removeprefix('逐台').strip()))


def temporary_query(text):
    return bool(_TEMP.fullmatch(text.strip()))


def thread_id(session):
    return session.get('thread_root') or session['id']


def execution_channels(session):
    rows = session.get('batch_targets') or ([session['target']] if session.get('target') else [])
    return tuple(t['channel'] for t in rows)


def selected_channels(root):
    if 'dut_selection' in root:
        return tuple(int(key) for key in root['dut_selection'])
    return execution_channels(root)


def fingerprint(target):
    raw = json.dumps(asdict(target), sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def same_thread(left, right):
    return (thread_id(left) == thread_id(right)
            and left.get('thread_initial_profile', left.get('profile')) == right.get('thread_initial_profile', right.get('profile'))
            and left.get('run_id') == right.get('run_id')
            and source_identity(left.get('source')) == source_identity(right.get('source')))


class ChatTargets:
    def __init__(self, owner):
        self.owner = owner
        self.store = owner.store

    def root(self, session):
        return self.store.chat(session['thread_root']) if session.get('thread_root') else session

    def local_version_followup(self, session, text, targets):
        """Only inherit a verified completed version job in this visible conversation."""
        match = next((m for pattern in (_FOLLOWUP, _FOLLOWUP_TARGET, _FOLLOWUP_SWITCH)
                      if (m := pattern.fullmatch(text.strip()))), None)
        if not match:
            return text, ''
        numbers = tuple(int(n) for n in re.findall(r'\d+', match[1]))
        self.validate(numbers, targets)
        root = self.root(session)
        version = session.get('qt_global_version_result') or {}
        previous = session.get('last_product_job') or {}
        global_version = (bool(session.get('qt_global_job_root')) and bool(version.get('job')) and
                          version.get('state') == 'succeeded' and previous.get('capability') == 'device.version'
                          and previous.get('job') == version.get('job') and previous.get('channels') == version.get('channels'))
        native_version = (session.get('qt_business_tool') == 'query_device_version'
                          and (session.get('native_dispatch') or {}).get('capability') == 'device.version'
                          and bool(session.get('native_job_id')) and session.get('native_terminal') == 'succeeded')
        if (root.get('thread_execution', root['id']) != session['id']
                or not same_thread(root, session) or root['run_id'] != self.owner.context.run_id
                or session.get('pending') or session.get('routing_pending')
                or not (native_version or global_version)):
            return text, '请明确本次要查询 ' + dut_labels(numbers) + ' 的内容。'
        return '查询' + dut_labels(numbers) + '的软件版本', ''

    def validate(self, channels, targets):
        mapping = {t.channel: t for t in targets}
        if len(set(channels)) != len(channels) or any(type(c) is not int for c in channels):
            raise ValueError('目标编号无效或重复')
        invalid = [c for c in channels if c not in mapping or not self.owner.target_current(mapping[c])]
        if invalid:
            raise ValueError('目标不可用：' + dut_labels(invalid) + '。请核对当前项目目标。')
        return {str(c): fingerprint(mapping[c]) for c in channels}

    def control(self, session, command, targets, text):
        op, numbers = command
        root = self.root(session)
        channels = selected_channels(root)
        if op != 'show':
            if root['run_id'] != self.owner.context.run_id:
                raise ValueError('原会话批次已变化，请新建会话')
            if op == 'remove':
                if any(n not in channels for n in numbers):
                    raise ValueError('要移除的 DUT 未在当前选择中')
                channels = tuple(c for c in channels if c not in numbers)
            elif op == 'add':
                channels = tuple(dict.fromkeys((*channels, *numbers)))
            else:
                channels = numbers
            snapshot = self.validate(channels, targets)
        notice = '当前目标：' + (dut_labels(channels) or '无')
        with self.store.lock:
            if self.store.chat(root['id']).get('dut_selection') != root.get('dut_selection'):
                raise ValueError('会话目标已变化，请重新选择')
            if op != 'show':
                self.store.update_chat(root['id'], dut_selection=snapshot)
            self.owner.message(root['id'], 'user', text, 'target_selection')
            self.owner.message(root['id'], 'system', notice, 'target_selection')
        self.owner.emit(notice)
        return notice

    def bind(self, origin, identifier, targets, *, remember=False):
        session = self.store.chat(identifier)
        root = self.root(origin)
        if (root['run_id'] != session['run_id'] or (root['profile'] != session['profile'] and not same_thread(root, session))
                or source_identity(root.get('source')) != source_identity(session.get('source'))):
            return
        if session.get('thread_root') and thread_id(session) != root['id']:
            raise ValueError('会话所属记录已变化')
        changes = dict(thread_execution=identifier)
        if remember and execution_channels(session):
            changes['dut_selection'] = self.validate(execution_channels(session), targets)
        self.store.bind_chat_execution(root['id'], identifier, changes)

    def checked_version_query(self, text, root, targets):
        if not checked_version(text):
            return None
        from src.services.ai_version_query_service import version_selection
        result = version_selection(text, root, targets)
        if result is not None and selected_channels(root):
            self.validate_default(root, selected_channels(root), targets)
        return result

    def context(self, current, text, targets, root=None):
        """Resolve implicit lookups against the selection; keep one-turn overrides transient."""
        root = root or self.root(current)
        numbers = selected_channels(root)
        override = _TEMP.fullmatch(text.strip())
        if override:
            numbers = tuple(int(n) for n in re.findall(r'\d+', override[1]))
            if not override[2].strip():
                raise ValueError('请明确本次要查询的内容')
            text = '查询' + dut_labels(numbers) + '的' + override[2].strip()
            self.validate(numbers, targets)
        elif (checked := self.checked_version_query(text, root, targets)) is not None:
            channels, clarification = checked
            if clarification:
                return current, text, clarification
            version = re.search(r'(?:系统软件|内部软件|软件|软|系统|固件)?版本(?:信息)?', text)[0]
            text = '查询' + dut_labels(channels) + '的' + version
        elif _VERSION.fullmatch(text.strip()):
            if not numbers:
                return current, text, '请明确本次查询的 DUT。'
            self.validate_default(root, numbers, targets)
            text = '查询' + dut_labels(numbers) + '的' + re.search(r'(?:软件|系统|固件)?版本(?:信息)?', text)[0]
        if re.fullmatch(r'(?:请)?(?:重查失败(?:设备|通道)?|继续剩余(?:设备|通道)?)', text.strip()) and root.get('thread_last_batch'):
            batch = self.store.chat(root['thread_last_batch'])
            if not same_thread(batch, root) or batch.get('scope') != 'batch':
                raise ValueError('原批量任务已变化，请明确要重查的任务')
            return batch, text, ''
        if re.search(rf'{DUT_PREFIX}\s*\d+', text, re.I):
            return current, text, ''
        if 'dut_selection' not in root or current.get('pending') or current.get('routing_pending'):
            return current, text, ''
        if execution_channels(current) == numbers and current.get('scope') != 'pc' and not current.get('capability_business_batch'):
            return current, text, ''
        for row in self.store.chats():
            if (same_thread(row, root) and execution_channels(row) == numbers and not row.get('batch_parent')
                    and not row.get('capability_business_batch') and row.get('scope') != 'pc'):
                return row, text, ''
        return root, text, ''

    def default_query(self, text, session, targets, root):
        if not _DEVICE_QUERY.fullmatch(text.strip()) or session.get('routing_pending'):
            return None
        numbers = selected_channels(root)
        if not numbers:
            return dict(intent='clarify', scope='general', channel=None, question='',
                        clarification='请明确本次查询的 DUT。')
        self.validate_default(root, numbers, targets)
        return dict(intent='switch', scope='device' if len(numbers) == 1 else 'batch',
                    channel=numbers[0] if len(numbers) == 1 else None,
                    channels=list(numbers) if len(numbers) > 1 else [], question=text, clarification='')

    def validate_default(self, root, channels, targets):
        current = self.validate(channels, targets)
        saved = root.get('dut_selection')
        if saved is None:
            snapshots = root.get('batch_targets') or ([root['target']] if root.get('target') else [])
            live = {t.channel: self.owner.redactor.object(asdict(t)) for t in targets}
            if any(live.get(row['channel']) != row for row in snapshots):
                raise ValueError('原会话目标已变化，请重新选择目标')
        elif any(saved.get(c) != v for c, v in current.items()):
            raise ValueError('当前 DUT 目标已变化，请重新选择目标')

    def for_resolution(self, session, targets, root):
        if 'dut_selection' not in root or session.get('routing_pending') or session.get('pending'):
            return session
        channels = selected_channels(root)
        if execution_channels(session) == channels and not session.get('capability_business_batch'):
            return session
        mapping = {t.channel: asdict(t) for t in targets}
        rows = [mapping.get(c, {'channel': c}) for c in channels]
        scope = 'batch' if len(rows) > 1 else 'device' if rows else 'general'
        return dict(session, scope=scope, target=rows[0] if len(rows) == 1 else None,
                    batch_targets=rows if len(rows) > 1 else [], capability_business_batch=False)
