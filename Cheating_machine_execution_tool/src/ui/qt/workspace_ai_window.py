"""One modeless window for all local conversation views."""
from html import escape

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QStackedWidget, QVBoxLayout
from src.ui.qt.showcase_components import PinnableDialog, apply_window_pin


class WorkspaceAiWindow(PinnableDialog):
    window_state_changed = Signal(str)

    def __init__(self, parent):
        # An owned Windows dialog does not get its own taskbar entry.
        super().__init__()
        parent.destroyed.connect(self.deleteLater)
        self.setWindowTitle('DUTPilot AI 助手')
        self._project_names = {}
        available = parent.screen().availableGeometry()
        self.resize(min(1320, int(available.width() * .94)), min(800, int(available.height() * .90)))
        self.pin_action = QAction('窗口置顶', self)
        self.pin_action.setCheckable(True)
        self.pin_action.triggered.connect(self._set_pinned, Qt.ConnectionType.QueuedConnection)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.add_caption(layout, self.pin_action)
        self.stack = QStackedWidget()
        self.stack.currentChanged.connect(self._sync_project_title)
        layout.addWidget(self.stack)
        self._sync_project_title()

    def update_project_names(self, projects):
        self._project_names = dict(projects)
        self._sync_project_title()

    def current_project_id(self):
        panel = self.stack.currentWidget()
        if panel is None:
            return ''
        if panel.project_id:
            return panel.project_id
        view = panel.view
        project = (view.workspace_project_id or (view.setup_view or {}).get('project', '')) if view else ''
        return project if project in self._project_names else ''

    def _sync_project_title(self, _index=None):
        panel = self.stack.currentWidget()
        project = self.current_project_id()
        title = 'DUTPilot AI 助手'
        if project:
            title += ' · ' + self._project_names.get(project, panel.project_name)
        if self.windowTitle() != title:
            self.setWindowTitle(title)
        tooltip = '<qt>' + escape(title) + '</qt>'
        if self.caption_title.toolTip() != tooltip:
            self.caption_title.setToolTip(tooltip)
        if panel is not None:
            panel.header.set_caption(title)

    def add_panel(self, panel):
        panel.setParent(self.stack, Qt.WindowType.Widget)
        self.stack.addWidget(panel)

    def activate(self, panel, *, reveal=True):
        previous = self.stack.currentWidget()
        keep_typing = not reveal and previous is not None and previous is not panel and previous.composer.hasFocus()
        self.stack.setCurrentWidget(panel)
        if keep_typing and panel.composer.isEnabled():
            panel.composer.setFocus()
        if reveal:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _set_pinned(self, pinned):
        if apply_window_pin(self, pinned):
            self.window_state_changed.emit('已置顶' if pinned else '已取消置顶')
        else:
            self.window_state_changed.emit('窗口置顶失败' if pinned else '取消窗口置顶失败')

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            was_minimized = bool(event.oldState() & Qt.WindowState.WindowMinimized)
            if was_minimized != self.isMinimized():
                self.window_state_changed.emit('已最小化' if self.isMinimized() else '已恢复窗口')
