"""User-selected row ordering for Qt table and tree headers."""
from decimal import Decimal
import re

from PySide6.QtCore import QMetaObject, QObject, QSortFilterProxyModel, Qt, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QCheckBox, QSpinBox, QTableWidget, QTreeWidget, QTreeWidgetItem


SORT_VALUE_ROLE = Qt.ItemDataRole.UserRole + 50
ASC = Qt.SortOrder.AscendingOrder
DESC = Qt.SortOrder.DescendingOrder
_NUMBER = re.compile(r'([+-]?\d+(?:\.\d+)?)\s*(?:%|秒)?')
_DIGITS = re.compile(r'(\d+)')
_EMPTY = {'', '—', '–', '-', '未配置', '未记录', '无数据'}


def sort_key(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return (0, value)
    text = str(value).strip().casefold()
    if text in _EMPTY:
        return None
    number = _NUMBER.fullmatch(text)
    if number:
        return (0, Decimal(number[1]))
    # Integer components in COM names, dotted addresses, clocks and PON paths.
    return (1, tuple((1, int(part)) if part.isdecimal() else (0, part)
                     for part in _DIGITS.split(text)))


def less_than(left, right, order):
    # Qt reverses its comparison for descending order. Keep blanks last in both.
    if left is None or right is None:
        return (left is not None and right is None) if order == ASC else (left is None and right is not None)
    return left < right


class SortableTreeItem(QTreeWidgetItem):
    def __init__(self, ordinal, values):
        super().__init__(values)
        self.ordinal = ordinal

    def __lt__(self, other):
        header = self.treeWidget().header()
        column = header.sortIndicatorSection()
        if column < 0:
            return self.ordinal < other.ordinal
        left, right = sort_key(self.text(column)), sort_key(other.text(column))
        order = header.sortIndicatorOrder()
        if left == right:
            return self.ordinal < other.ordinal if order == ASC else self.ordinal > other.ordinal
        return less_than(left, right, order)


class TableSorting(QObject):
    def __init__(self, view, header, key, preferences):
        super().__init__(view)
        self.view = view
        self.header = header
        self.preferences = preferences
        self.key = key
        self.columns = ()
        self.column = -1
        self.order = ASC
        self.model = view.model()
        self.proxy = isinstance(self.model, QSortFilterProxyModel)
        self.tree = isinstance(view, QTreeWidget)
        self.pending = False
        if not self.proxy:
            self.model.dataChanged.connect(self._changed)
            self.model.rowsInserted.connect(self.schedule)
            self.model.rowsRemoved.connect(self.schedule)
            self.model.modelReset.connect(self.schedule)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self._clicked)
        self.restore = QAction('恢复默认顺序', header)
        self.restore.setEnabled(False)
        self.restore.triggered.connect(self._reset)
        header.addAction(self.restore)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

    def set_columns(self, columns, variant):
        self.columns = columns
        self.storage_key = f'sorting/v1/{self.key}/{variant}'
        saved = self.preferences.sort_preference(self.storage_key)
        direction, _, name = saved.partition('/') if isinstance(saved, str) else ('', '', '')
        column = columns.index(name) if direction in ('asc', 'desc') and name in columns else -1
        self._set(column, DESC if direction == 'desc' and column >= 0 else ASC)

    def _clicked(self, column):
        if 0 <= column < len(self.columns):
            order = DESC if column == self.column and self.order == ASC else ASC
            self.preferences.remember_sort(self.storage_key,
                                           ('asc/' if order == ASC else 'desc/') + self.columns[column])
            self._set(column, order)

    def _reset(self):
        self.preferences.remember_sort(self.storage_key, None)
        self._set(-1, ASC)

    def _set(self, column, order):
        self.column, self.order = column, order
        self.header.setSortIndicator(column, order)
        self.header.setSortIndicatorShown(column >= 0)
        self.restore.setEnabled(column >= 0)
        self.pending = False
        self._apply()

    @Slot()
    def schedule(self):
        if self.column >= 0 and not self.pending:
            self.pending = True
            QMetaObject.invokeMethod(self, '_refresh', Qt.ConnectionType.QueuedConnection)

    @Slot()
    def _refresh(self):
        if self.pending:
            self.pending = False
            self._apply()

    def _changed(self, top, bottom, roles):
        if top.column() <= self.column <= bottom.column():
            self.schedule()

    def _value(self, row):
        index = self.model.index(row, self.column)
        value = index.data(SORT_VALUE_ROLE)
        if value is not None:
            return value
        if isinstance(self.view, QTableWidget):
            widget = self.view.cellWidget(row, self.column)
            if isinstance(widget, QCheckBox):
                return widget.isChecked()
            if isinstance(widget, QSpinBox):
                return widget.value()
        return index.data()

    @Slot()
    def _apply(self):
        if self.proxy:
            self.model.sort(self.column, self.order)
            return
        if self.tree:
            # sortItems sets the tree header indicator; use the model directly
            # so -1 stays available to the comparator for restoring source order.
            self.model.sort(max(0, self.column), self.order)
            return
        # Move visual sections only. All source row indexes, cell widgets,
        # selection models and business save/dispatch order keep their identity.
        rows = self.view.verticalHeader()
        if self.column < 0 and not rows.sectionsMoved():
            return
        order = range(rows.count())
        if self.column >= 0:
            values, blanks = [], []
            for row in order:
                key = sort_key(self._value(row))
                if key is None:
                    blanks.append(row)
                else:
                    values.append((row, key))
            values.sort(key=lambda pair: pair[1], reverse=self.order == DESC)
            order = [row for row, _ in values] + blanks
        for position, logical in enumerate(order):
            current = rows.visualIndex(logical)
            if current != position:
                rows.moveSection(current, position)
