"""Reuse original project conversations for local questions and retained reports."""
from concurrent.futures import Future, ThreadPoolExecutor
import threading
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import json
import queue
import re
from collections import deque
from weakref import WeakKeyDictionary

from src.models.ai_conversation import timestamp
from src.core.ai_request_stop import ModelRequestStop
from src.core.zcode_client import ZCodeClient, project_account_id
from src.services.zcode_model_binding import frozen_zcode_profile, project_credentials, chat_zcode_profile
from src.models.ai_diagnostics import DiagnosticTarget, ProviderProfile, diagnostic_progress_text
from src.models.ai_permissions import PERMISSION_LABELS
from src.models.capabilities import CapabilityError
from src.models.dependency_repair import maintenance_operation
from src.models.project_review import ReviewRequired
from src.models.ai_session_scope import session_scope, source_identity, target_label
from src.models.qt_ai_chat import ChatActivityView, ChatAuthorizationReview, ChatContextUsageView, ChatMessageView, ChatSessionView, ChatToolReceipt, ChatWorkspaceView, ProjectQuestion, is_model_identity_question
from src.services.ai_store import selected_profile, current_profile, profile_fingerprint, same_model_connection
from src.models.qt_ai_cases import CASE_OPERATIONS
from src.models.qt_ai_reports import REPORT_HANDOFF_OPERATIONS, REPORT_OPERATIONS
from src.services.ai_conversation_service import AiConversationService
from src.services.ai_debug_service import tool_schemas
from src.services.qt_device_diagnostics import (DIAGNOSTIC_TOOLS, SERIAL_SYSTEM_TOOL, TELNET_CONNECT_TOOL, QtDeviceDiagnostics,
                                                 QtDevicePermissions, QtDiagnosticMonitor)
from src.services.ai_diagnostic_service import AiDiagnosticService
from src.services.ai_record_titles import AiRecordTitles
from src.services.ai_chat_targets import thread_id, selected_channels, selection_command, same_thread, temporary_query
from src.services.ai_session_router import explicit_channel_route
from src.models.ai_session_scope import dut_labels, invalid_dut_notice, named_dut_query
from src.services.qt_global_project_access import (
    GlobalProjectAccess, GlobalProjectCapabilities, project_dut_question, requested_project_duts)
from src.services.qt_ai_cases import QtAiCases
from src.services.qt_ai_report_handoff import QtAiReportHandoff
from src.services.qt_ai_reports import QtAiReports
from src.services.qt_native_business import (BUSINESS_OPERATIONS, OPERATION_LABELS, QtNativeBusinessAdapter, RESULT,
                                             business_list_entry, job_label, local_business_request, reconciliation_request)
from src.services.qt_incident_review import HISTORY_TOOL, bound_channel_report, saved_channels
from src.services.qt_business_intent import available_operations, finish_business, respond
from src.models.qt_ai_chat import ChatOperationReview, ReportSupplement
from src.services.qt_chat_operations import QtChatOperations, is_operator_command
from src.services.qt_version_chat_receipts import present_version_history


CHAT_PAGE = 120


@dataclass(frozen=True)
class _PendingIntent:
    origin: str
    text: str
    profile: ProviderProfile
    targets: tuple
    run_id: str
    stop: threading.Event
    future: Future
    selection_root: dict
    authorization_review: bool = False


@dataclass(frozen=True)
class _PendingChatAuthorization:
    token: str
    session: str
    original_text: str
    text: str
    business: tuple
    profile: ProviderProfile
    targets: tuple
    run_id: str
    selection: tuple
    revision: str
    engine: str
    arguments: dict = None


def _local_chat_mode(session, current_run):
    if (session.get('qt_business_tool') and session.get('capability_business_batch')
            and not session.get('batch_parent') and source_identity(session.get('source')) == source_identity(None)):
        return 'business'
    if (session.get('batch_parent') or session.get('capability_business_batch') or
            source_identity(session.get('source')) != source_identity(None)):
        return ''
    scope = session_scope(session)
    if scope == 'batch' and session.get('qt_batch_diagnostics') and session.get('run_id') == current_run:
        return 'batch'
    if scope == 'general' and not session.get('target'):
        return 'general'
    if scope == 'pc' and not session.get('target'):
        if session.get('diagnosis_only') is True:
            return 'pc'
        if session.get('qt_pc_analysis') is True and session.get('run_id') == current_run:
            return 'pc_regular'
    if scope == 'device' and session.get('target'):
        if session.get('source_report_id'):
            return 'report'
        saved_run = session.get('run_id')
        if saved_run == current_run and session.get('qt_channel_analysis') is True:
            return 'channel'
        if isinstance(saved_run, str) and saved_run.strip() and saved_run != current_run:
            return 'archived'
    return ''


def _display_model(model, redactor):
    if (not isinstance(model, str) or not re.fullmatch(r'[\w-]+(?:[./:-][\w-]+)*', model)
            or len(model) > 200 or redactor.text(model) != model or model.lower().startswith(('sk-', 'bearer-'))
            or re.search(r':\d+(?:/|$)|^[\w.-]+\.[a-zA-Z]{2,}(?:/|$)', model)
            or re.search(r'(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)', model)):
        return '型号不可展示'
    return model


def _saved_context_text(snapshot):
    """Display only the already persisted historical usage, never current configuration."""
    unknown = '当前无可核对的模型请求；已保存历史用量未知'
    if not isinstance(snapshot, dict):
        return unknown
    basis, source, state = (snapshot.get(key) for key in ('basis', 'source', 'state'))
    incoming, outgoing, total = (snapshot.get(key) for key in ('input_tokens', 'output_tokens', 'total_tokens'))
    if not all(type(value) is int and value >= 0 for value in (incoming, total)):
        return unknown
    if basis == 'reply' and state in ('completed', 'failed', 'cancelled') and source in ('api', 'estimate'):
        if type(outgoing) is not int or outgoing < 0 or incoming + outgoing != total:
            return unknown
        approx = '' if source == 'api' else '约 '
        numbers = f'输入 {approx}{incoming:,}，输出 {approx}{outgoing:,}，合计 {approx}{total:,} Token'
        note = ('；保存状态为失败，回复计数与该次状态的对应关系未核实' if state == 'failed' else
                '；保存状态为取消，回复计数与该次状态的对应关系未核实' if state == 'cancelled' else '')
    elif (basis == 'input' and source == 'estimate' and state in ('requesting', 'failed', 'cancelled')
          and outgoing is None and incoming == total):
        numbers = f'输入约 {incoming:,} Token，完整回复用量未知'
        note = {'requesting': '；原记录为请求中，结果未核实', 'failed': '；原请求失败',
                'cancelled': '；原请求取消'}[state]
    else:
        return unknown
    identity = snapshot.get('identity')
    capacity = identity.get('capacity') if isinstance(identity, dict) else None
    limit = (f'记录当时上限 {capacity:,} Token' if type(capacity) is int and capacity > 0
             else '记录当时上限未知')
    try:
        when = datetime.fromisoformat(snapshot.get('updated', ''))
        if when.tzinfo is None:
            raise ValueError()
        stamp = when.isoformat(timespec='seconds')
    except (ValueError, TypeError, OverflowError):
        stamp = '未知'
    origin = '接口返回' if source == 'api' else 'UTF-8 字节估算'
    model = snapshot.get('model') if snapshot.get('request_kind') == 'intent_route' else None
    request = f'目标识别请求模型：{model}\n' if model else ''
    if snapshot.get('request_kind') == 'workspace_chat' and snapshot.get('model'):
        request = f"本轮请求模型：{snapshot['model']}\n"
    return (f'{request}已保存历史用量（非当前请求）{note}\n{origin}：{numbers} · {limit}'
            f'\n记录时间 {stamp}；不代表当前配置或当前请求。')


def _usage_view(snapshot, detail, historical=False):
    """Validate the structured receipt independently of its human-readable text."""
    if not isinstance(snapshot, dict):
        return ChatContextUsageView(detail=detail)
    basis, source, state = (snapshot.get(key) for key in ('basis', 'source', 'state'))
    if state in ('failed', 'cancelled'):
        # A failed request may have retained an older successful reply.
        # Its counts are not a verified measurement of that failed request.
        return ChatContextUsageView('请求失败 · 用量未核实' if state == 'failed' else '请求取消 · 用量未核实',
                                    detail=detail)
    incoming, outgoing, total = (snapshot.get(key) for key in ('input_tokens', 'output_tokens', 'total_tokens'))
    if not all(type(value) is int and value >= 0 for value in (incoming, total)):
        return ChatContextUsageView(detail=detail)
    if basis == 'reply' and source in ('api', 'estimate') and state == 'completed':
        if type(outgoing) is not int or outgoing < 0 or incoming + outgoing != total:
            return ChatContextUsageView(detail=detail)
    elif not (basis == 'input' and source == 'estimate' and state == 'requesting'
              and outgoing is None and incoming == total):
        return ChatContextUsageView(detail=detail)
    identity = snapshot.get('identity')
    capacity = identity.get('capacity') if isinstance(identity, dict) else None
    capacity = capacity if type(capacity) is int and capacity > 0 else None
    if historical:
        heading = '上次请求' if basis == 'reply' else '上次预计输入'
    else:
        heading = '上下文用量' if basis == 'reply' else '预计输入'
    kind = {'intent_route': '目标识别', 'risk_review': '风险审查', 'version_summary': '版本总结',
            'batch_plan': '批量任务分解', 'batch_summary': '批量结果汇总'}.get(
        snapshot.get('request_kind'), '答复')
    return ChatContextUsageView(heading + ' · ' + kind, total, capacity, source == 'estimate', detail)


def _latest_thread_usage(members):
    """Compare request start times since callbacks can finish in a different order."""
    def order(snapshot):
        started = snapshot.get('started_ns')
        if type(started) is int:
            return started
        try:
            return int(datetime.fromisoformat(snapshot['updated']).timestamp() * 1_000_000_000)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            return 0
    snapshots = (row.get(field) for row in members for field in ('context_usage', 'qt_route_usage'))
    return max((s for s in snapshots if isinstance(s, dict) and s), key=order, default=None)


def _engine_model(profile, redactor):
    engine = 'ZCode CLI' if profile.protocol == 'zcode' else '原生 Agent'
    return engine + ' · ' + _display_model(profile.model, redactor)


def _saved_empty_cancel_activity(session, latest_message):
    """Only the actual last ordinary question may recover its saved empty cancellation."""
    record = session.get('last_empty_reply_cancel')
    if not isinstance(record, dict) or latest_message is None:
        return None
    message_id, role = latest_message
    reply_id = record.get('reply_id')
    if (role != 'user' or type(message_id) is not int or message_id <= 0 or
            type(record.get('user_message_id')) is not int or record['user_message_id'] != message_id or
            record.get('session_id') != session['id'] or record.get('state') != 'cancelled' or
            record.get('no_body') is not True or not isinstance(reply_id, str) or
            not re.fullmatch(r'[0-9a-f]{32}', reply_id)):
        return None
    return ChatActivityView(session['id'], 'model_reply', reply_id, 'cancelled',
                            '历史记录：没有生成可留存正文')


class QtLocalConversation(AiConversationService):
    permission_service = QtDevicePermissions

    def refresh_input_targets(self, req):
        original = self.store.chat(req.session)
        global_project = getattr(req.adapter, 'global_project', False)
        if global_project:
            access = self.global_access
            with access.lock:
                turn = access.turns.get(req.session)
                if not turn or (turn.root, turn.mode, turn.revision) != access.permission(original):
                    raise CapabilityError('authorization_changed', '原项目会话授权已变化。')
                targets = turn.targets
        else:
            rows = original.get('batch_targets') or ([original['target']] if original.get('target') else [])
            targets = [DiagnosticTarget(**row) for row in rows]
        if all(self.target_current(t) for t in targets):
            req.edited_targets.clear()
            return
        from src.services.qt_ai_report_handoff import QtAiReportHandoff
        configured = {t.channel: t for t in QtAiReportHandoff(self.execution.context, self).configured_targets()}
        keys = dict(bind_ip='bind_ip', device_host='host', user='username', password='password',
                    input_user_flag='user_prompt', input_password_flag='password_prompt', login_success_flag='shell_prompt')
        refreshed = {}
        for target in targets:
            current = configured.get(target.channel)
            if not current:
                raise CapabilityError('target_changed', '原 DUT 已不在当前项目中。')
            changes = {keys[key]: getattr(current, keys[key]) for (n, key) in req.requested_fields
                       if n in (0, target.channel) and key in keys}
            if replace(target, **changes) != current:
                raise CapabilityError('target_changed', '原 DUT 绑定或其他登录设置已变化，请重新核对目标。')
            refreshed[target] = current
        if global_project:
            with access.lock:
                if access.turns.get(req.session) is not turn:
                    raise CapabilityError('authorization_changed', '原项目会话授权已变化。')
                access.turns[req.session] = replace(turn, targets=tuple(refreshed.values()))
                endpoints = tuple((t.channel, t.bind_ip, t.host, t.telnet_port) for t in refreshed.values())
                req.authority = replace(req.authority, target_endpoints=endpoints)
        else:
            req.edited_targets = refreshed

    def project_business_authorized(self, source, session=None):
        if source.get('gateway_instance_id'):
            peer = getattr(self, 'gateway', None)
            return bool(getattr(self, 'project_peer_enabled', False) and peer and
                        self.execution.context.identity.project_id in self.execution.workspace.remote_projects
                        and peer.authorized_source(source, session))
        return bool(self.direct_authority and self.direct_authority(source))

    def remote_configuration_reply(self, session, args, targets):
        """Authorize the original platform identity again at the point of the read."""
        from dataclasses import replace
        from src.services.chat_project_configuration import READ_CONFIG
        source = session['source']
        adapter = self.capabilities_for(session['id'])
        if adapter is None or self.execution.closing or self.execution.workspace_close_requested():
            raise ValueError('当前项目未开放本次远程查询。')
        if not self.project_business_authorized(source, session):
            raise ValueError('远程项目授权已失效。')
        if source.get('gateway_instance_id'):
            self.gateway.check_capability(session, 'execute_capability', dict(capability_id=READ_CONFIG))
        authority = adapter.authority(session['id'])
        channels = authority.channels or authority.peer_channels or tuple(t.channel for t in targets)
        try:
            value = adapter.service.execute(READ_CONFIG, args, replace(authority, channels=channels))
            answer = self.redactor.dumps(value)
            remembered = args
        except ValueError as exc:
            if getattr(exc, 'code', '') == 'project_forbidden':
                raise
            answer = self.redactor.text(str(exc))
            remembered = dict(args, awaiting_selection=True) if getattr(exc, 'code', '') == 'project_ambiguous' else None
        if not self.project_business_authorized(source, session):
            raise ValueError('读取期间项目直连授权已变化。')
        self.store.update_chat(session['id'], last_configuration_query=remembered)
        return answer

    def __init__(self, diagnostic, execution, access):
        self.execution = execution
        self.access = access
        self.global_access = GlobalProjectAccess(self)
        self.direct_authority = None
        self.direct_requests = {}
        self.reply_display = {}
        self.aborted_reply_display = {}
        self.route_display = WeakKeyDictionary()
        self.cli_stages = WeakKeyDictionary()
        super().__init__(diagnostic, context=execution.ai_evidence)

    def _run(self, identifier, text, stop, profile, key):
        request = self.direct_requests.get(identifier)
        if request is None:
            access = self.global_access
            access.worker.identifier = identifier
            try:
                return super()._run(identifier, text, stop, profile, key)
            finally:
                del access.worker.identifier
        try:
            from src.services.chat_direct_business import run_request
            run_request(self, identifier, request, stop)
        finally:
            self.direct_requests.pop(identifier, None)

    @maintenance_operation
    def resolve_intent(self, text, session, targets, profile, stop, selection_root):
        identifier = session['id']
        def record(value):
            value = dict(value, model=_display_model(profile.model, self.redactor))
            with self.lock:
                self.route_display[stop] = value
                self.store.update_chat(identifier, qt_route_usage=value)
            self.notify(identifier)
        return self.router._resolve(text, session, targets, profile, stop, False, observe_request=record,
                                    selection_root=selection_root, local_pc_modes=True)

    def new_turn_stop(self, session, profile):
        if profile.protocol != 'zcode' and source_identity(session.get('source')) == source_identity(None):
            return ModelRequestStop()
        return super().new_turn_stop(session, profile)

    def observe_reply_usage(self, identifier, stop, reply_id, model, snapshot):
        with self.lock:
            draft = self.drafts.get(identifier)
            if self.running.get(identifier) is not stop or stop.is_set() or not draft or draft['reply_id'] != reply_id:
                return
            model = _display_model(model, self.redactor)
            capacity = snapshot['identity']['capacity']
            total = snapshot['total_tokens']
            source = '接口返回' if snapshot['source'] == 'api' else 'UTF-8 字节估算'
            approx = '' if snapshot['source'] == 'api' else '约 '
            output = snapshot['output_tokens']
            if output is None:
                numbers = f'输入约 {total:,} Token，输出用量暂不可用'
            else:
                numbers = f"输入 {snapshot['input_tokens']:,}，输出 {output:,}，合计 {approx}{total:,} Token"
            # Integer tenths avoid overflow for unusual provider counters.
            if capacity:
                tenths = (total * 1000 + capacity // 2) // capacity
                limit = f'上限 {capacity:,} Token，占比 {approx}{tenths // 10}.{tenths % 10}%'
            else:
                limit = '上限未知'
            self.reply_display[identifier] = (stop, f'答复请求模型：{model} · 服务端实际型号：未确认\n{source}：{numbers} · {limit}', dict(snapshot))

    def local_display(self, identifier, text):
        with self.lock:
            if identifier not in self.running:
                self.reply_display[identifier] = (None, text)

    def message(self, identifier, role, text, kind='text', **metadata):
        if role == 'user' and not metadata.get('supplement'):
            with self.lock:
                self.reply_display.pop(identifier, None)
                self.aborted_reply_display.pop(identifier, None)
        super().message(identifier, role, text, kind, **metadata)

    def reply_end_record(self, identifier, error, profile, draft, text, earlier_actions):
        from src.services.model_reply_feedback import device_receipts, model_failure

        record = model_failure(error, self.redactor, profile.timeout)
        record.update(request_id=draft['reply_id'], partial=bool(draft['text']))
        # The operands here label a read-only receipt. They never bind or authorize a DUT.
        session = self.store.chat(identifier)
        channels = tuple(dict.fromkeys(int(n) for n in re.findall(r'\bDUT\s*0*([1-9]\d?)\b', text, re.I | re.ASCII)))
        if not channels and session.get('target'):
            channels = (session['target']['channel'],)
        upgrade = session.get('qt_business_tool') == 'start_firmware_upgrade' or bool(
            re.search(r'(?:^|帮我|请|开始|执行|确认)\s*(?:固件|样机)?升级|适配固件|确认固件适配|^/业务\s+固件升级', text))
        record['devices'] = device_receipts(self.store.actions(identifier), earlier_actions, upgrade, channels,
                                           bool(session.get('qt_operator_jobs') or session.get('native_dispatch')))
        return record

    def _abort_draft(self, identifier, state):
        with self.lock:
            draft = self.drafts.get(identifier)
            super()._abort_draft(identifier, state)
            if draft and draft['reply_id'] and not draft['text']:
                self.aborted_reply_display[identifier] = ChatActivityView(
                    identifier, 'model_reply', draft['reply_id'], state, '没有生成可留存正文')
                if state == 'cancelled':
                    self._save_empty_reply_cancel(identifier, draft['reply_id'])

    def _save_empty_reply_cancel(self, identifier, reply_id):
        # A session-only display receipt, never a chat message or model history.
        try:
            with self.store.lock, self.store.db:
                session = self.store.chat(identifier)
                if self.local_mode(session) != 'general':
                    return
                last = self.store.db.execute(
                    """SELECT id, json_extract(payload,'$.role') FROM chat_messages WHERE session_id=? AND
                       CASE WHEN json_valid(payload) THEN json_extract(payload,'$.role')!='system' ELSE 0 END
                       ORDER BY id DESC LIMIT 1""", (identifier,)).fetchone()
                if last is None or last[1] != 'user' or not re.fullmatch(r'[0-9a-f]{32}', reply_id):
                    return
                self.store.update_chat(identifier, last_empty_reply_cancel=dict(
                    session_id=identifier, user_message_id=last[0], reply_id=reply_id,
                    state='cancelled', no_body=True))
        except Exception:
            # The original cancellation still finishes; do not invent a durable receipt.
            try:
                self.emit('普通问答取消历史保存失败；仅保留当前会话取消状态。')
            except Exception:
                # A secondary presentation/log failure must not interrupt cancellation.
                pass

    def local_mode(self, session):
        return _local_chat_mode(session, self.context.run_id)

    def capabilities_for(self, identifier):
        session = self.store.chat(identifier)
        access = getattr(self, 'global_access', None)
        if access and access.read_scope(identifier):
            return None
        if access and access.permission(session):
            return getattr(self, 'global_capabilities', None)
        if session.get('qt_business_tool') and self.local_mode(session) == 'business':
            return getattr(self, 'local_business_adapter', None)
        adapter = getattr(self, 'capabilities', None)
        source = session.get('source') or {}
        if adapter and (source.get('gateway_instance_id') or
                        (self.direct_authority is not None and self.direct_authority(source))):
            return adapter
        return None

    def _tools_available(self, session, profile):
        root = self.store.chat(session['batch_parent']) if session.get('batch_parent') else session
        mode = self.local_mode(root)
        if mode and mode != 'report' and source_identity(root.get('source')) == source_identity(None):
            return bool(profile.model.strip())
        return super()._tools_available(session, profile)

    def local_business_active(self, session):
        def active(row):
            target = DiagnosticTarget(**row)
            edited = self.business_inputs.edited_target(session['id'], target)
            return self.access.active(target, current_target=edited) if edited else self.access.active(target)
        return (self.local_mode(session) == 'business' and session['run_id'] == self.context.run_id
                and bool(self.access.permission_revision)
                and session.get('qt_permission_revision') == self.access.permission_revision
                and not self.execution.closing and not self.execution.workspace_close_requested()
                and same_model_connection(self.access.profile, ProviderProfile(**session['profile']))
                and bool(session.get('batch_targets'))
                and all(active(row) for row in session['batch_targets']))

    def collection_status(self, identifier):
        session = self.store.chat(identifier)
        access = getattr(self, 'global_access', None)
        if access and (access.read_scope(identifier) or access.permission(session)):
            frozen = ProviderProfile(**session['profile'])
            current = current_profile(self.store, frozen)
            capable = current is not None and profile_fingerprint(current) == profile_fingerprint(frozen)
            turn = access.valid(session) if capable else None
            target = DiagnosticTarget(**session['target']) if session.get('target') else None
            read_scope = access.read_scope(identifier)
            if read_scope:
                ready = bool(turn)
                passive = bool(ready and read_scope == 'serial' and target and turn.targets == (target,) and target.port)
                return dict(enabled=ready and read_scope == 'pc', capable=ready, read_scope=read_scope,
                            passive_serial=passive, reason=('仅可读取已打开的本项目串口' if passive else
                            '仅使用本机电脑取证范围' if ready else '当前取证授权或目标已变化'))
            return dict(enabled=bool(turn), capable=capable, global_project=True,
                        global_channels=tuple(t.channel for t in turn.targets) if turn else (),
                        fixed_device=bool(turn and target in turn.targets),
                        passive_serial=bool(target and target.port and not self.execution.closing and self.target_current(target)),
                        reason='使用全局会话权限与本次目标' if turn else '当前模型、操作目标或全局会话授权未就绪')
        if (session.get('source') or {}).get('gateway_instance_id') and getattr(self, 'gateway', None):
            state = super().collection_status(identifier)
            if (identifier in self.direct_requests and session_scope(session) == 'general' and state['capable']
                    and session['run_id'] == self.context.run_id and not self.shutdown.is_set()
                    and self.project_business_authorized(session['source'], session)):
                state = dict(state, enabled=True, reason='已绑定本次项目对等业务请求')
            if (self.execution.workspace_close_requested() or self.execution.closing or self.execution.editor_open
                    or self.execution.other_jobs_active()):
                state = dict(state, enabled=False, reason='项目正在收尾、编辑配置或其他项目正在使用设备')
            return dict(state, project_peer=True)
        parent = session.get('batch_parent')
        source = session.get('source') or {}
        if source.get('kind') in ('dingtalk', 'feishu') and self.direct_authority is not None:
            if not self.direct_authority(source):
                return {'enabled': False, 'capable': False, 'reason': '直连平台身份或项目授权已变更'}
            state = super().collection_status(identifier)
            if (identifier in self.direct_requests and session_scope(session) == 'general' and state['capable']
                    and session['run_id'] == self.context.run_id and not self.shutdown.is_set()):
                state = dict(state, enabled=True, reason='已绑定本次直连项目业务')
            if self.execution.workspace_close_requested() or self.execution.closing or self.execution.editor_open:
                state = dict(state, enabled=False, reason='项目正在收尾或编辑配置')
            return state
        mode = self.local_mode(session)
        if parent and self.local_mode(self.store.chat(parent)) == 'batch':
            mode = 'batch_child'
        if not mode:
            return {'enabled': False, 'capable': False, 'reason': '当前 Qt 会话仅查看历史'}
        state = super().collection_status(identifier)
        scope_profile = getattr(getattr(self, 'access', None), 'profile', None)
        actual = session.get('profile') or {}
        if (mode in ('channel', 'business', 'batch', 'batch_child') and
                ((scope_profile is None and actual.get('protocol') == 'zcode') or
                 (scope_profile is not None and not same_model_connection(scope_profile, ProviderProfile(**actual))))):
            return dict(state, enabled=False, reason='此通道授权绑定了另一个模型或引擎，请重新核对聊天诊断授权')
        if mode == 'business':
            ready = state['enabled'] and self.local_business_active(session)
            return dict(state, enabled=ready, reason='本次明确指定的业务和通道' if ready else '本次业务目标或授权已变化')
        if mode in ('batch', 'batch_child'):
            root = self.store.chat(parent) if parent else session
            valid = state['enabled'] and all(self.access.active(DiagnosticTarget(**t)) for t in root['batch_targets'])
            return dict(state, enabled=valid, diagnostic_scope=True,
                        reason='已确认的批量诊断通道' if valid else '本批通道或诊断授权已变化')
        if mode == 'channel' and state['enabled'] and self.access.active(DiagnosticTarget(**session['target'])):
            return dict(state, diagnostic_scope=True, native_history=True)
        if mode == 'channel':
            passive = bool(state['enabled'] and session['target'].get('port')
                           and not self.execution.closing and not self.execution.closed)
            return {'enabled': False, 'capable': state['capable'], 'passive_serial': passive,
                    'reason': '未确认聊天主动诊断授权；可读取本项目已打开串口的近期输出' if passive else '未确认聊天主动诊断授权；仅分析留存材料'}
        if mode == 'archived' and state['capable']:
            return {'enabled': False, 'capable': True, 'reason': '历史批次仅分析留存材料'}
        if mode == 'report' and state['capable']:
            return {'enabled': False, 'capable': True, 'reason': '当前报告会话仅分析留存材料'}
        return state

    def tools_for_turn(self, state, scope):
        if state.get('read_scope'):
            if not state['capable']:
                return []
            allowed = {'ask_user', 'read_test_evidence'}
            if state.get('passive_serial'):
                allowed.add('read_serial_log')
            if state['enabled'] and state['read_scope'] == 'pc':
                allowed.update(('read_pc_environment', 'read_network_state'))
            return [t for t in super().tools_for_turn(dict(enabled=True, capable=True), scope) if t['name'] in allowed]
        if state.get('global_project'):
            if not state['enabled']:
                return []
            tool_scope = 'device' if state.get('fixed_device') else 'pc'
            tools = super().tools_for_turn(state, tool_scope)
            return [t for t in tools if t['name'] in DIAGNOSTIC_TOOLS] + (
                [SERIAL_SYSTEM_TOOL, TELNET_CONNECT_TOOL] if state.get('fixed_device') else [])
        tools = super().tools_for_turn(state, scope)
        if state.get('diagnostic_scope'):
            tools = [tool for tool in tools if tool['name'] in DIAGNOSTIC_TOOLS]
            if state.get('native_history'):
                tools.extend((HISTORY_TOOL, SERIAL_SYSTEM_TOOL))
            return tools
        if state.get('project_peer'):
            return [tool for tool in tools if tool['name'] == 'ask_user']
        if state.get('passive_serial'):
            tools.extend(tool for tool in tool_schemas(True) if tool['name'] == 'read_serial_log')
        return tools

    def _collect(self, identifier, name, params, target, settings, stop, executor):
        state = self.collection_status(identifier)
        if state.get('read_scope') and name not in {t['name'] for t in self.tools_for_turn(state, 'pc' if state['read_scope'] == 'pc' else 'device')}:
            raise ValueError('此操作超出本轮只读取证范围或授权已失效。')
        if name == HISTORY_TOOL['name']:
            if params or not state.get('native_history') or stop.is_set() or target != DiagnosticTarget(**self.store.chat(identifier)['target']):
                raise ValueError('历史查询仅可使用当前授权会话的绑定通道。')
            return bound_channel_report(self.execution, target.channel, stop)
        if (state.get('diagnostic_scope') and name not in DIAGNOSTIC_TOOLS
                and not (state.get('native_history') and name == SERIAL_SYSTEM_TOOL['name'])):
            raise ValueError('此工具不属于通道诊断范围')
        if state['enabled'] or name != 'read_serial_log' or self.local_mode(self.store.chat(identifier)) != 'channel':
            return super()._collect(identifier, name, params, target, settings, stop, executor)
        if stop.is_set() or not self.collection_status(identifier).get('passive_serial'):
            raise ValueError('已取消或目标串口的读取条件已变化，本次跳过')
        self.message(identifier, 'system', '正在读取已打开的串口：' + target.port, 'progress')
        return executor.execute(name, params, deep=True)

    def refresh_evidence(self, identifier):
        session = self.store.chat(identifier)
        if session_scope(session) != 'device' or session['run_id'] != self.context.run_id:
            return
        state = self.collection_status(identifier)
        if not state.get('enabled') or not (state.get('native_history') or state.get('fixed_device')):
            return
        channel = session['target']['channel']
        items = self.context.round_snapshot(session['run_id'], channel)
        self.store.add_chat_evidence_batch(identifier, (self.redactor.object(item) for item in items))


class QtAiChat:
    def __init__(self, store, workspace, emit, context, execution, *, model_store):
        self.model_store = model_store
        self.store = store
        self.access = QtDeviceDiagnostics(execution, store)
        self.diagnostic = AiDiagnosticService(emit, self.access.acquire_serial, execution.read_chat_serial, self.access.busy,
            store=store, manual_path=workspace.source_root / 'line_check_assistant_README.md',
            tool_factory=self.access.tool_factory, monitor_factory=lambda diagnostic: QtDiagnosticMonitor(diagnostic, self._profile))
        from src.services.diagnostic_incidents import DiagnosticIncidents
        from src.services.diagnostic_methods import DiagnosticMethods
        self.diagnostic.incidents = DiagnosticIncidents(self.diagnostic, DiagnosticMethods(workspace.directory))
        self.diagnostic.serial_receiver.on_signal = self.diagnostic.observe
        from src.services.diagnostic_teaching import IncidentTeaching
        self.incident_teaching = IncidentTeaching(self.diagnostic.incidents)
        self.diagnostic.busy_reason = self.access.busy_reason
        native_factory = self.diagnostic.client_factory
        def client_factory(profile, key, redactor):
            if profile.protocol == 'zcode':
                if frozen_zcode_profile(store, profile) is None:
                    raise ValueError('本机 ZCode 连接已变化，请核对模型连接后重新发送')
                credentials = None
                if project_account_id(profile) is not None:
                    credentials = lambda: project_credentials(store, profile)
                client = ZCodeClient(profile, redactor, emit, credentials=credentials)
                client.progress = self._cli_progress
                client.log_location = str(workspace.directory / 'workspace.log')
                return client
            return native_factory(profile, key, redactor)
        self.diagnostic.client_factory = client_factory
        try:
            self.conversation = QtLocalConversation(self.diagnostic, execution, self.access)
        except BaseException:
            self.diagnostic.begin_close()
            self.diagnostic.worker_thread.join()
            self.diagnostic.event_thread.join()
            raise
        self.diagnostic.conversation = self.conversation
        execution.chat_conversation = self.conversation
        self.conversation.local_route_profile = lambda requested: current_profile(store, requested)
        self.conversation.remote_route_profile = self._profile
        self.diagnostic.maintenance = self.conversation.maintenance = workspace.maintenance
        self.conversation.router.maintenance = workspace.maintenance
        self.titles = AiRecordTitles(store, self.diagnostic.emit)
        self.reports = QtAiReports(self.diagnostic, self.titles)
        self.handoff = QtAiReportHandoff(context, self.conversation)
        self.conversation.target_current = lambda target: self.handoff._target(target.channel) == target
        self.access.bind(self)
        self.diagnostic.shared_busy = self.conversation.shared_busy = self.access.shared_busy
        self.cases = QtAiCases(self.diagnostic)
        self.selected = self.conversation.router.current()
        self.cursor = None
        self.closing = False
        self.operator_actions = QtChatOperations(self, execution)
        self._last_view = None
        self._snapshot_generation = 0
        self._intent_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='qt-local-intent')
        self._intent = None
        self._authorization = None
        self._route_errors = {}
        self._identity_messages = deque(maxlen=64)
        self._next_job_poll = 0.

    def _cli_progress(self, stop, label):
        with self.conversation.lock:
            self.conversation.cli_stages[stop] = label
        try:
            self.conversation.updates.put_nowait('')
        except queue.Full:
            pass

    def _profile(self):
        return selected_profile(self.model_store)

    def _engine_profile(self, engine):
        if engine == 'native':
            return self._profile()
        if engine != 'zcode':
            raise ValueError('未知会话引擎')
        try:
            return chat_zcode_profile(self.model_store)
        except (OSError, ValueError) as error:
            raise ReviewRequired('configuration_incomplete', 'ZCode CLI 配置不可用：' + str(error),
                                 'model', 'zcode') from error

    def use_turn_profile(self, identifier, profile):
        session = self.store.chat(identifier)
        if profile is None or not profile.model:
            raise ValueError('请先在 AI 模型连接保存并选择模型')
        if not same_model_connection(current_profile(self.store, profile), profile):
            raise ValueError('请求使用的模型连接已变化，请重新发送')
        root_id = thread_id(session)
        root = self.store.chat(root_id) if root_id != identifier else session
        if not same_thread(root, session):
            raise ValueError('任务与所选会话不匹配')
        payload = asdict(profile)
        if session.get('profile') != payload or root.get('profile') != payload:
            with self.conversation.lock:
                changing = {row['id'] for row in (root, session) if row.get('profile') != payload}
                if (changing.intersection(self.conversation.running) or changing.intersection(self.conversation.executors)
                        or self._intent and self._intent.origin in changing):
                    raise ValueError('原模型请求仍在执行，请等待本轮收尾')
                self.store.set_turn_profile((root_id, identifier), payload)

    def _session_profile(self, session):
        self.conversation._profile(session)  # Validate the frozen identity against the current account.
        return ProviderProfile(**session['profile'])

    def bind_global_thread(self, project_session_id, global_root_id, permission_provider):
        session = self._managed_session(project_session_id)
        self.conversation.global_access.bind(session, global_root_id, permission_provider)
        if getattr(self.conversation, 'global_capabilities', None) is None:
            execution = self.conversation.execution
            execution.instance_registry()
            self.conversation.global_capabilities = GlobalProjectCapabilities(self.conversation, execution.capabilities)

    def set_global_history(self, child, messages, *, request_text=''):
        self.conversation.global_access.set_history(self._managed_session(child), messages, request_text=request_text)

    def start_global_power(self, child, request_id, expected_channels, original_text):
        from src.models.capabilities import CapabilityAuthority, CapabilityError, fingerprint
        from src.services.qt_workspace_chat import explicit_power_start
        session = self._managed_session(child)
        access = self.conversation.global_access
        saved = access.permission(session)
        execution = self.conversation.execution
        channels = tuple(expected_channels)
        if (not saved or saved[1] != 'full_access' or not saved[2] or not explicit_power_start(original_text, execution.context.identity)
                or not isinstance(request_id, str) or not 0 < len(request_id) <= 128 or not channels
                or any(type(n) is not int or n < 1 for n in channels) or len(channels) != len(set(channels))):
            raise CapabilityError('approval_required', '本次挂测需要明确的启动请求、参测通道及本会话完全访问')
        principal = fingerprint(('local', saved[0], execution.context.identity.project_id))
        def authorize():
            if (access.permission(session) != saved or execution.closing or execution.workspace_close_requested()
                    or execution.workspace.maintenance.active):
                raise CapabilityError('authorization_changed', '本次挂测的会话权限或项目状态已变化')
            return CapabilityAuthority(principal, child, request_id, channels, mode='full_access',
                                       grant_id=saved[2], verified_power_plan=True)
        original = execution.capabilities.jobs.find('aging.start', authorize())
        if original:
            if set(original['request']['arguments'].get('channel_ids', ())) != set(channels):
                raise CapabilityError('target_changed', '原请求已用于其他参测通道')
            return original['job_id']
        if execution.pending is not None or execution.resume.pending is not None:
            raise CapabilityError('review_pending', '项目已有待确认操作，请先完成原操作')
        confirmation = execution.prepare('aging.start', channels)
        return execution.confirm(confirmation.token, global_power_authority=authorize)

    def _configure_local(self, profile, targets):
        # Session selection must not replace the live monitor's model or target scope.
        if (self.diagnostic.trigger.enabled or self.diagnostic.monitor_jobs
                or self.diagnostic.monitor.running or self.diagnostic.monitor.executors):
            return
        self.diagnostic.configure(profile, targets)

    @property
    def maintenance_busy(self):
        diagnostic = self.diagnostic
        with diagnostic.lock:
            return (not diagnostic.idle or self._intent is not None or diagnostic.stops
                    or diagnostic.monitor.running or diagnostic.monitor.executors
                    or diagnostic.executors)

    def enable_project_peer(self, execution):
        from src.services.ai_capability_adapter import AiCapabilityAdapter
        execution.instance_registry()
        self.capabilities = execution.capabilities
        self.conversation.capabilities = AiCapabilityAdapter(self.conversation, self.capabilities)
        self.conversation.project_peer_enabled = True
        self.conversation.prepare_gateway_turn = self._configure_peer_turn
        self.conversation.peer_ready = lambda: not self.closing and self._profile() is not None

    def enable_direct_platform(self, authorized):
        from src.services.ai_capability_adapter import AiCapabilityAdapter
        execution = self.conversation.execution
        execution.instance_registry()
        self.capabilities = execution.capabilities
        self.conversation.capabilities = AiCapabilityAdapter(self.conversation, self.capabilities)
        self.conversation.direct_authority = authorized
        self.conversation.prepare_direct_turn = self.refresh_direct_targets
        self.refresh_direct_targets()

    def refresh_direct_targets(self):
        profile = self._profile()
        try:
            targets = self.handoff.configured_targets()
        except ValueError:
            targets = ()
        self._configure_local(profile, targets)

    def _configure_peer_turn(self):
        execution = self.conversation.execution
        if execution.closing or execution.workspace_close_requested():
            raise ValueError('项目正在收尾，本次消息未提交')
        profile = self._profile()
        if profile is None:
            raise ValueError('项目尚未选择 AI 模型，本次请求未提交')
        self._configure_local(profile, self.handoff.configured_targets())

    def _managed_session(self, identifier):
        session = self.store.chat(identifier)
        if session.get('batch_parent'):
            raise ValueError('批量内部会话由父记录管理')
        return session

    def _selected_session(self, identifier):
        if not identifier or identifier != self.selected:
            raise ValueError('会话选择已变化，请重新选择')
        return self._managed_session(identifier)

    def _select(self, identifier, *, from_route=False):
        self._managed_session(identifier)
        if self._intent is not None and identifier != self.selected and not from_route:
            self._intent.stop.set()
        self.selected = identifier
        self.cursor = None
        self.conversation.router.select(identifier)

    def clear_selection(self):
        self.selected = ''
        self.cursor = None
        self.conversation.router.select('')

    def _change_targets(self, session, command, text):
        if self.conversation.local_mode(session) not in ('general', 'business', 'channel', 'batch', 'pc_regular'):
            raise ValueError('此会话不能更改 DUT 目标')
        service = self.conversation.router.chat_targets
        configured = self.handoff.configured_targets()
        before = service.root(session)
        service.control(session, command, configured, text)
        if command[0] != 'show' and self.conversation.business_inputs.discard(before['id']):
            self.conversation.message(before['id'], 'system', '已切换目标，原业务补充已取消。')
        if command[0] != 'show' and before.get('business_draft'):
            self.store.update_chat(before['id'], business_draft=None)
            self.conversation.message(before['id'], 'system', '目标已重新选择，请为当前目标重新提出待办业务。')
        # A running request keeps its original execution, controls and approvals.
        if command[0] != 'show' and not self._is_running() and not session.get('pending'):
            root = service.root(self.store.chat(session['id']))
            numbers = selected_channels(root)
            self._configure_local(self._session_profile(session), configured)
            targets = {t.channel: t for t in configured}
            rows = [asdict(targets[n]) for n in numbers]
            scope = 'batch' if len(rows) > 1 else 'device' if rows else 'general'
            existing = next((r for r in self.store.chats() if same_thread(r, root)
                             and not r.get('source_report_id') and not r.get('batch_parent')
                             and not r.get('capability_business_batch') and r.get('scope') == scope
                             and (r.get('batch_targets') or ([r['target']] if r.get('target') else [])) == rows), None)
            if existing:
                sid = existing['id']
            else:
                sid = self.conversation.create_session(targets[numbers[0]] if scope == 'device' else None,
                    self._session_profile(session), scope=scope, batch_targets=rows if scope == 'batch' else None)
            service.bind(root, sid, configured)
            self._select_channel_route(sid)
        self.cursor = None

    def _select_channel_route(self, identifier):
        selected_scope = session_scope(self.store.chat(identifier))
        if selected_scope == 'device':
            self.store.update_chat(identifier, qt_channel_analysis=True)
        elif selected_scope == 'batch':
            self.store.update_chat(identifier, qt_batch_diagnostics=True)
        elif selected_scope == 'pc':
            self.store.update_chat(identifier, qt_pc_analysis=True)
        self._select(identifier, from_route=True)

    def _local_identity(self, identifier, text):
        profile = self._session_profile(self.store.chat(identifier)) if identifier else self._profile()
        model = _display_model(profile.model, self.diagnostic.redactor) if profile and profile.model.strip() else '未配置'
        answer = f'请求模型：{model}；服务端实际型号：未确认。\n本条由 DUTPilot 本地读取配置，未调用模型。'
        with self.store.lock:
            anchor = self.store.db.execute('SELECT max(id) FROM chat_messages WHERE session_id=?',
                                           (identifier,)).fetchone()[0] or 0
        stamp = timestamp()
        self._identity_messages.append((identifier, anchor, (ChatMessageView('user', text.strip(), stamp, 'text'),
                                        ChatMessageView('assistant', answer, stamp, 'text'))))
        self._route_errors.pop(identifier, None)
        self.conversation.local_display(identifier, '本条为本地配置查询，未调用模型')
        self.cursor = None
        self.diagnostic.emit('[Ai助手] 已在本地完成模型身份查询')

    def incident_model_matches(self, session):
        profile = session.get('profile') or {}
        return (bool(profile) and profile.get('protocol') != 'zcode'
                and same_model_connection(ProviderProfile(**profile), self.access.profile))

    def incident_peer_channels(self, session, *, verify=True):
        if not self.access.permission_revision or not self.incident_model_matches(session):
            return ()
        return tuple(t.channel for t in self.access.targets if not verify or self.access.active(t))

    def _send(self, identifier, text, *, authorization_review=False):
        if identifier:
            session = self._selected_session(identifier)
            if self.conversation.business_inputs.local(thread_id(session), text):
                return
        if (identifier == self.selected and is_model_identity_question(text) and self._intent is None
                and not self._is_running() and (not identifier or
                    self.conversation.local_mode(self._selected_session(identifier)) == 'general')):
            self._local_identity(identifier, text)
            return
        session = self._selected_session(identifier)
        mode = self.conversation.local_mode(session)
        if mode == 'report':
            reply = self.incident_teaching.operator_input(self.conversation.execution, session, text)
            if reply is not None:
                respond(self, session, text, reply)
                return
            try:
                report = self.store.report(session['source_report_id'])
            except ValueError:
                report = {}
            if report.get('incident'):
                from src.services.diagnostic_incidents import presentation
                self.conversation.add_evidence(identifier, '当前事件', presentation(report['incident']),
                                               '同一事件已保存的证据和带教记录')
        if not mode:
            raise ValueError('此历史会话当前仅可查看；请新建会话')
        access = getattr(self.conversation, 'global_access', None)
        if access and access.permission(session) and mode not in ('report', 'archived'):
            return self._send_global(session, text, access)
        if mode == 'pc' and self._intent is None and self._is_running():
            # Supplements belong to the already admitted read-only turn. They
            # cannot change target or mode while that turn is still running.
            self.conversation.send(identifier, text, diagnosis_only=True, _supplement_only=True)
            self.cursor = None
            return
        original_text = text
        if getattr(self, 'operator_actions', None) and self.operator_actions.current_review(identifier):
            self.operator_actions.pending = None
            self.store.update_chat(identifier, onu_preparation=None)
        target_service = self.conversation.router.chat_targets
        if mode in ('general', 'business', 'channel', 'batch', 'archived') and not self._is_running() and self._intent is None:
            reconciliation = reconciliation_request(text)
            if reconciliation:
                root = target_service.root(session)
                if (root.get('profile') or {}).get('protocol') != 'zcode':
                    notice = self._local_business_adapter().reconciliation_text(root, reconciliation, archived=mode == 'archived')
                    respond(self, session, text, self.diagnostic.redactor.text(notice))
                    return
        if mode in ('general', 'business', 'channel', 'batch', 'pc_regular'):
            root = target_service.root(session)
            if mode != 'pc_regular' and not self._is_running() and self._intent is None:
                from src.services.chat_project_configuration import configuration_question, READ_CONFIG
                if getattr(self, 'operator_actions', None) and self.operator_actions.continue_onu(identifier, text):
                    return
                query = configuration_question(text, root.get('last_configuration_query'))
                if query is not None:
                    self.operator_actions.prepare_natural(identifier, text, READ_CONFIG, query)
                    return
                from src.services.chat_direct_business import explicit_request
                request = None if text.lstrip().startswith('/') else explicit_request(text)
                if request:
                    operation, args = request
                    if operation in ('get_job_status', 'cancel_job'):
                        command = '/任务状态' if operation == 'get_job_status' else '/停止任务'
                        return self.operator_actions.handle(identifier, command + ' ' + args['job_id'])
                    if operation == 'consult':
                        respond(self, session, text, '可以使用本项目 ONU 注册模块测试 OLT 登录。执行前会核对项目连接和授权范围。')
                        return
                    if operation.startswith('onu.'):
                        args['family'] = self.conversation.execution._onu_configuration()['olt_family']
                    if operation == 'onu.register':
                        return self.operator_actions.prepare_registration(identifier, text, args)
                    return self.operator_actions.prepare_natural(identifier, text, operation, args)
            choices = root.get('qt_receipt_choices') or []
            if choices:
                answer = re.fullmatch(r'(?:第)?([0-9]+)(?:项|个)?[。]?', text.strip())
                if answer:
                    index = int(answer[1]) - 1
                    if not 0 <= index < len(choices):
                        raise ValueError('请回复列表中的有效任务序号。')
                    row = self.store.chat(choices[index])
                    if not same_thread(row, root):
                        raise ValueError('任务所属会话已变化，请重新查询。')
                    respond(self, session, text, self._local_business_adapter().status_text(row['id']))
                    self.store.update_chat(root['id'], qt_receipt_choices=None)
                    return
                self.store.update_chat(root['id'], qt_receipt_choices=None)
            command = selection_command(text)
            if command:
                self._change_targets(session, command, text)
                return
            if mode != 'pc_regular' and text.strip() != RESULT and not text.startswith('确认固件适配'):
                # A shorthand version follow-up is resolved before context can
                # select another execution record. No model or device is used here.
                text, followup_clarify = target_service.local_version_followup(session, text, self.handoff.configured_targets())
                if followup_clarify:
                    raise ValueError(followup_clarify)
                context, text, clarify = target_service.context(session, text, self.handoff.configured_targets())
                if clarify:
                    self.store.update_chat(identifier, routing_pending=dict(request=text, targets=[
                        self.diagnostic.redactor.object(asdict(t)) for t in self.handoff.configured_targets()]))
                    self.conversation.message(identifier, 'user', text)
                    self.conversation.message(identifier, 'assistant', clarify, 'question')
                    return
                if context['id'] != identifier and not self._is_running():
                    self.use_turn_profile(context['id'], self._session_profile(session))
                    self._select(context['id'])
                    identifier = context['id']
                    session = self.store.chat(identifier)
                    mode = self.conversation.local_mode(context)
        if mode == 'business' and text.strip() == RESULT:
            adapter = self._local_business_adapter()
            result = adapter.status_text(identifier)
            self.conversation.message(identifier, 'user', text)
            self.conversation.message(identifier, 'assistant', result, 'local_business_result')
            self.diagnostic.emit('[Ai助手] 已核对原业务任务回执')
            return
        if mode == 'business' and session.get('qt_business_tool') == 'start_firmware_upgrade':
            if re.fullmatch(r'确认固件适配\s+[0-9a-f]{8}', text.strip()):
                expected = session.get('qt_firmware_confirmation')
                if session.get('qt_business_arguments') is not None:
                    if expected != text.strip() or self._is_running():
                        raise ValueError('当前请求没有对应的待核实固件。')
                    adapter = self._local_business_adapter()
                    adapter.accept_confirmation(identifier, text)
                    self.store.update_chat(identifier, qt_firmware_confirmation=None, qt_admission_code='compatibility_confirmed')
                    channels = tuple(t['channel'] for t in session['batch_targets'])
                    return self._admit_business(session, text, '继续已核实固件的升级预检', ('start_firmware_upgrade', channels),
                                                authorization_review, arguments=session['qt_business_arguments'])
                self._local_business_adapter().accept_confirmation(identifier, text)
                self.store.update_chat(identifier, qt_firmware_confirmation=None, qt_admission_code='compatibility_confirmed')
                self.conversation.message(identifier, 'system', '固件适配已按原业务核实，请重新提交升级请求。')
                return
        if mode in ('general', 'business', 'channel', 'batch'):
            business = local_business_request(text)
            if business:
                if self._intent is not None or self._is_running():
                    raise ValueError('本轮仍在执行，请等待回执。')
                return self._admit_business(session, original_text, text, business, authorization_review)

        if self._intent is not None:
            raise ValueError('上一条消息仍在识别目标，请等待或停止本轮')
        if mode in ('general', 'pc', 'pc_regular', 'channel', 'batch', 'business'):
            profile = self._session_profile(session)
            text = text.strip()
            if not 1 <= len(text) <= 32768:
                raise ValueError('请输入1至32768字符；较长日志请导入文本材料')
            if not profile or not profile.model.strip():
                raise ReviewRequired('configuration_incomplete', '请先保存并选择模型配置', 'model', 'model')
            targets = self.handoff.configured_targets()
            invalid = invalid_dut_notice(text, targets)
            if invalid:
                raise ValueError(invalid)
            self._configure_local(profile, targets)
            self._route_errors.pop(identifier, None)
            self.conversation.local_display(identifier, '本条尚无可核对的模型请求')
            router = self.conversation.router
            batch_reply = mode == 'batch' and self.conversation.batch.fast_route(text, session, targets, False)
            channel_route = explicit_channel_route(text, session)
            direct = channel_route and (not channel_route['question'] or session.get('routing_pending')
                                        or channel_route['channel'] not in {target.channel for target in targets}
                                        or channel_route['question'].startswith(('分析', '排查', '诊断'))
                                        or re.match(r'^(?:读取|查看|查询)(?:当前|这条|该)?串口(?:的)?'
                                                    r'(?:近期|最近|当前)?(?:日志|输出)', channel_route['question']))
            if direct and not batch_reply and not target_service.root(session).get('business_draft'):
                result = router.send(text, profile, selected=identifier, diagnosis_only=False,
                                     explicit_device_only=True, on_selected=self._select_channel_route)
                if isinstance(result, dict) and result.get('submitted') is False:
                    self.conversation.local_display(self.selected, '本条为本地目标切换，未调用模型')
            else:
                stop = self.conversation.new_turn_stop(session, profile)
                run_id = self.conversation.context.run_id
                root = target_service.root(session)
                if mode in ('general', 'business', 'channel', 'batch'):
                    root = dict(root, business_operations=available_operations(self.conversation.execution.instance_registry()))
                future = self._intent_worker.submit(self.conversation.resolve_intent, text, session, targets, profile, stop, root)
                self._intent = _PendingIntent(identifier, original_text, profile, targets, run_id, stop, future, root, authorization_review)
        else:
            diagnosis_only = None if mode in ('report', 'archived') else mode == 'pc'
            self.conversation.send(identifier, text, diagnosis_only=diagnosis_only)
        self.cursor = None

    def pending_project_question(self, session):
        pending = session.get('pending')
        if (not isinstance(pending, dict) or not pending.get('id') or session['id'] != self.selected
                or session.get('status') != '等待你回复' or not self.conversation.global_access.permission(session)):
            return None
        return ProjectQuestion(self.handoff.context.identity.project_id, thread_id(session), self.selected, pending['id'])

    def answer_project_question(self, expected, text):
        session = self._selected_session(expected.execution)
        if (self.closing or self._is_running() or self.pending_project_question(session) != expected
                or not self.conversation.local_mode(session) or self.operator_actions.current_review(self.selected)
                or self.conversation.business_inputs.pending(expected.session) or getattr(self, '_authorization', None)):
            raise ValueError('项目会话或待答问题已变化，请核对当前追问。')
        selection = self.conversation.router.chat_targets
        targets = self.handoff.configured_targets()
        channels = selected_channels(session)
        selection.validate_default(session, channels, targets)
        self.use_turn_profile(self.selected, self._engine_profile('native'))
        by_channel = {t.channel: t for t in targets}
        access = self.conversation.global_access
        bound_targets = tuple(by_channel[c] for c in channels)
        with access.lock:
            previous = access.turns.get(self.selected)
        if previous and previous.targets != bound_targets:
            raise ValueError('追问时的 DUT 目标已变化，请核对后重新提出请求。')
        access.freeze(session, bound_targets, text)
        self.conversation.send(self.selected, text, diagnosis_only=False, _batch_dispatch=True,
                               _submit_guard=lambda: self.pending_project_question(self.store.chat(expected.execution)) == expected)
        self.cursor = None
        self.diagnostic.emit('[AI助手] 补充内容已送达原项目会话 · 问题 ' + expected.question_id)
        return self.snapshot()

    def _send_global(self, session, text, access, *, target_resolved=False):
        from src.services import qt_version_tasks as versions
        targets = self.handoff.configured_targets()
        selection = self.conversation.router.chat_targets
        user_text = text
        version_intent = None
        if not target_resolved and not self._intent and not self._is_running():
            if session.get('qt_operator_jobs') and not versions.adjusts_next_step(text):
                self.operator_actions.publish_jobs(session['id'], session)
                session = self.store.chat(session['id'])
                if self._is_running():
                    raise ValueError('正在按原要求重试版本查询，请稍后再发送。')
            version_intent = versions.resolve(self, session, text, targets)
            if version_intent is True:
                return
            if version_intent:
                if version_intent.parent:
                    return versions.send_retry(self, session, targets, version_intent, text)
                text = '查询' + dut_labels(version_intent.channels) + '的软件版本'
        control = selection_command(text)
        if not control and re.fullmatch(r'(?:DUT|CH|通道)\s*\d+', text.strip(), re.I):
            control = ('set', requested_project_duts(text))
        if control:
            self._change_targets(session, control, text)
            return
        mode = self.conversation.local_mode(session)
        permission = access.permission(session)
        if mode == 'pc' and self._intent is None and self._is_running():
            if access.valid(session) and access.read_scope(session['id']) == 'pc':
                self.conversation.send(session['id'], text, diagnosis_only=True, _supplement_only=True)
                self.cursor = None
                return
        if self._is_running() or self._intent:
            raise ValueError('上一条消息正在处理，请等待本次请求收尾')
        text, clarify = selection.local_version_followup(session, text, targets)
        if clarify:
            respond(self, session, user_text, clarify)
            return
        root = selection.root(session)
        pc_request = re.search(r'(?:查询|查看|检查|读取|诊断|排查|核对)(?:一下)?(?:本机|本地电脑|测试电脑)(?:电脑)?(?:环境|网络|状态|网卡|路由|连接|问题)', text)
        if (not target_resolved and not requested_project_duts(text) and not named_dut_query(text)
                and (pc_request or mode in ('pc', 'pc_regular') and not text.startswith('/'))):
            profile = self._session_profile(session)
            stop = self.conversation.new_turn_stop(session, profile)
            self._configure_local(profile, targets)
            future = self._intent_worker.submit(self.conversation.resolve_intent, text, session, targets, profile, stop, root)
            self._intent = _PendingIntent(session['id'], text, profile, targets, self.conversation.context.run_id,
                stop, future, dict(root, global_pc_revision=permission))
            self.cursor = None
            return
        if (not target_resolved and re.search(r'切换|切回|切到|换到|换成|换个|改查|改为|改成|更换', text)
                and re.search(r'目标|样机|设备|对象|通道|测试位|本机|DUT', text, re.I)):
            profile = self._session_profile(session)
            stop = self.conversation.new_turn_stop(session, profile)
            self._configure_local(profile, targets)
            pending_root = dict(root, global_selection_revision=access.permission(session))
            self._route_errors.pop(session['id'], None)
            future = self._intent_worker.submit(self.conversation.resolve_intent, text, session, targets, profile, stop, root)
            self._intent = _PendingIntent(session['id'], text, profile, targets, self.conversation.context.run_id,
                                         stop, future, pending_root)
            self.cursor = None
            return
        fixed = ()
        one_turn_target = False
        project_name = self.conversation.global_capabilities.service.project_context.identity.name
        words = text.split(maxsplit=2)
        if not words:
            raise ValueError('请输入消息')
        if words[0] == '/执行业务':
            if len(words) < 2:
                raise ValueError('请提供要执行的已注册业务名称')
            operation, raw = words[1], words[2] if len(words) == 3 else ''
            arguments = json.loads(raw or '{}')
            if not isinstance(arguments, dict):
                raise ValueError('业务参数应为 JSON 对象')
            from src.models.capabilities import validate_schema
            schema = self.conversation.global_capabilities.service.registry.get(operation).input_schema
            validate_schema(arguments, dict(schema, required=[]))
            requested = tuple(arguments.get('channel_ids', ()))
            fixed = (operation, arguments)
            text = '/执行业务 ' + operation + '（本机已输入参数）'
            user_text = text
        else:
            question = project_dut_question(text, (project_name,))
            if question.project_name and question.project_name != project_name:
                raise ValueError('本次指定的项目与执行项目不一致，请核对项目名称。')
            one_turn_target = question.temporary
            request = local_business_request(question.text)
            requested = request[1] if request else (named_dut_query(question.text) or requested_project_duts(question.text))
            if request and request[0] in ('query_device_version', 'power_on', 'power_off'):
                from src.services.ai_capability_adapter import FAST_CAPABILITIES
                fixed = (FAST_CAPABILITIES[request[0]][0], dict(channel_ids=list(requested)))
        numbers = requested or selected_channels(root)
        snapshot = selection.validate(numbers, targets)
        if not requested and 'dut_selection' in root and root['dut_selection'] != snapshot:
            raise ValueError('当前目标映射已变化，请重新选择目标')
        if fixed and fixed[0] == 'device.version':
            self.diagnostic.emit(f'[AI助手] 已识别软件版本查询目标 · {project_name} · {dut_labels(numbers)}')
        selected = {target.channel: target for target in targets}
        if numbers and not (one_turn_target or temporary_query(text)):
            self.store.update_chat(root['id'], dut_selection=snapshot)
        if len(numbers) == 1 and (session.get('target') or {}).get('channel') != numbers[0]:
            rows = [r for r in self.store.chats() if same_thread(r, root)
                    and r.get('target') == asdict(selected[numbers[0]]) and not r.get('source_report_id')
                    and not r.get('batch_parent')]
            sid = rows[0]['id'] if rows else self.conversation.create_session(
                selected[numbers[0]], self._session_profile(session))
            self.use_turn_profile(sid, self._session_profile(session))
            selection.bind(root, sid, targets)
            self._select_channel_route(sid)
            session = self.store.chat(sid)
        elif len(numbers) != 1 and session['id'] != root['id']:
            self.use_turn_profile(root['id'], self._session_profile(session))
            selection.bind(root, root['id'], targets)
            self._select(root['id'])
            session = self.store.chat(root['id'])
        channel_route = explicit_channel_route(text, session)
        query = channel_route['question'] if channel_route else text
        passive = re.fullmatch(r'(?:请)?(?:读取|查看|查询)(?:一下)?(?:当前|这条|该|已打开的)?串口(?:的)?'
                              r'(?:近期|最近|当前)?(?:日志|输出)[。？?]?', query.strip())
        if passive and len(numbers) != 1:
            raise ValueError('读取已打开串口需要一个明确的 DUT 通道。')
        access.freeze(session, tuple(selected[n] for n in numbers), text, fixed=fixed, version_intent=version_intent,
                      read_scope='serial' if passive else '')
        self.conversation.send(session['id'], text, diagnosis_only=False, _batch_dispatch=True, _user_text=user_text)
        self.cursor = None

    def _admit_business(self, session, original_text, text, business, authorization_review, arguments=None):
        _, numbers = business
        profile = self._session_profile(session)
        if profile.protocol != 'zcode':
            self.store.key(profile)
        elif project_account_id(profile):
            project_credentials(self.store, profile)
        configured = self.handoff.configured_targets()
        invalid = [n for n in numbers if n not in {t.channel for t in configured}]
        if invalid:
            raise ValueError(dut_labels(invalid) + ' 目标无效，当前有效 DUT：' +
                             (dut_labels(t.channel for t in configured) or '暂无'))
        targets = {t.channel: t for t in configured if self.access.active(t)}
        missing = [n for n in numbers if n not in targets]
        if authorization_review and (not profile or not same_model_connection(profile, self.access.profile) or missing):
            return self._prepare_chat_authorization(session, original_text, text, business, profile, configured, missing, arguments)
        if not profile or not same_model_connection(profile, self.access.profile):
            raise ValueError('当前会话模型与诊断授权不一致，请在聊天权限入口确认模型和本次业务的全部通道。')
        if missing:
            label = dut_labels(missing)
            raise ValueError(f'{label} 未取得当前诊断授权，请在聊天权限入口确认本次业务的全部通道。')
        self._dispatch_local_business(session, original_text, text, business, profile, configured, targets, arguments=arguments)

    def _prepare_chat_authorization(self, session, original_text, text, business, profile, configured, missing, arguments=None):
        if not profile or not profile.model.strip():
            raise ReviewRequired('configuration_incomplete', '请在模型连接中配置当前会话的模型', 'model', 'model')
        engine = 'zcode' if profile.protocol == 'zcode' else 'native'
        if self.access.bound_profile(profile) is None:
            raise ReviewRequired('configuration_incomplete', '当前会话模型已变化，请在模型连接中核对后重新发送', 'model', engine)
        numbers = business[1]
        if not self.access.permission_revision:
            reason = '尚未确认聊天诊断授权'
        elif not same_model_connection(profile, self.access.profile):
            reason = '当前会话模型与原诊断授权不一致'
        else:
            reason = dut_labels(missing) + ' 未取得当前诊断授权'
        settings = self.access.view(chat_scope=True, requested_engine=engine, session_profile=profile)
        active = settings['active'] if same_model_connection(profile, self.access.profile) else []
        settings.update(reason=reason, required_channels=tuple(numbers),
                        active=sorted(set(active) | set(numbers)))
        self._authorization = _PendingChatAuthorization(
            settings['token'], session['id'], original_text, text, business, profile, tuple(configured),
            self.conversation.context.run_id, tuple(selected_channels(self.conversation.router.chat_targets.root(session))),
            self.access.permission_revision, engine, arguments)
        self.diagnostic.emit('[Ai助手] 本次请求等待聊天诊断授权：' + reason + '；目标 ' + dut_labels(numbers))
        return ChatAuthorizationReview(settings, (thread_id(session), original_text))

    def _discard_chat_authorization(self):
        pending = getattr(self, '_authorization', None)
        self._authorization = None
        self._business_review = None
        if pending and self.access.pending and self.access.pending[0] == pending.token:
            self.access.pending = None

    def _confirm_chat_authorization(self, args, pending):
        # Consume the continuation before any action; a repeated confirmation cannot replay a request.
        self._authorization = None
        try:
            session = self._selected_session(pending.session)
            configured = self.handoff.configured_targets()
            selection = tuple(selected_channels(self.conversation.router.chat_targets.root(session)))
            if (self._intent is not None or self._is_running() or self.closing
                    or self._session_profile(session) != pending.profile or tuple(configured) != pending.targets
                    or self.conversation.context.run_id != pending.run_id or selection != pending.selection
                    or self.access.permission_revision != pending.revision
                    or self.access.bound_profile(pending.profile) is None):
                raise ValueError('确认期间会话、模型、目标、授权或批次已变化，请重新发送')
            if ((args[8] if len(args) > 8 else 'native') != pending.engine or args[6]
                    or not set(pending.business[1]) <= set(args[1])):
                raise ValueError('请确认原请求的模型及全部 DUT 通道，不启用自动监控')
            self.access.confirm(*args)
            targets = {t.channel: t for t in configured if self.access.active(t)}
            if (not same_model_connection(self.access.profile, pending.profile) or any(n not in targets for n in pending.business[1])
                    or self._intent is not None or self._is_running()):
                raise ValueError('当前授权或请求状态已变化，请重新发送')
            self.diagnostic.emit('[Ai助手] 授权确认完成，继续原请求：' + dut_labels(pending.business[1]))
            self._dispatch_local_business(session, pending.original_text, pending.text, pending.business,
                                          pending.profile, configured, targets, arguments=pending.arguments)
        except Exception:
            if self.access.pending and self.access.pending[0] == pending.token:
                self.access.pending = None
            raise

    def _dispatch_local_business(self, session, original_text, text, business, profile, configured, targets, *, arguments=None):
        name, numbers = business
        self._local_business_adapter()
        self._configure_local(profile, configured)
        sid = self.conversation.create_session(None, profile, title=text[:80], scope='batch',
            batch_targets=[asdict(targets[n]) for n in numbers], default_permission=self.access.permission_mode)
        label = dut_labels(numbers)
        self.store.update_chat(sid, qt_business_tool=name, qt_business_arguments=arguments, capability_business_batch=True,
                               qt_permission_revision=self.access.permission_revision,
                               title='本地业务 · ' + label)
        target_service = self.conversation.router.chat_targets
        temporary = temporary_query(original_text) or re.match(r'^(?:本次|这次|本条)\s*只', original_text.strip())
        target_service.bind(session, sid, configured, remember=not temporary and
                            (arguments is not None or name == 'query_device_version' or not selected_channels(target_service.root(session))))
        getattr(self, '_route_errors', {}).pop(session['id'], None)
        self._select(sid, from_route=True)
        root = self.store.chat(thread_id(session))
        if arguments is not None:
            self.store.update_chat(sid, qt_request_selection=root.get('dut_selection'))
        self.store.update_chat(root['id'], business_draft=None, qt_receipt_choices=None)
        try:
            self.conversation.send(sid, text, _batch_dispatch=True, _user_text=original_text)
        except Exception as exc:
            self.store.update_chat(root['id'], business_draft=root.get('business_draft'),
                                   qt_receipt_choices=root.get('qt_receipt_choices'))
            self.store.update_chat(sid, status='失败，可继续')
            respond(self, self.store.chat(sid), original_text, '业务提交未完成：' + self.diagnostic.redactor.text(str(exc)))
            raise

    def _local_business_adapter(self):
        execution = self.conversation.execution
        execution.instance_registry()
        adapter = QtNativeBusinessAdapter(self.conversation, execution.capabilities)
        self.conversation.local_business_adapter = adapter
        return adapter

    def finish_intent(self):
        pending = self._intent
        if pending is None or not pending.future.done():
            return
        business_route = False
        try:
            if self.closing or self.selected != pending.origin:
                return
            if pending.stop.is_set():
                raise InterruptedError('本机目标识别已取消')
            decision = pending.future.result()
            if (self._session_profile(self.store.chat(pending.origin)) != pending.profile or self.handoff.configured_targets() != pending.targets
                    or self.conversation.context.run_id != pending.run_id):
                raise ValueError('识别期间目标、批次或模型已变化，请重新发送')
            if 'global_pc_revision' in pending.selection_root:
                session = self.store.chat(pending.origin)
                access = self.conversation.global_access
                expected = pending.selection_root['global_pc_revision']
                def current():
                    return access.permission(session) == expected and bool(expected[2])
                if not current():
                    raise ValueError('识别期间全局授权已变化，请重新发送')
                if decision['intent'] == 'clarify' or decision['scope'] != 'pc':
                    respond(self, session, pending.text, decision.get('clarification') or '请明确本机诊断或新的目标。')
                    return
                def select_pc(identifier):
                    if not current() or session_scope(self.store.chat(identifier)) != 'pc':
                        raise ValueError('本机取证目标或全局授权已变化')
                    self._select_channel_route(identifier)
                    access.freeze(self.store.chat(identifier), (), pending.text, read_scope='pc', origin=session)
                self.conversation.router.send(pending.text, pending.profile, selected=pending.origin,
                    local_intent=decision, selection_root=pending.selection_root, guard=current, on_selected=select_pc)
                self.cursor = None
                return
            if 'global_selection_revision' in pending.selection_root:
                session = self.store.chat(pending.origin)
                access = self.conversation.global_access
                if access.permission(session) != pending.selection_root['global_selection_revision']:
                    raise ValueError('识别期间会话权限已变化，请重新选择目标')
                if decision['intent'] == 'clarify':
                    respond(self, session, pending.text, decision.get('clarification') or '请明确要切换的样机或本机电脑')
                    return
                if decision['scope'] not in ('device', 'batch', 'pc'):
                    raise ValueError('无法确定新的排查对象，请明确样机或本机电脑')
                numbers = (decision['channel'],) if decision['scope'] == 'device' else tuple(decision.get('channels', ()))
                self._intent = None
                self._change_targets(session, ('set', numbers), pending.text)
                if decision.get('question') and re.search(r'并|然后|接着|再(?:查|读|执行|打开|连)', pending.text):
                    self._send_global(self.store.chat(self.selected), pending.text, access, target_resolved=True)
                return
            if decision.get('workflow') == 'business' and 'business_operations' in pending.selection_root:
                self._route_errors.pop(pending.origin, None)
                business_route = True
                self._intent = None  # Routing is complete; the project worker now owns admission.
                review = finish_business(self, pending, decision)
                if review is not None and not isinstance(review, ChatOperationReview):
                    self._business_review = review
                self.cursor = None
                return
            if decision.get('scope') == 'batch' and decision.get('workflow') != 'business' and decision.get('intent') != 'clarify':
                channels = decision.get('channels') or [t['channel'] for t in self.store.chat(pending.origin).get('batch_targets', ())]
                valid = {t.channel for t in pending.targets if self.access.active(t)}
                if not channels or any(c not in valid for c in channels):
                    raise ValueError('请先通过聊天权限入口确认本次批量目标')
            result = self.conversation.router.send(pending.text, pending.profile, selected=pending.origin,
                local_intent=decision, selection_root=pending.selection_root,
                on_selected=self._select_channel_route)
            if isinstance(result, dict) and result.get('submitted') is False:
                if pending.stop not in self.conversation.route_display:
                    self.conversation.local_display(self.selected, '本条为本地目标处理，未调用模型')
            self.cursor = None
        except Exception as exc:
            if not self.closing and self.selected == pending.origin:
                if business_route:
                    respond(self, self.store.chat(pending.origin), pending.text, self.diagnostic.redactor.text(str(exc)))
                    return
                reason = (_engine_model(pending.profile, self.diagnostic.redactor) + ' · 目标识别：'
                          + self.diagnostic.redactor.text(str(exc)))
                self._route_errors[pending.origin] = (pending.text, reason)
                if pending.stop not in self.conversation.route_display:
                    self.conversation.local_display(pending.origin, '本次识别没有可核对的模型用量')
                self.diagnostic.emit('本机会话目标识别失败：' + reason)
        finally:
            self._intent = None
            self.conversation.notify(self.selected)

    def _rename(self, identifier, title):
        self.titles.rename('chat', identifier, self.diagnostic.redactor.text(title))

    def new_local_thread(self, profile):
        """Create an explicitly scoped conversation; do not send or grant access."""
        if (profile != self.diagnostic.profile and not self.diagnostic.trigger.enabled
                and not self.diagnostic.monitor_jobs and not self.diagnostic.monitor.running
                and not self.diagnostic.monitor.executors and not self.access.targets):
            self.diagnostic.configure(profile, ())
        self._select(self.conversation.create_blank_session(profile))
        return self.snapshot()

    def _delete(self, identifiers):
        if self._intent is not None and self._intent.origin in identifiers:
            raise ValueError('此会话正在识别目标，请停止并等待收尾后再删除')
        for identifier in identifiers:
            self._managed_session(identifier)
        related = [row['id'] for row in self.store.chats() if row.get('thread_root') in identifiers]
        if self._intent is not None and self._intent.origin in related:
            raise ValueError('此会话正在识别目标，请停止并等待收尾后再删除')
        count = self.conversation.delete_sessions(identifiers)
        self._clear_deleted_displays(identifiers)
        remaining = [row for row in self.store.chats() if not row.get('batch_parent')]
        if self.selected and not any(row['id'] == self.selected for row in remaining):
            if remaining:
                self._select(remaining[0]['id'])
            else:
                self.clear_selection()
        return self.snapshot(deleted=count)

    def _clear_deleted_displays(self, identifiers):
        with self.conversation.lock:
            for identifier in identifiers:
                self._route_errors.pop(identifier, None)
                self.conversation.reply_display.pop(identifier, None)
                self.conversation.aborted_reply_display.pop(identifier, None)

    def finish_workspace_deletion(self, identifiers):
        # The transaction already removed persisted selections. Only reconcile live state here.
        if self.selected in identifiers:
            self.selected = ''
            self.cursor = None
        self._clear_deleted_displays(identifiers)
        for identifier in identifiers:
            self.conversation.permissions.forget(identifier)
            self.conversation.notify(identifier)

    def _report_supplement(self, session):
        if (not session.get('diagnosis_only') or not session.get('source_report_id')
                or (session.get('profile') or {}).get('protocol') == 'zcode'
                or self.conversation.local_mode(session) != 'report'):
            return None
        identifier = session['id']
        with self.conversation.lock:
            stop = self.conversation.running.get(identifier)
            task = self.conversation.tasks.get(identifier)
            if stop is not None and not stop.is_set() and task is not None and task.accepting:
                return ReportSupplement(identifier, session['source_report_id'], task.turn_id)
        return None

    def execute(self, operation, args):
        if operation == 'ai_chat_poll':
            return None if self.closing else self._poll()
        if self.closing:
            raise ValueError('AI 会话正在关闭')
        if operation == 'ai_chat_send' and len(args) == 3 and isinstance(args[2], ReportSupplement):
            root, text, ticket = args
            session = self._selected_session(ticket.session)
            if root != thread_id(session) or ticket != self._report_supplement(session):
                raise ValueError('原报告排查已结束或切换，本条补充未发送。')
            self.conversation.supplement_report(ticket.session, ticket.report, ticket.turn, text)
            self.cursor = None
            return self.snapshot()
        pending = getattr(self, '_authorization', None)
        if operation == 'ai_chat_cancel_authorization':
            if pending and args == (pending.token,):
                self._discard_chat_authorization()
                self.diagnostic.emit('[Ai助手] 已取消本次聊天诊断授权，原请求未执行')
            return self.snapshot()
        if pending and operation in ('ai_chat_send', 'ai_chat_select', 'ai_chat_new', 'ai_chat_new_pc',
                'ai_chat_targets', 'ai_chat_stop', 'ai_chat_set_permission', 'ai_chat_monitor_settings',
                'ai_chat_monitor_off', 'ai_chat_delete', 'ai_chat_delete_many'):
            self._discard_chat_authorization()
        # The view addresses a conversation. Only its current execution handles
        # task-specific commands. Management and pagination retain the root ID.
        requested_id = args[0] if args else None
        if args and self.selected and isinstance(args[0], str) and args[0] != self.selected and operation in (
                'ai_chat_send', 'ai_chat_stop', 'ai_chat_import', 'ai_chat_evidence', 'ai_chat_page',
                'ai_chat_progress', 'ai_chat_permissions', 'ai_chat_review', 'ai_chat_decide',
                'ai_chat_operator_confirm', 'ai_chat_commands', 'ai_chat_targets') and args[0] == thread_id(self.store.chat(self.selected)):
            args = (self.selected, *args[1:])
        if operation == 'ai_chat_targets':
            session = self._selected_session(args[0])
            numbers = tuple(args[1])
            self._change_targets(session, ('set', numbers), '选择目标 ' + (dut_labels(numbers) or '无'))
            return self.snapshot()
        if operation == 'ai_chat_commands':
            return requested_id, self.operator_actions.suggestions(args[0])
        if operation == 'ai_chat_monitor_settings':
            return self.access.view()
        if operation == 'ai_chat_set_permission':
            settings = self.access.change_permission(*args)
            return settings if settings is not None else self.snapshot()
        if operation == 'ai_chat_monitor_apply':
            if pending:
                if args[0] != pending.token:
                    raise ValueError('诊断设置已失效，请确认当前请求')
                self._confirm_chat_authorization(args, pending)
            else:
                self.access.confirm(*args)
            return self.snapshot()
        if operation == 'ai_chat_monitor_off':
            self.access.disable()
            return self.snapshot()
        if operation == 'ai_chat_monitor_review':
            return self.diagnostic.monitor.pending()
        if operation == 'ai_chat_monitor_decide':
            action_id, fingerprint, approved = args
            action = self.diagnostic.monitor.pending()
            if not action or (action['id'], action['fingerprint']) != (action_id, fingerprint):
                raise ValueError('待确认监控操作已变化，请重新查看')
            self.diagnostic.monitor.actions.decide(action['session_id'], action_id, fingerprint, approved)
            return self.snapshot(decision_notice=('已批准监控操作 ' if approved else '已拒绝监控操作 ') + action_id[:8],
                                 decision_state='completed' if approved else 'stopped')
        if operation in REPORT_OPERATIONS:
            return self.reports.execute(operation, args)
        if operation in REPORT_HANDOFF_OPERATIONS:
            profile = self._profile()
            try:
                show_method = operation == 'ai_report_handoff' and len(args) == 3
                if show_method and args[2] != '查看排查方法':
                    raise ValueError('未知的事件操作')
                result = self.handoff.prepare(*args[:2], profile) if operation == 'ai_report_handoff' else self.handoff.finish(*args, profile)
            except Exception:
                self.conversation.emit('报告接手未完成，请查看报告窗口的状态')
                raise
            if not isinstance(result, str):
                return result
            self._select(result)
            if show_method:
                self._send(result, '查看排查方法')
            return self.snapshot()
        if operation in CASE_OPERATIONS:
            return self.cases.execute(operation, args)
        if operation == 'ai_chat_permissions':
            identifier, = args
            self._selected_session(identifier)
            status = self.conversation.permissions.status(identifier)
            self.diagnostic.emit('[Ai助手] 已读取当前会话权限')
            details = requested_id, PERMISSION_LABELS[status['preferred_mode']], status['label'], status['enabled']
            if self.conversation.collection_status(identifier).get('passive_serial'):
                return (*details, True)
            return details
        if operation in ('ai_chat_review', 'ai_chat_decide'):
            identifier = args[0]
            self._selected_session(identifier)
            if operation == 'ai_chat_review':
                self.diagnostic.emit('[Ai助手] 核对当前会话待批准操作')
                operator_review = self.operator_actions.current_review(identifier)
                if operator_review:
                    return requested_id, replace(operator_review, session=requested_id)
                if not self.conversation.collection_status(identifier)['enabled']:
                    return requested_id, None
                action = self.conversation.actions.pending(identifier)
                return requested_id, action
            action_id, fingerprint, approved = args[1:]
            current = self.conversation.actions.pending(identifier)
            if not current or current['id'] != action_id or current['fingerprint'] != fingerprint:
                raise ValueError('待批准操作已失效，请重新核对')
            self.conversation.actions.decide(current['session_id'], action_id, fingerprint, approved)
            return self.snapshot(decision_notice=('已批准会话操作 ' if approved else '已拒绝会话操作 ') + action_id[:8],
                                 decision_state='completed' if approved else 'stopped')
        if operation == 'ai_chat_delete_many':
            return self._delete(args[0])
        if operation == 'ai_chat_manage_rename':
            identifier, title = args
            self._managed_session(identifier)
            self._rename(identifier, title)
        if operation in ('ai_chat_open', 'ai_chat_new', 'ai_chat_new_pc', 'ai_chat_import'):
            engine = args[0] if args and operation in ('ai_chat_new', 'ai_chat_new_pc') else 'native'
            profile = self._engine_profile(engine)
            if (profile != self.diagnostic.profile and not self.diagnostic.trigger.enabled
                    and not self.diagnostic.monitor_jobs and not self.diagnostic.monitor.running
                    and not self.diagnostic.monitor.executors):
                if not self.access.targets:
                    self.diagnostic.configure(profile, ())
        if operation == 'ai_chat_open':
            self.cursor = None
        elif operation == 'ai_chat_select':
            root = self._managed_session(args[0])
            execution = self._managed_session(root['thread_execution']) if root.get('thread_execution') else root
            if not same_thread(execution, root):
                raise ValueError('任务与所选会话不匹配')
            self._select(execution['id'])
        elif operation == 'ai_chat_new':
            self._select(self.conversation.create_blank_session(profile))
        elif operation == 'ai_chat_new_pc':
            self._select(self.conversation.create_session(None, profile, scope='pc', diagnosis_only=True))
        elif operation == 'ai_chat_send':
            identifier, question, *admitted = args
            args = (identifier, question)
            if identifier and not self._is_running():
                session = self._selected_session(identifier)
                if self.conversation.local_mode(session):
                    engine = 'zcode' if (session.get('profile') or {}).get('protocol') == 'zcode' else 'native'
                    profile = admitted[0] if admitted else self._engine_profile(engine)
                    self.use_turn_profile(identifier, profile)
            global_access = getattr(self.conversation, 'global_access', None)
            global_business = (args[1].strip().split(maxsplit=1)[:1] == ['/执行业务'] and global_access
                               and global_access.permission(self._selected_session(args[0])))
            words = question.split(maxsplit=2)
            if (not global_business and words[:2] == ['/执行业务', 'device.version'] and identifier
                    and (self.store.chat(identifier).get('profile') or {}).get('protocol') != 'zcode'):
                params = json.loads(words[2]) if len(words) == 3 else {}
                from src.models.capabilities import validate_schema
                spec = self.conversation.execution.instance_registry().get('device.version')
                validate_schema(params, dict(spec.input_schema, required=[]))
                numbers = tuple(params.get('channel_ids', ()))
                question = ('查询' + dut_labels(numbers) + '的软件版本') if numbers else '查询软件版本'
                args = identifier, question
            if is_operator_command(args[1]) and not global_business:
                review = self.operator_actions.handle(*args)
                if not review:
                    self.cursor = None
                return replace(review, session=requested_id) if review else self.snapshot()
            try:
                review = self._send(*args, authorization_review=True)
            except ValueError as error:
                session = self.store.chat(args[0]) if args[0] and args[0] == self.selected else None
                if not session or not session.get('profile'):
                    raise
                model = _engine_model(ProviderProfile(**session['profile']), self.diagnostic.redactor)
                detail = model + ' · 发送未完成：' + self.diagnostic.redactor.text(str(error))
                error.args = (detail,)
                raise
            if review is not None:
                return review
            self.cursor = None
        elif operation == 'ai_chat_operator_confirm':
            self.operator_actions.finish(*args)
        elif operation == 'ai_chat_stop':
            identifier = args[0]
            if len(args) == 3:
                if identifier == self.selected == args[1] and self.conversation.local_mode(self._selected_session(identifier)):
                    self.conversation.stop(identifier, reply_id=args[2])
                return self.snapshot()
            if len(args) > 1 and args[1] != identifier:
                raise ValueError('原任务已结束或会话已切换，本次停止已跳过')
            if not self.conversation.local_mode(self._selected_session(identifier)):
                raise ValueError('此历史会话当前仅可查看')
            if self._intent is not None and self._intent.origin == identifier:
                self._intent.stop.set()
                self.diagnostic.emit('已取消本机目标识别，等待识别请求收尾')
            self.conversation.stop(identifier)
        elif operation == 'ai_chat_rename' and self.selected and args[0] == thread_id(self.store.chat(self.selected)):
            self._rename(*args)
        elif operation == 'ai_chat_delete' and self.selected and args[0] == thread_id(self.store.chat(self.selected)):
            return self._delete((args[0],))
        elif operation in ('ai_chat_import', 'ai_chat_rename', 'ai_chat_delete', 'ai_chat_evidence', 'ai_chat_page', 'ai_chat_progress'):
            identifier = args[0]
            session = self._selected_session(identifier)
            if operation == 'ai_chat_progress':
                self.diagnostic.emit('[Ai助手] 已读取当前会话的留存排查进展')
                return requested_id, diagnostic_progress_text(session)
            if operation == 'ai_chat_evidence':
                return tuple((row['source'], row['timing'], row['text']) for row in self.store.chat_evidence(identifier))
            if operation == 'ai_chat_page':
                cursor = args[1]
                if cursor is not None and (type(cursor) is not int or not 0 < cursor < 2**63):
                    raise ValueError('历史消息页不可用')
                self.cursor = cursor
            elif operation == 'ai_chat_import':
                if not self.conversation.local_mode(session):
                    raise ValueError('此历史会话当前仅可查看')
                self.conversation.import_text(identifier, args[1])
                self.cursor = None
            elif operation == 'ai_chat_rename':
                self._rename(identifier, args[1])
            else:
                return self._delete((identifier,))
        return self.snapshot()

    def _poll(self):
        review = getattr(self, '_business_review', None)
        if review:
            self._business_review = None
            return review
        changed = False
        if time.monotonic() >= getattr(self, '_next_job_poll', 0.):
            self._next_job_poll = time.monotonic() + 2
            for sid in tuple(getattr(self, '_pending_job_sessions', ())):
                session = self.store.chat(sid)
                if session.get('native_dispatch') and not session.get('native_terminal'):
                    changed |= self._local_business_adapter().publish_terminal(sid)
                if session.get('qt_operator_jobs'):
                    changed |= self.operator_actions.publish_jobs(sid, session)
        while True:
            try:
                self.conversation.updates.get_nowait()
            except queue.Empty:
                break
            changed = True
        running = self._is_running()
        if changed:
            return self.snapshot()
        status = self.diagnostic.monitor_status()
        review = self.operator_actions.current_review(self.selected)
        if self._last_view is not None and (getattr(review, 'token', None) != getattr(self._last_view.operator_review, 'token', None) or
                running != self._last_view.running or status != self._last_view.monitor_status or
                (status.waiting_approval and self.diagnostic.monitor.pending() != self._last_view.monitor_approval)):
            return self.snapshot()
        return None

    def _is_running(self):
        if self._intent is not None and self._intent.origin == self.selected:
            return True
        with self.conversation.lock:
            return self.selected in self.conversation.running or self.selected in self.conversation.executors

    def _context_view(self, session=None, running=False, *, members=None, local_step=''):
        """Session-level receipt, independent of the currently viewed message page."""
        if not isinstance(session, dict) or session.get('id') != self.selected:
            return ChatContextUsageView()
        saved = _latest_thread_usage(members if members is not None else (session,))
        with self.conversation.lock:
            if self._intent is not None and self._intent.origin == self.selected:
                if self._intent.stop.is_set():
                    return ChatContextUsageView('正在停止目标识别 · 用量未核实')
                route = self.conversation.route_display.get(self._intent.stop)
                if route:
                    return _usage_view(route, '目标识别请求模型：' + route['model'] + ' · 服务端实际型号：未确认')
                return ChatContextUsageView('正在识别目标', detail='本条尚无模型请求记录')
            receipt = self.conversation.reply_display.get(self.selected)
            active = self.conversation.running.get(self.selected)
            if active is not None:
                if active.is_set():
                    return ChatContextUsageView('正在停止 · 用量未核实')
                if receipt and active is receipt[0] and len(receipt) == 3:
                    return _usage_view(receipt[2], '当前答复请求记录\n' + receipt[1])
                current = session.get('context_usage') or {}
                if current.get('state') == 'requesting' and current.get('request_kind') in (
                        'risk_review', 'version_summary', 'batch_plan', 'batch_summary'):
                    return _usage_view(current, '当前模型请求的预计输入')
                if session.get('native_dispatch') and session.get('qt_business_arguments') is not None:
                    local_step = '正在处理已确认参数的本地业务'
            if (active is not None or running) and not local_step:
                return ChatContextUsageView('等待模型用量', detail='本轮暂无可核对的模型请求与用量')
            if receipt and receipt[0] is None:
                if '未调用模型' in receipt[1]:
                    local_step = receipt[1]
                elif not saved:
                    return ChatContextUsageView('本条无答复用量', detail=receipt[1])
        detail = _saved_context_text(saved)
        # The in-memory receipt may supply the actual request model, but only
        # when it corresponds to the persisted latest request.
        if receipt and len(receipt) == 3 and receipt[2] == saved:
            detail = '此会话上次答复请求记录（非当前请求）\n' + receipt[1] + '\n' + detail
        view = _usage_view(saved, detail, historical=True)
        return view.for_local_step(local_step) if local_step else view

    @staticmethod
    def _message_view(message, mode, receipt=None):
        text = message['text']
        if message['role'] == 'user' and message.get('diagnostic_supplement') is True:
            state, supplement_id, request_id = receipt or (None, None, None)
            label = {'confirmed': '已带入下一次请求', 'cancelled': '已取消，未派发',
                     'not_dispatched': '未派发', 'unconfirmed': '派发未核实'}.get(state, '已接收')
            if state == 'confirmed' and not (supplement_id and request_id):
                label = '派发未核实'
            identity = f'补充编号 {supplement_id}\n' if supplement_id else ''
            if state == 'confirmed' and supplement_id and request_id:
                identity += f'请求编号 {request_id}\n'
            text = f'诊断补充（{label}）\n' + identity + text
        if (message['role'] == 'system' and message.get('kind') == 'progress'
                and text == '已采用你的补充，调整后续诊断方向。'):
            text = '本次检查点已留存补充记录。'
        if (mode in ('report', 'archived', 'channel', 'global') and message['role'] == 'system' and text.startswith('会话已创建；')
                and text.endswith('发送问题后按需采集。')):
            text = '会话已创建。'
        return ChatMessageView(message['role'], text, message.get('created', ''), message.get('kind', 'text'),
                               message.get('reply_id', ''), message.get('stream_state', ''))

    @staticmethod
    def _ordinary_activity(session, draft, stopping, routing, running, messages, aborted):
        identifier = session['id']
        if draft and draft.get('reply_id'):
            state = 'cancelling' if stopping else 'running'
            detail = ('已请求停止，等待本轮收尾' if stopping else
                      '已收到流式正文' if draft['text'] else '已进入回复生成流程，等待正文')
            return ChatActivityView(identifier, 'model_reply', draft['reply_id'], state, detail)
        if routing:
            if stopping:
                return ChatActivityView(identifier, 'conversation', '', 'cancelling', '已请求停止目标识别')
            return ChatActivityView(identifier, 'conversation', '', 'running', '正在识别目标，答复请求编号尚未分配')
        latest = next((m for m in reversed(messages) if m.role != 'system'), None)
        if latest and latest.role == 'assistant' and latest.reply_id and latest.stream_state in ('completed', 'cancelled', 'failed'):
            detail = '完整正文已保存' if latest.stream_state == 'completed' else '已保留未完成正文'
            return ChatActivityView(identifier, 'model_reply', latest.reply_id, latest.stream_state, detail)
        if latest and latest.role == 'user' and aborted is not None:
            return aborted
        if running:
            state = 'cancelling' if stopping else 'accepted'
            detail = '已请求停止，等待本轮收尾' if stopping else '等待答复请求编号或会话结果'
            return ChatActivityView(identifier, 'conversation', '', state, detail)
        return None

    def _reply_end_activity(self, sid, end):
        from src.services.qt_native_business import JOB_STATES

        lines, links = [], []
        for item in end.get('devices', ()):
            label, job = item['label'], item.get('job')
            if job:
                state = self.conversation.execution.capabilities.jobs.chat_job_state(sid, job)
                progress = JOB_STATES.get(state, '状态待核实')
                links.append((label, job))
                lines.append(f'{label}已受理（{progress}）。在原会话查看：/任务状态 {job}')
            elif item['state'] == 'not_started':
                lines.append(f'{label}尚未启动。')
            else:
                lines.append(f'{label}状态待核实，请先查看任务记录。')
                links.append((label, ''))
        return replace(ChatActivityView.from_reply_end(sid, end, lines), task_links=tuple(links))

    def snapshot(self, *, deleted=None, decision_notice='', decision_state='info'):
        self._snapshot_generation = getattr(self, '_snapshot_generation', 0) + 1
        generation = self._snapshot_generation
        records = self.store.chats()
        executions = [row for row in records if not row.get('batch_parent')]
        sessions = [row for row in executions if not row.get('thread_root')]
        selected = next((row for row in executions if row['id'] == self.selected), None)
        self._pending_job_sessions = {row['id'] for row in executions if row.get('qt_operator_jobs') or
                                      (row.get('native_dispatch') and not row.get('native_terminal') and
                                       self.conversation.local_mode(row) == 'business')}
        rows = self.titles.chat_entries(sessions)
        by_id = {row['id']: row for row in executions}
        latest = {r['id']: by_id.get(r.get('thread_execution'), r) for r in sessions}
        entries = {root['id']: business_list_entry(root, latest[root['id']]) for root in sessions}
        with self.conversation.lock:
            busy = set(self.conversation.running) | set(self.conversation.executors)
        if self._intent is not None:
            busy.add(self._intent.origin)
            if self._intent.origin in by_id:
                root_id = thread_id(by_id[self._intent.origin])
                entries[root_id] = ('', '识别中')
        busy.update(row['batch_parent'] for row in records if row.get('batch_parent') and row['id'] in busy)
        busy.update(thread_id(row) for row in executions if row['id'] in busy)
        roots = {row['id']: row for row in sessions}
        operator_review = self.operator_actions.current_review(self.selected) if selected else None
        if operator_review:
            entries[thread_id(selected)] = ('', '等待操作确认')
        authorization = getattr(self, '_authorization', None)
        if authorization and authorization.session in by_id:
            tool, channels = authorization.business
            entries[thread_id(by_id[authorization.session])] = (job_label(OPERATION_LABELS[tool], channels, ''), '等待通道授权')
        engines = {s['id']: 'zcode' if (s.get('profile') or {}).get('protocol') == 'zcode' else 'native' for s in sessions}
        monitor_status = self.diagnostic.monitor_status()
        monitor_approval = self.diagnostic.monitor.pending() if monitor_status.waiting_approval else None
        view_rows = tuple(ChatSessionView(row['id'], row['title'], target_label(latest[row['id']])
                          if session_scope(latest[row['id']]) == 'pc' else
                          ((dut_labels(selected_channels(roots[row['id']])) or '普通问答')
                           if 'dut_selection' in roots[row['id']] else row['target_label']),
                          _display_model(row['model'], self.diagnostic.redactor) if row['model'] else '未配置',
                          '等待你回复' if roots[row['id']].get('business_draft') else latest[row['id']].get('status', row['status']),
                          row.get('origin', ''), row['created'], row['id'] in busy,
                          engines[row['id']], *entries[row['id']]) for row in rows)
        if selected is None:
            local = tuple(m for sid, _, pair in self._identity_messages if not sid for m in pair)
            self._last_view = ChatWorkspaceView(view_rows, '', local, deleted=deleted, monitor_status=monitor_status,
                                                monitor_approval=monitor_approval, snapshot_generation=generation,
                                                decision_notice=decision_notice, decision_state=decision_state, project_permission=self.access.permission_mode,
                                                permission_revision=self.access.permission_revision)
            return self._last_view
        root_id = thread_id(selected)
        members = {row['id']: row for row in executions if same_thread(row, selected)}
        member_query = "SELECT id FROM chat_sessions WHERE id=? OR json_extract(payload,'$.thread_root')=?"
        # Read the draft and persisted messages on the same side of reply finalization.
        with self.conversation.lock, self.store.lock:
            draft = self.conversation.draft_message(self.selected) if self.cursor is None else None
            stop = self.conversation.running.get(self.selected)
            stopping = stop is not None and stop.is_set()
            aborted = self.conversation.aborted_reply_display.get(self.selected)
            running = self._is_running()
            messages = self.store.db.execute('SELECT m.id,m.payload,r.state,r.supplement_id,r.request_id,m.session_id FROM chat_messages m '
                'LEFT JOIN chat_supplement_receipts r ON r.message_id=m.id AND r.session_id=m.session_id '
                f'WHERE m.session_id IN ({member_query}) AND m.id<? ORDER BY m.id DESC LIMIT ?',
                (root_id, root_id, self.cursor or 2**63-1, CHAT_PAGE + 1)).fetchall()
            # The usage card follows the latest step even while reading an older page.
            last_turn = None
            if self.cursor is not None:
                last_turn = self.store.db.execute(
                    f"SELECT session_id, json_extract(payload,'$.kind'), json_extract(payload,'$.text') "
                    f"FROM chat_messages WHERE session_id IN ({member_query}) AND "
                    "json_extract(payload,'$.role') IN ('user','assistant') ORDER BY id DESC LIMIT 1",
                    (root_id, root_id)).fetchone()
            status = self.store.db.execute(
                f"""SELECT payload, session_id FROM chat_messages WHERE session_id IN ({member_query}) AND
                   CASE WHEN json_valid(payload) THEN (json_extract(payload,'$.role')='system'
                        OR json_extract(payload,'$.kind')='business_feedback' OR json_extract(payload,'$.kind') GLOB 'native_job:*'
                        OR json_extract(payload,'$.kind') IN (
                            SELECT 'operator_job:' || json_extract(s.payload,'$.last_product_job.job') FROM chat_sessions s
                            WHERE s.id=chat_messages.session_id AND json_extract(s.payload,'$.last_product_job.capability')='device.version'))
                   AND NOT (coalesce(json_extract(payload,'$.kind'),'')='context'
                            AND json_extract(payload,'$.text') LIKE '上下文容量：%') ELSE 0 END
                   ORDER BY id DESC LIMIT 1""", (root_id, root_id)).fetchone()
        mode = self.conversation.local_mode(selected)
        global_access = getattr(self.conversation, 'global_access', None)
        message_mode = 'global' if global_access and global_access.permission(selected) else mode
        passive = mode == 'channel' and self.conversation.collection_status(self.selected).get('passive_serial', False)
        local = {}
        for sid, anchor, pair in self._identity_messages:
            if sid in members:
                local.setdefault(anchor, []).extend(pair)
        items = list(local.get(0, ())) if len(messages) <= CHAT_PAGE else []
        latest_message = None
        page_messages = [(row_id, json.loads(payload), state, supplement_id, request_id, owner_id)
                         for row_id, payload, state, supplement_id, request_id, owner_id in reversed(messages[:CHAT_PAGE])]
        status_message = json.loads(status[0]) if status else None
        display_messages = [(row[-1], row[1]) for row in page_messages]
        if status_message:
            display_messages.append((status[1], status_message))
        present_version_history(self.store.directory, display_messages, self.diagnostic.redactor)
        for row_id, message, state, supplement_id, request_id, owner_id in page_messages:
            item = self._message_view(message, message_mode, (state, supplement_id, request_id))
            if self.cursor is None and item.role in ('user', 'assistant'):
                last_turn = (owner_id, item.kind, item.text)
            if len(members) > 1 and item.kind != 'target_selection' and members[owner_id].get('scope') in ('device', 'batch'):
                item = replace(item, text='【' + target_label(members[owner_id]) + '】' + item.text)
            items.append(item)
            if item.role != 'system':
                latest_message = (row_id, item.role)
            items.extend(local.get(row_id, ()))
        page = tuple(items)
        latest_status = self._message_view(status_message, message_mode) if status_message else None
        if latest_status and (latest_status.kind == 'business_feedback' or latest_status.kind.startswith(('native_job:', 'operator_job:'))):
            latest_status = replace(latest_status, role='system', text=latest_status.text.splitlines()[0])
        if self.cursor is None and self.selected in self._route_errors:
            text, reason = self._route_errors[self.selected]
            detail = '目标识别失败：' + reason
            if reason == '当前会话与识别目标不一致或目标已变化，请明确切换目标':
                # This is only the selected conversation's existing display
                # label, not a newly validated or inferred device identity.
                row = next((row for row in view_rows if row.identifier == root_id), None)
                if row is not None and row.target:
                    detail = f'目标识别失败（当前所选会话：{row.target}）：{reason}'
                detail += '\n本条未通过目标核对，未自动切换会话。'
            latest_status = ChatMessageView('system', detail, '', 'error')
            page += (ChatMessageView('user', self.diagnostic.redactor.text(text), '', 'text'), latest_status)
        if self._intent is not None and self._intent.origin == self.selected and self.cursor is None:
            page += (ChatMessageView('user', self.diagnostic.redactor.text(self._intent.text), '', 'text'),)
        if mode == 'general' and self.cursor is None:
            if stopping:
                latest_status = ChatMessageView('system', '已请求停止，等待本轮收尾', '', 'progress')
            elif draft:
                progress = '已收到本轮模型正文' if draft['text'] else '已进入模型调用，等待回复正文'
                latest_status = ChatMessageView('system', progress, '', 'progress')
        next_page = messages[CHAT_PAGE - 1][0] if len(messages) > CHAT_PAGE else None
        activity = None
        if mode == 'general' and self.cursor is None and self.selected not in self._route_errors:
            if aborted is None and not running:
                aborted = _saved_empty_cancel_activity(selected, latest_message)
            routing = self._intent is not None and self._intent.origin == self.selected
            activity = self._ordinary_activity(selected, draft, stopping or (routing and self._intent.stop.is_set()),
                                               routing, running, page, aborted)
        if self.cursor is None and not running and not draft and self._intent is None and self.selected not in self._route_errors:
            for _, message, _, _, _, owner in reversed(page_messages):
                if message.get('reply_end') and owner == self.selected:
                    activity = self._reply_end_activity(owner, message['reply_end'])
                    break
                # Older builds recorded the read timeout as a system error without a request id.
                if (owner == self.selected and message.get('kind') == 'error' and message['role'] == 'system'
                        and re.match(r'^原生 Agent · [^\n]+? · 回复失败，可继续：读取超时（ReadTimeout）', message['text'])):
                    activity = ChatActivityView(owner, 'model_reply', '', 'failed',
                        '历史记录仅留存读取超时错误，可查看执行日志核对业务状态。', '模型回复超时', message['text'])
                    break
                if message['role'] == 'user' and not message.get('diagnostic_supplement'):
                    break
                if message['role'] == 'assistant' and message.get('stream_state') == 'completed':
                    break
        route = self._intent
        current_stop = route.stop if route and route.origin == self.selected else stop
        with self.conversation.lock:
            stage = self.conversation.cli_stages.get(current_stop) if current_stop is not None else ''
        if stage and self.cursor is None and not current_stop.is_set():
            activity = ChatActivityView(self.selected, 'conversation', '', 'running', 'ZCode CLI · ' + stage)
        session_approval = None
        if self.selected in busy:
            session_approval = next(iter(self.conversation.batch.actions(self.selected, ('waiting_approval',))), None)
            if session_approval and not self.conversation.collection_status(self.selected)['enabled']:
                session_approval = None
        if operator_review and self.selected != root_id:
            operator_review = replace(operator_review, session=root_id)
        if activity and activity.session_id != root_id:
            activity = replace(activity, session_id=root_id)
        local_step = ''
        if last_turn:
            owner, kind, body = last_turn
            notice = members.get(owner, {}).get('qt_business_notice')
            if ((kind or '').startswith('native_job:') or kind in ('local_business_result', 'target_selection')
                    or (kind == 'business_feedback' and notice and notice in body)):
                local_step = '本步为本地处理，未调用模型'
        usage_members = (r for r in records if r['id'] in members or r.get('batch_parent') in members)
        usage = self._context_view(selected, running, members=usage_members, local_step=local_step)
        inputs = getattr(self.conversation, 'business_inputs', None)
        input_request = inputs.pending(root_id) if inputs else None
        links = [(label, job) for job, label in (selected.get('qt_operator_jobs') or {}).items()]
        if links and global_access and not running and self.cursor is None and not input_request:
            from src.services.qt_version_tasks import activity as version_activity
            activity = version_activity(global_access, selected, root_id) or activity
        previous_job = (selected.get('last_product_job') or {}).get('job')
        if previous_job and not links and not selected.get('native_job_id') and not running:
            links.append(('最近业务任务', previous_job))
        if selected.get('native_job_id'):
            links.append((selected.get('qt_job_label') or '业务任务', selected['native_job_id']))
        self._last_view = ChatWorkspaceView(view_rows, root_id, page, draft['text'] if draft else '',
            usage.detail, running, bool(mode), next_page, history_analysis=mode in ('report', 'archived') or (mode == 'channel' and not passive and not self.conversation.collection_status(self.selected)['enabled']),
            deleted=deleted, latest_status=latest_status, pc_diagnosis=(mode == 'pc'), passive_serial=passive,
            global_read_scope=global_access.read_scope(self.selected) if global_access else '',
            business_input_token=input_request.token if input_request else '',
            business_password_pending=bool(input_request and input_request.wants_password),
            task_links=tuple(links) if self.cursor is None else (),
            project_question=self.pending_project_question(selected),
            routing=self._intent is not None, retry_input=self._route_errors.get(self.selected, ('', ''))[0],
            monitor_status=monitor_status, monitor_approval=monitor_approval, session_approval=session_approval,
            decision_notice=decision_notice, decision_state=decision_state,
            project_permission=self.access.permission_mode, permission_revision=self.access.permission_revision,
            operator_review=operator_review,
            ordinary_chat=mode == 'general', snapshot_generation=generation,
            activity=activity, source_run=selected.get('run_id') or '', source_report=selected.get('source_report_id') or '',
            report_supplement=self._report_supplement(selected) if running else None,
            target_choices=tuple(t.channel for t in self.handoff.configured_targets())
                           if mode in ('general', 'business', 'channel', 'batch', 'pc_regular') else (),
            selected_targets=selected_channels(roots[root_id]), execution_id=self.selected,
            receipts=ChatToolReceipt.from_session(selected),
            incident_channels=saved_channels(selected),
            incident_peer_channels=self.incident_peer_channels(selected, verify=False) if mode == 'general' else (),
            operator_commands=mode in ('general', 'pc', 'pc_regular', 'channel', 'business'),
            page_cursor=self.cursor, context_usage=usage)
        return self._last_view

    def begin_close(self):
        if not self.closing:
            self.closing = True
            self._discard_chat_authorization()
            if self._intent is not None:
                self._intent.stop.set()
            self._intent_worker.shutdown(wait=False)
            self.diagnostic.begin_close()
        if self._intent is not None and not self._intent.future.done():
            return False
        self._intent_worker.shutdown(wait=True)
        self._intent = None
        return self.diagnostic.idle and not any(thread.is_alive() for thread in (
            self.diagnostic.worker_thread, self.diagnostic.event_thread, self.conversation.worker))
