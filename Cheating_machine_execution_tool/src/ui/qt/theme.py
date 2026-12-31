"""Shared Qt design tokens and small shell/component stylesheets."""
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import NamedTuple

from src.ui.qt.typography import FONT_PRESETS, base_points, refresh_widgets, sized_stylesheet

from PySide6.QtCore import QEasingCurve, QEvent, QRect, QRectF, QThread, QTimer, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (QApplication, QFrame, QLabel, QPushButton, QStyle, QStyledItemDelegate,
                               QStyleOptionButton, QStylePainter, QWidget)


SUCCESS = '#16A34A'
WARNING = '#D97706'
DANGER = '#DC2626'
GAP = 12
CARD_PADDING = 16


class StatusColors(NamedTuple):
    symbol: str
    background: str
    text: str


@dataclass(frozen=True)
class DesignPalette:
    """Shared colors for the Qt shell, workbench and business dialogs."""
    brand: str = '#087E78'
    info: str = '#2563EB'
    muted: str = '#64748B'
    text: str = '#172B3A'
    border: str = '#DCE3EB'
    background: str = '#F3F6FA'
    surface: str = '#FFFFFF'
    navigation: str = '#0B3942'
    disabled: str = '#A1ACB9'
    hover: str = '#076B66'
    selected: str = '#055C57'
    hover_background: str = '#EAF7F5'
    selected_background: str = '#D9EFEB'
    channel_running: str = '#F4FBF8'
    channel_success: str = '#ECF9F1'
    success: StatusColors = StatusColors(SUCCESS, '#E9F9EF', '#166534')
    warning: StatusColors = StatusColors(WARNING, '#FFF4DB', '#854D0E')
    error: StatusColors = StatusColors(DANGER, '#FDECEC', '#991B1B')

    @property
    def neutral(self):
        return StatusColors(self.muted, '#EDF1F5', '#475569')

    @property
    def information(self):
        return StatusColors(self.info, '#EAF1FE', '#1E40AF')


V13_PALETTE = DesignPalette()


class TreeRowHighlight(QStyledItemDelegate):
    """Paint a single highlight behind native content in a single-column navigation tree."""

    def __init__(self, tree, *, selected, hover=None, radius=0):
        super().__init__(tree)
        self.selected = QColor(selected)
        self.hover = QColor(hover) if hover else None
        self.radius = radius

    def paint(self, painter, option, index, *, content=None):
        state = QStyle.StateFlag
        fill = self.hover if option.state & state.State_MouseOver else None
        if option.state & state.State_Selected:
            fill = self.selected
        if fill is not None:
            bounds = QRectF(option.rect)
            # Include the child's indentation, but leave group expanders exposed.
            if index.parent().isValid():
                bounds.setLeft(0)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(fill)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(bounds, self.radius, self.radius)
            painter.restore()
        super().paint(painter, content if content is not None else option, index)


# Keep the public names used by existing windows on the same palette.
BRAND = V13_PALETTE.brand
HEADER = NAVIGATION = V13_PALETTE.navigation
BACKGROUND = V13_PALETTE.background
SURFACE = V13_PALETTE.surface
TEXT = V13_PALETTE.text
MUTED = V13_PALETTE.muted
BORDER = V13_PALETTE.border

_WORKBENCH_ICONS = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[3])) / 'assets/icons'
_SPIN_UP = (_WORKBENCH_ICONS / 'spin-up.svg').as_posix()
_SPIN_DOWN = (_WORKBENCH_ICONS / 'spin-down.svg').as_posix()
_SPIN_UP_DISABLED = (_WORKBENCH_ICONS / 'spin-up-disabled.svg').as_posix()
_SPIN_DOWN_DISABLED = (_WORKBENCH_ICONS / 'spin-down-disabled.svg').as_posix()
_MENU_CHEVRON = (_WORKBENCH_ICONS / 'menu-chevron.svg').as_posix()
_MENU_CHEVRON_DISABLED = (_WORKBENCH_ICONS / 'menu-chevron-disabled.svg').as_posix()

# Menu indicator state selectors must follow the subcontrol. Qt can otherwise
# paint the indicator image over the entire button, including buttons without menus.
MENU_INDICATOR_QSS = f'''
QPushButton:has-menu {{ padding-right: 26px; }}
QPushButton::menu-indicator, QToolButton::menu-indicator {{
    subcontrol-origin: border; subcontrol-position: right center;
    position: absolute; right: 7px; width: 12px; height: 12px;
}}
QToolButton[popupMode="2"] {{ padding-right: 26px; }}
QToolButton::menu-button {{ width: 24px; }}
QComboBox::drop-down {{
    subcontrol-origin: border; subcontrol-position: right center;
    width: 24px; border: none; background: transparent;
}}
QPushButton::menu-indicator, QToolButton::menu-indicator,
QToolButton::menu-arrow, QComboBox::down-arrow {{
    image: url("{_SPIN_DOWN}"); width: 12px; height: 12px;
}}
QPushButton::menu-indicator:disabled, QToolButton::menu-indicator:disabled,
QToolButton::menu-arrow:disabled, QComboBox::down-arrow:disabled {{
    image: url("{_SPIN_DOWN_DISABLED}");
}}
QPushButton[kind="primary"]::menu-indicator, QPushButton::menu-indicator:checked,
QToolButton[kind="primary"]::menu-indicator, QToolButton[kind="primary"]::menu-arrow {{
    image: url("{_MENU_CHEVRON}");
}}
QPushButton[kind="primary"]::menu-indicator:disabled, QPushButton::menu-indicator:checked:disabled,
QToolButton[kind="primary"]::menu-indicator:disabled, QToolButton[kind="primary"]::menu-arrow:disabled {{
    image: url("{_SPIN_DOWN_DISABLED}");
}}
QPushButton[busyGrace="true"]::menu-indicator:disabled,
QToolButton[busyGrace="true"]::menu-indicator:disabled, QToolButton[busyGrace="true"]::menu-arrow:disabled {{
    image: url("{_SPIN_DOWN}");
}}
'''

DARK_MENU_INDICATOR_QSS = f'''
QWidget#GlobalHeader QPushButton:has-menu, QWidget#Sidebar QPushButton:has-menu,
QWidget#GlobalHeader QToolButton[popupMode="2"], QWidget#WorkbenchHeader QToolButton[popupMode="2"] {{
    padding-right: 24px;
}}
QWidget#GlobalHeader QPushButton::menu-indicator, QWidget#Sidebar QPushButton::menu-indicator,
QWidget#GlobalHeader QToolButton::menu-indicator, QWidget#WorkbenchHeader QToolButton::menu-indicator,
QWidget#GlobalHeader QToolButton::menu-arrow, QWidget#WorkbenchHeader QToolButton::menu-arrow {{
    image: url("{_MENU_CHEVRON}");
}}
QWidget#GlobalHeader QPushButton::menu-indicator:disabled, QWidget#Sidebar QPushButton::menu-indicator:disabled,
QWidget#GlobalHeader QToolButton::menu-indicator:disabled, QWidget#WorkbenchHeader QToolButton::menu-indicator:disabled,
QWidget#GlobalHeader QToolButton::menu-arrow:disabled, QWidget#WorkbenchHeader QToolButton::menu-arrow:disabled {{
    image: url("{_MENU_CHEVRON_DISABLED}");
}}
'''

# Style the native spin box, not its embedded editor or its input behavior.
SPIN_BOX_QSS = f'''
QSpinBox, QDoubleSpinBox {{
    background: {SURFACE}; border: 1px solid #CDD6DE; border-radius: 4px;
    padding: 5px 8px; min-height: 20px; min-width: 36px;
    spincontrol-disable-on-bounds: 1;
}}
QSpinBox:disabled, QDoubleSpinBox:disabled,
QSpinBox:read-only, QDoubleSpinBox:read-only {{ background: {BACKGROUND}; color: {MUTED}; }}
QSpinBox QLineEdit, QDoubleSpinBox QLineEdit {{
    background: transparent; border: none; padding: 0; min-height: 0;
}}
QSpinBox::up-button, QDoubleSpinBox::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border; position: absolute; right: 1px; width: 24px; height: 14px;
    background: transparent; border: none; border-left: 1px solid {BORDER};
}}
QSpinBox::up-button, QDoubleSpinBox::up-button {{ subcontrol-position: top right; top: 1px; border-top-right-radius: 3px; }}
QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-position: bottom right; bottom: 1px; border-bottom-right-radius: 3px; }}
QSpinBox::up-button:hover:enabled, QDoubleSpinBox::up-button:hover:enabled,
QSpinBox::down-button:hover:enabled, QDoubleSpinBox::down-button:hover:enabled {{ background: {V13_PALETTE.hover_background}; }}
QSpinBox::up-button:pressed:enabled, QDoubleSpinBox::up-button:pressed:enabled,
QSpinBox::down-button:pressed:enabled, QDoubleSpinBox::down-button:pressed:enabled {{ background: {V13_PALETTE.selected_background}; }}
QSpinBox::up-button:off, QDoubleSpinBox::up-button:off,
QSpinBox::down-button:off, QDoubleSpinBox::down-button:off {{ background: transparent; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url("{_SPIN_UP}"); width: 12px; height: 12px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url("{_SPIN_DOWN}"); width: 12px; height: 12px; }}
QSpinBox::up-arrow:off, QDoubleSpinBox::up-arrow:off,
QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled {{ image: url("{_SPIN_UP_DISABLED}"); }}
QSpinBox::down-arrow:off, QDoubleSpinBox::down-arrow:off,
QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled {{ image: url("{_SPIN_DOWN_DISABLED}"); }}
'''

SHELL_QSS = f'''
QMainWindow, QWidget#WorkbenchRoot {{ background: {BACKGROUND}; color: {TEXT}; }}
QWidget#GlobalHeader, QWidget#WorkbenchHeader {{ background: {HEADER}; color: white; }}
QWidget#WorkbenchHeader > QLabel, QWidget#WorkbenchHeader > QToolButton,
QWidget#WorkbenchHeader > QMenuBar {{ color: white; background: transparent; border: none; }}
QWidget#WorkbenchHeader > QToolButton, QWidget#WorkbenchHeader > QMenuBar::item {{
    padding: 5px; border: 1px solid transparent; border-radius: 5px; background: transparent;
}}
QWidget#WorkbenchHeader > QToolButton:hover, QWidget#WorkbenchHeader > QMenuBar::item:selected {{ background: #166569; }}
QWidget#WorkbenchHeader > QToolButton:enabled:pressed {{ background: #064D50; }}
QWidget#WorkbenchHeader > QMenuBar::item:selected {{ border-color: #8FCFE6; }}
QWidget#GlobalHeader QLabel {{ color: white; background: transparent; }}
QWidget#GlobalHeader QPushButton {{ color: white; border: none; background: transparent; }}
QWidget#GlobalHeader QPushButton:hover {{ background: {BRAND}; }}
QWidget#GlobalHeader QPushButton:disabled {{ color: #87A9AA; }}
QWidget#GlobalHeader QToolButton {{ color: white; background: transparent; border: none; padding: 7px; }}
QWidget#GlobalHeader QToolButton:disabled {{ color: #87A9AA; }}
QWidget#Sidebar, QTreeView#ProjectNavigation {{ background: {NAVIGATION}; color: #DDECEF; border: none; }}
QWidget#Sidebar QLabel {{ color: #C1D6DA; }}
QWidget#Sidebar QPushButton {{ text-align: left; color: white; border: none; background: transparent; }}
QWidget#Sidebar QPushButton:hover, QWidget#Sidebar QPushButton:checked {{ background: {BRAND}; }}
QTreeView#ProjectNavigation::item {{ padding: 7px 3px; }}
QTreeView#ProjectNavigation {{ show-decoration-selected: 0; }}
QTreeView#ProjectNavigation::item:selected {{ background: transparent; color: white; }}
QSplitter::handle {{ background: {BACKGROUND}; }}
QSplitter::handle:hover {{ background: #C6DEDC; }}
QStatusBar {{ background: {SURFACE}; color: {MUTED}; border-top: 1px solid {BORDER}; }}
''' + DARK_MENU_INDICATOR_QSS

COMPONENT_QSS = f'''
QWidget {{ color: {TEXT}; outline: none; }}
QDialog {{ background: {BACKGROUND}; }}
QToolTip {{ color: {SURFACE}; background: {TEXT}; border: 1px solid {V13_PALETTE.navigation}; padding: 4px 7px; }}
QLabel {{ background: transparent; }}
QFrame#ModuleHeader {{ background: {BACKGROUND}; border: none; border-bottom: 1px solid {BORDER}; }}
QLabel#ModuleSymbol {{ background: {V13_PALETTE.hover_background}; border: 1px solid {BORDER}; border-radius: 7px; }}
QLabel#ModuleScope {{ color: {MUTED}; font-size: 14px; }}
QWidget[moduleWorkspace="true"] {{ background: {BACKGROUND}; }}
QWidget[moduleSurface="true"] {{ background: {SURFACE}; }}
QPlainTextEdit[moduleSurface="true"] {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 5px; }}
QLabel[role="title"] {{ font-size: 18px; font-weight: 700; }}
QLabel[role="section"] {{ font-size: 14px; font-weight: 600; }}
QLabel[role="metric"] {{ font-size: 26px; font-weight: 700; }}
QLabel[role="muted"] {{ color: {MUTED}; }}
QLabel[requiredInput="true"] {{ color: {V13_PALETTE.error.text}; }}
QFrame[card="true"] {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 8px; }}
QFrame[attention="true"] {{ border-color: #F0B7B7; }}
QPushButton {{ background: white; border: 1px solid #CDD6DE; border-radius: 4px; padding: 6px 12px; min-height: 20px; }}
QPushButton:enabled:hover {{ border-color: {BRAND}; color: {V13_PALETTE.selected}; background: {V13_PALETTE.hover_background}; }}
QPushButton:enabled:pressed {{ background: {V13_PALETTE.selected_background}; }}
QPushButton:disabled {{ color: {MUTED}; background: {BACKGROUND}; border-color: {BORDER}; }}
QPushButton[kind="primary"], QPushButton:checked {{ color: white; background: {BRAND}; border-color: {BRAND}; }}
QPushButton[kind="primary"]:enabled:hover, QPushButton:checked:enabled:hover {{ color: white; background: {V13_PALETTE.hover}; }}
QPushButton[kind="primary"]:enabled:pressed {{ color: white; background: {V13_PALETTE.selected}; }}
QPushButton[kind="danger"] {{ color: white; background: {DANGER}; border-color: {DANGER}; }}
QToolButton[kind="primary"] {{ color: white; background: {BRAND}; border: 1px solid {BRAND}; border-radius: 4px; padding: 6px 18px; min-height: 20px; }}
QToolButton[kind="primary"]:enabled:hover {{ background: {V13_PALETTE.hover}; }}
QToolButton[kind="primary"]:enabled:pressed {{ background: {V13_PALETTE.selected}; }}
QToolButton[kind="primary"]::menu-button {{ width: 20px; border-left: 1px solid white; }}
QToolButton[kind="primary"]:disabled {{ color: #9CA3AF; background: #F3F4F6; border-color: {BORDER}; }}
QPushButton[kind="primary"]:disabled, QPushButton[kind="danger"]:disabled {{ color: {MUTED}; background: {BACKGROUND}; border-color: {BORDER}; }}
QPushButton[busyGrace="true"]:disabled {{ background: white; color: {TEXT}; border-color: #CDD6DE; }}
QPushButton[kind="primary"][busyGrace="true"]:disabled,
QToolButton[kind="primary"][busyGrace="true"]:disabled {{ background: {BRAND}; color: white; border-color: {BRAND}; }}
QPushButton[kind="danger"][busyGrace="true"]:disabled {{ background: {DANGER}; color: white; border-color: {DANGER}; }}
QPushButton[kind="link"] {{ color: {BRAND}; border: none; background: transparent; padding: 2px; }}
QPushButton[channelTile="true"] {{ padding: 4px 5px; }}
QLineEdit, QComboBox {{ background: white; border: 1px solid #CDD6DE; border-radius: 4px; padding: 5px 8px; min-height: 20px; }}
QLineEdit:read-only, QLineEdit:disabled, QComboBox:disabled {{ background: {BACKGROUND}; color: {MUTED}; }}
QCheckBox:disabled {{ color: {MUTED}; }}
QProgressBar {{ border: none; background: #E2E7EC; border-radius: 4px; min-height: 8px; max-height: 8px; }}
QProgressBar::chunk {{ background: {BRAND}; border-radius: 4px; }}
QTabBar::tab {{ padding: 10px 14px; border-bottom: 2px solid transparent; background: transparent; }}
QTabBar::tab:selected {{ color: {V13_PALETTE.selected}; border-bottom: 2px solid {V13_PALETTE.brand}; font-weight: 600; }}
QTabBar::tab:enabled:hover:!selected {{ background: {V13_PALETTE.hover_background}; background-clip: padding; }}
QTabBar::tab:enabled:selected {{ background: {V13_PALETTE.selected_background}; background-clip: padding; }}
QTabBar::tab:disabled {{ color: #9CA3AF; }}
QTabWidget::pane {{ border: 1px solid {BORDER}; background: {BACKGROUND}; border-radius: 5px; }}
QWidget#ConfigurationPage {{ background: {SURFACE}; }}
QWidget#ConfigurationViewport {{ background: {BACKGROUND}; }}
QWidget#SystemHealthDetails {{ background: {SURFACE}; }}
QTableView {{ background: {SURFACE}; border: 1px solid {BORDER}; gridline-color: {BORDER}; selection-background-color: {V13_PALETTE.selected_background}; selection-color: {TEXT}; }}
QListWidget::item:enabled:selected, QTreeWidget::item:enabled:selected {{
    background: {V13_PALETTE.selected_background}; color: {TEXT};
}}
QListWidget::item:focus, QTreeView::item:focus, QTableView::item:focus {{ outline: none; border: none; }}
QHeaderView::section {{ background: #EEF4F6; color: #41576A; border: none; border-bottom: 1px solid {BORDER}; padding: 7px; }}
QPlainTextEdit {{ background: #FAFCFE; border: 1px solid {BORDER}; border-radius: 4px; padding: 4px; }}
QScrollArea {{ background: transparent; border: none; }}
QCheckBox, QRadioButton {{ spacing: 6px; }}
''' + SPIN_BOX_QSS + MENU_INDICATOR_QSS


WORKBENCH_QSS = f'''
QWidget#WorkbenchRoot {{ background: {V13_PALETTE.background}; color: {V13_PALETTE.text}; }}
QToolBar#GlobalHeader {{ background: {HEADER}; min-height: 48px; spacing: 4px; padding: 0 10px; border: none; }}
QToolBar#GlobalHeader QToolButton, QToolBar#GlobalHeader QPushButton {{
    color: white; background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 5px;
}}
QToolBar#GlobalHeader QToolButton:hover:enabled, QToolBar#GlobalHeader QPushButton:hover:enabled {{ background: #166569; }}
QToolBar#GlobalHeader QToolButton:enabled:pressed, QToolBar#GlobalHeader QPushButton:enabled:pressed,
QWidget#Sidebar QPushButton:enabled:pressed {{ background: #064D50; }}
QToolBar#GlobalHeader::separator {{ background: #366069; width: 1px; margin: 13px 5px; }}
QToolBar#GlobalHeader QToolButton:disabled, QToolBar#GlobalHeader QPushButton:disabled {{ color: #9FB4BC; }}
QToolBar#GlobalHeader QToolButton#qt_toolbar_ext_button {{ padding: 0; }}
QToolBar#GlobalHeader QToolButton[popupMode="1"],
QToolBar#GlobalHeader QToolButton[popupMode="2"] {{ padding-right: 24px; }}
QToolBar#GlobalHeader QToolButton::menu-button {{ width: 17px; border: none; background: transparent; }}
QWidget#Sidebar {{ background: {NAVIGATION}; }}
QWidget#Sidebar QLineEdit {{ background: #124955; color: white; border: 1px solid #37606A; }}
QWidget#Sidebar QPushButton {{ padding: 5px 8px; border-radius: 6px; }}
QWidget#Sidebar QPushButton:checked {{ background: #156761; }}
QWidget#Sidebar QPushButton:disabled {{ color: #91ACB4; }}
QTreeView#ProjectNavigation::item {{ padding: 8px 3px; border-radius: 5px; }}
QTreeView#ProjectNavigation::item:hover {{ background: transparent; }}
QFrame[card="true"] {{ border: 1px solid {V13_PALETTE.border}; border-radius: 9px; }}
QPushButton[overviewMetric="true"] {{ background: {V13_PALETTE.surface};
    border: 1px solid {V13_PALETTE.border}; border-radius: 9px; padding: 0; }}
QPushButton[overviewMetric="true"]:hover {{ background: {V13_PALETTE.hover_background}; border-color: {V13_PALETTE.brand}; }}
QPushButton[overviewMetric="true"]:pressed {{ background: {V13_PALETTE.selected_background}; }}
QPushButton[inlinePowerMetric="true"] {{ background: transparent; border: none; border-radius: 5px; padding: 0; }}
QPushButton[inlinePowerMetric="true"]:enabled:hover {{ background: {V13_PALETTE.hover_background}; }}
QPushButton[inlinePowerMetric="true"]:enabled:pressed {{ background: {V13_PALETTE.selected_background}; }}
QLabel[role="title"] {{ font-size: 22px; font-weight: 700; color: {V13_PALETTE.text}; }}
QLabel[role="section"] {{ font-size: 14px; color: {V13_PALETTE.text}; }}
QLabel[role="muted"] {{ color: {V13_PALETTE.muted}; }}
QLabel[requiredInput="true"] {{ color: {V13_PALETTE.error.text}; }}
QLabel[role="metric"] {{ font-size: 25px; font-weight: 700; color: {V13_PALETTE.text}; }}
QPushButton, QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{ border-radius: 6px; }}
QPushButton[kind="primary"]:enabled {{ background: {V13_PALETTE.brand}; }}
QPushButton[kind="primary"]:hover {{ background: {V13_PALETTE.hover}; }}
QPushButton[kind="primary"]:enabled:pressed {{ background: {V13_PALETTE.selected}; }}
QPushButton[kind="danger"]:enabled {{ background: #FDECEC; color: #991B1B; border: 1px solid #EAB2B2; }}
QPushButton[kind="danger"]:hover {{ background: #F7D9D9; }}
QPushButton[kind="danger"]:enabled:pressed {{ background: #F3C7C7; }}
QPushButton[kind="danger"][busyGrace="true"]:disabled {{ background: #FDECEC; color: #991B1B; border-color: #EAB2B2; }}
QPushButton[viewMode="true"]:checked {{ color: {V13_PALETTE.selected}; background: {V13_PALETTE.selected_background};
                                          border: 1px solid #B8DCD6; }}
QTabBar::tab {{ padding: 8px 12px; }}
QHeaderView::section {{ background: #EEF4F6; color: #41576A; font-weight: 600; padding: 5px 7px; }}
QTableView {{ border: 1px solid {V13_PALETTE.border}; border-radius: 6px; alternate-background-color: #F8FAFC; }}
QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
    background: #B5C5CE; border: 1px solid {V13_PALETTE.background}; border-radius: 5px;
}}
QScrollBar::handle:hover {{ background: #879CA9; }}
QPlainTextEdit {{ background: #F7F9FC; border-color: {V13_PALETTE.border}; border-radius: 6px; }}
QFrame[sectionBand="true"] {{ background: white; border: 1px solid {V13_PALETTE.border}; border-radius: 9px; }}
QWidget[executionPage="true"] {{ background: {V13_PALETTE.background}; }}
''' + DARK_MENU_INDICATOR_QSS


def assert_gui_thread():
    app = QApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise RuntimeError('Qt presentation updates require the GUI main thread')


class _TransientLayer(QWidget):
    """Short, mouse-transparent feedback. The parent owns both layer and animation."""

    def __init__(self, parent, duration):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(duration)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self._redraw)
        self.animation.finished.connect(self.hide)
        self.hide()

    def _redraw(self):
        self.update()

    def play(self, start, end):
        self.animation.stop()
        self.animation.setStartValue(start)
        self.animation.setEndValue(end)
        self.setGeometry(self.parentWidget().rect())
        self.raise_()
        self.show()
        self.animation.start()

    def hideEvent(self, event):
        self.animation.stop()
        # Do not leave a visible overlay if a hidden parent is reopened.
        if not self.isHidden():
            self.hide()
        super().hideEvent(event)


class _StatusFlash(_TransientLayer):
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.animation.currentValue())
        painter.drawRoundedRect(self.rect(), 6, 6)
        painter.end()


def flash_status(widget, state):
    """Call once on an observed transition. Pass None to reset on a scope change."""
    assert_gui_thread()
    layer = getattr(widget, '_status_flash', None)
    if not widget.isVisible() or state is None:
        if layer is not None:
            layer.hide()
        return
    color = QColor({'error': DANGER, 'recovered': SUCCESS}[state])
    if layer is None:
        layer = widget._status_flash = _StatusFlash(widget, 540)
    color.setAlpha(50)
    layer.play(color, QColor(color.red(), color.green(), color.blue(), 0))


class _TabSlide(_TransientLayer):
    """Move only the underline. Labels, keyboard focus and pages change immediately."""

    def __init__(self, tabs):
        super().__init__(tabs, 150)
        self.index = tabs.currentIndex()
        self._input = False
        tabs.installEventFilter(self)
        tabs.currentChanged.connect(self.slide)

    def eventFilter(self, tabs, event):
        kind = event.type()
        if kind in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress):
            self._input = True
            self.index = tabs.currentIndex()
        elif kind in (QEvent.Type.KeyRelease, QEvent.Type.MouseButtonRelease, QEvent.Type.FocusOut):
            self._input = False
        elif kind in (QEvent.Type.Hide, QEvent.Type.Resize):
            self._input = False
            self.hide()
        return False

    def slide(self, index):
        tabs = self.parentWidget()
        previous, self.index = self.index, index
        # Keep the native underline for offscreen tabs and rapid keyboard reversals.
        if not self._input or not self.isHidden() or not tabs.isVisible() or not (
                0 <= previous < tabs.count() and 0 <= index < tabs.count()):
            self.hide()
            return
        before, after = tabs.tabRect(previous), tabs.tabRect(index)
        if (not tabs.rect().contains(before) or not tabs.rect().contains(after)
                or before.bottom() != after.bottom() or tabs.count() < 2):
            return
        self.play(QRect(before.left(), before.bottom() - 1, before.width(), 2),
                  QRect(after.left(), after.bottom() - 1, after.width(), 2))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.animation.endValue(), QColor(V13_PALETTE.selected_background))
        painter.fillRect(self.animation.currentValue(), QColor(BRAND))
        painter.end()


def install_tab_motion(tabs):
    if not hasattr(tabs, '_slide'):
        tabs._slide = _TabSlide(tabs)


def apply_theme(app, points=None):
    preferences = getattr(app, 'dutpilot_column_widths', None)
    user_selected = points is not None
    if not user_selected:
        points = preferences.font_points() if preferences else 9
    if points not in FONT_PRESETS:
        points = 9
    changed = points != base_points()
    app.dutpilot_base_points = points
    app.setFont(QFont('Microsoft YaHei UI', points))
    app.setStyleSheet(sized_stylesheet(COMPONENT_QSS + SHELL_QSS))
    if changed:
        refresh_widgets(app)
    if preferences and changed and user_selected:
        preferences.remember_font_points(points)


def label(text, role='', parent=None):
    widget = QLabel(str(text), parent)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if role:
        widget.setProperty('role', role)
    return widget


class BusyButtonAppearance:
    """Delay only the disabled appearance of already enabled buttons during local reads."""

    def __init__(self, parent):
        self._busy = False
        self._buttons = ()
        self._timer = QTimer(parent)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._clear)

    @staticmethod
    def _mark(widget, enabled):
        widget.setProperty('busyGrace', enabled)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()

    def update(self, busy, *buttons, transient=True):
        if busy and transient and not self._busy:
            self._buttons = tuple(widget for widget in buttons if widget.isEnabled())
            for widget in self._buttons:
                self._mark(widget, True)
            if self._buttons:
                self._timer.start()
        elif not busy or not transient:
            self._clear()
        self._busy = busy

    def _clear(self):
        self._timer.stop()
        for widget in self._buttons:
            self._mark(widget, False)
        self._buttons = ()


class _ActionButton(QPushButton):
    """Blend native QSS states without changing stylesheets or control geometry."""

    _hover = None

    def enterEvent(self, event):
        super().enterEvent(event)
        if self.isEnabled() and not self.isDown():
            if self._hover is None:
                self._hover = QVariantAnimation(self)
                self._hover.setDuration(100)
                self._hover.setEasingCurve(QEasingCurve.Type.OutCubic)
                self._hover.setStartValue(0.0)
                self._hover.setEndValue(1.0)
                self._hover.valueChanged.connect(self.update)
            self._hover.start()

    def leaveEvent(self, event):
        if self._hover is not None:
            self._hover.stop()
        super().leaveEvent(event)

    def hideEvent(self, event):
        if self._hover is not None:
            self._hover.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        if self._hover is None or not self.underMouse() or self.isDown() or not self.isEnabled():
            return super().paintEvent(event)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        painter = QStylePainter(self)
        if self._hover.state() == QVariantAnimation.State.Running:
            option.state &= ~QStyle.StateFlag.State_MouseOver
            painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
            painter.setOpacity(self._hover.currentValue())
        option.state |= QStyle.StateFlag.State_MouseOver
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
        painter.end()


def button(text, callback=None, kind='', parent=None):
    widget = _ActionButton(text, parent)
    if kind:
        widget.setProperty('kind', kind)
    if callback is not None:
        widget.clicked.connect(callback)
    return widget


def card(parent=None):
    widget = QFrame(parent)
    widget.setProperty('card', True)
    return widget


def status_style(state):
    from .showcase_components import project_status_style
    style = project_status_style(state)
    return f'color: {style.ink}; background: {style.background}; border-radius: 10px; padding: 3px 10px; font-weight: 600;'
