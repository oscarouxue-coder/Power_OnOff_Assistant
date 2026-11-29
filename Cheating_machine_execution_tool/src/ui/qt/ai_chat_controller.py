"""Route Qt conversation input and the existing workspace refresh to one project."""
import time
import threading
from dataclasses import dataclass

from src.models.qt_ai_chat import CHAT_MANAGEMENT, ChatActivityView, ChatAuthorizationReview
from src.models.workbench_presentation import LogView
from src.services.qt_channel_evidence import (ChatEvidenceResult, EvidenceTarget, disconnect_question_channel,
                                               historical_evidence_channels)
from src.services.qt_chat_operations import ChatOperationReview, is_operator_command
from src.services.qt_incident_review import IncidentReviewResult, RESUME, clarified_channels, incident_goal, incident_range, observation_reference
from src.models.qt_ai_reports import REPORT_HANDOFF_OPERATIONS, ReportHandoffPreview
from src.ui.qt.ai_case_dialog import AiCaseDialog
from src.ui.qt.ai_chat_dialog import AiChatDialog
from src.ui.qt.ai_report_dialog import AiReportDialog


@dataclass(frozen=True)
class _ChatEvidenceRequest:
    identifier: int
    dialog: AiChatDialog
    session: str
    question: str
    target: EvidenceTarget
    stop: threading.Event
    review_targets: tuple = ()
    submitted: str = ''
    historical: bool = False


@dataclass(frozen=True)
class _PendingHistoryQuestion:
    project_id: str
    run_id: str
    question: str
    asked_at: float
    historical: bool = False


class AiChatController:
    def __init__(self, workspace):
        self.workspace = workspace
        self.windows = {}
        self.report_windows = {}
        self.case_windows = {}
        self.requests = {}
        self.submitted_inputs = {}
        self.polling = set()
        self.next_poll = 0.0
        self.chat_evidence = None
        self.pending_channels = {}
        workspace.window.project_context_updated.connect(self._check_chat_evidence)

    def evidence_target(self, *, channel, project_id=None):
        window = self.workspace.window
        detail = window.detail
        project = self.workspace._current()
        panel = detail.test_type_panel
        if (self.workspace.closing or not self.workspace.ready or project is None
                or window.pages.currentWidget() is not detail or detail.project is None
                or (project_id is not None and project.project_id != project_id)
                or project.project_id != window.selected_project or project.project_id != detail.project.project_id
                or project.project_id != panel._project or project.project_id != window.logs.scope_id
                or project.run_id != window.logs.run_id or project.run_id != detail.run_id.text()
                or detail.project.run_id != project.run_id or detail.name.text() != project.name):
            raise ValueError('上下文不一致，请重新打开目标项目详情。')
        data = panel._data
        fields = ('job_id', 'evidence_run_id', 'revision')
        binding = tuple(data.get(key) for key in fields)
        if (project.project_type != 'service_aging' or not all(binding) or project.run_id not in binding[:2]
                or any(tuple((p.test_overview or {}).get(k) for k in fields) != binding
                       for p in (project, detail.project))):
            raise ValueError('缺少一致的持续老化批次和任务，请核对当前详情。')
        mapping = data.get('evidence_channels') or ()
        rows = data.get('rows', ())
        matches = [(dut, ch) for dut, ch in mapping if ch == channel]
        if (len(matches) != 1
                or any(p.test_overview.get('evidence_channels') != mapping for p in (project, detail.project))):
            raise ValueError('当前批次缺少目标的唯一通道映射，请核对运行快照。')
        dut, number = matches[0]
        if (not dut or type(number) is not int or not 1 <= number <= 16
                or sum(ch == number for _, ch in mapping) != 1
                or sum(key == dut for key, _ in mapping) != 1
                or not any(row['dut_id'] == dut for row in rows)):
            raise ValueError('当前批次缺少目标的唯一通道映射，请核对运行快照。')
        return EvidenceTarget(project.project_id, *binding, dut, number)

    def open(self):
        project = self.workspace._current()
        if project is None or not self.workspace.ready or self.workspace.closing:
            return
        self._show_chat(project)

    def _show_chat(self, project, view=None):
        identifier = project.project_id
        dialog = self.windows.get(identifier)
        created = dialog is None
        if created:
            dialog = AiChatDialog(project, self.workspace.window)
            self.windows[identifier] = dialog
            dialog.action_requested.connect(lambda operation, args: self.submit(dialog, operation, args))
            dialog.model_settings_requested.connect(lambda: self.workspace.model_settings.open_for(project))
            dialog.reports_requested.connect(lambda: self.open_reports(project))
            dialog.cases_requested.connect(lambda: self.open_cases(project))
            dialog.finished.connect(lambda _: self._chat_closed(dialog))
            if view is None and not self.submit(dialog, 'ai_chat_open', ()):
                dialog.close()
                return
        if view is not None:
            dialog.show_view(view)
            if created:
                dialog.set_busy(False)
        dialog.showNormal()
        dialog.raise_()

    def open_reports(self, project):
        identifier = project.project_id
        dialog = self.report_windows.get(identifier)
        if dialog is None:
            dialog = AiReportDialog(project, self.workspace.window)
            self.report_windows[identifier] = dialog
            dialog.action_requested.connect(lambda operation, args: self.submit(dialog, operation, args))
            dialog.case_requested.connect(lambda report_id: self.open_cases(project, report_id))
            dialog.finished.connect(lambda _: self.report_windows.pop(identifier, None))
            if not self.submit(dialog, 'ai_report_open', ('',)):
                dialog.close()
                return
        dialog.showNormal()
        dialog.raise_()

    def open_cases(self, project, report_id=''):
        identifier = project.project_id
        dialog = self.case_windows.get(identifier)
        created = dialog is None
        if created:
            dialog = AiCaseDialog(project, self.workspace.window)
            self.case_windows[identifier] = dialog
            dialog.action_requested.connect(lambda operation, args: self.submit(dialog, operation, args))
            dialog.finished.connect(lambda _: self.case_windows.pop(identifier, None))
        elif report_id and (dialog.busy or not dialog.can_replace()):
            return
        if created or report_id:
            operation, args = ('ai_case_from_report', (report_id,)) if report_id else ('ai_case_open', (None, ''))
            if not self.submit(dialog, operation, args) and created:
                dialog.close()
                return
        dialog.showNormal()
        dialog.raise_()

    def can_close_case(self, identifier):
        dialog = self.case_windows.get(identifier)
        return dialog is None or dialog.can_replace()

    def _is_open(self, dialog):
        identifier = dialog.project_id
        return any(windows.get(identifier) is dialog for windows in (self.windows, self.report_windows, self.case_windows))

    def _chat_closed(self, dialog):
        self.pending_channels = {key: pending for key, pending in self.pending_channels.items()
                                 if key[0] != dialog.project_id}
        self.windows.pop(dialog.project_id, None)
        self._check_chat_evidence()

    def _log_chat_evidence(self, dialog, channel, message, target=None):
        scope = f' DUT{channel:02d}' if 1 <= channel <= 16 else ''
        self.workspace.window.logs.append_batch((LogView(time.strftime('%H:%M:%S'), 'INFO',
            dialog.project_id, dialog.project_name, f'[Ai助手 · 本地证据]{scope} · {message}',
            run_id=target.job_id if target else '', job_id=target.job_id if target else '',
            batch_id=target.run_id if target else '', dut_id=target.dut_id if target else '',
            channel=channel if 1 <= channel <= 16 else None),))

    def _send_chat_evidence(self, dialog, session, question, channel, *, review_channels=(), resume=False,
                            reference=None, asked_at=None, historical=False):
        question = question.strip()
        try:
            target = self.evidence_target(channel=channel, project_id=dialog.project_id)
            targets = ((target,) + tuple(self.evidence_target(channel=n, project_id=dialog.project_id)
                                        for n in review_channels[1:])) if review_channels else ()
        except ValueError as error:
            self._log_chat_evidence(dialog, channel, '跳过查询：' + str(error))
            dialog.show_local_evidence(question, '本地查询 · 未开始\n目标核对失败。' + str(error),
                ChatActivityView(session, 'local_evidence', '', 'not_started', str(error)))
        else:
            if self.chat_evidence is not None:
                self._cancel_chat_evidence(self.chat_evidence, '已开始新的本地排查。')
            stop = threading.Event()
            options = (session, targets, resume) if targets else (('history',) if historical else (True,))
            if reference is not None:
                options += (reference,)
            elif targets and not resume:
                options += (dict(incident_range(question), at=asked_at if asked_at is not None else time.time()),)
            identifier = self.workspace.submit('channel_evidence', target.project_id, target, stop, *options)
            if identifier is None:
                dialog.show_local_evidence(question, '本地查询 · 未受理\n本地证据查询未受理，请重试。',
                    ChatActivityView(session, 'local_evidence', '', 'rejected', '查询未受理'), target)
                self._log_chat_evidence(dialog, channel, '查询未受理', target)
            else:
                self.chat_evidence = _ChatEvidenceRequest(identifier, dialog, session, question, target, stop, targets,
                                                         dialog.composer.toPlainText(), historical)
                dialog.set_local_evidence_pending(True)
                dialog.show_local_evidence(question, f'本地查询 #{identifier} · 已受理\n'
                    f'正在核对 DUT{channel:02d} 的冻结映射及本批次观测…',
                    ChatActivityView(session, 'local_evidence', str(identifier), 'accepted', '等待冻结目标与只读观测回执'), target)
                self._log_chat_evidence(dialog, channel, f'请求 #{identifier} 开始核对批次与通道观测', target)
        dialog.feedback.clear()
        return True

    def _cancel_chat_evidence(self, request, reason):
        self.chat_evidence = None
        request.stop.set()
        dialog, target = request.dialog, request.target
        self._log_chat_evidence(dialog, target.channel, f'请求 #{request.identifier} 已取消：' + reason, target)
        if self._is_open(dialog):
            dialog.set_local_evidence_pending(False)
            if dialog.view is not None and dialog.view.selected == request.session:
                dialog.show_local_evidence(request.question, f'本地查询 #{request.identifier} · 已取消\n' + reason,
                    ChatActivityView(request.session, 'local_evidence', str(request.identifier), 'cancelled', reason), request.target)

    def _check_chat_evidence(self):
        request = self.chat_evidence
        if request is None:
            return
        dialog, target = request.dialog, request.target
        opened = self._is_open(dialog)
        if opened and dialog.view is not None and dialog.view.selected == request.session:
            try:
                if all(self.evidence_target(channel=t.channel, project_id=t.project_id) == t
                       for t in (request.review_targets or (target,))):
                    return
            except ValueError:
                pass
        self._cancel_chat_evidence(request, '上下文已变化，结果作废。请在当前项目与批次重新提问。')

    def submit(self, dialog, operation, args):
        if self.workspace.closing or not self._is_open(dialog):
            return False
        if operation == 'ai_chat_cancel_local_evidence':
            request = self.chat_evidence
            if request is not None and request.dialog is dialog and args == (request.session,):
                self._cancel_chat_evidence(request, '已请求停止本地查询，结果作废。')
                return True
            return False
        if (operation == 'ai_chat_send' and not is_operator_command(args[1]) and dialog.view is not None
                and dialog.view.ordinary_chat and not dialog.view.running):
            session, question = args
            if session == dialog.view.selected:
                asked_at = time.time()
                resume = question.strip() == RESUME
                reference = observation_reference(question)
                key = (dialog.project_id, session)
                pending = self.pending_channels.pop(key, None)
                try:
                    raw = historical_evidence_channels(question) if not (resume or reference) else None
                    historical = raw is not None
                    channels = (raw if historical else
                                dialog.view.incident_channels if resume or reference else incident_goal(question, dialog.project_name))
                    if (resume or reference) and not channels:
                        raise ValueError('当前会话没有可继续的掉线排查。')
                    if pending and channels is None:
                        try:
                            channels = clarified_channels(question)
                        except ValueError:
                            self.pending_channels[key] = pending
                            raise
                        if channels:
                            historical = pending.historical
                            if historical and len(channels) != 1:
                                self.pending_channels[key] = pending
                                raise ValueError('原始证据查询一次仅核对一个 DUT，请回复单个编号。')
                            current = self.workspace._current()
                            if not current or (current.project_id, current.run_id) != (pending.project_id, pending.run_id):
                                raise ValueError('澄清期间项目或运行批次已变化，请重新发起排查。')
                            asked_at = pending.asked_at
                            question = pending.question + '\n指定通道：' + question.strip()
                    if channels == ():
                        current = self.workspace._current()
                        if current and current.project_id == dialog.project_id:
                            self.pending_channels[key] = _PendingHistoryQuestion(current.project_id, current.run_id, question, asked_at, historical)
                        raise ValueError('要查看哪个 DUT 的掉线证据？请回复 3 或 DUT03。' if historical else
                                         '要核对哪些通道？请回复 3、DUT03 或 DUT03、DUT04。')
                except ValueError as error:
                    dialog.feedback.setText(str(error))
                    self._log_chat_evidence(dialog, 0, '未开始：' + str(error))
                    return True
                if channels:
                    if historical:
                        return self._send_chat_evidence(dialog, session, question, channels[0], historical=True)
                    return self._send_chat_evidence(dialog, session, question, channels[0],
                        review_channels=channels, resume=resume or bool(reference), reference=reference, asked_at=asked_at)
            channel = disconnect_question_channel(question)
            if channel is not None and session == dialog.view.selected:
                return self._send_chat_evidence(dialog, session, question, channel)
        identifier = self.workspace.submit(operation, dialog.project_id, *args)
        if identifier is None:
            return False
        self.requests[identifier] = dialog
        if operation == 'ai_chat_send':
            self.submitted_inputs[identifier] = args
        elif operation == 'ai_chat_monitor_apply' and getattr(dialog, 'authorization_input', None) and args[0] == dialog.authorization_input[0]:
            self.submitted_inputs[identifier] = dialog.authorization_input[1]
        elif operation == 'ai_chat_operator_confirm':
            self.submitted_inputs[identifier] = (args[0], dialog.review_input)
        if operation == 'ai_chat_commands':
            return True
        if operation == 'ai_chat_poll':
            self.polling.add(dialog.project_id)
        else:
            dialog.set_busy(True)
            dialog.feedback.clear()
            if operation == 'ai_chat_monitor_apply' and identifier in self.submitted_inputs:
                dialog.feedback.setText('正在确认授权并继续原消息')
        return True

    def handle_result(self, result):
        if result.operation == 'channel_evidence':
            self._check_chat_evidence()
            request = self.chat_evidence
            if request is not None and result.identifier == request.identifier:
                if request.stop.is_set():
                    self._cancel_chat_evidence(request, '已收到停止信号，结果作废。')
                    return True
                self.chat_evidence = None
                dialog, target = request.dialog, request.target
                payload = result.payload
                error = result.error
                if request.review_targets:
                    matches = isinstance(payload, IncidentReviewResult) and payload.targets == request.review_targets
                else:
                    matches = (isinstance(payload, ChatEvidenceResult) and payload.target == target
                               and payload.historical == request.historical)
                if result.project_id != target.project_id or (not error and not matches):
                    error = '返回的目标不一致或缺少核对回执，已丢弃结果。'
                dialog.set_local_evidence_pending(False)
                if error:
                    answer = f'本地查询 #{request.identifier} · 未完成\n' + error
                    log = f'请求 #{request.identifier} 查询失败：' + error
                else:
                    dialog.acknowledge_input(request.session, request.submitted)
                    answer = payload.render(request.identifier)
                    log = (f'请求 #{request.identifier} 查询完成：' + payload.outcome if request.review_targets else
                           f'请求 #{request.identifier} 查询完成：目标核对通过，候选 {payload.candidates} 条，' +
                           (f'展示历史观测 {len(payload.cited_ids)} 条；' if request.historical else
                            f'符合时效 {payload.valid} 条，引用 {len(payload.cited_ids)} 条；') + payload.outcome)
                activity = ChatActivityView(request.session, 'local_evidence', str(request.identifier),
                    'failed' if error else 'completed', error or payload.outcome)
                dialog.show_local_evidence(request.question, answer, activity, target)
                self._log_chat_evidence(dialog, target.channel, log, target)
                return True
            return True
        submitted = self.submitted_inputs.pop(result.identifier, None)
        dialog = self.requests.pop(result.identifier, None)
        if dialog is None:
            return False
        polling = result.operation == 'ai_chat_poll'
        if polling:
            self.polling.discard(dialog.project_id)
        if self.workspace.closing or not self._is_open(dialog):
            return True
        if polling:
            if isinstance(result.payload, ChatAuthorizationReview):
                if dialog.view and dialog.view.selected == result.payload.submitted[0]:
                    if not dialog.composer.toPlainText():
                        dialog.composer.setPlainText(result.payload.submitted[1])
                    dialog.show_monitor(result.payload.settings, submitted=result.payload.submitted)
                return True
            if not result.error and result.payload is not None:
                dialog.show_view(result.payload)
            return True
        if result.operation == 'ai_chat_commands':
            if not result.error:
                dialog.show_commands(*result.payload)
            return True
        dialog.set_busy(False)
        if result.error:
            if hasattr(dialog.feedback, 'show_review'):
                self.workspace.blocker_review.inline(dialog, result, dialog.project_id)
            else:
                dialog.feedback.setText(result.error)
            if result.operation in CHAT_MANAGEMENT and dialog.manager is not None:
                dialog.manager.feedback.setText(result.error)
        elif result.operation == 'ai_chat_progress':
            dialog.show_progress(*result.payload)
        elif (result.operation == 'ai_chat_monitor_settings' or
              (result.operation == 'ai_chat_set_permission' and isinstance(result.payload, dict))):
            dialog.show_monitor(result.payload)
        elif result.operation == 'ai_chat_send' and isinstance(result.payload, ChatAuthorizationReview):
            dialog.show_monitor(result.payload.settings, submitted=submitted)
        elif result.operation == 'ai_chat_cancel_authorization':
            dialog.show_view(result.payload)
            dialog.feedback.setText('已取消授权，原消息仍可编辑或重新发送')
        elif result.operation == 'ai_chat_send' and isinstance(result.payload, ChatOperationReview):
            dialog.review_input = submitted[1] if submitted else ''
            dialog.confirm_operator_action(result.payload)
        elif result.operation == 'ai_chat_monitor_review':
            dialog.review_action_result('', result.payload, monitor=True)
        elif result.operation == 'ai_chat_permissions':
            dialog.show_permissions(*result.payload)
        elif result.operation == 'ai_chat_review':
            dialog.review_action_result(*result.payload)
        elif result.operation == 'ai_chat_evidence':
            dialog.show_evidence(result.payload)
        elif result.operation == 'ai_report_select':
            dialog.show_detail(result.payload)
        elif result.operation in REPORT_HANDOFF_OPERATIONS:
            if isinstance(result.payload, ReportHandoffPreview):
                dialog.confirm_handoff(result.payload)
            elif result.payload is None:
                dialog.feedback.setText('已取消关联')
            else:
                project = next((p for p in self.workspace.window.projects if p.project_id == dialog.project_id), None)
                if project is not None:
                    dialog.feedback.setText('已转入排查会话，可继续分析留存材料')
                    self._show_chat(project, result.payload)
        else:
            if submitted:
                dialog.acknowledge_input(*submitted)
                if result.operation in ('ai_chat_send', 'ai_chat_monitor_apply') and not is_operator_command(submitted[1]):
                    dialog.track_reply(submitted, result.payload)
                if dialog.view and dialog.view.selected == submitted[0]:
                    dialog.clear_local_evidence()
            dialog.show_view(result.payload)
        return True

    def poll(self, opened):
        self._check_chat_evidence()
        now = time.monotonic()
        refresh = now >= self.next_poll
        if refresh:
            self.next_poll = now + .3
        for identifier, dialog in tuple(self.windows.items()):
            if self.workspace.closing or identifier not in opened:
                dialog.close()
            elif refresh and dialog.view is not None and not dialog.busy and identifier not in self.polling:
                self.submit(dialog, 'ai_chat_poll', ())
        for identifier, dialog in tuple(self.report_windows.items()):
            if self.workspace.closing or identifier not in opened:
                dialog.close()
        for identifier, dialog in tuple(self.case_windows.items()):
            if identifier not in opened or (self.workspace.closing and self.workspace.adapter.closed.is_set()):
                dialog.close_for_project()
