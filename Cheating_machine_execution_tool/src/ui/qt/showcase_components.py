"""V1.3.x components shared by the design preview and the workbench."""
from dataclasses import dataclass
from functools import lru_cache
from html import escape
import sys
from ctypes import byref, c_short, wintypes
import ctypes

from PySide6.QtCore import QByteArray, QEvent, QPoint, QPointF, QRectF, QSize, Qt, Slot
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QBoxLayout, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QToolButton, QVBoxLayout, QWidget
from PySide6.QtWidgets import QComboBox, QPushButton, QStyle, QStyleOptionComboBox, QStyleOptionFrame, QStylePainter, QTabBar

from src.models.project_profile import TEST_TYPES
from src.ui.qt.theme import CARD_PADDING, GAP, V13_PALETTE, assert_gui_thread, button, install_tab_motion, label
from src.ui.qt.typography import set_sized_style


BRAND = V13_PALETTE.brand
MUTED = V13_PALETTE.muted
TEXT = V13_PALETTE.text
BORDER = V13_PALETTE.border
BACKGROUND = V13_PALETTE.background
SURFACE = V13_PALETTE.surface


class ConnectionHeader(QPushButton):
    """Keep the connection panel accessible even when its fields are locked."""

    def __init__(self):
        super().__init__('连接配置')
        self.setCheckable(True)
        self.setAutoDefault(False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        set_sized_style(self, f'''
            QPushButton {{
                background: #EDF5F4; color: {V13_PALETTE.text}; border: 1px solid transparent;
                border-radius: 5px; padding: 5px 32px 5px 12px; min-height: 20px;
                text-align: left; font-size: 14px; font-weight: 600;
            }}
            QPushButton:hover {{ background: #E2F0EE; }}
            QPushButton:pressed {{ background: {V13_PALETTE.selected_background}; }}
        ''')

    def bind_panel(self, panel, expanded):
        self.setChecked(expanded)
        panel.setVisible(expanded)
        self.toggled.connect(panel.setVisible)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(self.width() - 19, self.height() / 2)
        if not self.isChecked():
            painter.rotate(-90)
        painter.setPen(QPen(QColor(V13_PALETTE.muted), 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawPolyline(QPolygonF([QPointF(-4.5, -2.25), QPointF(0, 2.25), QPointF(4.5, -2.25)]))
        painter.end()


def editable_combo_width(combo, sample):
    """Width for a whole value, including the styled arrow and nested editor."""
    combo.ensurePolished()
    option = QStyleOptionComboBox()
    combo.initStyleOption(option)
    option.rect.setWidth(512)  # Measure style insets independently of the current layout.
    field = combo.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, combo)
    editor = combo.lineEdit()
    frame = QStyleOptionFrame()
    editor.initStyleOption(frame)
    frame.rect = field
    content = editor.style().subElementRect(QStyle.SE_LineEditContents, frame, editor)
    margins = editor.textMargins()
    return (editor.fontMetrics().horizontalAdvance(sample) + option.rect.width() - content.width()
            + margins.left() + margins.right() + 6)  # Native text margins and cursor.


class ElidedProjectCombo(QComboBox):
    def _label_width(self, option):
        field = self.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, self)
        return max(0, field.width() - 4)

    def sizeHint(self):
        hint = super().sizeHint()
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        chrome = option.rect.width() - self._label_width(option)
        hint.setWidth(chrome + option.fontMetrics.horizontalAdvance(self.currentText()))
        return hint

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = option.fontMetrics.elidedText(option.currentText, Qt.ElideMiddle, self._label_width(option))
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.CC_ComboBox, option)
        painter.drawControl(QStyle.CE_ComboBoxLabel, option)


@dataclass(frozen=True)
class StatusStyle:
    label: str
    color: str
    background: str
    ink: str
    icon: str


STATUS_STYLES = {
    'running': StatusStyle('运行中', *V13_PALETTE.success, 'play'),
    'healthy': StatusStyle('正常', *V13_PALETTE.success, 'check'),
    'waiting': StatusStyle('等待资源', *V13_PALETTE.warning, 'clock'),
    'warning': StatusStyle('警告', *V13_PALETTE.warning, 'warning'),
    'error': StatusStyle('异常', *V13_PALETTE.error, 'error'),
    'stopped': StatusStyle('已停止', *V13_PALETTE.neutral, 'stop'),
    'unknown': StatusStyle('未知', *V13_PALETTE.neutral, 'question'),
    'unavailable': StatusStyle('未接入', *V13_PALETTE.neutral, 'unplug'),
    'busy': StatusStyle('使用中', *V13_PALETTE.information, 'lock'),
    'monitoring': StatusStyle('监测中', *V13_PALETTE.success, 'heartbeat'),
    'accepted': StatusStyle('已受理', *V13_PALETTE.information, 'queue'),
    'stopping': StatusStyle('停止中', *V13_PALETTE.warning, 'stop-clock'),
    'completed': StatusStyle('已完成', *V13_PALETTE.success, 'check'),
    'recovered': StatusStyle('已恢复', *V13_PALETTE.success, 'refresh'),
    'partial_failure': StatusStyle('部分失败', *V13_PALETTE.error, 'error'),
    'unverified': StatusStyle('待核实', *V13_PALETTE.neutral, 'inspect'),
    'dirty': StatusStyle('未保存', *V13_PALETTE.warning, 'edit'),
    'awaiting_confirmation': StatusStyle('等待人工确认', *V13_PALETTE.warning, 'clock'),
}

# ProjectView.state is the operation or ledger state. Keep the supplied
# state_text: e.g. "部分失败" shares the failed code, "未执行" shares stopped.
_PROJECT_STYLES = {
    'idle': StatusStyle('空闲', *V13_PALETTE.neutral, 'idle'),
    'running': STATUS_STYLES['running'],
    'queued': StatusStyle('等待执行', *V13_PALETTE.information, 'queue'),
    'stopping': STATUS_STYLES['stopping'],
    'stopped': STATUS_STYLES['stopped'],
    'completed': STATUS_STYLES['completed'],
    'finishing': StatusStyle('收尾中', *V13_PALETTE.information, 'clock'),
    'reviewed_unknown': StatusStyle('已审阅 · 结果未知', *V13_PALETTE.neutral, 'inspect'),
    'skipped': StatusStyle('已跳过', *V13_PALETTE.neutral, 'idle'),
    'unchecked': StatusStyle('完成（含未校验）', *V13_PALETTE.warning, 'inspect'),
    'failed': StatusStyle('失败', *V13_PALETTE.error, 'error'),
    'unknown': StatusStyle('结果未知', *V13_PALETTE.neutral, 'question'),
    'recovery_required': StatusStyle('需要恢复确认', *V13_PALETTE.warning, 'refresh'),
    'pending': StatusStyle('待接入', *V13_PALETTE.neutral, 'unplug'),
}


def project_status_style(state):
    """Presentation only; never infer an execution result from operator text."""
    return _PROJECT_STYLES.get(state, _PROJECT_STYLES['unknown'])


# A common viewBox and stroke keep the symbols legible at toolbar and badge sizes.
_SYMBOLS = {
    'info': '<circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-10h.01"/>',
    'play': '<path d="M6 4l13 8-13 8z"/>',
    'check': '<circle cx="12" cy="12" r="9"/><path d="m7.5 12 3 3 6-6"/>',
    'clock': '<circle cx="12" cy="12" r="9"/><path d="M12 6.5V12l4 2.5"/>',
    'warning': '<path d="m12 3 10 17H2zM12 9v4m0 3h.01"/>',
    'error': '<circle cx="12" cy="12" r="9"/><path d="m9 9 6 6m0-6-6 6"/>',
    'stop': '<rect x="5" y="5" width="14" height="14" rx="2"/>',
    'question': '<circle cx="12" cy="12" r="9"/><path d="M9 9a3 3 0 1 1 5.4 1.9c-.9 1.1-2.4 1-2.4 3m0 2h.01"/>',
    'unplug': '<path d="m3 21 4-4m-2-5 7 7m-6-6 3-3m1 7 3-3m1-8 3-3m-4 2 6 6m-2-8 3-3"/>',
    'refresh': '<path d="M20 5v5h-5M4 19v-5h5M5.4 8a7.5 7.5 0 0 1 13-2L20 9M4 15l1.6 3a7.5 7.5 0 0 0 13-2"/>',
    'lock': '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/>',
    'idle': '<circle cx="12" cy="12" r="8"/><path d="M8 12h8"/>',
    'queue': '<path d="M9 6h11M9 12h8M9 18h5M4 6h.1M4 12h.1M4 18h.1"/>',
    'stop-clock': '<path d="M10 18H4V4h14v6"/><circle cx="16.5" cy="16.5" r="5"/><path d="M16.5 13.5v3l2 1"/>',
    'edit': '<path d="m4 16 11-11 4 4L8 20l-5 1zM13 7l4 4"/>',
    'eye': '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    'eye-off': '<path d="M3 3l18 18M10 5.2a10.6 10.6 0 0 1 2-.2c6.4 0 10 7 10 7a18 18 0 0 1-3.2 3.9M6.1 6.1C3.4 8.4 2 12 2 12s3.6 7 10 7a11 11 0 0 0 5.2-1.4M9.9 9.9a3 3 0 0 0 4.2 4.2"/>',
    'pin': '<path d="m15 3 6 6-3 1-4 4-1 4-7-7 4-1 4-4zM9 15l-6 6"/>',
    'caption-minimize': '<path d="M6 12h12"/>',
    'caption-maximize': '<rect x="6" y="6" width="12" height="12"/>',
    'caption-close': '<path d="m6 6 12 12M18 6 6 18"/>',
    'inspect': '<circle cx="10" cy="10" r="6"/><path d="m14.5 14.5 6 6m-13-10.5h5"/>',
    'inspect-check': '<circle cx="10" cy="10" r="7"/><path d="m15 15 6 6M7 10l2 2 4-4"/>',
    'dashboard': '<path d="M4 19a10 10 0 1 1 16 0zM12 6v1M5 13h1m12 0h1m-6 0 4-5"/>'
                 '<circle cx="12" cy="14" r="1.5"/>',
    'toolbox': '<rect x="2" y="7" width="20" height="13" rx="2"/>'
               '<path d="M8 7V4h8v3M2 12h20M7 11v3m10-3v3"/>',
    'project-tools': '<path d="M7 19H3V5h7l2 2h8v2M10 21l5-5a4 4 0 0 1 4-5l-2 2 2 2 2-2a4 4 0 0 1-5 5l-3 3"/>',
    'topology': '<path d="M9 3h6v5H9zM3 16h6v5H3zM15 16h6v5h-6zM12 8v4m-6 4v-4h12v4"/>',
    'sliders': '<path d="M5 3v4m0 4v10M12 3v11m0 4v3M19 3v6m0 4v8"/>'
               '<circle cx="5" cy="9" r="2"/><circle cx="12" cy="16" r="2"/><circle cx="19" cy="11" r="2"/>',
    'workflow': '<path d="M3 3h6v6H3zM15 15h6v6h-6zM9 6h9v5m-3-3 3 3 3-3M6 13v5h5"/>',
    'report': '<path d="M4 3h11l5 5v13H4zM15 3v5h5M8 17v-3m4 3v-7m4 7v-5"/>',
    'diagnostic': '<path d="M5 21V3h10l4 4v3M9 8h3m-3 4h1m-1 4h1m10 3 2 2"/>'
                  '<circle cx="16.5" cy="16" r="4"/>',
    'compact': '<path d="M3 4h7M14 4h7M3 9h7m4 0h7M3 14h7m4 0h7M3 19h7m4 0h7"/>',
    'history': '<path d="M3 5v5h5M3 10a9 9 0 1 1 1 7M12 7v5l4 2"/>',
    'cases': '<path d="M5 3h14v18H5zM3 7h3m-3 5h3m-3 5h3m3-5 2 2 5-5"/>',
    'archive': '<path d="M3 3h18v5H3zM5 8v12h14V8m-9 5h4"/>',
    'projects': '<path d="M3 7V5h7l2 2h9v12H3z"/>',
    'grid': '<path d="M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z"/>',
    'upload': '<path d="M12 15V3m-5 5 5-5 5 5M4 14v6h16v-6"/>',
    'network-unit': '<rect x="3" y="4" width="18" height="7" rx="2"/>'
                    '<rect x="3" y="14" width="18" height="6" rx="2"/><path d="M6 7.5h2M6 17h2"/>',
    'terminal': '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m6 9 3 3-3 3m6 0h5"/>',
    'model-link': '<path d="m9 15 6-6m-5-2 2-2a5 5 0 0 1 7 7l-2 2M7 10l-2 2a5 5 0 0 0 7 7l2-2"/>',
    'chat': '<path d="M4 4h16v12H10l-6 4zM8 8h8M8 12h5"/>',
    'devices': '<rect x="3" y="3" width="18" height="12" rx="2"/><path d="M12 15v5m-5 0h10"/>',
    'settings': '<path d="M3 7h3m5 0h10M3 17h10m5 0h3"/>'
                '<circle cx="8.5" cy="7" r="2.5"/><circle cx="15.5" cy="17" r="2.5"/>',
    'navigation': '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
    'more': '<path d="m5 6 6 6-6 6m7-12 6 6-6 6"/>',
    'power-cycle': '<path d="M12 2v8M8 6a7 7 0 1 0 8 0M3 15a10 10 0 0 0 16 5m-4 0h4v-4"/>',
    'heartbeat': '<path d="M2 13h5l3-9 4 16 3-7h5"/>',
}


_TYPE_SYMBOLS = {'power_cycle': 'power-cycle', 'service_aging': 'heartbeat'}
_LABEL_TYPES = {title: key for key, title in TEST_TYPES.items()}


def test_type_symbol(project_type, test_type=''):
    """A legacy snapshot may carry only the canonical test-type label."""
    return _TYPE_SYMBOLS.get(project_type or _LABEL_TYPES.get(test_type))


def _symbol_renderer(name, color, background=None):
    symbol = _SYMBOLS[name]
    if background:
        symbol = (f'<circle cx="12" cy="12" r="12" stroke="none" fill="{background}"/>'
                  f'<g transform="translate(2 2) scale(.833333)">{symbol}</g>')
    data = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
            f'stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
            f'{symbol}</svg>')
    return QSvgRenderer(QByteArray(data.encode('ascii')))


def _render_symbol(renderer, size):
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        renderer.render(painter, QRectF(0, 0, size, size))
    finally:
        painter.end()
    return pixmap


@lru_cache(maxsize=80)
def semantic_icon(name, color=BRAND, *, on_dark=False, checked_color=None):
    """Build a Qt icon for 16–24 px controls, including scaled Windows displays."""
    assert_gui_thread()
    icon = QIcon()
    for mode, ink in ((QIcon.Mode.Normal, color), (QIcon.Mode.Active, SURFACE if on_dark else V13_PALETTE.hover),
                      (QIcon.Mode.Selected, SURFACE if on_dark else V13_PALETTE.selected),
                      (QIcon.Mode.Disabled, V13_PALETTE.disabled)):
        renderer = _symbol_renderer(name, ink)
        checked_renderer = _symbol_renderer(name, checked_color) if checked_color and mode == QIcon.Mode.Selected else renderer
        for size in (16, 20, 24, 32, 48, 64):
            pixmap = _render_symbol(renderer, size)
            icon.addPixmap(pixmap, mode, QIcon.State.Off)
            if mode == QIcon.Mode.Selected:
                checked_pixmap = _render_symbol(checked_renderer, size) if checked_color else pixmap
                for checked_mode in (QIcon.Mode.Normal, QIcon.Mode.Active, QIcon.Mode.Selected):
                    icon.addPixmap(checked_pixmap, checked_mode, QIcon.State.On)
            elif mode == QIcon.Mode.Disabled:
                icon.addPixmap(pixmap, mode, QIcon.State.On)
    return icon


def configure_password_field(field: QLineEdit):
    # Keep the credential value and its business signals unchanged.
    assert_gui_thread()
    action = QAction(field)
    action.setObjectName('PasswordVisibility')

    def set_visible(visible):
        field.setEchoMode(QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
        title = '隐藏密码' if visible else '显示密码'
        action.setText(title)
        action.setToolTip(title)
        action.setIcon(semantic_icon('eye-off' if visible else 'eye', MUTED))

    def toggle(_checked=False):
        if field.isEnabled():
            set_visible(field.echoMode() != QLineEdit.EchoMode.Normal)

    set_visible(False)
    field.addAction(action, QLineEdit.ActionPosition.TrailingPosition)
    action.triggered.connect(toggle)
    return field


@lru_cache(maxsize=32)
def _project_icon(style):
    # Selection changes the row surface. Keep the status glyph identifiable
    # even on the dark sidebar or a selected table row.
    icon = QIcon()
    for disabled in (False, True):
        color = V13_PALETTE.muted if disabled else style.ink
        background = V13_PALETTE.neutral.background if disabled else style.background
        renderer = _symbol_renderer(style.icon, color, background)
        modes = (QIcon.Mode.Disabled,) if disabled else (QIcon.Mode.Normal, QIcon.Mode.Active, QIcon.Mode.Selected)
        for size in (16, 20, 24, 32, 48, 64):
            pixmap = _render_symbol(renderer, size)
            for mode in modes:
                icon.addPixmap(pixmap, mode, QIcon.State.Off)
                icon.addPixmap(pixmap, mode, QIcon.State.On)
    return icon


def project_status_icon(state):
    assert_gui_thread()
    return _project_icon(project_status_style(state))


SHOWCASE_QSS = f'''
QWidget {{ font-family: "Microsoft YaHei UI", "Segoe UI"; color: {TEXT}; }}
QWidget#ComponentShowcase, QWidget#ShowcaseContent {{ background: {BACKGROUND}; }}
QFrame[card="true"] {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 8px; }}
QLabel[role="muted"] {{ color: {MUTED}; }}
QLabel[role="metric"] {{ font-family: "Segoe UI", "Microsoft YaHei UI"; font-size: 26px; font-weight: 700; }}
QPushButton, QToolButton {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 6px; }}
QPushButton:hover, QToolButton:hover {{ border-color: {BRAND}; color: {V13_PALETTE.hover}; background: {V13_PALETTE.hover_background}; }}
QPushButton[kind="primary"] {{ background: {BRAND}; color: white; border-color: {BRAND}; }}
QPushButton[kind="primary"]:hover {{ background: {V13_PALETTE.hover}; }}
QPushButton:pressed, QToolButton:pressed, QToolButton:checked {{ background: {V13_PALETTE.selected_background}; }}
QPushButton[kind="primary"]:pressed {{ background: {V13_PALETTE.selected}; }}
QPushButton:disabled, QPushButton[kind="primary"]:disabled, QToolButton:disabled {{
    background: {BACKGROUND}; color: {MUTED}; border-color: {BORDER};
}}
'''


def primary_button(text, callback=None, parent=None):
    return button(text, callback, 'primary', parent)


def secondary_button(text, callback=None, parent=None):
    return button(text, callback, parent=parent)


def icon_button(icon_name, accessible_name, callback=None, parent=None):
    widget = QToolButton(parent)
    widget.setIcon(semantic_icon(icon_name))
    widget.setIconSize(QSize(20, 20))
    widget.setMinimumSize(32, 32)
    widget.setAccessibleName(accessible_name)
    widget.setToolTip(accessible_name)
    if callback is not None:
        widget.clicked.connect(callback)
    return widget


class WindowPinButton(QToolButton):
    """One checkable action can drive several views of the same top-level window."""
    def __init__(self, action, parent=None):
        super().__init__(parent)
        action.setIcon(semantic_icon('pin', MUTED, checked_color=V13_PALETTE.info))
        self.setObjectName('WindowPinButton')
        self.setDefaultAction(action)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setIconSize(QSize(16, 16))
        self.setFixedSize(32, 32)
        self.setAccessibleName('窗口置顶')
        action.toggled.connect(self.update_tip)
        self.update_tip(action.isChecked())

    @Slot(bool)
    def update_tip(self, checked):
        self.setToolTip('取消窗口置顶' if checked else '窗口置顶')


@lru_cache(maxsize=1)
def _caption_user32():
    user32 = ctypes.WinDLL('user32')
    user32.GetWindowLongW.argtypes = (wintypes.HWND, wintypes.INT)
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.SetWindowLongW.argtypes = (wintypes.HWND, wintypes.INT, wintypes.LONG)
    user32.SetWindowLongW.restype = wintypes.LONG
    user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.INT, wintypes.INT,
                                   wintypes.INT, wintypes.INT, wintypes.UINT)
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.ScreenToClient.argtypes = (wintypes.HWND, wintypes.LPPOINT)
    user32.ScreenToClient.restype = wintypes.BOOL
    return user32


class _DwmMargins(ctypes.Structure):
    _fields_ = [(name, ctypes.c_int) for name in ('left', 'right', 'top', 'bottom')]


@lru_cache(maxsize=1)
def _caption_dwmapi():
    dwmapi = ctypes.WinDLL('dwmapi')
    dwmapi.DwmSetWindowAttribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    dwmapi.DwmSetWindowAttribute.restype = wintypes.LONG
    dwmapi.DwmExtendFrameIntoClientArea.argtypes = (wintypes.HWND, ctypes.POINTER(_DwmMargins))
    dwmapi.DwmExtendFrameIntoClientArea.restype = wintypes.LONG
    return dwmapi


class PinnableDialog(QDialog):
    """Native taskbar/system menu and resize behavior, with a Qt-drawn caption row.

    Qt 6.8 cannot insert a widget into the system caption. Keep the window's
    Windows styles, but let the client area cover the caption so the pin can
    sit immediately before the usual window controls.
    """
    def __init__(self):
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.WindowTitleHint |
                         Qt.WindowType.WindowSystemMenuHint | Qt.WindowType.WindowMinimizeButtonHint |
                         Qt.WindowType.WindowCloseButtonHint | Qt.WindowType.FramelessWindowHint)
        self._caption = None
        self.caption_icon = None
        self._caption_pin_action = None
        self._window_pinned = False

    def add_caption(self, layout, action):
        self._caption_pin_action = action
        caption = self._caption = QWidget(self)
        caption.setObjectName('WindowCaption')
        caption.setFixedHeight(30)
        caption.setStyleSheet('''
            QWidget#WindowCaption { background: #FFFFFF; border-bottom: 1px solid #E2E6EA; }
            QWidget#WindowCaption QToolButton { background: transparent; border: none; border-radius: 0; padding: 0; }
            QWidget#WindowCaption QToolButton:hover { background: #E8EAED; }
            QWidget#WindowCaption QToolButton:checked { background: #DAE9FA; }
            QWidget#WindowCaption QToolButton#CaptionClose:hover { background: #E81123; }
            QWidget#WindowCaption QToolButton#WindowPinButton:checked { background: transparent; }
            QWidget#WindowCaption QToolButton#WindowPinButton:hover { background: #E8EAED; }
            QWidget#WindowCaption QLabel { color: #202020; background: transparent; }
        ''')
        row = QHBoxLayout(caption)
        row.setContentsMargins(8, 0, 0, 0)
        row.setSpacing(0)
        self.caption_icon = QLabel(caption)
        self.caption_icon.setObjectName('WindowCaptionIcon')
        self.caption_icon.setFixedSize(16, 16)
        self.caption_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self.caption_icon)
        row.addSpacing(5)
        self._sync_caption_icon()
        title = self.caption_title = QLabel(self.windowTitle(), caption)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title.setTextFormat(Qt.TextFormat.PlainText)
        self.windowTitleChanged.connect(title.setText)
        row.addWidget(title, 1)
        self.pin_button = WindowPinButton(action, caption)
        self.pin_button.setFixedSize(46, 30)
        row.addWidget(self.pin_button)
        self.caption_minimize = self._caption_control(row, 'caption-minimize', '最小化', self.showMinimized)
        self.caption_maximize = self._caption_control(row, 'caption-maximize', '最大化', None)
        self.caption_maximize.setEnabled(False)
        self.caption_close = self._caption_control(row, 'caption-close', '关闭', self.close)
        self.caption_close.setObjectName('CaptionClose')
        layout.addWidget(caption)

    def _caption_control(self, row, symbol, name, callback):
        control = QToolButton(self._caption)
        control.setIcon(semantic_icon(symbol, '#202020'))
        control.setIconSize(QSize(16, 16))
        control.setFixedSize(46, 30)
        control.setAccessibleName(name)
        control.setToolTip(name)
        if callback is not None:
            control.clicked.connect(callback)
        row.addWidget(control)
        return control

    def _sync_caption_icon(self):
        icon_label = getattr(self, 'caption_icon', None)
        if icon_label is not None:
            icon = self.windowIcon()
            icon_label.setPixmap(icon.pixmap(QSize(16, 16), self.devicePixelRatioF()))
            icon_label.setVisible(not icon.isNull())

    def event(self, event):
        result = super().event(event)
        if event.type() in (QEvent.Type.WindowIconChange, QEvent.Type.ApplicationWindowIconChange,
                            QEvent.Type.DevicePixelRatioChange):
            self._sync_caption_icon()
        return result

    def _apply_system_frame(self, hwnd):
        user32 = _caption_user32()
        style = user32.GetWindowLongW(hwnd, -16)
        # Retain the native caption style for system window transitions. The
        # WM_NCCALCSIZE handler below still makes the entire frame client area.
        desired = style | 0x00C00000 | 0x00040000 | 0x00020000 | 0x00080000  # CAPTION, THICKFRAME, MINIMIZEBOX, SYSMENU
        if desired != style:
            user32.SetWindowLongW(hwnd, -16, desired)
        # The whole client rectangle is still drawn by Qt. Enable the compositor's
        # non-client rendering and extend a one-pixel frame on each edge so Windows
        # can render its own shadow, rather than painting a fake interior shadow.
        dwmapi = _caption_dwmapi()
        policy = ctypes.c_int(2)  # DWMWA_NCRENDERING_POLICY / DWMNCRP_ENABLED
        policy_result = dwmapi.DwmSetWindowAttribute(hwnd, 2, byref(policy), ctypes.sizeof(policy))
        transitions_disabled = wintypes.BOOL(False)  # DWMWA_TRANSITIONS_FORCEDISABLED
        self._caption_transition_result = dwmapi.DwmSetWindowAttribute(
            hwnd, 3, byref(transitions_disabled), ctypes.sizeof(transitions_disabled))
        margins = _DwmMargins(1, 1, 1, 1)
        extension_result = dwmapi.DwmExtendFrameIntoClientArea(hwnd, byref(margins))
        self._caption_frame_result = (policy_result, extension_result)
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x37)  # FRAMECHANGED, no move/size/z-order/activate

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_caption_icon()
        if sys.platform == 'win32':
            self._apply_system_frame(int(self.winId()))
            # Qt may recreate/reset the native window when it is restored or
            # reopened; retain the current window's pin state without setting
            # QWidget window flags or causing another show event.
            if self._caption_pin_action is not None and not apply_window_pin(self, self._window_pinned):
                self.window_state_changed.emit('恢复窗口置顶状态失败，已同步实际状态')

    def nativeEvent(self, event_type, message):
        if sys.platform != 'win32':
            return super().nativeEvent(event_type, message)
        msg = wintypes.MSG.from_address(int(message))
        if msg.message == 0x031E and self.isWindow():  # WM_DWMCOMPOSITIONCHANGED
            self._apply_system_frame(msg.hWnd)
        if msg.message == 0x0083:  # WM_NCCALCSIZE: the entire window is client area
            return True, 0
        if msg.message == 0x0084 and getattr(self, '_caption', None) is not None:  # WM_NCHITTEST
            user32 = _caption_user32()
            point = wintypes.POINT(c_short(msg.lParam & 0xffff).value,
                                   c_short((msg.lParam >> 16) & 0xffff).value)
            if user32.ScreenToClient(msg.hWnd, byref(point)):
                scale = self.devicePixelRatioF()
                x, y = round(point.x / scale), round(point.y / scale)
                left, right = x < 5, x >= self.width() - 5
                top, bottom = y < 5, y >= self.height() - 5
                if top and left: return True, 13
                if top and right: return True, 14
                if bottom and left: return True, 16
                if bottom and right: return True, 17
                if left: return True, 10
                if right: return True, 11
                if top: return True, 12
                if bottom: return True, 15
                local = self._caption.mapFrom(self, QPoint(x, y))
                if self._caption.rect().contains(local) and local.x() < self.pin_button.x():
                    return True, 2  # HTCAPTION: native move and system menu
                return True, 1  # HTCLIENT: normal Qt controls
        return super().nativeEvent(event_type, message)


def apply_window_pin(window, pinned):
    """Change only the Windows Z-order; never hide or recreate the HWND."""
    pinned = bool(pinned)
    if sys.platform == 'win32':
        # internalWinId does not create a new window if a queued click arrives
        # during shutdown. The existing Qt flag is intentionally left unchanged.
        hwnd = window.internalWinId() if window.isWindow() else None
        if hwnd:
            user32 = _caption_user32()
            actual = bool(user32.GetWindowLongW(hwnd, -20) & 0x8)  # WS_EX_TOPMOST
            if actual != pinned:
                insert_after = wintypes.HWND(-1 if pinned else -2)  # TOPMOST / NOTOPMOST
                # Match Qt's native Windows ordering semantics: don't also
                # reorder the owner or activate, move, or resize the window.
                user32.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, 0x213)  # NOSIZE | NOMOVE | NOACTIVATE | NOOWNERZORDER
                actual = bool(user32.GetWindowLongW(hwnd, -20) & 0x8)
            succeeded = actual == pinned
        else:
            actual, succeeded = window._window_pinned, False
    else:
        # Preserve the existing Qt fallback on non-Windows platforms.
        geometry = window.normalGeometry()
        state = window.windowState() & ~Qt.WindowState.WindowActive
        visible = window.isVisible()
        window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, pinned)
        if geometry.isValid():
            window.setGeometry(geometry)
        window.setWindowState(state)
        if visible:
            window.show()
        actual = bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        succeeded = actual == pinned
    window._window_pinned = actual
    if window._caption_pin_action is not None:
        window._caption_pin_action.setChecked(actual)
    return succeeded


class SymbolView(QWidget):
    def __init__(self, parent, size=16):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.icon = QIcon()

    def paintEvent(self, event):
        painter = QPainter(self)
        self.icon.paint(painter, self.rect())
        painter.end()


class ElidedCaption(QLabel):
    """Retain the complete plain text, eliding only the painted caption."""
    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
        painter.end()


class _HeaderActions(QGridLayout):
    def __init__(self):
        super().__init__()
        self.widgets = []
        self.positions = ()
        self.setSpacing(8)
        self.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def addWidget(self, widget):
        self.widgets.append(widget)
        super().addWidget(widget, 0, len(self.widgets) - 1)

    def arrange(self, available):
        cells = []
        row = column = used = 0
        for widget in self.widgets:
            if widget.isHidden():
                continue
            width = widget.sizeHint().width()
            if column and used + width > available:
                row += 1
                column = used = 0
            cells.append((widget, row, column))
            column += 1
            used += width + self.spacing()
        positions = tuple(cells)
        if positions != self.positions:
            self.positions = positions
            for widget, row, column in positions:
                super().addWidget(widget, row, column)
        return row > 0


class ModuleHeader(QFrame):
    """A compact feature title and project scope with an optional row of actions."""

    def __init__(self, parent, symbol, caption=None):
        super().__init__(parent)
        self.setObjectName('ModuleHeader')
        # The title owns its top inset. Keep the body's side and bottom margins.
        outer = parent.layout()
        if outer is not None and outer.count() == 0:
            margins = outer.contentsMargins()
            margins.setTop(0)
            outer.setContentsMargins(margins)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.setMinimumHeight(40)
        self.line = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.line.setContentsMargins(14, 3, 14, 3)
        self.line.setSpacing(8)
        identity = QHBoxLayout()
        identity.setSpacing(8)
        icon = QLabel(self)
        icon.setObjectName('ModuleSymbol')
        icon.setFixedSize(26, 26)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setPixmap(semantic_icon(symbol).pixmap(19, 19))
        identity.addWidget(icon)
        self.name = label('', 'title', self)
        identity.addWidget(self.name)
        self.scope = ElidedCaption(self)
        self.scope.setObjectName('ModuleScope')
        self.scope.setTextFormat(Qt.TextFormat.PlainText)
        self.scope.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        identity.addWidget(self.scope, 1)
        self.line.addLayout(identity, 1)
        self.actions = _HeaderActions()
        self.line.addLayout(self.actions)
        self.set_caption(parent.windowTitle() if caption is None else caption)

    def showEvent(self, event):
        super().showEvent(event)
        for tabs in self.parentWidget().findChildren(QTabBar):
            install_tab_motion(tabs)

    def set_caption(self, caption):
        if caption == self.accessibleName():
            return
        name, separator, context = caption.partition(' · ')
        self.name.setText(name)
        self.scope.setText('·  ' + context if separator else '')
        self.scope.setToolTip('<qt>' + escape(caption) + '</qt>')
        self.setAccessibleName(caption)
        self._arrange()

    def _arrange(self):
        available = self.width() - 28
        visible = [w for w in self.actions.widgets if not w.isHidden()]
        action_width = sum(w.sizeHint().width() for w in visible) + 8 * max(0, len(visible) - 1)
        required = 42 + self.name.sizeHint().width() + action_width
        wrap = visible and available < required + 64
        self.actions.arrange(available)
        self.line.setDirection(QBoxLayout.Direction.TopToBottom if wrap else QBoxLayout.Direction.LeftToRight)

    def event(self, event):
        if event.type() == QEvent.Type.LayoutRequest and hasattr(self, 'actions'):
            self._arrange()
        return super().event(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()


class StatusBadge(QFrame):
    def __init__(self, state='unknown', parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setProperty('badge', True)
        self._appearance = None
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 3, 8, 3)
        row.setSpacing(5)
        self._symbol = SymbolView(self)
        self._caption = ElidedCaption(self)
        self._caption.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self._symbol)
        row.addWidget(self._caption)
        self.set_state(state)

    def set_state(self, state):
        assert_gui_thread()
        style = STATUS_STYLES.get(state, STATUS_STYLES['unknown'])
        self._set_presentation(style, semantic_icon(style.icon, style.color), style.label)

    def set_project_state(self, state, text):
        assert_gui_thread()
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._set_presentation(project_status_style(state), project_status_icon(state), text)
        self.setToolTip(text)

    def text(self):
        return self._caption.text()

    def _set_presentation(self, style, icon, text):
        appearance = (style, icon.cacheKey())
        if appearance != self._appearance:
            self._appearance = appearance
            self._symbol.icon = icon
            self._symbol.update()
            self._caption.setStyleSheet(f'color: {style.ink}; font-weight: 600;')
            self.setStyleSheet(f'QFrame[badge="true"] {{background: {style.background}; border-radius: 10px;}}')
        if text != self.text():
            self._caption.setText(text)
            self.setAccessibleName(text)


class MetricCard(QFrame):
    def __init__(self, title, value, parent=None, *, symbol=None):
        super().__init__(parent)
        self.setProperty('card', True)
        column = QVBoxLayout(self)
        column.setContentsMargins(CARD_PADDING, CARD_PADDING, CARD_PADDING, CARD_PADDING)
        column.setSpacing(GAP // 2)
        caption = label(title, 'muted', self)
        if symbol:
            row = QHBoxLayout()
            row.setSpacing(5)
            mark = SymbolView(self)
            mark.icon = semantic_icon(symbol, MUTED)
            row.addWidget(mark)
            row.addWidget(caption)
            column.addLayout(row)
        else:
            column.addWidget(caption)
        self.value_label = label('', 'metric', self)
        column.addWidget(self.value_label)
        self.set_value(value)

    def set_value(self, value):
        assert_gui_thread()
        self.value_label.setText(str(value))


class StatusCard(QFrame):
    """A named resource, DUT or preparation step with a reported state and detail."""
    def __init__(self, title, detail, state, parent=None):
        super().__init__(parent)
        self.setProperty('card', True)
        column = QVBoxLayout(self)
        column.setContentsMargins(CARD_PADDING, CARD_PADDING, CARD_PADDING, CARD_PADDING)
        column.setSpacing(GAP // 2)
        row = QHBoxLayout()
        heading = label(title, 'section', self)
        heading.setWordWrap(True)
        row.addWidget(heading, 1)
        self.badge = StatusBadge(state, self)
        row.addWidget(self.badge)
        column.addLayout(row)
        self.detail = label(detail, 'muted', self)
        self.detail.setWordWrap(True)
        column.addWidget(self.detail)

    def set_state(self, state):
        self.badge.set_state(state)
