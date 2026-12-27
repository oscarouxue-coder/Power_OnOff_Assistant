"""Phase navigation and shortcuts for one published project. No device access."""
from PySide6.QtCore import QEvent, Qt, QSize, QSignalBlocker
from PySide6.QtWidgets import (QBoxLayout, QFrame, QGridLayout, QHBoxLayout, QPushButton,
                               QSizePolicy, QTabBar, QToolButton, QVBoxLayout, QWidget)

from src.services.workbench_status_service import TASK_NAMES
from src.ui.qt.showcase_components import semantic_icon
from src.ui.qt.theme import label, install_tab_motion
from src.ui.qt.typography import scaled


PREPARE, MONITOR = range(2)
ACTIVE = frozenset(('queued', 'running', 'stopping', 'finishing'))
UNCERTAIN = frozenset(('unknown', 'reviewed_unknown', 'recovery_required'))
ENDED = frozenset(('completed', 'failed', 'stopped', 'skipped', 'unchecked'))
TASK_LABELS = {**TASK_NAMES, 'network.line_check': '环境检查', 'power.qt_single': '单次电源操作',
               'pretest.start': '挂测前检查', 'aging.resume': '通道续跑', 'service_aging.start': '业务老化',
               'firmware.upgrade': '样机升级'}


def task_caption(project):
    if project.task_operation:
        return TASK_LABELS.get(project.task_operation, '项目任务')
    return '测试' if project.run_id and not project.directory else '项目任务'


def same_aging_batch(project):
    data = project.test_overview or {}
    return bool(project.run_id and project.run_id in (data.get('job_id'), data.get('evidence_run_id')))


def aging_recovered(before, after):
    if not (same_aging_batch(before) and same_aging_batch(after)):
        return False
    for key, problem, recovered in (('rows', 'abnormal', 'healthy'), ('dut_presence', 'offline', 'online')):
        old = {(r['dut_id'], r.get('collector')) for r in before.test_overview.get(key, ()) if r['state'] == problem}
        if any(r['state'] == recovered and (r['dut_id'], r.get('collector')) in old
               for r in after.test_overview.get(key, ())):
            return True
    return False


def entry_phase(project):
    """Only use explicit lifecycle information. A saved mapping is not a health check."""
    state = project.overview_state or project.state
    if project.run_id or project.overview_task_count or project.unresolved_tasks or state in ACTIVE | ENDED | UNCERTAIN:
        return MONITOR
    return PREPARE


def task_notice(project):
    state = project.overview_state or project.state
    if project.overview_task_count or state in ACTIVE:
        return ''
    if project.unresolved_tasks or state in UNCERTAIN:
        return '结果待核实'
    return ''


class StageTabs(QTabBar):
    def __init__(self, parent):
        super().__init__(parent)
        self.setAccessibleName('项目阶段')
        self.setDrawBase(False)
        self.setExpanding(False)
        self.setUsesScrollButtons(True)
        for name in ('测试准备', '运行监控'):
            self.addTab(name)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        install_tab_motion(self)

    def select_snapshot(self, phase):
        self._slide.hide()
        with QSignalBlocker(self):
            self.setCurrentIndex(phase)


class SetupTile(QPushButton):
    def __init__(self, title, icon, source, parent):
        super().__init__(parent)
        self.source = source
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty('overviewMetric', True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        line = QHBoxLayout()
        mark = label('', parent=self)
        mark.setPixmap(semantic_icon(icon).pixmap(18, 18))
        self.title = label(title, 'section', self)
        line.addWidget(mark)
        line.addWidget(self.title, 1)
        line.addWidget(label('›', 'section', self))
        layout.addLayout(line)
        self.value = label('', 'muted', self)
        self.value.setWordWrap(True)
        self.value.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.value)
        self.clicked.connect(source.click)
        source.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.EnabledChange:
            self.setEnabled(watched.isEnabled())
        elif event.type() == QEvent.Type.ToolTipChange:
            self.setToolTip(watched.toolTip() or self.title.text())
        return False

    def update_value(self, name, value):
        self.title.setText(name)
        self.value.setText(value)
        self.setAccessibleName(name + ' · ' + value)
        self.setToolTip(self.source.toolTip() or name)
        self.setEnabled(self.source.isEnabled())


class PreparationPanel(QWidget):
    def __init__(self, parent, environment, config, tool_actions):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.cards = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        layout.addLayout(self.cards)
        self.environment = SetupTile('环境配置', 'topology', environment, self)
        self.config = SetupTile('测试配置', 'sliders', config, self)
        for tile in (self.environment, self.config):
            self.cards.addWidget(tile, 1)
        self.tools = QFrame(self)
        self.tools.setProperty('card', True)
        layout.addWidget(self.tools)
        box = QVBoxLayout(self.tools)
        box.setContentsMargins(14, 9, 14, 12)
        box.addWidget(label('项目工具', 'section', self.tools))
        self.grid = QGridLayout()
        self.grid.setSpacing(7)
        box.addLayout(self.grid)
        self.shortcuts = []
        for action in tool_actions.values():
            control = QToolButton(self.tools)
            control.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            control.setDefaultAction(action)
            control.setText(action.text().rstrip('…'))
            control.setIconSize(QSize(18, 18))
            control.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            control.setCursor(Qt.CursorShape.PointingHandCursor)
            self.shortcuts.append(control)
        self.tools.setStyleSheet("""
            QToolButton {background: #F6F9FB; color: #193747; border: 1px solid #DFE7ED;
                         padding: 8px 4px; border-radius: 6px;}
            QToolButton:hover:enabled {background: #EAF7F5; border-color: #91C9C4;}
            QToolButton:pressed:enabled {background: #D9EFEB;}
            QToolButton:disabled {color: #8395A5;}
        """)
        self._layout_key = None
        self.saved = label('', parent=self)
        self.saved.setTextFormat(Qt.TextFormat.PlainText)
        self.saved.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.saved.setWordWrap(True)
        self.saved.setStyleSheet('padding: 12px; border-radius: 8px; background: white;')
        layout.addWidget(self.saved)
        self.refresh_typography()

    def refresh_typography(self):
        visible = [w for w in self.shortcuts if w.defaultAction().isVisible()]
        minimum = max((w.sizeHint().width() for w in visible), default=110) + 12
        capacity = max(1, (self.width() - 22) // (minimum + self.grid.spacing()))
        columns = min(len(visible), capacity)
        if len(visible) == 6 and columns in (4, 5):
            columns = 3
        self.cards.setDirection(QBoxLayout.Direction.TopToBottom if self.width() < scaled(355)
                                else QBoxLayout.Direction.LeftToRight)
        key = (columns, tuple(visible))
        if key == self._layout_key:
            return
        self._layout_key = key
        for i, control in enumerate(self.shortcuts):
            self.grid.removeWidget(control)
            self.grid.setColumnStretch(i, int(i < columns))
            control.setVisible(control in visible)
        for index, control in enumerate(visible):
            self.grid.addWidget(control, index // columns, index % columns)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.refresh_typography()

    def present(self, project):
        saved = project.saved_channel_bindings
        enabled = [row.number for row in saved or () if row.enabled]
        environment = f'已保存 {len(enabled)} 个启用通道' if saved is not None else '无法读取通道配置'
        if saved is not None and project.mapped_channels is not None:
            mapped = len(set(enabled).intersection(project.mapped_channels))
            environment += f' · 已绑定 {mapped} 台样机'
        self.environment.update_value('环境配置', environment)
        name = '老化计划' if project.project_type == 'service_aging' else '测试配置'
        version = '有未保存草稿' if project.dirty else '已保存版本' if project.saved_revision else '配置版本待核对'
        self.config.update_value(name, project.test_type + ' · ' + version)
        show_saved = bool(enabled and (project.run_id or project.project_type == 'service_aging'))
        self.saved.setVisible(show_saved)
        if show_saved:
            rows = ['已保存的通道映射']
            for row in saved:
                if row.enabled:
                    rows.append('   ·   '.join(filter(None, (f'DUT{row.number:02d}', row.vlan or '未配置网卡',
                                                             row.port or '未配置串口', row.power_output))))
            self.saved.setText('\n'.join(rows))
        self.refresh_typography()
