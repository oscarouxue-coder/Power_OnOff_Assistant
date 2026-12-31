"""Project presentation: run metrics, channels and configuration."""
from collections import Counter
from datetime import datetime
from src.services.workbench_guidance import preparation, handover, power_activity, power_alert, setup_summary, snapshot_summary
from src.ui.qt.blocker_review import ReviewFeedback
from functools import partial
from html import escape
import re

from src.ui.qt.typography import scaled, set_row_height, set_sized_style
from src.ui.qt.showcase_components import ModuleHeader, ElidedCaption
from src.ui.qt.layout_preferences import SplitterLayout
from PySide6.QtGui import QColor, QFont, QIcon
from PySide6.QtCore import QRect, QEvent, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (QBoxLayout, QDialog, QDialogButtonBox, QFormLayout, QFrame, QGridLayout,
    QAbstractItemView, QApplication, QComboBox, QHBoxLayout, QMenu, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QSplitter, QStackedWidget, QStyle, QStyleOptionButton, QStylePainter, QTableView, QVBoxLayout, QWidget)
from src.ui.qt.channel_table_model import ChannelTableModel
from src.ui.qt.project_stages import (PREPARE, MONITOR, StageTabs, PreparationPanel,
                                      entry_phase, task_notice, aging_recovered, same_aging_batch)
from src.ui.qt.progress_widgets import SyncedProgressBar
from src.ui.qt.power_metric_detail import POWER_METRIC_LABELS, PowerMetricDetailDialog
from src.models.project_profile import COLLECTOR_LABELS
from src.ui.qt.test_type_panel import SOURCE, TestTypePanel, history_datetime
from src.ui.qt.aging_inspection_preview import AgingInspectionEntry
from src.ui.qt.showcase_components import (MetricCard, STATUS_STYLES, StatusBadge, SymbolView,
                                           semantic_icon, test_type_symbol)
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.theme import (BRAND, GAP, MUTED, V13_PALETTE, assert_gui_thread, button, card, flash_status, label)


TOOL_ITEMS = (
    ('自动上/下电', 'power-cycle'), ('样机升级', 'upload'),
    ('写样机参数', 'edit'), ('ONU注册', 'network-unit'), ('串口日志', 'terminal'),
    ('DUT配置', 'devices'),
)


class ChannelTile(QPushButton):
    """Keep the native button's hit target and render the channel identity separately."""
    def fit_text_height(self):
        minimum = scaled(36) + 2 * (self.fontMetrics().height() + 2)
        self.setMinimumHeight(max(minimum, self.sizeHint().height()))

    def paintEvent(self, event):
        painter = QStylePainter(self)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ''
        option.icon = QIcon()
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
        rect = self.rect().adjusted(10, 5, -10, -5)
        lines = self.text().splitlines()
        identity, _, state = lines[0].partition('  ')
        title = QFont(self.font())
        title.setPixelSize(scaled(15))
        title.setBold(True)
        painter.setFont(title)
        title_width = painter.fontMetrics().horizontalAdvance(identity)
        top = QRect(rect.x(), rect.y(), rect.width(), scaled(22))
        painter.setPen(QColor(V13_PALETTE.text))
        painter.drawText(top, Qt.AlignmentFlag.AlignVCenter, identity)
        painter.setFont(self.font())
        status_width = min(max(0, rect.width() - title_width - 18), painter.fontMetrics().horizontalAdvance(state) + 2)
        status = QRect(rect.right() - status_width, rect.y(), status_width, scaled(22))
        self.icon().paint(painter, QRect(status.left() - 16, rect.y() + 4, 14, 14))
        painter.drawText(status, Qt.AlignmentFlag.AlignVCenter, state)
        detail_lines = [line for line in lines[1:] if line != '已选']
        y = rect.y() + scaled(24)
        for index, line in enumerate(detail_lines):
            painter.setPen(QColor(V13_PALETTE.text if index == 0 else V13_PALETTE.muted))
            metrics = painter.fontMetrics()
            caption = metrics.elidedText(line.replace('&&', '&'), Qt.TextElideMode.ElideRight, rect.width())
            painter.drawText(QRect(rect.x(), y, rect.width(), metrics.height()), Qt.AlignmentFlag.AlignVCenter, caption)
            y += metrics.height() + 2
        painter.end()


class ChannelMatrix(QWidget):
    selected = Signal(int)
    context_requested = Signal(int, object)
    layout_changed = Signal()

    def __init__(self, parent=None, *, refreshed=False):
        super().__init__(parent)
        self._refreshed = refreshed
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(6)
        self._columns = 0
        self.tiles = []
        self.channels = ()

    def set_channels(self, channels, *, new_scope=False):
        assert_gui_thread()
        if not new_scope and tuple(channels) == self.channels:
            return
        previous = {c.number: (c, t) for c, t in zip(self.channels, self.tiles)}
        self.channels = tuple(channels)
        retained = {channel.number for channel in self.channels}
        for number in tuple(previous):
            if new_scope or number not in retained:
                _, tile = previous.pop(number)
                self.grid.removeWidget(tile)
                tile.hide()
                tile.deleteLater()
        self.tiles.clear()
        self._columns = 0
        states = {'running': '● 运行中', 'success': '✓ 正常', 'failed': '异常',
                  'unknown': '未知', 'disabled': '未启用', 'stopped': '已停止', 'retry': '重试中'}
        for channel in self.channels:
            old, tile = previous.get(channel.number, (None, None))
            if old == channel:
                self.tiles.append(tile)
                continue
            state = states.get(channel.state, '未知')
            text = f'DUT{channel.number:02d}   {state}'
            if channel.cycle is not None:
                text += f'\n已完成 {channel.cycle} 轮'
            if tile is None:
                tile = ChannelTile(text, self) if self._refreshed else QPushButton(text, self)
                tile.clicked.connect(lambda checked=False, number=channel.number: self.selected.emit(number))
                tile.setProperty('channelTile', True)
                tile.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                tile.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                tile.customContextMenuRequested.connect(lambda point, n=channel.number, control=tile:
                    self.context_requested.emit(n, control.mapToGlobal(point)))
            else:
                tile.setText(text)
            tooltip = f'DUT{channel.number:02d} · {state}\n{channel.vlan or "未配置 VLAN"} / {channel.port or "未配置 COM"}'
            if channel.power_output:
                tooltip += '\n电源输出：' + channel.power_output
            if channel.stage:
                tooltip += '\n最近上报阶段：' + channel.stage
            if channel.can_resume and channel.selected:
                tooltip += '\n右键可从失败轮次继续'
            tile.setToolTip(tooltip)
            if self._refreshed:
                self._style_tile(tile, channel, state)
            elif channel.state in ('running', 'success'):
                tile.setStyleSheet('QPushButton { background: #E9F9EF; color: #166534; border: 1px solid #9CD7AC; }')
            elif channel.state == 'failed':
                tile.setStyleSheet('QPushButton { background: #FEF2F2; color: #DC2626; border: 1px solid #F2BABA; }')
            elif channel.state == 'retry':
                tile.setStyleSheet('QPushButton { background: #FFFBEB; color: #D97706; border: 1px solid #F4D9A6; }')
            else:
                tile.setStyleSheet('QPushButton { background: #F0F3F6; color: #6B7280; border: 1px solid #E5E7EB; }')
            metrics = tile.fontMetrics()
            binding = ' / '.join(
                metrics.elidedText(value, Qt.TextElideMode.ElideRight, width)
                for value, width in ((channel.vlan, 115), (channel.port, 80)) if value)
            if binding:
                tile.setText(tile.text() + '\n' + binding.replace('&', '&&'))
            if self._refreshed:
                tile.fit_text_height()
            else:
                tile.setMinimumHeight(max(44, tile.sizeHint().height()))
            self.tiles.append(tile)
        self.reflow()

    @staticmethod
    def _style_tile(tile, channel, caption):
        statuses = {'running': 'running', 'success': 'healthy', 'failed': 'error', 'retry': 'warning',
                    'stopped': 'stopped', 'unknown': 'unknown', 'disabled': 'unavailable'}
        status = STATUS_STYLES[statuses.get(channel.state, 'unknown')]
        selected_unknown = channel.selected and channel.state == 'unknown'
        background = V13_PALETTE.selected_background if selected_unknown else status.background
        if channel.state in ('running', 'success'):
            background = V13_PALETTE.channel_running if channel.state == 'running' else V13_PALETTE.channel_success
        ink = V13_PALETTE.selected if selected_unknown else status.ink
        hover_border = V13_PALETTE.brand if selected_unknown else status.color
        selection_edge = f'border-left: 3px solid {V13_PALETTE.brand};' if channel.selected else ''
        text = f'DUT{channel.number:02d}  {caption.lstrip("●✓ ")}'
        if channel.selected:
            text += '\n已选'
        cycle = f'已完成 {channel.cycle} 轮' if channel.cycle is not None else ''
        stage = tile.fontMetrics().elidedText(channel.stage, Qt.TextElideMode.ElideRight, 115)
        description = ' · '.join(filter(None, (cycle, stage)))
        if description:
            text += '\n' + description
        tile.setText(text)
        tile.setIcon(semantic_icon(status.icon, status.color))
        tile.setAccessibleDescription(tile.toolTip())
        tile.setStyleSheet(f'''
            QPushButton {{ background: {background}; color: {ink};
                           border: 1px solid {V13_PALETTE.border}; border-radius: 6px;
                           text-align: left; padding: 5px 8px; {selection_edge} }}
            QPushButton:hover {{ border-color: {hover_border}; {selection_edge} }}
        ''')

    def refresh_typography(self):
        for tile in self.tiles:
            if isinstance(tile, ChannelTile):
                tile.fit_text_height()
        self._columns = 0
        self.reflow()

    def reflow(self):
        minimum = max(88, max((tile.sizeHint().width() for tile in self.tiles), default=0))
        spacing = self.grid.spacing()
        if self._refreshed and len(self.tiles) <= 8:
            # Detail is elided by ChannelTile; use stable columns across successive receipts.
            # Saved identifiers must fit, even when a VLAN name is unusually long.
            minimum = max(scaled(182), max(
                (tile.fontMetrics().horizontalAdvance(tile.text().splitlines()[-1]) + tile.iconSize().width() + 28
                 for tile, c in zip(self.tiles, self.channels) if c.vlan or c.port), default=0))
            columns = max(1, min(4, (self.width() + spacing) // (minimum + spacing)))
            if columns == 3 and len(self.tiles) == 4:
                columns = 2
        else:
            columns = max(1, min(8, (self.width() + spacing) // (minimum + spacing)))
        if columns == self._columns:
            return
        self._columns = columns
        for index, tile in enumerate(self.tiles):
            self.grid.addWidget(tile, index // columns, index % columns)
        for index in range(8):
            self.grid.setColumnStretch(index, int(index < columns))
        self.grid.activate()
        self.layout_changed.emit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()


class ChannelViewStack(QStackedWidget):
    """Hidden table dimensions must not enlarge the compact channel matrix."""

    def update_current_geometry(self):
        self.setMinimumHeight(self.minimumSizeHint().height())
        self.updateGeometry()

    def sizeHint(self):
        widget = self.currentWidget()
        return widget.sizeHint() if widget is not None else super().sizeHint()

    def minimumSizeHint(self):
        widget = self.currentWidget()
        return widget.minimumSizeHint().expandedTo(widget.minimumSize()) if widget is not None else super().minimumSizeHint()


class OverviewMetricButton(QPushButton):
    def __init__(self, title, parent):
        super().__init__(parent)
        self.setProperty('inlinePowerMetric', True)
        self.setAccessibleName(title)
        self.setToolTip(f'查看{title}详情')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 4, 8, 4)
        row.setSpacing(6)
        caption = label(title, 'muted', self)
        self.value_label = label('—', 'section', self)
        for widget in (caption, self.value_label):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            row.addWidget(widget)

    def set_value(self, value, *, highlight=False):
        self.value_label.setText(value)
        color = V13_PALETTE.muted if value == '—' else V13_PALETTE.text
        if highlight:
            color = V13_PALETTE.error.text
        set_sized_style(self.value_label, f'font-size: 14px; font-weight: 700; color: {color};')
        self.setAccessibleDescription(f'{value} · 点击查看详情')

    def sizeHint(self):
        return self.layout().sizeHint()

    def minimumSizeHint(self):
        return self.layout().minimumSize()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)


class CycleMetrics(QWidget):
    def __init__(self, open_detail):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.elapsed = MetricCard('运行时长', '—', self)
        self.elapsed.setAccessibleName('运行时长')
        self.elapsed.layout().setContentsMargins(10, 6, 10, 7)
        self.elapsed.layout().setSpacing(2)
        self.elapsed.value_label.setProperty('role', 'section')
        self.failure = OverviewMetricButton(POWER_METRIC_LABELS['failure'], self)
        self.attention = OverviewMetricButton(POWER_METRIC_LABELS['attention'], self)
        self.failure.clicked.connect(partial(open_detail, 'failure'))
        self.attention.clicked.connect(partial(open_detail, 'attention'))

        self.divider = QFrame(self)
        self.divider.setFixedWidth(1)
        self.divider.setStyleSheet(f'background: {V13_PALETTE.border};')
        self.details = QHBoxLayout()
        self.details.setSpacing(4)
        self.details.addWidget(self.failure, alignment=Qt.AlignmentFlag.AlignLeft)
        self.details.addWidget(self.divider, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.details.addWidget(self.attention, alignment=Qt.AlignmentFlag.AlignLeft)
        self.details.addStretch()

        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(12)
        self.row.addWidget(self.elapsed, alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.row.addLayout(self.details, 1)
        self.set_values('—', '—', '—')
        self.refresh_typography()

    def set_values(self, elapsed, failure, attention, *, has_attention=False):
        self.elapsed.set_value(elapsed)
        color = V13_PALETTE.muted if elapsed == '—' else V13_PALETTE.text
        set_sized_style(self.elapsed.value_label, f'font-size: 21px; font-weight: 700; color: {color};')
        self.failure.set_value(failure)
        self.attention.set_value(attention, highlight=has_attention)
        self._reflow()

    def refresh_typography(self):
        self.elapsed.setMinimumWidth(scaled(128))
        self.divider.setFixedHeight(scaled(16))
        self._reflow()

    def _reflow(self):
        details_width = (self.failure.sizeHint().width() + self.attention.sizeHint().width()
                         + self.divider.width() + 2 * self.details.spacing())
        elapsed_width = max(self.elapsed.minimumWidth(), self.elapsed.sizeHint().width())
        row_width = elapsed_width + self.row.spacing() + details_width
        horizontal = QBoxLayout.Direction.LeftToRight
        vertical = QBoxLayout.Direction.TopToBottom
        row_direction = horizontal if self.width() >= row_width else vertical
        details_direction = horizontal if self.width() >= details_width else vertical
        if self.row.direction() != row_direction:
            self.row.setDirection(row_direction)
        if self.details.direction() != details_direction:
            self.details.setDirection(details_direction)
            self.divider.setVisible(details_direction == horizontal)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reflow()


class OverviewMetrics(QWidget):
    """Arrange the same metric cards in fewer columns when the split pane narrows."""

    def __init__(self, titles):
        super().__init__()
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(8)
        self.cards = tuple(MetricCard(title, '—', self) for title in titles)
        self.columns = 0
        for frame, title in zip(self.cards, titles):
            frame.setAccessibleName(title)
            frame.layout().setContentsMargins(10, 6, 10, 7)
            frame.layout().setSpacing(2)
            frame.value_label.setProperty('role', 'section')
            frame.value_label.setWordWrap(True)
            frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self._reflow()

    def refresh_typography(self):
        self._reflow()

    def set_values(self, values, accents=None):
        accents = accents or {}
        for index, (frame, value) in enumerate(zip(self.cards, values)):
            frame.set_value(value)
            color = accents.get(index, V13_PALETTE.muted if value == '—' else V13_PALETTE.text)
            style = f'font-size: 21px; font-weight: 700; color: {color};'
            set_sized_style(frame.value_label, style)

    def _reflow(self):
        count = len(self.cards)
        columns = next(size for size in (count, count // 2, 2, 1)
                       if size == 1 or size * scaled(128) + (size - 1) * self.grid.spacing() <= self.width())
        if columns == self.columns:
            return
        self.columns = columns
        for index, frame in enumerate(self.cards):
            self.grid.addWidget(frame, index // columns, index % columns)
        for index in range(count):
            self.grid.setColumnStretch(index, int(index < columns))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reflow()


def _channel_history_target(project, number):
    if project.power_history_job and number in dict(project.power_history_events):
        return project.project_id, project.power_history_job, number
    return None


class _ChannelSnapshotDialog(QDialog):
    """Keep a single, explicitly refreshed snapshot for a project and DUT."""

    def __init__(self, parent, project_id, number):
        super().__init__(parent)
        self.target = project_id, number
        self.setProperty('layoutRole', 'project/channel-detail')
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        available = self.screen().availableGeometry()
        self.resize(min(scaled(500), int(available.width() * .94)), min(scaled(310), int(available.height() * .90)))
        layout = QVBoxLayout(self)
        self.header = ModuleHeader(self, 'devices')
        layout.addWidget(self.header)
        self.form = QFormLayout()
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.form.addRow('样机', label(f'DUT{number:02d}'))
        self.fields = {}
        for name in ('状态', 'VLAN', 'COM', '已完成轮次', '目标轮次', '程控电源输出', '最近上报阶段', '状态详情'):
            field = self.fields[name] = label('')
            self.form.addRow(name, field)
        self.fields['最近上报阶段'].setWordWrap(True)
        self.fields['状态详情'].setWordWrap(True)
        self.fields['状态详情'].setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addLayout(self.form)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        actions.button(QDialogButtonBox.StandardButton.Close).setText('关闭')
        actions.rejected.connect(self.close)
        self.history = button('重试/失败历史…', self._open_history)
        self.resume = button('从失败轮次继续…', self._resume)
        for action in (self.history, self.resume):
            actions.addButton(action, QDialogButtonBox.ButtonRole.ActionRole)
        layout.addWidget(actions)

    def refresh_snapshot(self, project, channel):
        self.fields['状态'].setText(ChannelTableModel.STATES.get(channel.state, '未知'))
        self.fields['VLAN'].setText(channel.vlan or '未配置')
        self.fields['COM'].setText(channel.port or '未配置')
        self.fields['已完成轮次'].setText(str(channel.cycle) if channel.cycle is not None else '未知')
        self.fields['目标轮次'].setText(str(channel.total) if channel.total is not None else '未知')
        self.fields['最近上报阶段'].setText(channel.stage or '尚无上报')
        detail = channel.detail if channel.detail != channel.stage else ''
        for name, text in (('程控电源输出', channel.power_output), ('状态详情', detail)):
            self.fields[name].setText(text)
            self.form.setRowVisible(self.fields[name], bool(text))
        self.history_target = _channel_history_target(project, channel.number)
        self.history.setVisible(self.history_target is not None)
        self.resume_batch = (project.power_history_job, project.run_id) if channel.can_resume and channel.selected else None
        self.resume.setVisible(self.resume_batch is not None)
        self.sync_project(project, active=True)

    def sync_project(self, project, active):
        # Background updates may invalidate actions, but must not replace the displayed snapshot.
        _, number = self.target
        title = f'DUT{number:02d} · 通道快照 · {project.caption}'
        if self.windowTitle() != title:
            self.setWindowTitle(title)
            self.header.set_caption(title)
        self.history.setEnabled(self.history_target is not None and self.history_target == _channel_history_target(project, number))
        self.resume.setEnabled(active and self.resume_batch == (project.power_history_job, project.run_id)
                               and any(c.number == number and c.selected and c.can_resume for c in project.channels))

    def _open_history(self):
        self.parentWidget().channel_history_requested.emit(*self.history_target)

    def _resume(self):
        owner = self.parentWidget()
        self.accept()
        owner.resume_requested.emit(*self.target)


class ProjectDetail(QWidget):
    back_requested = Signal()
    shortcut_requested = Signal(str, object, object, object)
    feedback_requested = Signal(str, str)
    handover_requested = Signal(object, str)
    configuration_requested = Signal()
    snapshot_directory_requested = Signal(str, str, str, str)
    channels_configuration_requested = Signal()
    single_power_requested = Signal()
    serial_requested = Signal()
    dut_requested = Signal()
    upgrade_requested = Signal()
    parameter_requested = Signal()
    onu_requested = Signal()
    resume_requested = Signal(str, int)
    power_log_requested = Signal(str, int, str)
    channel_history_requested = Signal(str, str, int)
    metric_detail_opened = Signal(object, str, bool)
    review_requested = Signal(object, str)
    receipt_reread_requested = Signal(str, str)

    def refresh_typography(self):
        self._fit_tools()
        if self._progress_parts:
            completed, target = self._progress_parts
            self.progress_text.setText(
                f'{escape(completed)}<span style="font-size: {scaled(20)}px; font-weight: 500; color: {MUTED}">'
                f'{escape(target)}</span>')

    def __init__(self, parent=None, *, refreshed=False):
        super().__init__(parent)
        self._refreshed = refreshed
        self.project = None
        self._configuration_snapshot = None
        self.dialogs = []
        self._metric_dialog = None
        self._narrow = False
        self._user_config_visibility = False
        self._follow = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.navigation_row = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.navigation_row.setSpacing(6)
        breadcrumb = QHBoxLayout()
        breadcrumb.addWidget(button('‹  返回总览', self.back_requested.emit, 'link'))
        self.overview_title = label('运行概览', 'muted')
        breadcrumb.addWidget(self.overview_title)
        breadcrumb.addStretch()
        self.task_notice = label('', 'muted')
        breadcrumb.addWidget(self.task_notice)
        self.task_notice.hide()
        self.inspection_entry = AgingInspectionEntry(self)
        breadcrumb.addWidget(self.inspection_entry)
        self.config_toggle = button('收起配置', self.toggle_configuration)
        self.navigation_row.addLayout(breadcrumb)
        header = card()
        self.header_layout = QHBoxLayout(header)
        self.header_layout.setContentsMargins(14, 6, 14, 6)
        identity = QHBoxLayout()
        self.header_layout.addLayout(identity, 1)
        if refreshed:
            self.type_symbol = SymbolView(self, 24)
            identity.addWidget(self.type_symbol)
        else:
            icon = label('▱')
            set_sized_style(icon, f'background: {BRAND}; color: white; padding: 8px; border-radius: 5px; font-size: 22px;')
            identity.addWidget(icon)
        heading = QVBoxLayout()
        self.name = label('', 'title')
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.metadata = label('', 'muted')
        self.metadata.setWordWrap(True)
        heading.addWidget(self.name)
        heading.addWidget(self.metadata)
        identity.addLayout(heading, 1)
        self.state = StatusBadge()
        identity.addWidget(self.state)
        actions = QHBoxLayout()
        actions.addStretch()
        self.header_layout.addLayout(actions)
        self.start_button = button('▷ 开始测试', kind='primary')
        self.stop_button = button('■ 停止测试', kind='danger')
        if refreshed:
            self.start_button.setIcon(semantic_icon('play', V13_PALETTE.surface, on_dark=True))
            self.stop_button.setIcon(semantic_icon('stop', V13_PALETTE.error.text))
        self.environment_button = button('环境检查')
        self.pipeline_button = button('全流程…')
        for control in (self.pipeline_button, self.environment_button, self.start_button, self.stop_button):
            control.setEnabled(False)
            control.setToolTip('迁移原型：尚未接入真实任务控制，不发送设备命令')
            actions.addWidget(control)
        layout.addWidget(header)
        self.tool_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.phase_tabs = StageTabs(self)
        self.phase_tabs.setVisible(refreshed)
        self.tool_row.addWidget(self.phase_tabs)
        self.tool_row.addStretch()
        self.tools = button('项目工具')
        self.tools.setMenu(QMenu(self.tools))
        self.tool_actions = {}
        for index, (title, symbol) in enumerate(TOOL_ITEMS, 1):
            action = self.tools.menu().addAction(semantic_icon(symbol, MUTED), title + '…',
                                                 partial(self._module_clicked, index))
            action.setEnabled(False)
            self.tool_actions[index] = action
        self.quick_config = button('测试配置…', self._quick_config)
        self.quick_environment = button('环境配置…', self.channels_configuration_requested.emit)
        self.results = button('记录与交接')
        if refreshed:
            for control, icon in ((self.tools, 'project-tools'), (self.quick_config, 'sliders'),
                                  (self.quick_environment, 'topology'), (self.results, 'report'),
                                  (self.pipeline_button, 'workflow'), (self.environment_button, 'inspect-check')):
                control.setIcon(semantic_icon(icon))
        self.results.setMenu(QMenu(self.results))
        self.power_history = self.results.menu().addAction('挂测历史…', partial(self._shortcut, 'power_history'))
        self.results.menu().addAction('任务与日志…', partial(self._shortcut, 'project_history'))
        self.results.menu().addAction('复制交接摘要', partial(self._handover, False))
        self.results.menu().addAction('导出交接摘要…', partial(self._handover, True))
        controls = QHBoxLayout()
        for control in (self.tools, self.quick_environment, self.quick_config, self.results):
            controls.addWidget(control)
        controls.addWidget(self.config_toggle)
        self.tool_row.addLayout(controls)
        self.navigation_row.addLayout(self.tool_row)
        layout.addLayout(self.navigation_row)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.execution_scroll = QScrollArea()
        self.execution_scroll.setWidgetResizable(True)
        self.execution_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.execution = QWidget()
        self.execution.setMinimumWidth(0)
        if refreshed:
            self.execution.setProperty('executionPage', True)
            self.execution.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.execution_layout = QVBoxLayout(self.execution)
        self.execution_layout.setContentsMargins(0, 0, 2, 0)
        self.execution_layout.setSpacing(5 if refreshed else GAP)
        self.preparation = ReviewFeedback()
        self.preparation.hide()
        self.execution_layout.addWidget(self.preparation)
        if refreshed:
            self.setup_panel = PreparationPanel(self.execution, self.quick_environment, self.quick_config, self.tool_actions)
            self.execution_layout.addWidget(self.setup_panel)
            self.phase_tabs.currentChanged.connect(self._change_phase)
        self.test_type_panel = TestTypePanel(refreshed=refreshed)
        self.test_type_panel.hide()
        if refreshed:
            self.cycle_metrics = CycleMetrics(self._open_metric_detail)
            self.aging_metrics = OverviewMetrics(('监测时长', '已接入业务项', '健康', '异常', '状态未知', '未接入'))
            self.aging_plan = label('', 'muted')
            self.aging_plan.setWordWrap(True)
            self.aging_metrics.cards[0].layout().addWidget(self.aging_plan)
            self.execution_layout.addWidget(self.aging_metrics)
            self.aging_metrics.hide()
        else:
            self.execution_layout.addWidget(self.test_type_panel)
        self.summary = card()
        summary_layout = QVBoxLayout(self.summary)
        summary_layout.setContentsMargins(14, 5, 14, 6)
        summary_layout.setSpacing(3)
        status_row = QHBoxLayout()
        if refreshed:
            self.test_type_panel.ring.hide()
            self.test_type_panel.ring.setFixedSize(48, 48)
        self.percent = label('—', 'metric')
        status_row.addWidget(self.percent)
        if not refreshed:
            status_row.addSpacing(16)
        self._progress_parts = None
        self.progress_text = label('', 'section')
        status_row.addWidget(self.progress_text, 1)
        self.run_id = label('', 'muted')
        if refreshed:
            self.progress_text.setWordWrap(True)
            self.progress_text.setObjectName('RoundProgressCaption')
            set_sized_style(self.progress_text, f'QLabel#RoundProgressCaption {{ font-size: 30px; '
                                                f'font-weight: 700; color: {V13_PALETTE.text}; }}')
            status_row.addWidget(self.test_type_panel.ring)
        else:
            self.elapsed = label('')
            status_row.addWidget(self.elapsed)
        summary_layout.addLayout(status_row)
        self.progress = SyncedProgressBar(self.test_type_panel.ring) if refreshed else QProgressBar()
        if refreshed:
            self.progress.setAccessibleName('已完成开关机轮次进度')
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 100)
        summary_layout.addWidget(self.progress)
        if not refreshed:
            counts = QHBoxLayout()
            self.success = label('')
            self.failure = label('')
            counts.addWidget(self.success)
            counts.addSpacing(30)
            counts.addWidget(self.failure)
            counts.addStretch()
            counts.addWidget(self.run_id)
            summary_layout.addLayout(counts)
        self.stage = label('', 'section' if refreshed else 'muted')
        self.stage.setWordWrap(True)
        self.stage.setTextFormat(Qt.TextFormat.PlainText)
        if refreshed:
            self.receipt = label('', 'muted')
            self.receipt.setAlignment(Qt.AlignmentFlag.AlignRight)
            identity = QHBoxLayout()
            self.activity = label('', 'muted')
            self.activity.setWordWrap(True)
            identity.addWidget(self.activity, 1)
            self.run_id.hide()
            identity.addWidget(self.receipt)
            summary_layout.addLayout(identity)
            summary_layout.addWidget(self.cycle_metrics)
        else:
            summary_layout.addWidget(self.stage)
        self.execution_layout.addWidget(self.summary)
        if refreshed:
            self.execution_layout.addWidget(self.stage)
            self.issue = card()
            self.issue.setStyleSheet(f'QFrame[card="true"] {{background: #FFF8F8; border-left: 3px solid {V13_PALETTE.error.symbol};}}')
            issue_layout = QHBoxLayout(self.issue)
            issue_layout.setContentsMargins(10, 3, 8, 3)
            mark = label('')
            mark.setPixmap(semantic_icon('error', V13_PALETTE.error.text).pixmap(16, 16))
            issue_layout.addWidget(mark)
            self.issue_text = ElidedCaption()
            self.issue_text.setTextFormat(Qt.TextFormat.PlainText)
            self.issue_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            self.issue_text.setStyleSheet(f'color: {V13_PALETTE.error.text}; font-weight: 600;')
            issue_layout.addWidget(self.issue_text, 1)
            issue_layout.addWidget(button('查看异常', self.focus_attention))
            self.issue.hide()
            self.execution_layout.addWidget(self.issue)
        self.channel_card = card()
        channels_layout = QVBoxLayout(self.channel_card)
        channels_layout.setContentsMargins(12, 6, 12, 9)
        self.channel_title = label('通道运行状态', 'section')
        self.channel_title.setWordWrap(True)
        self.channel_title.setMinimumWidth(0)
        self.channel_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        controls = QHBoxLayout()
        controls.addWidget(self.channel_title, 1)
        self.channel_scope = QComboBox()
        self.channel_scope.setAccessibleName('显示通道范围')
        self.channel_scope.addItem('已选通道', False)
        self.channel_scope.addItem('全部通道', True)
        self.channel_scope.currentIndexChanged.connect(self._channel_scope_changed)
        self.channel_scope.hide()
        controls.addWidget(self.channel_scope)
        self.channel_edit_button = self.quick_environment
        self.matrix_button = button('矩阵', lambda: self.set_channel_mode(0))
        self.table_button = button('列表', lambda: self.set_channel_mode(1))
        for control in (self.matrix_button, self.table_button):
            controls.addWidget(control)
        self.matrix_button.setCheckable(True)
        self.table_button.setCheckable(True)
        for option in (self.matrix_button, self.table_button):
            option.setProperty('viewMode', refreshed)
        self.matrix_button.setChecked(True)
        channels_layout.addLayout(controls)
        self.no_channels = label('暂无已启用通道', 'muted')
        channels_layout.addWidget(self.no_channels)
        self.channels = ChannelMatrix(refreshed=refreshed)
        self.channels.selected.connect(self.open_channel)
        self.channels.context_requested.connect(self.channel_context_menu)
        self.recovery_menu = QMenu(self)
        for key, title in (('logs', '本次任务日志…'), ('serial', '串口日志…'), ('ai', 'AI 分析此通道…'),
                           ('channels', '环境配置…'), ('dut', 'DUT 配置…')):
            self.recovery_menu.addAction(title, partial(self._channel_action, key))
        self.recovery_menu.addSeparator()
        self.recovery_action = self.recovery_menu.addAction('重新开始（从失败轮次继续）', self._resume_menu_selected)
        self.recovery_menu.addSeparator()
        self.channel_history_action = self.recovery_menu.addAction('查看本次重试/失败历史…', self._channel_history_menu_selected)
        self.power_log_actions = {
            kind: self.recovery_menu.addAction(title, partial(self._power_log_menu_selected, kind))
            for kind, title in (('power', '打开开关机运行日志'), ('wifi', '打开本次 WiFi 连接日志'))
        }
        for action in self.power_log_actions.values():
            action.setEnabled(False)
        self.channel_modes = ChannelViewStack()
        self.channel_modes.addWidget(self.channels)
        self.channels.layout_changed.connect(self.channel_modes.update_current_geometry)
        self.channel_table = QTableView()
        if refreshed:
            self.channel_table.setAlternatingRowColors(True)
            set_row_height(self.channel_table, 26)
        self.channel_table.setMinimumHeight(140)
        self.channel_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.channel_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.channel_table.verticalHeader().hide()
        self.channel_model = ChannelTableModel(self.channel_table)
        self.channel_table.setModel(self.channel_model)
        resizable_columns(self.channel_table, 'project/channels', ('channel', 'state', 'cycles', 'adapter', 'serial'),
                          stretch=range(5))
        self.channel_table.doubleClicked.connect(lambda index: self.open_channel(index.data(Qt.ItemDataRole.UserRole)))
        self.channel_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.channel_table.customContextMenuRequested.connect(self._table_channel_menu)
        self.channel_modes.addWidget(self.channel_table)
        channels_layout.addWidget(self.channel_modes)
        self.execution_layout.addWidget(self.channel_card)
        if refreshed:
            self.aging_alert = card()
            alert_layout = QHBoxLayout(self.aging_alert)
            alert_layout.setContentsMargins(12, 8, 12, 8)
            self.aging_alert_text = label('', 'section')
            self.aging_alert_text.setTextFormat(Qt.TextFormat.PlainText)
            self.aging_alert_text.setWordWrap(True)
            alert_layout.addWidget(self.aging_alert_text, 1)
            self.aging_alert_button = button('定位异常', self.focus_attention)
            alert_layout.addWidget(self.aging_alert_button)
            self.aging_alert.setStyleSheet(f'QFrame[card="true"] {{ background: #FFF8F8; border-left: 3px solid {V13_PALETTE.error.symbol}; }}')
            self.aging_alert.hide()
            self.execution_layout.addWidget(self.aging_alert)
            self.aging_status = QWidget()
            self.aging_status.hide()
            self.aging_status_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.aging_status)
            self.aging_status_layout.setContentsMargins(0, 0, 0, 0)
            self.aging_status_layout.setSpacing(8)
            aging_health = card()
            health_layout = QVBoxLayout(aging_health)
            health_layout.setContentsMargins(12, 8, 12, 9)
            health_heading = QHBoxLayout()
            health_heading.addWidget(label('业务健康', 'section'))
            self.last_observation = label('', 'muted')
            self.last_observation.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.last_observation.setWordWrap(True)
            health_heading.addWidget(self.last_observation, 1)
            health_layout.addLayout(health_heading)
            health_layout.addWidget(self.test_type_panel.health_cards)
            self.aging_empty = label('暂无业务检查数据', 'muted')
            health_layout.addWidget(self.aging_empty)
            health_layout.addStretch()
            self.aging_status_layout.addWidget(aging_health, 3)
            aging_presence = card()
            presence_layout = QVBoxLayout(aging_presence)
            presence_layout.setContentsMargins(12, 8, 12, 9)
            presence_layout.addWidget(self.test_type_panel.presence_title)
            presence_layout.addWidget(self.test_type_panel.presence)
            self.aging_presence_empty = label('暂无 DUT 在线观测', 'muted')
            presence_layout.addWidget(self.aging_presence_empty)
            presence_layout.addStretch()
            self.aging_status_layout.addWidget(aging_presence, 2)
            self.execution_scroll.viewport().installEventFilter(self)
            self.execution_layout.addWidget(self.aging_status)
            self.execution_layout.addWidget(self.test_type_panel)
        self.execution_layout.addStretch()
        self.execution_scroll.setWidget(self.execution)
        self.splitter.addWidget(self.execution_scroll)
        self.config_scroll = QScrollArea()
        self.config_scroll.setWidgetResizable(True)
        self.config_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.configuration = card()
        self.configuration.setMinimumWidth(0)
        self.config_layout = QVBoxLayout(self.configuration)
        self.config_layout.setContentsMargins(12, 12, 12, 12)
        self.config_scroll.setWidget(self.configuration)
        self.splitter.addWidget(self.config_scroll)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes((900, 290))
        SplitterLayout(self.splitter, 'project/detail')
        layout.addWidget(self.splitter, 1)

    def _set_aging_metrics(self, data):
        rows = data.get('rows', ())
        connected = [row for row in rows if row['source'] != 'unavailable']
        health = Counter(row['state'] for row in connected)
        observations = (history_datetime(row.get('last_observation')) for row in connected)
        observed_at = max((stamp for stamp in observations if stamp is not None), default=None)
        seconds = data.get('elapsed_seconds')
        elapsed = '—'
        if seconds is not None:
            days, remaining = divmod(int(seconds), 86400)
            hours, remaining = divmod(remaining, 3600)
            minutes, remaining = divmod(remaining, 60)
            elapsed = (f'{days} 天 ' if days else '') + f'{hours:02d}:{minutes:02d}:{remaining:02d}'
        self.aging_metrics.set_values((elapsed, len(connected) if rows else '—',
            health['healthy'] if connected else '—', health['abnormal'] if connected else '—',
            health['unknown'] if connected else '—', len(rows) - len(connected) if rows else '—'),
            {3: V13_PALETTE.error.text} if health['abnormal'] else None)
        self.last_observation.setText('最近有效观测  ' + (observed_at.strftime('%m-%d %H:%M:%S') if observed_at else '—'))
        self.last_observation.setToolTip(observed_at.strftime('%Y-%m-%d %H:%M:%S') if observed_at else '')
        self.aging_empty.setVisible(not rows)
        self.aging_presence_empty.setVisible(not data.get('dut_presence'))
        target = data.get('target_hours')
        self.aging_plan.setText(f'计划 {target:g} 小时' if type(target) in (int, float) and target > 0 else '')
        self.aging_plan.setVisible(bool(self.aging_plan.text()))
        abnormal = [row for row in rows if row['state'] == 'abnormal']
        if abnormal:
            first = abnormal[0]
            stamp = history_datetime(first.get('last_observation'))
            reason = first.get('detail') or '无具体原因回执'
            headline = (f"{first['label']} · {COLLECTOR_LABELS.get(first['collector'], first['collector'])} 异常"
                        f"  ·  {reason}")
            evidence = [SOURCE.get(first['source'], '来源未知'), f"当前 {len(abnormal)} 项异常"]
            if first.get('checks') and first.get('abnormal_seconds') is not None:
                evidence.append(f"持续 {first['abnormal_seconds']:.0f} 秒")
            if stamp:
                evidence.append('最近观测 ' + stamp.strftime('%m-%d %H:%M:%S'))
            self.aging_alert_text.setText(headline + '\n' + ' · '.join(evidence))

    def focus_attention(self):
        """Reveal evidence within the currently bound project, without dispatch."""
        project = self.project
        if project is None:
            return
        if self._refreshed and self.phase_tabs.currentIndex() == PREPARE:
            self.phase_tabs.setCurrentIndex(MONITOR)
        if project.project_type != 'service_aging':
            if project.attention_count or project.attention_records:
                self._open_metric_detail('attention')
            return
        panel = self.test_type_panel
        data = project.test_overview or {}
        if not project.run_id or project.run_id not in (data.get('job_id'), data.get('evidence_run_id')):
            return
        for rows, table, state in ((data.get('rows', ()), panel.table, 'abnormal'),
                                   (data.get('dut_presence', ()), panel.presence, 'offline')):
            for index, row in enumerate(rows):
                if row['state'] == state and (table is not panel.presence or row['subscribed']):
                    table.selectRow(index)
                    table.scrollToItem(table.item(index, 0))
                    self.execution_scroll.ensureWidgetVisible(table)
                    table.setFocus()
                    return

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize and watched is self.execution_scroll.viewport():
            direction = (QBoxLayout.Direction.LeftToRight if event.size().width() >= 700
                         else QBoxLayout.Direction.TopToBottom)
            if direction != self.aging_status_layout.direction():
                self.aging_status_layout.setDirection(direction)
        return super().eventFilter(watched, event)

    def _review_preparation(self):
        if self.project.unresolved_tasks:
            self._shortcut('history')
        elif self.project.editor_kind == 'configuration':
            self.configuration_requested.emit()
        elif self.project.dirty and not self.project.editor_open:
            self._shortcut('settings')
        else:
            self._shortcut('prepare')

    def _quick_config(self):
        if self.project and self.project.project_type == 'service_aging':
            self._shortcut('aging')
        else:
            self.configuration_requested.emit()

    def _shortcut(self, key, channel=None, record=None):
        if self.project:
            self.shortcut_requested.emit(key, self.project, channel, record)

    def _channel_action(self, key):
        project, number = self._channel_target
        self.shortcut_requested.emit(key, project, number, None)

    def _handover(self, export):
        if not self.project:
            return
        project = self.project
        text = handover(project, datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        if export:
            self.handover_requested.emit(project, text)
            return
        QApplication.clipboard().setText(text)
        self.feedback_requested.emit(project.project_id, '交接摘要已复制')

    def _module_clicked(self, index):
        requests = (self.single_power_requested, self.upgrade_requested, self.parameter_requested,
                    self.onu_requested, self.serial_requested, self.dut_requested)
        action = self.tool_actions.get(index)
        if action is None or not action.isEnabled() or not action.isVisible():
            return
        requests[index - 1].emit()

    def _change_phase(self, index):
        self._follow = None
        if self.project is not None:
            self._present_phase(self.project)
            self.execution_scroll.verticalScrollBar().setValue(0)

    def follow_admitted_run(self, project_id, run_id):
        if not self._refreshed or not self.project or self.project.project_id != project_id or not run_id:
            return
        if self.project.run_id == run_id:
            self._follow = None
            self.phase_tabs.select_snapshot(MONITOR)
            self._present_phase(self.project)
            self.execution_scroll.verticalScrollBar().setValue(0)
        else:
            self._follow = project_id, run_id

    def _present_phase(self, project):
        phase = self.phase_tabs.currentIndex()
        preparing = phase == PREPARE
        aging = project.project_type == 'service_aging'
        idle = not aging and bool(setup_summary(project))
        show_batch = not preparing or idle
        self.setup_panel.setVisible(preparing)
        if preparing:
            self.setup_panel.present(project)
        notice = task_notice(project)
        self.task_notice.setText(notice)
        self.task_notice.setVisible(bool(notice))
        if aging and notice and project.run_id and not same_aging_batch(project):
            show_batch = False
        self.summary.setVisible(not aging and show_batch)
        self.channel_card.setVisible(not aging and show_batch)
        self.stage.setVisible(not aging and show_batch and bool(self.stage.text()))
        self.issue.setVisible(not aging and show_batch and bool(project.attention_count or project.attention_records))
        self.aging_metrics.setVisible(aging and show_batch)
        # Before the first run, keep the two independent empty states visible below setup.
        no_observation = not project.run_id and not (project.test_overview or {}).get('job_id')
        self.aging_status.setVisible(aging and (show_batch or no_observation))
        self.test_type_panel.setVisible(bool(project.project_type) and project.project_type != 'power_cycle' and show_batch)
        if not idle:
            title = '通道运行状态'
            if notice:
                title = '通道快照' if project.channel_snapshot_label else '当前通道配置'
            self.channel_title.setText(title + '   ' + project.channel_text)
        if aging:
            data = project.test_overview or {}
            same = same_aging_batch(project)
            self.aging_alert.setVisible(bool(show_batch and (same or not data.get('job_id'))
                                             and any(r['state'] == 'abnormal' for r in data.get('rows', ()))))
        else:
            self.aging_alert.hide()
        self.activity.setVisible(bool(self.activity.text()))

    def set_project(self, project, *, entering=False):
        assert_gui_thread()
        if project == self.project and not entering:
            return
        previous = self.project
        if self._metric_dialog is not None and (self.project is None or
                (project.project_id, project.run_id, project.project_type) !=
                (self.project.project_id, self.project.run_id, self.project.project_type)):
            self._metric_dialog.close()
        elif self._metric_dialog is not None:
            self._metric_dialog.refresh_review(project)
        new_scope = self.project is None or self.project.project_id != project.project_id
        if self._refreshed:
            if entering or new_scope:
                self.phase_tabs.select_snapshot(entry_phase(project))
                self._follow = None
                self.execution_scroll.verticalScrollBar().setValue(0)
            elif self._follow == (project.project_id, project.run_id):
                self._follow = None
                self.phase_tabs.select_snapshot(MONITOR)
                self.execution_scroll.verticalScrollBar().setValue(0)
        self.project = None
        self.power_history.setVisible(project.project_type != 'service_aging')
        self.test_type_panel.set_project(project)
        self.inspection_entry.set_project(project)
        cycles_visible = project.project_type != 'service_aging'
        setup = setup_summary(project) if self._refreshed and cycles_visible else ''
        self.tool_actions[1].setVisible(cycles_visible)
        self.quick_config.setText('测试配置…' if cycles_visible else '老化计划…')
        edit_hint = '编辑当前项目的测试配置，不会修改已有任务快照。任务运行或收尾时不可编辑'
        self.quick_config.setToolTip(edit_hint if cycles_visible else '调整当前项目的老化时长')
        self._fit_tools()
        self.quick_config.setEnabled(project.can_configure and project.editor_kind != 'channels')
        self.quick_environment.setEnabled(project.can_configure and project.editor_kind != 'configuration')
        note = preparation(project) if not project.can_stop and project.directory else ''
        self.preparation.setVisible(bool(note))
        if note:
            self.preparation.show_review(note, self._review_preparation)
        if new_scope and self._refreshed and not self._user_config_visibility:
            self._set_configuration_visible(cycles_visible and self.width() >= 1100)
        if not self._refreshed:
            self.summary.setVisible(cycles_visible)
            self.channel_card.setVisible(cycles_visible)
        self.pipeline_button.setVisible(cycles_visible)
        start_label = '开始测试' if cycles_visible else '开始监测'
        self.start_button.setText(start_label if self._refreshed else '▷ ' + start_label)
        if self._refreshed:
            self.cycle_metrics.setVisible(cycles_visible and not setup)
            if cycles_visible:
                alert = power_alert(project)
                self.issue_text.setText(' · '.join(filter(None, (f'当前异常 {project.attention_text} 项', alert))))
                self.issue_text.setToolTip('<qt>' + escape(alert) + '</qt>')
                self.activity.setText(power_activity(project))
                if setup:
                    self.test_type_panel.ring.hide()
                self.cycle_metrics.set_values(project.elapsed, project.failure_text, project.attention_text,
                                              has_attention=bool(project.attention_count))
            else:
                overview = project.test_overview or {}
                self._set_aging_metrics(overview)
                same_batch = project.run_id and project.run_id in (overview.get('job_id'), overview.get('evidence_run_id'))
                self.aging_alert_button.setEnabled(bool(same_batch))
                self.activity.clear()
            self.stop_button.setText('停止测试' if cycles_visible else '停止监测')
            self.percent.setVisible(not setup and project.project_type != 'power_cycle')
        self.name.setText(project.name)
        metadata = (project.directory if project.display_name else '', f'类型：{project.test_type}', f'DUT：{project.dut}', project.started_text)
        self.metadata.setText('   |   '.join(filter(None, metadata)))
        if self._refreshed:
            symbol = test_type_symbol(project.project_type, project.test_type)
            self.type_symbol.setVisible(bool(symbol))
            if symbol:
                self.type_symbol.icon = semantic_icon(symbol)
                self.type_symbol.update()
            self.name.setToolTip(project.caption)
            self.metadata.setToolTip(self.metadata.text())
        self.state.set_project_state(project.state, project.state_text)
        self.start_button.setEnabled(project.can_start)
        self.environment_button.setEnabled(project.can_check_environment)
        self.stop_button.setEnabled(project.can_stop)
        for control in (self.start_button, self.environment_button):
            control.setToolTip('核对已保存配置和明确通道后，确认调用原业务执行入口' if control.isEnabled()
                else '演示模式、历史结果未知或已有任务执行/收尾时不可启动')
        if project.line_check_blocker:
            self.environment_button.setToolTip(project.line_check_blocker)
        self.stop_button.setToolTip('请求当前任务安全停止，等待原业务确认终态')
        self.percent.setText(f'{project.progress}%' if project.progress is not None else '—')
        self.percent.ensurePolished()
        self.percent.setMinimumWidth(self.percent.fontMetrics().horizontalAdvance(self.percent.text()))
        self.progress.setVisible(not setup and project.progress is not None)
        self.progress.setValue(project.progress or 0)
        caption = setup or project.progress_text
        target = re.search(r'(?<=\d)(\s*/\s*\d+\s*轮)$', caption) if self._refreshed and cycles_visible else None
        if target:
            self.progress_text.setTextFormat(Qt.TextFormat.RichText)
            self._progress_parts = caption[:target.start()], target.group()
            self.refresh_typography()
        else:
            self._progress_parts = None
            self.progress_text.setTextFormat(Qt.TextFormat.PlainText)
            self.progress_text.setText(caption)
        self.progress_text.setAccessibleName(caption)
        if not self._refreshed:
            self.elapsed.setText('运行时间  ' + project.elapsed)
            self.success.setText('✓ 成功  ' + project.success_text)
            self.failure.setText('异常  ' + project.attention_text)
        self.run_id.setText(project.run_id or '尚无任务编号')
        if self._refreshed:
            self.progress_text.setToolTip('任务或批次：' + project.run_id if project.run_id else '')
        self.run_id.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        stage = '当前阶段：' + project.task_stage if project.task_stage else ''
        self.stage.setText(' · '.join(filter(None, (stage, project.resume_detail))))
        if self._refreshed:
            tone = V13_PALETTE.neutral
            style = (f'padding: 5px 10px; background: {tone.background}; color: {tone.text};'
                     f'border-radius: 6px; border-left: 3px solid {tone.symbol};')
            if self.stage.styleSheet() != style:
                self.stage.setStyleSheet(style)
            overview = project.test_overview or {}
            current = project.run_id and project.run_id in (overview.get('job_id'), overview.get('run_id'))
            stamps = [history_datetime(row.get('last_receipt_at')) for row in overview.get('rows', ())] if current else []
            stamp = max((value for value in stamps if value is not None), default=None)
            self.receipt.setText('最近通道回执  ' + stamp.strftime('%m-%d %H:%M:%S') if stamp else '')
            self.receipt.setVisible(stamp is not None)
        if not self._refreshed:
            self.stage.setVisible(cycles_visible and bool(stage or project.resume_detail))
        title = '通道配置' if setup else '通道运行状态'
        channel_text = project.channel_text.removesuffix(' · 尚无执行快照') if setup else project.channel_text
        self.channel_title.setText(title + '   ' + channel_text)
        self.channel_title.setToolTip(project.channel_snapshot_label or '当前项目配置；未收到实际任务事件时不推定运行')
        if new_scope:
            with QSignalBlocker(self.channel_scope):
                self.channel_scope.setCurrentIndex(0)
        self.channel_scope.setVisible(self._refreshed and any(not c.selected for c in project.channels))
        self._show_channels(project, new_scope)
        if self._refreshed:
            self._present_phase(project)
            if new_scope or previous.run_id != project.run_id or entering:
                for section in (self.issue, self.aging_alert, self.summary, self.aging_metrics):
                    flash_status(section, None)
            elif project.run_id and self.phase_tabs.currentIndex() != PREPARE:
                if project.attention_count > previous.attention_count:
                    flash_status(self.issue if cycles_visible else self.aging_alert, 'error')
                elif previous.attention_count and not project.attention_count and (
                        project.attention_recovered if cycles_visible else aging_recovered(previous, project)):
                    flash_status(self.summary if cycles_visible else self.aging_metrics, 'recovered')
        snapshot = (project.project_id, project.configuration, project.channel_snapshot_label, cycles_visible,
                    project.can_configure, project.editor_kind, project.run_id, project.configuration_identity,
                    project.started_text, project.test_type, project.saved_revision, project.dirty)
        if snapshot == self._configuration_snapshot:
            self.project = project
            return
        expanded = (not new_scope and getattr(self, '_technical_key', None) == (project.project_id, project.run_id)
                    and self.technical_button.isChecked())
        self._technical_key = None
        self._configuration_snapshot = None
        while self.config_layout.count():
            widget = self.config_layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        title_row = QWidget()
        row = QHBoxLayout(title_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(label('任务配置快照' if project.configuration_identity or project.channel_snapshot_label
                            else '测试配置', 'section'))
        row.addStretch()
        if cycles_visible:
            self.edit_button = self.quick_config
        else:
            # 老化计划只调整时长，完整测试项仍需单独入口。
            self.edit_button = button('编辑配置…', self.configuration_requested.emit)
            self.edit_button.setEnabled(project.can_configure and project.editor_kind != 'channels')
            self.edit_button.setToolTip(edit_hint)
            row.addWidget(self.edit_button)
        self.config_layout.addWidget(title_row)
        if self._refreshed and project.run_id:
            identity = project.configuration_identity
            if identity:
                job_id, run_id, _ = identity
                scope_text = f'原任务  {job_id}\n批次  {run_id}'
            else:
                scope_text = '任务  ' + project.run_id + '\n原批次完整配置目录不可用'
            overview = label(' · '.join(filter(None, (project.test_type, project.started_text,
                                                       snapshot_summary(project)))), 'muted')
            overview.setTextFormat(Qt.TextFormat.PlainText)
            overview.setWordWrap(True)
            self.config_layout.addWidget(overview)
            if identity and identity[2]:
                scope_text += '\n配置版本  ' + identity[2]
            self._technical_key = (project.project_id, project.run_id)
            self.technical_button = button('任务详细信息 ▸')
            self.technical_button.setCheckable(True)
            self.config_layout.addWidget(self.technical_button)
            batch = label(scope_text, 'muted')
            batch.setTextFormat(Qt.TextFormat.PlainText)
            batch.setWordWrap(True)
            batch.setMinimumWidth(0)
            batch.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            batch.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                          Qt.TextInteractionFlag.TextSelectableByKeyboard)
            self.config_layout.addWidget(batch)
            batch.hide()
            self.technical_button.toggled.connect(batch.setVisible)
            self.technical_button.toggled.connect(lambda checked, control=self.technical_button:
                                                 control.setText('任务详细信息 ▾' if checked else '任务详细信息 ▸'))
            self.technical_button.setChecked(expanded)
            if identity:
                def show_snapshot():
                    self.snapshot_directory_requested.emit(project.project_id, *identity)
                self.config_layout.addWidget(button('查看完整批次配置…', show_snapshot))
        for name, fields in project.configuration:
            if self._refreshed and project.configuration_identity and name == '项目版本':
                fields = tuple((key, value) for key, value in fields if key != '配置版本')
            group = QWidget()
            section = QVBoxLayout(group)
            section.setContentsMargins(0, 6, 0, 6)
            section.addWidget(label('▾  ' + name, 'section'))
            form = QFormLayout()
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            for key, value in fields:
                field = label(value)
                field.setWordWrap(True)
                field.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                form.addRow(key, field)
            section.addLayout(form)
            self.config_layout.addWidget(group)
        if not project.configuration:
            text = label('尚无可显示的配置快照', 'muted')
            text.setWordWrap(True)
            self.config_layout.addWidget(text)
        self.config_layout.addStretch()
        self.config_layout.activate()
        self.configuration.updateGeometry()
        self._configuration_snapshot = snapshot
        self.project = project

    def toggle_configuration(self):
        self._user_config_visibility = True
        self._set_configuration_visible(self.config_scroll.isHidden())

    def _channel_scope_changed(self):
        if self.project is not None:
            self._show_channels(self.project)

    def _show_channels(self, project, new_scope=False):
        channels = tuple(c for c in project.channels if c.selected or self.channel_scope.currentData())
        self.channels.set_channels(channels, new_scope=new_scope)
        self.channel_model.set_channels(channels)
        self.channel_modes.setVisible(bool(channels))
        self.no_channels.setVisible(not channels)

    def _open_metric_detail(self, metric):
        project = self.project
        if project is None or project.project_type == 'service_aging':
            return
        if self._metric_dialog is not None:
            self._metric_dialog.close()
        dialog = PowerMetricDetailDialog(project, metric, self)
        dialog.review_requested.connect(self.review_requested)
        dialog.related_requested.connect(lambda key, record: self.shortcut_requested.emit(
            key, project, record.channel, record))
        dialog.reread_requested.connect(self.receipt_reread_requested)
        self._metric_dialog = dialog
        dialog.finished.connect(self._metric_detail_closed)
        dialog.show()
        self.metric_detail_opened.emit(project, POWER_METRIC_LABELS[metric], dialog.has_records)

    def _metric_detail_closed(self, _result):
        self._metric_dialog = None

    def review_submitted(self, identifier):
        if self._metric_dialog:
            self._metric_dialog.review_status(identifier, '正在保存核对记录…' if identifier is not None else '核对请求未受理，请重试')

    def review_finished(self, result):
        dialog = self._metric_dialog
        if dialog and dialog.request_id == result.identifier:
            dialog.review_status(None, result.error)

    def hideEvent(self, event):
        if self._metric_dialog is not None and not event.spontaneous():
            self._metric_dialog.close()
        super().hideEvent(event)

    def _set_configuration_visible(self, visible):
        self.config_scroll.setVisible(visible)
        self.config_toggle.setText('收起配置' if visible else '查看配置')

    def set_channel_mode(self, mode):
        assert_gui_thread()
        self.channel_modes.setCurrentIndex(mode)
        self.channel_modes.update_current_geometry()
        self.matrix_button.setChecked(mode == 0)
        self.table_button.setChecked(mode == 1)

    def _table_channel_menu(self, point):
        index = self.channel_table.indexAt(point)
        if index.isValid():
            self.channel_context_menu(index.data(Qt.ItemDataRole.UserRole), self.channel_table.viewport().mapToGlobal(point))

    def channel_context_menu(self, number, point):
        channel = next((c for c in self.project.channels if c.number == number), None)
        if channel is not None:
            self._channel_target = self.project, number
            self.recovery_action.setData((self.project.project_id, number))
            self.recovery_action.setEnabled(channel.can_resume and channel.selected)
            target = _channel_history_target(self.project, number)
            self.channel_history_action.setData(target)
            self.channel_history_action.setEnabled(target is not None)
            self.recovery_menu.popup(point)

    def _channel_history_menu_selected(self):
        target = self.channel_history_action.data()
        if target is not None:
            self.channel_history_requested.emit(*target)

    def _resume_menu_selected(self):
        project, number = self.recovery_action.data()
        self.resume_requested.emit(project, number)

    def _power_log_menu_selected(self, kind):
        target = self.recovery_action.data()
        if target is not None:
            project, number = target
            self.power_log_requested.emit(project, number, kind)

    def sync_channel_snapshots(self, projects, selected_project):
        if not self.dialogs:
            return
        by_id = {project.project_id: project for project in projects}
        for dialog in tuple(self.dialogs):
            project = by_id.get(dialog.target[0])
            if project is None:
                dialog.close()
            else:
                dialog.sync_project(project, project.project_id == selected_project)

    def open_channel(self, number):
        project = self.project
        if project is None:
            return
        channel = next((c for c in project.channels if c.number == number), None)
        if channel is None:
            return
        target = project.project_id, number
        dialog = next((item for item in self.dialogs if item.target == target), None)
        if dialog is None:
            dialog = _ChannelSnapshotDialog(self, *target)
            self.dialogs.append(dialog)
            dialog.finished.connect(lambda result: self.dialogs.remove(dialog))
        dialog.refresh_snapshot(project, channel)
        if dialog.isMinimized():
            dialog.showNormal()
        elif not dialog.isVisible():
            dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_tools()
        self._fit_header()

    def _fit_tools(self):
        controls = (self.tools, self.quick_environment, self.quick_config, self.results, self.phase_tabs)
        compact = self.width() < sum(w.sizeHint().width() for w in controls) + scaled(82)
        self.tool_row.setDirection(QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight)
        inline = self._refreshed and not compact and self.width() >= scaled(1000) and self.height() < scaled(630)
        self.navigation_row.setDirection(QBoxLayout.Direction.LeftToRight if inline else QBoxLayout.Direction.TopToBottom)

    def _fit_header(self):
        narrow = self.width() < scaled(890)
        if narrow != self._narrow:
            self._narrow = narrow
            self.header_layout.setDirection(QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight)
        if not self._user_config_visibility:
            width = 1100 if self._refreshed else 850
            aging = self._refreshed and self.project and self.project.project_type == 'service_aging'
            self._set_configuration_visible(self.width() >= width and not aging)
