"""Shared Qt design tokens and small shell/component stylesheets."""
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import NamedTuple

from PySide6.QtCore import QThread, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QPushButton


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
# Keep the public names used by existing windows on the same palette.
BRAND = V13_PALETTE.brand
HEADER = NAVIGATION = V13_PALETTE.navigation
BACKGROUND = V13_PALETTE.background
SURFACE = V13_PALETTE.surface
TEXT = V13_PALETTE.text
MUTED = V13_PALETTE.muted
BORDER = V13_PALETTE.border

SHELL_QSS = f'''
QMainWindow, QWidget#WorkbenchRoot {{ background: {BACKGROUND}; color: {TEXT}; }}
QWidget#GlobalHeader, QWidget#WorkbenchHeader {{ background: {HEADER}; color: white; }}
QWidget#WorkbenchHeader > QLabel, QWidget#WorkbenchHeader > QToolButton,
QWidget#WorkbenchHeader > QMenuBar {{ color: white; background: transparent; border: none; }}
QWidget#WorkbenchHeader > QToolButton, QWidget#WorkbenchHeader > QMenuBar::item {{
    padding: 5px; border: 1px solid transparent; border-radius: 5px; background: transparent;
}}
QWidget#WorkbenchHeader > QToolButton:hover, QWidget#WorkbenchHeader > QMenuBar::item:selected {{ background: #166569; }}
QWidget#WorkbenchHeader > QToolButton:focus, QWidget#WorkbenchHeader > QMenuBar::item:selected {{ border-color: #8FCFE6; }}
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
QTreeView#ProjectNavigation::item:selected {{ background: {BRAND}; color: white; }}
QSplitter::handle {{ background: {BACKGROUND}; }}
QSplitter::handle:hover {{ background: #C6DEDC; }}
QStatusBar {{ background: {SURFACE}; color: {MUTED}; border-top: 1px solid {BORDER}; }}
'''

COMPONENT_QSS = f'''
QWidget {{ color: {TEXT}; }}
QDialog {{ background: {BACKGROUND}; }}
QToolTip {{ color: {SURFACE}; background: {TEXT}; border: 1px solid {V13_PALETTE.navigation}; padding: 4px 7px; }}
QLabel {{ background: transparent; }}
QLabel[role="title"] {{ font-size: 18px; font-weight: 700; }}
QLabel[role="section"] {{ font-size: 14px; font-weight: 600; }}
QLabel[role="metric"] {{ font-size: 26px; font-weight: 700; }}
QLabel[role="muted"] {{ color: {MUTED}; }}
QFrame[card="true"] {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 8px; }}
QFrame[attention="true"] {{ border-color: #F0B7B7; }}
QPushButton {{ background: white; border: 1px solid #CDD6DE; border-radius: 4px; padding: 6px 12px; min-height: 20px; }}
QPushButton:enabled:hover {{ border-color: {BRAND}; color: {V13_PALETTE.selected}; background: {V13_PALETTE.hover_background}; }}
QPushButton:enabled:pressed {{ background: {V13_PALETTE.selected_background}; }}
QPushButton:focus {{ border-color: {V13_PALETTE.info}; }}
QPushButton:disabled {{ color: {MUTED}; background: {BACKGROUND}; border-color: {BORDER}; }}
QPushButton[kind="primary"], QPushButton:checked {{ color: white; background: {BRAND}; border-color: {BRAND}; }}
QPushButton[kind="primary"]:enabled:hover, QPushButton:checked:enabled:hover {{ color: white; background: {V13_PALETTE.hover}; }}
QPushButton[kind="primary"]:enabled:pressed {{ color: white; background: {V13_PALETTE.selected}; }}
QPushButton[kind="primary"]:focus, QPushButton[kind="danger"]:focus {{ border-color: {V13_PALETTE.info}; }}
QPushButton[kind="danger"] {{ color: white; background: {DANGER}; border-color: {DANGER}; }}
QToolButton[kind="primary"] {{ color: white; background: {BRAND}; border: 1px solid {BRAND}; border-radius: 4px; padding: 6px 18px; min-height: 20px; }}
QToolButton[kind="primary"]::menu-button {{ width: 20px; border-left: 1px solid white; }}
QToolButton[kind="primary"]:disabled {{ color: #9CA3AF; background: #F3F4F6; border-color: {BORDER}; }}
QPushButton[kind="primary"]:disabled, QPushButton[kind="danger"]:disabled {{ color: {MUTED}; background: {BACKGROUND}; border-color: {BORDER}; }}
QPushButton[kind="link"] {{ color: {BRAND}; border: none; background: transparent; padding: 2px; }}
QPushButton[channelTile="true"] {{ padding: 4px 5px; }}
QLineEdit, QComboBox {{ background: white; border: 1px solid #CDD6DE; border-radius: 4px; padding: 5px 8px; min-height: 20px; }}
QLineEdit:focus, QComboBox:focus {{ border-color: {BRAND}; }}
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
QWidget#ConfigurationPage, QWidget#ConfigurationViewport {{ background: {BACKGROUND}; }}
QWidget#SystemHealthDetails {{ background: {SURFACE}; }}
QTableView {{ background: {SURFACE}; border: 1px solid {BORDER}; gridline-color: {BORDER}; selection-background-color: {V13_PALETTE.selected_background}; selection-color: {TEXT}; }}
QHeaderView::section {{ background: #EEF4F6; color: #41576A; border: none; border-bottom: 1px solid {BORDER}; padding: 7px; }}
QPlainTextEdit {{ background: #FAFCFE; border: 1px solid {BORDER}; border-radius: 4px; padding: 4px; }}
QScrollArea {{ background: transparent; border: none; }}
QCheckBox {{ spacing: 6px; }}
'''


_WORKBENCH_ICONS = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[3])) / 'assets/icons'
_MENU_CHEVRON = (_WORKBENCH_ICONS / 'menu-chevron.svg').as_posix()
_MENU_CHEVRON_DISABLED = (_WORKBENCH_ICONS / 'menu-chevron-disabled.svg').as_posix()


WORKBENCH_QSS = f'''
QWidget#WorkbenchRoot {{ background: {V13_PALETTE.background}; color: {V13_PALETTE.text}; }}
QToolBar#GlobalHeader {{ background: {HEADER}; min-height: 48px; spacing: 4px; padding: 0 10px; border: none; }}
QToolBar#GlobalHeader QToolButton, QToolBar#GlobalHeader QPushButton {{
    color: white; background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 5px;
}}
QToolBar#GlobalHeader QToolButton:hover:enabled, QToolBar#GlobalHeader QPushButton:hover:enabled {{ background: #166569; }}
QToolBar#GlobalHeader QToolButton:disabled, QToolBar#GlobalHeader QPushButton:disabled {{ color: #9FB4BC; }}
QToolBar#GlobalHeader QToolButton#qt_toolbar_ext_button {{ padding: 0; }}
QToolBar#GlobalHeader QPushButton:has-menu {{ padding-right: 15px; }}
QToolBar#GlobalHeader QPushButton::menu-indicator {{
    subcontrol-origin: padding; subcontrol-position: right center; right: 3px; width: 8px; height: 8px;
}}
/* MenuButtonPopup (1) and InstantPopup (2) reserve room for the chevron. */
QToolBar#GlobalHeader QToolButton[popupMode="1"],
QToolBar#GlobalHeader QToolButton[popupMode="2"] {{ padding-right: 19px; }}
QToolBar#GlobalHeader QToolButton::menu-button {{ width: 17px; border: none; background: transparent; }}
QToolBar#GlobalHeader QToolButton::menu-indicator,
QWidget#Sidebar QPushButton::menu-indicator {{
    subcontrol-origin: padding; subcontrol-position: right center; position: absolute; right: 5px;
}}
QToolBar#GlobalHeader QToolButton::menu-indicator,
QToolBar#GlobalHeader QToolButton::menu-arrow,
QWidget#Sidebar QPushButton::menu-indicator {{
    image: url("{_MENU_CHEVRON}"); width: 12px; height: 12px;
}}
QToolBar#GlobalHeader QToolButton::menu-indicator:disabled,
QToolBar#GlobalHeader QToolButton::menu-arrow:disabled,
QWidget#Sidebar QPushButton::menu-indicator:disabled {{
    image: url("{_MENU_CHEVRON_DISABLED}");
}}
QWidget#Sidebar {{ background: {NAVIGATION}; }}
QWidget#Sidebar QLineEdit {{ background: #124955; color: white; border: 1px solid #37606A; }}
QWidget#Sidebar QPushButton {{ padding: 5px 8px; border-radius: 6px; }}
QWidget#Sidebar QPushButton:has-menu {{ padding-right: 20px; }}
QWidget#Sidebar QPushButton:checked {{ background: #156761; }}
QWidget#Sidebar QPushButton:disabled {{ color: #91ACB4; }}
QTreeView#ProjectNavigation::item {{ padding: 8px 3px; border-radius: 5px; }}
QTreeView#ProjectNavigation::item:hover {{ background: #144E58; }}
QTreeView#ProjectNavigation::item:selected {{ background: #156761; color: white; }}
QFrame[card="true"] {{ border: 1px solid {V13_PALETTE.border}; border-radius: 9px; }}
QPushButton[overviewMetric="true"] {{ background: {V13_PALETTE.surface};
    border: 1px solid {V13_PALETTE.border}; border-radius: 9px; padding: 0; }}
QPushButton[overviewMetric="true"]:hover {{ background: {V13_PALETTE.hover_background}; border-color: {V13_PALETTE.brand}; }}
QPushButton[overviewMetric="true"]:focus {{ border-color: {V13_PALETTE.info}; }}
QLabel[role="title"] {{ font-size: 22px; font-weight: 700; color: {V13_PALETTE.text}; }}
QLabel[role="section"] {{ font-size: 14px; color: {V13_PALETTE.text}; }}
QLabel[role="muted"] {{ color: {V13_PALETTE.muted}; }}
QLabel[role="metric"] {{ font-size: 25px; font-weight: 700; color: {V13_PALETTE.text}; }}
QPushButton, QLineEdit, QComboBox {{ border-radius: 6px; }}
QPushButton:focus, QTabBar:focus {{ border: 1px solid {V13_PALETTE.info}; }}
QWidget#Sidebar QPushButton:focus, QToolBar#GlobalHeader QToolButton:focus,
QToolBar#GlobalHeader QPushButton:focus {{ border: 1px solid #8FCFE6; }}
QPushButton[kind="primary"]:enabled {{ background: {V13_PALETTE.brand}; }}
QPushButton[kind="primary"]:hover {{ background: {V13_PALETTE.hover}; }}
QPushButton[kind="primary"]:enabled:pressed {{ background: {V13_PALETTE.selected}; }}
QPushButton[kind="danger"]:enabled {{ background: #FDECEC; color: #991B1B; border: 1px solid #EAB2B2; }}
QPushButton[kind="danger"]:hover {{ background: #F7D9D9; }}
QPushButton[kind="danger"]:enabled:pressed {{ background: #F3C7C7; }}
QPushButton[viewMode="true"]:checked {{ color: {V13_PALETTE.selected}; background: {V13_PALETTE.selected_background};
                                          border: 1px solid #B8DCD6; }}
QTabBar::tab {{ padding: 8px 12px; }}
QTabBar#ProjectModuleTabs {{
    background: {V13_PALETTE.surface}; border: 1px solid {V13_PALETTE.border}; border-radius: 6px;
    font-size: 13px; font-weight: 600;
}}
QTabBar#ProjectModuleTabs:focus {{ border-color: {V13_PALETTE.info}; }}
QTabBar#ProjectModuleTabs::tab {{
    color: {V13_PALETTE.text}; padding: 9px 12px; border-bottom: 3px solid transparent;
}}
QTabBar#ProjectModuleTabs::tab:enabled:hover:!selected {{
    background: {V13_PALETTE.hover_background}; background-clip: padding;
}}
QTabBar#ProjectModuleTabs::tab:enabled:selected {{
    color: {V13_PALETTE.selected}; background: {V13_PALETTE.selected_background};
    border-bottom-color: {V13_PALETTE.brand};
}}
QTabBar#ProjectModuleTabs::tab:disabled {{ color: {V13_PALETTE.disabled}; }}
QHeaderView::section {{ background: #EEF4F6; color: #41576A; font-weight: 600; padding: 5px 7px; }}
QTableView {{ border: 1px solid {V13_PALETTE.border}; border-radius: 6px; alternate-background-color: #F8FAFC; }}
QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
    background: #B5C5CE; border: 1px solid {V13_PALETTE.background}; border-radius: 5px;
}}
QScrollBar::handle:hover {{ background: #879CA9; }}
QPlainTextEdit {{ background: #F7F9FC; border-color: {V13_PALETTE.border}; border-radius: 6px; }}
QFrame[sectionBand="true"] {{ background: white; border: 1px solid {V13_PALETTE.border}; border-radius: 9px; }}
QWidget[executionPage="true"] {{ background: {V13_PALETTE.background}; }}
'''


def assert_gui_thread():
    app = QApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise RuntimeError('Qt presentation updates require the GUI main thread')


def apply_theme(app):
    app.setFont(QFont('Microsoft YaHei UI', 9))
    app.setStyleSheet(COMPONENT_QSS + SHELL_QSS)


def label(text, role='', parent=None):
    widget = QLabel(str(text), parent)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if role:
        widget.setProperty('role', role)
    return widget


def button(text, callback=None, kind='', parent=None):
    widget = QPushButton(text, parent)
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


def status_badge(text, state, parent=None):
    widget = label(text, parent=parent)
    widget.setStyleSheet(status_style(state))
    return widget
