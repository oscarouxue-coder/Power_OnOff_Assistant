"""Shared Qt status feedback and navigation to fields requiring operator review."""
from collections import deque
from contextlib import contextmanager
from functools import cached_property
from html import escape

from shiboken6 import isValid
from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QMessageBox, QScrollArea, QSizePolicy, QStackedWidget,
                               QStatusBar, QStyle, QStyleOption, QTabWidget, QWidget)

from src.ui.qt.project_warning import ProjectWarning
from src.ui.qt.theme import V13_PALETTE, button, label
from src.ui.qt.showcase_components import STATUS_STYLES, StatusStyle, semantic_icon


class WarningQueue(QObject):
    """Present one receipt at a time outside the workspace poll stack."""

    def __init__(self, workspace):
        super().__init__(workspace)
        self._pending = deque()
        self._recent = deque(maxlen=256)
        self._active = None
        self._depth = 0
        self._closing = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._present)
        workspace.closing_changed.connect(self._set_closing)

    @contextmanager
    def batch(self):
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1
            self._schedule()

    def enqueue(self, parent, title, message, review=None, *, request_id=0, project_file=False, occupied=False):
        if self._closing:
            return
        # Adapter IDs are positive and unique per workspace. Synthetic receipts
        # without a real request ID must never suppress independent operations.
        if request_id > 0:
            if request_id in self._recent:
                return
            self._recent.append(request_id)
        self._pending.append((parent, title, message, review, project_file, occupied))
        self._schedule()

    def _schedule(self):
        if self._pending and self._active is None and not self._depth and not self._timer.isActive():
            self._timer.start(0)

    def _present(self):
        if self._depth or self._active is not None:
            return
        while self._pending:
            parent, title, message, review, project_file, occupied = self._pending[0]
            if not isValid(parent) or not parent.isVisible():
                self._pending.popleft()
                continue
            if QApplication.activePopupWidget() is not None or parent.window().isMinimized():
                # Wait for the next poll after the menu closes or the window is restored.
                return
            modal = QApplication.activeModalWidget()
            if modal is not None and modal is not parent and not modal.isAncestorOf(parent):
                # The next workspace batch will retry after this confirmation.
                return
            self._pending.popleft()
            if project_file and not review:
                box = ProjectWarning(parent, title, message, occupied=occupied)
                go = None
            else:
                box, go = self._message_box(parent, title, message, review)
            self._active = (box, go, review)
            box.finished.connect(self._finished)
            box.destroyed.connect(self._destroyed)
            parent.installEventFilter(self)
            box.show()
            return

    @staticmethod
    def _message_box(parent, title, message, review):
        box = QMessageBox(QMessageBox.Icon.Warning, title, '', QMessageBox.StandardButton.Ok, parent)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(message)
        close = box.button(QMessageBox.StandardButton.Ok)
        close.setText('确定')
        box.setDefaultButton(close)
        box.setEscapeButton(close)
        go = box.addButton('前往确认', QMessageBox.ButtonRole.ActionRole) if review else None
        # Preserve the modality of static warning() and the review dialog's open().
        box.setWindowModality(Qt.WindowModality.WindowModal if review else Qt.WindowModality.ApplicationModal)
        return box, go

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.Type.Hide and not event.spontaneous() and self._active is not None:
            box = self._active[0]
            if isValid(box) and watched is box.parentWidget():
                box.reject()
        return False

    def _finished(self, _result):
        box, go, review = self._active
        parent = box.parentWidget()
        parent.removeEventFilter(self)
        selected = go is not None and box.clickedButton() is go
        box.destroyed.disconnect(self._destroyed)
        box.deleteLater()
        self._active = None
        self._schedule()
        if selected and not self._closing and parent.isVisible():
            review()

    def _destroyed(self):
        self._active = None
        self._schedule()

    def _set_closing(self, closing):
        self._closing = closing
        if closing:
            self._pending.clear()
            self._timer.stop()
            if self._active is not None:
                self._active[0].reject()


# Job snapshots and the presentation layer use different names for some states.
_FEEDBACK_STYLES = {
    **STATUS_STYLES,
    'info': StatusStyle('提示', *V13_PALETTE.information, 'info'),
    'required': StatusStyle('需要补填', *V13_PALETTE.error, 'warning'),
}
_JOB_STYLES = {
    'queued': 'waiting', 'succeeded': 'completed', 'success': 'completed',
    'failed': 'error', 'stop_requested': 'stopping', 'cancelled': 'stopped',
    'skipped': 'stopped', 'unknown': 'warning', 'unchecked': 'warning',
    'sending': 'running', 'recovery_required': 'warning', 'not_started': 'warning',
    'handed_off': 'accepted', 'cancelled_before_start': 'stopped',
}


class _FeedbackLabel(QLabel):
    def __init__(self, role):
        super().__init__()
        self._summary = ''
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        if role:
            self.setProperty('role', role)

    def setText(self, text):
        lines = (line for line in text.splitlines() if line.strip())
        self._summary = next(lines, '')
        if next(lines, None) is not None:
            self._summary = self._summary.rstrip() + '…'
        self._fit_text()

    def _fit_text(self):
        super().setText(self.fontMetrics().elidedText(
            self._summary, Qt.TextElideMode.ElideRight, self.contentsRect().width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_text()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit_text()


class FeedbackText(QWidget):
    """Display the supplied operation state alongside its plain-text receipt."""
    def __init__(self, text='', role='', *, state='info', multiline=False):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.status_icon = label('')
        self.status_icon.setFixedSize(16, 16)
        layout.addWidget(self.status_icon)
        if multiline:
            self.message = label('', role)
            self.message.setWordWrap(True)
        else:
            self.message = _FeedbackLabel(role)
        layout.addWidget(self.message, 1)
        self._text = ''
        self.state = None
        self._display(text, state)

    def _display(self, text, state):
        state = _JOB_STYLES.get(state, state) if text else ''
        if state != self.state:
            self.state = state
            style = _FEEDBACK_STYLES.get(state, _FEEDBACK_STYLES['info'])
            self.message.setProperty('requiredInput', state == 'required')
            self.message.setStyleSheet(f'color: {style.ink};' if state else '')
            self.status_icon.setVisible(bool(state))
            if state:
                self.status_icon.setPixmap(semantic_icon(style.icon, style.ink).pixmap(16, 16))
            else:
                self.status_icon.clear()
        if self._text != text:
            self._text = text
            self.message.setText(text)
            self.message.setAccessibleName(text)
            self.setToolTip(text)

    def setToolTip(self, text):
        # Qt guesses rich text in tooltips. Render device output and paths literally.
        plain_lines = '<br>'.join(escape(line) for line in text.splitlines())
        super().setToolTip('<qt>' + plain_lines + '</qt>' if text else '')

    def setText(self, text, *, state='info'):
        self._display(text, state)

    def show_required(self, text):
        self.setText(text, state='required')

    def show_result_error(self, result):
        self.setText(result.error, state='required' if getattr(result, 'input_required', False) else 'error')

    def text(self):
        return self._text

    def clear(self):
        self.setText('')


class ReviewFeedback(FeedbackText):
    def __init__(self, text='', role=''):
        super().__init__(text, role)
        layout = self.layout()
        self.review_button = button('前往确认', self._go)
        self.review_button.setAutoDefault(False)
        layout.addWidget(self.review_button)
        self.review_button.hide()
        self._review = None

    def _go(self):
        if self._review is not None:
            self._review()

    def show_review(self, message, review, *, required=False, state='warning'):
        self.setText(message, state='required' if required else state)
        self._review = review
        self.review_button.setVisible(review is not None)

    def setText(self, text, *, state='info'):
        if text != self.text() or _JOB_STYLES.get(state, state) != self.state:
            self._review = None
            self.review_button.hide()
        super().setText(text, state=state)

    def clear(self):
        self.show_review('', None)


class FeedbackStatusBar(QStatusBar):
    """Keep native message signals and timeout while rendering a semantic receipt."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.feedback = FeedbackText()
        self.feedback.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.addPermanentWidget(self.feedback, 1)
        self.feedback.hide()
        self.messageChanged.connect(self._sync_message)
        self._state = 'info'

    def showMessage(self, message, timeout=0, *, state='info'):
        self._state = state
        if message == self.currentMessage():
            self._sync_message(message)
        super().showMessage(message, timeout)

    def _sync_message(self, text):
        self.feedback.setText(text, state=self._state)
        self.feedback.setVisible(bool(text))

    def paintEvent(self, event):
        if not self.currentMessage():
            return super().paintEvent(event)
        # Qt normally draws the temporary text directly underneath the child widget.
        painter = QPainter(self)
        option = QStyleOption()
        option.initFrom(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelStatusBar, option, painter, self)
        painter.end()


def focus_widget(widget):
    if widget is None:
        return False
    # Select the enclosing page before scrolling or setting keyboard focus.
    parents = []
    child = widget
    while child.parentWidget() is not None:
        parent = child.parentWidget()
        parents.append((parent, child))
        child = parent
    for parent, child in reversed(parents):
        if isinstance(parent, QStackedWidget) and parent.indexOf(child) >= 0:
            tab = parent.parentWidget()
            if isinstance(tab, QTabWidget):
                tab.setCurrentIndex(tab.indexOf(child))
            else:
                parent.setCurrentWidget(child)
        elif isinstance(parent, QScrollArea) and parent.widget() is not None and parent.widget().isAncestorOf(widget):
            parent.ensureWidgetVisible(widget)
    widget.setFocus(Qt.FocusReason.OtherFocusReason)
    return True


class BlockerReview:
    def __init__(self, workspace):
        self.workspace = workspace
        self.pending = None
        self.waiting_for_editor = False
        self._status_button = None
        self._status_action = None

    @cached_property
    def warnings(self):
        # Navigation-only workspaces do not own a Qt controller or a poll loop.
        return WarningQueue(self.workspace)

    def action(self, result, identifier=''):
        target = getattr(result, 'review', None)
        if target is None:
            return None
        identifier = target.project_id or result.project_id or identifier
        if identifier in self.workspace.independent.identifiers:
            dialog = self.workspace.independent.window(identifier)
            if dialog is None:
                return None
            if target.page in ('channels', 'configuration', 'editor'):
                return lambda: self.workspace.independent.change(identifier, dialog)
            if target.page == 'inventory':
                return self.workspace.open_device_inventory
            if target.page in ('dut', 'parameter', 'upgrade', 'serial', 'onu', 'single_power'):
                return lambda: self._show_dialog(identifier, dialog, target)
            return None
        return lambda: self.open(identifier, target)

    def warning(self, result, title, parent=None, identifier=''):
        owner = parent or self.workspace.window
        # All three can return from a native file/directory picker into the
        # same workbench. Preserve separate dialogs for actionable reviews.
        project_file = (owner is self.workspace.window and
                        getattr(result, 'operation', '') in ('open', 'duplicate', 'import_legacy'))
        self.warnings.enqueue(owner, getattr(result, 'error_title', '') or title,
                              result.error, self.action(result, identifier), request_id=getattr(result, 'identifier', 0),
                              project_file=project_file, occupied=getattr(result, 'project_occupied', False))

    def inline(self, dialog, result, identifier=''):
        dialog.feedback.show_review(result.error, self.action(result, identifier),
                                    required=getattr(result, 'input_required', False), state='error')

    def status(self, message, identifier, target):
        bar = self.workspace.window.statusBar()
        if self._status_button is None:
            self._status_button = button('前往确认', self._go_from_status)
            bar.addPermanentWidget(self._status_button)
            bar.messageChanged.connect(self._clear_status_action)
        bar.showMessage(message, 8000, state='warning')
        self._status_action = (identifier, target)
        self._status_button.show()

    def _clear_status_action(self, _message):
        self._status_action = None
        self._status_button.hide()

    def _go_from_status(self):
        if self._status_action is not None:
            identifier, target = self._status_action
            self._clear_status_action('')
            self.open(identifier, target)

    def _report(self, identifier, message, *, level='INFO'):
        workspace = self.workspace
        workspace.window.statusBar().showMessage(message, 7000, state='warning' if level == 'WARN' else 'info')
        workspace.adapter.record_review(identifier, message, level)

    def _unavailable(self, identifier):
        self._report(identifier, '无法定位需要确认的内容，请核对当前项目与任务状态', level='WARN')

    def open(self, identifier, target):
        workspace = self.workspace
        window = workspace.window
        self.pending = None
        self.waiting_for_editor = False
        if workspace.closing or not workspace.ready:
            self._unavailable(identifier)
            return
        if identifier:
            if not any(project.project_id == identifier for project in window.projects):
                self._unavailable(identifier)
                return
            window.select_project(identifier)
            if window.selected_project != identifier:
                self._unavailable(identifier)
                return
        page = target.page
        if page in ('project', 'log', 'inventory'):
            if not self._show_workspace_page(identifier, target):
                self._unavailable(identifier)
            else:
                self._report(identifier, '已定位需要确认的内容')
            return
        if page in ('editor', 'channels', 'configuration'):
            editor = workspace.configuration_editors.get(identifier)
            if page == 'editor':
                self._show_dialog(identifier, editor, target)
                return
            if editor is not None:
                if editor.editor_kind == page:
                    self._show_dialog(identifier, editor, target)
                    return
                self.pending = (identifier, target)
                self.waiting_for_editor = True
                editor.showNormal()
                editor.raise_()
                editor.activateWindow()
                message = '请先处理当前配置窗口中的修改，窗口关闭后将打开需要核对的配置'
                editor.feedback.setText(message, state='warning')
                self._report(identifier, message)
                return
            project = workspace._current()
            if project is None or not project.can_configure:
                self._unavailable(identifier)
                return
            self.pending = (identifier, target)
            workspace._open_editor(page)
            if identifier not in workspace._configuration_pending:
                self.pending = None
                self._unavailable(identifier)
            return
        dialogs = {
            'serial': workspace.serial_windows,
            'upgrade': workspace.upgrade_windows,
            'dut': workspace.dut_windows,
            'parameter': workspace.parameter_writer.windows,
            'onu': workspace.onu_query.windows,
            'pipeline': workspace.pipeline_windows,
            'model': workspace.model_settings.windows,
        }
        dialog = dialogs.get(page, {}).get('' if page == 'model' else identifier)
        if page == 'wizard':
            dialog = workspace.project_wizard.dialog
            if dialog is not None and dialog.project_id != identifier:
                self._unavailable(identifier)
                return
        elif page == 'single_power':
            dialog = workspace.power_windows.get(identifier)
            if dialog is not None and dialog.project_id != identifier:
                self._unavailable(identifier)
                return
        elif page == 'platform':
            dialog = workspace.platform_configuration_dialog
            if dialog is not None and (dialog.project_id != identifier or dialog.kind != target.reference):
                self._unavailable(identifier)
                return
        elif page == 'extensions':
            dialog = workspace.extensions_dialog
            if dialog is not None and dialog.project_id != identifier:
                self._unavailable(identifier)
                return
        if dialog is not None:
            self._show_dialog(identifier, dialog, target)
            return
        openers = {
            'wizard': workspace.open_project_setup,
            'serial': workspace.open_serial,
            'upgrade': workspace.open_upgrade,
            'dut': workspace.open_dut,
            'parameter': workspace.parameter_writer.open,
            'onu': workspace.onu_query.open,
            'pipeline': workspace.open_pipeline,
            'single_power': workspace.open_single_power,
            'model': workspace.model_settings.open_for_current,
        }
        opener = openers.get(page)
        if opener is None or not identifier:
            self._unavailable(identifier)
            return
        self.pending = (identifier, target)
        opener()
        if page == 'pipeline':
            self.finish(identifier, page, workspace.pipeline_windows.get(identifier))

    def _show_workspace_page(self, identifier, target):
        workspace = self.workspace
        window = workspace.window
        if target.page == 'inventory':
            workspace.open_device_inventory(refresh_initial=False)
            dialog = workspace.device_inventory_dialog
            return bool(dialog and dialog.focus_resource(target.reference))
        if target.page == 'log':
            if not identifier:
                window.show_dashboard()
            logs = window.logs
            if not logs.expanded:
                logs.toggle_expanded()
            if not identifier and logs.project_filter is not None:
                logs.project_filter.setCurrentIndex(0)
            index = logs.scope.findData(target.channels[0] if target.channels else 'project')
            if index >= 0:
                logs.scope.setCurrentIndex(index)
            if target.reference:
                logs.level.setCurrentIndex(0)
                logs.search.setText(target.reference)
            return focus_widget(logs.text)
        if not identifier:
            return False
        if target.field == 'save':
            button = workspace.project_menu_button
            anchor = button if button.isVisible() else window.navigation.viewport()
            workspace._sync_actions()
            workspace.menu.popup(anchor.mapToGlobal(QPoint(0, anchor.height() if anchor is button else 0)))
            workspace.menu.setActiveAction(workspace.save_action)
            return True
        if target.field == 'task':
            return focus_widget(window.detail.stop_button if window.detail.stop_button.isEnabled() else window.detail.state)
        if target.field == 'channel' and target.channels:
            number = target.channels[0]
            if (window.detail.project is not None and
                    any(channel.number == number for channel in window.detail.project.channels)):
                window.detail.open_channel(number)
                return True
            return False
        if target.field == 'business':
            return focus_widget(window.detail.test_type_panel.table)
        return focus_widget(window.detail.start_button)

    def _show_dialog(self, identifier, dialog, target):
        if dialog is None:
            self._unavailable(identifier)
            return
        dialog.showNormal()
        dialog.raise_()
        dialog.activateWindow()
        if target.page == 'editor':
            located = focus_widget(dialog.close_button)
        elif hasattr(dialog, 'focus_review'):
            located = dialog.focus_review(target)
        else:
            located = focus_widget(getattr(dialog, target.field, None))
        if located:
            self._report(identifier, '已定位需要确认的内容')
        else:
            self._unavailable(identifier)

    def finish(self, identifier, page, dialog):
        if self.pending is None:
            return
        expected, target = self.pending
        if page == 'model' and not identifier:
            identifier = expected
        if expected != identifier or target.page != page or self.waiting_for_editor:
            return
        self.pending = None
        if self.workspace.closing or self.workspace.window.selected_project != identifier:
            return
        self._show_dialog(identifier, dialog, target)

    def editor_closed(self, identifier, succeeded):
        if self.pending is None or not self.waiting_for_editor or self.pending[0] != identifier:
            return
        _, target = self.pending
        self.pending = None
        self.waiting_for_editor = False
        if self.workspace.closing or self.workspace.window.selected_project != identifier:
            return
        if succeeded:
            self.open(identifier, target)
        else:
            self._unavailable(identifier)
