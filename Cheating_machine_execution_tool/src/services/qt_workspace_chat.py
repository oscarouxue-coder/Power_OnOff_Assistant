"""Global operator conversations with project-owned execution and evidence."""
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from contextlib import contextmanager
import json
import re
import sqlite3
from threading import Event, RLock, Thread
from time import monotonic
from uuid import uuid4

from src.core.ai_client import DiagnosticModelClient
from src.models.ai_conversation import ConversationMessage, timestamp
from src.models.ai_session_scope import DUT_REFERENCE, dut_labels, source_identity
from src.models.ai_permissions import ASK, FULL, PERMISSION_LABELS, normalize_permission
from src.models.ai_diagnostics import ProviderProfile
from src.models.qt_ai_chat import (ChatActivityView, ChatContextUsageView, ChatMessageView, ChatSessionView, LegacyChatManagement,
                                   ChatWorkspaceView, WorkspaceChatDeletion, WorkspaceChatRoute)
from src.services.ai_context_budget import context_capacity
from src.services.ai_context_usage import failed_usage, reply_usage, request_usage
from src.services.ai_chat_targets import selection_command
from src.services.ai_record_titles import clean_title
from src.services.ai_store import current_profile, same_model_connection
from src.services.qt_chat_operations import is_operator_command
from src.services.workspace_model_turn import CREDENTIAL_INPUT, TOOL, interpret, system_prompt
from src.services.workspace_chat_deletion import delete_workspace_record
from src.services.power_setup_plan import public_value
from src.utils.ai_redaction import DiagnosticRedactor


WORKSPACE_CHAT_OPERATIONS = frozenset((
    'workspace_chat_index', 'workspace_chat_open', 'workspace_chat_open_scope', 'workspace_chat_new',
    'workspace_chat_select', 'workspace_chat_project_send', 'workspace_chat_feedback', 'workspace_chat_send', 'workspace_chat_poll',
    'workspace_chat_stop', 'workspace_chat_rename', 'workspace_chat_delete',
    'workspace_chat_setup', 'workspace_chat_setup_action',
    'workspace_chat_link', 'workspace_chat_set_permission', 'workspace_chat_manage_legacy', 'workspace_chat_delete_selected',
    'workspace_chat_unbind', 'workspace_chat_local',
))


@dataclass
class PendingTurn:
    thread: Thread
    stop: Event
    result: list
    profile: ProviderProfile
    request_id: str
    usage: dict
    text: str
    generation: object
    binding: tuple
    candidates: tuple
    partial: str = ''


def zcode_workspace_operation(text):
    """Retain the existing local shortcuts of a project-bound ZCode conversation."""
    if text.strip().startswith('切换项目'):
        return 'workspace_chat_link'
    if workspace_read_question(text):
        return 'workspace_chat_local'
    if (re.search(r'开关机(?:测试|循环|老化)|挂测|上下电循环|按.*配置.*跑起来', text)
            and not re.search(r'全业务老化|持续供电', text)):
        if re.search(r'怎么|如何|为什么|能否|是否|如果|先别|不要|不用|暂不|取消|停止|先.*再|等.*再|之后再|失败|异常|吗[？?。]*$', text):
            return 'consult'
        if re.search(r'从头|新建|接线开始|带我准备|准备流程', text):
            return ''
        if re.search(r'启动|开始|执行|跑起来|帮我跑|直接跑|进行|先跑|现在跑', text):
            return 'power'
        if not re.search(r'接好|接完|准备', text):
            return 'consult'
    return ''


def workspace_read_question(text):
    return (any(phrase in text for phrase in ('有哪些项目', '项目列表', '列出项目', '哪些项目',
            '测试进度', '挂测进度', '测试状态', '挂测状态', '运行状态', '跑到哪', '跑了多少')) or
            bool(re.search(r'环境配置|测试配置|通道配置|接线配置', text)
                 and re.search(r'查|看|列|哪些|什么|详情|告诉', text)
                 and not re.search(r'修改|改成|保存到|更新|删除|密码', text)))


def explicit_power_start(text, target):
    """Only a direct request can submit a power job without an operator preview."""
    for name in (target.project_id, target.name):
        if name:
            text = text.replace(name, '当前项目')
    parts = re.split(r'[，,。！!\n]+', text.strip().strip('。！!？?'))
    ready = r'(?:样机|环境|接线|线路|配置|我|已经|已|都|准备|连接|搭建|接|保存|完成|好了|好|了|到位)+'
    if any(not re.fullmatch(ready, part.strip()) for part in parts[:-1]):
        return False
    target_words = r'(?:当前项目|这个项目|该项目|本项目|项目|在|对|给|从|的|上|按当前配置|按已保存配置|按配置|用当前配置|DUT\d{1,2}|通道\d{1,2}|、|和|与)'
    verbs = r'(?:启动|开始|执行|发起|进行|跑起来|跑)'
    operation = r'(?:开关机(?:测试|挂测|循环|老化)?|上下电循环(?:测试)?|挂测)'
    qualifiers = r'(?:请|你|能否|可以|能|帮我|麻烦|给我|我要|我想|想要|现在|马上|立即|直接|一下|先|' + target_words + r')*'
    return bool(re.fullmatch(qualifiers + r'(?:' + verbs + qualifiers + operation + r'|' + operation +
                             qualifiers + verbs + r')(?:一下|吗|好吗|吧|了)?', re.sub(r'\s+', '', parts[-1]), re.I))


def temporary_project_query(text):
    return bool(re.match(r'^(?:请|帮我|麻烦|\s)*(?:这次|本次|本轮|这一轮)\s*(?:只|仅)\s*(?:查|看|读|检|分析|对比|比较)', text))


def explicit_dut_change(text):
    control = selection_command(text)
    if control and control[0] in ('set', 'add'):
        return control[1]
    match = re.fullmatch(DUT_REFERENCE, text.strip(), re.I)
    return (int(match[1]),) if match else ()


def project_match(text, projects):
    """Resolve a user-supplied full name/ID; never infer from a model response."""
    explicit = text.strip().rstrip('。！？?')
    if explicit.startswith('切换项目'):
        sought = explicit[len('切换项目'):].strip(' ：:')
        return True, tuple(p for p in projects if sought in (p.project_id, p.name))
    ids = tuple(p for p in projects if p.project_id in text)
    if ids:
        return False, ids
    matches = [p for p in projects if p.name and p.name in text]
    if matches:
        # The longest name wins only if it contains every shorter matched name.
        longest = max(matches, key=lambda p: len(p.name))
        matches = [p for p in matches if p.name == longest.name or p.name not in longest.name]
    return False, tuple(matches)


class WorkspaceChat:
    def __init__(self, host):
        self.host = host
        self.store = host._models().store(None)
        self.selected = ''
        self.pending = {}
        self.detached = {}
        self._updated_transcripts = set()
        self._permissions = {}
        self._permission_lock = RLock()
        self.applying = None
        self.setup_owner = self.store.setting('workspace_chat_setup_owner', '')
        if self.setup_owner and not any(row['id'] == self.setup_owner for row in self._rows()):
            self.setup_owner = ''
        self.generation = 0
        self._next_setup_poll = 0.0
        self.index_errors = set()
        self.redactor = DiagnosticRedactor()
        for row in self._rows():
            self._restore_permission(row)
            if 'workspace_delete_members' in row:
                try:
                    delete_workspace_record(self, row)
                    self.host._emit('[AI助手] 已恢复并完成上次全局会话删除')
                except (ValueError, OSError, sqlite3.Error, KeyError) as error:
                    self.host._emit('[AI助手] 上次全局会话删除待重试：' + str(error), 'WARN')
        from src.services.workspace_public_tools import WorkspacePublicTools
        self.public_tools = WorkspacePublicTools(self)

    def _restore_permission(self, row):
        if row.get('engine') == 'zcode' or 'workspace_delete_members' in row:
            return
        mode = normalize_permission(row.get('permission_mode', self.store.setting('chat_permission_mode', ASK)))
        with self._permission_lock:
            self._permissions[row['id']] = mode, uuid4().hex

    def permission(self, identifier):
        with self._permission_lock:
            return self._permissions.get(identifier, (ASK, ''))

    def _public_target_label(self, row):
        target = row.get('public_target') if row else None
        if not target:
            return ''
        label = target.get('label') or target.get('target') or '临时设备'
        return label if self.public_tools.is_open(row['id']) else label + '（连接已关闭）'

    def _target_label(self, row):
        from src.services.ai_chat_targets import execution_channels, selected_channels
        temporary = self._public_target_label(row)
        if temporary:
            return temporary
        project = row.get('project', '')
        if not project:
            return '未指定目标'
        name = next((p.name for p in self.projects() if p.project_id == project), project + '（已关闭）')
        chat = self.host._ai_chats.get(project)
        child = (row.get('links') or {}).get(project)
        if chat and child:
            try:
                saved = chat.store.chat(child)
            except ValueError:
                return name
            numbers = selected_channels(saved) if 'dut_selection' in saved else execution_channels(saved)
            if numbers:
                return name + ' · ' + dut_labels(numbers)
        return name

    def selected_project_duts(self, project, child):
        row = next((r for r in self._rows() if (r.get('links') or {}).get(project) == child), None)
        if row and row.get('project') == project:
            self.public_tools.leave_target(row['id'])

    def _bind_permission(self, chat, child, row):
        if row.get('engine') != 'zcode':
            identifier = row['id']
            chat.bind_global_thread(child, identifier, lambda: self.permission(identifier))

    def _set_permission(self, identifier, revision, mode):
        row = self._row(identifier)
        if (self.selected != identifier or row.get('engine') == 'zcode' or mode not in PERMISSION_LABELS
                or not revision or self.permission(identifier)[1] != revision):
            raise ValueError('会话或权限已变化，请重新选择。')
        self.store.update_chat(identifier, permission_mode=mode, pending_business=None, pending_project_choices=[])
        with self._permission_lock:
            self._permissions[identifier] = mode, uuid4().hex
        self.public_tools.invalidate(identifier)
        self._message(identifier, 'system', '当前会话操作权限：' + PERMISSION_LABELS[mode], 'workspace_local')
        self.host._emit('[AI助手] 已更新当前会话权限 · ' + PERMISSION_LABELS[mode])
        return self._select_existing(self._row(identifier))

    def projects(self):
        # Published immutable presentation, not a device query or a draft read.
        with self.host.lock:
            return tuple(self.host._snapshot)

    def _profile(self):
        profiles = self.store.profiles()
        wanted = self.store.setting('selected_profile', '')
        return next((p for p in profiles if p.id == wanted), profiles[0] if len(profiles) == 1 else None)

    def _row(self, identifier):
        row = self.store.chat(identifier)
        if not row.get('workspace_conversation'):
            raise ValueError('全局会话不存在')
        if 'workspace_delete_members' in row:
            raise ValueError('会话尚有未完成的删除，请在管理会话中重试')
        return row

    def _rows(self):
        return [r for r in self.store.chats() if r.get('workspace_conversation')]

    def _open_workbench_scope(self):
        rows = [row for row in self._rows() if 'workspace_delete_members' not in row]
        eligible = {row['id']: row for row in rows}
        saved = self.selected or self.store.setting('workspace_chat_selected', '')
        self.selected = saved if saved in eligible else next(iter(eligible), '')
        if self.selected:
            return self._select_existing(eligible[self.selected])
        return self.snapshot()

    def _open_project_scope(self, project, preferred=''):
        if not preferred:
            if self._rows() or project not in self.host._service.projects.opened:
                return self._open_workbench_scope()
            chat = self.host._project_chat(self.host._context(project))
            current = chat.snapshot()
            if not current.selected:
                return WorkspaceChatRoute('', project, current, self.snapshot())
            preferred = current.selected
        for row in self._rows():
            if preferred == row['id'] or (row.get('links') or {}).get(project) == preferred:
                return self._select_existing(row)
        context, opened = self.host._service._resource_project(project)
        if context is None or project in self.host._project_closes:
            raise ValueError('目标项目暂不可访问。')
        with self._read_project_db(context) as db:
            found = db.execute('SELECT payload FROM chat_sessions WHERE id=?', (preferred,)).fetchone()
            saved_name = db.execute('SELECT payload FROM settings WHERE name=?',
                                    ('ai_display_title:chat:' + preferred,)).fetchone()
        if not found:
            raise ValueError('所选历史会话已不存在。')
        record = json.loads(found[0])
        if record.get('id') != preferred:
            raise ValueError('原项目历史会话身份已变化。')
        # External principals and diagnostic records retain their original read/approval surface.
        if (source_identity(record.get('source')) != source_identity(None) or record.get('thread_root')
                or record.get('batch_parent') or record.get('source_report_id')
                or (record.get('profile') or {}).get('protocol') == 'zcode'):
            if not opened:
                raise ValueError('请先打开原项目以查看这条记录。')
            chat = self.host._project_chat(context)
            view = chat.execute('ai_chat_select', (preferred,))
            return WorkspaceChatRoute('', project, view, self.snapshot())
        identifier = uuid4().hex
        row = dict(id=identifier, created=record['created'], title=record.get('title') or '新会话',
                   workspace_conversation=True, project=project, active_link=project, links={project: preferred},
                   profile=record.get('profile'), engine='native',
                   permission_mode=normalize_permission(record.get('permission_mode', ASK)))
        if saved_name:
            row['manual_title'] = self.redactor.text(clean_title(json.loads(saved_name[0])))
        self.store.create_chat(row)
        self._restore_permission(row)
        return self._select_existing(row)

    def _select_existing(self, row):
        """Restore an existing conversation without creating or rewriting any link."""
        project = row.get('active_link') or row.get('project')
        child = (row.get('links') or {}).get(row.get('active_link'))
        if (child and not row.get('public_target') and (not row.get('setup_id') or row.get('setup_paused')) and project in self.host._service.projects.opened
                and project not in self.host._project_closes):
            chat = self.host._project_chat(self.host._context(project))
            view = chat.snapshot()
            if view.selected != child:
                view = chat.execute('ai_chat_select', (child,))
            self._bind_permission(chat, child, row)
        else:
            child = None
        self.selected = row['id']
        self.store.set_setting('workspace_chat_selected', self.selected)
        if child:
            return self._project_pending_route() or WorkspaceChatRoute(
                self.selected, project, view, self.snapshot(), self._history(row, omit=project))
        return self.snapshot()

    def _message(self, identifier, role, text, kind='text', **metadata):
        if self.applying and self.applying[0] == identifier:
            turn = self.applying[1]
            if role == 'user':
                return  # The request and its original text were persisted before dispatch.
            metadata.update(workspace_request_id=turn.request_id, context_usage=turn.usage)
            metadata.setdefault('model_project', turn.binding[2])
        message = ConversationMessage(role, self.redactor.text(text), kind,
                                      created=datetime.now().astimezone().isoformat(timespec='microseconds'))
        self.store.append_chat(identifier, dict(asdict(message), **metadata))
        if role == 'assistant' and metadata.get('public_request_id'):
            self._updated_transcripts.add(identifier)

    def _new(self, project='', engine='native', *, link=True):
        if engine not in ('native', 'zcode') or engine == 'zcode' and not project:
            raise ValueError('无项目的普通聊天使用原生 Agent；ZCode 会话请在明确项目中新建。')
        if project and project not in self.host._service.projects.opened:
            raise ValueError('目标项目已关闭，请重新选择')
        if engine == 'zcode':
            from src.services.zcode_model_binding import chat_zcode_profile
            profile = chat_zcode_profile(self.store)
        else:
            profile = self._profile()
            if profile is None and project and not self.store.setting('selected_profile', ''):
                # Adopt an explicitly selected project model only when the operator
                # starts a new chat on that project and no global selection exists.
                local_store = self.host._models().store(self.host._context(project))
                selected = local_store.setting('selected_profile', '')
                profile = next((p for p in self.store.profiles() if p.id == selected), None)
                if profile:
                    self.store.set_setting('selected_profile', profile.id)
            if profile and not self.store.setting('selected_profile', ''):
                self.store.set_setting('selected_profile', profile.id)
        identifier = uuid4().hex
        self.store.create_chat(dict(id=identifier, created=timestamp(), title='新会话',
                                    workspace_conversation=True, project=project,
                                    profile=asdict(profile) if profile else None, engine=engine,
                                    links={}, active_link='', permission_mode=normalize_permission(
                                        self.store.setting('chat_permission_mode', ASK))))
        self._restore_permission(self._row(identifier))
        self.selected = identifier
        self.store.set_setting('workspace_chat_engine', engine)
        self.host._emit('[AI助手] 已新建全局会话')
        if link and project and profile and profile.model:
            try:
                return self._link(identifier, project)
            except ValueError as error:
                self._message(identifier, 'assistant', str(error), 'workspace_local')

    def _link(self, identifier, project, *, remember=True):
        """User explicitly selected this target. Create/select only, never send."""
        row = self._row(identifier)
        if project not in self.host._service.projects.opened or project in self.host._project_closes:
            raise ValueError('目标项目尚未打开')
        chat = self.host._project_chat(self.host._context(project))
        links = dict(row.get('links') or {})
        session = links.get(project)
        profile = ProviderProfile(**row['profile']) if row.get('profile') else self._profile()
        if not session:
            if not profile or not profile.model:
                raise ValueError('请先保存并选择 AI 模型连接')
            if not same_model_connection(current_profile(self.store, profile), profile):
                raise ValueError('会话模型已变化，请新建会话')
        current = chat.snapshot()
        if current.selected != session and (current.running or current.routing or current.session_approval
                                            or current.operator_review):
            raise ValueError('目标项目当前会话正在处理请求或等待确认，请先处理原请求。')
        if session:
            view = current if current.selected == session else chat.execute('ai_chat_select', (session,))
        else:
            view = chat.new_local_thread(profile)
            links[project] = view.selected
        self._bind_permission(chat, view.selected, row)
        self.selected = identifier
        self.store.set_setting('workspace_chat_selected', identifier)
        changes = dict(links=links, profile=asdict(profile) if profile else None, pending_project_choices=[])
        if remember:
            self._pause_target_work(row, project)
            self.public_tools.leave_target(identifier)
            changes.update(active_link=project, project=project)
        self.store.update_chat(identifier, **changes)
        self.host._emit(('[AI助手] 会话切换到项目 ' if remember else '[AI助手] 本次查询目标项目 ') + project)
        current_view = None
        active = row.get('active_link')
        if not remember and active and active != project and active in self.host._ai_chats:
            original = self.host._ai_chats[active].snapshot()
            if original.selected == links.get(active):
                current_view = original
        return WorkspaceChatRoute(identifier, project, view, self.snapshot(),
                                  self._history(row=self._row(identifier), omit=project),
                                  temporary_target=not remember, current_project_view=current_view)

    def _pause_target_work(self, row, new_project):
        if new_project == row.get('project', ''):
            return
        identifier = row['id']
        turn = self.pending.pop(identifier, None)
        if turn:
            self.detached[identifier, turn.request_id] = turn
        if row.get('setup_id') and not row.get('setup_paused'):
            self.store.update_chat(identifier, setup_paused=True, setup_project=row.get('project', ''))

    def _history(self, row, omit=None, *, model_input=False):
        """Merge this root's transcript and verified execution references."""
        local = self._recent_messages(row['id'])
        mirrors = {m['workspace_request_id']: m['mirrored_project'] for m in local
                   if m.get('workspace_request_id') and m.get('mirrored_project')}
        forwards = {m['workspace_request_id']: m['forwarded_project'] for m in local
                    if m.get('workspace_request_id') and m.get('forwarded_project')}
        questions = {m['workspace_request_id']: m['text'] for m in local
                     if m.get('role') == 'user' and m.get('workspace_request_id')}
        mirrored = {m.get('workspace_request_id') for m in local if omit and m.get('mirrored_project') == omit}
        forwarded = {m.get('workspace_request_id') for m in local if omit and m.get('forwarded_project') == omit
                     and m.get('workspace_request_id')}
        messages = [ChatMessageView(m['role'], m['text'], m['created'], m['kind'], m.get('workspace_request_id', ''),
                                    project_id=(forwards.get(m.get('workspace_request_id')) if m['role'] == 'user'
                                                else '') or m.get('model_project', ''), stored_in_project=
                                    mirrors.get(m.get('workspace_request_id'), '') or
                                    (forwards.get(m.get('workspace_request_id'), '') if m['role'] == 'user' else ''))
                    for m in local if m.get('workspace_request_id') not in mirrored
                    and not (m['role'] == 'user' and m.get('workspace_request_id') in forwarded)]
        for project, session in (row.get('links') or {}).items():
            if project == omit:
                continue
            ctx, opened = self.host._service._resource_project(project)
            if ctx is None:
                messages.append(ChatMessageView('assistant', '项目 ' + project + ' 暂不可访问，原项目聊天记录仍保留。',
                                                '', 'workspace_local'))
                continue
            try:
                with self._read_project_db(ctx) as db:
                    items = db.execute(
                        "SELECT m.id,m.payload FROM chat_messages m JOIN chat_sessions s ON m.session_id=s.id "
                        "WHERE (s.id=? OR json_extract(s.payload,'$.thread_root')=?) "
                        "AND COALESCE(json_extract(s.payload,'$.batch_parent'),'')='' ORDER BY m.id DESC LIMIT 120",
                        (session, session)).fetchall()
                if items:
                    forwarded_inputs = [(m['forwarded_after_message'], questions[m['workspace_request_id']], m['created'])
                                        for m in local if m.get('forwarded_project') == project and
                                        'forwarded_after_message' in m and m.get('workspace_request_id') in questions]
                    handoff_time = ''
                    for position, payload in reversed(items):
                        m = json.loads(payload)
                        # A forwarded operator input is already displayed from the global request.
                        # Match only a copy written after its own handoff in this execution archive.
                        if m.get('role') == 'user':
                            match = next((entry for entry in forwarded_inputs
                                          if entry[0] < position and entry[1] == m.get('text')), None)
                            if match:
                                handoff_time = match[2]
                                forwarded_inputs.remove(match)
                                continue
                        if (m.get('workspace_request_id') or (model_input and m.get('diagnostic_supplement'))
                                or (row.get('engine') != 'zcode' and m.get('role') == 'system'
                                    and m.get('text', '').startswith('会话已创建；普通问答未绑定排查目标'))):
                            continue
                        created = m.get('created', '')
                        # Original project timestamps may only record the second of a reply.
                        if handoff_time and created[:19] == handoff_time[:19] and created < handoff_time:
                            created = handoff_time
                        messages.append(ChatMessageView(m['role'], m['text'], created, m.get('kind', 'text'),
                                                        project_id=project, stored_in_project=project))
            except (OSError, ValueError, sqlite3.Error):
                messages.append(ChatMessageView('assistant', '项目历史暂不可读 · ' + ctx.identity.name,
                                                '', 'workspace_local'))
        return tuple(sorted(messages, key=lambda m: m.created))

    @contextmanager
    def _read_project_db(self, context):
        from src.services.ai_project_store import readonly_database
        from src.services.project_store import ProjectStore
        ProjectStore._validate_paths(context)
        path = context.history / 'ai' / 'diagnostics.sqlite3'
        if path.resolve() != path or not path.is_file():
            raise ValueError('项目 AI 历史路径不可用')
        db = readonly_database(path)
        try:
            yield db
        finally:
            db.close()

    def _recent_messages(self, identifier, limit=120, store=None):
        store = store or self.store
        with store.lock:
            rows = store.db.execute('SELECT payload FROM chat_messages WHERE session_id=? ORDER BY id DESC LIMIT ?',
                                         (identifier, limit)).fetchall()
        return tuple(json.loads(value) for (value,) in reversed(rows))

    def _model_history(self, row, redactor, *, exclude_project=None, exclude_request=None):
        names = {p.project_id: p.name for p in self.projects()}
        history = []
        used = 0
        for message in reversed(self._history(row, model_input=True)):
            if (message.role not in ('user', 'assistant') or message.kind not in ('text', 'workspace_local')
                    or message.project_id == exclude_project or exclude_request and message.reply_id == exclude_request
                    or CREDENTIAL_INPUT.search(message.text) or is_operator_command(message.text)):
                continue
            name = names.get(message.project_id, message.project_id)
            text = (f'【{name}】' if name else '') + redactor.text(message.text)
            size = len(text.encode('utf-8'))
            if size + used > 12288:
                continue
            history.append((message.role, text))
            used += size
            if len(history) == 24:
                break
        return tuple(reversed(history))

    def _switch(self, identifier, text):
        row = self._row(identifier)
        _, matches = project_match(text, self.projects())
        if len(matches) != 1:
            self.selected = identifier
            self.store.set_setting('workspace_chat_selected', identifier)
            self._message(identifier, 'user', text, 'workspace_local')
            choices = matches or self.projects()
            if row.get('pending_business'):
                permitted = row['pending_business']['choices']
                choices = tuple(p for p in choices if p.project_id in permitted)
            self.store.update_chat(identifier, pending_project_choices=[p.project_id for p in choices])
            listing = '\n'.join(f'{i}. {p.name} · {p.project_id}' for i, p in enumerate(choices, 1))
            self._message(identifier, 'assistant', '请选择要切换的项目：\n' + listing if listing else
                          '当前没有打开的项目。', 'workspace_local')
            return self.snapshot()
        target = matches[0]
        pending = row.get('pending_business')
        if pending:
            if target.project_id not in pending['choices']:
                self._message(identifier, 'assistant', '请选择本次请求列出的有效项目，或回复取消。', 'workspace_local')
                return self.snapshot()
            self.store.update_chat(identifier, pending_business=None, pending_project_choices=[])
            self._message(identifier, 'user', text, 'workspace_local')
            return self._business(self._row(identifier), pending['text'], pending['kind'], target=target,
                                  request_id=pending.get('request_id', ''))
        if not row.get('profile') and not self._profile():
            self._pause_target_work(row, target.project_id)
            self.public_tools.leave_target(identifier)
            self.selected = identifier
            self.store.set_setting('workspace_chat_selected', identifier)
            self.store.update_chat(identifier, project=target.project_id, active_link='', pending_project_choices=[])
            self._message(identifier, 'user', text, 'workspace_local')
            self._message(identifier, 'assistant', '当前会话目标：' + target.name + '。可先查询本地项目数据。', 'workspace_local')
            return self.snapshot()
        # Only the operator's explicit selection creates the new local context.
        result = self._link(identifier, target.project_id)
        self._message(identifier, 'user', text, 'workspace_local')
        self._message(identifier, 'assistant', '当前会话目标：' + target.name, 'workspace_local')
        return replace(result, workspace_view=self.snapshot(), prior_messages=self._history(self._row(identifier), omit=target.project_id))

    def _project_list(self):
        return '\n'.join(f'- {p.name} · {p.test_type} · {p.state_text} · {p.project_id}'
                         for p in self.projects()) or '当前没有打开的项目。'

    def _local_answer(self, row, text):
        projects = self.projects()
        identifier = row['id']
        explicit, matches = project_match(text, projects)
        if len(matches) > 1:
            return '匹配多个项目，请回复「切换项目 完整项目ID」：\n' + '\n'.join(
                f'- {p.name} · {p.project_id}' for p in matches)
        if explicit:
            if not matches:
                return '未找到明确的打开项目。\n' + self._project_list()
            self.store.update_chat(identifier, project=matches[0].project_id)
            return '当前会话目标已切换至 ' + matches[0].name + '。'
        if any(phrase in text for phrase in ('有哪些项目', '项目列表', '列出项目', '哪些项目')):
            return self._project_list()
        if (re.search(r'环境配置|测试配置|通道配置|接线配置', text)
                and re.search(r'查|看|列|哪些|什么|详情|告诉', text)
                and not re.search(r'修改|改成|保存到|更新|删除|密码', text)):
            from types import SimpleNamespace
            from src.models.capabilities import CapabilityAuthority
            from src.services.chat_project_configuration import ChatProjectConfiguration, configuration_question
            query = configuration_question(text)
            recent = {item['project_id']: item['name'] for item in self.host._service.recent}
            recent.update({p.project_id: p.name for p in projects})
            if query and query.get('project'):
                candidates = tuple(SimpleNamespace(project_id=key, name=name) for key, name in recent.items()
                                   if query['project'].casefold() in (key.casefold(), name.casefold()))
                matches = candidates
                if len(matches) != 1:
                    return '请指定唯一的项目 ID。\n' + '\n'.join(f'- {name} · {key}' for key, name in recent.items())
            else:
                _, matches = project_match(text, tuple(SimpleNamespace(project_id=key, name=name)
                                                        for key, name in recent.items()))
                if len(matches) > 1:
                    return '匹配多个项目，请指定唯一的项目 ID。\n' + '\n'.join(
                        f'- {p.name} · {p.project_id}' for p in matches)
            target_id = row.get('project')
            target = matches[0] if matches else (SimpleNamespace(project_id=target_id, name=recent[target_id])
                                                if target_id in recent else None)
            if not matches and '项目' in text and not any(v in text for v in ('当前项目', '本项目', '这个项目')):
                return '请明确要查看的项目。\n' + self._project_list()
            if target is None:
                return '请明确要查看的项目。\n' + self._project_list()
            context, opened = self.host._service._resource_project(target.project_id)
            if context is None or target.project_id in self.host._project_closes:
                return '目标项目暂不可访问，请重新核对。'
            reader = ChatProjectConfiguration(SimpleNamespace(context=context, workspace=self.host._service),
                                              register=False)
            args = dict(query or {}, project=target.project_id)
            args.setdefault('section', 'environment' if '环境配置' in text or '接线配置' in text or '通道配置' in text else 'all')
            authority = CapabilityAuthority('local', identifier, uuid4().hex, ())
            value = reader.read(args, authority)
            if not row.get('active_link') and not temporary_project_query(text):
                self.store.update_chat(identifier, project=target.project_id)
            return json.dumps(value, ensure_ascii=False, indent=2)
        if any(phrase in text for phrase in ('进度', '测试状态', '挂测状态', '运行状态', '跑到哪', '跑了多少')):
            if not matches and '项目' in text and not any(v in text for v in ('当前项目', '本项目', '这个项目')):
                return '未找到明确的打开项目。\n' + self._project_list()
            target = matches[0] if matches else next(
                (p for p in projects if p.project_id == row.get('project')), None)
            if not target:
                return '请明确要查看的项目。\n' + self._project_list()
            if not row.get('active_link') and not temporary_project_query(text):
                self.store.update_chat(identifier, project=target.project_id)
            return '\n'.join((f'{target.name} · {target.project_id}', target.state_text,
                              '进度：' + (target.progress_text or '未提供'),
                              '批次：' + (target.run_id or '无')))
        return None

    def _business(self, row, text, kind, target=None, request_id=''):
        identifier = row['id']
        if self.applying and self.applying[0] == identifier and not request_id:
            request_id = self.applying[1].request_id
        projects = tuple(p for p in self.projects() if p.project_id in self.host._service.projects.opened
                         and p.project_id not in self.host._project_closes)
        _, named = project_match(text, projects)
        candidates = tuple(p for p in projects if kind not in ('power', 'readiness') or p.project_type in ('', 'power_cycle'))
        if (row.get('public_target') and target is None and not named and not explicit_dut_change(text)):
            self._message(identifier, 'assistant', '当前目标是' + self._public_target_label(row) + '。请明确本次项目名称或项目内的 DUT。', 'workspace_local')
            return self.snapshot()
        if target is not None:
            candidates = tuple(p for p in candidates if p.project_id == target.project_id)
        elif named:
            candidates = tuple(p for p in candidates if p in named)
        elif row.get('project'):
            candidates = tuple(p for p in candidates if p.project_id == row['project'])
        elif '项目' in text and not re.search(r'当前项目|本项目|这个项目|该项目', text):
            candidates = ()
        if kind == 'power' and not projects and not row.get('project'):
            self._start_setup(identifier, '')
            self._message(identifier, 'assistant', '先选择或创建本次挂测项目。', 'workspace_local')
            return self.snapshot()
        if len(candidates) != 1:
            self._message(identifier, 'user', text, 'workspace_local')
            choices = [p.project_id for p in candidates]
            self.store.update_chat(identifier, pending_business=dict(text=self.redactor.text(text), kind=kind,
                                   choices=choices, request_id=request_id) if choices else None,
                                   pending_project_choices=choices)
            notice = ('这次要办理哪个项目？\n' + '\n'.join(f'{i}. {p.name} · {p.project_id}' for i, p in enumerate(candidates, 1))
                      if choices else '没有符合本次请求的已打开项目，请打开对应项目或明确目标项目。')
            self._message(identifier, 'assistant', notice, 'workspace_local')
            return self.snapshot()
        target = candidates[0]
        if row.get('public_target') and kind == 'project' and explicit_dut_change(text):
            configured = self.host._project_chat(self.host._context(target.project_id)).handoff.configured_targets()
            if not set(explicit_dut_change(text)) <= {t.channel for t in configured}:
                self._message(identifier, 'assistant', '所选 DUT 未在目标项目配置，当前临时目标已保留。', 'workspace_local')
                return self.snapshot()
        self.store.update_chat(identifier, pending_business=None, pending_project_choices=[])
        if kind in ('configuration', 'progress', 'readiness'):
            if kind == 'readiness':
                execution = self.host._execution(self.host._context(target.project_id))
                answer = execution.power_configuration_status()
            elif kind == 'progress':
                answer = f'{target.name} · {target.state_text}\n批次：{target.run_id or "无"}\n进度：{target.progress_text or "未提供"}'
            else:
                # Keep project configuration local and read it through the existing scoped service.
                answer = self._local_answer(dict(row, project=target.project_id), text)
                if answer is None:
                    answer = self._local_answer(dict(row, project=target.project_id), '查看当前项目测试配置')
            self._message(identifier, 'assistant', answer, 'workspace_local')
            return self.snapshot()
        enabled = set()
        if kind == 'power' and (target.active_task_count or target.observed_active_task_count):
            self._message(identifier, 'assistant', f'{target.name} · {target.state_text}\n批次：{target.run_id or "无"}\n进度：{target.progress_text or "未提供"}', 'workspace_local')
            return self.snapshot()
        if kind == 'power':
            numbers = {int(n) for n in re.findall(DUT_REFERENCE, text, re.I)}
            enabled = {c.number for c in (target.saved_channel_bindings or ()) if c.enabled}
            linked = (row.get('links') or {}).get(target.project_id)
            if not numbers and linked:
                chat = self.host._project_chat(self.host._context(target.project_id))
                from src.services.ai_chat_targets import selected_channels
                root = chat.conversation.router.chat_targets.root(chat.store.chat(linked))
                numbers = set(selected_channels(root))
            # The original GUI confirmation uses the saved enabled set.
            if numbers and numbers != enabled:
                self._message(identifier, 'user', text, 'workspace_local')
                self._message(identifier, 'assistant', '本次指定的 DUT 与项目已保存勾选通道不同，请在环境配置核对并保存本批参测通道后再启动。', 'workspace_local')
                return self.snapshot()
        temporary = kind == 'project' and temporary_project_query(text)
        route = self._link(identifier, target.project_id, remember=not temporary)
        metadata = {}
        if kind == 'project':
            chat = self.host._project_chat(self.host._context(target.project_id))
            with chat.store.lock:
                metadata['forwarded_after_message'] = chat.store.db.execute('SELECT COALESCE(MAX(id),0) FROM chat_messages').fetchone()[0]
            if row.get('engine') != 'zcode':
                chat.set_global_history(route.project_view.selected, self._model_history(
                    self._row(identifier), self.redactor, exclude_project=target.project_id, exclude_request=request_id),
                    request_text=text)
        self._message(identifier, 'assistant', '本次请求目标：' + target.name, 'workspace_local',
                      model_project=target.project_id,
                      forwarded_project=target.project_id if kind == 'project' else '', **metadata)
        if kind == 'power':
            if row.get('engine') != 'zcode' and self.permission(identifier)[0] == FULL:
                if not request_id or not explicit_power_start(text, target):
                    self._message(identifier, 'assistant', '请明确说明是否现在启动目标项目的开关机挂测。', 'workspace_local')
                    return self.snapshot()
                chat = self.host._project_chat(self.host._context(target.project_id))
                job = chat.start_global_power(route.project_view.selected, request_id, tuple(sorted(enabled)), text)
                self._message(identifier, 'assistant', f'{target.name} 已提交开关机挂测，任务 {job}。',
                              'workspace_local', model_project=target.project_id, job_id=job)
                self.host._emit(f'[AI助手] {target.name} 已提交开关机挂测 · {job}')
                return replace(route, workspace_view=self.snapshot(),
                               prior_messages=self._history(self._row(identifier), omit=target.project_id))
            self._message(identifier, 'user', text, 'workspace_local')
            self._message(identifier, 'assistant', '已识别为开关机挂测启动请求，请核对原启动预览中的实际通道和轮数后确认。', 'workspace_local')
            self.host._emit('[AI助手] 请求开关机挂测预览 · ' + target.name)
        return replace(route, workspace_view=self.snapshot(), prior_messages=self._history(self._row(identifier), omit=target.project_id),
                       power_preview=kind == 'power', power_channels=tuple(sorted(enabled)),
                       forward_text=text if kind != 'power' else '')

    def _binding(self, row, text=''):
        project = row.get('project', '')
        setup = self.host._power_setup
        state = setup.state if row.get('setup_id') and setup else None
        panel = self.host._ai_chats.get(project)
        session = panel.selected if panel and row.get('active_link') else ''
        available = self.projects()
        _, named = project_match(text, available)
        target_ids = {p.project_id for p in named}
        if project:
            target_ids.add(project)
        projects = tuple((p.project_id, p.saved_revision, p.run_id) for p in available
                         if not target_ids or p.project_id in target_ids)
        return (projects, session, project, row.get('active_link'), row.get('setup_id'), self.setup_owner,
                (state['id'], state['stage'], json.dumps(state['draft'], sort_keys=True)) if state else None,
                self.permission(row['id']), row.get('public_target'))

    def _send(self, identifier, text, generation=None):
        row = self._row(identifier)
        if identifier != self.selected:
            raise ValueError('会话已切换。')
        text = text.strip()
        if not 1 <= len(text) <= 32768:
            raise ValueError('请输入 1 至 32768 字符')
        if re.fullmatch(r'(?:请|帮我)?(?:查看|显示|查询|看下)?当前目标(?:是什么|是哪个)?[？?。]?', text):
            self._message(identifier, 'user', text, 'workspace_local')
            self._message(identifier, 'assistant', '当前目标：' + self._target_label(row), 'workspace_local')
            return
        if row.get('engine') != 'zcode' and is_operator_command(text):
            if not row.get('project') or row.get('public_target'):
                self._message(identifier, 'assistant', '请先选择执行该本地指令的项目，然后重新发送原指令。', 'workspace_local')
                return
            route = self._link(identifier, row['project'])
            return replace(route, forward_text=text)
        if row.get('engine') != 'zcode' and self.public_tools.handle(identifier, text):
            return
        if (identifier in self.pending or row.get('setup_id')) and text.startswith('切换项目'):
            return self._switch(identifier, text)
        if identifier in self.pending:
            raise ValueError('上一轮仍在执行。')
        if row.get('engine') == 'zcode':
            kind = zcode_workspace_operation(text)
            if kind == 'power':
                return self._business(row, text, kind)
            if kind == 'consult':
                notice = ('本次未发起挂测。已运行的挂测请使用原任务的安全停止入口。'
                          if re.search(r'先别|不要|不用|暂不|取消|停止', text) else
                          '开关机挂测使用项目详情中的开关机测试。配置保存后可请求启动预览。')
                self._message(identifier, 'user', text, 'workspace_local')
                self._message(identifier, 'assistant', notice, 'workspace_local')
                return
        setup_view = self._setup_view(row)
        if row.get('setup_id') and not row.get('setup_paused'):
            if text.startswith('{'):
                if not setup_view or setup_view.get('locked') or setup_view['busy'] or setup_view.get('review'):
                    raise ValueError('准备信息当前不可修改，请先核对原准备步骤。')
                self._setup_action(identifier, 'setup_send', text)
                self._message(identifier, 'user', text, 'workspace_local')
                return
        if CREDENTIAL_INPUT.search(text):
            raise ValueError('登录和推送凭据请在本机配置窗口输入。')
        frozen = ProviderProfile(**row['profile']) if row.get('profile') else None
        if not frozen:
            frozen = self._profile()
            if not frozen or not frozen.model:
                raise ValueError('请先保存并选择 AI 模型连接')
            self.store.update_chat(identifier, profile=asdict(frozen))
        profile = current_profile(self.store, frozen)
        if not profile or not same_model_connection(frozen, profile) or not profile.model:
            raise ValueError('会话模型已变化，请新建会话；原记录保留')
        if profile.protocol == 'zcode':
            raise ValueError('请选择明确项目，使用原项目 ZCode 会话；无项目普通问答不运行 CLI。')
        key = self.store.key(profile)
        redactor = DiagnosticRedactor((key,))
        question = self.redactor.text(redactor.text(text))
        candidates = tuple(row.get('pending_project_choices') or ())
        context = dict(bound=bool(row.get('project')), candidate_count=len(candidates),
                       pending_action=(row.get('pending_business') or {}).get('kind', ''),
                       has_preparation=bool(self.setup_owner), model=profile.model)
        if row.get('public_target'):
            context.update(bound=False, current_target=self._public_target_label(row),
                           connection_live=self.public_tools.is_open(identifier))
        elif row.get('project'):
            context.update(current_target=self._target_label(row))
        if setup_view:
            if not same_model_connection(self._profile(), profile):
                raise ValueError('挂测准备会话的模型已变化，请恢复原模型后继续。')
            coordinator = self.host._power_setup
            context.update(coordinator.model_context(), prompt=setup_view['prompt'])
        if candidates:
            names = {p.project_id: p.name for p in self.projects()}
            context['candidates'] = [names.get(key, '已关闭') for key in candidates]
        history = [dict(role='system', content=system_prompt(redactor.object(public_value(context))))]
        history.extend(dict(role=role, content=content) for role, content in self._model_history(row, redactor))
        history.append(dict(role='user', content=question))
        client = DiagnosticModelClient(profile, key, redactor)
        request_id = uuid4().hex
        try:
            estimate = len(redactor.dumps(client.request_payload(history, (TOOL,))).encode('utf-8'))
            usage = request_usage(profile, context_capacity(self.store, profile), estimate, 0)
            self._message(identifier, 'user', question, workspace_request_id=request_id, context_usage=usage,
                          model_project=row.get('project', ''))
        except Exception:
            client.session.close()
            raise
        stop, result = Event(), []

        def stream(fragment):
            if not stop.is_set():
                turn.partial = redactor.stream_text(fragment)

        def query():
            try:
                reply = client.complete(history, tools=(TOOL,), stop=stop, on_text=stream)
                output = reply.history[len(history):] or [dict(role='assistant', content=reply.text, calls=reply.calls)]
                counted = reply_usage(usage, reply.usage, profile.protocol, output, redactor.dumps)
                try:
                    result.append((interpret(reply), counted, ''))
                except (ValueError, TypeError, KeyError, AttributeError) as error:
                    result.append((None, counted, '模型动作无效：' + redactor.text(str(error))))
            except Exception as error:
                result.append((None, usage, '模型请求失败，请检查模型连接后重试。' + redactor.text(str(error))[:240]))
            finally:
                client.session.close()

        thread = Thread(target=query, name='qt-workspace-model', daemon=True)
        turn = PendingTurn(thread, stop, result, profile, request_id, usage, text,
                           generation, self._binding(row, text), candidates)
        self.pending[identifier] = turn
        thread.start()
        self.host._emit('[AI助手] 已提交会话模型请求')

    def _apply(self, row, turn, decision):
        identifier, action = row['id'], decision.action
        if action == 'public_operation':
            return self.public_tools.handle_model(identifier, turn.text, decision.fields, turn.request_id)
        if (row.get('public_target') and action in ('power_preview', 'readiness', 'progress', 'configuration', 'project_request')
                and not project_match(turn.text, self.projects())[1] and not explicit_dut_change(turn.text)):
            self._message(identifier, 'assistant', '当前目标：' + self._public_target_label(row) +
                          '。若要使用已保存项目的能力，请指定项目名称或项目内的 DUT。', 'workspace_local', model_project='')
            return
        if not action:
            project = row.get('active_link')
            session = (row.get('links') or {}).get(project)
            if (not session or row.get('public_target') or row.get('setup_id') and not row.get('setup_paused')
                    or project not in self.host._service.projects.opened or project in self.host._project_closes):
                self._message(identifier, 'assistant', decision.text, model_project='' if row.get('public_target') else turn.binding[2])
                return
            chat = self.host._project_chat(self.host._context(project))
            for role, text in (('user', turn.text), ('assistant', decision.text)):
                item = asdict(ConversationMessage(role, self.redactor.text(text)))
                item.update(workspace_request_id=turn.request_id)
                if role == 'assistant':
                    item.update(reply_id=turn.request_id, stream_state='completed')
                chat.store.append_chat(session, item)
            chat.store.update_chat(session, context_usage=turn.usage)
            self._message(identifier, 'assistant', decision.text, mirrored_project=project)
            # Plain text is already stored on its original thread. Only a live
            # presentation needs a route back to that panel.
            if self.selected == identifier and chat.snapshot().selected == session:
                return self._select_existing(row)
            return
        if action != 'select_candidate' and row.get('resume_setup_session'):
            self.store.update_chat(identifier, resume_setup_session='')
        if action == 'select_candidate':
            if not 1 <= decision.choice <= len(turn.candidates):
                raise ValueError('请选择本次请求列出的有效项目。')
            key = turn.candidates[decision.choice - 1]
            return self._switch(identifier, '切换项目 ' + key)
        if action == 'cancel_choice':
            self.store.update_chat(identifier, pending_business=None, pending_project_choices=[])
            self._message(identifier, 'assistant', '已取消待选择项目的请求。', 'workspace_local')
            return
        if action == 'switch_project':
            _, matches = project_match(turn.text, self.projects())
            if len(matches) == 1:
                return self._switch(identifier, '切换项目 ' + matches[0].project_id)
            return self._switch(identifier, turn.text)
        if row.get('pending_business') and action not in ('switch_project', 'select_candidate'):
            self.store.update_chat(identifier, pending_business=None, pending_project_choices=[])
        if action == 'list_projects':
            self._message(identifier, 'assistant', self._project_list(), 'workspace_local')
            return
        if action == 'power_preview' and self.setup_owner and self.setup_owner != identifier:
            _, named = project_match(turn.text, self.projects())
            targets = named or tuple(p for p in self.projects() if p.project_type in ('', 'power_cycle')
                                     and (not row.get('project') or p.project_id == row['project']))
            if len(targets) == 1 and targets[0].overview_task_count:
                return self._business(row, turn.text, 'progress', target=targets[0])
        if action in ('setup', 'power_preview') and self.setup_owner and self.setup_owner != identifier:
            owner = self._row(self.setup_owner)
            _, named = project_match(turn.text, self.projects())
            requested_project = named[0].project_id if len(named) == 1 else row.get('project')
            owner_project = owner.get('setup_project') if owner.get('setup_paused') else owner.get('project')
            if action == 'setup' or not requested_project or requested_project == owner_project:
                view = self._setup_view(owner)
                self.store.update_chat(identifier, resume_setup_session=self.setup_owner)
                self._message(identifier, 'assistant', '已有挂测准备会话「' +
                              (owner.get('manual_title') or clean_title(self.store.first_chat_question(owner['id'])) or owner['title']) + '」。' +
                              (view['prompt'] if view else '请重新打开原项目。'), 'workspace_local')
                return
        if action in ('setup', 'setup_fields'):
            if action == 'setup_fields' and not row.get('setup_id'):
                raise ValueError('当前会话没有挂测准备任务。')
            if row.get('setup_paused'):
                if action == 'setup_fields':
                    raise ValueError('请先恢复原挂测准备，再修改准备信息。')
                self._start_setup(identifier, row.get('setup_project', ''))
                row = self._row(identifier)
            if row.get('setup_id'):
                setup = self._setup_view(row)
                if not setup or setup.get('locked') or setup['busy'] or setup.get('review'):
                    raise ValueError('准备信息当前不可修改，请先核对原准备步骤。')
            opening = not row.get('setup_id')
            if opening:
                project = '' if decision.new_project or 'create' in decision.fields else row.get('project', '')
                self._start_setup(identifier, project)
            try:
                self.host._power_setup.apply_model_fields(turn.text, decision.fields)
            except (ValueError, TypeError, KeyError, OSError):
                if opening:
                    self.store.update_chat(identifier, setup_id=None, project=row.get('project', ''),
                                           active_link=row.get('active_link', ''))
                    self.store.set_setting('workspace_chat_setup_owner', '')
                    self.setup_owner = ''
                raise
            self._message(identifier, 'assistant', '本轮准备信息已核对。', 'workspace_local')
            return
        if row.get('setup_id') and not row.get('setup_paused') and action == 'readiness':
            setup = self._setup_view(row)
            self._message(identifier, 'assistant', setup['prompt'], 'workspace_local')
            return
        if row.get('setup_id') and not row.get('setup_paused') and action == 'power_preview':
            _, named = project_match(turn.text, self.projects())
            if not named or any(p.project_id == row.get('project') for p in named):
                self._message(identifier, 'assistant', self._setup_view(row)['prompt'], 'workspace_local')
                return
        if action == 'configuration':
            answer = self._local_answer(row, turn.text)
            if answer is not None and not answer.startswith('请明确要查看的项目'):
                self._message(identifier, 'assistant', answer, 'workspace_local')
                return
        kind = {'power_preview': 'power', 'project_request': 'project'}.get(action, action)
        return self._business(row, turn.text, kind)

    def poll(self, *, deliver=False, generation=None):
        route = None
        self.public_tools.poll()
        for key, turn in tuple(self.detached.items()):
            if turn.thread.is_alive():
                continue
            del self.detached[key]
            decision, usage, error = turn.result[0] if turn.result else (None, turn.usage, '原请求未完成。')
            if turn.stop.is_set():
                detail = '已停止原目标的回复。'
            elif error:
                detail = error
            elif decision and not decision.action:
                detail = decision.text
            else:
                detail = '目标已切换，原请求的操作尚未提交。'
            self._message(key[0], 'assistant', detail, workspace_request_id=turn.request_id,
                          context_usage=usage, model_project=turn.binding[2])
            self._updated_transcripts.add(key[0])
        for identifier, turn in tuple(self.pending.items()):
            if turn.thread.is_alive():
                continue
            decision, counted, error = turn.result[0] if turn.result else (None, turn.usage, '模型请求未完成，请重试。')
            row = self._row(identifier)
            stale = self.selected != identifier or (deliver and turn.generation != generation)
            cancelled = turn.stop.is_set() or (stale and decision and decision.action)
            if decision and (decision.action or row.get('active_link')) and not (deliver or cancelled):
                continue  # Only a poll for the current presentation may consume an action.
            del self.pending[identifier]
            state = 'failed'
            if cancelled:
                state, error = 'cancelled', '本轮已取消或会话已切换。'
            elif not same_model_connection(current_profile(self.store, turn.profile), turn.profile):
                error = '模型连接已变化，请重新发送。'
            elif row.get('setup_id') and not same_model_connection(self._profile(), turn.profile):
                error = '准备模型已变化，请核对后重新发送。'
            elif ((decision and decision.action and self._binding(row, turn.text) != turn.binding)
                  or (row.get('project', ''), row.get('active_link'), row.get('setup_id')) != turn.binding[2:5]
                  or tuple(row.get('pending_project_choices') or ()) != turn.candidates):
                error = '目标或准备阶段已变化，请重新发送。'
            elif not error:
                turn.usage = counted
                self.applying = identifier, turn
                try:
                    result = self._apply(row, turn, decision)
                    if isinstance(result, WorkspaceChatRoute):
                        route = result
                    self.host._emit('[AI助手] ' + (decision.action or '问答') + ' · 本轮已处理')
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    error = self.redactor.text(str(exc))
                finally:
                    self.applying = None
            if error:
                receipt = dict(counted, state=state) if counted.get('basis') == 'reply' else failed_usage(turn.usage, state)
                self._message(identifier, 'system', error, 'error', workspace_request_id=turn.request_id, context_usage=receipt)
                self.host._emit('[AI助手] ' + error, 'WARN')
        setup = self.host._power_setup
        if setup and setup.state and self.setup_owner and monotonic() >= self._next_setup_poll:
            self._next_setup_poll = monotonic() + 1.0
            project = setup.state['project']
            if (not project or project in self.host._service.projects.opened
                    and project not in self.host._project_closes) and not self.host._closing.is_set():
                try:
                    setup.poll()
                except (ValueError, OSError):
                    # Keep the saved preparation state; a project may be closing.
                    pass

        if deliver and self.selected in self._updated_transcripts:
            self._updated_transcripts.discard(self.selected)
            return route or self._select_existing(self._row(self.selected))
        return route

    def _start_setup(self, identifier, project):
        row = self._row(identifier)
        if identifier in self.pending:
            raise ValueError('请先等待本轮回复')
        if self.setup_owner and self.setup_owner != identifier:
            # A preparation is never silently reset or taken over by another chat.
            owner = self._row(self.setup_owner)
            raise ValueError('已有挂测准备会话，请从会话列表继续：' + owner.get('title', '挂测准备'))
        if row.get('setup_id'):
            if row.get('setup_paused'):
                project_id = row.get('setup_project', '')
                if project and project != project_id:
                    raise ValueError('已有挂测准备，请选择原准备任务。')
                self.store.update_chat(identifier, setup_paused=False, project=project_id, active_link='')
                return
            view = self._setup_view(row)
            if view and project not in ('', view['project']):
                raise ValueError('当前准备任务绑定其他项目，不能切换目标')
            return
        frozen = ProviderProfile(**row['profile']) if row.get('profile') else None
        if frozen and frozen.protocol == 'zcode':
            raise ValueError('挂测准备使用原生 Agent，请新建原生 Agent 会话后继续。')
        if frozen and not same_model_connection(frozen, self._profile()):
            raise ValueError('当前聊天模型与挂测准备模型不一致，请新建当前模型会话。')
        if self.host._power_setup is None:
            from src.services.qt_power_setup import QtPowerSetup
            self.host._power_setup = QtPowerSetup(self.host)
        setup = self.host._power_setup
        view = setup.open(project, from_workspace=not project)
        self.setup_owner = identifier
        self.store.set_setting('workspace_chat_setup_owner', identifier)
        self.store.update_chat(identifier, setup_id=view['id'], project=view['project'], active_link='')

    def _setup_view(self, row):
        if not row or not row.get('setup_id') or row.get('setup_paused') or row['id'] != self.setup_owner:
            return None
        setup = self.host._power_setup
        if setup is None or setup.state is None:
            if row.get('project') and row['project'] not in self.host._service.projects.opened:
                return None
            from src.services.qt_power_setup import QtPowerSetup
            setup = self.host._power_setup = QtPowerSetup(self.host)
            view = setup.open(row.get('project', ''), from_workspace=not row.get('project'))
        else:
            view = setup.view()
        if view['id'] != row['setup_id']:
            raise ValueError('准备会话已变化；原记录保留，请核对当前准备任务')
        if row.get('project') != view['project']:
            self.store.update_chat(row['id'], project=view['project'])
        if view['project'] and (view['project'] not in self.host._service.projects.opened
                               or view['project'] in self.host._project_closes):
            view = dict(view, locked=True, review=None, note='原项目已关闭，请重新打开后继续。')
        return view

    def _setup_action(self, identifier, operation, *args):
        if identifier != self.selected:
            raise ValueError('原准备会话已切换')
        row = self._row(identifier)
        view = self._setup_view(row)
        if not view or view.get('locked'):
            raise ValueError('当前会话没有挂测准备任务')
        if operation == 'setup_leave':
            setup = self.host._power_setup
            if (setup.probe or setup.state.get('start_pending') or setup.review
                    or (view.get('job') and view.get('active')) or
                    any(step.get('status') in ('running', 'unknown') for step in setup.state['steps'])):
                raise ValueError('准备仍有运行中或待核实任务，不可退出')
            self.store.update_chat(identifier, setup_id=None)
            self.store.set_setting('workspace_chat_setup_owner', '')
            self.setup_owner = ''
            self._message(identifier, 'system', '已退出挂测准备，本批留存记录保留。', 'workspace_local')
            return
        if operation == 'setup_send' and args and not args[0].lstrip().startswith('{'):
            profile = self._profile()
            frozen = ProviderProfile(**row['profile']) if row.get('profile') else None
            if not profile or not profile.model:
                raise ValueError('请先配置原生 Agent 模型')
            if frozen and not same_model_connection(frozen, profile):
                raise ValueError('准备会话的模型已变化，原草稿保留；请恢复原模型后继续。')
            if not frozen:
                self.store.update_chat(identifier, profile=asdict(profile))
        allowed = ('setup_send', 'setup_read', 'setup_review', 'setup_confirm',
                   'setup_cancel_review', 'setup_stop', 'setup_retry', 'setup_revise')
        if operation not in allowed:
            raise ValueError('未知准备操作')
        new_view = self.host._power_setup.execute(operation, (view['id'], *args))
        if operation == 'setup_confirm':
            self.host._publish()
            self._message(identifier, 'system', '已确认本步，按原流程处理。')
        self.store.update_chat(identifier, project=new_view['project'])

    def _request_details(self, identifier, messages):
        from src.services.qt_ai_chat import _saved_context_text, _usage_view

        if not messages:
            return None, ChatContextUsageView(), None
        latest = messages[-1]
        with self.store.lock:
            record = self.store.db.execute(
                "SELECT payload FROM chat_messages WHERE session_id=? AND "
                "json_type(payload,'$.context_usage')='object' ORDER BY id DESC LIMIT 1", (identifier,)).fetchone()
        model_message = json.loads(record[0]) if record else {}
        saved = model_message.get('context_usage')
        pending = self.pending.get(identifier)
        if pending:
            stop, request_id, usage = pending.stop, pending.request_id, pending.usage
            state = 'cancelling' if stop.is_set() else 'running'
            activity = ChatActivityView(identifier, 'model_reply', request_id, state,
                                        '等待本轮收尾' if stop.is_set() else '等待模型回复')
            context = (ChatContextUsageView('正在取消 · 用量未核实') if stop.is_set() else
                       _usage_view(usage, '本轮模型请求的预计输入'))
            return activity, context, None
        context = (_usage_view(saved, _saved_context_text(saved), historical=True) if saved else
                   ChatContextUsageView('历史模型用量未记录'))
        if saved and saved.get('state') == 'requesting':
            context = ChatContextUsageView('历史请求结果未核实', detail=_saved_context_text(saved))
        if latest.get('kind') == 'workspace_local' and not latest.get('workspace_request_id'):
            context = context.for_local_step('本步由工作台本地处理')
            activity = ChatActivityView(identifier, 'conversation', '', 'completed', '本地回复已保存') if latest['role'] == 'assistant' else None
            return activity, context, None
        if latest.get('workspace_request_id'):
            state = latest['context_usage']['state']
            detail = (latest['text'][:180] if state == 'completed' and latest.get('kind') == 'workspace_local' else
                      '完整正文已保存' if state == 'completed' else
                      '历史请求结果未核实' if state == 'requesting' else latest['text'])
            activity = ChatActivityView(identifier, 'model_reply', latest['workspace_request_id'],
                                        'failed' if state == 'requesting' else state, detail)
            return activity, context, None
        if latest['role'] == 'assistant' and latest.get('kind') == 'text':
            activity = ChatActivityView(identifier, 'model_reply', '', 'completed', '已有历史回复，未记录请求回执')
            return activity, context, None
        if latest['role'] == 'user' and latest.get('kind') == 'text':
            return None, context, ChatMessageView('system', '历史请求结果未核实', latest['created'], 'error')
        status = (ChatMessageView(latest['role'], latest['text'], latest['created'], latest['kind'])
                  if latest['role'] == 'system' else None)
        return None, context, status

    def snapshot(self, deleted=None):
        self.generation += 1
        projects = {p.project_id: p.name for p in self.projects()}
        rows = self._rows()
        selected = next((row for row in rows if row['id'] == self.selected), None)
        setup = self._setup_view(selected)
        if setup:
            selected['project'] = setup['project']
        sessions = []
        for row in rows:
            title = row.get('manual_title') or clean_title(self.store.first_chat_question(row['id']))
            related = row.get('links') or {}
            live_child = None
            for project, session in related.items():
                chat = self.host._ai_chats.get(project)
                if chat is not None:
                    with chat.store.lock:
                        try:
                            raw = chat.store.chat(session)
                            child = chat.titles.chat_entries((raw,))[0]
                        except ValueError:
                            continue
                    if child['title'] != '新会话' and not title:
                        title = child['title']
                    if project == row.get('active_link'):
                        live_child = child
            sessions.append(ChatSessionView(row['id'], title or row.get('title', '新会话'),
                self._public_target_label(row) or projects.get(row.get('active_link') or row.get('project'), '项目已关闭' if row.get('project') else '普通问答'),
                (row.get('profile') or {}).get('model') or '未配置',
                '处理中' if row['id'] in self.pending or self.public_tools.busy(row['id'])
                else (live_child['status'] if live_child else '可继续'), created=row['created'],
                busy=row['id'] in self.pending or self.public_tools.busy(row['id']), engine=row.get('engine', 'native'),
                workspace_project_id=row.get('active_link') or row.get('project') or ''))
        messages = self._history(selected) if selected else ()
        local_messages = self._recent_messages(selected['id']) if selected else ()
        activity, usage, latest = self._request_details(selected['id'], local_messages) if selected else (None, None, None)
        pending_turn = self.pending.get(self.selected)
        mode, revision = self.permission(self.selected)
        return ChatWorkspaceView(tuple(sessions), self.selected if selected else '', messages,
                                 draft=pending_turn.partial if pending_turn else '',
                                 running=bool(selected and selected['id'] in self.pending),
                                 writable=bool(selected and (not selected.get('setup_id') or selected.get('setup_paused') or setup)),
                                 ordinary_chat=True, deleted=deleted,
                                 project_permission=mode if revision else '', permission_revision=revision,
                                 snapshot_generation=self.generation, setup_view=setup, latest_status=latest,
                                 activity=activity, context_usage=usage,
                                 resume_setup_session=self.setup_owner if selected and self.setup_owner and selected.get('resume_setup_session') == self.setup_owner else '',
                                 default_engine=self.store.setting('workspace_chat_engine', 'native'),
                                 workspace_links=tuple((project, child, r['id']) for r in rows
                                                       for project, child in (r.get('links') or {}).items()),
                                 workspace_project_id=(selected.get('active_link') or selected.get('project') or '')
                                 if selected and not selected.get('public_target') else '')

    def _project_pending_route(self):
        turn = self.pending.get(self.selected)
        if not turn:
            return
        row = self._row(self.selected)
        project = row.get('active_link')
        session = (row.get('links') or {}).get(project)
        chat = self.host._ai_chats.get(project)
        if not chat or not session or row.get('public_target') or row.get('setup_id') and not row.get('setup_paused'):
            return
        current = chat.snapshot()
        if current.selected != session:
            return
        workspace = self.snapshot()
        activity = replace(workspace.activity, session_id=session)
        view = replace(current, running=True, draft=workspace.draft, activity=activity,
                       context_usage=workspace.context_usage)
        return WorkspaceChatRoute(row['id'], project, view, workspace, self._history(row, omit=project))

    def index(self):
        """Only read/display existing project history; do not start diagnoses."""
        result = []
        candidates = {row['project_id']: row['name'] for row in self.host._service.recent}
        candidates.update({p.project_id: p.name for p in self.projects()})
        for project, name in candidates.items():
            ctx, opened = self.host._service._resource_project(project)
            if ctx is None or project in self.host._project_closes:
                continue
            try:
                chat = self.host._ai_chats.get(project)
                if chat:
                    rows = chat.snapshot().sessions
                else:
                    if not (ctx.history / 'ai' / 'diagnostics.sqlite3').is_file():
                        continue
                    rows = self._readonly_rows(ctx)
                result.extend((project, name, r) for r in rows)
                self.index_errors.discard(project)
            except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
                if project not in self.index_errors:
                    self.host._emit('[AI助手] 项目会话索引暂不可读：' + name, 'WARN')
                    self.index_errors.add(project)
        links = {(project, session): row['id'] for row in self._rows()
                 for project, session in (row.get('links') or {}).items()}
        return tuple(result), links

    def _readonly_rows(self, context):
        from src.models.ai_session_scope import target_label
        rows = []
        with self._read_project_db(context) as db:
            records = db.execute("SELECT payload FROM chat_sessions ORDER BY created DESC, rowid DESC").fetchall()
            for (payload,) in records:
                record = json.loads(payload)
                if record.get('batch_parent') or record.get('thread_root'):
                    continue
                identifier = record['id']
                named = db.execute("SELECT payload FROM settings WHERE name=?", ('ai_display_title:chat:' + identifier,)).fetchone()
                title = clean_title(json.loads(named[0]) if named else record.get('title'))
                if not title or title in ('新会话', '普通问答'):
                    item = db.execute("SELECT payload FROM chat_messages WHERE session_id=? "
                                      "AND json_extract(payload,'$.role')='user' ORDER BY id LIMIT 1", (identifier,)).fetchone()
                    title = clean_title(json.loads(item[0])['text']) if item else title
                profile = record.get('profile') or {}
                engine = 'zcode' if profile.get('protocol') == 'zcode' else 'native'
                rows.append(ChatSessionView(identifier, title or '新会话', target_label(record),
                                            profile.get('model', ''), record.get('status', '历史'),
                                            created=record.get('created', ''), engine=engine))
        return tuple(rows)

    def _delete_history(self, identifiers, protected=None):
        rows = {r['id']: r for r in self._rows()}
        previous = rows.get(self.selected)
        removed, links, skipped = [], [], []
        self.host._emit(f'[AI助手] 请求删除 {len(identifiers)} 条全局会话')
        for key in dict.fromkeys(identifiers):
            row = rows.get(key)
            if row is None:
                skipped.append('原全局会话已不存在')
                continue
            try:
                if protected and key in protected:
                    raise ValueError(protected[key])
                if self.public_tools.busy(key):
                    raise ValueError('公共连接仍在操作，请等待回执。')
                targets = delete_workspace_record(self, row)
            except (ValueError, OSError, sqlite3.Error, KeyError) as error:
                title = row.get('manual_title') or self.store.first_chat_question(key) or row.get('title', '会话')
                state = '删除待重试' if 'workspace_delete_members' in self.store.chat(key) else '已保留'
                skipped.append(f'{clean_title(title)}（{key[:8]}）{state}：{error}')
                continue
            links.extend(targets.items())
            removed.append(key)
            self.public_tools.close_session(key)
            self._updated_transcripts.discard(key)
            with self._permission_lock:
                self._permissions.pop(key, None)
        notice = f'已删除 {len(removed)} 条全局会话'
        if skipped:
            notice += f'，{len(skipped)} 条未完成\n' + '\n'.join(skipped)
        self.host._emit('[AI助手] ' + notice)
        if previous and previous['id'] in removed:
            remaining = [r for r in self._rows() if 'workspace_delete_members' not in r]
            self.selected = remaining[0]['id'] if remaining else ''
            self.store.set_setting('workspace_chat_selected', self.selected)
        project_views = {key: self.host._ai_chats[key].snapshot(deleted=sum(p == key for p, _ in links))
                         for key in dict(links) if key in self.host._ai_chats}
        return WorkspaceChatDeletion(self.snapshot(deleted=len(removed)), tuple(removed), tuple(links), project_views, notice)

    def execute(self, operation, args):
        if operation == 'workspace_chat_delete_selected':
            selected, protected = args
            removed, links, views, lines = [], [], {}, []
            count = 0
            for project, identifier, title in dict.fromkeys(selected):
                label = self.redactor.text(clean_title(title)) + ' · ' + (project or '全局会话')
                try:
                    if project:
                        result = self.execute('workspace_chat_manage_legacy', (project, 'delete', (identifier,)))
                        count += result.view.deleted or 0
                        views[project] = result.view
                    else:
                        result = self._delete_history((identifier,), protected)
                        if not result.removed:
                            lines.append(label + ' · ' + result.notice)
                            continue
                        count += len(result.removed)
                        removed.extend(result.removed)
                        links.extend(result.removed_links)
                        views.update(result.project_views)
                    lines.append(label + ' · 已删除')
                except (ValueError, OSError, sqlite3.Error, KeyError) as error:
                    lines.append(label + ' · 已保留：' + self.redactor.text(str(error)))
            notice = f'已删除 {count} 条，保留 {len(lines) - count} 条。\n' + '\n'.join(lines)
            self.host._emit('[AI助手] ' + notice)
            return WorkspaceChatDeletion(self.snapshot(deleted=count), tuple(removed), tuple(links), views, notice)
        if operation == 'workspace_chat_poll':
            route = self.poll(deliver=True, generation=args[0] if args else None)
            return route or self._project_pending_route() or self.snapshot()
        if operation == 'workspace_chat_feedback':
            identifier, request_id, notice = args
            with self.store.lock:
                item = self.store.db.execute(
                    "SELECT payload FROM chat_messages WHERE session_id=? AND json_extract(payload,'$.workspace_request_id')=? ORDER BY id DESC LIMIT 1",
                    (identifier, request_id)).fetchone()
            if item:
                record = json.loads(item[0])
                self._message(identifier, 'assistant', notice, 'workspace_local', workspace_request_id=request_id,
                              context_usage=record['context_usage'])
            return
        if operation == 'workspace_chat_index':
            return self.index()
        if operation == 'workspace_chat_manage_legacy':
            project, action, identifiers, *extra = args
            if project not in self.host._service.projects.opened or project in self.host._project_closes:
                raise ValueError('请先打开原项目，再管理该来源的记录。')
            chat = self.host._project_chat(self.host._context(project))
            keys = tuple(dict.fromkeys(identifiers))
            linked = {(r.get('links') or {}).get(project) for r in self._rows()}
            visible = {item.identifier for item in chat.snapshot().sessions}
            if not keys or not set(keys) <= visible - linked:
                raise ValueError('记录已变化，请刷新目录重新选择。')
            if len({source_identity(chat.store.chat(key).get('source')) for key in keys}) != 1:
                raise ValueError('已选记录属于不同来源，整批保留。')
            if action == 'rename' and len(keys) == len(extra) == 1:
                view = chat.execute('ai_chat_manage_rename', (keys[0], extra[0]))
                notice = '会话已重命名。'
            elif action == 'delete' and not extra:
                view = chat.execute('ai_chat_delete_many', (keys,))
                notice = f'已删除 {view.deleted} 个原项目会话。'
            else:
                raise ValueError('会话管理操作无效。')
            return LegacyChatManagement(project, view, notice)
        if operation == 'workspace_chat_open':
            if not self.selected:
                rows = self._rows()
                saved = self.store.setting('workspace_chat_selected', '')
                self.selected = saved if any(r['id'] == saved for r in rows) else (rows[0]['id'] if rows else '')
        elif operation == 'workspace_chat_open_scope':
            if args and args[0]:
                return self._open_project_scope(*args)
            return self._open_workbench_scope()
        elif operation == 'workspace_chat_new':
            route = self._new(*args)
            if route is not None:
                return route
        elif operation == 'workspace_chat_select':
            return self._select_existing(self._row(args[0]))
        elif operation == 'workspace_chat_set_permission':
            return self._set_permission(*args)
        elif operation == 'workspace_chat_project_send':
            project, session, question, generation = args
            chat = self.host._project_chat(self.host._context(project))
            view = chat.snapshot()
            if (view.selected != session or not view.ordinary_chat or view.running or view.routing or
                    view.operator_review or view.session_approval or project in self.host._project_closes):
                raise ValueError('项目会话已变化或正在处理请求，请核对后重试。')
            profile = chat._session_profile(chat.store.chat(session))
            if profile.protocol == 'zcode':
                raise ValueError('此入口仅用于原生 Agent。')
            row = next((r for r in self._rows() if (r.get('links') or {}).get(project) == session), None)
            if row:
                if row.get('project') != project or row.get('setup_id') and not row.get('setup_paused'):
                    raise ValueError('会话目标已变化，请重新选择。')
                self.selected = row['id']
            else:
                self._open_project_scope(project, session)
                if not self.selected or not self._row(self.selected).get('links', {}).get(project) == session:
                    raise ValueError('这条历史记录尚未关联到本机会话。')
            self._bind_permission(chat, session, self._row(self.selected))
            self._send(self.selected, question, generation)
            self.store.set_setting('workspace_chat_selected', self.selected)
            return self._project_pending_route() or self.snapshot()
        elif operation == 'workspace_chat_send':
            if not args[0] and not self.selected:
                self._new(args[3] if len(args) > 3 else '', link=False)
                args = (self.selected, *args[1:3])
            route = self._send(*args)
            if route is not None:
                return route
            pending = self._project_pending_route()
            if pending:
                return pending
        elif operation == 'workspace_chat_link':
            return self._switch(*args)
        elif operation == 'workspace_chat_unbind':
            row = self._row(args[0])
            self._pause_target_work(row, '')
            self.public_tools.leave_target(row['id'])
            self.selected = row['id']
            self.store.update_chat(row['id'], active_link='', project='', pending_business=None, pending_project_choices=[])
        elif operation == 'workspace_chat_local':
            identifier, text = args
            row = self._row(identifier)
            if row.get('setup_id') or identifier in self.pending or not workspace_read_question(text):
                raise ValueError('当前问题不属于工作区只读查询')
            answer = self._local_answer(row, text)
            if answer is None:
                raise ValueError('请明确要查询的项目')
            self.selected = identifier
            self._message(identifier, 'user', text, 'workspace_local')
            self._message(identifier, 'assistant', answer, 'workspace_local')
            self.host._emit('[AI助手] 已回复工作区只读查询')
        elif operation == 'workspace_chat_stop':
            if args[0] != self.selected or args[0] not in self.pending:
                raise ValueError('原请求已结束或会话已切换')
            self.pending[args[0]].stop.set()
            return self.snapshot()
        elif operation == 'workspace_chat_rename':
            self._row(args[0])
            title = clean_title(args[1])
            if not 1 <= len(title) <= 80:
                raise ValueError('会话名称须为 1 至 80 字符')
            self.store.update_chat(args[0], manual_title=self.redactor.text(title))
        elif operation == 'workspace_chat_delete':
            return self._delete_history(*args)
        elif operation == 'workspace_chat_setup':
            if self.setup_owner:
                if len(args) > 2 and args[2] and args[2] != self.setup_owner:
                    raise ValueError('已有准备会话，请从会话列表继续原任务。')
                owner = self._row(self.setup_owner)
                project = owner.get('setup_project') if owner.get('setup_paused') else owner.get('project')
                if args[0] and project != args[0]:
                    raise ValueError('已有其他项目的准备会话，请先处理原任务。')
                self.selected = self.setup_owner
            elif len(args) > 2 and args[2]:
                self._row(args[2])
                self.selected = args[2]
            else:
                self._new(args[0], link=False)
            self._start_setup(self.selected, args[0])
            if len(args) > 1 and args[1]:
                self._send(self.selected, args[1])
        elif operation == 'workspace_chat_setup_action':
            if args[0] in self.pending:
                raise ValueError('模型正在处理本轮准备，请等待或停止本轮回复。')
            self._setup_action(*args)
        if operation != 'workspace_chat_poll':
            self.store.set_setting('workspace_chat_selected', self.selected)
        return self.snapshot()

    def begin_close(self):
        public_idle = self.public_tools.close()
        for turn in (*self.pending.values(), *self.detached.values()):
            turn.stop.set()
        self.poll()
        return public_idle and not self.pending and not self.detached
