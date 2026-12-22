"""Workspace-local network selection for Feishu application notifications."""
from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QDialog, QFormLayout, QHBoxLayout, QMessageBox, QSizePolicy, QVBoxLayout

from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.showcase_components import ElidedCaption, ModuleHeader
from src.ui.qt.theme import button, card, label


class FeishuNotificationNetworkDialog(QDialog):
    save_requested = Signal(str, str, str)

    def __init__(self, parent, view):
        super().__init__(parent)
        self.view = view
        self.saving = False
        self.setWindowTitle('飞书通知网络设置 · 本工作台')
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'settings'))
        panel = card()
        layout.addWidget(panel)
        self.form = QFormLayout(panel)
        self.mode = QComboBox()
        for value, name in (('auto', '自动直连（绕过代理）'), ('fixed', '指定网卡直连'), ('system', '跟随系统网络')):
            self.mode.addItem(name, value)
        self.mode.setCurrentIndex(self.mode.findData(view['mode']))
        self.form.addRow('连接方式', self.mode)
        self.adapter = QComboBox()
        self.adapter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.adapter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.adapter.setMinimumContentsLength(16)
        self.adapter.setPlaceholderText('请选择网卡')
        for entry in view['adapters']:
            name = f"{entry['name']} · {entry['ip']}"
            self.adapter.addItem(name, entry['guid'])
            self.adapter.setItemData(self.adapter.count() - 1, '<qt>' + escape(name) + '</qt>', Qt.ItemDataRole.ToolTipRole)
        self.adapter.setCurrentIndex(self.adapter.findData(view['guid']))
        self.form.addRow('直连网卡', self.adapter)
        self.actual = ElidedCaption()
        self.actual.setTextFormat(Qt.TextFormat.PlainText)
        self.actual.setText(view['actual'] or '尚无发送记录')
        self.actual.setToolTip('<qt>' + escape(self.actual.text()) + '</qt>')
        self.form.addRow('最近出口', self.actual)
        self.pending = label(f"{view['pending']} 条")
        self.form.addRow('待补发', self.pending)
        self.feedback = FeedbackText()
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        actions.addStretch()
        self.save_button = button('保存', self.confirm, 'primary')
        self.cancel_button = button('取消', self.reject)
        actions.addWidget(self.save_button)
        actions.addWidget(self.cancel_button)
        layout.addLayout(actions)
        self.mode.currentIndexChanged.connect(self._sync)
        self.adapter.currentIndexChanged.connect(self._sync)
        self._sync()
        self.resize(480, self.sizeHint().height())

    def _sync(self):
        fixed = self.mode.currentData() == 'fixed'
        self.form.setRowVisible(self.adapter, fixed)
        self.adapter.setToolTip('<qt>' + escape(self.adapter.currentText()) + '</qt>')
        warning = self.view.get('error', '') if self.mode.currentData() != 'system' else ''
        missing = fixed and not self.adapter.currentData()
        if missing and not warning:
            if not self.adapter.count():
                warning = '未找到可用网卡，请检查网络后重新打开设置。'
            elif self.view['guid']:
                warning = '原网卡当前不可用，请重新选择。'
            else:
                warning = '请选择用于发送飞书通知的网卡。'
        self.feedback.setText(warning, state='warning')
        self.save_button.setEnabled(not missing and bool(self.mode.currentData()) and not self.saving)

    def confirm(self):
        if not self.save_button.isEnabled():
            return
        mode = self.mode.currentData()
        guid = self.adapter.currentData() if mode == 'fixed' else ''
        target = self.adapter.currentText() if guid else self.mode.currentText()
        choice = QMessageBox.question(self, '保存飞书通知网络设置',
            f'本工作台所有项目的飞书应用通知和测试消息将使用「{target}」。是否保存？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if choice == QMessageBox.StandardButton.Yes:
            self._set_saving(True)
            self.feedback.setText('正在保存通知网络设置…', state='running')
            self.save_requested.emit(self.view['revision'], mode, guid)

    def _set_saving(self, saving):
        self.saving = saving
        for widget in (self.mode, self.adapter, self.save_button, self.cancel_button):
            widget.setEnabled(not saving)

    def save_error(self, result):
        self._set_saving(False)
        self.feedback.show_result_error(result)

    def reject(self):
        if not self.saving:
            super().reject()
