"""Project-bound local conversation, using the original persisted chat records."""
from html import escape
from datetime import datetime
from src.ui.qt.layout_preferences import SplitterLayout
from PySide6.QtCore import QEvent, QRect, QSize, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from src.models.ai_conversation import timestamp
from src.models.ai_session_scope import dut_label, dut_labels
from src.services.ai_chat_targets import selection_command
from src.models.ai_permissions import PERMISSION_LABELS
from src.models.qt_ai_chat import ChatContextUsageView, ChatMessageView, ChatOperationReview, is_model_identity_question
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout, QInputDialog, QListWidget, QListWidgetItem,
    QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QScrollArea, QSizePolicy, QSplitter, QToolButton, QTreeWidget,
    QStyle, QStyledItemDelegate, QVBoxLayout, QWidget)

from src.ui.qt.ai_session_manager_dialog import AiSessionManagerDialog, display_session_time
from src.ui.qt.ai_approval_card import AiApprovalCard
from src.ui.qt.ai_chat_transcript import AiChatComposer, AiChatStatusLabel, AiChatTranscript
from src.ui.qt.blocker_review import ReviewFeedback
from src.ui.qt.showcase_components import semantic_icon
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.table_sorting import SortableTreeItem
from src.ui.qt.theme import BACKGROUND, BORDER, HEADER, SURFACE, V13_PALETTE, button, card, label


SESSION_ROW_ROLE = int(Qt.ItemDataRole.UserRole) + 1


def session_list_parts(row):
    """Keep task receipts distinct from the conversation's continuability."""
    task, separator, terminal = row.job_label.rpartition(' · ')
    if not separator or terminal not in ('已完成', '失败', '已停止', '待核实', '已跳过'):
        task, terminal = row.job_label, ''
    status = '处理中' if row.busy else (row.status if row.status in ('失败，可继续', '上次中断，可继续') else terminal or row.status)
    detail = task or row.target
    if task and row.target and not task.startswith('DUT') and row.target != '普通问答':
        detail = ' · '.join((row.target, task))
    engine = 'ZCode' if row.engine == 'zcode' else '原生'
    return detail, status, ' · '.join(filter(None, (engine, row.model)))


def compact_session_time(value):
    full = display_session_time(value)
    try:
        stamp = datetime.fromisoformat(full)
    except ValueError:
        return full
    today = datetime.now().date()
    return stamp.strftime('%H:%M:%S' if stamp.date() == today else
                          '%m-%d %H:%M:%S' if stamp.year == today.year else '%Y-%m-%d %H:%M:%S')


class AiSessionListDelegate(QStyledItemDelegate):
    """Compact native list rows; text remains available to keyboard and accessibility APIs."""

    @staticmethod
    def fonts(option):
        title = QFont(option.font)
        title.setBold(True)
        if title.pointSizeF() > 0:
            title.setPointSizeF(title.pointSizeF() + 1)
        else:
            title.setPixelSize(title.pixelSize() + 1)
        return title, option.font

    def sizeHint(self, option, index):
        title, body = self.fonts(option)
        return QSize(0, QFontMetrics(title).height() + 2 * QFontMetrics(body).height() + 22)

    def paint(self, painter, option, index):
        row = index.data(SESSION_ROW_ROLE)
        if row is None:
            return super().paint(painter, option, index)
        palette = V13_PALETTE
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        rect = option.rect.adjusted(2, 1, -2, -2)
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(palette.selected_background if selected else palette.hover_background if hovered else palette.surface))
        painter.drawRoundedRect(rect, 5, 5)
        if selected:
            painter.setBrush(QColor(palette.brand))
            painter.drawRoundedRect(QRect(rect.left(), rect.top() + 6, 3, max(1, rect.height() - 12)), 1, 1)
        painter.setPen(QColor(palette.border))
        painter.drawLine(rect.left() + 8, option.rect.bottom(), rect.right() - 8, option.rect.bottom())

        x, y, width = rect.left() + 10, rect.top() + 5, max(0, rect.width() - 18)
        title_font, body_font = self.fonts(option)
        title_metrics, metrics = QFontMetrics(title_font), QFontMetrics(body_font)

        def draw(text, area, color, font, font_metrics, alignment=Qt.AlignmentFlag.AlignLeft):
            if area.width() > 0:
                painter.setFont(font)
                painter.setPen(QColor(color))
                painter.drawText(area, alignment | Qt.AlignmentFlag.AlignVCenter,
                                 font_metrics.elidedText(text, Qt.TextElideMode.ElideRight, area.width()))

        draw(row.title, QRect(x, y, width, title_metrics.height()), palette.selected if selected else palette.text,
             title_font, title_metrics)
        y += title_metrics.height() + 3
        detail, status, model = session_list_parts(row)
        colors = (palette.information if status == '处理中' else palette.success if status == '已完成' else
                  palette.error if status in ('失败', '失败，可继续') else palette.warning if status in
                  ('待核实', '上次中断，可继续') else palette.neutral)
        status_width = min(width, metrics.horizontalAdvance(status) + 15) if status else 0
        detail_width = max(0, width - status_width - (6 if status else 0))
        draw(detail, QRect(x, y, detail_width, metrics.height()), palette.text, body_font, metrics)
        if status_width > 0:
            sx = x + width - status_width
            painter.setBrush(QColor(colors.symbol))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRect(sx, y + (metrics.height() - 6) // 2, 6, 6))
            draw(status, QRect(sx + 10, y, max(0, status_width - 10), metrics.height()), colors.text, body_font, metrics)
        y += metrics.height() + 3
        stamp = compact_session_time(row.created)
        stamp_width = min(width, metrics.horizontalAdvance(stamp))
        draw(model, QRect(x, y, max(0, width - stamp_width - 6), metrics.height()), palette.muted, body_font, metrics)
        draw(stamp, QRect(x + width - stamp_width, y, stamp_width, metrics.height()), palette.muted,
             body_font, metrics, Qt.AlignmentFlag.AlignRight)
        painter.restore()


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
        self.authorization_input = None
        self.manager = None
        self.progress_dialog = None
        self.progress_text = None
        self.setWindowTitle('Ai助手 · ' + project.name)
        available = self.screen().availableGeometry()
        self.resize(min(1320, int(available.width() * .94)), min(800, int(available.height() * .90)))
        self.view = None
        self.input_drafts = {}
        self.pending_inputs = {}
        self.review_input = ''
        self.command_session = None
        self.command_entries = ()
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
            QWidget#AiHeader {{ background: {HEADER}; }}
            QWidget#AiHeader QLabel {{ color: white; }}
            QWidget#AiConversation {{ background: {SURFACE}; border-radius: 8px; }}
            QListWidget#AiSessionList, QTextEdit#AiTranscript {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 6px; }}
            QTreeWidget#AiReceipts {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 6px; }}
            QScrollArea#AiDetails {{ background: {BACKGROUND}; border: none; }}
            QToolButton#AiTargetButton, QToolButton#AiSessionActions {{
                background: {SURFACE}; color: {V13_PALETTE.text}; border: 1px solid #CDD6DE;
                border-radius: 6px; padding: 6px 24px 6px 12px; min-height: 20px;
            }}
            QToolButton#AiTargetButton {{
                background: {V13_PALETTE.hover_background}; color: {V13_PALETTE.selected};
                border-color: {V13_PALETTE.brand};
            }}
            QToolButton#AiTargetButton:enabled:hover, QToolButton#AiSessionActions:enabled:hover {{
                background: {V13_PALETTE.hover_background}; color: {V13_PALETTE.selected};
                border-color: {V13_PALETTE.brand};
            }}
            QToolButton#AiTargetButton:enabled:hover {{ background: {V13_PALETTE.selected_background}; }}
            QToolButton#AiTargetButton:enabled:pressed, QToolButton#AiSessionActions:enabled:pressed,
            QToolButton#AiTargetButton:enabled:open, QToolButton#AiSessionActions:enabled:open {{
                background: {V13_PALETTE.selected_background}; color: {V13_PALETTE.selected};
                border-color: {V13_PALETTE.selected};
            }}
            QToolButton#AiTargetButton:focus, QToolButton#AiSessionActions:focus {{
                border-color: {V13_PALETTE.info};
            }}
            QToolButton#AiTargetButton:disabled, QToolButton#AiSessionActions:disabled {{
                background: {BACKGROUND}; color: {V13_PALETTE.muted}; border-color: {BORDER};
            }}
            QToolButton#AiTargetButton::menu-indicator, QToolButton#AiSessionActions::menu-indicator {{
                subcontrol-origin: padding; subcontrol-position: right center;
                position: absolute; right: 8px; width: 10px; height: 10px;
            }}
        ''')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        top = QWidget()
        top.setObjectName('AiHeader')
        header = QHBoxLayout(top)
        header.setContentsMargins(16, 8, 12, 8)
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
        side_layout.setContentsMargins(12, 14, 12, 12)
        self.engine = QComboBox()
        self.engine.addItem('原生 Agent', 'native')
        self.engine.addItem('ZCode CLI', 'zcode')
        self.engine.setAccessibleName('新会话引擎')
        self.engine.setToolTip('新建会话使用的引擎')
        side_layout.addWidget(self.engine)
        self.new_button = QToolButton()
        self.new_button.setProperty('kind', 'primary')
        self.new_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.new_button.setText('新建会话')
        self.new_button.clicked.connect(lambda: self._new('ai_chat_new'))
        side_layout.addWidget(self.new_button)
        self.monitor_button = button('实时诊断与监控')
        self.monitor_button.clicked.connect(lambda: self._submit('ai_chat_monitor_settings'))
        side_layout.addWidget(self.monitor_button)
        self.monitor_status = label('', 'muted')
        self.monitor_status.setAccessibleName('自动监控任务状态')
        self.monitor_status.setWordWrap(True)
        side_layout.addWidget(self.monitor_status)
        self._show_monitor_status(None)
        side_layout.addWidget(label('AI 会话', 'section'))
        self.sessions = QListWidget()
        self.sessions.setObjectName('AiSessionList')
        self.sessions.setMinimumWidth(0)
        self.sessions.setAccessibleName('AI 会话')
        self.sessions.setItemDelegate(AiSessionListDelegate(self.sessions))
        self.sessions.setMouseTracking(True)
        self.sessions.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.sessions.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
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
        body.setContentsMargins(16, 12, 16, 10)
        self.thread_title = label('会话', 'title')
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
        self.receipts.setObjectName('AiReceipts')
        self.receipts.setAccessibleName('本会话已留存的工具回执')
        self.receipts.setHeaderLabels(('本会话工具', '回执状态', '证据编号'))
        self.receipts.setRootIsDecorated(False)
        resizable_columns(self.receipts, 'ai/receipts', ('tool', 'status', 'evidence'),
                          widths=(125, 105), stretch=(2,))
        self.receipts.setUniformRowHeights(True)
        self.receipts.setMaximumHeight(self.fontMetrics().lineSpacing() * 6)
        self.receipts.hide()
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
        body.addWidget(self.receipts)
        self.session_card = AiApprovalCard()
        self.monitor_card = AiApprovalCard(monitor=True)
        for approval_card in (self.session_card, self.monitor_card):
            approval_card.decided.connect(lambda operation, args: self._submit(operation, *args))
            body.addWidget(approval_card)
        self.composer = AiChatComposer()
        self.composer.send_requested.connect(self._send)
        self.composer.setPlaceholderText('输入问题')
        self.composer.setMaximumHeight(self.composer.fontMetrics().lineSpacing() * 5)
        body.addWidget(self.composer)
        self.commands = QListWidget()
        self.commands.setAccessibleName('匹配的聊天命令')
        self.commands.setMaximumHeight(self.composer.fontMetrics().lineSpacing() * 6)
        self.commands.itemClicked.connect(self._fill_command)
        self.commands.itemActivated.connect(self._fill_command)
        self.commands.hide()
        body.addWidget(self.commands)
        self.composer.installEventFilter(self)
        self.composer.textChanged.connect(self._match_commands)
        actions = QHBoxLayout()
        self.target_button = QToolButton()
        self.target_button.setObjectName('AiTargetButton')
        self.target_button.setAccessibleName('当前目标')
        self.target_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.target_menu = QMenu(self.target_button)
        self.target_menu.aboutToShow.connect(self._target_choices)
        self.target_button.setMenu(self.target_menu)
        actions.addWidget(self.target_button)
        actions.addStretch()
        self.permission_choice = QComboBox()
        self.permission_choice.setAccessibleName('本地聊天操作权限')
        self.permission_choice.setToolTip('选择权限并确认聊天诊断通道，无需启用监控')
        for mode, title in PERMISSION_LABELS.items():
            self.permission_choice.addItem(title, mode)
        self.permission_choice.activated.connect(self._change_permission)
        actions.addWidget(self.permission_choice)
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
        stack.setContentsMargins(12, 14, 12, 12)
        stack.setSpacing(12)
        self.scope_info = self._detail_card(stack, '目标上下文')
        usage_layout = self.scope_info.parentWidget().layout()
        self.usage = label('上下文用量未知', 'muted')
        self.usage.setTextFormat(Qt.TextFormat.PlainText)
        self.usage.setWordWrap(True)
        self.usage.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.usage_progress = QProgressBar()
        self.usage_progress.setAccessibleName('上下文占用比例')
        self.usage_progress.setRange(0, 10000)
        self.usage_progress.setTextVisible(False)
        self.usage_progress.setFixedHeight(8)
        self.usage_progress.hide()
        self.usage_value = label('', 'muted')
        self.usage_value.setTextFormat(Qt.TextFormat.PlainText)
        self.usage_value.setWordWrap(True)
        self.usage_value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.usage_value.hide()
        for widget in (self.usage, self.usage_progress, self.usage_value):
            usage_layout.addWidget(widget)
        self.evidence_info = self._detail_card(stack, '证据与报告')
        self.request_info = self._detail_card(stack, '当前请求')
        self.detail_menu = QToolButton()
        self.detail_menu.setObjectName('AiSessionActions')
        self.detail_menu.setText('会话操作')
        self.detail_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.detail_menu.setMenu(self.session_menu)
        stack.addWidget(self.detail_menu)
        stack.addStretch()
        self.details.setWidget(detail_content)
        splitter.addWidget(self.details)
        splitter.setSizes((250, 860, 310))
        SplitterLayout(splitter, 'ai/chat')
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
        form.setContentsMargins(14, 12, 14, 12)
        form.setSpacing(8)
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

    def _submit(self, operation, *args):
        if not self.busy:
            if operation == 'ai_chat_page' and args[1] is None and self.view.page_cursor is None:
                self.transcript.follow_latest()
            self.action_requested.emit(operation, args)

    def _new(self, operation):
        if self.engine.currentData() == 'native':
            self._submit(operation)
        else:
            self._submit(operation, 'zcode')

    def _target_choices(self):
        self.target_menu.clear()
        view = self.view
        for channel in sorted(set(view.target_choices) | set(view.selected_targets)):
            item = self.target_menu.addAction(dut_label(channel))
            item.setCheckable(True)
            item.setChecked(channel in view.selected_targets)
            item.triggered.connect(lambda checked, c=channel, v=view: self._toggle_target(v, c, checked))

    def _toggle_target(self, view, channel, checked):
        if self.view.selected != view.selected or self.view.selected_targets != view.selected_targets:
            return
        selected = set(view.selected_targets)
        if checked:
            selected.add(channel)
        else:
            selected.discard(channel)
        self._submit('ai_chat_targets', view.selected, tuple(sorted(selected)))

    def _change_permission(self, index):
        view = self.view
        if not view or self.busy:
            return
        mode = self.permission_choice.itemData(index)
        self.permission_choice.setCurrentIndex(self.permission_choice.findData(view.project_permission))
        self.permission_choice.setToolTip('本地聊天操作权限；点击当前档位可重新确认授权范围'
                                          if view.permission_revision else
                                          '聊天诊断尚未确认；选择权限并确认项目通道，无需启用监控')
        self._submit('ai_chat_set_permission', view.permission_revision, mode)

    def confirm_operator_action(self, review):
        if self.view is None or self.view.selected != review.session:
            return
        self.session_card.display_operator(review)

    def _sync(self):
        view = self.view
        usable = view is not None and not self.busy
        writable = bool(usable and view.selected and view.writable)
        self.new_button.setEnabled(usable)
        self.monitor_button.setEnabled(usable)
        self.target_button.setVisible(bool(view and view.writable and (view.target_choices or view.selected_targets)))
        self.target_button.setEnabled(writable)
        self.permission_choice.setEnabled(bool(usable and view.project_permission and self.monitor_dialog is None))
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
                                    (writable and bool(text) and (selection_command(text) is not None or
                                     (not view.routing and (view.pc_diagnosis or not view.running)))))
        self.stop_button.setEnabled(self.local_evidence_pending or (writable and view.running))
        self.older.setEnabled(bool(usable and view.next_cursor))
        self.latest.setEnabled(bool(usable and view.selected))

    def set_busy(self, busy):
        self.busy = busy
        self.session_card.setEnabled(not busy)
        self.monitor_card.setEnabled(not busy)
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
            self._submit('ai_chat_stop', self.view.selected, self.view.execution_id or self.view.selected)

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

    def eventFilter(self, obj, event):
        if (obj is getattr(self, 'composer', None) and event.type() == QEvent.Type.KeyPress
                and self.commands.isVisible() and event.key() == Qt.Key.Key_Down):
            self.commands.setFocus()
            self.commands.setCurrentRow(0)
            return True
        return super().eventFilter(obj, event)

    def _match_commands(self):
        text = self.composer.toPlainText()
        self.commands.hide()
        if not (self.view and self.view.operator_commands and not self.view.running and text.startswith('/')
                and not any(char.isspace() for char in text)):
            self.command_session = None
            return
        if self.command_session != self.view.selected:
            if self.busy:
                return
            self.command_session = self.view.selected
            self.command_entries = ()
            self._submit('ai_chat_commands', self.command_session)
            return
        self.commands.clear()
        needle = text[1:].casefold()
        for title, template in self.command_entries:
            if needle in (title + template).casefold():
                item = QListWidgetItem(title)
                item.setData(Qt.ItemDataRole.UserRole, template)
                self.commands.addItem(item)
        self.commands.setVisible(bool(self.commands.count()))

    def show_commands(self, session, entries):
        if self.view and self.view.selected == session == self.command_session:
            self.command_entries = entries
            self._match_commands()

    def _fill_command(self, item):
        template = item.data(Qt.ItemDataRole.UserRole)
        with QSignalBlocker(self.composer):
            self.composer.setPlainText(template)
        self._sync()
        cursor = self.composer.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        begin = template.find('<')
        end = template.find('>', begin)
        if 0 <= begin < end:
            cursor.setPosition(begin)
            cursor.setPosition(end + 1, cursor.MoveMode.KeepAnchor)
        self.composer.setTextCursor(cursor)
        self.commands.hide()
        self.composer.setFocus()

    def acknowledge_input(self, session, submitted):
        if self.view and self.view.selected == session:
            if self.composer.toPlainText() == submitted:
                self.composer.clear()
        elif self.input_drafts.get(session) == submitted:
            self.input_drafts.pop(session, None)

    def track_reply(self, submitted, view):
        if view.selected and (view.running or view.routing or any(
                row.identifier == view.selected and row.status == '失败，可继续' for row in view.sessions)):
            self.pending_inputs[view.selected] = submitted

    def _restore_failed_inputs(self, view):
        if not self.pending_inputs:
            return
        for row in view.sessions:
            if row.identifier not in self.pending_inputs or row.busy:
                continue
            session, submitted = self.pending_inputs.pop(row.identifier)
            if row.status != '失败，可继续':
                continue
            if session == view.selected:
                if not self.composer.toPlainText():
                    self.composer.setPlainText(submitted)
            elif not self.input_drafts.get(session):
                self.input_drafts[session] = submitted

    def _send(self):
        if self.send_button.isEnabled():
            self.transcript.follow_latest()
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
            evidence = f'本地观测 · DUT{target.channel:02d} · {target.dut_id}\n任务 · {target.job_id}\n批次 · {target.run_id}'
        else:
            evidence = '\n'.join(part for part in (
                '会话批次 · ' + self.view.source_run if self.view.source_run else '',
                '关联报告 · ' + self.view.source_report if self.view.source_report else '') if part)
        self.evidence_info.setText(evidence or '暂无关联批次或报告')

    def _show_transcript(self):
        view = self.view
        self.transcript.show_messages(view.selected, view.messages + self.local_evidence, view.draft, view.page_cursor)
        usage = (ChatContextUsageView('本条未调用模型', detail='本条为本地证据查询')
                 if self.local_evidence else view.context_usage or ChatContextUsageView(detail=view.context))
        self._show_context_usage(usage)

    def _show_context_usage(self, usage):
        percent = usage.basis_points
        approximate = '约 ' if usage.estimated else ''
        heading = usage.heading
        if percent is not None:
            heading += f' · {approximate}{percent // 100}.{percent % 100:02d}%'
        self.usage.setText(heading)
        self.usage_value.setVisible(usage.used is not None)
        if usage.used is not None:
            capacity = f'{usage.capacity:,}' if usage.capacity is not None else '上限未知'
            self.usage_value.setText(f'{approximate}{usage.used:,} / {capacity} Token')
        else:
            self.usage_value.clear()
        self.usage_progress.setVisible(percent is not None)
        if percent is not None:
            palette = V13_PALETTE
            color = palette.error.symbol if percent >= 9500 else palette.warning.symbol if percent >= 8000 else palette.brand
            if self.usage_progress.property('usageColor') != color:
                self.usage_progress.setProperty('usageColor', color)
                self.usage_progress.setStyleSheet(
                    f'QProgressBar {{ border: none; background: {palette.border}; border-radius: 4px; }}'
                    f'QProgressBar::chunk {{ background: {color}; border-radius: 4px; }}')
            self.usage_progress.setValue(min(percent, 10000))
        else:
            self.usage_progress.reset()
        tooltip = '<qt>' + escape(usage.detail or heading).replace('\n', '<br>') + '</qt>'
        for widget in (self.usage, self.usage_progress, self.usage_value):
            widget.setToolTip(tooltip)

    def accepts_view(self, view):
        prior = self.view
        return not (prior is not None and view.snapshot_generation and prior.snapshot_generation
                    and view.snapshot_generation < prior.snapshot_generation)

    def _show_monitor_status(self, status):
        palette = V13_PALETTE
        color = palette.neutral.text
        parts = []
        if status is None:
            state = '加载中'
        else:
            state = '已启用' if status.enabled else '未启用'
            for name, count in (('排队', status.queued), ('诊断中', status.running),
                                ('收尾中', status.cleaning), ('待批准', status.waiting_approval)):
                if count:
                    parts.append(f'{name} {count}')
            if status.waiting_approval or status.cleaning:
                color = palette.warning.text
            elif status.running or status.queued:
                color = palette.information.text
            elif status.enabled:
                color = palette.success.text
        title = f'实时诊断与监控（● {state}）'
        tasks = ' · '.join(parts)
        tooltip = '自动监控：' + ' · '.join([state, *parts])
        if self.monitor_button.text() == title and self.monitor_button.toolTip() == tooltip:
            return
        self.monitor_button.setText(title)
        self.monitor_button.setStyleSheet(f'QPushButton:enabled {{ color: {color}; }}')
        self.monitor_button.setToolTip(tooltip)
        self.monitor_status.setText(tasks)
        self.monitor_status.setStyleSheet(f'QLabel {{ color: {color}; }}')
        self.monitor_status.setToolTip(tooltip)
        self.monitor_status.setVisible(bool(tasks))

    def show_view(self, view):
        from dataclasses import asdict
        prior = self.view
        if not self.accepts_view(view):
            return
        self.view = view
        self._show_monitor_status(view.monitor_status)
        self.target_button.setText('当前目标：' + (dut_labels(view.selected_targets) or '无'))
        self.permission_choice.setCurrentIndex(self.permission_choice.findData(view.project_permission))
        self.permission_choice.setToolTip('本地聊天操作权限；点击当前档位可重新确认授权范围'
                                          if view.permission_revision else
                                          '聊天诊断尚未确认；选择权限并确认项目通道，无需启用监控')
        if view.decision_notice:
            self.feedback.setText(view.decision_notice)
        if prior is not None and prior.selected != view.selected:
            self.command_session = None
            self.commands.hide()
            self.input_drafts[prior.selected] = self.composer.toPlainText()
            self.composer.setPlainText(self.input_drafts.pop(view.selected, ''))
        if view.deleted is not None:
            live = {row.identifier for row in view.sessions}
            self.input_drafts = {sid: draft for sid, draft in self.input_drafts.items() if sid in live}
            self.pending_inputs = {sid: entry for sid, entry in self.pending_inputs.items() if sid in live and entry[0] in live}
        self._restore_failed_inputs(view)
        if self.monitor_dialog is not None and view.monitor_status is not None:
            self.monitor_dialog.update_status(asdict(view.monitor_status))
        if (view.retry_input and prior is not None and prior.selected == view.selected
                and prior.retry_input != view.retry_input and not self.composer.toPlainText()):
            self.composer.setPlainText(view.retry_input)
        if view.operator_review and not view.session_approval:
            self.session_card.display_operator(view.operator_review)
        else:
            self.session_card.display(view.selected, view.session_approval)
        self.monitor_card.display('', view.monitor_approval)
        if self.progress_dialog is not None and prior.selected != view.selected:
            self.progress_dialog.close()
        if self.manager is not None:
            self.manager.show_view(view)
        if prior is None or (prior.sessions, prior.selected) != (view.sessions, view.selected):
            with QSignalBlocker(self.sessions):
                scrollbar = self.sessions.verticalScrollBar()
                offset = scrollbar.value()
                same_order = (prior is not None and self.sessions.count() == len(view.sessions) and
                              tuple(r.identifier for r in prior.sessions) == tuple(r.identifier for r in view.sessions))
                if not same_order:
                    self.sessions.clear()
                for position, row in enumerate(view.sessions):
                    if same_order and prior.sessions[position] == row:
                        continue
                    detail, status, model = session_list_parts(row)
                    text = '\n'.join(part for part in (row.title, detail, status, model,
                                                      display_session_time(row.created)) if part)
                    item = self.sessions.item(position) if same_order else QListWidgetItem()
                    item.setText(text)
                    item.setData(Qt.ItemDataRole.UserRole, row.identifier)
                    item.setData(SESSION_ROW_ROLE, row)
                    item.setToolTip('<qt>' + escape(' · '.join(value for value in (
                        row.title, row.target, 'ZCode CLI' if row.engine == 'zcode' else '原生 Agent',
                        row.model, display_session_time(row.created), row.status, row.job_label, row.origin) if value)) + '</qt>')
                    if not same_order:
                        self.sessions.addItem(item)
                if not same_order or prior.selected != view.selected:
                    position = next((i for i, row in enumerate(view.sessions) if row.identifier == view.selected), -1)
                    self.sessions.setCurrentRow(position)
                    self.sessions.doItemsLayout()
                if prior is not None and prior.selected == view.selected:
                    scrollbar.setValue(offset)
        if prior is not None and prior.selected != view.selected:
            self.clear_local_evidence()
        if prior is None or (prior.selected, prior.receipts) != (view.selected, view.receipts):
            self.receipts.clear()
            for ordinal, receipt in enumerate(view.receipts):
                item = SortableTreeItem(ordinal, (receipt.tool, '失败或受阻' if receipt.failed else '已回执', receipt.evidence_id))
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
            elif row.target == '本机电脑' and view.writable and not view.history_analysis:
                suffix = ' · 常规排障'
            status = '正在识别会话目标' if view.routing and view.running else row.status
            engine = 'ZCode CLI' if row.engine == 'zcode' else '原生 Agent'
            target = '' if row.target == '普通问答' else row.target + ' · '
            self.status.setText(f'{target}{engine} · 会话配置：{row.model} · {status}' + suffix)
            self.thread_title.setText(row.title)
            self.thread_title.setAccessibleName(row.title)
            self.thread_title.setToolTip('<qt>' + escape(row.title) + '</qt>')
            self.scope_info.setText('\n'.join(part for part in (
                self.project_name, row.target if row.target != '普通问答' else '', '模型 · ' + row.model if row.model else '',
                '来源 · ' + row.origin if row.origin else '', suffix.strip(' ·')) if part))
        else:
            self.status.setText('请选择会话或新建会话')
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
            dialog.setProperty('layoutRole', 'ai/progress')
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

    def show_monitor(self, view, *, submitted=None):
        from src.ui.qt.ai_monitor_dialog import AiMonitorDialog
        if self.monitor_dialog is not None:
            self.monitor_dialog.close()
        panel = self.monitor_dialog = AiMonitorDialog(view, self)
        if submitted is not None:
            self.authorization_input = (view['token'], submitted)
            self.feedback.setText('等待聊天诊断授权确认')
            panel.setWindowModality(Qt.WindowModality.WindowModal)
        panel.requested.connect(lambda operation, args: self._submit(operation, *args))
        def closed(result):
            if self.authorization_input is not None and result == QDialog.DialogCode.Rejected:
                self._submit('ai_chat_cancel_authorization', self.authorization_input[0])
                self.feedback.setText('已取消授权，原消息仍可编辑或重新发送')
            self.authorization_input = None
            self.monitor_dialog = None
            self._sync()
        panel.finished.connect(closed)
        self._sync()
        panel.show()

    def review_action_result(self, identifier, action, *, monitor=False):
        if not monitor and (self.view is None or identifier != self.view.selected):
            return
        review = self.monitor_card if monitor else self.session_card
        if isinstance(action, ChatOperationReview):
            review.display_operator(action)
        else:
            review.display(identifier, action)
        if not action:
            self.feedback.setText('监控没有待确认操作' if monitor else '当前会话没有待确认操作')
        else:
            self._compact_details = False
            self._reflow()
            review.expand.setFocus()

    def show_evidence(self, rows):
        dialog = QDialog(self)
        dialog.setProperty('layoutRole', 'ai/evidence')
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
