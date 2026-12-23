"""Route Qt conversation input and the existing workspace refresh to one project."""
import time
import threading
from dataclasses import dataclass
from types import SimpleNamespace
from PySide6.QtCore import QSignalBlocker, Qt

from src.models.qt_ai_chat import (CHAT_MANAGEMENT, ChatActivityView, ChatAuthorizationReview, LegacyChatManagement, ReportSupplement,
                                   WorkspaceChatDeletion, WorkspaceChatRoute)
from src.models.workbench_presentation import LogView
from src.services.ai_chat_targets import selection_command
from src.services.qt_channel_evidence import (ChatEvidenceResult, EvidenceTarget, disconnect_question_channel,
                                               historical_evidence_channels)
from src.services.qt_workspace_chat import answering_project_question, project_match, zcode_workspace_operation
from src.services.qt_chat_operations import ChatOperationReview, is_operator_command, is_workspace_command
from src.services.qt_incident_review import (IncidentReviewResult, RESUME, clarified_channels, comparison_goal,
                                            incident_goal, incident_range, observation_reference)
from src.models.qt_ai_reports import REPORT_HANDOFF_OPERATIONS, ReportHandoffPreview
from src.ui.qt.ai_case_dialog import AiCaseDialog
from src.ui.qt.ai_chat_dialog import AiChatDialog
from src.ui.qt.ai_report_dialog import AiReportDialog
from src.ui.qt.workspace_ai_window import WorkspaceAiWindow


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
        self.forwarded_requests = {}
        self.report_presentations = {}
        self.submitted_inputs = {}
        self.polling = set()
        self.next_poll = 0.0
        self.chat_evidence = None
        self.pending_channels = {}
        self.host = None
        self.presentation_generation = 0
        self.dismissed_entry_generation = None
        self.pending_workspace_entry = None
        self.entry_project = ''
        self.new_chat_project = ''
        self.workspace_requests = {}
        self.workspace_stop_sources = {}
        self.workspace_send_previews = {}
        self.management_requests = {}
        self.project_index = {}
        self.workspace_links = {}
        self.next_index = 0.0
        self.index_pending = False
        self.pending_selection = {}
        self.pending_new = {}
        self.power_requests = {}
        self.workspace_link_input = None
        self.preferred_engine = 'native'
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

    def prepare_analysis(self, project, target, channel=None, cycle=None):
        from src.models.qt_ai_chat import PowerAnalysisRequest
        self.new_chat_project = project.project_id
        panel = self.select_workspace_project(project.project_id)
        if not panel:
            self.workspace._feedback(project.project_id, '无法打开项目会话')
            return
        question = (f'请只读分析当前项目的 {target}。任务或批次 {project.run_id or "未记录"}。'
                    '请列出已有证据、可能原因和下一步检查，缺少原批次证据时请说明。')
        panel.prepared_analysis = (PowerAnalysisRequest(project.project_id, project.saved_revision, project.run_id,
            project.history_job, channel, cycle, question) if channel and project.project_type == 'power_cycle'
            and project.task_operation in ('', 'aging.start', 'pipeline.start') else None)
        panel.analysis_button.setProperty('question', question)
        panel.analysis_button.setToolTip(question)
        panel.analysis_button.show()
        if not panel._wide and panel._compact_details:
            panel.detail_toggle.setChecked(False)
            panel._toggle_details()
        if (panel.view and panel.view.writable and not panel.busy and not panel.view.running
                and not panel.view.setup_view and not panel.composer.toPlainText().strip()):
            panel._insert_analysis()
        self.workspace._feedback(project.project_id, '已准备通道排查问题，请核对会话与目标后发送', 'info')

    def _open_history(self, identifier, job):
        if job:
            self.workspace.log_history.locate(identifier, job)
        elif any(p.project_id == identifier for p in self.workspace.window.projects):
            self.workspace.window.select_project(identifier)
            if self.workspace.window.selected_project == identifier:
                self.workspace.log_history.open()

    def open(self):
        if not self.workspace.ready or self.workspace.closing:
            return
        project = self.workspace._current()
        self.new_chat_project = project.project_id if project else ''
        generation = self._advance_presentation()
        self._request_scope(self.new_chat_project, generation, reveal=True)

    def _request_scope(self, project, generation, preferred=None, *, reveal=False):
        self.entry_project = project
        self.entry_reveal = reveal
        self.entry_session = preferred or ''
        self.pending_workspace_entry = generation
        dialog = self.windows.get('') or self._show_chat(self._workspace_project(), activate=False)
        if dialog is not None:
            self._finish_workspace_selection(dialog)
        else:
            self.pending_workspace_entry = None

    def _advance_presentation(self):
        self.presentation_generation += 1
        self.pending_workspace_entry = None
        self.pending_selection.clear()
        return self.presentation_generation

    @staticmethod
    def _workspace_project():
        return SimpleNamespace(project_id='', name='工作台')

    def _show_chat(self, project, view=None, *, activate=True, reveal=True):
        identifier = project.project_id
        if self.host is None:
            self.host = WorkspaceAiWindow(self.workspace.window)
            self.host.window_state_changed.connect(self.workspace.adapter.record_ai_window_state)
            self.host.finished.connect(self._dismiss_workspace_entry)
        dialog = self.windows.get(identifier)
        created = dialog is None
        if created:
            dialog = AiChatDialog(project, self.workspace.window)
            dialog.configure_workspace_panel()
            dialog.history_requested.connect(self._open_history)
            self.host.add_panel(dialog)
            self.windows[identifier] = dialog
            dialog.action_requested.connect(lambda operation, args: self.submit(dialog, operation, args))
            dialog.model_settings_requested.connect(lambda: self.workspace.model_settings.open_workspace(owner=self.host))
            if identifier:
                dialog.reports_requested.connect(lambda: self.open_reports(project))
                dialog.cases_requested.connect(lambda: self.open_cases(project))
            dialog.workspace_selection_requested.connect(self.select_workspace_session)
            dialog.workspace_new_requested.connect(self.new_workspace_session)
            dialog.engine.currentIndexChanged.connect(lambda _index: self._set_engine(dialog.engine.currentData()))
            with QSignalBlocker(dialog.engine):
                dialog.engine.setCurrentIndex(dialog.engine.findData(self.preferred_engine))
            dialog.finished.connect(lambda _: self._chat_closed(dialog))
            if view is None and not self.submit(dialog, 'ai_chat_open', ()):
                self._chat_closed(dialog)
                dialog.close()
                return
        if view is not None:
            dialog.show_view(view)
            if created:
                dialog.set_busy(False)
        if activate:
            self.host.activate(dialog, reveal=reveal)
        if identifier and '' not in self.windows:
            self._show_chat(self._workspace_project(), activate=False)
        self._update_workspace_index()
        return dialog

    def _set_engine(self, engine):
        if engine not in ('native', 'zcode'):
            return
        self.preferred_engine = engine
        for panel in self.windows.values():
            with QSignalBlocker(panel.engine):
                panel.engine.setCurrentIndex(panel.engine.findData(engine))

    def select_workspace_project(self, identifier, *, reveal=True):
        if self.workspace.closing:
            return
        self._advance_presentation()
        if not identifier:
            return self._show_chat(self._workspace_project(), reveal=reveal)
        project = next((p for p in self.workspace.window.projects if p.project_id == identifier), None)
        if project is None:
            active = self.host.stack.currentWidget() if self.host else None
            if active is not None:
                active.feedback.setText('项目已关闭，请先重新打开原项目。', state='warning')
            return
        return self._show_chat(project, reveal=reveal)

    def select_workspace_session(self, project_id, session_id):
        if project_id:
            self._request_scope(project_id, self._advance_presentation(), session_id)
            return
        self._advance_presentation()
        dialog = self._show_chat(self._workspace_project(), activate=False)
        if dialog is None:
            self._update_workspace_index()
            return
        if dialog.view is None or dialog.busy:
            self.pending_selection[project_id] = (session_id, self.presentation_generation)
        elif not project_id or dialog.view.selected != session_id:
            self.submit(dialog, 'ai_chat_select', (session_id,))

    def new_workspace_session(self, engine):
        target = self.new_chat_project
        if engine == 'zcode' and not target and self.host is not None:
            target = self.host.current_project_id()
        generation = self._advance_presentation()
        dialog = self._show_chat(self._workspace_project(), activate=False)
        if dialog is not None:
            if dialog.view is None or dialog.busy:
                self.pending_new[''] = (('new', target, engine), generation)
            else:
                self._submit_workspace(dialog, 'workspace_chat_new', (target, engine))

    def open_setup(self, project_id='', initial='', from_workspace=False, root='', source=None):
        generation = self._advance_presentation()
        dialog = self._show_chat(self._workspace_project())
        if dialog is not None:
            if source is not None:
                self.workspace_setup_input = source
                source[0].set_busy(True)
            # Reuse the same composer and transcript; submitting remains explicit.
            if dialog.view is not None and not dialog.busy:
                if not self._submit_workspace(dialog, 'workspace_chat_setup', (project_id, initial, root)):
                    if source is not None:
                        source[0].set_busy(False)
                        self.workspace_setup_input = None
                    return False
            else:
                self.pending_new[''] = (('setup', project_id, initial, root), generation)
            return True
        return False

    def _update_workspace_index(self):
        projects = tuple((p.project_id, p.caption) for p in self.workspace.window.projects)
        workspace_panel = self.windows.get('')
        workspace_view = workspace_panel.view if workspace_panel else None
        if workspace_view and workspace_view.workspace_links is not None:
            self.workspace_links = {(p, child): root for p, child, root in workspace_view.workspace_links}
        names = dict(projects)
        rows = {}
        for (key, sid), (name, row) in self.project_index.items():
            rows[key, sid] = (key, names.get(key, name + '（已关闭）'), row)
        for key, dialog in self.windows.items():
            if dialog.view is not None:
                for item in tuple(rows):
                    if item[0] == key:
                        rows.pop(item)
                for row in dialog.view.sessions:
                    rows[key, row.identifier] = (key, names.get(key, ''), row)
        rows = {key: value for key, value in rows.items() if key not in self.workspace_links}
        index = tuple(sorted(rows.values(), key=lambda item: item[2].created, reverse=True))
        for dialog in self.windows.values():
            selection = (dialog.project_id, dialog.view.selected) if dialog.view else None
            root = self.workspace_links.get(selection)
            dialog.workspace_selection = ('', root) if root else selection
            dialog.workspace_local_ids = {root: session for (scope, session), root in self.workspace_links.items()
                                          if scope == dialog.project_id}
            dialog.show_workspace_index(index, projects)
            active_root = root or (selection[1] if selection and not selection[0] else '')
            global_view = workspace_panel.view if workspace_panel is not None else None
            if global_view and global_view.permission_revision and active_root == global_view.selected:
                dialog.show_global_permission(global_view)
                if dialog.project_id and dialog.view and not global_view.running:
                    prefix = tuple(m for m in global_view.messages if m.stored_in_project != dialog.project_id)
                    if prefix != dialog.workspace_prefix_messages:
                        dialog.workspace_prefix_messages = prefix
                        dialog._show_transcript()
            else:
                dialog.global_permission = None
                dialog.show_web_search_permission(None)
        if self.host is not None:
            self.host.update_project_names(projects)
            active = self.host.stack.currentWidget()
            if active and active.view:
                owner = self._temporary_version_approval(active, workspace_view)
                if owner:
                    active.session_card.display(owner.view.selected, owner.view.session_approval,
                                                project_name=names.get(owner.project_id, owner.project_name))
                elif active.session_card.request and active.session_card.request[0] != active.view.selected:
                    active.session_card.display(active.view.selected, active.view.session_approval)

    def _temporary_version_approval(self, panel, workspace_view):
        if (not workspace_view or not workspace_view.selected or not panel.view
                or panel.project_id != workspace_view.workspace_project_id
                or panel.workspace_selection != ('', workspace_view.selected)
                or panel.view.operator_review or panel.view.session_approval):
            return None
        for project, owner in self.windows.items():
            if (not project or owner is panel or not owner.view
                    or self.workspace_links.get((project, owner.view.selected)) != workspace_view.selected):
                continue
            action = owner.view.session_approval
            if action and action['params'].get('capability_id', action['name']) in ('device.version', 'query_device_version'):
                return owner
        return None

    def _submit_workspace(self, dialog, operation, args, *, presentation_generation=None, preview_source=None, manager=None):
        if operation in ('workspace_chat_delete', 'workspace_chat_delete_selected'):
            # These requests are owned by the presentation controller, outside the chat worker.
            protected = {context[3]: '正在等待启动预览或操作确认' for context in self.power_requests.values()}
            evidence = self.chat_evidence
            if evidence:
                root = self.workspace_links.get((evidence.dialog.project_id, evidence.session))
                if root:
                    protected[root] = '正在读取会话证据'
            submitted = (*args, protected)
        elif operation in ('workspace_chat_poll', 'workspace_chat_send'):
            generation = self.presentation_generation if presentation_generation is None else presentation_generation
            submitted = (*args, generation)
            source = preview_source[0] if preview_source else dialog
            analysis = getattr(source, 'inserted_analysis', None)
            if operation == 'workspace_chat_send' and args[0] and analysis and args[1] == analysis.question:
                submitted += ('', None, analysis)
            elif (operation == 'workspace_chat_send' and args[0] and source.view and not source.view.business_input_token
                    and answering_project_question(source.view.project_question, args[1], self.workspace.window.projects)):
                submitted += ('', source.view.project_question)
            elif (operation == 'workspace_chat_send' and not preview_source and args[0] and dialog.view
                    and dialog.view.selected == args[0] and dialog.view.setup_view):
                review = dialog.view.setup_view.get('review') or {}
                submitted += (review.get('token') or dialog.view.setup_view.get('question_id', ''),)
            if operation == 'workspace_chat_send' and not args[0] and self.new_chat_project:
                submitted += (self.new_chat_project,)
        else:
            submitted = args
        request = self.workspace.submit(operation, *submitted)
        if request is None:
            return False
        if manager is not None:
            manager.set_busy(True)
            self.management_requests[request] = manager
        generation = self.presentation_generation if presentation_generation is None else presentation_generation
        self.workspace_requests[request] = (dialog, operation, args, generation)
        if operation == 'workspace_chat_send':
            dialog.begin_send_preview(request, *args)
            if preview_source:
                source, session, text = preview_source
                source.begin_send_preview(request, session, text)
                self.workspace_send_previews[request] = source
        elif operation == 'workspace_chat_project_send':
            self.windows[args[0]].begin_send_preview(request, args[1], args[2])
        if operation == 'workspace_chat_index':
            self.index_pending = True
        elif operation != 'workspace_chat_poll':
            dialog.set_busy(True, selecting=operation in ('workspace_chat_select', 'workspace_chat_open_scope'))
            if operation != 'workspace_chat_open_scope':
                dialog.feedback.clear()
        else:
            self.polling.add('')
        return True

    def _workspace_operation(self, dialog, operation, args, *, presentation_generation=None):
        mapping = {'ai_chat_open': 'workspace_chat_open', 'ai_chat_poll': 'workspace_chat_poll',
                   'ai_chat_select': 'workspace_chat_select', 'ai_chat_send': 'workspace_chat_send',
                   'ai_chat_rename': 'workspace_chat_rename',
                   'ai_chat_manage_rename': 'workspace_chat_rename'}
        if operation == 'ai_chat_manage':
            return True
        if operation in ('workspace_chat_setup_action', 'workspace_chat_new', 'workspace_chat_setup', 'workspace_chat_delete'):
            return self._submit_workspace(dialog, operation, args, presentation_generation=presentation_generation)
        if operation not in mapping:
            dialog.feedback.show_required('请选择明确的项目会话以使用该功能。')
            return False
        return self._submit_workspace(dialog, mapping[operation], args, presentation_generation=presentation_generation)

    def power_request_current(self, request):
        context = self.power_requests.get(request)
        if context is None:
            return True
        panel, session, generation, _, _ = context
        return (generation == self.presentation_generation and self._is_open(panel)
                and panel.view is not None and panel.view.selected == session
                and self.host.stack.currentWidget() is panel)

    def power_preview_opened(self, request):
        context = self.power_requests.get(request)
        if context and context[4]:
            self.workspace.submit('workspace_chat_feedback', context[3], context[4], '已打开原挂测启动预览，等待操作员确认。', 'preview')

    def power_request_feedback(self, request, message, *, state='failed', next_request=None):
        current = self.power_request_current(request)
        context = self.power_requests.pop(request, None)
        if context is None:
            return
        if context[4]:
            self.workspace.submit('workspace_chat_feedback', context[3], context[4], message, state)
        if next_request is not None:
            self.power_requests[next_request] = context
        if current:
            context[0].feedback.setText(message, state=state)

    def _dismiss_workspace_entry(self, _result):
        # A late scope selection may finish, but only a current open request may reveal the host.
        self.dismissed_entry_generation = self.presentation_generation
        self._advance_presentation()
        self.pending_workspace_entry = None

    def _finish_workspace_selection(self, dialog):
        key = dialog.project_id
        if dialog.busy or dialog.view is None:
            return
        if key in self.pending_selection:
            session, generation = self.pending_selection.pop(key)
            self.submit(dialog, 'ai_chat_select', (session,), presentation_generation=generation)
        elif key in self.pending_new:
            engine, generation = self.pending_new.pop(key)
            if isinstance(engine, tuple) and engine[0] == 'setup':
                self._submit_workspace(dialog, 'workspace_chat_setup', engine[1:], presentation_generation=generation)
            elif isinstance(engine, tuple) and engine[0] == 'new':
                self._submit_workspace(dialog, 'workspace_chat_new', engine[1:], presentation_generation=generation)
            elif key:
                self.submit(dialog, 'ai_chat_new', (() if engine == 'native' else (engine,)))
            else:
                self._submit_workspace(dialog, 'workspace_chat_new', ('', engine), presentation_generation=generation)
        elif not key and self.pending_workspace_entry == self.presentation_generation:
            generation = self.pending_workspace_entry
            self.pending_workspace_entry = None
            project = self.entry_project
            args = (project, self.entry_session) if project else ()
            if not self._submit_workspace(dialog, 'workspace_chat_open_scope', args, presentation_generation=generation):
                self.workspace.window.statusBar().showMessage('无法打开全局会话，请重试', 5000, state='error')

    def open_reports(self, project):
        identifier = project.project_id
        dialog = self.report_windows.get(identifier)
        if dialog is None:
            dialog = AiReportDialog(project, self.host or self.workspace.window)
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
            dialog = AiCaseDialog(project, self.host or self.workspace.window)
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
        if self.windows.get(dialog.project_id) is not dialog:
            return
        self.pending_channels = {key: pending for key, pending in self.pending_channels.items()
                                 if key[0] != dialog.project_id}
        self.windows.pop(dialog.project_id, None)
        if self.host:
            self.host.stack.removeWidget(dialog)
        self.pending_new.pop(dialog.project_id, None)
        self.pending_selection.pop(dialog.project_id, None)
        self._check_chat_evidence()

    def _log_chat_evidence(self, dialog, channel, message, target=None):
        scope = f' DUT{channel:02d}' if 1 <= channel <= 16 else ''
        self.workspace.window.logs.append_batch((LogView(time.strftime('%H:%M:%S'), 'INFO',
            dialog.project_id, dialog.project_name, f'[Ai助手 · 本地证据]{scope} · {message}',
            run_id=target.job_id if target else '', job_id=target.job_id if target else '',
            batch_id=target.run_id if target else '', dut_id=target.dut_id if target else '',
            channel=channel if 1 <= channel <= 16 else None),))

    def _send_chat_evidence(self, dialog, session, question, channel, *, review_channels=(), resume=False,
                            reference=None, asked_at=None, historical=False, compare=False):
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
                options += (dict(incident_range(question, compare=compare), compare=compare,
                                 at=asked_at if asked_at is not None else time.time()),)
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

    def submit(self, dialog, operation, args, *, presentation_generation=None, model_reviewed=False, workspace_receipt=None, forward_profile=None):
        if self.workspace.closing or not self._is_open(dialog):
            return False
        supplement = None
        if operation == 'ai_chat_send' and len(args) == 3 and isinstance(args[2], ReportSupplement):
            supplement = args[2]
            if not dialog.project_id or not dialog.view or supplement != dialog.view.report_supplement:
                dialog.feedback.setText('原报告排查已结束或切换，本条补充未发送。', state='warning')
                return False
            args = args[:2]
        panel = self.windows.get('')
        selected = getattr(dialog, 'workspace_selection', None)
        if operation == 'workspace_chat_stop':
            turn = args[:2]
            if not panel or not dialog.view or dialog.view.workspace_turn != turn or turn in self.workspace_stop_sources:
                return False
            if not self._submit_workspace(panel, operation, args):
                dialog.feedback.setText('停止请求未能提交，请重试。', state='error')
                return False
            self.workspace_stop_sources[turn] = dialog
            dialog.set_stop_preview(turn)
            return True
        if operation == 'ai_chat_decide' and dialog.view and args[0] != dialog.view.selected:
            owner = self._temporary_version_approval(dialog, panel.view if panel else None)
            if owner:
                action = owner.view.session_approval
                if args[:3] == (owner.view.selected, action['id'], action['fingerprint']):
                    return self.submit(owner, operation, args)
            dialog.feedback.setText('这项版本查询的批准已失效，请核对当前会话。', state='warning')
            return False
        manager = getattr(dialog, 'manager', None)
        if manager is not None and manager.global_directory and panel:
            if operation == 'ai_chat_manage':
                return self._submit_workspace(panel, 'workspace_chat_index', (), manager=manager)
            if operation in ('workspace_chat_delete', 'workspace_chat_delete_selected'):
                return self._submit_workspace(panel, operation, args, manager=manager)
            if operation == 'workspace_manage_rename':
                project, key, title = args
                if not project:
                    return self._submit_workspace(panel, 'workspace_chat_rename', (key, title), manager=manager)
                return self._submit_workspace(panel, 'workspace_chat_manage_legacy', (project, 'rename', (key,), title), manager=manager)
            if operation == 'workspace_manage_legacy_delete':
                return self._submit_workspace(panel, 'workspace_chat_manage_legacy', (args[0], 'delete', args[1]), manager=manager)
        if operation in ('workspace_chat_set_permission', 'workspace_chat_set_web_search'):
            if not panel or not panel.view or selected != ('', args[0]):
                dialog.feedback.show_required('当前会话或权限已变化，请重新选择。')
                return False
            revision = (panel.view.web_search_revision if operation == 'workspace_chat_set_web_search'
                        else panel.view.permission_revision)
            if (panel.view.selected, revision) != args[:2]:
                dialog.feedback.show_required('当前会话或权限已变化，请重新选择。')
                return False
            return self._submit_workspace(panel, operation, args)
        if (panel and panel.view and selected == ('', panel.view.selected)
                and panel.view.selected and panel.view.permission_revision):
            root = panel.view.selected
            if operation == 'ai_chat_permissions':
                from src.models.ai_permissions import PERMISSION_DESCRIPTIONS, PERMISSION_LABELS
                mode = panel.view.project_permission
                scope_note = ''
                if dialog.view.global_read_scope == 'serial' and dialog.view.passive_serial:
                    scope_note = '本会话实时取证：仅可读取已打开的本项目串口\n'
                elif dialog.view.global_read_scope == 'pc':
                    scope_note = '本次取证限于本机电脑，不连接样机。\n'
                dialog.show_session_details(dialog.view.selected, '会话权限',
                    scope_note + f'当前会话权限：{PERMISSION_LABELS[mode]}\n{PERMISSION_DESCRIPTIONS[mode]}\n'
                    + ('允许访问公开互联网：已开启' if panel.view.web_search_enabled else '允许访问公开互联网：已关闭'))
                return True
            if operation == 'ai_chat_send' and not supplement and not model_reviewed and dialog.project_id:
                from src.services.workspace_public_tools import public_request
                from src.services.workspace_skills import project_skill_message
                explicit, projects = project_match(args[1], self.workspace.window.projects)
                skill_turn = (not dialog.view.ordinary_chat and dialog.view.writable and not dialog.view.source_report
                              and not dialog.view.business_input_token and not dialog.view.running and not dialog.view.routing
                              and not dialog.view.operator_review and not dialog.view.session_approval
                              and panel.view.native_skill_aliases and project_skill_message(args[1], panel.view.native_skill_aliases,
                                  panel.view.has_skill_review, panel.view.has_skill_version))
                native_followup = (not dialog.view.ordinary_chat and dialog.view.writable and not dialog.view.source_report
                    and not dialog.view.running and not dialog.view.routing and not dialog.view.operator_review
                    and not dialog.view.session_approval and not dialog.view.business_input_token
                    and any(p.project_id == dialog.project_id and p.project_type == 'power_cycle'
                            for p in self.workspace.window.projects)
                    and not dialog.view.pc_diagnosis and not dialog.view.history_analysis
                    and not is_workspace_command(args[1]) and not selection_command(args[1])
                    and any(item.identifier == args[0] and item.engine == 'native' for item in dialog.view.sessions))
                answering = (not dialog.view.business_input_token and
                             answering_project_question(dialog.view.project_question, args[1], self.workspace.window.projects))
                if answering or native_followup or skill_turn or args[1].strip() == '清除默认项目' or explicit or any(p.project_id != dialog.project_id for p in projects) or public_request(args[1]) is not None:
                    if self._submit_workspace(panel, 'workspace_chat_send', (root, args[1]),
                                              preview_source=(dialog, args[0], args[1])):
                        self.workspace_link_input = (dialog, args[0], args[1])
                        if answering:
                            dialog.set_busy(True)
                        return True
                    return False
        if not dialog.project_id and dialog is self.windows.get(''):
            return self._workspace_operation(dialog, operation, args, presentation_generation=presentation_generation)
        root_panel = self.windows.get('')
        if root_panel and root_panel.view and root_panel.view.running and dialog.view:
            root = self.workspace_links.get((dialog.project_id, dialog.view.selected))
            if root and root_panel.view.selected == root:
                if operation == 'ai_chat_poll':
                    return True  # The workspace poll projects this same model turn onto its source panel.
        if (operation == 'ai_chat_send' and not model_reviewed and dialog.view is not None
                and dialog.view.ordinary_chat and not is_workspace_command(args[1])
                and any(row.identifier == args[0] and row.engine == 'native' for row in dialog.view.sessions)):
            if dialog.view.running or dialog.view.routing or dialog.view.operator_review or dialog.view.session_approval:
                dialog.feedback.setText('请先处理本轮回复或确认。', state='warning')
                return False
            target = self.windows.get('') or self._show_chat(self._workspace_project(), activate=False)
            if target is None or self.workspace_link_input is not None:
                return False
            request = (dialog.project_id, args[0], args[1], self.presentation_generation)
            analysis = getattr(dialog, 'inserted_analysis', None)
            if analysis and args[1] == analysis.question:
                request += (analysis,)
            if not self._submit_workspace(target, 'workspace_chat_project_send', request):
                return False
            self.workspace_link_input = (dialog, args[0], args[1])
            dialog.set_busy(True)
            return True
        if operation == 'ai_chat_send' and not model_reviewed and dialog.view and any(
                row.identifier == args[0] and row.engine == 'zcode' for row in dialog.view.sessions):
            root = self.workspace_links.get((dialog.project_id, args[0]))
            target = self.windows.get('')
            shortcut = zcode_workspace_operation(args[1]) if root else ''
            if shortcut in ('power', 'consult'):
                shortcut = 'workspace_chat_send' if dialog.view.ordinary_chat and not dialog.view.running else ''
            if shortcut and target and not target.busy:
                if self._submit_workspace(target, shortcut, (root, args[1])):
                    dialog.set_busy(True)
                    self.workspace_link_input = (dialog, args[0], args[1])
                    return True
            if root and any(p.project_id != dialog.project_id and (p.project_id in args[1] or '项目' in args[1])
                            for p in project_match(args[1], self.workspace.window.projects)[1]):
                dialog.feedback.setText('请先发送“切换项目 项目名称”，再继续提问。', state='warning')
                return False
        if operation == 'ai_chat_rename' and dialog.view is not None:
            root = self.workspace_links.get((dialog.project_id, args[0]))
            target = self.windows.get('')
            if root and target is not None:
                return self._submit_workspace(target, 'workspace_chat_rename', (root, args[1]))
        if operation == 'workspace_chat_delete' and dialog.view is not None:
            root = self.workspace_links.get((dialog.project_id, dialog.view.selected))
            target = self.windows.get('')
            if root and args == ((root,),) and target is not None and not target.busy:
                return self._submit_workspace(target, operation, args)
            dialog.feedback.show_required('当前会话已变化或助手正忙，请重新选择。')
            return False
        if operation == 'ai_chat_cancel_local_evidence':
            request = self.chat_evidence
            if request is not None and request.dialog is dialog and args == (request.session,):
                self._cancel_chat_evidence(request, '已请求停止本地查询，结果作废。')
                return True
            return False
        if (operation == 'ai_chat_send' and not is_operator_command(args[1]) and dialog.view is not None
                and dialog.view.ordinary_chat and not dialog.view.running
                and not any(p.project_id == dialog.project_id and p.project_type == 'power_cycle'
                            for p in self.workspace.window.projects)):
            session, question = args
            if session == dialog.view.selected:
                asked_at = time.time()
                resume = question.strip() == RESUME
                reference = observation_reference(question)
                key = (dialog.project_id, session)
                pending = self.pending_channels.pop(key, None)
                try:
                    native = any(row.identifier == session and row.engine == 'native' for row in dialog.view.sessions)
                    compare = comparison_goal(question) if native and not (resume or reference) else None
                    raw = historical_evidence_channels(question) if not (resume or reference) else None
                    historical = raw is not None
                    channels = (raw if historical else
                                dialog.view.incident_channels if resume or reference else
                                incident_goal(compare or question, dialog.project_name))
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
                            compare = comparison_goal(question) if native and not historical else None
                    if channels == ():
                        current = self.workspace._current()
                        if current and current.project_id == dialog.project_id:
                            self.pending_channels[key] = _PendingHistoryQuestion(current.project_id, current.run_id, question, asked_at, historical)
                        raise ValueError('要查看哪个 DUT 的掉线证据？请回复 3 或 DUT03。' if historical else
                                         '要核对哪些通道？请回复 3、DUT03 或 DUT03、DUT04。')
                except ValueError as error:
                    dialog.feedback.setText(str(error), state='error')
                    self._log_chat_evidence(dialog, 0, '未开始：' + str(error))
                    return True
                if channels:
                    if historical:
                        return self._send_chat_evidence(dialog, session, question, channels[0], historical=True)
                    if compare:
                        mapping = self.workspace.window.detail.test_type_panel._data.get('evidence_channels', ())
                        peers = set(dialog.view.incident_peer_channels) & {channel for _, channel in mapping}
                        channels += tuple(sorted(peers.difference(channels)))
                    return self._send_chat_evidence(dialog, session, question, channels[0],
                        review_channels=channels, resume=resume or bool(reference), reference=reference,
                        asked_at=asked_at, compare=bool(compare))
            channel = disconnect_question_channel(question)
            if channel is not None and session == dialog.view.selected:
                return self._send_chat_evidence(dialog, session, question, channel)
        submitted = (*args, forward_profile) if model_reviewed and forward_profile is not None else args
        if supplement:
            submitted = (*args, supplement)
        identifier = self.workspace.submit(operation, dialog.project_id, *submitted)
        if identifier is None:
            return False
        self.requests[identifier] = dialog
        if workspace_receipt:
            self.forwarded_requests[identifier] = workspace_receipt
        if operation in REPORT_HANDOFF_OPERATIONS:
            self.report_presentations[identifier] = self.presentation_generation
        if operation == 'ai_chat_send':
            self.submitted_inputs[identifier] = args
            dialog.begin_send_preview(identifier, *args)
        elif operation == 'ai_chat_monitor_apply' and getattr(dialog, 'authorization_input', None) and args[0] == dialog.authorization_input[0]:
            self.submitted_inputs[identifier] = dialog.authorization_input[1]
        elif operation == 'ai_chat_operator_confirm':
            self.submitted_inputs[identifier] = (args[0], dialog.review_input)
        if operation == 'ai_chat_commands':
            return True
        if operation == 'ai_chat_poll':
            self.polling.add(dialog.project_id)
        else:
            if operation in ('ai_chat_select', 'ai_chat_page', 'ai_chat_manage'):
                dialog.set_busy(True, selecting=True)
            elif operation in ('ai_report_select', 'ai_report_open', 'ai_case_open'):
                dialog.set_busy(True, transient=True)
            else:
                dialog.set_busy(True)
            dialog.feedback.clear()
            if operation == 'ai_chat_monitor_apply' and identifier in self.submitted_inputs:
                dialog.feedback.setText('正在确认授权并继续原消息', state='running')
        return True

    def handle_result(self, result):
        request = getattr(self, 'workspace_requests', {}).pop(result.identifier, None)
        dialog = self.requests.pop(result.identifier, None)
        if request is None and dialog is None and result.operation != 'channel_evidence':
            return False
        # Release only the poll whose receipt arrived, before touching any widgets.
        if request is not None and request[1] == 'workspace_chat_poll':
            self.polling.discard('')
        elif dialog is not None and result.operation == 'ai_chat_poll':
            self.polling.discard(dialog.project_id)
        try:
            return self._present_result(result, request, dialog)
        except Exception as error:
            # The worker's receipt was consumed. Keep processing the batch without
            # replaying a business action or logging the submitted text.
            self.workspace.adapter.record_ai_receipt_error(result.identifier, result.operation, type(error).__name__)
            return True

    def _present_result(self, result, request, dialog):
        if request is not None:
            dialog, operation, args, generation = request
            if operation == 'workspace_chat_stop':
                origin = self.workspace_stop_sources.pop(args[:2], None)
                if origin and self._is_open(origin) and origin.stop_preview and origin.stop_preview[0] == args[:2]:
                    origin.set_stop_preview(None)
                    if result.error and origin.view.workspace_turn == args[:2]:
                        origin.feedback.setText(result.error + '，请重试。', state='error')
            manager = self.management_requests.pop(result.identifier, None)
            if manager is not None and any(p.manager is manager for p in self.windows.values()):
                manager.set_busy(False)
                if result.error:
                    manager.feedback.show_result_error(result)
                elif isinstance(result.payload, (WorkspaceChatDeletion, LegacyChatManagement)):
                    manager.feedback.setText(result.payload.notice, state=result.payload.notice_state)
            present = generation == self.presentation_generation
            if operation == 'workspace_chat_open_scope':
                present = present and generation != self.dismissed_entry_generation
            if operation == 'workspace_chat_index':
                self.index_pending = False
                if not result.error and result.payload is not None:
                    entries, links = result.payload
                    self.workspace_links = links
                    self.project_index = {(key, row.identifier): (name, row) for key, name, row in entries}
                    self._update_workspace_index()
                return True
            if self.workspace.closing or self.windows.get('') is not dialog:
                return True
            if operation == 'workspace_chat_send':
                dialog.finish_send_preview(result.identifier)
                source = self.workspace_send_previews.pop(result.identifier, None)
                if source is not None and self._is_open(source):
                    source.finish_send_preview(result.identifier)
            elif operation == 'workspace_chat_project_send':
                source = self.windows.get(args[0])
                if source is not None:
                    source.finish_send_preview(result.identifier)
            if operation != 'workspace_chat_poll':
                dialog.set_busy(False)
            if operation in ('workspace_chat_open_scope', 'workspace_chat_select') and not present:
                self._finish_workspace_selection(dialog)
                return True
            if result.error:
                if operation != 'workspace_chat_poll':
                    dialog.feedback.show_result_error(result)
                if operation == 'workspace_chat_delete' and dialog.manager is not None:
                    dialog.manager.feedback.show_result_error(result)
                if present and operation == 'workspace_chat_open_scope':
                    self.workspace.window.statusBar().showMessage('打开全局会话失败：' + result.error, 5000, state='error')
                if operation in ('workspace_chat_link', 'workspace_chat_local', 'workspace_chat_unbind', 'workspace_chat_send', 'workspace_chat_project_send'):
                    submitted = getattr(self, 'workspace_link_input', None)
                    self.workspace_link_input = None
                    if submitted is not None and self._is_open(submitted[0]):
                        submitted[0].set_busy(False)
                        submitted[0].feedback.show_result_error(result)
                if operation == 'workspace_chat_setup':
                    submitted = getattr(self, 'workspace_setup_input', None)
                    self.workspace_setup_input = None
                    if submitted is not None and self._is_open(submitted[0]):
                        submitted[0].set_busy(False)
                        submitted[0].feedback.show_result_error(result)
                if self.pending_workspace_entry == self.presentation_generation:
                    if dialog.view is None:
                        self.pending_workspace_entry = None
                        self.workspace.window.statusBar().showMessage('打开全局会话失败：' + result.error, 5000,
                                                                      state='error')
                    else:
                        self._finish_workspace_selection(dialog)
            elif result.payload is not None:
                if operation == 'workspace_chat_send':
                    dialog.acknowledge_input(*args)
                if isinstance(result.payload, WorkspaceChatDeletion):
                    deletion = result.payload
                    active = self.host.stack.currentWidget()
                    restore = (self.host.current_project_id() if active and active.workspace_selection
                               and active.workspace_selection[1] in deletion.removed else None)
                    dialog.show_view(deletion.view)
                    for key in (*deletion.removed_links, *deletion.unavailable_links):
                        self.project_index.pop(key, None)
                        self.workspace_links.pop(key, None)
                    for project, view in deletion.project_views.items():
                        self.project_index = {pair: value for pair, value in self.project_index.items() if pair[0] != project}
                        name = next((p.name for p in self.workspace.window.projects if p.project_id == project), project)
                        for row in view.sessions:
                            self.project_index[project, row.identifier] = (name, row)
                        if project in self.windows:
                            self.windows[project].show_view(view)
                    dialog.feedback.setText(deletion.notice, state=deletion.notice_state)
                    if dialog.manager is not None:
                        dialog.manager.feedback.setText(deletion.notice, state=deletion.notice_state)
                    if present:
                        active = self.host.stack.currentWidget()
                        if active is not None:
                            active.feedback.setText(deletion.notice, state=deletion.notice_state)
                        if restore:
                            self._request_scope(restore, self._advance_presentation())
                elif isinstance(result.payload, LegacyChatManagement):
                    project = result.payload.project
                    self.project_index = {pair: value for pair, value in self.project_index.items() if pair[0] != project}
                    name = next((p.name for p in self.workspace.window.projects if p.project_id == project), project)
                    for row in result.payload.view.sessions:
                        self.project_index[project, row.identifier] = (name, row)
                    if project in self.windows:
                        self.windows[project].show_view(result.payload.view)
                elif isinstance(result.payload, WorkspaceChatRoute):
                    route = result.payload
                    if (route.forward_text or route.power_preview) and (route.root, route.operation_request_id) in self.workspace_stop_sources:
                        # The model finished before the queued stop, but its GUI handoff
                        # has not been admitted. Do not open a preview or send to the DUT.
                        self.workspace.submit('workspace_chat_feedback', route.root, route.operation_request_id,
                                              '本轮已停止', 'stopped_before_handoff')
                        return True
                    dialog.show_view(route.workspace_view)
                    if route.root:
                        self.workspace_links[route.project, route.project_view.selected] = route.root
                    project = next((p for p in self.workspace.window.projects if p.project_id == route.project), None)
                    if project:
                        if operation in ('workspace_chat_poll', 'workspace_chat_stop'):
                            active = self.host.stack.currentWidget()
                            present = present and active is not None and active.workspace_selection == ('', route.root)
                        reveal = operation == 'workspace_chat_open_scope' and self.entry_reveal and (
                            not self.host.isVisible() or self.host.isMinimized())
                        if route.current_project_view is not None:
                            original = self.windows.get(route.workspace_view.workspace_project_id)
                            if (original and original.workspace_selection == ('', route.root)
                                    and original.view.selected == route.current_project_view.selected):
                                original.show_view(route.current_project_view)
                        panel = self._show_chat(project, route.project_view, activate=present and not route.temporary_target,
                                                reveal=reveal)
                        if panel:
                            panel.workspace_prefix_messages = route.prior_messages
                            panel._show_transcript()
                            if present and route.power_preview:
                                self.workspace.window.select_project(route.project)
                                request = self.workspace.prepare_project_test(project, 'aging.start', route.power_channels, inspect_blockers=True)
                                if request is None:
                                    notice = '当前无法准备挂测，请核对项目配置、任务状态及环境配置。'
                                    panel.feedback.setText(notice, state='warning')
                                    if route.operation_request_id:
                                        self.workspace.submit('workspace_chat_feedback', route.root, route.operation_request_id, notice, 'not_started')
                                else:
                                    self.power_requests[request] = (panel, route.project_view.selected, self.presentation_generation,
                                                                    route.root, route.operation_request_id)
                            elif present and route.forward_text:
                                receipt = (route.root, route.operation_request_id) if route.operation_request_id else None
                                sent = self.submit(panel, 'ai_chat_send', (route.project_view.selected, route.forward_text),
                                                   model_reviewed=True, workspace_receipt=receipt, forward_profile=route.forward_profile)
                                if not sent:
                                    notice = '项目会话暂不可发送，本次操作尚未提交。'
                                    panel.feedback.setText(notice, state='warning')
                                    if receipt:
                                        self.workspace.submit('workspace_chat_feedback', *receipt, notice, 'not_started')
                                elif receipt and receipt not in self.forwarded_requests.values():
                                    self.workspace.submit('workspace_chat_feedback', *receipt, '已转交项目本地查询入口。', 'handed_off')
                    if route.operation_request_id and (route.forward_text or route.power_preview) and (
                            not project or not panel or not present):
                        self.workspace.submit('workspace_chat_feedback', route.root, route.operation_request_id,
                                              '项目或会话已切换，本次操作尚未提交。', 'not_started')
                else:
                    previous = dialog.view
                    dialog.show_view(result.payload)
                    if (present and operation == 'workspace_chat_poll' and previous and previous.running
                            and not result.payload.running and result.payload.activity and result.payload.activity.state != 'cancelled'
                            and previous.selected == result.payload.selected
                            and self.host and self.host.stack.currentWidget() is not dialog
                            and self.host.stack.currentWidget().workspace_selection == ('', previous.selected)):
                        self.host.activate(dialog, reveal=False)
                    if operation == 'workspace_chat_open' and result.payload.default_engine:
                        self._set_engine(result.payload.default_engine)
                    if present and operation == 'workspace_chat_open_scope':
                        self.host.activate(dialog, reveal=self.entry_reveal)
                    elif present and operation in ('workspace_chat_select', 'workspace_chat_new', 'workspace_chat_link', 'workspace_chat_local', 'workspace_chat_unbind', 'workspace_chat_send', 'workspace_chat_project_send'):
                        self.host.activate(dialog, reveal=False)
                if operation in ('workspace_chat_link', 'workspace_chat_local', 'workspace_chat_unbind', 'workspace_chat_send', 'workspace_chat_project_send'):
                    submitted = getattr(self, 'workspace_link_input', None)
                    self.workspace_link_input = None
                    if submitted is not None and self._is_open(submitted[0]):
                        submitted[0].set_busy(False)
                        if submitted[1]:
                            submitted[0].acknowledge_input(submitted[1], submitted[2])
                if operation == 'workspace_chat_setup':
                    submitted = getattr(self, 'workspace_setup_input', None)
                    self.workspace_setup_input = None
                    if submitted is not None and self._is_open(submitted[0]):
                        submitted[0].set_busy(False)
                        submitted[0].acknowledge_input(submitted[1], submitted[2])
                self._update_workspace_index()
                self._finish_workspace_selection(dialog)
            return True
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
        receipt = self.forwarded_requests.pop(result.identifier, None)
        if receipt:
            self.workspace.submit('workspace_chat_feedback', *receipt,
                                  result.error or '已转交项目会话，办理结果见该项目的实际回执。',
                                  'failed' if result.error else 'handed_off')
        report_generation = self.report_presentations.pop(result.identifier, self.presentation_generation)
        if dialog is None:
            return False
        polling = result.operation == 'ai_chat_poll'
        if self.workspace.closing or not self._is_open(dialog):
            return True
        if result.operation == 'ai_report_poll':
            requested = dialog.poll_pending
            dialog.poll_pending = None
            if (not dialog.busy and not result.error and result.payload is not None and not dialog.has_modal()
                    and requested == (dialog.current_report(), dialog.version)):
                dialog.show_view(result.payload)
            return True
        if result.operation == 'ai_chat_send':
            dialog.finish_send_preview(result.identifier)
        if polling:
            if isinstance(result.payload, ChatAuthorizationReview):
                if dialog.view and dialog.view.selected == result.payload.submitted[0]:
                    if not dialog.composer.toPlainText():
                        dialog.composer.setPlainText(result.payload.submitted[1])
                    dialog.show_monitor(result.payload.settings, submitted=result.payload.submitted)
                return True
            if not result.error and result.payload is not None:
                workspace_panel = self.windows.get('')
                workspace_view = workspace_panel.view if workspace_panel else None
                if (workspace_view and workspace_view.running and workspace_view.workspace_project_id == dialog.project_id
                        and self.workspace_links.get((dialog.project_id, result.payload.selected)) == workspace_view.selected):
                    # The workspace poll carries this project's snapshot plus
                    # the current model turn. A project-only poll lacks that turn.
                    return True
                view = workspace_view.project_reply(dialog.project_id, result.payload) if workspace_view else result.payload
                dialog.show_view(view)
                self._update_workspace_index()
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
                dialog.feedback.show_result_error(result)
            if result.operation in CHAT_MANAGEMENT and dialog.manager is not None:
                dialog.manager.feedback.show_result_error(result)
        elif result.operation == 'ai_chat_progress':
            dialog.show_progress(*result.payload)
        elif (result.operation == 'ai_chat_monitor_settings' or
              (result.operation == 'ai_chat_set_permission' and isinstance(result.payload, dict))):
            dialog.show_monitor(result.payload)
        elif result.operation == 'ai_chat_send' and isinstance(result.payload, ChatAuthorizationReview):
            dialog.show_monitor(result.payload.settings, submitted=submitted)
        elif result.operation == 'ai_chat_cancel_authorization':
            dialog.show_view(result.payload)
            dialog.feedback.setText('已取消授权，原消息仍可编辑或重新发送', state='stopped')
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
                dialog.feedback.setText('已取消关联', state='stopped')
            else:
                project = next((p for p in self.workspace.window.projects if p.project_id == dialog.project_id), None)
                if project is not None:
                    dialog.feedback.setText('已转入排查会话，可继续分析留存材料', state='completed')
                    self._show_chat(project, result.payload, activate=report_generation == self.presentation_generation)
        else:
            if submitted:
                dialog.acknowledge_input(*submitted)
                if result.operation in ('ai_chat_send', 'ai_chat_monitor_apply') and not is_operator_command(submitted[1]):
                    dialog.track_reply(submitted, result.payload)
                if dialog.view and dialog.view.selected == submitted[0]:
                    dialog.clear_local_evidence()
            removed_selection = (result.operation in ('ai_chat_delete', 'ai_chat_delete_many')
                                 and self.host and self.host.stack.currentWidget() is dialog and dialog.view
                                 and dialog.view.selected and all(row.identifier != dialog.view.selected
                                                                 for row in result.payload.sessions))
            previous = dialog.view.selected if removed_selection else ''
            dialog.show_view(result.payload)
            if removed_selection:
                self._request_scope(dialog.project_id, self._advance_presentation(), previous)
        if getattr(self, 'host', None):
            self._update_workspace_index()
        if getattr(self, 'host', None) and dialog in self.windows.values() and not result.error:
            self._finish_workspace_selection(dialog)
        return True

    def poll(self, opened):
        self._check_chat_evidence()
        active = self.host.stack.currentWidget() if self.host else None
        scope = active.project_id if active else ''
        now = time.monotonic()
        refresh = now >= self.next_poll
        if refresh:
            self.next_poll = now + .3
        for identifier, dialog in tuple(self.windows.items()):
            if self.workspace.closing or (identifier and identifier not in opened):
                if dialog.view and identifier:
                    self.project_index.update({(identifier, row.identifier): (dialog.project_name, row) for row in dialog.view.sessions})
                # A QDialog embedded in a stack can be deleted on close without
                # emitting finished. Release the panel before requesting deletion.
                self._chat_closed(dialog)
                dialog.close()
            elif refresh and dialog.view is not None and not dialog.busy and identifier not in self.polling:
                self.submit(dialog, 'ai_chat_poll', ())
        if self.host and self.workspace.closing:
            self.host.hide()
            if self.workspace.adapter.closed.is_set():
                # The assistant is ownerless while running for its own taskbar entry.
                # Restore QObject ownership only on terminal shutdown so the main
                # window's disposal also releases this hidden native window.
                self.host.setParent(self.workspace.window, Qt.WindowType.Widget)
                self.host = None
        elif self.host:
            if scope and scope not in opened and self.pending_workspace_entry is None and not any(
                    request[1] == 'workspace_chat_open_scope' for request in self.workspace_requests.values()):
                self._request_scope('', self._advance_presentation())
            if now >= self.next_index and not self.index_pending:
                self.next_index = now + 2.0
                self._submit_workspace(self.windows.get(''), 'workspace_chat_index', ())
            self._update_workspace_index()
        for identifier, dialog in tuple(self.report_windows.items()):
            if self.workspace.closing or identifier not in opened:
                dialog.close()
            elif dialog.ready_to_poll(now):
                selection = (dialog.current_report(), dialog.version)
                request = self.workspace.submit('ai_report_poll', identifier, *selection)
                if request is not None:
                    self.requests[request] = dialog
                    dialog.poll_pending = selection
                    dialog.next_poll = now + 1.5
        for identifier, dialog in tuple(self.case_windows.items()):
            if identifier not in opened or (self.workspace.closing and self.workspace.adapter.closed.is_set()):
                dialog.close_for_project()
