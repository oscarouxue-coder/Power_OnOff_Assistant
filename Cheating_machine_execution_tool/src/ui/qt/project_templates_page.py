"""Read-only index of saved configurations that can seed an independent project."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QComboBox, QMenu, QHBoxLayout, QAbstractItemView, QTableView, QVBoxLayout, QWidget

from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.theme import GAP, label, button
from src.models.project_profile import TEST_TYPES, COLLECTOR_LABELS


class ProjectTemplatesPage(QWidget):
    project_requested = Signal(str)
    catalog_requested = Signal()
    reuse_requested = Signal(object)
    source_action = Signal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows = ()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        layout.addWidget(label('测试模板', 'title'))
        selectors = QHBoxLayout()
        selectors.addWidget(label('型号模板', 'section'))
        self.models = QComboBox()
        self.models.setAccessibleName('型号模板与版本')
        self.models.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        selectors.addWidget(self.models, 1)
        self.create = button('使用模板新建…', self._create, 'primary')
        selectors.addWidget(self.create)
        layout.addLayout(selectors)
        self.plan = label('', 'muted')
        self.plan.setWordWrap(True)
        self.plan.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.plan)
        self.models.currentIndexChanged.connect(self._preview)
        self.set_presets(())
        heading = QHBoxLayout()
        heading.addWidget(label('已有项目配置', 'section'))
        heading.addStretch()
        self.actions = button('项目操作')
        self.actions.setMenu(QMenu(self.actions))
        for key, name in (('open', '查看源项目'), ('duplicate', '另存为独立项目…'), ('preset', '保存为型号模板…')):
            self.actions.menu().addAction(name, lambda checked=False, action=key: self._source(action))
        self.actions.setEnabled(False)
        heading.addWidget(self.actions)
        layout.addLayout(heading)
        self.table = QTableView()
        self.table.setAccessibleName('可复用的已保存项目配置')
        description = ('双击或按 Enter 查看源项目，可另存为独立项目。要复用指定型号的测试方案，'
                       '从源项目向导的「项目操作」保存型号模板，再在新建向导选择并应用。')
        self.table.setToolTip(description)
        self.table.setAccessibleDescription(description)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().hide()
        self.model = QStandardItemModel(self)
        self.model.setHorizontalHeaderLabels(('源项目', '已保存版本', '草稿状态'))
        self.table.setModel(self.model)
        self.table.selectionModel().currentChanged.connect(
            lambda index, _: self.actions.setEnabled(index.isValid()))
        resizable_columns(self.table, 'workspace/templates', ('project', 'revision', 'draft'), stretch=range(3))
        self.table.activated.connect(self._open_source)
        layout.addWidget(self.table, 1)
        self.empty = label('暂无可复用的已保存项目配置', 'muted')
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty, 1)
        self.table.hide()

    def showEvent(self, event):
        super().showEvent(event)
        self.catalog_requested.emit()

    def set_presets(self, presets, error=''):
        previous = self.models.currentData()
        self.models.clear()
        for row in presets:
            self.models.addItem(f"{row['model']} · {TEST_TYPES[row['test_type']]} · 版本 {row['version']}", row)
            if previous == row:
                self.models.setCurrentIndex(self.models.count() - 1)
        if presets and self.models.currentIndex() < 0:
            self.models.setCurrentIndex(0)
        self.models.setPlaceholderText(error or '暂无型号模板')
        self.models.setToolTip(error)
        self._preview()

    def _preview(self):
        row = self.models.currentData()
        self.create.setEnabled(bool(row))
        text = ''
        if row:
            values = row['type_config']
            if row['test_type'] == 'service_aging':
                checks = [COLLECTOR_LABELS[key] + ('（现场采集）' if key in values.get('feed_collectors', ()) else '')
                          for key in values.get('collectors', ())]
                text = f"计划 {values.get('target_hours') or '—'} 小时 · " + '、'.join(checks)
            else:
                cycles = values.get('target_cycles')
                text = f'模板目标 {cycles} 轮 · 新项目以测试配置为准' if cycles else '轮数取自新项目测试配置'
        self.plan.setText(text)
        self.plan.setVisible(bool(text))

    def _create(self):
        if self.models.currentData():
            self.reuse_requested.emit(self.models.currentData())

    def _source(self, action):
        identifier = self.table.currentIndex().data(Qt.ItemDataRole.UserRole)
        if identifier:
            self.source_action.emit(identifier, action)

    def set_projects(self, projects):
        rows = tuple((p.project_id, p.caption, p.saved_revision, p.dirty) for p in projects if p.saved_revision)
        if self._rows == rows:
            return
        selected = self.table.currentIndex().data(Qt.ItemDataRole.UserRole)
        self._rows = rows
        self.model.removeRows(0, self.model.rowCount())
        for identifier, name, revision, dirty in rows:
            fields = [QStandardItem(value) for value in (
                name, revision[:12], '有未保存更改' if dirty else '与保存版一致')]
            for item in fields:
                item.setData(identifier, Qt.ItemDataRole.UserRole)
            fields[0].setToolTip(name)
            fields[1].setToolTip(revision)
            self.model.appendRow(fields)
            if identifier == selected:
                self.table.selectRow(fields[0].row())
        self.table.setVisible(bool(rows))
        self.empty.setVisible(not rows)

    def _open_source(self, index):
        identifier = index.data(Qt.ItemDataRole.UserRole)
        if identifier:
            self.project_requested.emit(identifier)
