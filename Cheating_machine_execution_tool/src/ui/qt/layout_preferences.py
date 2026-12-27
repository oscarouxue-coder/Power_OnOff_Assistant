"""User-selected proportions for Qt workspaces, dialogs and splitters."""
import ctypes
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QMainWindow, QWidget

from src.ui.qt.column_widths import ColumnWidthPreferences
from src.ui.qt.window_placement import restore_placement


def layout_store(owner):
    store = getattr(QApplication.instance(), 'dutpilot_layout', None)
    return store if store is not None else ColumnWidthPreferences(owner)


def window_key(window):
    role = window.property('layoutRole')
    if role:
        return 'windows/v1/' + role
    if isinstance(window, QInputDialog):
        owner = window.parentWidget()
        kind = 'choice' if window.comboBoxItems() else window.inputMode().name
        return f'windows/v1/prompts/{type(owner).__name__}/{kind}'
    if type(window).__module__.startswith('src.ui.qt.'):
        return 'windows/v1/' + type(window).__name__
    return ''


def window_ratios(window):
    store = getattr(QApplication.instance(), 'dutpilot_layout', None)
    ratios = store.ratios(window_key(window), 2) if store is not None else ()
    return ratios if all(0 < value <= 1 for value in ratios) else ()


def prepare_window_layout(window):
    if not window.isWindow() or not window_key(window) or window.property('layoutPrepared'):
        return
    ratios = window_ratios(window)
    if ratios:
        restore_placement(window, None, ratios=ratios)
    window.setProperty('layoutPrepared', True)


class WindowSizingEvents(QAbstractNativeEventFilter):
    """Capture a change of client size across a native Windows move/size loop."""
    def __init__(self, store):
        super().__init__()
        self.store = store
        self.initial_sizes = {}

    def nativeEventFilter(self, event_type, message):
        if bytes(event_type) != b'windows_generic_MSG':
            return False
        msg = wintypes.MSG.from_address(int(message))
        if msg.message == 0x0231:  # WM_ENTERSIZEMOVE
            window = QWidget.find(msg.hWnd)
            if (isinstance(window, (QDialog, QMainWindow)) and window.isWindow()
                    and not window.property('windowSizeOnClose') and window_key(window)):
                self.initial_sizes[msg.hWnd] = window.size()
        elif msg.message == 0x0232:  # WM_EXITSIZEMOVE
            initial = self.initial_sizes.pop(msg.hWnd, None)
            if initial is not None:
                window = QWidget.find(msg.hWnd)
                if (window is not None and initial != window.size() and not window.isMaximized()
                        and not window.isMinimized() and not window.isFullScreen()):
                    bounds = window.screen().availableGeometry()
                    if bounds.width() and bounds.height():
                        self.store.remember_ratios(window_key(window), (
                            min(1., window.width() / bounds.width()), min(1., window.height() / bounds.height())))
        elif msg.message == 0x0082:  # WM_NCDESTROY
            self.initial_sizes.pop(msg.hWnd, None)
        return False


class WindowLayoutEvents(QObject):
    def eventFilter(self, widget, event):
        if event.type() == QEvent.Type.Show and isinstance(widget, (QMainWindow, QDialog)):
            prepare_window_layout(widget)
        return False


def install_window_layout(app, store):
    app.dutpilot_layout = store
    store.window_events = WindowLayoutEvents(store)
    store.native_events = WindowSizingEvents(store)
    app.installEventFilter(store.window_events)
    app.installNativeEventFilter(store.native_events)


class SplitterLayout(QObject):
    """Keep separate proportions for the visible panes of a responsive splitter."""
    def __init__(self, splitter, role):
        super().__init__(splitter)
        self.splitter = splitter
        self.store = layout_store(self)
        self.role = role
        self.timer = QTimer(self, singleShot=True, interval=0)
        self.timer.timeout.connect(self.restore)
        splitter.splitterMoved.connect(self.remember)
        splitter.installEventFilter(self)
        for index in range(splitter.count()):
            splitter.widget(index).installEventFilter(self)

    def _visible(self):
        return [i for i in range(self.splitter.count()) if not self.splitter.widget(i).isHidden()]

    def _key(self, visible):
        return 'splitters/v1/' + self.role + '/' + '-'.join(map(str, visible))

    def remember(self, *_):
        visible = self._visible()
        sizes = self.splitter.sizes()
        total = sum(sizes)
        if total and len(visible) > 1:
            self.store.remember_ratios(self._key(visible), [sizes[i] / total for i in visible])

    def restore(self):
        visible = self._visible()
        if len(visible) < 2 or not self.splitter.isVisible():
            return
        ratios = self.store.ratios(self._key(visible), len(visible))
        sizes = self.splitter.sizes()
        if ratios and sum(sizes) and abs(sum(ratios) - 1) < .00001:
            total = sum(sizes)
            for i, ratio in zip(visible, ratios):
                sizes[i] = round(total * ratio)
            if sizes != self.splitter.sizes():
                self.splitter.setSizes(sizes)

    def eventFilter(self, watched, event):
        if (event.type() in (QEvent.Type.Show, QEvent.Type.Hide)
                or watched is self.splitter and event.type() == QEvent.Type.Resize):
            self.timer.start()
        return False
