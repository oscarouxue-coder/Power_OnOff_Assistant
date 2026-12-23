"""Global operator conversations with project-owned execution and evidence."""
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from contextlib import contextmanager
from pathlib import PureWindowsPath
import json
import re
import sqlite3
from threading import Event, RLock, Thread
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from src.core.ai_client import DiagnosticModelClient
from src.core.ai_request_stop import ModelRequestStop
from src.models.ai_conversation import ConversationMessage, timestamp
from src.models.ai_session_scope import DUT_REFERENCE, dut_labels, source_identity
from src.models.ai_permissions import ASK, FULL, PERMISSION_LABELS, normalize_permission
from src.models.ai_diagnostics import ProviderProfile
from src.models.capabilities import fingerprint
from src.models.qt_ai_chat import (ChatActivityView, ChatContextUsageView, ChatMessageView, ChatSessionView, LegacyChatManagement,
                                   ChatWorkspaceView, ProjectQuestion, WorkspaceChatDeletion, WorkspaceChatRoute)
from src.services.ai_context_budget import context_capacity
from src.services.ai_context_usage import failed_usage, request_usage
from src.services.ai_chat_targets import selection_command
from src.services.ai_record_titles import clean_title
from src.services.ai_store import selected_profile, current_profile, same_model_connection
from src.services.qt_chat_operations import is_workspace_command
from src.services.qt_global_project_access import project_dut_question
from src.services.qt_native_business import local_business_request
from src.services.qt_version_chat_receipts import present_version_history
from src.services.workspace_model_turn import CREDENTIAL_INPUT, TOOL, Decision, request_decision, system_prompt
from src.services.model_reply_feedback import model_failure
from src.services import workspace_power_rounds as power_rounds
from src.services.workspace_chat_deletion import delete_workspace_record
from src.services.workspace_web_search import WorkspaceWebSearch
from src.services.workspace_skills import WorkspaceSkills
from src.services.power_setup_plan import STEPS, public_value
from src.services.power_setup_questions import PUSH_ANSWERS
from src.utils.ai_redaction import DiagnosticRedactor


WORKSPACE_CHAT_OPERATIONS = frozenset((
    'workspace_chat_index', 'workspace_chat_open', 'workspace_chat_open_scope', 'workspace_chat_new',
    'workspace_chat_select', 'workspace_chat_project_send', 'workspace_chat_feedback', 'workspace_chat_send', 'workspace_chat_poll',
    'workspace_chat_stop', 'workspace_chat_rename', 'workspace_chat_delete',
    'workspace_chat_setup', 'workspace_chat_setup_action',
    'workspace_chat_link', 'workspace_chat_set_permission', 'workspace_chat_manage_legacy', 'workspace_chat_delete_selected',
    'workspace_chat_unbind', 'workspace_chat_local', 'workspace_chat_set_web_search',
))


SETUP_REPLIES = {
    '确认本步': 'setup_confirm', '确认': 'setup_confirm', '确认执行': 'setup_confirm',
    '取消': 'setup_cancel_review', '取消预览': 'setup_cancel_review',
    '预览本步': 'setup_review', '重新预览': 'setup_review',
    '查看已保存配置及候选': 'setup_read', '查看已保存配置': 'setup_read',
    '查看候选网卡和串口': 'setup_read', '查看配置': 'setup_read',
    '修改参测范围或测试配置': 'setup_revise', '修改参测范围': 'setup_revise',
    '修改测试配置': 'setup_revise', '修改接线': 'setup_revise',
    '重新解析上一条接线': 'setup_reparse', '退出准备': 'setup_leave',
    '安全停止挂测': 'review_stop', '停止挂测': 'review_stop',
    '重新准备失败步骤': 'setup_retry', '重试失败步骤': 'setup_retry',
}

RECENT_PROJECT_QUESTION = re.compile(
    r'(?:请|帮我)?(?:查一下|看一下|看看|查看|查询|列出|显示|列一下)?'
    r'(?:现在|当前|最近|已有|可用|可以选择的)?(?:都)?(?:有)?(?:哪些项目|什么项目|项目列表|最近项目)[呢吗]?')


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
    detached: Event = field(default_factory=Event)
    web_revision: str = ''
    search_token: str = ''
    skill_tag: str = ''
    skill_project: str = ''
    skill_guard: object = None
    stop_recorded: bool = False
    round_receipt: object = None
    analysis: object = None


def _stopped_reply(message):
    # Older workspaces stored the terminal receipt as a system error, with the
    # original (possibly session-switch) reason and no additional assistant text.
    return bool(message.get('workspace_request_id') and (message.get('kind') == 'stopped_reply' or
                (message.get('kind') == 'error' and message.get('role') == 'system'
                 and message.get('operation_state') == 'cancelled')))


def zcode_workspace_operation(text):
    """Retain the existing local shortcuts of a project-bound ZCode conversation."""
    if text.strip() == '清除默认项目':
        return 'workspace_chat_send'
    if project_match(text, ())[0]:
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


def power_request_mode(text):
    """Cap the authority of a model-selected launch using the original wording."""
    phrase = re.sub(r'\s+', '', text)
    if re.search(r'先别|不要|暂不|不用|不想|能否不|别帮我|如何|怎么|假设|假如|翻译|如果|还缺|条件|是否具备|核对|检查|判断|看看|看一下', phrase):
        return 'readiness'
    if re.search(r'能不能|可不可以|能否|可以|是否|能(?=帮|替|请|现在|启动|开始|进行|执行|跑|开关机|挂测)|吗|么|[?？]', phrase):
        return 'preview' if re.search(r'帮我|替我|麻烦你|请你', phrase) else 'readiness'
    return 'command'


def explicit_power_start(text, target):
    """Only a direct request can submit a power job without an operator preview."""
    for name in (target.project_id, target.name):
        if name:
            text = text.replace(name, '当前项目')
    if power_request_mode(text) != 'command':
        return False
    parts = re.split(r'[，,。！!\n]+', text.strip().strip('。！!？?'))
    ready = r'(?:样机|环境|接线|线路|配置|我|已经|已|都|准备|连接|搭建|接|保存|完成|好了|好|了|到位)+'
    if any(not re.fullmatch(ready, part.strip()) for part in parts[:-1]):
        return False
    target_words = r'(?:当前项目|这个项目|该项目|本项目|项目|在|对|给|从|的|上|按当前配置|按已保存配置|按配置|用当前配置|DUT\d{1,2}|通道\d{1,2}|、|和|与)'
    verbs = r'(?:启动|开始|执行|发起|进行|跑起来|跑)'
    operation = r'(?:开关机(?:测试|挂测|循环|老化)?|上下电循环(?:测试)?|挂测)'
    qualifiers = r'(?:请|你|帮我|麻烦|给我|我要|我想|想要|现在|马上|立即|直接|一下|先|' + target_words + r')*'
    return bool(re.fullmatch(qualifiers + r'(?:' + verbs + qualifiers + operation + r'|' + operation +
                             qualifiers + verbs + r')(?:一下|吧|了)?', re.sub(r'\s+', '', parts[-1]), re.I))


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
    switch = re.fullmatch(r'(?:请)?切换(?:到)?项目[ ：:]*(.+)', explicit)
    if switch:
        sought = switch[1].strip()
        return True, tuple(p for p in projects if sought in (p.project_id, p.name) or p.name == '项目' + sought)
    ids = tuple(p for p in projects if p.project_id in text)
    if ids:
        return False, ids
    matches = [p for p in projects if p.name and p.name in text]
    if matches:
        # The longest name wins only if it contains every shorter matched name.
        longest = max(matches, key=lambda p: len(p.name))
        matches = [p for p in matches if p.name == longest.name or p.name not in longest.name]
    return False, tuple(matches)


def answering_project_question(question, text, projects):
    if not question or text.lstrip().startswith('/') or text.strip() == '清除默认项目' or selection_command(text):
        return False
    from src.services.workspace_public_tools import public_request
    # A supplied Windows path can contain the exact name of another open project.
    value = text.strip().strip('"“”')
    if len(value.splitlines()) == 1 and PureWindowsPath(value).is_absolute():
        return True
    switch, named = project_match(text, projects)
    return not switch and not any(p.project_id != question.project for p in named) and public_request(text) is None


def _project_number(text):
    ordinal = re.fullmatch(r'(?:第\s*)?([1-9]\d{0,8}|[一二三四五六七八九十两]+)\s*(?:个(?:项目)?|项|号)?', text)
    if not ordinal:
        return 0
    number = ordinal[1].replace('两', '二')
    if number.isdigit():
        return int(number)
    digits = '一二三四五六七八九'
    if number in tuple(digits):
        return digits.index(number) + 1
    tens = re.fullmatch(r'([一二三四五六七八九]?)十([一二三四五六七八九]?)', number)
    if not tens:
        return 0
    return (digits.index(tens[1]) + 1 if tens[1] else 1) * 10 + (digits.index(tens[2]) + 1 if tens[2] else 0)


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
        self.web_search = WorkspaceWebSearch(self)
        self.skills = WorkspaceSkills(self)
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
            self.store.update_chat(row['id'], round_evidence=None, round_mention=None,
                                   round_method_draft=None, round_choice=None)

    def record_cli_model(self, project, child, profile):
        if not self.selected or not profile or profile.get('protocol') != 'zcode':
            return
        row = self.store.chat(self.selected)
        if (row.get('engine') == 'zcode' and row.get('active_link') == project
                and (row.get('links') or {}).get(project) == child and row.get('profile') != profile):
            self.store.update_chat(self.selected, profile=profile)

    def _bind_permission(self, chat, child, row):
        if row.get('engine') != 'zcode':
            identifier = row['id']
            chat.bind_global_thread(child, identifier, lambda: self.permission(identifier))

    def _set_permission(self, identifier, revision, mode):
        row = self._row(identifier)
        if (self.selected != identifier or row.get('engine') == 'zcode' or mode not in PERMISSION_LABELS
                or not revision or self.permission(identifier)[1] != revision):
            raise ValueError('会话或权限已变化，请重新选择。')
        self.store.update_chat(identifier, permission_mode=mode, pending_business=None, pending_project_choices=[],
                               round_evidence=None, round_mention=None, round_choice=None, round_method_draft=None)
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
        return selected_profile(self.store)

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
            self._bind_permission(chat, child, row)
            view = chat.snapshot()
            if view.selected != child:
                view = chat.execute('ai_chat_select', (child,))
        else:
            child = None
        returning_to_setup = self.selected != row['id'] and row['id'] == self.setup_owner and not row.get('setup_paused')
        self.selected = row['id']
        self.store.set_setting('workspace_chat_selected', self.selected)
        if returning_to_setup:
            setup_view = self._setup_view(row)
            if setup_view and not setup_view.get('locked') and setup_view['stage'] == 'steps' and setup_view['committed']:
                self.host._power_setup.preview_collected()
        if child:
            workspace = self.snapshot()
            return WorkspaceChatRoute(self.selected, project, workspace.project_reply(project, view),
                                      workspace, self._history(row, omit=project))
        return self.snapshot()

    def _message(self, identifier, role, text, kind='text', **metadata):
        if self.applying and self.applying[0] == identifier:
            turn = self.applying[1]
            if role == 'user':
                return  # The request and its original text were persisted before dispatch.
            metadata.setdefault('workspace_request_id', turn.request_id)
            metadata.setdefault('context_usage', turn.usage)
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
        turn = self.applying[1] if self.applying and self.applying[0] == identifier else None
        profile = getattr(turn, 'profile', None)
        if profile is None:
            if row.get('engine') == 'zcode':
                from src.services.zcode_model_binding import chat_zcode_profile
                profile = chat_zcode_profile(self.store)
            else:
                profile = self._profile()
        if not session:
            if not profile or not profile.model:
                raise ValueError('请先保存并选择 AI 模型连接')
            if not same_model_connection(current_profile(self.store, profile), profile):
                raise ValueError('会话模型已变化，请核对模型连接后重新发送')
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
            if row.get('project') != project:
                changes.update(round_evidence=None, round_mention=None, round_method_draft=None, round_choice=None)
            self._pause_target_work(row, project)
            self.public_tools.leave_target(identifier)
            changes.update(active_link=project, project=project)
        self.store.update_chat(identifier, **changes)
        self.host._emit(('[AI助手] 会话切换到项目 ' if remember else '[AI助手] 本次查询目标项目 ')
                        + self._candidate_labels(self.projects()).get(project, '当前项目'))
        current_view = None
        active = row.get('active_link')
        if not remember and active and active != project and active in self.host._ai_chats:
            original = self.host._ai_chats[active].snapshot()
            if original.selected == links.get(active):
                current_view = original
        return WorkspaceChatRoute(identifier, project, view, self.snapshot(),
                                  self._history(row=self._row(identifier), omit=project),
                                  temporary_target=not remember, current_project_view=current_view, forward_profile=profile)

    def _pause_target_work(self, row, new_project):
        if new_project == row.get('project', ''):
            return
        pending = self._business_input(row)
        if pending and pending[0].discard(pending[1].root):
            self._message(row['id'], 'assistant', '已切换项目，原业务补充已取消。', 'workspace_local')
        identifier = row['id']
        turn = self.pending.pop(identifier, None)
        if turn:
            turn.detached.set()
            if turn.search_token or turn.skill_tag:
                turn.stop.set()
            self.detached[identifier, turn.request_id] = turn
        if row.get('setup_id') and not row.get('setup_paused'):
            setup = self.host._power_setup
            if setup and self.setup_owner == identifier:
                setup.cancel_review()
            self.store.update_chat(identifier, setup_paused=True, setup_project=row.get('project', ''), wiring_retry=None)

    def _history(self, row, omit=None, *, model_input=False):
        """Merge this root's transcript and verified execution references."""
        local = self._recent_messages(row['id'])
        stopped = {m['workspace_request_id'] for m in local if _stopped_reply(m)}
        if model_input:
            local = tuple(m for m in local if m.get('workspace_request_id') not in stopped)
        else:
            # Older receipts contain the same terminal detail, without a machine-readable code.
            visible_failures = set()
            presented = []
            for message in local:
                request_id = message.get('workspace_request_id')
                if request_id in stopped and message['role'] == 'system' and _stopped_reply(message):
                    message = dict(message, role='assistant', kind='stopped_reply')
                if (request_id and message['role'] == 'system' and message['kind'] == 'error'
                        and message.get('operation_state') == 'not_started' and
                        ((message.get('context_usage') or {}).get('failure_code') == 'multiple_tool_calls'
                         or message['text'] == '模型动作无效，本次操作尚未提交。模型返回了多个工具调用。')):
                    if request_id in visible_failures:
                        continue
                    visible_failures.add(request_id)
                    message = dict(message, role='assistant', text='这次请求没有执行。模型返回了多个工具调用。')
                if (request_id and message['role'] == 'system' and message['kind'] == 'error'
                        and message.get('operation_state') == 'not_started' and
                        message['text'].startswith('模型动作无效，本次操作尚未提交。项目转交')):
                    message = dict(message, role='assistant', text='这条消息未送达项目会话。' + message['text'])
                presented.append(message)
            local = presented
        mirrors = {m['workspace_request_id']: m['mirrored_project'] for m in local
                   if m.get('workspace_request_id') and m.get('mirrored_project')}
        forwards = {m['workspace_request_id']: m['forwarded_project'] for m in local
                    if m.get('workspace_request_id') and m['workspace_request_id'] not in stopped and m.get('forwarded_project')}
        questions = {m['workspace_request_id']: m['text'] for m in local
                     if m.get('role') == 'user' and m.get('workspace_request_id')}
        mirrored = {m.get('workspace_request_id') for m in local if omit and m.get('mirrored_project') == omit}
        forwarded = {request for request, project in forwards.items() if project == omit}
        messages = [ChatMessageView(m['role'], m['text'], m['created'], m['kind'], m.get('workspace_request_id', ''),
                                    project_id=(forwards.get(m.get('workspace_request_id')) if m['role'] == 'user'
                                                else '') or m.get('model_project', ''), stored_in_project=
                                    mirrors.get(m.get('workspace_request_id'), '') or
                                    (forwards.get(m.get('workspace_request_id'), '') if m['role'] == 'user' else ''),
                                    sources=tuple(tuple(source) for source in m.get('web_sources', ())))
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
                        "SELECT m.id,m.payload,m.session_id FROM chat_messages m JOIN chat_sessions s ON m.session_id=s.id "
                        "WHERE (s.id=? OR json_extract(s.payload,'$.thread_root')=?) "
                        "AND COALESCE(json_extract(s.payload,'$.batch_parent'),'')='' ORDER BY m.id DESC LIMIT 120",
                        (session, session)).fetchall()
                if items:
                    forwarded_inputs = [(m['forwarded_after_message'], questions[m['workspace_request_id']], m['created'])
                                        for m in local if m.get('forwarded_project') == project and
                                        'forwarded_after_message' in m and m.get('workspace_request_id') in questions]
                    handoff_time = ''
                    entries = [(position, json.loads(payload), owner) for position, payload, owner in reversed(items)]
                    if not model_input:
                        present_version_history(ctx.history / 'ai', ((owner, m) for _, m, owner in entries), self.redactor)
                    for position, m, _ in entries:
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
            public_receipt = (message.kind == 'web_search' and message.role == 'assistant'
                              and message.sources and exclude_project is None)
            if (message.role not in ('user', 'assistant') or (not public_receipt and message.kind not in ('text', 'workspace_local'))
                    or message.project_id == exclude_project or exclude_request and message.reply_id == exclude_request
                    or CREDENTIAL_INPUT.search(message.text) or is_workspace_command(message.text)):
                continue
            name = names.get(message.project_id, message.project_id)
            if public_receipt:
                # Keep source labels beside their original question; page bodies never enter routing history.
                labels = [title[:120] for title, _ in message.sources[:5] if not CREDENTIAL_INPUT.search(title)]
                text = '公开检索回执，来源标题：' + redactor.text(json.dumps(labels, ensure_ascii=False))
            else:
                text = (f'【{name}】' if name else '') + redactor.text(message.text)
            size = len(text.encode('utf-8'))
            if size + used > 12288:
                continue
            history.append((message.role, text))
            used += size
            if len(history) == 24:
                break
        return tuple(reversed(history))

    def _request_record(self, identifier, request_id):
        with self.store.lock:
            row = self.store.db.execute(
                "SELECT payload FROM chat_messages WHERE session_id=? AND json_extract(payload,'$.workspace_request_id')=? ORDER BY id DESC LIMIT 1",
                (identifier, request_id)).fetchone()
        return json.loads(row[0]) if row else {}

    def _candidate_labels(self, projects):
        paths = {p['project_id']: str(p['path']) for p in self.host._service.recent}
        paths.update({key: str(ctx.root) for key, ctx in self.host._service.projects.opened.items()})
        names = [p.name for p in projects]
        return {p.project_id: f'{p.name}（{paths[p.project_id]}）'
                if names.count(p.name) > 1 and p.project_id in paths else p.name for p in projects}

    def _candidate_notice(self, choices):
        labels = self._candidate_labels(self.projects())
        return '请选择本次请求的项目，回复名称或序号。\n' + '\n'.join(
            f'{i}. {labels.get(key, "项目已关闭")}' for i, key in enumerate(choices, 1))

    def _operator_choice(self, text, choices, *, numbered=True):
        answer = text.strip().rstrip('。！!').strip()
        labels = self._candidate_labels(self.projects())
        prefix = re.match(r'^(?:请\s*)?(?:切换到项目|切换项目|选择项目|选项目|项目名称[：:]?)\s*', answer)
        cleaned = (answer[prefix.end():] if prefix else re.sub(
            r'^(?:请\s*)?(?:就选|选择|我选|(?:把目标项目)?切换到|选|就)\s*', '', answer)).strip()
        if not prefix and re.fullmatch(DUT_REFERENCE, cleaned, re.I):
            return None
        number = _project_number(cleaned) if numbered and not prefix else 0
        if number:
            return choices[number - 1] if number <= len(choices) else None
        for value in (answer, cleaned):
            matches = [key for key in choices if value in (labels.get(key), key)]
            if len(matches) == 1:
                return matches[0]
        if prefix and numbered:
            number = _project_number(cleaned)
            if 1 <= number <= len(choices):
                return choices[number - 1]
        return None

    def _switch(self, identifier, text, *, chosen=None):
        row = self._row(identifier)
        projects = self.projects()
        matches = (tuple(p for p in projects if p.project_id == chosen) if chosen
                   else project_match(text, projects)[1])
        if not matches and project_match(text, ())[0]:
            labels = self._candidate_labels(projects)
            sought = re.sub(r'^(?:请)?切换(?:到)?项目[ ：:]*', '', text.strip()).rstrip('。！？?')
            matches = tuple(p for p in projects if labels.get(p.project_id) == sought)
        if len(matches) != 1:
            self.selected = identifier
            self.store.set_setting('workspace_chat_selected', identifier)
            self._message(identifier, 'user', text, 'workspace_local')
            choices = matches or self.projects()
            if row.get('pending_business'):
                permitted = row['pending_business']['choices']
                choices = tuple(p for p in choices if p.project_id in permitted)
            self.store.update_chat(identifier, pending_project_choices=[p.project_id for p in choices])
            self._message(identifier, 'assistant', self._candidate_notice([p.project_id for p in choices]) if choices else
                          '当前没有打开的项目。', 'workspace_local')
            return self.snapshot()
        target = matches[0]
        label = self._candidate_labels(projects)[target.project_id]
        pending = row.get('pending_business')
        if pending:
            if target.project_id not in pending['choices']:
                self._message(identifier, 'assistant', '请选择本次请求列出的有效项目，或回复取消。', 'workspace_local')
                return self.snapshot()
            self.store.update_chat(identifier, pending_business=None, pending_project_choices=[])
            self._message(identifier, 'user', text, 'workspace_local')
            request_id = pending.get('request_id', '')
            original = self._request_record(identifier, request_id) if request_id else {}
            previous = self.applying
            if original:
                self._message(identifier, 'assistant', '已选择项目 ' + label, 'workspace_local')
                self.applying = identifier, SimpleNamespace(request_id=request_id, usage=original['context_usage'],
                                                            binding=(None, None, target.project_id),
                                                            profile=ProviderProfile(**pending['profile']) if pending.get('profile') else None,
                                                            generation=getattr(previous[1], 'generation', None) if previous else None)
            try:
                return self._business(self._row(identifier), pending['text'], pending['kind'], target=target,
                                      request_id=request_id, fields=pending.get('fields'))
            except (ValueError, TypeError, KeyError, OSError) as error:
                if original:
                    self._message(identifier, 'system', str(error), 'error', operation_state='failed')
                raise
            finally:
                self.applying = previous
        if row.get('engine') != 'zcode' and not self._profile():
            self._pause_target_work(row, target.project_id)
            self.public_tools.leave_target(identifier)
            self.selected = identifier
            self.store.set_setting('workspace_chat_selected', identifier)
            self.store.update_chat(identifier, project=target.project_id, active_link='', pending_project_choices=[])
            self._message(identifier, 'user', text, 'workspace_local')
            self._message(identifier, 'assistant', '当前会话目标：' + label + '。可先查询本地项目数据。', 'workspace_local')
            return self.snapshot()
        # Only the operator's explicit selection creates the new local context.
        result = self._link(identifier, target.project_id)
        self._message(identifier, 'user', text, 'workspace_local')
        self._message(identifier, 'assistant', '当前会话目标：' + label, 'workspace_local')
        return replace(result, workspace_view=self.snapshot(), prior_messages=self._history(self._row(identifier), omit=target.project_id))

    def _project_list(self):
        projects = self.projects()
        labels = self._candidate_labels(projects)
        return '\n'.join(f'- {labels[p.project_id]} · {p.test_type} · {p.state_text}' for p in projects) or '当前没有打开的项目。'

    def _local_answer(self, row, text, selected_project=None):
        projects = self.projects()
        identifier = row['id']
        explicit, matches = project_match(text, projects)
        if selected_project:
            explicit, matches = False, (selected_project,)
        elif len(matches) > 1:
            return '请发送“切换项目 名称（路径）”选择对应项目。\n' + '\n'.join(self._candidate_labels(matches).values())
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
            from src.models.capabilities import CapabilityAuthority
            from src.services.chat_project_configuration import ChatProjectConfiguration, configuration_question
            query = configuration_question(text)
            recent = {item['project_id']: item['name'] for item in self.host._service.recent}
            recent.update({p.project_id: p.name for p in projects})
            if selected_project:
                matches = (selected_project,)
            elif query and query.get('project'):
                candidates = tuple(SimpleNamespace(project_id=key, name=name) for key, name in recent.items()
                                   if query['project'].casefold() in (key.casefold(), name.casefold()))
                matches = candidates
                if len(matches) != 1:
                    return '请核对要查看的项目名称。\n' + '\n'.join(self._candidate_labels(candidates).values())
            else:
                _, matches = project_match(text, tuple(SimpleNamespace(project_id=key, name=name)
                                                        for key, name in recent.items()))
                if len(matches) > 1:
                    return '请发送“切换项目 名称（路径）”选择对应项目。\n' + '\n'.join(self._candidate_labels(matches).values())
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

    def _business(self, row, text, kind, target=None, request_id='', fields=None):
        identifier = row['id']
        if self.applying and self.applying[0] == identifier and not request_id:
            request_id = self.applying[1].request_id
        projects = tuple(p for p in self.projects() if p.project_id in self.host._service.projects.opened
                         and p.project_id not in self.host._project_closes)
        _, named = project_match(text, projects)
        power_mode = 'command'
        if kind == 'power' and row.get('engine') != 'zcode':
            original = text
            for project in named:
                if project.name:
                    original = original.replace(project.name, '当前项目')
            power_mode = power_request_mode(original)
            if power_mode == 'readiness':
                kind = 'readiness'
                self.host._emit('[AI助手] 仅核对挂测启动条件，不提交启动请求。')
        temporary = kind == 'project' and temporary_project_query(text)
        if kind.startswith('skill.') or kind == 'power_rounds':
            named = self.skills.named_projects(text, projects)
            qualifier = re.sub(r'当前项目|本项目|这个项目|该项目', '', text)
            if not named and not target and ('《' in text or re.search(
                    r'(?:[A-Za-z0-9_-]+\s*项目|项目\s*[A-Za-z0-9_-]+)', qualifier)):
                self._message(identifier, 'assistant', '本次点名的项目尚未打开，请核对名称。', 'workspace_local',
                              operation_state='not_started')
                return self.snapshot()
        if kind == 'project' and row.get('engine') != 'zcode':
            question = project_dut_question(text, (p.name for p in projects))
            temporary = temporary or question.temporary
            version = '版本' in question.text and local_business_request(question.text)
            if question.project_name and version:
                named = tuple(p for p in projects if p.name == question.project_name)
                if not named or (target is not None and target.project_id not in {p.project_id for p in named}):
                    self._message(identifier, 'assistant', '本次指定的项目不可用，请核对项目名称。', 'workspace_local',
                                  operation_state='not_started')
                    return self.snapshot()
            elif version and named and all(re.fullmatch(DUT_REFERENCE, p.name, re.I) for p in named):
                named = ()  # A channel operand alone does not choose a project of the same name.
        candidates = tuple(p for p in projects if kind != 'power' or p.project_type in ('', 'power_cycle'))
        if kind == 'skill.night-review' and not (target or named or row.get('project')):
            candidates = tuple(p for p in candidates if p.project_type == 'service_aging')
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
                                   choices=choices, request_id=request_id, profile=row.get('profile'), fields=fields) if choices else None,
                                   pending_project_choices=choices)
            notice = (self._candidate_notice(choices)
                      if choices else '没有符合本次请求的已打开项目，请打开对应项目或明确目标项目。')
            self._message(identifier, 'assistant', notice, 'workspace_local',
                          operation_state='waiting_project' if choices else 'not_started')
            return self.snapshot()
        target = candidates[0]
        if row.get('public_target') and kind == 'project' and explicit_dut_change(text):
            configured = self.host._project_chat(self.host._context(target.project_id)).handoff.configured_targets()
            if not set(explicit_dut_change(text)) <= {t.channel for t in configured}:
                self._message(identifier, 'assistant', '所选 DUT 未在目标项目配置，当前临时目标已保留。', 'workspace_local')
                return self.snapshot()
        self.store.update_chat(identifier, pending_business=None, pending_project_choices=[])
        if kind in ('power_rounds', 'skill.power-round-review'):
            return power_rounds.start_query(self, self._row(identifier), target, text, request_id, fields or {},
                                           use_method=kind.startswith('skill.'))
        if kind.startswith('skill.'):
            return self.skills.execute(self._row(identifier), target, kind[6:], text, request_id)
        if kind in ('configuration', 'progress', 'readiness'):
            if kind == 'readiness':
                execution = self.host._execution(self.host._context(target.project_id))
                answer = execution.power_configuration_status()
            elif kind == 'progress':
                answer = f'{target.name} · {target.state_text}\n批次：{target.run_id or "无"}\n进度：{target.progress_text or "未提供"}'
            else:
                # Keep project configuration local and read it through the existing scoped service.
                answer = self._local_answer(dict(row, project=target.project_id), text, target)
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
            prepare_named = (row.get('engine') != 'zcode' and target.project_type == 'power_cycle'
                             and not enabled and bool(numbers) and all(1 <= n <= 16 for n in numbers))
            if numbers and numbers != enabled and not prepare_named:
                self._message(identifier, 'user', text, 'workspace_local')
                self._message(identifier, 'assistant', '本次指定的 DUT 与项目已保存勾选通道不同，请在环境配置核对并保存本批参测通道后再启动。', 'workspace_local')
                return self.snapshot()
            if row.get('engine') != 'zcode' and target.project_type == 'power_cycle':
                execution = self.host._execution(self.host._context(target.project_id))
                missing = execution.missing_power_setup()
                if missing:
                    self._start_setup(identifier, target.project_id)
                    setup = self.host._power_setup
                    if (prepare_named and setup.state['stage'] == 'environment' and not setup.state['draft']
                            and not setup.probe and not setup.review):
                        setup.apply_model_fields(text, {'rows': [dict(number=n, enabled=True) for n in sorted(numbers)]})
                        names = '、'.join(f'DUT{n:02d}' for n in sorted(numbers))
                        missing = f'本次准备 {names}。请补充这些 DUT 的 VLAN、样机串口、电源接线和样机管理 IP。'
                    setup.preview_collected()
                    self._message(identifier, 'assistant', missing, 'workspace_local', operation_state='waiting_input')
                    return self.snapshot()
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
                      operation_state='forwarding',
                      forwarded_project=target.project_id if kind == 'project' else '', **metadata)
        if kind == 'power':
            if row.get('engine') != 'zcode' and power_mode == 'command' and self.permission(identifier)[0] == FULL:
                if not request_id or not explicit_power_start(text, target):
                    self._message(identifier, 'assistant', '请明确说明是否现在启动目标项目的开关机挂测。', 'workspace_local')
                    return self.snapshot()
                chat = self.host._project_chat(self.host._context(target.project_id))
                job = chat.start_global_power(route.project_view.selected, request_id, tuple(sorted(enabled)), text)
                self._message(identifier, 'assistant', f'{target.name} 已提交开关机挂测，任务 {job}。',
                              'workspace_local', model_project=target.project_id, job_id=job, operation_state='submitted')
                self.host._emit(f'[AI助手] {target.name} 已提交开关机挂测 · {job}')
                return replace(route, workspace_view=self.snapshot(),
                               prior_messages=self._history(self._row(identifier), omit=target.project_id))
            self._message(identifier, 'user', text, 'workspace_local')
            self._message(identifier, 'assistant', '已识别为开关机挂测启动请求，请核对原启动预览中的实际通道和轮数后确认。',
                          'workspace_local', operation_state='preview')
            self.host._emit('[AI助手] 请求开关机挂测预览 · ' + target.name)
        return replace(route, workspace_view=self.snapshot(), prior_messages=self._history(self._row(identifier), omit=target.project_id),
                       power_preview=kind == 'power', power_channels=tuple(sorted(enabled)),
                       forward_text=text if kind != 'power' else '', operation_request_id=request_id)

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
                (state['id'], state['stage'], json.dumps(state['draft'], sort_keys=True),
                 (setup.review or {}).get('token')) if state else None,
                self.permission(row['id']), row.get('public_target'))

    def _send(self, identifier, text, generation=None, review_token='', project_question=None, analysis=None):
        row = self._row(identifier)
        if identifier != self.selected:
            raise ValueError('会话已切换。')
        if analysis is None and row.get('engine') != 'zcode' and text.startswith('请只读分析当前项目的 DUT'):
            bound = next((p for p in self.projects() if p.project_id == row.get('project')), None)
            analysis = power_rounds.analysis_from_text(bound, text)
        if analysis is not None:
            project = next((p for p in self.projects() if p.project_id == row.get('project')), None)
            power_rounds.validate_analysis(analysis, project, text)
            if (identifier in self.pending or row.get('engine') == 'zcode' or row.get('public_target')
                    or row.get('pending_project_choices') or row.get('setup_id') and not row.get('setup_paused')
                    or self._business_input(row) or project.project_id in self.host._project_closes
                    or project.project_id not in self.host._service.projects.opened):
                raise ValueError('当前会话或项目不可用于本次排查，请先核对原项目和待处理请求。')
            if len(text) > 32768 or CREDENTIAL_INPUT.search(text):
                raise ValueError('排查摘要过长或含登录资料，请核对后重新提问。')
            return self._model_request(row, text, generation, None, analysis=analysis)
        # A pending or expired local envelope never belongs to a setup draft,
        # another project question, a model request, or ordinary chat history.
        if text.lstrip().startswith('/补参'):
            pending = self._business_input(row)
            if pending:
                manager, req = pending
                manager.local(req.root, text.lstrip())
            return
        if project_question is not None:
            if (not isinstance(project_question, ProjectQuestion) or row.get('active_link') != project_question.project
                    or row.get('links', {}).get(project_question.project) != project_question.session
                    or row.get('public_target') or row.get('setup_id') and not row.get('setup_paused')
                    or identifier in self.pending or project_question.project in self.host._project_closes):
                raise ValueError('当前项目或待答问题已变化，请核对原会话。')
            chat = self.host._project_chat(self.host._context(project_question.project))
            if not answering_project_question(project_question, text, self.projects()) or CREDENTIAL_INPUT.search(text):
                raise ValueError('本条内容不能作为当前问题的答复，请核对输入。')
            view = chat.answer_project_question(project_question, text)
            return WorkspaceChatRoute(identifier, project_question.project, view, self.snapshot(),
                                      self._history(row, omit=project_question.project))
        phrase = text.strip().rstrip('。！!').strip()
        if phrase == '继续原会话' and row.get('resume_setup_session'):
            if not self.setup_owner or row['resume_setup_session'] != self.setup_owner:
                raise ValueError('原准备会话已变化，请重新选择。')
            self._message(identifier, 'user', text, 'workspace_local')
            owner = self._row(self.setup_owner)
            if owner.get('setup_paused'):
                self._start_setup(owner['id'], owner.get('setup_project', ''))
            return self._select_existing(self._row(self.setup_owner))
        if row.get('setup_id') and not row.get('setup_paused'):
            if self._configuration_reply(row, phrase, review_token):
                return
            if self._setup_reply(row, phrase, review_token, generation):
                return
            if not row.get('project') and self.setup_owner == identifier:
                if identifier in self.pending:
                    raise ValueError('上一轮仍在执行。')
                view = self._setup_view(row)
                if view and view['stage'] == 'project' and not view['busy'] and self._setup_project_reply(row, phrase):
                    return
        if row.get('wiring_retry'):
            self.store.update_chat(identifier, wiring_retry=None)
        if project_match(text, ())[0]:
            return self._switch(identifier, text)
        pending = self._business_input(row)
        if pending:
            manager, req = pending
            if manager.local(req.root, text):
                return
        text = text.strip()
        if not 1 <= len(text) <= 32768:
            raise ValueError('请输入 1 至 32768 字符')
        if re.fullmatch(r'(?:请|帮我)?(?:查看|显示|查询|看下)?当前目标(?:是什么|是哪个)?[？?。]?', text):
            self._message(identifier, 'user', text, 'workspace_local')
            self._message(identifier, 'assistant', '当前目标：' + self._target_label(row), 'workspace_local')
            return
        if row.get('engine') != 'zcode' and is_workspace_command(text):
            if identifier in self.pending:
                raise ValueError('上一轮仍在执行。')
            if not row.get('project') or row.get('public_target'):
                self._message(identifier, 'assistant', '请先选择执行该本地指令的项目，然后重新发送原指令。', 'workspace_local')
                return
            route = self._link(identifier, row['project'])
            return replace(route, forward_text=text)
        if row.get('engine') != 'zcode' and self.public_tools.handle(identifier, text):
            return
        if text == '清除默认项目':
            self._message(identifier, 'user', text, 'workspace_local')
            self.execute('workspace_chat_unbind', (identifier,))
            self._message(identifier, 'assistant', '已清除本会话的默认项目。', 'workspace_local')
            return self.snapshot()
        if identifier in self.pending:
            raise ValueError('上一轮仍在执行。')
        if (row.get('engine') != 'zcode' and not row.get('public_target') and not row.get('setup_id')
                and not row.get('pending_project_choices') and not row.get('round_choice')):
            from src.services.qt_version_tasks import control, batch_request
            project = row.get('project')
            child = (row.get('links') or {}).get(project)
            continuation = False
            if (child and project in self.host._service.projects.opened and project not in self.host._project_closes
                    and re.fullmatch(r'(?:DUT|通道|CH)?\s*\d{1,2}(?:[、,，]\s*(?:DUT|通道|CH)?\s*\d{1,2})*', text, re.I)):
                chat = self.host._project_chat(self.host._context(project))
                execution = chat.store.chat(child).get('thread_execution', child)
                continuation = bool(chat.store.chat(execution).get('version_choice'))
            if continuation or batch_request(text) or (child and control(text)):
                request_id = uuid4().hex
                self._message(identifier, 'user', text, 'workspace_local',
                              workspace_request_id=request_id, context_usage=None)
                previous = self.applying
                self.applying = identifier, SimpleNamespace(request_id=request_id, usage=None,
                    binding=(None, None, project), profile=None, generation=generation)
                try:
                    return self._business(row, text, 'project', request_id=request_id)
                except (ValueError, OSError) as error:
                    self._message(identifier, 'system', str(error), 'error', operation_state='failed')
                    raise
                finally:
                    self.applying = previous
        if row.get('pending_project_choices') and (row.get('engine') == 'zcode' or not self._profile()):
            chosen = self._operator_choice(text, row['pending_project_choices'])
            if chosen:
                return self._switch(identifier, text, chosen=chosen)
        if row.get('engine') == 'zcode':
            kind = zcode_workspace_operation(text)
            if kind == 'workspace_chat_local':
                return self.execute(kind, (identifier, text))
            if kind == 'power':
                return self._business(row, text, kind)
            if kind == 'consult':
                notice = ('本次未发起挂测。已运行的挂测请使用原任务的安全停止入口。'
                          if re.search(r'先别|不要|不用|暂不|取消|停止', text) else
                          '开关机挂测使用项目详情中的开关机测试。配置保存后可请求启动预览。')
                self._message(identifier, 'user', text, 'workspace_local')
                self._message(identifier, 'assistant', notice, 'workspace_local')
                return
            if not row.get('project'):
                raise ValueError('请发送“切换项目 项目名称”指定 ZCode 会话的项目。')
            return replace(self._link(identifier, row['project']), forward_text=text)
        setup_view = self._setup_view(row)
        if row.get('setup_id') and not row.get('setup_paused'):
            if text.startswith('{'):
                if not setup_view or setup_view.get('locked') or setup_view['busy']:
                    raise ValueError('准备信息当前不可修改，请先核对原准备步骤。')
                self.host._power_setup.cancel_review()
                self._setup_action(identifier, 'setup_send', text)
                self.host._power_setup.preview_collected()
                self._message(identifier, 'user', text, 'workspace_local')
                if setup_view['stage'] == 'configuration':
                    self._message(identifier, 'assistant', self._setup_followup(row), 'workspace_local')
                return
        if CREDENTIAL_INPUT.search(text):
            raise ValueError('登录和推送凭据请在本机配置窗口输入。')
        choice = row.get('round_choice')
        if choice and not row.get('pending_project_choices') and re.fullmatch(r'[0-9]{1,2}', text):
            target = next((p for p in self.projects() if p.project_id == choice['project']), None)
            if target is None or target.project_id in self.host._project_closes:
                raise ValueError('原项目已关闭，请重新指定本次查询项目。')
            request_id = uuid4().hex
            self._message(identifier, 'user', text, 'workspace_local', workspace_request_id=request_id)
            return power_rounds.start_query(self, row, target, text, request_id, choice['fields'],
                                           use_method=choice['use_method'], generation=generation)
        management = power_rounds.confirm_method(self, row, text)
        if management is None:
            management = self.skills.management(row, text)
        if management is not None:
            self._message(identifier, 'user', text, 'workspace_local')
            self._message(identifier, 'assistant', management, 'workspace_local', skill_management=True)
            self.host._emit('[AI助手技能] ' + management.splitlines()[0])
            self._updated_transcripts.add(identifier)
            return self._select_existing(self._row(identifier))
        return self._model_request(row, text, generation, setup_view)

    def _model_request(self, row, text, generation, setup_view, *, wiring_only=False, analysis=None):
        identifier = row['id']
        profile = self._profile()
        if not profile or not profile.model:
            raise ValueError('请先在 AI 模型连接保存并选择模型')
        if row.get('profile') != asdict(profile):
            self.store.update_chat(identifier, profile=asdict(profile))
            row = self._row(identifier)
        project = row.get('active_link')
        child = (row.get('links') or {}).get(project)
        if child and project in self.host._service.projects.opened and project not in self.host._project_closes:
            self.host._project_chat(self.host._context(project)).use_turn_profile(child, profile)
        key = self.store.key(profile)
        redactor = DiagnosticRedactor((key,))
        question = self.redactor.text(redactor.text(text))
        candidates = tuple(row.get('pending_project_choices') or ())
        context = dict(bound=bool(row.get('project')), candidate_count=len(candidates),
                       pending_action=(row.get('pending_business') or {}).get('kind', ''),
                       has_preparation=bool(self.setup_owner), model=profile.model)
        context['public_internet'] = self.web_search.permission(row)[0]
        if analysis:
            self.store.update_chat(identifier, round_evidence=None, round_choice=None, round_method_draft=None,
                round_mention=dict(project=analysis.project_id, channels=[analysis.channel], question=question[:300]))
        else:
            power_rounds.note_question(self, row, question)
        row = self._row(identifier)
        note = row.get('round_mention') or {}
        context['round_mention'] = {key: note[key] for key in ('channels', 'question') if key in note}
        context['round_evidence'] = {k:v for k,v in (row.get('round_evidence') or {}).items()
                                     if k in ('channel', 'batch', 'anchor', 'oldest', 'range', 'check', 'refs', 'question')}
        context['round_method_draft'] = bool(row.get('round_method_draft'))
        context['round_choice'] = bool(row.get('round_choice'))
        context['skills'] = self.skills.context(row, text)
        if power_rounds.active_method(self.skills, self.skills.scope_for(row, text)):
            context['skills'].append(dict(skill=power_rounds.METHOD, title=power_rounds.TITLE,
                                          description='根据已确认的方法核对开关机轮次、过程异常与同批日志。'))
        context['skill_teaching'] = self.skills.teaching_guide(row)
        recognized_skill = self.skills.recognize(row, text) if not candidates else ''
        if row.get('public_target'):
            context.update(bound=False, current_target=self._public_target_label(row),
                           connection_live=self.public_tools.is_open(identifier))
        elif row.get('project'):
            context.update(current_target=self._target_label(row))
        if setup_view:
            coordinator = self.host._power_setup
            context.update(coordinator.model_context(), prompt=setup_view['prompt'])
        if wiring_only:
            context['retry_instruction'] = '重新解析本轮原文的接线，只返回当前环境的 setup_fields。'
        if candidates:
            names = self._candidate_labels(self.projects())
            context['candidates'] = [names.get(key, '已关闭') for key in candidates]
        history = [dict(role='system', content=system_prompt(redactor.object(public_value(context))))]
        history.extend(dict(role=role, content=content) for role, content in self._model_history(row, redactor))
        history.append(dict(role='user', content=question))
        stop = ModelRequestStop()
        client = DiagnosticModelClient(profile, key, redactor)
        request_id = uuid4().hex
        try:
            estimate = len(redactor.dumps(client.request_payload(history, (TOOL,))).encode('utf-8'))
            from src.services.qt_ai_chat import _display_model
            usage = request_usage(profile, context_capacity(self.store, profile), estimate, 0)
            usage.update(model=_display_model(profile.model, redactor), request_kind='workspace_chat')
            self._message(identifier, 'user', question, workspace_request_id=request_id, context_usage=usage,
                          model_project=row.get('project', ''))
        except Exception:
            client.session.close()
            raise
        result = []

        def stream(fragment):
            if not stop.is_set():
                turn.partial = redactor.stream_text(fragment)

        def query():
            try:
                decision, counted, error = request_decision(client, history, usage, profile.protocol, stop, stream,
                    redactor, turn.detached, lambda message: self.host._emit(f'[AI助手] 请求 {request_id} · ' + message),
                    stage=context.get('stage', ''), wiring_only=wiring_only)
                wiring_action = (decision and context.get('stage') == 'environment'
                                 and decision.action in ('setup', 'setup_fields'))
                if (decision is not None and recognized_skill and not error and not wiring_only
                        and not wiring_action and decision.action not in (
                            'skill_help', 'clarify', 'public_operation', 'power_rounds', 'round_method', 'use_skill')):
                    decision = Decision(action='use_skill', skill=recognized_skill)
                result.append((decision, counted, error))
            except Exception as error:
                end = model_failure(error, redactor, profile.timeout)
                result.append((None, dict(usage, failure_stage='model_request', reply_end=end), end['title'] + '。' + end['advice']))
            finally:
                client.session.close()

        thread = Thread(target=query, name='qt-workspace-model', daemon=True)
        turn = PendingTurn(thread, stop, result, profile, request_id, usage, text,
                           generation, self._binding(row, text), candidates, web_revision=self.web_search.permission(row)[1],
                           analysis=analysis)
        self.pending[identifier] = turn
        thread.start()
        self.host._emit('[AI助手] 已提交会话模型请求')

    def _apply(self, row, turn, decision):
        identifier, action = row['id'], decision.action
        if turn.analysis:
            project = next((p for p in self.projects() if p.project_id == row.get('project')), None)
            power_rounds.validate_analysis(turn.analysis, project, turn.text)
            if action not in ('project_request', 'power_rounds', 'clarify', '') and not (
                    action == 'use_skill' and decision.skill == power_rounds.METHOD):
                raise ValueError('本轮仅允许查询原异常证据，未执行其他操作。')
            fields = decision.fields or {}
            if action == 'project_request':
                fields = fields.get('rounds', {})
            return power_rounds.start_query(self, row, project, turn.text, turn.request_id,
                power_rounds.analysis_fields(turn.analysis, fields), analysis=turn.analysis)
        if action == 'power_preview' and not turn.candidates and power_request_mode(turn.text) == 'readiness':
            return self._business(row, turn.text, 'power')
        if action == 'clarify':
            self._message(identifier, 'assistant', decision.text, 'workspace_local', operation_state='waiting_input')
            self._updated_transcripts.add(identifier)
            return
        if action == 'project_request' and 'rounds' in (decision.fields or {}):
            action = 'power_rounds'
            decision = Decision(action=action, fields=decision.fields['rounds'])
        if action == 'round_method':
            answer = power_rounds.method_action(self, row, decision.fields)
            self._message(identifier, 'assistant', answer, 'workspace_local', skill_management=True)
            self._updated_transcripts.add(identifier)
            return
        if not turn.candidates and (action == 'power_rounds' or action == 'use_skill' and decision.skill == power_rounds.METHOD):
            fields = decision.fields or {}
            current = row.get('round_evidence') or {}
            note = row.get('round_mention') or {}
            follow = current.get('project') or note.get('project')
            if self.skills.named_projects(turn.text, self.projects()) or re.search(r'当前项目|本项目|默认项目|绑定项目', turn.text):
                follow = ''
            target = next((p for p in self.projects() if p.project_id == follow), None)
            return self._business(row, turn.text, 'skill.' + power_rounds.METHOD if action == 'use_skill' else action,
                                  target=target, fields=fields)
        if action == 'skill_help':
            self._message(identifier, 'assistant', self.skills.teaching_guide(row), 'workspace_local', skill_management=True)
            self._updated_transcripts.add(identifier)
            return
        if turn.candidates and action and action != 'list_projects':
            key = self._operator_choice(turn.text, turn.candidates)
            if (key and action in ('switch_project', 'select_candidate') and
                    (action == 'switch_project' or turn.candidates.index(key) + 1 == decision.choice)):
                return self._switch(identifier, turn.text, chosen=key)
            if not (action == 'cancel_choice' and re.fullmatch(
                    r'(?:请)?(?:取消|算了|放弃)(?:本次|这次|当前)?(?:请求|选择|操作)?[。！!]?', turn.text.strip())):
                self._message(identifier, 'assistant', self._candidate_notice(turn.candidates), 'workspace_local',
                              operation_state='waiting_project')
                return
        if not turn.candidates and not (row.get('setup_id') and not row.get('setup_paused')):
            skill = decision.skill if action == 'use_skill' else ''
            if skill or action == 'readiness':
                bound = self.skills.followup_project(row, turn.text)
                return self._business(row, turn.text, 'skill.' + (skill or 'run-readiness'), target=bound)
        if action == 'use_skill' and decision.skill == 'run-readiness':
            action = 'readiness'
        elif action == 'use_skill':
            self._message(identifier, 'assistant', '请先完成或暂停当前准备步骤，再开始技能查询。', 'workspace_local')
            return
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
                item.update(workspace_request_id=turn.request_id, context_usage=turn.usage)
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
            raise ValueError('当前没有待选择的候选项目。')
        if action == 'cancel_choice':
            if not turn.candidates:
                raise ValueError('当前没有待取消的候选项目。')
            original = (row.get('pending_business') or {}).get('request_id')
            self.store.update_chat(identifier, pending_business=None, pending_project_choices=[])
            if original:
                self.execute('workspace_chat_feedback', (identifier, original, '已取消待选择项目的请求。', 'cancelled'))
            self._message(identifier, 'assistant', '已取消待选择项目的请求。', 'workspace_local', operation_state='cancelled')
            return
        if action == 'switch_project':
            projects = self.projects()
            choices = tuple(p.project_id for p in projects)
            key = self._operator_choice(turn.text, choices, numbered=False)
            if key:
                return self._switch(identifier, turn.text, chosen=key)
            self.store.update_chat(identifier, pending_project_choices=list(choices))
            self._message(identifier, 'assistant', self._candidate_notice(choices) if choices else '当前没有打开的项目。',
                          'workspace_local', operation_state='waiting_project' if choices else 'not_started')
            return
        if action == 'list_projects':
            view = self._setup_view(row)
            listing = (self.host._power_setup.show_recent_projects()
                       if view and view['stage'] == 'project' else self._project_list())
            self._message(identifier, 'assistant', listing, 'workspace_local')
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
                              (view['prompt'] if view else '请重新打开原项目。') + ' 回复「继续原会话」返回。', 'workspace_local')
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
                if not setup or setup.get('locked') or setup['busy']:
                    raise ValueError('准备信息当前不可修改，请先核对原准备步骤。')
            opening = not row.get('setup_id')
            if opening:
                project = '' if decision.new_project or 'create' in decision.fields else row.get('project', '')
                self._start_setup(identifier, project)
            try:
                coordinator = self.host._power_setup
                if decision.fields or coordinator.state['stage'] == 'project':
                    coordinator.cancel_review()
                notice = coordinator.apply_model_fields(turn.text, decision.fields)
                coordinator.preview_collected()
            except (ValueError, TypeError, KeyError, OSError):
                if opening:
                    self.store.update_chat(identifier, setup_id=None, project=row.get('project', ''),
                                           active_link=row.get('active_link', ''))
                    self.store.set_setting('workspace_chat_setup_owner', '')
                    self.setup_owner = ''
                raise
            self._message(identifier, 'assistant', self._setup_followup(self._row(identifier), notice), 'workspace_local')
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
            if len(project_match(turn.text, self.projects())[1]) > 1:
                return self._business(row, turn.text, action)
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
            if turn.stop_recorded:
                continue  # User cancellation was committed before admitting the next turn.
            decision, usage, error = turn.result[0] if turn.result else (None, turn.usage, '原请求未完成。')
            if turn.stop.is_set() or turn.round_receipt is not None:
                state, detail = 'cancelled', '已停止原目标的回复。'
            elif error:
                state = 'not_started' if usage.get('failure_stage') == 'tool_validation' else 'failed'
                detail = error
            elif decision and not decision.action:
                state, detail = 'completed', decision.text
            else:
                state, detail = 'cancelled', '目标已切换，原请求的操作尚未提交。'
            end = usage.pop('reply_end', None)
            metadata = {}
            if end and state == 'failed':
                metadata.update(reply_end=dict(end, request_id=turn.request_id, partial=bool(turn.partial)), model_failure=True)
                if turn.partial:
                    detail = turn.partial + '\n\n' + detail
            self._message(key[0], 'assistant', detail, 'error' if metadata else 'text', **metadata, workspace_request_id=turn.request_id,
                          context_usage=usage if usage.get('basis') == 'reply' else failed_usage(usage, state),
                          operation_state=state, model_project=turn.binding[2])
            if turn.search_token:
                self.host._emit(f'[AI助手] 联网检索 {turn.request_id} · ' + (end['title'] if end else detail))
            self._updated_transcripts.add(key[0])
        for identifier, turn in tuple(self.pending.items()):
            if turn.thread.is_alive():
                continue
            decision, counted, error = turn.result[0] if turn.result else (None, turn.usage, '模型请求未完成，请重试。')
            row = self._row(identifier)
            stale = self.selected != identifier or (deliver and turn.generation != generation)
            cancelled = turn.stop.is_set() or (stale and (turn.skill_tag or decision and decision.action))
            if decision and (decision.action or row.get('active_link')) and not (deliver or cancelled):
                continue  # Only a poll for the current presentation may consume an action.
            del self.pending[identifier]
            state = 'not_started' if counted.get('failure_stage') == 'tool_validation' else 'failed'
            if cancelled:
                state, error = 'cancelled', '本轮已取消或会话已切换。'
            elif turn.search_token and self.web_search.permission(row) != (True, turn.search_token):
                state, error = 'cancelled', '公网访问授权或模型连接已变化，本轮已取消。'
            elif decision and (decision.action or turn.skill_tag) and not same_model_connection(current_profile(self.store, turn.profile), turn.profile):
                error = '模型连接已变化，请重新发送。'
            elif (((decision and decision.action or counted.get('failure_code') == 'wiring_format')
                   and self._binding(row, turn.text) != turn.binding)
                  or (row.get('project', ''), row.get('active_link'), row.get('setup_id')) != turn.binding[2:5]
                  or tuple(row.get('pending_project_choices') or ()) != turn.candidates):
                error = '目标或准备阶段已变化，请重新发送。'
            elif turn.skill_tag and not error:
                try:
                    turn.skill_guard()
                    if turn.round_receipt:
                        self.store.update_chat(identifier, round_evidence=turn.round_receipt)
                    self._message(identifier, 'assistant', decision.text, 'workspace_local', native_skill=turn.skill_tag,
                                  workspace_request_id=turn.request_id, model_project=turn.skill_project,
                                  context_usage=counted, operation_state='completed',
                                  round_detail=(turn.round_receipt or {}).get('detail', ''))
                    self.host._emit('[AI助手技能] 已完成 · ' + turn.skill_tag + ' · ' + decision.text[:240])
                except (ValueError, OSError, sqlite3.Error) as exc:
                    error = str(exc)
                self._updated_transcripts.add(identifier)
            elif turn.search_token and not error:
                self._message(identifier, 'assistant', decision.text, 'web_search', web_sources=decision.sources, web_cursor=decision.web_cursor,
                              workspace_request_id=turn.request_id, context_usage=counted or None, operation_state='completed')
                self._updated_transcripts.add(identifier)
                self.host._emit(f'[AI助手] 公网访问完成 · {len(decision.sources)} 个来源')
            elif counted.get('failure_code') == 'wiring_format' and not stale and not row.get('setup_paused'):
                if self.host._power_setup and self.host._power_setup.review:
                    self.host._power_setup.cancel_review()
                self.store.update_chat(identifier, wiring_retry=dict(request=turn.request_id,
                    binding=self._wiring_retry_binding(row)))
                self._updated_transcripts.add(identifier)
                self.host._emit(f'[AI助手] 请求 {turn.request_id} · {error} · 草稿未更新')
                error = ('本条接线未录入，已有草稿已保留。' + counted.get('wiring_notice', '') +
                         '请回复「重新解析上一条接线」，或直接补充正确的接线。')
            elif not error:
                turn.usage = counted
                self.applying = identifier, turn
                try:
                    result = self._apply(row, turn, decision)
                    if isinstance(result, WorkspaceChatRoute):
                        route = result
                    self.host._emit(f'[AI助手] 请求 {turn.request_id} · ' + (decision.action or '问答') + ' · 本轮已处理')
                except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
                    error = self.redactor.text(str(exc))
                finally:
                    self.applying = None
            if error:
                receipt = counted if counted.get('basis') == 'reply' else failed_usage(turn.usage, state)
                model_failure = state == 'failed' and counted.get('failure_stage') == 'model_request'
                handoff_failure = state == 'not_started' and counted.get('failure_code') == 'project_handoff_format'
                if handoff_failure:
                    error = '这条消息未送达项目会话。' + error
                if model_failure or handoff_failure or turn.search_token or turn.skill_tag or counted.get('failure_code') == 'multiple_tool_calls':
                    self._updated_transcripts.add(identifier)
                visible = model_failure or handoff_failure or turn.search_token or turn.skill_tag or counted.get('failure_code') == 'wiring_format'
                clarification = state == 'not_started' and counted.get('failure_code') == 'multiple_tool_calls'
                end = counted.pop('reply_end', None)
                metadata = {}
                display_error = error
                if end and model_failure:
                    metadata['reply_end'] = dict(end, request_id=turn.request_id, partial=bool(turn.partial))
                    if turn.partial:
                        display_error = turn.partial + '\n\n' + error
                self._message(identifier, 'assistant' if visible or clarification else 'system', display_error,
                              'workspace_local' if clarification else 'error', workspace_request_id=turn.request_id, **metadata,
                              context_usage=receipt, operation_state=state,
                              **(dict(model_failure=True, model_project=turn.binding[2]) if model_failure else
                                 dict(handoff_failure=True, model_project=turn.binding[2]) if handoff_failure else {}))
                operation = turn.skill_tag or ('联网检索' if turn.search_token else '请求')
                self.host._emit(f'[AI助手] {operation} {turn.request_id} · ' + error, 'WARN')
        setup = self.host._power_setup
        if setup and setup.state and self.setup_owner and monotonic() >= self._next_setup_poll:
            self._next_setup_poll = monotonic() + 1.0
            project = setup.state['project']
            if (not project or project in self.host._service.projects.opened
                    and project not in self.host._project_closes) and not self.host._closing.is_set():
                try:
                    statuses = tuple(step['status'] for step in setup.state['steps'])
                    setup.poll()
                    if (self.selected == self.setup_owner and not self._row(self.setup_owner).get('setup_paused')
                            and statuses != tuple(step['status'] for step in setup.state['steps'])):
                        setup.preview_collected()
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
        if self.host._power_setup is None:
            from src.services.qt_power_setup import QtPowerSetup
            self.host._power_setup = QtPowerSetup(self.host)
        setup = self.host._power_setup
        view = setup.open(project, from_workspace=not project)
        self.setup_owner = identifier
        self.store.set_setting('workspace_chat_setup_owner', identifier)
        self.store.update_chat(identifier, setup_id=view['id'], project=view['project'], active_link='')

    def _wiring_retry_binding(self, row):
        state = self.host._power_setup.state
        revision = self.host._context(row['project']).identity.revision
        return fingerprint([row['id'], row['project'], revision, state['id'], state['stage'], state['draft']])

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
            if view['id'] == row['setup_id'] and row['id'] == self.selected and not row.get('wiring_retry'):
                setup.preview_collected()
                view = setup.view()
        else:
            view = setup.view()
        if view['id'] != row['setup_id']:
            raise ValueError('准备会话已变化；原记录保留，请核对当前准备任务')
        if row.get('project') != view['project']:
            self.store.update_chat(row['id'], project=view['project'])
        if view['project'] and (view['project'] not in self.host._service.projects.opened
                               or view['project'] in self.host._project_closes):
            view = dict(view, locked=True, review=None, prompt='原项目已关闭，请重新打开后继续。',
                        note='原项目已关闭，请重新打开后继续。')
        retry = row.get('wiring_retry')
        if (retry and view['stage'] == 'environment' and not view.get('locked') and not view['review']
                and not view['busy'] and row['id'] not in self.pending
                and retry['binding'] == self._wiring_retry_binding(row)):
            view = dict(view, wiring_retry=retry['request'], prompt='请核对已有接线草稿，或重新解析上一条接线。')
        if view.get('review'):
            view = dict(view, prompt='请核对本步预览。回复「确认本步」执行，回复「取消」保留草稿，也可以直接说明修改内容。')
        elif setup.review and not view.get('locked'):
            action = '安全停止挂测' if setup.review['kind'] == 'stop' else '预览本步'
            view = dict(view, prompt=f'上次预览已过期，请回复「{action}」重新核对。')
        elif view['stage'] == 'steps' and any(step['status'] in ('failed', 'stopped', 'skipped')
                                               for step in setup.state['steps']):
            view = dict(view, prompt='请核对步骤回执。回复「重试失败步骤」可以重新准备。')
        elif view['stage'] == 'running' and view.get('active'):
            view = dict(view, prompt='原挂测任务已受理。如需停止，请回复「安全停止挂测」。')
        return view

    @staticmethod
    def _setup_retry_index(steps, choice):
        eligible = {i + 1: step for i, step in enumerate(steps)
                    if step['status'] in ('failed', 'stopped', 'skipped')}
        if not eligible:
            raise ValueError('当前没有可以重新准备的失败、停止或跳过步骤。')
        if not choice and len(eligible) > 1:
            options = [f"第{i}步 · {STEPS[step['kind']]} · {dut_labels(step['channels'])}"
                       for i, step in eligible.items()]
            raise ValueError(f'请回复步骤编号，例如「第{next(iter(eligible))}步」。\n' + '\n'.join(options))
        number = int(choice[1]) if choice else next(iter(eligible))
        if number not in eligible:
            raise ValueError('所选步骤当前不可重试，请重新核对。')
        return number - 1

    def _setup_project_reply(self, row, phrase):
        setup = self.host._power_setup
        creation = setup.state['draft'].get('create')
        name = (creation or {}).get('name', '').strip()
        subject = r'(?:这个项目|这个新项目|这份草稿)'
        if name:
            subject = rf'(?:{subject}|(?:项目\s*)?[「“]?{re.escape(name)}[」”]?)'
        discard = re.fullmatch(
            rf'(?:请|帮我)?(?:放弃新建(?:项目)?|取消新建(?:项目)?|'
            rf'{subject}\s*(?:我)?(?:都)?(?:不要了|不想要了|不建了|不用建了))', phrase)
        if creation is not None and discard:
            self.store.discard_workspace_project_draft(row['id'], row['setup_id'])
            setup.review = setup.state = None
            self.setup_owner = ''
            feedback = f'已放弃新建项目「{name}」。' if name else '已放弃新建项目。'
        elif RECENT_PROJECT_QUESTION.fullmatch(phrase.rstrip('？?')):
            feedback = setup.show_recent_projects()
        elif setup.select_recent_project(phrase):
            setup.preview_collected()
            feedback = setup.state['note'] or '已选好项目，请核对打开预览。'
        else:
            return False
        self._message(row['id'], 'user', phrase, 'workspace_local')
        self._message(row['id'], 'assistant', feedback, 'workspace_local')
        self.host._emit('[挂测准备] ' + phrase + ' · ' + feedback.splitlines()[0])
        return True

    def _setup_followup(self, row, receipt=''):
        view = self._setup_view(row)
        if not view:
            return receipt or '请重新打开原项目后继续。'
        guidance = view['prompt']
        if view.get('review'):
            if view['stage'] != 'configuration':
                return receipt or '本步资料已收齐，已生成预览。'
            guidance = view['review']['summary'] + '\n\n' + guidance
        return '\n'.join(part for part in (receipt, guidance) if part)

    def _configuration_reply(self, row, phrase, token):
        accept = phrase in ('确认', '确认当前项', '就按这个', '沿用', '沿用当前值', '保持不变')
        toggle = phrase in PUSH_ANSWERS
        overview = phrase in ('查看配置总览', '查看全部测试配置', '查看七项配置')
        sequential = re.fullmatch(r'(?:我们|咱们)?(?:一项一项|一项项|逐项|一个一个)(?:地|来)?(?:问|确认|核对)?[吧吗]?', phrase)
        if not (accept or toggle or overview or sequential):
            return False
        view = self._setup_view(row)
        if not view or view['stage'] != 'configuration':
            return False
        setup = self.host._power_setup
        if view.get('locked') or view['busy'] or row['id'] in self.pending:
            raise ValueError('准备信息当前不可修改，请稍后核对当前问题。')
        if sequential:
            feedback = self._setup_followup(row)
        elif overview:
            setup.read()
            feedback = self._setup_followup(row, setup.state['known'])
        elif setup.review or not view.get('question_id'):
            feedback = view['prompt']
        elif token and token != view['question_id']:
            feedback = '当前问项已变化。' + view['prompt']
        else:
            item = setup.current_question()
            if toggle and not (item.domain == 'notice' and item.key in ('retry', 'failure')):
                return False
            receipt = setup.answer_current(phrase)
            setup.preview_collected()
            feedback = self._setup_followup(row, receipt)
        self._message(row['id'], 'user', phrase, 'workspace_local')
        self._message(row['id'], 'assistant', feedback, 'workspace_local')
        return True

    def _setup_reply(self, row, text, token, generation):
        phrase = re.sub(r'^(?:请|帮我)', '', text)
        operation = SETUP_REPLIES.get(phrase)
        choice = re.fullmatch(r'(?:重试|重新准备)第?\s*([0-9]{1,3})\s*步', phrase)
        if not choice and phrase.startswith('第'):
            choice = re.fullmatch(r'第([0-9]{1,3})步', phrase)
        if choice:
            operation = 'setup_retry'
        if not operation:
            return False
        identifier = row['id']
        self._message(identifier, 'user', text, 'workspace_local')
        try:
            view = self._setup_view(row)
            if not view or view.get('locked') or view['busy'] or identifier in self.pending:
                raise ValueError('当前准备会话不可操作，请核对项目或等待本轮完成。')
            setup = self.host._power_setup
            review = view.get('review')
            args = ()
            if operation in ('setup_confirm', 'setup_cancel_review'):
                if not review or review['token'] != token:
                    action = '安全停止挂测' if view['stage'] == 'running' else '预览本步'
                    raise ValueError(f'当前没有与这条回复匹配的有效预览，请回复「{action}」核对。')
                if operation == 'setup_confirm':
                    args = (token,)
            if operation == 'setup_reparse':
                args = (view.get('wiring_retry'), generation)
            if operation == 'setup_retry':
                args = (self._setup_retry_index(setup.state['steps'], choice),)
            if operation == 'review_stop':
                project_name = self.host._context(view['project']).identity.name if view['project'] else ''
                setup.review_stop(project_name)
                feedback = '请核对要停止的挂测任务。'
            else:
                if operation in ('setup_review', 'setup_leave'):
                    setup.cancel_review()
                if operation == 'setup_revise' and (view['stage'] == 'environment' or
                        view['stage'] == 'configuration' and phrase == '修改测试配置'):
                    setup.cancel_review()
                    self.host._emit('[挂测准备] 等待修改当前草稿')
                    self._message(identifier, 'assistant', '请直接说明要修改的内容，当前草稿已保留。', 'workspace_local')
                    return True
                self._setup_action(identifier, operation, *args)
                feedback = {'setup_confirm': '已按预览处理本步。', 'setup_cancel_review': '已取消预览，草稿已保留。',
                            'setup_review': '已生成本步预览。', 'setup_revise': '请说明要调整的接线或测试配置。',
                            'setup_retry': '已恢复该步骤，等待核对。', 'setup_leave': '已退出准备，本批记录已保留。',
                            'setup_reparse': '正在重新解析原接线消息。'}.get(operation, '')
                if operation == 'setup_review' and view['stage'] == 'configuration':
                    feedback = self._setup_followup(row)
                if operation == 'setup_read' and view['stage'] == 'project':
                    feedback = view.get('project_material') or view['prompt']
                elif operation == 'setup_read':
                    feedback = setup.state.get('known') or '当前步骤没有更多已保存配置或候选。'
                if operation in ('setup_confirm', 'setup_retry'):
                    if review and operation == 'setup_confirm' and view['stage'] == 'running':
                        feedback = '已请求安全停止挂测，等待原任务收尾。'
                    if operation == 'setup_confirm' and view['stage'] != 'configuration':
                        feedback += '\n' + review['summary']
                    setup.preview_collected()
                    if view['stage'] != 'running':
                        feedback = self._setup_followup(self._row(identifier), feedback)
        except (ValueError, OSError) as error:
            feedback = str(error) or '本步操作未完成，请重新核对。'
        self._message(identifier, 'assistant', feedback, 'workspace_local')
        self.host._emit('[挂测准备] ' + text + ' · ' + feedback.splitlines()[0])
        return True

    def _setup_action(self, identifier, operation, *args):
        if identifier != self.selected:
            raise ValueError('原准备会话已切换')
        row = self._row(identifier)
        view = self._setup_view(row)
        if not view or view.get('locked'):
            raise ValueError('当前会话没有挂测准备任务')
        if operation == 'setup_reparse':
            if not args or not view.get('wiring_retry') or args[0] != view['wiring_retry']:
                raise ValueError('该条接线已处理或准备阶段已变化。')
            with self.store.lock:
                original = self.store.db.execute(
                    "SELECT json_extract(payload,'$.text') FROM chat_messages WHERE session_id=? AND "
                    "json_extract(payload,'$.workspace_request_id')=? AND json_extract(payload,'$.role')='user' "
                    "ORDER BY id DESC LIMIT 1", (identifier, args[0])).fetchone()
            if not original or not original[0]:
                raise ValueError('原始接线消息已不可用，请重新提供接线。')
            self._model_request(row, original[0], args[1] if len(args) > 1 else None, view, wiring_only=True)
            self.store.update_chat(identifier, wiring_retry=None)
            return
        if operation == 'setup_leave':
            setup = self.host._power_setup
            if (setup.probe or setup.state.get('start_pending') or setup.review
                    or (view.get('job') and view.get('active')) or
                    any(step.get('status') in ('running', 'unknown') for step in setup.state['steps'])):
                raise ValueError('准备仍有运行中或待核实任务，不可退出')
            self.store.update_chat(identifier, setup_id=None, wiring_retry=None)
            self.store.set_setting('workspace_chat_setup_owner', '')
            self.setup_owner = ''
            self._message(identifier, 'system', '已退出挂测准备，本批留存记录保留。', 'workspace_local')
            return
        if operation == 'setup_send' and args and not args[0].lstrip().startswith('{'):
            profile = self._profile()
            frozen = ProviderProfile(**row['profile']) if row.get('profile') else None
            if not profile or not profile.model:
                raise ValueError('请先配置原生 Agent 模型')
            if frozen != profile:
                self.store.update_chat(identifier, profile=asdict(profile))
        allowed = ('setup_send', 'setup_read', 'setup_review', 'setup_confirm',
                   'setup_cancel_review', 'setup_stop', 'setup_retry', 'setup_revise')
        if operation not in allowed:
            raise ValueError('未知准备操作')
        new_view = self.host._power_setup.execute(operation, (view['id'], *args))
        if row.get('wiring_retry') and operation in ('setup_send', 'setup_confirm', 'setup_revise'):
            self.store.update_chat(identifier, wiring_retry=None)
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
        if (saved and saved.get('source') == 'estimate' and
                model_message.get('operation_state') in ('failed', 'cancelled')):
            saved = dict(saved, state=model_message['operation_state'])
        pending = self.pending.get(identifier)
        if pending:
            stop, request_id, usage = pending.stop, pending.request_id, pending.usage
            state = 'cancelling' if stop.is_set() else 'running'
            detail = '正在访问公开互联网' if pending.search_token else pending.skill_tag or '等待模型回复'
            activity = ChatActivityView(identifier, 'conversation' if pending.search_token else 'model_reply',
                                        request_id, state, '等待本轮收尾' if stop.is_set() else detail)
            context = (ChatContextUsageView('正在取消 · 用量未核实') if stop.is_set() else
                       _usage_view(usage, '本轮模型请求的预计输入'))
            return activity, context, None
        context = (_usage_view(saved, _saved_context_text(saved), historical=True) if saved else
                   ChatContextUsageView('历史模型用量未记录'))
        if saved and saved.get('state') == 'requesting':
            context = ChatContextUsageView('历史请求结果未核实', detail=_saved_context_text(saved))
        if latest.get('kind') == 'workspace_local' and not latest.get('workspace_request_id'):
            context = context.for_local_step('本步由工作台本地处理')
            activity = (ChatActivityView(identifier, 'conversation', latest.get('public_request_id', ''),
                        latest.get('operation_state', 'completed'), latest['text'][:180] if latest.get('operation_state')
                        else '本地回复已保存') if latest['role'] == 'assistant' else None)
            return activity, context, None
        if latest.get('workspace_request_id'):
            end = latest.get('reply_end')
            if end and end.get('request_id') == latest['workspace_request_id']:
                return ChatActivityView.from_reply_end(identifier, end), context, None
            if latest.get('kind') == 'web_search' and not latest.get('context_usage'):
                context = context.for_local_step('本轮由本机读取公网来源')
            state = latest.get('operation_state') or (latest.get('context_usage') or {}).get('state', 'requesting')
            detail = ('本轮已停止' if latest['kind'] == 'stopped_reply' else
                      (latest.get('round_detail') or latest['text'][:180]) if state == 'completed' and latest.get('kind') == 'workspace_local' else
                      '完整正文已保存' if state == 'completed' else
                      '历史请求结果未核实' if state == 'requesting' else latest['text'])
            source = ('conversation' if latest.get('operation_state') and not _stopped_reply(latest)
                      and not latest.get('model_failure') else 'model_reply')
            activity = ChatActivityView(identifier, source, latest['workspace_request_id'],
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
        project_question = None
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
                        if (row['id'] == self.selected and chat.selected and not row.get('public_target')
                                and not (row.get('setup_id') and not row.get('setup_paused'))):
                            execution = raw if chat.selected == session else chat.store.chat(chat.selected)
                            if (execution.get('thread_root') or execution['id']) == session:
                                project_question = chat.pending_project_question(execution)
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
        terminal_turn = bool(local_messages and (_stopped_reply(local_messages[-1]) or
                             ((local_messages[-1].get('model_failure') or local_messages[-1].get('handoff_failure')) and
                              local_messages[-1].get('model_project') == selected.get('project'))))
        mode, revision = self.permission(self.selected)
        web_enabled, web_revision = self.web_search.permission(selected)
        business_input = self._business_input(selected)
        return ChatWorkspaceView(tuple(sessions), self.selected if selected else '', messages,
                                 draft=pending_turn.partial if pending_turn else '',
                                 running=bool(selected and selected['id'] in self.pending),
                                 workspace_turn=(self.selected, activity.request_id) if pending_turn or terminal_turn else (),
                                 writable=bool(selected and (not selected.get('setup_id') or selected.get('setup_paused') or setup)),
                                 ordinary_chat=True, deleted=deleted,
                                 business_input_token=business_input[1].token if business_input else '',
                                 business_password_pending=bool(business_input and business_input[1].wants_password),
                                 project_question=project_question,
                                 project_permission=mode if revision else '', permission_revision=revision,
                                 web_search_enabled=web_enabled, web_search_revision=web_revision,
                                 native_skill_aliases=self.skills.aliases(selected),
                                 has_skill_review=bool(selected and selected.get('qt_incident_review')),
                                 has_skill_version=bool(selected and selected.get('skill_version_query')),
                                 snapshot_generation=self.generation, setup_view=setup, latest_status=latest,
                                 activity=activity, context_usage=usage,
                                 resume_setup_session=self.setup_owner if selected and self.setup_owner and selected.get('resume_setup_session') == self.setup_owner else '',
                                 default_engine=self.store.setting('workspace_chat_engine', 'native'),
                                 workspace_links=tuple((project, child, r['id']) for r in rows
                                                       for project, child in (r.get('links') or {}).items()),
                                 workspace_project_id=(selected.get('active_link') or selected.get('project') or '')
                                 if selected and not selected.get('public_target') else '')

    def _business_input(self, row):
        if not row or row.get('engine') == 'zcode':
            return
        found = []
        for project, sid in (row.get('links') or {}).items():
            chat = self.host._ai_chats.get(project)
            manager = getattr(getattr(chat, 'conversation', None), 'business_inputs', None)
            if manager:
                from src.services.ai_chat_targets import thread_id
                req = manager.pending(thread_id(chat.store.chat(sid)))
                if req and req.authority.source == 'local':
                    found.append((manager, req))
        if len(found) == 1:
            return found[0]

    def _project_pending_route(self, *, include_terminal=False):
        if not self.selected or (self.selected not in self.pending and not include_terminal):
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
        view = workspace.project_reply(project, current)
        return WorkspaceChatRoute(row['id'], project, view, workspace, self._history(row, omit=project))

    def _stop_reply(self, identifier, request_id, visible_chars=None):
        turn = self.pending.get(identifier)
        if turn and turn.request_id == request_id:
            turn.stop.set()
            # The adapter serializes admission, cancellation, and applying model actions.
            # Keep the pending entry until persistence succeeds so a failed write can retry.
            partial = turn.partial[:visible_chars]
            text = (partial + '\n\n' if partial else '') + '本轮已停止'
            self._message(identifier, 'assistant', text, 'stopped_reply', workspace_request_id=request_id,
                          context_usage=failed_usage(turn.usage, 'cancelled'), operation_state='cancelled',
                          model_project=turn.binding[2], reply_end=dict(reason='cancelled', title='已按操作停止模型回复',
                              advice='', technical='', partial=bool(partial), request_id=request_id))
            turn.stop_recorded = True
            self.detached[identifier, request_id] = self.pending.pop(identifier)
            self.host._emit(f'[AI助手] 请求 {request_id} · 本轮已停止')
        return self._project_pending_route(include_terminal=True) or self.snapshot()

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
        removed, links, unavailable_links, details = [], [], [], []
        skipped = 0
        self.host._emit(f'[AI助手] 请求删除 {len(identifiers)} 条全局会话')
        for key in dict.fromkeys(identifiers):
            row = rows.get(key)
            if row is None:
                skipped += 1
                details.append('原全局会话已不存在')
                continue
            label = key[:8]
            try:
                title = row.get('manual_title') or self.store.first_chat_question(key) or row.get('title', '会话')
                label = f'{self.redactor.text(clean_title(title))[:80]}（{key[:8]}）'
                if protected and key in protected:
                    raise ValueError(protected[key])
                if self.public_tools.busy(key):
                    raise ValueError('公共连接仍在操作，请等待回执。')
                unavailable = delete_workspace_record(self, row)
            except (ValueError, OSError, sqlite3.Error, KeyError) as error:
                state = '删除待重试' if 'workspace_delete_members' in self.store.chat(key) else '已保留'
                skipped += 1
                details.append(f'{label}{state}：{error}')
                continue
            targets = row.get('links') or {}
            if unavailable:
                unavailable_links.extend((p, targets[p]) for p in unavailable)
                details.append(label + '已从工作台删除，原项目聊天记录保留')
            else:
                links.extend(targets.items())
                if len(identifiers) > 1:
                    details.append(label + '已删除')
            removed.append(key)
            self.public_tools.close_session(key)
            self._updated_transcripts.discard(key)
            with self._permission_lock:
                self._permissions.pop(key, None)
        notice = f'已删除 {len(removed)} 条全局会话'
        if skipped:
            notice += f'，{skipped} 条未完成'
        if details:
            notice += '\n' + '\n'.join(details)
        self.host._emit('[AI助手] ' + notice)
        if previous and previous['id'] in removed:
            remaining = [r for r in self._rows() if 'workspace_delete_members' not in r]
            self.selected = remaining[0]['id'] if remaining else ''
            self.store.set_setting('workspace_chat_selected', self.selected)
        project_views = {key: self.host._ai_chats[key].snapshot(deleted=sum(p == key for p, _ in links))
                         for key in dict(links) if key in self.host._ai_chats}
        return WorkspaceChatDeletion(self.snapshot(deleted=len(removed)), tuple(removed), tuple(links), project_views,
                                     notice, tuple(unavailable_links), 'warning' if skipped or unavailable_links else 'completed')

    def execute(self, operation, args):
        if operation == 'workspace_chat_delete_selected':
            selected, protected = args
            removed, links, unavailable_links, views, lines = [], [], [], {}, []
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
                        unavailable_links.extend(result.unavailable_links)
                        views.update(result.project_views)
                        if result.unavailable_links:
                            lines.append(label + ' · 已从工作台删除，原项目聊天记录保留')
                            continue
                    lines.append(label + ' · 已删除')
                except (ValueError, OSError, sqlite3.Error, KeyError) as error:
                    lines.append(label + ' · 已保留：' + self.redactor.text(str(error)))
            notice = f'已删除 {count} 条，保留 {len(lines) - count} 条。\n' + '\n'.join(lines)
            self.host._emit('[AI助手] ' + notice)
            return WorkspaceChatDeletion(self.snapshot(deleted=count), tuple(removed), tuple(links), views, notice,
                                         tuple(unavailable_links),
                                         'warning' if count < len(lines) or unavailable_links else 'completed')
        if operation == 'workspace_chat_poll':
            route = self.poll(deliver=True, generation=args[0] if args else None)
            return route or self._project_pending_route() or self.snapshot()
        if operation == 'workspace_chat_feedback':
            identifier, request_id, notice, *outcome = args
            record = self._request_record(identifier, request_id)
            if record:
                if record.get('kind') == 'stopped_reply':
                    return
                state = outcome[0] if outcome else 'completed'
                kind = 'workspace_local'
                if state == 'stopped_before_handoff':
                    state, kind = 'cancelled', 'stopped_reply'
                self._message(identifier, 'assistant', notice, kind, workspace_request_id=request_id,
                              context_usage=record['context_usage'], operation_state=state)
                if kind == 'stopped_reply':
                    self._updated_transcripts.add(identifier)
                    self.host._emit(f'[AI助手] 请求 {request_id} · 本轮已停止')
                elif state == 'handed_off':
                    self.host._emit(f'[AI助手] 请求 {request_id} · ' + self.redactor.text(notice))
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
        elif operation == 'workspace_chat_set_web_search':
            return self.web_search.set_permission(*args)
        elif operation == 'workspace_chat_project_send':
            project, session, question, generation, *extra = args
            chat = self.host._project_chat(self.host._context(project))
            view = chat.snapshot()
            if question.startswith('/补参 '):
                if view.selected == session and project not in self.host._project_closes:
                    from src.services.ai_chat_targets import thread_id
                    chat.conversation.business_inputs.local(thread_id(chat.store.chat(session)), question)
                return self.snapshot()
            if (view.selected != session or not view.ordinary_chat or view.running or view.routing or
                    view.operator_review or view.session_approval or project in self.host._project_closes):
                raise ValueError('项目会话已变化或正在处理请求，请核对后重试。')
            if (chat.store.chat(session).get('profile') or {}).get('protocol') == 'zcode':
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
            route = self._send(self.selected, question, generation, analysis=extra[0] if extra else None)
            if route is not None:
                return route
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
            return self._stop_reply(*args)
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
            else:
                self.host._power_setup.preview_collected()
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
