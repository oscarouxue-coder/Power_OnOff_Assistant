"""Project file errors stay on the already exposed workbench surface."""
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QApplication, QGridLayout, QVBoxLayout, QWidget
from shiboken6 import isValid

from src.ui.qt.showcase_components import semantic_icon
from src.ui.qt.theme import V13_PALETTE, button, card, label


class ProjectWarning(QWidget):
    finished = Signal(int)

    def __init__(self, parent, title, message, *, occupied):
        super().__init__(parent)
        self._previous = parent.focusWidget()
        self._raising = False
        prefix = 'projectOccupied' if occupied else 'projectFileError'
        self.setObjectName(prefix + 'Overlay')
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        self.setGeometry(parent.rect())
        panel = card(self)
        panel.setObjectName(prefix + 'Card')
        panel.setFixedWidth(460)
        panel.setStyleSheet(f'QFrame#{prefix}Card {{ background: {V13_PALETTE.surface}; '
                            f'border: 1px solid {V13_PALETTE.border}; border-radius: 10px; }}')
        layout = QVBoxLayout(self)
        layout.addWidget(panel, 0, Qt.AlignmentFlag.AlignCenter)
        grid = QGridLayout(panel)
        grid.setContentsMargins(24, 22, 24, 20)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(16)
        icon = label('', parent=panel)
        icon.setPixmap(semantic_icon('warning', V13_PALETTE.warning.symbol).pixmap(26, 26))
        heading = label(title, 'title', panel)
        heading.setObjectName(prefix + 'Title')
        body = label(message, parent=panel)
        body.setObjectName(prefix + 'Body')
        body.setWordWrap(True)
        self.ok = button('确定', self.reject, 'primary', panel)
        self.ok.setObjectName(prefix + 'Ok')
        self.ok.setAccessibleDescription(title + '。' + message)
        self.ok.setMinimumWidth(88)
        grid.addWidget(icon, 0, 0)
        grid.addWidget(heading, 0, 1)
        grid.addWidget(body, 1, 1)
        grid.addWidget(self.ok, 2, 1, Qt.AlignmentFlag.AlignRight)
        grid.setColumnStretch(1, 1)

    def showEvent(self, event):
        super().showEvent(event)
        app = QApplication.instance()
        app.installEventFilter(self)
        self.parentWidget().raise_()
        self.parentWidget().activateWindow()
        self.ok.setFocus(Qt.FocusReason.OtherFocusReason)
        QTimer.singleShot(0, self._restore_focus)

    def paintEvent(self, event):
        shade = QColor(V13_PALETTE.text)
        shade.setAlpha(100)
        painter = QPainter(self)
        painter.fillRect(self.rect(), shade)
        painter.end()

    def eventFilter(self, watched, event):
        kind = event.type()
        host = self.parentWidget()
        if kind == QEvent.Type.Resize and watched is host:
            self.setGeometry(host.rect())
        modal = QApplication.activeModalWidget()
        if kind == QEvent.Type.WindowActivate and watched is host and modal is None and self.isVisible():
            self.ok.setFocus(Qt.FocusReason.OtherFocusReason)
        if kind == QEvent.Type.Hide and watched is not self and isValid(self) and self.isVisible():
            QTimer.singleShot(0, self._restore_focus)
        if not isinstance(watched, QWidget):
            return False
        if (kind == QEvent.Type.WindowActivate and watched.window() is not host
                and modal is None and not self._raising):
            self._raising = True
            try:
                host.raise_()
                host.activateWindow()
                self.ok.setFocus(Qt.FocusReason.OtherFocusReason)
            finally:
                self._raising = False
            event.accept()
            return True
        if kind not in (
                QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick,
                QEvent.Type.MouseMove, QEvent.Type.Wheel, QEvent.Type.ContextMenu, QEvent.Type.KeyPress,
                QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride, QEvent.Type.InputMethod,
                QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate, QEvent.Type.TouchEnd,
                QEvent.Type.TabletPress, QEvent.Type.TabletMove, QEvent.Type.TabletRelease,
                QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.DragLeave, QEvent.Type.Drop):
            return False
        if modal is not None and (watched is modal or modal.isAncestorOf(watched)):
            return False
        if watched is self or self.isAncestorOf(watched):
            if kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride):
                event.accept()
                if kind == QEvent.Type.KeyPress and not event.isAutoRepeat() and event.key() in (
                        Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape, Qt.Key.Key_Space):
                    self.reject()
                return True
            return False
        event.accept()
        if watched.window() is host and kind == QEvent.Type.KeyPress and not event.isAutoRepeat():
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape, Qt.Key.Key_Space):
                self.reject()
        return True

    def _restore_focus(self):
        if isValid(self) and self.isVisible() and QApplication.activeModalWidget() is None:
            self.ok.setFocus(Qt.FocusReason.OtherFocusReason)

    def reject(self):
        QApplication.instance().removeEventFilter(self)
        self.hide()
        previous = self._previous
        if (previous is not None and isValid(previous) and previous.isVisible()
                and previous.isEnabled() and previous.window() is self.parentWidget()):
            previous.setFocus(Qt.FocusReason.OtherFocusReason)
        self.finished.emit(0)
