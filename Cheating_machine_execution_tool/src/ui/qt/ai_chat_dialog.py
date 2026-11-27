"""Project-bound local conversation, using the original persisted chat records."""
import json
from html import escape
from PySide6.QtCore import QSignalBlocker, Qt, Signal
from src.models.ai_conversation import timestamp
from src.models.qt_ai_chat import ChatMessageView, is_model_identity_question
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QInputDialog, QListWidget, QListWidgetItem,
    QMenu, QMessageBox, QPlainTextEdit, QScrollArea, QSizePolicy, QSplitter, QToolButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget)

from src.ui.qt.ai_session_manager_dialog import AiSessionManagerDialog
from src.ui.qt.ai_chat_transcript import AiChatComposer, AiChatStatusLabel, AiChatTranscript
from src.ui.qt.blocker_review import ReviewFeedback
from src.ui.qt.showcase_components import semantic_icon
from src.ui.qt.theme import BACKGROUND, BORDER, HEADER, SURFACE, V13_PALETTE, button, card, label


class AiChatDialog(QDialog):
    action_requested = Signal(str, object)
    model_settings_requested = Signal()
    reports_requested = Signal()
    cases_requested = Signal()

    def __init__(self, project, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.project_id = project.project_id
        self.project_name = project.name
        self.monitor_dialog = None
        self.manager = None
        self.progress_dialog = None
        self.review_dialog = None
        self.progress_text = None
        self.setWindowTitle('Ai助手 · ' + project.name)
        available = self.screen().availableGeometry()
        self.resize(min(1320, int(available.width() * .94)), min(800, int(available.height() * .90)))
        self.view = None
        self.local_evidence = ()
        self.local_activity = None
        self.local_target = None
        self.local_evidence_pending = False
        self.busy = False
        self._wide = None
        self._wide_details = True
        self._compact_details = False
        self.setObjectName('AiWorkspace')
        self.setStyleSheet(f'''
            QDialog#AiWorkspace, QWidget#AiSessions {{ background: {BACKGROUND}; }}
            QWidget#AiHeader {{ background: {HEADER}; border-radius: 8px; }}
            QWidget#AiHeader QLabel {{ color: white; }}
            QWidget#AiConversation {{ background: {SURFACE}; border-radius: 8px; }}
            QListWidget#AiSessionList, QTextEdit#AiTranscript {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 6px; }}
            QListWidget#AiSessionList::item {{ padding: 8px 4px; }}
            QListWidget#AiSessionList::item:selected {{ background: {V13_PALETTE.selected_background}; color: {V13_PALETTE.selected}; }}
            QScrollArea#AiDetails {{ background: {BACKGROUND}; border: none; }}
        ''')
        layout = QVBoxLayout(self)
        top = QWidget()
        top.setObjectName('AiHeader')
        header = QHBoxLayout(top)
        title = label('AI 助手 · ' + project.name, 'title')
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title.setToolTip('<qt>' + escape(self.project_name) + '</qt>')
        header.addWidget(title, 1)
        self.reports_button = button('诊断报告…', self.reports_requested.emit)
        header.addWidget(self.reports_button)
        self.cases_button = button('已确认案例…', self.cases_requested.emit)
        header.addWidget(self.cases_button)
        header.addWidget(button('模型连接…', self.model_settings_requested.emit))
        layout.addWidget(top)
        splitter = self.splitter = QSplitter(Qt.Orientation.Horizontal)
        side = self.side = QWidget()
        side.setObjectName('AiSessions')
        side_layout = QVBoxLayout(side)
        self.new_button = QToolButton()
        self.new_button.setProperty('kind', 'primary')
        self.new_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.new_button.setText('新建普通问答')
        self.new_button.clicked.connect(lambda: self._submit('ai_chat_new'))
        self.new_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        new_menu = QMenu(self.new_button)
        self.new_pc_action = new_menu.addAction('新建本机电脑连续诊断', lambda: self._submit('ai_chat_new_pc'))
        self.monitor_action = new_menu.addAction('实时诊断与监控…', lambda: self._submit('ai_chat_monitor_settings'))
        self.new_button.setMenu(new_menu)
        side_layout.addWidget(self.new_button)
        side_layout.addWidget(label('项目会话', 'section'))
        self.sessions = QListWidget()
        self.sessions.setObjectName('AiSessionList')
        self.sessions.setMinimumWidth(0)
        self.sessions.setAccessibleName('项目会话')
        self.sessions.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.sessions.currentItemChanged.connect(self._select)
        self.sessions.customContextMenuRequested.connect(self._menu)
        side_layout.addWidget(self.sessions, 1)
        self.manage_button = button('管理会话…', self._manage)
        side_layout.addWidget(self.manage_button)
        self.session_menu = QMenu(self)
        self.import_action = self.session_menu.addAction('导入文本材料…', self._import)
        self.progress_action = self.session_menu.addAction('查看本会话排查进展',
            lambda: self._submit('ai_chat_progress', self.view.selected))
        self.permission_action = self.session_menu.addAction('查看会话权限…',
            lambda: self._submit('ai_chat_permissions', self.view.selected))
        self.review_action = self.session_menu.addAction('查看待确认操作…',
            lambda: self._submit('ai_chat_review', self.view.selected))
        self.session_menu.addAction('查看留存证据…', lambda: self._submit('ai_chat_evidence', self.view.selected))
        self.session_menu.addAction('重命名会话…', self._rename)
        self.delete_action = self.session_menu.addAction('删除会话…', self._delete)
        splitter.addWidget(side)

        content = self.conversation = QWidget()
        content.setObjectName('AiConversation')
        body = QVBoxLayout(content)
        self.thread_title = label('会话', 'section')
        self.thread_title.setTextFormat(Qt.TextFormat.PlainText)
        self.thread_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        body.addWidget(self.thread_title)
        self.status = label('', 'muted')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        body.addWidget(self.status)
        self.latest_status = AiChatStatusLabel()
        body.addWidget(self.latest_status)
        self.receipts = QTreeWidget()
        self.receipts.setAccessibleName('本会话已留存的工具回执')
        self.receipts.setHeaderLabels(('本会话工具', '回执状态', '证据编号'))
        self.receipts.setRootIsDecorated(False)
        self.receipts.setUniformRowHeights(True)
        self.receipts.setMaximumHeight(self.fontMetrics().lineSpacing() * 6)
        self.receipts.hide()
        body.addWidget(self.receipts)
        pages = QHBoxLayout()
        self.older = button('更早消息', lambda: self._submit('ai_chat_page', self.view.selected, self.view.next_cursor))
        self.latest = button('最新消息', lambda: self._submit('ai_chat_page', self.view.selected, None))
        pages.addWidget(self.older)
        pages.addWidget(self.latest)
        pages.addStretch()
        body.addLayout(pages)
        self.transcript = AiChatTranscript()
        self.transcript.setObjectName('AiTranscript')
        body.addWidget(self.transcript, 1)
        self.approval_link = button('', self._raise_review)
        self.approval_link.hide()
        body.addWidget(self.approval_link)
        self.usage = label('', 'muted')
        self.usage.setTextFormat(Qt.TextFormat.PlainText)
        self.usage.setWordWrap(True)
        body.addWidget(self.usage)
        self.composer = AiChatComposer()
        self.composer.send_requested.connect(self._send)
        self.composer.setPlaceholderText('输入问题')
        self.composer.setMaximumHeight(self.composer.fontMetrics().lineSpacing() * 5)
        body.addWidget(self.composer)
        actions = QHBoxLayout()
        actions.addStretch()
        self.stop_button = button('停止本轮回复', self._stop)
        self.stop_button.setToolTip('停止当前请求。独立运行的业务任务继续执行。')
        self.send_button = button('发送', self._send, 'primary')
        actions.addWidget(self.stop_button)
        actions.addWidget(self.send_button)
        body.addLayout(actions)
        splitter.addWidget(content)
        self.details = QScrollArea()
        self.details.setObjectName('AiDetails')
        self.details.setWidgetResizable(True)
        self.details.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        detail_content = QWidget()
        detail_content.setObjectName('AiSessions')
        stack = QVBoxLayout(detail_content)
        stack.setContentsMargins(4, 8, 4, 8)
        self.scope_info = self._detail_card(stack, '目标上下文')
        self.request_info = self._detail_card(stack, '当前请求')
        self.evidence_info = self._detail_card(stack, '证据与报告')
        self.detail_menu = QToolButton()
        self.detail_menu.setText('会话操作')
        self.detail_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.detail_menu.setMenu(self.session_menu)
        stack.addWidget(self.detail_menu)
        stack.addStretch()
        self.details.setWidget(detail_content)
        splitter.addWidget(self.details)
        splitter.setSizes((215, 700, 275))
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)
        self.detail_toggle = button('任务详情', self._toggle_details)
        self.detail_toggle.setCheckable(True)
        header.addWidget(self.detail_toggle)
        self.feedback = ReviewFeedback(role='muted')
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        self.set_busy(True)
        self.composer.textChanged.connect(self._sync)
        self._reflow()

    @staticmethod
    def _detail_card(stack, title):
        panel = card()
        form = QVBoxLayout(panel)
        form.addWidget(label(title, 'section'))
        value = label('', 'muted')
        value.setTextFormat(Qt.TextFormat.PlainText)
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        value.setWordWrap(True)
        value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        form.addWidget(value)
        stack.addWidget(panel)
        return value

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'detail_toggle'):
            self._reflow()

    def _toggle_details(self):
        if self._wide:
            self._wide_details = not self._wide_details
        else:
            self._compact_details = not self._compact_details
        self._reflow()

    def _reflow(self):
        wide = self.width() >= 1050
        if self._wide != wide:
            self._compact_details = False
            self._wide = wide
        details = self._wide_details if wide else self._compact_details
        self.conversation.setVisible(wide or not details)
        self.side.setVisible(wide or not details)
        self.details.setVisible(details)
        self.detail_toggle.setChecked(details)
        self.detail_toggle.setText(('收起详情' if wide else '返回对话') if details else '任务详情')

    def _raise_review(self):
        if self.review_dialog is not None:
            self.review_dialog.showNormal()
            self.review_dialog.raise_()
            self.review_dialog.activateWindow()

    def _submit(self, operation, *args):
        if not self.busy:
            self.action_requested.emit(operation, args)

    def _sync(self):
        view = self.view
        usable = view is not None and not self.busy
        writable = bool(usable and view.selected and view.writable)
        self.new_button.setEnabled(usable)
        self.manage_button.setEnabled(usable)
        self.sessions.setEnabled(usable)
        self.progress_action.setEnabled(bool(usable and view.selected))
        self.permission_action.setEnabled(bool(usable and view.selected))
        self.review_action.setEnabled(bool(usable and view.selected))
        self.detail_menu.setEnabled(bool(usable and view.selected))
        self.import_action.setEnabled(writable and not view.running)
        self.delete_action.setEnabled(bool(usable and view.selected and not view.running))
        text = self.composer.toPlainText().strip()
        empty_session = usable and not view.selected
        self.composer.setEnabled(writable or empty_session)
        self.send_button.setEnabled((empty_session and is_model_identity_question(text)) or
                                    (writable and not view.routing and (view.pc_diagnosis or not view.running) and bool(text)))
        self.stop_button.setEnabled(self.local_evidence_pending or (writable and view.running))
        self.older.setEnabled(bool(usable and view.next_cursor))
        self.latest.setEnabled(bool(usable and view.selected))

    def set_busy(self, busy):
        self.busy = busy
        if self.manager is not None:
            self.manager.set_busy(busy)
        self._sync()

    def set_local_evidence_pending(self, pending):
        self.local_evidence_pending = pending
        self.set_busy(pending)

    def _stop(self):
        if self.local_evidence_pending:
            self.action_requested.emit('ai_chat_cancel_local_evidence', (self.view.selected,))
        else:
            self._submit('ai_chat_stop', self.view.selected)

    def _manage(self):
        if self.manager is None:
            self.manager = AiSessionManagerDialog(self.project_name, self)
            self.manager.action_requested.connect(lambda operation, args: self._submit(operation, *args))
            self.manager.finished.connect(lambda _: setattr(self, 'manager', None))
            self.manager.show_view(self.view)
        self.manager.showNormal()
        self.manager.raise_()
        self._submit('ai_chat_manage')

    def _select(self, item, _previous):
        if item is not None:
            identifier = item.data(Qt.ItemDataRole.UserRole)
            if self.view is None or self.view.selected != identifier:
                self._submit('ai_chat_select', identifier)

    def _menu(self, point):
        item = self.sessions.itemAt(point)
        if not self.busy and item and item.data(Qt.ItemDataRole.UserRole) == self.view.selected:
            self.import_action.setEnabled(self.view.writable and not self.view.running)
            self.delete_action.setEnabled(not self.view.running)
            self.session_menu.popup(self.sessions.viewport().mapToGlobal(point))

    def _rename(self):
        row = self._selected_row()
        name, accepted = QInputDialog.getText(self, '重命名会话', '会话名称', text=row.title)
        if accepted and name.strip():
            self._submit('ai_chat_rename', row.identifier, name)

    def _delete(self):
        row = self._selected_row()
        answer = QMessageBox.question(self, '永久删除会话',
            f'删除「{row.title}」的消息、上下文及留存证据？原始文件、诊断报告和案例保留。',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self._submit('ai_chat_delete', row.identifier)

    def _selected_row(self):
        return next(row for row in self.view.sessions if row.identifier == self.view.selected)

    def _import(self):
        identifier = self.view.selected
        path, _ = QFileDialog.getOpenFileName(self, '导入排障文本材料', '', '文本日志 (*.txt *.log *.csv *.json *.md)')
        if path:
            self._submit('ai_chat_import', identifier, path)

    def _send(self):
        if self.send_button.isEnabled():
            self._submit('ai_chat_send', self.view.selected, self.composer.toPlainText())

    def show_local_evidence(self, question, answer, activity, target=None):
        stamp = timestamp()
        self.local_evidence = (ChatMessageView('user', question, stamp, 'text'),
                               ChatMessageView('assistant', answer, stamp, 'local_evidence'))
        self.local_activity = activity
        self.local_target = target
        self._show_transcript()
        self._show_activity()

    def clear_local_evidence(self):
        self.local_evidence = ()
        self.local_activity = None
        self.local_target = None

    def _show_activity(self):
        activity = self.local_activity if self.local_evidence else self.view.activity
        if activity is not None and activity.session_id == self.view.selected:
            status = activity.status_message()
            detail = '\n'.join(part for part in (f'类型 · {activity.source_label}', f'状态 · {activity.state_label}',
                '编号 · ' + activity.request_id if activity.request_id else '', activity.detail) if part)
            recent = self.view.latest_status
            if activity.source != 'local_evidence' and recent is not None and recent.kind == 'error':
                status = ChatMessageView(status.role, status.text + '\n会话最近错误：' + recent.text, status.created, status.kind)
        else:
            status = self.view.latest_status
            detail = status.text if status else '暂无请求回执'
        self.latest_status.show_status(status)
        self.request_info.setText(detail)
        if self.local_evidence and self.local_target:
            target = self.local_target
            evidence = f'本地观测 · CH{target.channel:02d} · {target.dut_id}\n任务 · {target.job_id}\n批次 · {target.run_id}'
        else:
            evidence = '\n'.join(part for part in (
                '会话批次 · ' + self.view.source_run if self.view.source_run else '',
                '关联报告 · ' + self.view.source_report if self.view.source_report else '') if part)
        self.evidence_info.setText(evidence or '暂无关联批次或报告')

    def _show_transcript(self):
        view = self.view
        self.transcript.show_messages(view.selected, view.messages + self.local_evidence, view.draft)
        self.usage.setText('本条为本地证据查询' if self.local_evidence else view.context)

    def accepts_view(self, view):
        prior = self.view
        return not (prior is not None and view.snapshot_generation and prior.snapshot_generation
                    and view.snapshot_generation < prior.snapshot_generation)

    def show_view(self, view):
        from dataclasses import asdict
        prior = self.view
        if not self.accepts_view(view):
            return
        self.view = view
        if self.monitor_dialog is not None and view.monitor_status is not None:
            self.monitor_dialog.update_status(asdict(view.monitor_status))
        if (view.retry_input and prior is not None and prior.selected == view.selected
                and prior.retry_input != view.retry_input and not self.composer.toPlainText()):
            self.composer.setPlainText(view.retry_input)
        if self.review_dialog is not None and prior.selected != view.selected:
            self.review_dialog.close()
        if self.progress_dialog is not None and prior.selected != view.selected:
            self.progress_dialog.close()
        if view.deleted is not None and prior is not None and prior.selected != view.selected:
            self.composer.clear()
        if self.manager is not None:
            self.manager.show_view(view)
        if prior is None or (prior.sessions, prior.selected) != (view.sessions, view.selected):
            with QSignalBlocker(self.sessions):
                self.sessions.clear()
                for row in view.sessions:
                    item = QListWidgetItem(f'{row.title}\n{row.target} · {row.status}')
                    item.setData(Qt.ItemDataRole.UserRole, row.identifier)
                    item.setToolTip('<qt>' + escape(' · '.join(value for value in (row.title, row.model, row.origin) if value)) + '</qt>')
                    self.sessions.addItem(item)
                    if row.identifier == view.selected:
                        self.sessions.setCurrentItem(item)
        if prior is not None and prior.selected != view.selected:
            self.clear_local_evidence()
        if prior is None or (prior.selected, prior.receipts) != (view.selected, view.receipts):
            self.receipts.clear()
            for receipt in view.receipts:
                item = QTreeWidgetItem((receipt.tool, '失败或受阻' if receipt.failed else '已回执', receipt.evidence_id))
                item.setIcon(1, semantic_icon('error', V13_PALETTE.error.symbol) if receipt.failed else
                                semantic_icon('queue', V13_PALETTE.info))
                for column in range(3):
                    item.setToolTip(column, '<qt>' + escape(item.text(column)) + '</qt>')
                self.receipts.addTopLevelItem(item)
            self.receipts.setVisible(bool(view.receipts))
        self._show_transcript()
        self._show_activity()
        if view.selected:
            row = self._selected_row()
            suffix = ' · 仅分析留存材料' if view.history_analysis else ('' if view.writable else ' · 仅查看历史')
            if view.passive_serial:
                suffix = ' · 可读取已打开串口'
            if view.pc_diagnosis:
                suffix = ' · 连续诊断（只读取证）'
            status = '正在识别会话目标' if view.routing and view.running else row.status
            self.status.setText(f'{row.target} · 会话配置：{row.model} · {status}' + suffix)
            self.thread_title.setText(row.title)
            self.thread_title.setAccessibleName(row.title)
            self.thread_title.setToolTip('<qt>' + escape(row.title) + '</qt>')
            self.scope_info.setText('\n'.join(part for part in (
                self.project_name, row.target, '模型 · ' + row.model if row.model else '',
                '来源 · ' + row.origin if row.origin else '', suffix.strip(' ·')) if part))
        else:
            self.status.setText('请选择会话或新建普通问答')
            self.thread_title.setText('会话')
            self.thread_title.setAccessibleName('会话')
            self.thread_title.setToolTip('')
            self.scope_info.setText(self.project_name)
        self.composer.setPlaceholderText('输入关于留存材料的问题' if view.history_analysis else '输入问题')
        self._sync()

    def show_progress(self, identifier, text):
        self.show_session_details(identifier, '连续诊断进展', text)

    def show_permissions(self, identifier, preferred, current, enabled, passive_serial=False):
        collection = '可用' if enabled else '不可用'
        if passive_serial:
            collection = '仅可读取已打开的本项目串口'
        self.show_session_details(identifier, '会话权限',
            f'保存的权限偏好：{preferred}\n当前权限模式：{current}\n本会话实时取证：{collection}')

    def show_session_details(self, identifier, title, text):
        if self.view is None or identifier != self.view.selected:
            return
        dialog = self.progress_dialog
        if dialog is None:
            dialog = self.progress_dialog = QDialog(self)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            available = self.screen().availableGeometry()
            dialog.resize(min(760, int(available.width() * .94)), min(480, int(available.height() * .9)))
            layout = QVBoxLayout(dialog)
            self.progress_text = QPlainTextEdit(dialog)
            self.progress_text.setReadOnly(True)
            layout.addWidget(self.progress_text)
            layout.addWidget(button('关闭', dialog.close))
            dialog.finished.connect(self._progress_closed)
        dialog.setWindowTitle(title + ' · ' + self._selected_row().title)
        self.progress_text.setPlainText(text)
        dialog.showNormal()
        dialog.raise_()

    def _progress_closed(self):
        self.progress_dialog = None
        self.progress_text = None

    def show_monitor(self, view):
        from src.ui.qt.ai_monitor_dialog import AiMonitorDialog
        if self.monitor_dialog is not None:
            self.monitor_dialog.close()
        panel = self.monitor_dialog = AiMonitorDialog(view, self)
        panel.requested.connect(lambda operation, args: self._submit(operation, *args))
        panel.finished.connect(lambda _: setattr(self, 'monitor_dialog', None))
        panel.show()

    def review_action_result(self, identifier, action, *, monitor=False):
        if not monitor and (self.view is None or identifier != self.view.selected):
            return
        if self.review_dialog is not None:
            self.review_dialog.close()
        if not action:
            self.feedback.setText('监控没有待确认操作' if monitor else '当前会话没有待确认操作')
            return
        from src.models.ai_session_scope import target_label
        target = action.get('target') or {}
        target_text = (f"通道{target['channel']} · {target['vlan']} · {target['port']} · "
                       f"{target['bind_ip']} → {target['host']}:{target['telnet_port']}" if target else target_label(action))
        text = (f"目标：{target_text}\n操作：{action['name']}\n编号：{action['id']}\n"
                f"原因：{action['assessment']['reason']}\n指纹：{action['fingerprint']}\n\n实际参数\n"
                + json.dumps(action['params'], ensure_ascii=False, indent=2))
        if action.get('preview'):
            text += '\n\n文件差异\n' + json.dumps(action['preview'], ensure_ascii=False, indent=2)
        review = self.review_dialog = QDialog(self)
        def dismissed():
            if self.review_dialog is review:
                self.review_dialog = None
                self.approval_link.hide()
        review.finished.connect(dismissed)
        review.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        review.setWindowTitle('确认监控操作 · ' + self.project_name if monitor else '确认 AI 具体操作 · ' + self._selected_row().title)
        layout = QVBoxLayout(review)
        layout.addWidget(label('等待人工确认', 'title'))
        content = QPlainTextEdit()
        content.setReadOnly(True)
        content.setPlainText(text)
        layout.addWidget(content)
        def decide(approved):
            review.close()
            if monitor:
                self._submit('ai_chat_monitor_decide', action['id'], action['fingerprint'], approved)
            elif self.view and identifier == self.view.selected:
                self._submit('ai_chat_decide', identifier, action['id'], action['fingerprint'], approved)
        actions = QHBoxLayout()
        for title, callback in (('批准本次操作', lambda: decide(True)), ('拒绝', lambda: decide(False)),
                                ('关闭', review.close)):
            control = button(title, callback)
            control.setAutoDefault(False)
            actions.addWidget(control)
            if title == '拒绝':
                control.setFocus()
        layout.addLayout(actions)
        available = self.screen().availableGeometry()
        review.resize(min(800, int(available.width() * .94)), min(530, int(available.height() * .90)))
        if not monitor:
            self.approval_link.setText('等待人工确认 · ' + str(action['name']) + '…')
            self.approval_link.show()
        review.show()

    def show_evidence(self, rows):
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle('当前会话留存证据')
        available = self.screen().availableGeometry()
        dialog.resize(min(720, int(available.width() * .94)), min(480, int(available.height() * .90)))
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText('\n\n'.join(f'{source} · {timing}\n{content}' for source, timing, content in rows) or '暂无留存证据')
        layout.addWidget(text)
        layout.addWidget(button('关闭', dialog.close))
        dialog.show()
