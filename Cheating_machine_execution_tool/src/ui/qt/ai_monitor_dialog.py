"""Local operator selection and confirmation for project diagnostic channels."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout, QGridLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QSpinBox, QVBoxLayout)
from src.models.ai_diagnostics import MONITOR_FEATURES
from src.models.ai_permissions import PERMISSION_LABELS
from src.models.ai_session_scope import dut_labels

from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.theme import V13_PALETTE, button


class AiMonitorDialog(QDialog):
    requested = Signal(str, object)

    def __init__(self, view, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        chat_scope = self.chat_scope = view.get('chat_scope', False)
        self.setWindowTitle(('聊天诊断授权 · ' if chat_scope else '实时诊断与监控 · ') + parent.project_name)
        self.resize(560, 490)
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'heartbeat'))
        policy, status = view['policy'], view['status']
        self.features = MONITOR_FEATURES
        if chat_scope:
            self.features = tuple(code for code in MONITOR_FEATURES if code in policy.get('features', ()))
        self.token = view['token']
        self.engine = QComboBox(self)
        self.engine.setAccessibleName('聊天诊断引擎' if chat_scope else '监控诊断引擎')
        self.engine.addItem('原生 Agent', 'native')
        self.engine.addItem('ZCode CLI', 'zcode')
        self.engine.setCurrentIndex(self.engine.findData(view.get('engine', 'native')))
        required = set(view.get('required_channels', ()))
        if required:
            reason = QLabel(view['reason'] + '。本次目标：' + dut_labels(sorted(required)) + '。确认后将继续原请求。')
            reason.setWordWrap(True)
            layout.addWidget(reason)
            self.engine.setEnabled(False)
        self.engine.setVisible(chat_scope)
        layout.addWidget(self.engine)
        self.model_label = QLabel()
        self.model_label.setTextFormat(Qt.TextFormat.PlainText)
        self.model_label.setWordWrap(True)
        layout.addWidget(self.model_label)

        def show_model():
            model = view.get('zcode_model') if self.engine.currentData() == 'zcode' else view.get('native_model', view['model'])
            self._show_model(model)

        if chat_scope:
            self.engine.currentIndexChanged.connect(show_model)
        show_model()
        self.channels = QListWidget()
        self.channels.setAccessibleName('确认诊断目标')
        for channel, title in view['targets']:
            item = QListWidgetItem(title, self.channels)
            item.setData(Qt.ItemDataRole.UserRole, channel)
            selected = view['active'] if required else (view['active'] or ([c for c, _ in view['targets']] if chat_scope else policy.get('channels', ())))
            item.setCheckState(Qt.CheckState.Checked if channel in selected
                               else Qt.CheckState.Unchecked)
        layout.addWidget(self.channels)
        self.automatic = QCheckBox('测试异常时自动诊断', self)
        self.automatic.setStyleSheet(f'''
            QCheckBox {{ background: {V13_PALETTE.hover_background}; color: {V13_PALETTE.text};
                font-weight: bold; padding: 6px 8px; spacing: 8px;
                border: 1px solid {V13_PALETTE.selected_background}; border-radius: 4px; }}
            QCheckBox:focus {{ border-color: {V13_PALETTE.brand}; }}
        ''')
        self.automatic.setChecked(status['enabled'] and not chat_scope)
        self.automatic.setVisible(not chat_scope)
        layout.addWidget(self.automatic)
        form = QFormLayout()
        self.threshold, self.cooldown = QSpinBox(), QSpinBox()
        self.threshold.setRange(1, 20)
        self.threshold.setValue(policy.get('threshold', 3))
        self.cooldown.setRange(1, 3600)
        self.cooldown.setValue(policy.get('cooldown', 60))
        self.keywords = QLineEdit(';'.join(policy.get('keywords', ())))
        self.codes = QLineEdit(';'.join(policy.get('error_codes', ())))
        self.permission = QComboBox()
        for key, title in PERMISSION_LABELS.items():
            self.permission.addItem(title, key)
        self.permission.setCurrentIndex(self.permission.findData(view['permission']))
        form.addRow('聊天操作权限' if chat_scope else '监控操作权限', self.permission)
        def show_permission():
            self.apply_button.setToolTip('对所选通道应用聊天权限。完全访问允许本地聊天直接执行供电、配置和升级等已开放业务。'
                                         if chat_scope else '对所选监控通道应用权限。')
            self.apply_button.setText('确认授权所选通道完全访问' if self.permission.currentData() == 'full_access'
                                      else '确认聊天诊断授权' if chat_scope else '确认监控设置')
            if required:
                self.apply_button.setText(self.apply_button.text() + '并发送')
        if not chat_scope:
            form.addRow('连续异常次数', self.threshold)
            form.addRow('冷却时间（秒）', self.cooldown)
            form.addRow('关键词（分号分隔）', self.keywords)
            form.addRow('错误码（分号分隔）', self.codes)
        else:
            for field in (self.threshold, self.cooldown, self.keywords, self.codes):
                field.setParent(self)
                field.hide()
        layout.addLayout(form)
        self.status = QLabel()
        self.update_status(status)
        layout.addWidget(self.status)
        self.status.setVisible(not chat_scope)
        row = QGridLayout()
        self.apply_button = button('确认启用所选通道诊断', self.apply, 'primary')
        if required:
            def check_required():
                checked = {self.channels.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.channels.count())
                           if self.channels.item(i).checkState() == Qt.CheckState.Checked}
                self.apply_button.setEnabled(required <= checked)
            self.channels.itemChanged.connect(check_required)
            check_required()
        self.permission.currentIndexChanged.connect(show_permission)
        show_permission()
        row.addWidget(self.apply_button, 0, 0)
        if not chat_scope:
            row.addWidget(button('关闭自动监控', lambda: self.submit('ai_chat_monitor_off')), 0, 1)
            row.addWidget(button('查看待批准监控操作', lambda: self.submit('ai_chat_monitor_review')), 1, 0)
        row.addWidget(button('取消', self.reject), 1, 1)
        layout.addLayout(row)

    def _show_model(self, model):
        self.model_label.setText(f"模型 {model or '未配置'} · 启用后可登录所选设备读取状态，并向所选模型发送诊断材料。")

    def update_status(self, status):
        if not self.chat_scope and status.get('selected_model') is not None:
            self._show_model(status['selected_model'])
        state = '监控已启用' if status['enabled'] else '监控已关闭'
        if status.get('pause_reason') and status['enabled']:
            state = '新异常暂停自动诊断 · ' + status['pause_reason']
        self.status.setText(f"{state} · 排队 {status['queued']} · 运行 {status['running']} · 收尾 {status['cleaning']} · 待批准 {status['waiting_approval']}")

    def submit(self, operation, *args):
        self.requested.emit(operation, args)
        self.accept()

    def apply(self):
        items = (self.channels.item(i) for i in range(self.channels.count()))
        selected = tuple(item.data(Qt.ItemDataRole.UserRole) for item in items if item.checkState() == Qt.CheckState.Checked)
        def entries(field):
            return tuple(value.strip() for value in field.text().split(';') if value.strip())
        self.submit('ai_chat_monitor_apply', self.token, selected, self.features,
                    self.threshold.value(), self.cooldown.value(), entries(self.keywords),
                    entries(self.codes), self.automatic.isChecked(), self.permission.currentData(),
                    *(('zcode',) if self.engine.currentData() == 'zcode' else ()))
