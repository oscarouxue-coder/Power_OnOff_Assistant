"""Browse and manage a single project's existing diagnostic reports."""
from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.ai_reply_text import ReportAnalysisText
from src.ui.qt.typography import set_terminal_font
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.layout_preferences import SplitterLayout
from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QInputDialog, QListWidget,
    QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QSplitter, QTabWidget, QVBoxLayout, QWidget)

from src.ui.qt.theme import BusyButtonAppearance, button, label
from src.models.ai_session_scope import dut_label


class AiReportDialog(QDialog):
    action_requested = Signal(str, object)
    case_requested = Signal(str)

    def __init__(self, project, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.project_id = project.project_id
        self.project_name = project.name
        self.setWindowTitle('诊断报告 · ' + self.project_name)
        available = self.screen().availableGeometry()
        self.resize(min(1000, int(available.width() * .94)), min(660, int(available.height() * .90)))
        self.rows = {}
        self.version = ()
        self.next_poll = 0
        self.poll_pending = None
        self.detail = None
        self.handoff_confirmation = None
        self.busy = False
        self._busy_appearance = BusyButtonAppearance(self)

        layout = QVBoxLayout(self)
        bar = ModuleHeader(self, 'diagnostic')
        header = bar.actions
        self.handoff_button = button('继续排查…', self._handoff)
        header.addWidget(self.handoff_button)
        self.refresh_button = button('刷新报告', lambda: self._submit('ai_report_open', self.current_report()))
        header.addWidget(self.refresh_button)
        self.manage_button = button('管理报告')
        menu = QMenu(self.manage_button)
        menu.addAction('全选报告', lambda: self.reports.selectAll())
        menu.addAction('取消选择', lambda: self.reports.clearSelection())
        self.rename_action = menu.addAction('重命名报告…', self._rename)
        self.method_action = menu.addAction('查看或管理排查方法…', self._method)
        self.case_action = menu.addAction('从当前报告新建案例…', self._case_from_report)
        self.delete_action = menu.addAction('删除选中…', lambda: self._delete(self._selected()))
        self.clear_action = menu.addAction('清空全部…', lambda: self._delete(tuple(self.rows)))
        self.manage_button.setMenu(menu)
        header.addWidget(self.manage_button)
        layout.addWidget(bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.reports = QListWidget()
        self.reports.setAccessibleName('项目诊断报告')
        self.reports.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.reports.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.reports.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.reports.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.reports.customContextMenuRequested.connect(
            lambda point: menu.popup(self.reports.viewport().mapToGlobal(point)))
        self.reports.currentItemChanged.connect(self._select)
        self.reports.itemSelectionChanged.connect(self._sync)
        sidebar = QWidget()
        column = QVBoxLayout(sidebar)
        column.setContentsMargins(0, 0, 0, 0)
        self.recovered = button('', self._toggle_recovered)
        self.recovered.setCheckable(True)
        self.recovered.hide()
        column.addWidget(self.recovered)
        column.addWidget(self.reports)
        splitter.addWidget(sidebar)
        tabs = QTabWidget()
        self.analysis = ReportAnalysisText()
        self.evidence = QPlainTextEdit()
        set_terminal_font(self.evidence, 9)
        for name, editor in (('诊断分析', self.analysis), ('本地证据', self.evidence)):
            editor.setAccessibleName(name)
            editor.setReadOnly(True)
            tabs.addTab(editor, name)
        self.tabs = tabs
        splitter.addWidget(tabs)
        splitter.setSizes((280, 720))
        SplitterLayout(splitter, 'ai/reports')
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)
        self.metadata = label('', 'muted')
        self.metadata.setTextFormat(Qt.TextFormat.PlainText)
        self.metadata.setWordWrap(True)
        self.feedback = FeedbackText('', 'muted')
        layout.addWidget(self.metadata)
        layout.addWidget(self.feedback)
        self._sync()

    def has_modal(self):
        return self.handoff_confirmation is not None or QApplication.activeModalWidget() is not None

    def ready_to_poll(self, now):
        return (self.version and now >= self.next_poll and not self.poll_pending and not self.busy
                and self.isVisible() and not self.isMinimized() and not self.has_modal())

    def current_report(self):
        item = self.reports.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else ''

    def _selected(self):
        return tuple(item.data(Qt.ItemDataRole.UserRole) for item in self.reports.selectedItems())

    def _sync(self):
        selected = self._selected()
        self.refresh_button.setEnabled(not self.busy)
        self.handoff_button.setEnabled(not self.busy and self.detail is not None and self.handoff_confirmation is None)
        self.reports.setEnabled(not self.busy)
        self.recovered.setEnabled(not self.busy)
        self.manage_button.setEnabled(bool(self.rows) and not self.busy)
        self.rename_action.setEnabled(len(selected) == 1 and not self.busy)
        self.method_action.setEnabled(bool(self.detail and self.detail.incident and not self.busy))
        self.case_action.setEnabled(self.detail is not None and not self.busy)
        self.delete_action.setEnabled(bool(selected) and not self.busy)
        self.clear_action.setEnabled(bool(self.rows) and not self.busy)

    def set_busy(self, busy, *, transient=False):
        self._busy_appearance.update(busy, self.refresh_button, self.handoff_button, self.manage_button,
                                     transient=transient)
        self.busy = busy
        self._sync()

    def _submit(self, operation, *args):
        if not self.busy:
            self.action_requested.emit(operation, args)

    def _select(self, item, _previous):
        if item is not None:
            self._submit('ai_report_select', item.data(Qt.ItemDataRole.UserRole))

    def _rename(self):
        selected = self._selected()
        if self.busy or len(selected) != 1:
            return
        row = self.rows[selected[0]]
        name, accepted = QInputDialog.getText(self, '重命名报告', '报告名称', text=row.title)
        if accepted:
            self._submit('ai_report_rename', row.identifier, name)

    def _case_from_report(self):
        if self.detail is not None and not self.busy:
            self.case_requested.emit(self.detail.identifier)

    def _method(self):
        if self.detail and self.detail.incident:
            self._submit('ai_report_handoff', self.detail.identifier, self.detail.revision, '查看排查方法')

    def _handoff(self):
        detail = self.detail
        if detail is not None and self.handoff_confirmation is None:
            self._submit('ai_report_handoff', detail.identifier, detail.revision)

    def confirm_handoff(self, preview):
        prompt = QDialog(self)
        prompt.setProperty('layoutRole', 'ai/handoff')
        prompt.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        prompt.setWindowTitle('关联旧报告材料')
        layout = QVBoxLayout(prompt)
        message = FeedbackText(multiline=True)
        message.show_required(f'项目「{self.project_name}」的旧报告 {preview.report_id} 缺少完整目标快照。'
                        f'请选择 DUT{preview.channel:02d} 的当前目标，确认将报告作为历史材料关联。')
        layout.addWidget(message)
        target = QComboBox()
        target.setAccessibleName('同通道关联目标')
        target.addItems(('请选择同通道目标', preview.target))
        layout.addWidget(target)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
        confirm.setText('确认关联')
        confirm.setEnabled(False)
        confirm.setAutoDefault(False)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setText('取消')
        cancel.setDefault(True)
        target.currentIndexChanged.connect(lambda index: confirm.setEnabled(index == 1))
        buttons.accepted.connect(prompt.accept)
        buttons.rejected.connect(prompt.reject)
        layout.addWidget(buttons)
        self.handoff_confirmation = prompt
        self._sync()

        def finished(result):
            self.handoff_confirmation = None
            self._sync()
            self._submit('ai_report_handoff_finish', preview.token, result == QDialog.DialogCode.Accepted)

        prompt.finished.connect(finished)
        prompt.open()

    def _delete(self, identifiers):
        if self.busy or not identifiers:
            return
        current = self.current_report()
        preview = '\n'.join(f'{row.title} | {row.created} | {dut_label(row.channel)} | {row.provider} / {row.model} | {row.identifier}'
                            for row in (self.rows[identifier] for identifier in identifiers[:12]))
        if len(identifiers) > 12:
            preview += f'\n另有 {len(identifiers) - 12} 份报告'
        hidden = 0 if self.recovered.isChecked() else sum(self.rows[key].recovered_only for key in identifiers)
        note = f'其中包括已收起的 {hidden} 份留证记录。' if hidden else ''
        prompt = QMessageBox(QMessageBox.Icon.Warning, '永久删除诊断报告',
            f'从「{self.project_name}」永久删除以下 {len(identifiers)} 份报告？{note}\n\n{preview}\n\n'
            '会话、材料、案例、原始日志和模型配置将保留。任一报告仍有任务或监控可能补充证据时，整批取消。',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        prompt.setDefaultButton(QMessageBox.StandardButton.No)
        prompt.setEscapeButton(QMessageBox.StandardButton.No)
        if prompt.exec() == QMessageBox.StandardButton.Yes:
            self._submit('ai_report_delete', current, identifiers)
        else:
            self.feedback.setText('已取消删除', state='stopped')
        prompt.deleteLater()

    def _toggle_recovered(self):
        current = self.current_report()
        self._render_rows(current)
        if not self.current_report():
            self.show_detail(None)
            if self.reports.count():
                self.reports.setCurrentRow(0)
        self._sync()

    def _render_rows(self, current):
        selected = set(self._selected())
        offset = self.reports.verticalScrollBar().value()
        count = sum(row.recovered_only for row in self.rows.values())
        self.recovered.setVisible(bool(count))
        expanded = self.recovered.isChecked()
        self.recovered.setText(('▾' if expanded else '▸') + f' 已恢复 · 仅留证（{count}）')
        with QSignalBlocker(self.reports):
            self.reports.clear()
            for row in self.rows.values():
                if row.recovered_only and not expanded:
                    continue
                created = row.created.replace('T', ' ', 1)
                cycle = f' · 第 {row.cycle} 轮' if row.cycle else ''
                text = f'{row.title}{cycle}\n{dut_label(row.channel)} · {row.display_status} · {created}'
                item = QListWidgetItem(text)
                note = '\n监控仍可能补充证据，暂不能删除。' if row.busy and not row.stage else ''
                item.setToolTip(text + note)
                item.setData(Qt.ItemDataRole.UserRole, row.identifier)
                self.reports.addItem(item)
                item.setSelected(row.identifier in selected)
                if current == row.identifier:
                    self.reports.setCurrentItem(item, QItemSelectionModel.SelectionFlag.NoUpdate)
            # A background refresh must not undo an explicit deselection.
            if self.reports.currentItem() and not self._selected() and (not self.detail or self.detail.identifier != current):
                self.reports.currentItem().setSelected(True)
            self.reports.verticalScrollBar().setValue(offset)

    def show_view(self, view):
        self.version = view.version
        self.rows = {row.identifier: row for row in view.rows}
        current = view.detail.identifier if view.detail else ''
        if current and self.rows[current].recovered_only:
            self.recovered.setChecked(True)  # Don't hide an incident while it is being read.
        self._render_rows(current)
        self.show_detail(view.detail)
        if view.deleted is not None:
            self.feedback.setText(f'已删除 {view.deleted} 份报告', state='completed')
        self._sync()

    def show_detail(self, detail):
        if detail != self.detail:
            same_report = bool(detail and self.detail and detail.identifier == self.detail.identifier)
            for field, editor, render in (('analysis', self.analysis, self.analysis.set_analysis),
                                          ('evidence', self.evidence, self.evidence.setPlainText)):
                value = getattr(detail, field, '')
                if same_report and value == getattr(self.detail, field) and (
                        field != 'analysis' or detail.reading == self.detail.reading):
                    continue
                old = editor.textCursor()
                anchor, position = (old.anchor(), old.position()) if same_report else (0, 0)
                scroll = editor.verticalScrollBar()
                offset = scroll.value() if same_report else 0
                if field == 'analysis':
                    render(value, detail.reading if detail else None)
                else:
                    render(value)
                cursor = QTextCursor(editor.document())
                end = editor.document().characterCount() - 1
                cursor.setPosition(min(anchor, end))
                cursor.setPosition(min(position, end), QTextCursor.MoveMode.KeepAnchor)
                editor.setTextCursor(cursor)
                scroll.setValue(offset)
        self.detail = detail
        row = self.rows.get(detail.identifier) if detail else None
        parts = (row.title, row.provider, row.model, row.identifier) if row else ()
        empty = '已恢复的留证记录已收起' if self.rows and not self.reports.count() else '暂无诊断报告'
        self.metadata.setText('  ·  '.join(part for part in parts if part) or empty)
        self._sync()
