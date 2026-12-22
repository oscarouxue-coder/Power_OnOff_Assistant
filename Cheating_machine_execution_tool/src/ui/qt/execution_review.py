"""Read-only local confirmation of the exact targets prepared by the service."""
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QMessageBox,
                               QPlainTextEdit, QTableWidget, QTableWidgetItem, QVBoxLayout)

from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.showcase_components import ModuleHeader, semantic_icon
from src.ui.qt.theme import V13_PALETTE, button, label
from src.ui.qt.typography import scaled, set_row_height


class ExecutionReview(QDialog):
    def __init__(self, parent, title, confirmation):
        super().__init__(parent)
        project = confirmation.project_id
        caption = next((row.caption for row in parent.projects if row.project_id == project), '')
        self.setWindowTitle(' · '.join(filter(None, (title, caption))))
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'inspect'))
        self.overview = QPlainTextEdit()
        self.overview.setReadOnly(True)
        self.overview.setPlainText(confirmation.overview)
        self.overview.setAccessibleName('本次操作和执行参数')
        lines = min(10, self.overview.blockCount() + 1)
        self.overview.setMaximumHeight(self.overview.fontMetrics().lineSpacing() * lines + scaled(24))
        layout.addWidget(self.overview, 1)
        rows = confirmation.targets
        layout.addWidget(label(f'本次目标  ·  {len(rows)} 台', 'section'))
        headers = ('样机', 'VLAN / 网卡', 'PC 源 IP', '管理 IP', '样机串口', '电源 COM / 物理通道')
        table = self.table = QTableWidget(len(rows), len(headers))
        table.setAccessibleName('本次执行目标')
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        set_row_height(table, 31)
        for index, row in enumerate(rows):
            for column, value in enumerate(row):
                item = QTableWidgetItem(value or '未配置')
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setToolTip('<qt>' + escape(item.text()) + '</qt>')
                table.setItem(index, column, item)
        resizable_columns(table, 'execution/targets', ('dut', 'vlan', 'source', 'target', 'serial', 'power'),
                          content=range(len(headers)), stretch=range(len(headers)))
        layout.addWidget(table, 2)
        warning = QHBoxLayout()
        icon = label('')
        ink = V13_PALETTE.warning.text
        icon.setPixmap(semantic_icon('warning', ink).pixmap(18, 18))
        warning.addWidget(icon)
        self.risk = label('')
        self.risk.setStyleSheet(f'color: {ink}; font-weight: 600;')
        self.risk.setTextFormat(Qt.TextFormat.PlainText)
        self.risk.setWordWrap(True)
        self.risk.setText(confirmation.risk)
        warning.addWidget(self.risk, 1)
        layout.addLayout(warning)
        actions = QHBoxLayout()
        actions.addStretch()
        self.back = button('返回核对', self.reject)
        caption = {'pipeline.start': '确认执行全流程', 'network.line_check': '确认环境检查'}
        self.confirm = button(caption.get(confirmation.operation, '确认开始测试'), self.accept, 'primary')
        for control in (self.back, self.confirm):
            control.setAutoDefault(False)
            actions.addWidget(control)
        self.back.setDefault(True)
        self.back.setFocus()
        layout.addLayout(actions)
        screen = parent.screen().availableGeometry()
        height = scaled(220) + self.overview.maximumHeight() + min(8, len(rows)) * table.verticalHeader().defaultSectionSize()
        self.resize(min(scaled(850), int(screen.width() * .92)), min(height, int(screen.height() * .88)))


def review_execution(parent, title, confirmation):
    buttons = QMessageBox.StandardButton
    dialog = ExecutionReview(parent, title, confirmation)
    try:
        return buttons.Yes if dialog.exec() == QDialog.DialogCode.Accepted else buttons.No
    finally:
        dialog.deleteLater()


def draft_choice(parent, title, message, captions):
    """Use explicit outcomes, preserving Cancel on Escape, close and Enter."""
    buttons = QMessageBox.StandardButton
    choices = (buttons.Yes, buttons.No, buttons.Cancel)
    box = QMessageBox(QMessageBox.Icon.Question, title, '', buttons.Yes | buttons.No | buttons.Cancel, parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(message)
    for key, text in zip(choices, captions):
        box.button(key).setText(text)
    box.setDefaultButton(buttons.Cancel)
    box.setEscapeButton(buttons.Cancel)
    try:
        return box.exec()
    finally:
        box.deleteLater()
