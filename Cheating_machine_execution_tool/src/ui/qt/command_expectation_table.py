"""Edit text expectations for the selected DUTs and command conditions."""
import csv
from io import StringIO

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QApplication, QHeaderView, QMenu, QTableWidget, QTableWidgetItem

from src.models.command_checks import valid_dut_expectation
from src.ui.qt.typography import scaled


class DutExpectationTable(QTableWidget):
    paste_feedback = Signal(str)

    def __init__(self):
        super().__init__()
        self.setAccessibleName('逐 DUT 期望值')
        self.setMinimumHeight(scaled(120))
        self.setMaximumHeight(scaled(240))
        self.verticalHeader().hide()
        self.horizontalHeader().setMinimumSectionSize(scaled(95))
        self.horizontalHeader().setStretchLastSection(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._paste_menu)
        self.itemChanged.connect(self._remember_cell)
        self._rows = []
        self._columns = []
        self._values = {}

    def add_condition(self, condition, values):
        self._values[condition] = dict(values)

    def remove_condition(self, condition):
        del self._values[condition]

    def set_grid(self, rows, columns):
        current_row = self.currentRow()
        current_column = self.currentColumn()
        selected = self._rows[current_row][0] if current_row >= 0 else None
        condition = self._columns[current_column - 1] if current_column > 0 else None
        self._rows = list(rows)
        self._columns = [key for key, _ in columns]
        with QSignalBlocker(self):
            self.clearContents()
            self.setRowCount(len(self._rows))
            self.setColumnCount(1 + len(columns))
            self.setHorizontalHeaderLabels(['DUT', *(title for _, title in columns)])
            self.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            for row, (dut_id, _, label) in enumerate(self._rows):
                item = QTableWidgetItem(label)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.setItem(row, 0, item)
                for column, key in enumerate(self._columns, 1):
                    self.setItem(row, column, QTableWidgetItem(self._values[key].get(dut_id, '')))
                if dut_id == selected and condition in self._columns:
                    self.setCurrentCell(row, self._columns.index(condition) + 1)

    def expectations(self):
        expected = {}
        for row, (dut_id, _, label) in enumerate(self._rows):
            values = [self._values[condition].get(dut_id, '') for condition in self._columns]
            for column, value in enumerate(values, 1):
                if not valid_dut_expectation(value):
                    self.setCurrentCell(row, column)
                    self.setFocus()
                    raise ValueError(f'请核对 {label} 的条件 {column} 期望值（必填，最多 4096 字）')
            expected[dut_id] = values
        return expected

    def paste_expectations(self, text, column):
        if not 1 <= column <= len(self._columns):
            raise ValueError('请先选中要粘贴的期望值列')
        rows = {}
        for index, (_, name, _) in enumerate(self._rows):
            rows.setdefault(name, []).append(index)
        pasted = {}
        try:
            for number, values in enumerate(csv.reader(StringIO(text, newline=''), delimiter='\t', strict=True), 1):
                if len(values) != 2:
                    raise ValueError(f'第 {number} 行须为 DUT 编号和期望值两列')
                name, value = values
                name = name.strip()
                matches = rows.get(name, ())
                if len(matches) != 1:
                    raise ValueError(f'第 {number} 行的 DUT「{name}」未选中或编号不唯一')
                index = matches[0]
                if index in pasted:
                    raise ValueError(f'第 {number} 行的 DUT「{name}」重复')
                if not valid_dut_expectation(value):
                    raise ValueError(f'第 {number} 行的期望值必填，最多 4096 字')
                pasted[index] = value
        except csv.Error as error:
            raise ValueError('无法读取剪贴板，请复制 DUT 编号和期望值两列') from error
        if not pasted:
            raise ValueError('请先复制 DUT 编号和期望值两列')
        for row, value in pasted.items():
            self.item(row, column).setText(value)

    def keyPressEvent(self, event):
        text = QApplication.clipboard().text() if event.matches(QKeySequence.StandardKey.Paste) else ''
        if '\t' in text or '\n' in text or '\r' in text:
            self._paste_from_clipboard(self.currentColumn())
            event.accept()
            return
        super().keyPressEvent(event)

    def _remember_cell(self, item):
        if item.column() > 0:
            self._values[self._columns[item.column() - 1]][self._rows[item.row()][0]] = item.text()

    def _paste_from_clipboard(self, column):
        try:
            self.paste_expectations(QApplication.clipboard().text(), column)
        except ValueError as error:
            self.paste_feedback.emit(str(error))
        else:
            self.paste_feedback.emit('')

    def _paste_menu(self, point):
        index = self.indexAt(point)
        if index.column() < 1:
            return
        menu = QMenu(self)
        menu.addAction('粘贴 DUT 编号和期望值', lambda: self._paste_from_clipboard(index.column()))
        menu.exec(self.viewport().mapToGlobal(point))
