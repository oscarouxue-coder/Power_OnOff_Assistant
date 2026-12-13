"""Details and local review of an opened run overview metric."""

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QMenu, QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QLineEdit, QPlainTextEdit,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from src.ui.qt.blocker_review import FeedbackText
from src.services.power_run_overview import matching_power_overview, power_attention_records
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.theme import button, label


POWER_METRIC_LABELS = {'success': '累计成功', 'failure': '历史失败', 'attention': '当前异常'}


class PowerMetricDetailDialog(QDialog):
    review_requested = Signal(object, str)
    related_requested = Signal(str, object)
    reread_requested = Signal(str, str)

    def __init__(self, project, metric, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        title = POWER_METRIC_LABELS[metric]
        self.project_name = project.name
        self.batch = (project.project_id, project.run_id)
        self.unknown_task = project.state == 'unknown'
        self.request_id = None
        self.confirmation = None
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
        self.scope = scope
        summary = label(' · '.join(filter(None, scope)), 'muted')
        self.summary = summary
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
            entries = self._attention_entries()
            empty = self._empty_attention(project)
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
        self._populate(entries)
        layout.addWidget(self.table, 1)
        self.table.setVisible(self.has_records)
        if self.has_records or metric == 'attention':
            self.record_text = QPlainTextEdit(readOnly=True)
            self.record_text.setAccessibleName('异常事件详情' if metric == 'attention' else columns[-1])
            if metric == 'attention':
                self.record_text.setMinimumHeight(100)
                layout.addWidget(self.record_text, 2)
            else:
                self.record_text.setMaximumHeight(94)
                layout.addWidget(self.record_text)
            self.table.currentCellChanged.connect(self._show_selected_record)
            if self.has_records:
                self.table.setCurrentCell(0, 0)
            self.record_text.setVisible(self.has_records)
        self.empty = label(empty, 'muted')
        layout.addWidget(self.empty, 1)
        self.empty.setVisible(not self.has_records)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.shortcuts = {}
        if metric == 'attention':
            actions = QHBoxLayout()
            for key, title in (('logs', '查看相关日志…'), ('serial', '定位串口…'), ('ai', '准备 AI 分析…')):
                control = button(title, lambda checked=False, action=key: self._related(action))
                actions.addWidget(control)
                self.shortcuts[key] = control
            actions.addStretch()
            layout.addLayout(actions)
        self.related = button('异常操作')
        menu = QMenu(self.related)
        for key, title in (('copy', '复制异常摘要'), ('logs', '查看相关任务日志…'),
                           ('serial', '查看串口日志…'), ('ai', '交给 AI 分析…')):
            item = menu.addAction(title, lambda checked=False, action=key: self._related(action))
            if key == 'serial':
                self.serial_action = item
        self.related.setMenu(menu)
        close.addButton(self.related, QDialogButtonBox.ButtonRole.ActionRole)
        self.related.setVisible(False)
        self.review_button = close.addButton('标记为已核对…', QDialogButtonBox.ButtonRole.ActionRole)
        self.review_button.clicked.connect(self._confirm_review)
        self.reread_button = close.addButton('重新读取', QDialogButtonBox.ButtonRole.ActionRole)
        self.reread_button.clicked.connect(self._reread)
        self.receipt_status = FeedbackText('', 'muted')
        self.retry_delay = QTimer(self)
        self.retry_delay.setSingleShot(True)
        self.retry_delay.setInterval(1500)
        self.retry_delay.timeout.connect(self._show_read_error)
        self.waiting_for_receipt = False
        self.feedback = FeedbackText('', 'muted')
        self.feedback.hide()
        layout.addWidget(self.feedback)
        close.button(QDialogButtonBox.StandardButton.Close).setText('关闭')
        close.rejected.connect(self.close)
        footer = QHBoxLayout()
        footer.addWidget(self.receipt_status, 1)
        footer.addWidget(close)
        layout.addLayout(footer)
        self._update_review_controls()

    @staticmethod
    def _empty_attention(project):
        if project.reviewed_interruption:
            return '该任务已现场核对'
        return '原批次回执已确认异常通道恢复' if project.attention_recovered else '当前暂无已记录的异常'

    def _selected_record(self):
        row = self.table.currentRow()
        if self.attention_records and 0 <= row < len(self.attention_records):
            return self.attention_records[row]

    def _related(self, key):
        record = self._selected_record()
        if record:
            self.related_requested.emit(key, record)

    def _update_review_controls(self):
        record = self._selected_record()
        self.related.setVisible(bool(record))
        self.serial_action.setEnabled(bool(record and record.channel is not None))
        for key, control in self.shortcuts.items():
            control.setVisible(bool(record))
            control.setEnabled(key != 'serial' or self.serial_action.isEnabled())
        show = bool(record and record.channel is None and self.unknown_task)
        eligible = bool(show and record.review_target)
        self.review_button.setVisible(show)
        self.review_button.setEnabled(eligible and self.request_id is None)
        waiting = bool(show and not eligible and record.receipt_read_error)
        if waiting and not self.waiting_for_receipt:
            self.retry_delay.start()
        elif not waiting:
            self.retry_delay.stop()
        self.waiting_for_receipt = waiting
        if waiting and not self.retry_delay.isActive():
            self._show_read_error()
            return
        self.reread_button.hide()
        message = ''
        if waiting:
            message = '正在重新读取任务回执…'
        elif show and not eligible:
            message = '尚无可核对的进程中断回执'
        self.receipt_status.setText(message, state='running' if waiting else 'info')
        self.receipt_status.setVisible(bool(message))

    def _show_read_error(self):
        record = self._selected_record()
        if self.waiting_for_receipt and record and record.receipt_read_error:
            self.receipt_status.setText(record.receipt_read_error, state='error')
            self.receipt_status.show()
            self.reread_button.show()

    def _reread(self):
        if self.waiting_for_receipt:
            self.retry_delay.start()
            self._update_review_controls()
            self.reread_requested.emit(*self.batch)

    def _attention_entries(self):
        return [(row.label, self._channel(row.channel) if row.channel is not None else None,
                 row.time, row.event, row.reason) for row in self.attention_records]

    def _populate(self, entries):
        self.table.setRowCount(len(entries))
        for index, entry in enumerate(entries):
            for column, value in enumerate(entry):
                self.table.setItem(index, column, QTableWidgetItem('—' if value is None or value == '' else str(value)))

    def _confirm_review(self):
        record = self._selected_record()
        target = record.review_target if record else None
        if not target or self.confirmation or self.request_id is not None:
            return
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle('确认现场核对')
        layout = QVBoxLayout(dialog)
        info = label(f'{self.project_name} · {record.event}\n任务 {target.job_id}\n{record.time}\n{record.reason}')
        info.setTextFormat(Qt.TextFormat.PlainText)
        info.setWordWrap(True)
        layout.addWidget(info)
        note = QLineEdit()
        note.setMaxLength(500)
        note.setPlaceholderText('核对备注（选填）')
        note.setAccessibleName('核对备注')
        layout.addWidget(note)
        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        actions.button(QDialogButtonBox.StandardButton.Ok).setText('确认已核对')
        actions.button(QDialogButtonBox.StandardButton.Cancel).setText('取消')
        actions.accepted.connect(dialog.accept)
        actions.rejected.connect(dialog.reject)
        layout.addWidget(actions)
        dialog.accepted.connect(lambda: self.review_requested.emit(target, note.text()))
        dialog.finished.connect(self._confirmation_closed)
        self.confirmation = dialog
        dialog.open()

    def _confirmation_closed(self, _result):
        self.confirmation = None

    def review_status(self, request_id, message):
        self.request_id = request_id
        self._update_review_controls()
        self.feedback.setText(message, state='running' if request_id is not None else 'error')
        self.feedback.setVisible(bool(message))

    def refresh_review(self, project):
        if (self.batch != (project.project_id, project.run_id) or
                self.attention_records is None or project.attention_records is None):
            return
        self.unknown_task = project.state == 'unknown'
        if self.attention_records == project.attention_records:
            self._update_review_controls()
            return
        # Keep the original dialog open on its run when an acknowledgement arrives.
        previous_row = self.table.currentRow()
        previous_channel = (self.attention_records[previous_row].channel
                            if 0 <= previous_row < len(self.attention_records) else None)
        self.attention_records = project.attention_records
        self.has_records = bool(self.attention_records)
        self._populate(self._attention_entries())
        self.scope[1] = f'当前异常 {project.attention_text}'
        self.summary.setText(' · '.join(filter(None, self.scope)))
        self.table.setVisible(self.has_records)
        self.record_text.setVisible(self.has_records)
        self.empty.setText(self._empty_attention(project))
        self.empty.setVisible(not self.has_records)
        if self.has_records:
            index = next((i for i, row in enumerate(self.attention_records) if row.channel == previous_channel), 0)
            self.table.setCurrentCell(index, 0)
            self._show_selected_record(index)
        self._update_review_controls()

    @staticmethod
    def _channel(number):
        return f'DUT{number:02d}'

    def _show_selected_record(self, row, *_):
        if hasattr(self, 'retry_delay'):
            self._update_review_controls()
        if self.attention_records is not None and 0 <= row < len(self.attention_records):
            record = self.attention_records[row]
            subject = ' · '.join(dict.fromkeys(filter(None, (
                record.label, self._channel(record.channel) if record.channel is not None else ''))))
            lines = [f'异常事件：{record.event}', f'原因：{record.reason}']
            if record.time:
                lines.insert(0, f'时间：{record.time}')
            lines.insert(0, f'{subject} · 待核对')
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
