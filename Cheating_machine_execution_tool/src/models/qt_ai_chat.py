"""Read models for local Qt conversation windows."""
from dataclasses import dataclass, replace
from typing import Optional, Tuple

from src.models.ai_diagnostics import MonitorStatus, ProviderProfile

CHAT_MANAGEMENT = frozenset(('ai_chat_manage', 'ai_chat_manage_rename', 'ai_chat_delete_many'))
CHAT_OPERATIONS = frozenset(('ai_chat_open', 'ai_chat_poll', 'ai_chat_select', 'ai_chat_new', 'ai_chat_send',
    'ai_chat_stop', 'ai_chat_rename', 'ai_chat_delete', 'ai_chat_import', 'ai_chat_evidence', 'ai_chat_page', 'ai_chat_progress',
    'ai_chat_permissions', 'ai_chat_review', 'ai_chat_decide', 'ai_chat_new_pc', 'ai_chat_monitor_settings', 'ai_chat_monitor_apply', 'ai_chat_monitor_off',
    'ai_chat_targets', 'ai_chat_monitor_review', 'ai_chat_monitor_decide', 'ai_chat_set_permission', 'ai_chat_operator_confirm', 'ai_chat_commands',
    'ai_chat_cancel_authorization', *CHAT_MANAGEMENT))


@dataclass(frozen=True)
class PowerAnalysisRequest:
    """One workbench selection, not an authorization or a persistent chat default."""
    project_id: str
    revision: str
    run_id: str
    job_id: str
    channel: int
    cycle: Optional[int]
    question: str


@dataclass(frozen=True)
class ChatAuthorizationReview:
    """Local operator must confirm the exact model and channels before admission."""
    settings: dict
    submitted: Optional[Tuple[str, str]] = None


def is_model_identity_question(text):
    question = text.strip().casefold()
    if question.endswith(('?', '？')):
        question = question[:-1].rstrip()
    return question in ('你现在是什么模型', '你是什么模型', '当前用的是什么模型',
                        'what model are you', 'which model are you')


@dataclass(frozen=True)
class ChatSessionView:
    identifier: str
    title: str
    target: str
    model: str
    status: str
    origin: str = ''
    created: str = ''
    busy: bool = False
    engine: str = 'native'
    job_label: str = ''
    list_status: str = ''
    workspace_project_id: str = ''

    def task_and_status(self):
        task, separator, terminal = self.job_label.rpartition(' · ')
        if not separator or terminal not in ('已完成', '失败', '已停止', '待核实', '已跳过'):
            task, terminal = self.job_label, ''
        if self.list_status:
            return task, self.list_status
        if self.busy:
            return task, self.status if self.status in ('等待操作员批准', '等待你回复', '排队中') else '处理中'
        if self.status in ('失败，可继续', '上次中断，可继续'):
            return task, self.status
        return task, terminal or self.status


@dataclass(frozen=True)
class ChatMessageView:
    role: str
    text: str
    created: str
    kind: str
    reply_id: str = ''
    stream_state: str = ''
    project_id: str = ''
    stored_in_project: str = ''
    sources: Tuple[Tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ChatActivityView:
    session_id: str
    source: str
    request_id: str
    state: str
    detail: str = ''
    headline: str = ''
    technical: str = ''
    task_links: Tuple[Tuple[str, str], ...] = ()

    @classmethod
    def from_reply_end(cls, session_id, end, device_lines=()):
        cancelled = end['reason'] == 'cancelled'
        body = '已保留部分回复。' if end['partial'] else '本次未收到回复正文。'
        advice = end['advice']
        if end['reason'] == 'read_timeout' and all(item['state'] == 'not_started' for item in end.get('devices', ())):
            advice = '可重试，或在「模型连接」中调整请求超时。'
        detail = '\n'.join(filter(None, (body, *device_lines, advice)))
        return cls(session_id, 'model_reply', end['request_id'], 'cancelled' if cancelled else 'failed',
                   detail, end['title'], end['technical'])

    @property
    def source_label(self):
        return {'local_evidence': '本地证据查询', 'model_reply': '模型回复', 'conversation': '会话请求'}[self.source]

    @property
    def state_label(self):
        return {'accepted': '已受理', 'running': '运行中', 'completed': '已完成',
                 'cancelling': '正在取消', 'cancelled': '已取消', 'failed': '未完成',
                 'waiting_input': '等待补充信息', 'waiting_project': '等待选择项目', 'forwarding': '等待项目受理',
                 'preview': '等待启动确认', 'waiting_approval': '等待批准', 'submitted': '已提交', 'handed_off': '已转交项目',
                 'rejected': '未受理', 'not_started': '未提交'}.get(self.state, '状态待核实')

    def status_message(self):
        request = ('查询编号 #' if self.source == 'local_evidence' else '请求编号 ') + self.request_id if self.request_id else ''
        detail = ' · '.join(part for part in (self.source_label, self.state_label, request, self.detail) if part)
        if self.headline:
            detail = '\n'.join(filter(None, (self.headline, self.detail, request, self.technical)))
        if self.session_id:
            detail += '\n会话 ' + self.session_id
        return ChatMessageView('system', detail, '', 'error' if self.state in ('failed', 'rejected', 'not_started') else 'progress')


@dataclass(frozen=True)
class ChatToolReceipt:
    tool: str
    evidence_id: str
    failed: bool

    @classmethod
    def from_session(cls, session):
        memory = session.get('diagnostic_task')
        checks = memory.get('checks') if isinstance(memory, dict) else None
        if not isinstance(checks, list):
            return ()
        return tuple(cls(row['tool'], row['evidence_id'], row['failed']) for row in checks[-12:]
                     if isinstance(row, dict) and isinstance(row.get('tool'), str) and row['tool']
                     and isinstance(row.get('evidence_id'), str) and row['evidence_id']
                     and type(row.get('failed')) is bool)


@dataclass(frozen=True)
class ChatOperationReview:
    session: str
    token: str
    summary: str


@dataclass(frozen=True)
class ChatContextUsageView:
    """One model request's display receipt, never an accumulated token total."""
    heading: str = '上下文用量未知'
    used: Optional[int] = None
    capacity: Optional[int] = None
    estimated: bool = False
    detail: str = ''

    def for_local_step(self, detail):
        history = self.heading.split('\n')[-1] if self.used is not None or '未核实' in self.heading else '历史模型用量未记录'
        return replace(self, heading='本步未调用模型\n' + history, detail=detail + '\n' + self.detail)

    @property
    def basis_points(self):
        if self.used is None or not self.capacity:
            return None
        return (self.used * 10000 + self.capacity // 2) // self.capacity


@dataclass(frozen=True)
class ProjectQuestion:
    project: str
    session: str
    execution: str
    question_id: str


@dataclass(frozen=True)
class ReportSupplement:
    """A local input is valid only for the displayed read-only diagnostic turn."""
    session: str
    report: str
    turn: str


@dataclass(frozen=True)
class ChatWorkspaceView:
    sessions: Tuple[ChatSessionView, ...]
    selected: str
    messages: Tuple[ChatMessageView, ...]
    draft: str = ''
    context: str = ''
    running: bool = False
    writable: bool = False
    next_cursor: Optional[int] = None
    history_analysis: bool = False
    deleted: Optional[int] = None
    latest_status: Optional[ChatMessageView] = None
    pc_diagnosis: bool = False
    passive_serial: bool = False
    global_read_scope: str = ''
    routing: bool = False
    retry_input: str = ''
    monitor_status: Optional[MonitorStatus] = None
    ordinary_chat: bool = False
    snapshot_generation: int = 0
    activity: Optional[ChatActivityView] = None
    source_run: str = ''
    source_report: str = ''
    receipts: Tuple[ChatToolReceipt, ...] = ()
    incident_channels: Tuple[int, ...] = ()
    incident_peer_channels: Tuple[int, ...] = ()
    operator_commands: bool = False
    session_approval: Optional[dict] = None
    monitor_approval: Optional[dict] = None
    decision_notice: str = ''
    project_permission: str = ''
    permission_revision: str = ''
    operator_review: Optional[ChatOperationReview] = None
    target_choices: Tuple[int, ...] = ()
    selected_targets: Tuple[int, ...] = ()
    execution_id: str = ''
    page_cursor: Optional[int] = None
    context_usage: Optional[ChatContextUsageView] = None
    setup_view: Optional[dict] = None
    default_engine: str = ''
    workspace_project_id: str = ''
    resume_setup_session: str = ''
    workspace_links: Optional[Tuple[Tuple[str, str, str], ...]] = None
    web_search_enabled: bool = False
    web_search_revision: str = ''
    business_input_token: str = ''
    business_password_pending: bool = False
    task_links: Tuple[Tuple[str, str], ...] = ()
    native_skill_aliases: Tuple[str, ...] = ()
    has_skill_review: bool = False
    has_skill_version: bool = False
    workspace_turn: Tuple[str, ...] = ()
    project_question: Optional[ProjectQuestion] = None
    decision_state: str = 'info'
    report_supplement: Optional[ReportSupplement] = None

    def project_reply(self, project, view):
        """Overlay only the linked workstation request that this project panel displays."""
        if (not self.workspace_turn or self.workspace_project_id != project
                or (project, view.selected, self.selected) not in (self.workspace_links or ())
                or view.running or view.session_approval or view.operator_review):
            return view
        if any(row.identifier == view.selected and row.task_and_status()[1] in
               ('等待通道授权', '等待操作员批准', '等待操作确认') for row in view.sessions):
            return view
        if not self.running:
            terminal = next((m for m in reversed(self.messages) if m.kind in ('stopped_reply', 'error')
                             and m.reply_id == self.workspace_turn[1]), None)
            if terminal is None or any(m.created > terminal.created for m in view.messages):
                return view
        sessions = view.sessions
        if self.running:
            sessions = tuple(replace(row, status='正在停止' if self.activity.state == 'cancelling' else '处理中',
                                     list_status='', busy=True) if row.identifier == view.selected else row for row in sessions)
        return replace(view, sessions=sessions, running=self.running, draft=self.draft, workspace_turn=self.workspace_turn,
                       activity=replace(self.activity, session_id=view.selected), context_usage=self.context_usage)


@dataclass(frozen=True)
class WorkspaceChatDeletion:
    view: ChatWorkspaceView
    removed: tuple
    removed_links: tuple
    project_views: dict
    notice: str
    unavailable_links: tuple = ()
    notice_state: str = 'completed'


@dataclass(frozen=True)
class LegacyChatManagement:
    project: str
    view: ChatWorkspaceView
    notice: str
    notice_state: str = 'completed'


@dataclass(frozen=True)
class WorkspaceChatRoute:
    """Display handoff only: the project's own service still owns its authority."""
    root: str
    project: str
    project_view: ChatWorkspaceView
    workspace_view: ChatWorkspaceView
    prior_messages: Tuple[ChatMessageView, ...] = ()
    forward_text: str = ''
    power_preview: bool = False
    power_channels: Tuple[int, ...] = ()
    temporary_target: bool = False
    current_project_view: Optional[ChatWorkspaceView] = None
    operation_request_id: str = ''
    forward_profile: Optional[ProviderProfile] = None
