"""Manage global and original project sessions from the assistant's directory."""
from datetime import datetime

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QInputDialog,
                               QMenu, QMessageBox, QTableWidget, QTableWidgetItem, QVBoxLayout)

from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.theme import BusyButtonAppearance, button, label


def display_session_time(value):
    value = str(value)
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).strftime('%Y-%m-%d %H:%M:%S')
    except ValueError:
        return value


class AiSessionManagerDialog(QDialog):
    action_requested = Signal(str, object)

    def __init__(self, project_name, parent, *, workspace_history=False, global_directory=False):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.project_name = project_name
        self.workspace_history = workspace_history
        self.global_directory = global_directory
        self.sources = {}
        self.setWindowTitle('管理 AI 会话' if global_directory else '管理 AI 会话 · ' + project_name)
        available = self.screen().availableGeometry()
        self.resize(min(960, int(available.width() * .94)), min(550, int(available.height() * .90)))
        self.busy = False
        self._busy_appearance = BusyButtonAppearance(self)
        self.rows = {}
        self.loaded = False
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'chat'))

        self.table = QTableWidget(0, 6 if global_directory else 5)
        self.table.setAccessibleName('AI 会话列表')
        self.table.setHorizontalHeaderLabels(('创建时间', '标题', '引擎', '模型', '当前状态') +
                                             (('记录来源',) if global_directory else ()))
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(45)
        columns = ('created', 'title', 'engine', 'model', 'status') + (('source',) if global_directory else ())
        resizable_columns(self.table, 'ai/global-sessions' if global_directory else 'ai/sessions', columns,
                          widths=(147, 0, 125, 125, 140) + ((135,) if global_directory else ()), stretch=(1,))
        self.table.itemSelectionChanged.connect(self._sync)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.menu = QMenu(self)
        self.menu.addAction('重命名会话…', self._rename)
        layout.addWidget(self.table, 1)
        self.counts = label('', 'muted')
        layout.addWidget(self.counts)
        self.feedback = FeedbackText(role='muted')
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)

        tools = QHBoxLayout()
        self.select_button = button('全选', self.table.selectAll)
        self.none_button = button('取消选择', self.table.clearSelection)
        self.refresh_button = button('刷新', lambda: self._submit('ai_chat_manage'))
        self.delete_button = button('删除选中', lambda: self._delete(self._selected()), 'danger')
        self.clear_button = button('清空当前来源' if global_directory else
                                   ('清空工作台会话' if workspace_history else '清空全部'), self._clear)
        for control in (self.select_button, self.none_button, self.refresh_button, self.delete_button, self.clear_button):
            tools.addWidget(control)
        tools.addStretch(1)
        self.close_button = button('关闭', self.close)
        tools.addWidget(self.close_button)
        layout.addLayout(tools)
        self._sync()

    def _selected(self):
        return tuple(self.table.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
                     for index in self.table.selectionModel().selectedRows())

    def _sync(self):
        selection = self._selected()
        self.counts.setText(f'共 {len(self.rows)} 个会话，已选 {len(selection)} 个')
        self.table.setEnabled(not self.busy)
        self.refresh_button.setEnabled(not self.busy)
        self.select_button.setEnabled(not self.busy and bool(self.rows))
        self.none_button.setEnabled(not self.busy and bool(selection))
        self.delete_button.setEnabled(not self.busy and bool(selection))
        self.clear_button.setEnabled(not self.busy and bool(self.rows))

    def set_busy(self, busy, *, transient=False):
        self._busy_appearance.update(busy, self.select_button, self.none_button, self.refresh_button,
                                     self.delete_button, self.clear_button, transient=transient and self.loaded)
        self.busy = busy
        self._sync()

    def show_view(self, view, sources=None):
        if sources is not None:
            self.sources = sources
        previous = tuple(self.rows.values())
        if not self.loaded or previous != view.sessions:
            selection = set(self._selected())
            if not self.loaded and view.selected:
                selection.add(view.selected)
            self.loaded = True
            self.rows = {row.identifier: row for row in view.sessions}
            scrollbar = self.table.verticalScrollBar()
            offset = scrollbar.value()
            with QSignalBlocker(self.table):
                self.table.clearContents()
                self.table.clearSelection()
                self.table.setRowCount(len(self.rows))
                for number, row in enumerate(view.sessions):
                    status = ' · '.join(part for part in row.task_and_status() if part)
                    engine = 'ZCode CLI' if row.engine == 'zcode' else '原生 Agent'
                    values = (display_session_time(row.created), row.title, engine, row.model, status)
                    if self.global_directory:
                        values += (self.sources[row.identifier][2],)
                    for column, value in enumerate(values):
                        text = str(value or '')
                        item = QTableWidgetItem(text)
                        item.setToolTip(text)
                        item.setData(Qt.ItemDataRole.UserRole, row.identifier)
                        self.table.setItem(number, column, item)
                    if row.identifier in selection:
                        index = self.table.model().index(number, 0)
                        self.table.selectionModel().select(index, QItemSelectionModel.SelectionFlag.Select |
                                                            QItemSelectionModel.SelectionFlag.Rows)
                scrollbar.setValue(offset)
        if view.deleted is not None:
            self.feedback.setText(f'已删除 {view.deleted} 个会话，剩余 {len(self.rows)} 条可见会话')
        self._sync()

    def _submit(self, operation, *args):
        if not self.busy:
            self.feedback.clear()
            self.action_requested.emit(operation, args)

    def _menu(self, point):
        item = self.table.itemAt(point)
        if not self.busy and item is not None and self._selected() == (item.data(Qt.ItemDataRole.UserRole),):
            self.menu.popup(self.table.viewport().mapToGlobal(point))

    def _rename(self):
        if self.busy or len(self._selected()) != 1:
            return
        identifier, = self._selected()
        row = self.rows[identifier]
        source = self.sources.get(identifier)
        title, accepted = QInputDialog.getText(self, '重命名会话', '会话名称', text=row.title)
        if accepted and title.strip():
            if self.global_directory:
                project, raw, _ = source
                self._submit('workspace_manage_rename', project, raw, title)
            else:
                self._submit('ai_chat_manage_rename', identifier, title)

    def _clear(self):
        if not self.global_directory:
            return self._delete(tuple(self.rows))
        chosen = self._selected() or tuple(self.rows)
        groups = {(self.sources[key][0], self.sources[key][2]) for key in chosen}
        if len(groups) != 1:
            self.feedback.show_required('请先选中同一来源的会话。')
            return
        self._delete(tuple(key for key, (project, _, label) in self.sources.items() if (project, label) in groups))

    def _delete(self, identifiers):
        if self.busy or not identifiers:
            return
        project, label = '', self.project_name
        mixed = False
        if self.global_directory:
            groups = {(self.sources[key][0], self.sources[key][2]) for key in identifiers}
            if len(groups) != 1:
                mixed = True
                label = '所选来源'
            else:
                project, label = next(iter(groups))
        if (self.workspace_history or self.global_directory) and not project and not mixed:
            self._submit('workspace_chat_delete', tuple(identifiers))
            return
        selected = tuple((self.sources[key][0], self.sources[key][1], self.rows[key].title)
                         for key in identifiers) if self.global_directory else ()
        lines = tuple(f'{display_session_time(row.created)} | {row.title} | {row.target} | {row.model}' +
                      (' | ' + self.sources[row.identifier][2] if mixed else '')
                      for row in (self.rows[key] for key in identifiers))
        preview = '\n'.join(lines[:12])
        if len(identifiers) > 12:
            preview += f'\n另有 {len(identifiers) - 12} 个会话'
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        prompt = QMessageBox(QMessageBox.Icon.Warning, '永久删除 AI 会话',
            f'从「{label}」永久删除以下 {len(identifiers)} 个会话？\n\n{preview}\n\n'
            '会话的消息、模型上下文、留存证据和所属批量子会话将删除。原始文件、诊断报告和已确认案例保留。'
            + ('\n若全局会话的关联项目目录不可用，只删除工作台记录，保留各项目聊天。'
               '\n每条记录分别核对，运行中、待确认或待核实的操作会保留对应会话。' if mixed else
               '\n任一会话仍在排查、排队或清理时，整批保留。'),
            yes | no, self)
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        if len(lines) > 12:
            prompt.setDetailedText('\n'.join(lines))
        prompt.setDefaultButton(no)
        prompt.setEscapeButton(no)
        answer = prompt.exec()
        prompt.deleteLater()
        if answer == yes:
            if mixed:
                self._submit('workspace_chat_delete_selected', selected)
            elif self.global_directory:
                self._submit('workspace_manage_legacy_delete', project, tuple(raw for _, raw, _ in selected))
            else:
                self._submit('ai_chat_delete_many', identifiers)
        else:
            self.feedback.setText('已取消删除')
