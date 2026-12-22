"""Responsive cards and a sortable table share one immutable project model."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Optional

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPointF, QRectF, QSignalBlocker, QSize, Qt, QSortFilterProxyModel, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QBoxLayout, QComboBox, QGridLayout, QHBoxLayout,
    QFrame, QLineEdit, QListView, QSizePolicy, QStackedWidget, QStyle,
    QStyledItemDelegate, QTableView, QVBoxLayout, QWidget)

from src.models.workbench_presentation import matches_project_filter
from src.services.workbench_guidance import power_alert, setup_summary
from src.models.project_profile import COLLECTOR_LABELS
from src.ui.qt.showcase_components import ElidedProjectCombo, MetricCard, project_status_icon, project_status_style, semantic_icon, test_type_symbol
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.table_sorting import sort_key, less_than
from src.ui.qt.typography import scaled, set_row_height
from src.ui.qt.theme import (BORDER, BRAND, CARD_PADDING, DANGER, GAP, MUTED, SUCCESS, TEXT,
    V13_PALETTE, assert_gui_thread, button, label)
from src.ui.qt.system_health_panel import SystemHealthPanel


PROJECT_METRICS = (
    ('', '已打开项目', '全部状态'),
    ('running', '运行中项目', '运行中'),
    ('queued', '等待中项目', '等待中'),
    ('completed', '最近任务已完成的项目', '最近任务已完成'),
    ('attention', '需关注项目', '需关注'),
    ('unknown', '状态待核实项目', '状态待核实'),
)
WORKBENCH_CARD_HEIGHT = 174
COMPACT_CARD_HEIGHT = 103
_RUN_ROLE = Qt.ItemDataRole.UserRole + 2
_PRIORITY_ROLE = Qt.ItemDataRole.UserRole + 3
HEALTH_CAPTIONS = {'healthy': '健康', 'abnormal': '异常', 'unknown': '未知', 'unavailable': '未接入'}


def elapsed_seconds(value):
    parts = value.split(':')
    return sum(int(n) * factor for n, factor in zip(parts, (3600, 60, 1))) if len(parts) == 3 and all(n.isdigit() for n in parts) else -1


@dataclass(frozen=True)
class RunDisplay:
    elapsed: str
    seconds: int
    headline: str
    detail: str
    latest: str
    progress: Optional[int]
    aging: bool
    plan: str = ''
    coverage: str = ''
    health_counts: tuple = ()

    @property
    def table_detail(self):
        if self.aging:
            return '\n'.join(filter(None, (' · '.join(filter(None, (self.detail, self.coverage))),
                                           ' · '.join(filter(None, (self.plan, self.latest))))))
        percent = f'{self.progress}%' if self.progress is not None else ''
        headline = ' · '.join(filter(None, (percent, self.headline)))
        return '\n'.join(filter(None, (headline, self.detail)))


def _run_display(project):
    # Older snapshots predate the typed project profile.
    aging = project.project_type == 'service_aging' if project.project_type else project.test_type == '全业务老化'
    if not aging:
        progress = None if matches_project_filter(project, 'idle') else project.progress
        return RunDisplay(project.elapsed, elapsed_seconds(project.elapsed), setup_summary(project) or project.progress_text,
                          project.task_stage, '', progress, False)

    observations = project.test_overview or {}
    samples = [row for row in observations.get('rows', ()) if row.get('source') in ('manual', 'icmp', 'jsonl')]
    counts = Counter(row.get('state') for row in samples)
    health_counts = ()
    detail = '暂无业务观测'
    if samples:
        healthy, abnormal = counts['healthy'], counts['abnormal']
        health_counts = (('healthy', healthy), ('abnormal', abnormal), ('unknown', len(samples) - healthy - abnormal))
        detail = ' · '.join(f'{HEALTH_CAPTIONS[state]} {value}' for state, value in health_counts)
    latest = ''
    observed = (row.get('last_observation') for row in samples)
    stamp = max((value for value in observed if type(value) in (int, float) and 0 <= value < 1e12), default=None)
    if stamp is not None:
        try:
            latest = '最近检测 ' + datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M:%S')
        except (ValueError, OSError, OverflowError):
            pass
    unconnected = sum(row.get('source') == 'unavailable' for row in observations.get('rows', ()))
    coverage = f'未接入 {unconnected}' if unconnected else ''
    if unconnected:
        health_counts += (('unavailable', unconnected),)
    target = observations.get('target_hours')
    plan = f'计划 {target:g} 小时' if type(target) in (int, float) and 0 < target < 1e12 else ''
    duration = observations.get('elapsed_seconds')
    if type(duration) not in (int, float) or not 0 <= duration < 1e12:
        return RunDisplay('—', -1, '监测时长未知', detail, latest, None, True, plan, coverage, health_counts)
    seconds = int(duration)
    days, tail = divmod(seconds, 86400)
    hours, tail = divmod(tail, 3600)
    minutes, tail = divmod(tail, 60)
    elapsed = (f'{days} 天 ' if days else '') + f'{hours:02d}:{minutes:02d}:{tail:02d}'
    return RunDisplay(elapsed, seconds, '监测时长 ' + elapsed, detail, latest, None, True, plan, coverage, health_counts)


def _observation_time(value):
    if type(value) in (int, float):
        try:
            return datetime.fromtimestamp(value).strftime('%m-%d %H:%M:%S')
        except (ValueError, OverflowError, OSError):
            pass
    return ''


def _attention_summary(project):
    alert = power_alert(project)
    if alert:
        return alert
    overview = project.test_overview or {}
    if project.project_type == 'service_aging' and project.run_id in (
            overview.get('job_id'), overview.get('evidence_run_id')):
        for row in overview.get('rows', ()):
            if row.get('state') != 'abnormal':
                continue
            collector = row.get('collector')
            observed = _observation_time(row.get('last_observation'))
            parts = [row.get('label'), COLLECTOR_LABELS.get(collector, collector), row.get('detail'),
                     f'最近观测 {observed}' if observed else '']
            incident = next((item for item in overview.get('incidents', ())
                             if item.get('dut_id') == row.get('dut_id') and item.get('collector') == collector
                             and item.get('closed_at') is None), None)
            if incident:
                start, last = incident.get('first_at'), incident.get('last_at')
                if all(type(value) in (int, float) for value in (start, last)) and last > start:
                    parts.append(f'已观测异常 {last - start:.0f} 秒')
            return ' · '.join(filter(None, parts))
        for row in overview.get('dut_presence', ()):
            if row.get('state') == 'offline':
                return ' · '.join(filter(None, (row.get('label'), '设备离线', row.get('detail'),
                                                 _observation_time(row.get('last_observation')))))
    return ' · '.join(dict.fromkeys(filter(None, (project.state_text, project.task_stage or project.pipeline_detail
                                                   or project.progress_text))))


class AttentionStrip(QFrame):
    """Project-scoped read-only navigation using the same snapshots as the cards."""
    requested = Signal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName('OverviewAttention')
        self._alarm = None
        self._projects = {}
        self._choices = ()
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 12, 8)
        self.mark = label('')
        row.addWidget(self.mark)
        row.addWidget(label('需关注', 'section'))
        self.projects = ElidedProjectCombo(self)
        self.projects.setAccessibleName('选择需关注的项目')
        self.projects.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.projects.setMinimumContentsLength(12)
        self.projects.setMinimumWidth(scaled(138))
        row.addWidget(self.projects)
        self.summary = label('')
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self.summary, 1)
        self.locate = button('定位异常', self._locate)
        self.locate.setAccessibleName('定位当前关注项目的异常证据')
        row.addWidget(self.locate)
        self.projects.currentIndexChanged.connect(self._update_summary)
        self.hide()

    def update_projects(self, projects):
        self._projects = {project.project_id: project for project in projects if matches_project_filter(project, 'attention')}
        choices = tuple((project.project_id, project.caption) for project in self._projects.values())
        if choices != self._choices:
            selected = self.projects.currentData()
            names = Counter(name for _, name in choices)
            with QSignalBlocker(self.projects):
                self.projects.clear()
                for key, name in choices:
                    self.projects.addItem(name if names[name] == 1 else f'{name}（{key}）', key)
                if choices:
                    self.projects.setCurrentIndex(max(0, self.projects.findData(selected)) if selected else 0)
            self._choices = choices
        self.setVisible(bool(choices))
        if choices:
            self._update_summary()

    def _update_summary(self):
        project = self._projects.get(self.projects.currentData())
        if project:
            name = self.projects.currentText()
            if self.projects.toolTip() != name:
                self.projects.setToolTip(name)
                self.projects.updateGeometry()
            alarm = bool(project.attention_count or project.attention_records or matches_project_filter(project, 'failed'))
            if self._alarm != alarm:
                self._alarm = alarm
                colors = V13_PALETTE.error if alarm else V13_PALETTE.neutral
                self.mark.setPixmap(semantic_icon('warning' if alarm else 'question', colors.text).pixmap(18, 18))
                background = '#fff8f7' if alarm else V13_PALETTE.surface
                self.setStyleSheet(f'QFrame#OverviewAttention {{background: {background}; border: 1px solid '
                                   f'{V13_PALETTE.border}; border-left: 3px solid {colors.text}; border-radius: 7px;}}')
                self.locate.setText('定位异常' if alarm else '查看项目')
                self.locate.setAccessibleName('定位当前关注项目的异常证据' if alarm else '查看待核实项目')
            summary = _attention_summary(project)
            if self.summary.text() != summary:
                self.summary.setText(summary)
                self.summary.setToolTip(summary)
                metrics = self.summary.fontMetrics()
                self.summary.setMinimumWidth(min(metrics.horizontalAdvance(summary), 12 * metrics.horizontalAdvance('项')))

    def _locate(self):
        identifier = self.projects.currentData()
        if identifier in self._projects:
            self.requested.emit(identifier)


def _project_priority(project):
    return next((rank for rank, key in enumerate(('running', 'attention', 'active'))
                 if matches_project_filter(project, key)), 3)


class ProjectTableModel(QAbstractTableModel):
    HEADERS = ('项目名称', '测试类型', '任务状态', '运行时间', '进度 / 数据来源', '当前异常', '累计成功', '历史失败')

    def __init__(self, parent=None, *, refreshed=False):
        super().__init__(parent)
        self.refreshed = refreshed
        self.projects = ()
        self.runs = ()

    def replace(self, projects):
        assert_gui_thread()
        # The workspace identifies projects by UUID, including after a rename.
        projects = tuple({p.project_id: p for p in projects}.values())
        if projects == self.projects:
            return
        if tuple(p.project_id for p in projects) == tuple(p.project_id for p in self.projects):
            changed = [row for row, project in enumerate(projects) if project != self.projects[row]]
            if self.refreshed:
                runs = list(self.runs)
                for row in changed:
                    runs[row] = _run_display(projects[row])
                self.runs = tuple(runs)
            self.projects = projects
            for row in changed:
                self.dataChanged.emit(self.index(row, 0), self.index(row, len(self.HEADERS) - 1), [])
            return
        self.beginResetModel()
        self.projects = projects
        self.runs = tuple(map(_run_display, projects)) if self.refreshed else ()
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.projects)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.HEADERS)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.projects):
            return None
        project = self.projects[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return project
        if role == _PRIORITY_ROLE:
            return _project_priority(project) * len(self.projects) + index.row()
        run = self.runs[index.row()] if self.refreshed else None
        if role == _RUN_ROLE:
            return run
        values = (project.caption, project.test_type, project.state_text, run.elapsed if run else project.elapsed,
                   run.table_detail if run else project.progress_text, project.attention_text,
                   project.success_text, project.failure_text)
        if role == Qt.ItemDataRole.DecorationRole and index.column() == 2:
            return project_status_icon(project.state)
        if role == Qt.ItemDataRole.ToolTipRole and index.column() == 0:
            parts = [project.caption, project.state_text, project.channel_text,
                     f'累计成功 {project.success_text} · 历史失败 {project.failure_text} · 当前异常 {project.attention_text}']
            if run:
                parts.extend((run.headline, run.detail, run.latest, project.finished_text))
                if project.attention_count:
                    parts.append(_attention_summary(project))
            return '\n'.join(filter(None, parts))
        if role == Qt.ItemDataRole.AccessibleDescriptionRole and index.column() == 0:
            return '\n'.join(filter(None, (project.state_text, run.table_detail))) if run else project.state_text
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return values[index.column()]
        if role == Qt.ItemDataRole.UserRole + 1:
            if index.column() == 5:
                return project.attention_count
            if index.column() in (6, 7):
                count = project.success_count if index.column() == 6 else project.failure_count
                return count
            if index.column() == 3:
                seconds = run.seconds if run else elapsed_seconds(project.elapsed)
                return seconds if seconds >= 0 else None
            if index.column() == 4:
                return run.progress if run and not run.aging else values[4]
            return values[index.column()]
        if role == Qt.ItemDataRole.ForegroundRole and index.column() == 5 and project.attention_count:
            return QColor(DANGER)
        return None

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if self.refreshed and section == 4:
                return '进展 / 业务观测'
            return self.HEADERS[section]
        return None


class ProjectFilter(QSortFilterProxyModel):
    def __init__(self, parent=None, *, prioritize=False):
        super().__init__(parent)
        self.keyword, self.state = '', ''
        self.prioritize = prioritize
        self.setSortRole(Qt.ItemDataRole.UserRole + 1)

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        natural = self.prioritize and column == -1
        self.setSortRole(_PRIORITY_ROLE if natural else Qt.ItemDataRole.UserRole + 1)
        super().sort(0 if natural else column, Qt.SortOrder.AscendingOrder if natural else order)

    def lessThan(self, left, right):
        role = self.sortRole()
        if role == _PRIORITY_ROLE:
            return left.data(role) < right.data(role)
        return less_than(sort_key(left.data(role)), sort_key(right.data(role)), self.sortOrder())

    def filterAcceptsRow(self, row, parent):
        project = self.sourceModel().projects[row]
        return self.keyword in (project.caption + ' ' + project.dut).casefold() and matches_project_filter(project, self.state)

    def set_filter(self, keyword, state):
        self.keyword, self.state = keyword.casefold(), state
        self.invalidateFilter()


class ProjectCardDelegate(QStyledItemDelegate):
    """Paint only visible cards; no per-project widget tree or refresh timer."""
    def sizeHint(self, option, index):
        return QSize(max(1, self.parent().gridSize().width()), scaled(194))

    def paint(self, painter, option, index):
        project = index.data(Qt.ItemDataRole.UserRole)
        if project is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(1, 1, -GAP, -GAP)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setPen(QPen(QColor(V13_PALETTE.brand), 2))
        else:
            painter.setPen(QColor('#F0B7B7' if project.attention_count else BORDER))
        painter.setBrush(QColor('white'))
        painter.drawRoundedRect(rect, 6, 6)
        x, y, width = rect.x() + 16, rect.y() + 12, rect.width() - 32
        normal = QFont(option.font)
        title = QFont(normal)
        title.setBold(True)
        title.setPointSize(normal.pointSize() + 1)
        painter.setFont(normal)
        metrics = painter.fontMetrics()
        style = project_status_style(project.state)
        icon_size, padding, spacing = 16, 7, 4
        badge_width = min(width * .54, metrics.horizontalAdvance(project.state_text) + icon_size + spacing + 2 * padding)
        badge = QRectF(x + width - badge_width, y, badge_width, scaled(23))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(style.background))
        painter.drawRoundedRect(badge, 11, 11)
        icon_rect = QRectF(badge.x() + padding, badge.center().y() - icon_size / 2, icon_size, icon_size)
        project_status_icon(project.state).paint(painter, icon_rect.toRect())
        caption = badge.adjusted(padding + icon_size + spacing, 0, -padding, 0)
        painter.setPen(QColor(style.ink))
        painter.drawText(caption, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         metrics.elidedText(project.state_text, Qt.TextElideMode.ElideRight, max(0, int(caption.width()))))
        painter.setFont(title)
        painter.setPen(QColor(TEXT))
        painter.drawText(QRectF(x, y, width - badge_width - 8, scaled(25)), Qt.AlignmentFlag.AlignVCenter,
            painter.fontMetrics().elidedText(project.caption, Qt.TextElideMode.ElideRight, int(width - badge_width - 8)))
        painter.setFont(normal)
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(x, y + scaled(29), width, scaled(23)), Qt.AlignmentFlag.AlignVCenter,
            metrics.elidedText(project.dut + '  |  ' + project.test_type, Qt.TextElideMode.ElideRight, int(width)))
        painter.setPen(QColor(TEXT))
        painter.setFont(title)
        progress = f'{project.progress}%' if project.progress is not None else '—'
        painter.drawText(QRectF(x, y + scaled(58), 64, scaled(26)), Qt.AlignmentFlag.AlignVCenter, progress)
        painter.setFont(normal)
        painter.drawText(QRectF(x + 65, y + scaled(58), width - 65, scaled(26)), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            metrics.elidedText(project.progress_text, Qt.TextElideMode.ElideRight, int(width - 65)))
        bar = QRectF(x, y + scaled(90), width, 8)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor('#E2E7EC'))
        painter.drawRoundedRect(bar, 4, 4)
        if project.progress is not None and project.progress > 0:
            painter.setBrush(QColor(BRAND))
            painter.drawRoundedRect(QRectF(x, bar.y(), width * min(100, max(0, project.progress)) / 100, 8), 4, 4)
        painter.setPen(QColor(TEXT))
        painter.drawText(QRectF(x, y + scaled(102), width, scaled(21)), Qt.AlignmentFlag.AlignVCenter,
            metrics.elidedText(project.channel_text, Qt.TextElideMode.ElideRight, int(width)))
        summary = f'累计成功 {project.success_text} · 历史失败 {project.failure_text} · 当前异常 {project.attention_text}'
        painter.drawText(QRectF(x, y + scaled(123), width, scaled(21)), Qt.AlignmentFlag.AlignVCenter,
            metrics.elidedText(summary, Qt.TextElideMode.ElideRight, int(width)))
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(x, y + scaled(146), width - 75, scaled(21)), Qt.AlignmentFlag.AlignVCenter, project.elapsed)
        painter.setPen(QColor(BRAND))
        painter.drawText(QRectF(x + width - 75, y + scaled(146), 75, scaled(21)), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, '查看详情  ›')
        painter.restore()


class WorkbenchCardDelegate(ProjectCardDelegate):
    """Show project identity, then the reported run data for its test type."""

    def sizeHint(self, option, index):
        return QSize(max(1, self.parent().gridSize().width()), self.parent().gridSize().height())

    def paint(self, painter, option, index):
        project = index.data(Qt.ItemDataRole.UserRole)
        if project is None:
            return
        run = index.data(_RUN_ROLE)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(option.rect).adjusted(1, 1, -9, -9)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        outline = V13_PALETTE.border
        if project.attention_count:
            outline = '#EAB2B2'
        elif matches_project_filter(project, 'running'):
            outline = '#A7CCC8'
        if selected or hover:
            outline = V13_PALETTE.brand if selected else '#A7CCC8'
        painter.setPen(QPen(QColor(outline), 2 if selected else 1))
        painter.setBrush(QColor(V13_PALETTE.hover_background if hover else V13_PALETTE.surface))
        painter.drawRoundedRect(frame, 9, 9)
        if project.attention_count or matches_project_filter(project, 'running'):
            color = V13_PALETTE.error.symbol if project.attention_count else V13_PALETTE.brand
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(color))
            painter.drawRoundedRect(QRectF(frame.x() + 1, frame.y() + 12, 3, frame.height() - 24), 1.5, 1.5)
        x, y, width = frame.x() + 13, frame.y() + 10, frame.width() - 26
        if width <= 0:
            painter.restore()
            return
        normal = QFont(option.font)
        bold = QFont(normal)
        bold.setBold(True)
        title = QFont(bold)
        title.setPointSizeF(max(9.0, normal.pointSizeF() + 1))
        metric = QFont(title)
        metric.setPixelSize(scaled(23))

        def line(text, left, top, span, ink=V13_PALETTE.text, font=normal, *, right=False):
            if span <= 0:
                return
            painter.setFont(font)
            painter.setPen(QColor(ink))
            caption = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, int(span))
            anchor = Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft
            painter.drawText(QRectF(left, top, span, max(20, painter.fontMetrics().height() + 2)), Qt.AlignmentFlag.AlignVCenter | anchor, caption)

        style = project_status_style(project.state)
        painter.setFont(normal)
        badge_width = min(width * .52, painter.fontMetrics().horizontalAdvance(project.state_text) + 29)
        badge_x = x + width - badge_width
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(style.background))
        painter.drawRoundedRect(QRectF(badge_x, y, badge_width, scaled(21)), 6, 6)
        project_status_icon(project.state).paint(painter, QRectF(badge_x + 5, y + scaled(3), 14, 14).toRect())
        line(project.state_text, badge_x + 22, y, badge_width - 26, style.ink)
        metadata = ' · '.join(filter(None, (project.test_type, project.dut if project.dut != '—' else '')))
        symbol = test_type_symbol(project.project_type, project.test_type)
        inset = 0
        if symbol and width >= 210:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor('#E9F4F3'))
            painter.drawRoundedRect(QRectF(x, y + scaled(1), 31, 32), 6, 6)
            semantic_icon(symbol, V13_PALETTE.brand).paint(painter, QRectF(x + 7, y + scaled(8), 17, 17).toRect())
            inset = 39
        line(project.caption, x + inset, y, width - inset - badge_width - 5, font=title)
        line(metadata, x + inset, y + scaled(20), width - inset, V13_PALETTE.muted)

        alert_ink = V13_PALETTE.error.text if project.attention_count else V13_PALETTE.muted
        issue = _attention_summary(project) if project.attention_count else ''
        if self.parent().compact:
            headline = run.detail if run.aging else run.headline
            if run.progress is not None:
                headline = f'{run.progress}% · {headline}'
            line(issue or headline, x, y + scaled(42), width,
                 V13_PALETTE.error.text if issue else V13_PALETTE.text, bold)
            subline = (project.finished_text or ' · '.join(filter(None, (
                run.elapsed if run.elapsed != '—' else '', project.channel_text, run.latest))))
            line(subline, x, y + scaled(63), width, V13_PALETTE.muted)
            painter.restore()
            return
        if run.aging:
            plan_width = min(scaled(110), width * .36) if run.plan else 0
            line(run.elapsed if run.seconds >= 0 else run.headline, x, y + scaled(44), width - plan_width, font=metric)
            line(run.plan, x + width - plan_width, y + scaled(46), plan_width, V13_PALETTE.muted, right=True)
            if run.health_counts:
                painter.setFont(normal)
                left = x
                for state, count in run.health_counts:
                    text = f'{HEALTH_CAPTIONS[state]} {count}'
                    ink = V13_PALETTE.muted
                    if count and state == 'abnormal':
                        ink = V13_PALETTE.error.text
                    elif count and state == 'healthy':
                        ink = V13_PALETTE.success.text
                    span = painter.fontMetrics().horizontalAdvance(text) + 2
                    line(text, left, y + scaled(84), min(span, x + width - left), ink)
                    left += span + 9
            else:
                line(run.detail, x, y + scaled(84), width, V13_PALETTE.muted)
            footer = issue or project.finished_text or run.latest or project.channel_text
        else:
            percent_width = scaled(43) if run.progress is not None else 0
            headline = run.headline or project.channel_text
            target = None
            if project.project_type == 'power_cycle' and run.progress is not None:
                headline = headline.removeprefix('整批已完成 ').removeprefix('已完成 ')
                target = re.search(r'(?<=\d)(\s*/\s*\d+\s*轮)$', headline)
            span = width - percent_width
            if target and span > 0:
                painter.setFont(metric)
                metrics = painter.fontMetrics()
                completed = metrics.elidedText(headline[:target.start()], Qt.TextElideMode.ElideRight, int(span))
                completed_width = metrics.horizontalAdvance(completed)
                baseline = y + scaled(46) + (max(20, metrics.height() + 2) - metrics.height()) / 2 + metrics.ascent()
                painter.setPen(QColor(V13_PALETTE.text))
                painter.drawText(QPointF(x, baseline), completed)
                if completed_width < span:
                    target_font = QFont(metric)
                    target_font.setPixelSize(scaled(15))
                    target_font.setWeight(QFont.Weight.Medium)
                    painter.setFont(target_font)
                    painter.setPen(QColor(MUTED))
                    caption = painter.fontMetrics().elidedText(target.group(), Qt.TextElideMode.ElideRight,
                                                               int(span - completed_width))
                    painter.drawText(QPointF(x + completed_width, baseline), caption)
            else:
                line(headline, x, y + scaled(46), span, font=metric if run.progress is not None else title)
            if run.progress is not None:
                line(f'{run.progress}%', x + width - percent_width, y + scaled(46), percent_width,
                     V13_PALETTE.brand, bold, right=True)
                track = QRectF(x, y + scaled(80), width, 6)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor('#E2ECEE'))
                painter.drawRoundedRect(track, 2, 2)
                if run.progress > 0:
                    painter.setBrush(QColor(V13_PALETTE.brand))
                    painter.drawRoundedRect(QRectF(x, track.y(), width * min(run.progress, 100) / 100, 6), 2, 2)
            secondary = issue or project.finished_text or run.detail or project.channel_text
            if run.elapsed not in ('', '—') and not (run.detail or issue or project.finished_text):
                secondary = ' · '.join(filter(None, (secondary, run.elapsed)))
            footer = ' · '.join(f'{label} {value}' for label, value in (
                ('累计成功', project.success_text), ('历史失败', project.failure_text), ('当前异常', project.attention_text))
                if value != '—')
            if not footer:
                footer = run.elapsed if run.elapsed != '—' else project.test_type
            if run.detail and not issue and not project.finished_text:
                secondary = ' · '.join(filter(None, (run.elapsed if run.elapsed != '—' else '', project.channel_text, run.detail)))
            line(secondary, x, y + scaled(90 if run.progress is not None else 83), width, alert_ink)
        link_width = scaled(77)
        painter.setPen(QColor(V13_PALETTE.border))
        painter.drawLine(int(x), int(y + scaled(122)), int(x + width), int(y + scaled(122)))
        line(footer, x, y + scaled(126), width - link_width, V13_PALETTE.muted)
        line('查看详情 ›', x + width - link_width, y + scaled(126), link_width, V13_PALETTE.brand, bold, right=True)
        painter.restore()


class CardList(QListView):
    def __init__(self, parent=None, *, refreshed=False):
        super().__init__(parent)
        self.refreshed = refreshed
        self.compact = False
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setWrapping(True)
        self.setUniformItemSizes(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setStyleSheet('QListView { border: none; background: transparent; }')
        self.setItemDelegate(WorkbenchCardDelegate(self) if refreshed else ProjectCardDelegate(self))
        self.setMouseTracking(refreshed)

    def reflow(self):
        width = max(1, self.viewport().width())
        count = self.model().rowCount() if self.model() is not None else 0
        if count > 1:
            # IconMode reserves room for a potential vertical scrollbar during
            # its wrapping pass, even when the final rows do not need one.
            width = max(1, width - self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent) - 2)
        minimum = (380 if width > 1000 else 270) if self.refreshed else 310
        columns = max(1, min(count or 1, 4, width // scaled(minimum)))
        height = COMPACT_CARD_HEIGHT if self.compact else WORKBENCH_CARD_HEIGHT
        size = QSize(max(1, width // columns - 1), scaled(height if self.refreshed else 194))
        if size != self.gridSize():
            self.setGridSize(size)
            if count:
                self.itemDelegate().sizeHintChanged.emit(self.model().index(0, 0))
            self.doItemsLayout()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()


class Dashboard(QWidget):
    project_requested = Signal(str)
    attention_requested = Signal(str)
    new_requested = Signal()
    open_requested = Signal()

    def __init__(self, parent=None, *, refreshed=False):
        super().__init__(parent)
        self.refreshed = refreshed
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9 if refreshed else GAP)
        heading = QHBoxLayout()
        heading.addWidget(label('总览工作台', 'title'))
        heading.addStretch()
        self.cards_button = button('▦  卡片视图', lambda: self.set_mode(0))
        self.list_button = button('☷  列表视图', lambda: self.set_mode(1))
        if refreshed:
            for control, text, symbol in ((self.cards_button, '卡片视图', 'grid'),
                                          (self.list_button, '列表视图', 'queue')):
                control.setText(text)
                control.setAccessibleName(text)
                control.setIcon(semantic_icon(symbol))
        for control in (self.cards_button, self.list_button):
            control.setCheckable(True)
            control.setProperty('viewMode', refreshed)
            if not refreshed:
                heading.addWidget(control)
        self.new_button = button('＋ 新建项目', self.new_requested.emit, 'primary')
        self.open_button = button('打开项目…', self.open_requested.emit)
        heading.addWidget(self.open_button)
        heading.addWidget(self.new_button)
        layout.addLayout(heading)
        # The original layout is still available in the side-by-side design preview.
        if not refreshed:
            self.metrics = QGridLayout()
            self.metric_cards = []
            self._metric_columns = 0
            for key, title, _ in PROJECT_METRICS:
                card = MetricCard(title, 0, self)
                card.setToolTip(title)
                card.layout().setContentsMargins(CARD_PADDING, CARD_PADDING // 2, CARD_PADDING, CARD_PADDING // 2)
                card.value_label.setAccessibleName(title)
                if key in ('running', 'attention'):
                    color = SUCCESS if key == 'running' else DANGER
                    card.value_label.setStyleSheet(f'color: {color}')
                self.metric_cards.append(card)
            layout.addLayout(self.metrics)
        self.attention = None
        if refreshed:
            self.attention = AttentionStrip(self)
            self.attention.requested.connect(self.attention_requested.emit)
            layout.addWidget(self.attention)
        self.filter_bar = QWidget()
        self.filter_bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.filter_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.filter_bar)
        self.filter_layout.setContentsMargins(0, 0, 0, 0)
        self.filter_heading = QHBoxLayout()
        self.filter_heading.addWidget(label('▎ 项目运行情况', 'section'))
        if refreshed:
            self.summary = label('', 'muted')
            self.summary.setTextFormat(Qt.TextFormat.RichText)
            self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse |
                                                Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
            self.summary.linkActivated.connect(self._filter_link)
            self.filter_heading.addWidget(self.summary)
            self.matches = button('', self.clear_project_filter, 'link')
            self.matches.setToolTip('清除总览搜索和状态筛选')
            self.matches.hide()
            self.filter_heading.addWidget(self.matches)
        self.filter_heading.addStretch()
        self.filter_layout.addLayout(self.filter_heading)
        self.filter_controls = QHBoxLayout()
        self.filter_controls.addStretch()
        self.filter_layout.addLayout(self.filter_controls)
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索名称或型号')
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(240)
        self.filter_controls.addWidget(self.search, 1)
        self.state_filter = QComboBox()
        for key, _, title in PROJECT_METRICS:
            self.state_filter.addItem(title, key)
        for key, title in (('active', '有活动任务'), ('stopping', '停止中'), ('unchecked', '含未校验'),
                           ('failed', '失败'), ('stopped', '已停止'), ('idle', '空闲'), ('pending', '待接入')):
            self.state_filter.addItem(title, key)
        self.filter_controls.addWidget(self.state_filter)
        if refreshed:
            self.compact_button = button('紧凑', lambda: self.set_mode(0, compact=True))
            self.compact_button.setIcon(semantic_icon('compact'))
            self.compact_button.setCheckable(True)
            self.compact_button.setProperty('viewMode', True)
            self.compact_button.setToolTip('紧凑卡片视图')
            self.filter_controls.addWidget(self.cards_button)
            self.filter_controls.addWidget(self.compact_button)
            self.filter_controls.addWidget(self.list_button)
        layout.addWidget(self.filter_bar)
        self.model = ProjectTableModel(self, refreshed=refreshed)
        self.proxy = ProjectFilter(self, prioritize=refreshed)
        self.proxy.setSourceModel(self.model)
        self.views = QStackedWidget()
        self.cards = CardList(refreshed=refreshed)
        self.cards.setModel(self.proxy)
        self.cards.clicked.connect(self._selected)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        resizable_columns(self.table, 'workspace/projects',
                          ('project', 'test', 'state', 'elapsed', 'progress', 'attention', 'success', 'failure'),
                          content=(1, 2, 3, 5, 6, 7) if refreshed else (5, 6, 7),
                          stretch=(0, 4) if refreshed else (0, 1, 2, 3, 4))
        self.table.verticalHeader().hide()
        self.table.clicked.connect(self._selected)
        if refreshed:
            self.cards.activated.connect(self._activate_from_keyboard)
            self.table.activated.connect(self._activate_from_keyboard)
            self.table.setAlternatingRowColors(True)
            set_row_height(self.table, 38)
        self.views.addWidget(self.cards)
        self.views.addWidget(self.table)
        layout.addWidget(self.views, 1)
        self.system_health = SystemHealthPanel(self, compact_summary=refreshed)
        layout.addWidget(self.system_health)
        self.system_health.hide()
        self.search.textChanged.connect(self._filter)
        self.state_filter.currentIndexChanged.connect(self._filter)
        self.set_mode(0)
        if refreshed:
            self._update_project_summary()

    def _selected(self, index):
        self.project_requested.emit(index.data(Qt.ItemDataRole.UserRole).project_id)

    def _activate_from_keyboard(self, index):
        if not QApplication.mouseButtons():
            self._selected(index)

    def _update_project_summary(self):
        projects = self.model.projects
        running, attention, queued = (sum(matches_project_filter(p, key) for p in projects)
                                      for key in ('running', 'attention', 'queued'))
        parts = [f'共 {len(projects)} 个项目', f'运行中 {running}', f'需关注 {attention}']
        if queued:
            parts.append(f'等待中 {queued}')
        caption = ' · '.join(parts)
        if caption == self.summary.accessibleName():
            return
        self.summary.setAccessibleName(caption)
        for index, key in enumerate(('all', 'running', 'attention', 'queued')[:len(parts)]):
            style = f'color:{DANGER}; font-weight:600' if index == 2 and attention else 'text-decoration:none'
            parts[index] = f'<a href="{key}" style="{style}">{parts[index]}</a>'
        self.summary.setText(' &nbsp;·&nbsp; '.join(parts))
        self._fit_filter_bar()

    def _fit_filter_bar(self):
        width = self.filter_heading.sizeHint().width() + self.filter_controls.sizeHint().width()
        stacked = self.contentsRect().width() < width + self.filter_layout.spacing()
        direction = QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight
        if direction != self.filter_layout.direction():
            self.filter_layout.setDirection(direction)
            self.filter_layout.activate()
            self.filter_bar.updateGeometry()
            self.layout().activate()

    def refresh_typography(self):
        self.cards.reflow()
        if self.refreshed:
            self._fit_filter_bar()

    def _filter_link(self, key):
        self.search.clear()
        self.state_filter.setCurrentIndex(self.state_filter.findData('' if key == 'all' else key))

    def _update_matches(self):
        if self.refreshed:
            active = bool(self.search.text() or self.state_filter.currentData())
            self.matches.setVisible(active)
            if active:
                self.matches.setText(f'匹配 {self.proxy.rowCount()} ×')

    def _filter(self):
        self.proxy.set_filter(self.search.text(), self.state_filter.currentData())
        self._update_matches()
        self._fit_filter_bar()
        self.cards.reflow()

    def show_active_projects(self):
        self.search.clear()
        self.state_filter.setCurrentIndex(self.state_filter.findData('active'))

    def clear_project_filter(self):
        self.search.clear()
        self.state_filter.setCurrentIndex(self.state_filter.findData(''))

    def set_mode(self, mode, *, compact=False):
        assert_gui_thread()
        self.views.setCurrentIndex(mode)
        self.cards.compact = compact
        if self.refreshed:
            self.compact_button.setChecked(compact)
        self.cards_button.setChecked(mode == 0 and not compact)
        self.list_button.setChecked(mode == 1)
        self.cards.reflow()

    def set_projects(self, projects):
        assert_gui_thread()
        self.model.replace(projects)
        self._update_matches()
        if self.refreshed:
            self._update_project_summary()
            self.attention.update_projects(self.model.projects)
        else:
            for (key, _, _), frame in zip(PROJECT_METRICS, self.metric_cards):
                frame.set_value(sum(matches_project_filter(p, key) for p in self.model.projects))
        self.cards.reflow()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.refreshed:
            self._fit_filter_bar()
            return
        # Keep the original preview cards readable as the sidebar or DPI changes.
        card_width = max(frame.sizeHint().width() for frame in self.metric_cards)
        gap = self.metrics.horizontalSpacing()
        columns = next(n for n in (6, 3, 2, 1)
                       if n == 1 or n * card_width + (n - 1) * gap <= self.contentsRect().width())
        if columns == self._metric_columns:
            return
        self._metric_columns = columns
        for index, frame in enumerate(self.metric_cards):
            self.metrics.addWidget(frame, index // columns, index % columns)
        for index in range(len(self.metric_cards)):
            self.metrics.setColumnStretch(index, int(index < columns))
