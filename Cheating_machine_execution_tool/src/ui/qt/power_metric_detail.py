"""Read-only details for an opened run overview metric."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QPlainTextEdit,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from src.services.power_run_overview import matching_power_overview, power_attention_records
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.theme import label


POWER_METRIC_LABELS = {'success': '成功', 'failure': '失败', 'attention': '当前异常'}


class PowerMetricDetailDialog(QDialog):
    def __init__(self, project, metric, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        title = POWER_METRIC_LABELS[metric]
        self.setWindowTitle(f'{title}详情 · {project.name}')
        available = self.screen().availableGeometry()
        width, height = (960, 560) if metric == 'attention' else (720, 400)
        self.resize(min(width, int(available.width() * .90)), min(height, int(available.height() * .85)))
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'inspect'))
        overview = matching_power_overview(project)
        counts = {'success': project.success_text, 'failure': project.failure_text, 'attention': project.attention_text}
        scope = [project.run_id, f'{title} {counts[metric]}']
        if overview and project.run_id not in (overview['job_id'], overview.get('run_id')):
            scope.append(f"原批次 {overview['job_id']}")
        summary = label(' · '.join(filter(None, scope)), 'muted')
        summary.setTextFormat(Qt.TextFormat.PlainText)
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        summary.setWordWrap(True)
        layout.addWidget(summary)

        rows = overview.get('rows', ())
        self.attention_records = None
        if metric == 'attention':
            columns = ('样机名称 / 对象', '样机编号', '时间', '异常事件', '原因')
            self.attention_records = (project.attention_records if project.attention_records is not None
                                      else power_attention_records(project))
            entries = [(row.label, self._channel(row.channel) if row.channel is not None else None,
                        row.time, row.event, row.reason) for row in self.attention_records]
            empty = '原批次回执已确认异常通道恢复' if project.attention_recovered else '当前暂无已记录的异常'
        elif metric == 'failure':
            columns = ('样机名称', '样机编号', '失败轮数', '最近失败轮次', '原因')
            entries = [(row['label'], self._channel(row['channel']), row['failure'], row.get('last_failure'),
                        row.get('failure_reason') or '暂无具体原因') for row in rows if row.get('failure')]
            empty = '本任务暂无可核对的失败通道记录'
        else:
            columns = ('样机名称', '样机编号', '成功轮数', '已完成轮数', '最近上报阶段')
            entries = [(row['label'], self._channel(row['channel']), row['success'], row.get('completed'),
                        row.get('stage')) for row in rows if row.get('success')]
            empty = '本任务暂无可核对的成功通道记录'

        self.has_records = bool(entries)
        self.table = QTableWidget(len(entries), len(columns), self)
        self.table.setAccessibleName(f'{title}详情')
        self.table.setHorizontalHeaderLabels(columns)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        widths = (120, 62, 166, 180) if metric == 'attention' else (120, 62, 100, 110)
        resizable_columns(self.table, 'power/metric-detail', ('dut', 'channel', 'value', 'context', 'detail'),
                          variant=metric, widths=widths, stretch=(4,))
        for index, entry in enumerate(entries):
            for column, value in enumerate(entry):
                item = QTableWidgetItem('—' if value is None or value == '' else str(value))
                self.table.setItem(index, column, item)
        layout.addWidget(self.table, 1)
        self.table.setVisible(self.has_records)
        if self.has_records:
            self.record_text = QPlainTextEdit(readOnly=True)
            self.record_text.setAccessibleName('异常事件详情' if metric == 'attention' else columns[-1])
            if metric == 'attention':
                self.record_text.setMinimumHeight(100)
                layout.addWidget(self.record_text, 2)
            else:
                self.record_text.setMaximumHeight(94)
                layout.addWidget(self.record_text)
            self.table.currentCellChanged.connect(self._show_selected_record)
            self.table.setCurrentCell(0, 0)
        else:
            layout.addWidget(label(empty, 'muted'), 1)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.button(QDialogButtonBox.StandardButton.Close).setText('关闭')
        close.rejected.connect(self.close)
        layout.addWidget(close)

    @staticmethod
    def _channel(number):
        return f'DUT{number:02d}'

    def _show_selected_record(self, row, *_):
        if self.attention_records is not None and 0 <= row < len(self.attention_records):
            record = self.attention_records[row]
            lines = [f'异常事件：{record.event}', f'原因：{record.reason}']
            if record.time:
                lines.insert(0, f'时间：{record.time}')
            if record.stage:
                lines.append(f'执行阶段：{record.stage}')
            if record.cycle:
                lines.append(f'轮次：{record.cycle}')
            if record.related_events:
                lines.extend(('', '相关执行事件（原记录）', *record.related_events))
            self.record_text.setPlainText('\n'.join(lines))
            return
        item = self.table.item(row, self.table.columnCount() - 1)
        self.record_text.setPlainText(item.text() if item else '')
