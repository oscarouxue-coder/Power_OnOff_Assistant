"""Phase navigation and shortcuts for one published project. No device access."""
from PySide6.QtCore import QEvent, Qt, QSize, QSignalBlocker
from PySide6.QtWidgets import (QBoxLayout, QFrame, QGridLayout, QHBoxLayout, QPushButton,
                               QSizePolicy, QTabBar, QToolButton, QVBoxLayout, QWidget)

from src.services.power_run_overview import matching_power_overview
from src.services.workbench_status_service import TASK_NAMES
from src.ui.qt.showcase_components import semantic_icon, StatusBadge
from src.ui.qt.theme import V13_PALETTE, label, button, install_tab_motion
from src.ui.qt.typography import scaled


PREPARE, MONITOR, RESULTS = range(3)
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
    if state in ACTIVE or project.overview_task_count:
        return MONITOR
    if project.unresolved_tasks or state in ENDED | UNCERTAIN:
        return RESULTS
    return MONITOR if project.run_id else PREPARE


class StageTabs(QTabBar):
    def __init__(self, parent):
        super().__init__(parent)
        self.setAccessibleName('项目阶段')
        self.setDrawBase(False)
        self.setExpanding(False)
        self.setUsesScrollButtons(True)
        for name in ('测试准备', '运行监控', '测试结果'):
            self.addTab(name)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._identity = None
        self._active = False
        install_tab_motion(self)
        self.result_pending = False

    def select_snapshot(self, phase):
        self._slide.hide()
        with QSignalBlocker(self):
            self.setCurrentIndex(phase)

    def select_admitted(self, project):
        self.select_snapshot(MONITOR)
        # A short run can finish before the UI polls the first admitted snapshot.
        self.result_pending = entry_phase(project) == RESULTS

    def present(self, project, *, entering=False):
        # A post-run resume temporarily displays the recovery job and then the original job.
        owner = project.power_history_job if project.resume_detail and project.power_history_job else (
            project.history_job or project.run_id)
        identity = (project.project_id, owner)
        active = entry_phase(project) == MONITOR and (
            (project.overview_state or project.state) in ACTIVE or project.overview_task_count > 0)
        if entering or self._identity is None or self._identity[0] != project.project_id:
            self.result_pending = False
            self.select_snapshot(entry_phase(project))
        elif self._identity != identity:
            self.result_pending = False
        elif self._active and not active and self.currentIndex() != RESULTS:
            self.result_pending = entry_phase(project) == RESULTS
        if active or self.currentIndex() == RESULTS:
            self.result_pending = False
        self._identity, self._active = identity, active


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


class ResultPanel(QFrame):
    def __init__(self, parent, shortcut, handover):
        super().__init__(parent)
        self.setProperty('card', True)
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 12, 14, 12)
        title = QHBoxLayout()
        self.badge = StatusBadge()
        title.addWidget(self.badge)
        self.summary = label('', 'section', self)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        title.addWidget(self.summary, 1)
        box.addLayout(title)
        self.buttons = QGridLayout()
        box.addLayout(self.buttons)
        self.actions = (
            button('任务历史…', lambda: shortcut('history')),
            button('原始日志…', lambda: shortcut('logs')),
            button('复制交接摘要', lambda: handover(False)),
            button('导出交接摘要…', lambda: handover(True)),
        )
        self._columns = 0
        self.receipts = QWidget(self)
        self._grid = QGridLayout(self.receipts)
        self._grid.setContentsMargins(0, 2, 0, 0)
        self._grid.setSpacing(4)
        self._cells = []
        self._grid_key = None
        box.addWidget(self.receipts)
        self.refresh_typography()

    def present(self, project):
        self.badge.set_project_state(project.state, project.state_text)
        state = project.overview_state or project.state
        if project.overview_task_count or state in ACTIVE:
            text = '当前任务尚未结束'
        elif project.unresolved_tasks or state in UNCERTAIN:
            text = '结果待核实 · 请核对任务历史'
        elif state in ENDED:
            text = ' · '.join(filter(None, (task_caption(project), project.finished_text or project.started_text)))
        else:
            text = '暂无已确认的任务结果'
        self.summary.setText(text)
        evidence = []
        if state in ENDED and not project.overview_task_count:
            if project.project_type == 'service_aging' and not same_aging_batch(project):
                evidence.append(('未匹配到本次任务的业务观测，请核对任务历史', False))
            if project.project_type == 'power_cycle':
                overview = matching_power_overview(project)
                if overview.get('caught_up') is False:
                    evidence.append(('本批次回执尚未核对完整', False))
                for row in overview.get('rows', ()):
                    values = [str(row[k]) if type(row.get(k)) is int else '—' for k in ('completed', 'success', 'failure')]
                    evidence.append((f"{row['label']}    已完成 {values[0]} 轮    成功 {values[1]}    失败 {values[2]}",
                                     type(row.get('failure')) is int and row['failure'] > 0))
                if not evidence and project.task_operation in ('aging.start', 'aging.resume', '_on_start'):
                    evidence.append(('暂无可核对的本批次逐台回执', False))
        self._show_receipts(evidence)
        logs = self.actions[1]
        logs.setEnabled(bool(project.history_job))
        logs.setToolTip('查看本次任务的原始事件' if project.history_job else '未匹配到原任务，请从任务历史核对')

    def _show_receipts(self, evidence):
        while len(self._cells) > len(evidence):
            cell = self._cells.pop()
            self._grid.removeWidget(cell)
            cell.hide()
            cell.deleteLater()
        for index, (text, failed) in enumerate(evidence):
            if index >= len(self._cells):
                cell = label('', parent=self.receipts)
                cell.setWordWrap(True)
                cell.setTextFormat(Qt.TextFormat.PlainText)
                cell.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                self._cells.append(cell)
            cell = self._cells[index]
            if cell.text() != text:
                cell.setText(text)
            tone = V13_PALETTE.error if failed else V13_PALETTE.neutral
            style = f'padding: 4px 9px; border-radius: 4px; color: {tone.text}; background: {tone.background};'
            if cell.styleSheet() != style:
                cell.setStyleSheet(style)
        self.receipts.setVisible(bool(evidence))
        self.refresh_typography()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.refresh_typography()

    def refresh_typography(self):
        columns = 2 if len(self._cells) > 1 and self.width() >= scaled(640) else 1
        key = (columns, len(self._cells))
        if key != self._grid_key:
            self._grid_key = key
            self._grid.setColumnStretch(0, 1)
            self._grid.setColumnStretch(1, int(columns == 2))
            for index, cell in enumerate(self._cells):
                self._grid.addWidget(cell, index // columns, index % columns)
        minimum = max(w.sizeHint().width() for w in self.actions) + 10
        count = next(n for n in (4, 2, 1) if n == 1 or self.width() >= minimum * n + 28)
        if self._columns != count:
            self._columns = count
            for index, control in enumerate(self.actions):
                self.buttons.addWidget(control, index // count, index % count)
                self.buttons.setColumnStretch(index, int(index < count))
