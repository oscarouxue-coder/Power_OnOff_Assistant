"""Qt entry points for independent device tools. All I/O runs on the workspace queue."""
from copy import deepcopy
from functools import partial

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout,
    QLineEdit, QMenu, QSpinBox, QTableWidget, QVBoxLayout)

from src.services.independent_tools import FIELDS, IDS, TOOLS
from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.project_detail import TOOL_ITEMS
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.theme import button, label


COLUMNS = dict(number='编号', serial_port='样机串口', vlan_name='VLAN', adapter_alias='网卡',
               network_card_ip='本机 IP', device_manage_ip='管理 IP', subnet_mask='子网掩码',
               factory_device_host='工厂设备 IP', factory_bind_ip='工厂本机 IP',
               power_com='电源串口', power_channel='物理通道')


class ToolSetup(QDialog):
    def __init__(self, owner, identifier, data):
        super().__init__(owner.workspace.window)
        self.owner, self.identifier = owner, identifier
        self.kind = IDS[identifier]
        self.setWindowTitle(TOOLS[self.kind] + ' · 独立模式')
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        self.header = ModuleHeader(self, dict(TOOL_ITEMS)[TOOLS[self.kind]])
        layout.addWidget(self.header)
        self.load_button = button('从项目导入配置')
        self.sources = []
        self.load_button.setMenu(QMenu(self.load_button))
        self.load_button.menu().aboutToShow.connect(self.populate)
        self.header.actions.addWidget(self.load_button)
        self.fields = ('number', *FIELDS[self.kind])
        self.serial = {}
        if self.kind == 'serial':
            row = QHBoxLayout()
            for name, title, options in (
                ('baudrate', '波特率', (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)),
                ('bytesize', '数据位', (5, 6, 7, 8)), ('parity', '校验', ('N', 'E', 'O', 'M', 'S')),
                ('stopbits', '停止位', (1, 1.5, 2))):
                combo = self.serial[name] = QComboBox()
                for value in options:
                    combo.addItem(str(value), value)
                row.addWidget(label(title))
                row.addWidget(combo)
            layout.addLayout(row)
        if self.kind != 'onu':
            row = QHBoxLayout()
            row.addWidget(label('操作目标', 'title'))
            row.addStretch()
            row.addWidget(button('刷新串口/网卡', owner.workspace.refresh_resources))
            row.addWidget(button('添加目标', lambda: self.add_row({})))
            row.addWidget(button('移除所选', self.remove_row))
            layout.addLayout(row)
            self.table = QTableWidget(0, len(self.fields))
            self.table.setHorizontalHeaderLabels([COLUMNS[key] for key in self.fields])
            self.table.verticalHeader().hide()
            self.table.verticalHeader().setDefaultSectionSize(40)
            self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
            self.table.horizontalHeader().setMinimumSectionSize(68)
            widths = dict(number=72, vlan_name=104, adapter_alias=144, serial_port=110,
                          power_com=110, power_channel=94)
            resizable_columns(self.table, 'tools/targets', self.fields, variant=self.kind,
                              widths=tuple(widths.get(key, 142) for key in self.fields),
                              stretch=(len(self.fields) - 1,), sortable=False)
            layout.addWidget(self.table, 1)
            self.resize(min(1140, max(620, 160 * len(self.fields))), 360)
        else:
            self.preview = label('')
            self.preview.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(self.preview)
            self.resize(540, 160)
        self.feedback = FeedbackText()
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        self.remember = QCheckBox('记住密码')
        if self.kind not in ('power', 'serial'):
            actions.addWidget(self.remember)
        actions.addStretch()
        actions.addWidget(button('取消', self.reject))
        actions.addWidget(button('仅本次使用', partial(self.apply, False)))
        actions.addWidget(button('保存为默认并继续', partial(self.apply, True), 'primary'))
        layout.addLayout(actions)
        self.fill(data)

    def populate(self):
        menu = self.load_button.menu()
        menu.clear()
        for sub in self.sources:
            sub.deleteLater()
        self.sources.clear()
        workspace = self.owner.workspace
        for title, entries in (
                ('已打开项目', [(p.name, p.directory, p.project_id) for p in workspace.window.projects]),
                ('最近项目', [(name, path, None) for name, path in workspace._recent_projects])):
            sub = QMenu(title, menu)
            self.sources.append(sub)
            menu.addMenu(sub)
            sub.setEnabled(bool(entries))
            sub.setToolTipsVisible(True)
            for name, path, key in entries:
                text = name + (' · ' + str(path) if sum(x[0] == name for x in entries) > 1 else '')
                action = sub.addAction(text.replace('&', '&&'), partial(self.load, path, key))
                action.setToolTip(str(path))
        menu.addAction('浏览本地项目…', self.browse)

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, '从项目导入配置', '', 'DUTPilot 项目 (project.linecheck.json)')
        if path:
            self.load(path, None)

    def load(self, path, expected):
        self.owner.request('tool_import', self.identifier, path, expected)

    def fill(self, data, imported=False):
        self.data = deepcopy(data)
        if self.data.get('warning'):
            self.feedback.setText(self.data.pop('warning'), state='warning')
        self.source = self.data.pop('import_source', '') if imported else ''
        self.header.set_caption(self.windowTitle() + (' · 导入自 ' + self.source if self.source else ''))
        # A previous local preference cannot authorize storing a different project's password.
        self.remember.setChecked(False if imported else data['remember'])
        if self.kind == 'onu':
            profile = data['settings']
            family = profile.get('olt_family', 'C300')
            self.preview.setText(family + '  ·  ' + (profile.get(family.lower() + '_olt_ip') or '新建连接'))
        else:
            self.table.setRowCount(0)
            for row in data['rows'] or [{}]:
                self.add_row(row)
            for name, control in self.serial.items():
                control.setCurrentText(str(data['serial'][name]))
        if imported:
            self.feedback.setText('已导入已保存版本，原项目保持不变', state='completed')

    def refresh_choices(self):
        if self.kind == 'onu':
            return
        inventory, _ = self.owner.workspace.adapter.device_inventory_snapshot()
        for col, key in enumerate(self.fields):
            if key not in ('serial_port', 'power_com', 'adapter_alias'):
                continue
            options = [i.alias for i in inventory.adapters] if key == 'adapter_alias' else inventory.ports
            for row in range(self.table.rowCount()):
                control = self.table.cellWidget(row, col)
                text = control.currentText()
                control.clear()
                control.addItems(list(options))
                control.setEditText(text)

    def add_row(self, values):
        index = self.table.rowCount()
        if index >= 16:
            self.feedback.setText('最多支持 16 个目标', state='warning')
            return
        used = {self.table.cellWidget(i, 0).value() for i in range(index)}
        self.table.insertRow(index)
        for col, key in enumerate(self.fields):
            value = values.get(key, '255.255.255.0' if key == 'subnet_mask' else '')
            if key == 'number':
                edit = QSpinBox()
                edit.setRange(1, 16)
                edit.setValue(value or next(n for n in range(1, 17) if n not in used))
                edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
            elif key in ('serial_port', 'power_com', 'adapter_alias', 'power_channel'):
                edit = QComboBox()
                edit.setEditable(True)
                if key == 'power_channel':
                    edit.addItems([str(n) for n in range(1, 17)])
                edit.setEditText(value)
                edit.lineEdit().setAlignment(Qt.AlignmentFlag.AlignCenter)
            else:
                edit = QLineEdit(value)
                edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
            edit.setAccessibleName(COLUMNS[key])
            self.table.setCellWidget(index, col, edit)
        self.table.setCurrentCell(index, 0)
        self.refresh_choices()

    def remove_row(self):
        index = self.table.currentRow()
        if index >= 0:
            self.table.removeRow(index)

    def apply(self, persist):
        data = deepcopy(self.data)
        rows = []
        if self.kind != 'onu':
            for i in range(self.table.rowCount()):
                row = {}
                for col, key in enumerate(self.fields):
                    edit = self.table.cellWidget(i, col)
                    row[key] = (edit.value() if key == 'number' else
                                edit.currentText() if isinstance(edit, QComboBox) else edit.text())
                rows.append(row)
        for key, control in self.serial.items():
            data['serial'][key] = control.currentData()
        data.update(rows=rows, remember=self.remember.isChecked())
        self.owner.request('tool_apply', self.identifier, data, persist)

    def reject(self):
        if self.isEnabled():
            super().reject()


class IndependentTools:
    identifiers = frozenset(IDS)

    def __init__(self, workspace):
        self.workspace = workspace
        self.editors = {}
        self.pending = {}
        self.active = False
        self.launching = set()
        self.reopen = set()
        self.remember = {}
        self.import_sources = {}
        by_name = {TOOLS[kind]: key for key, kind in IDS.items()}
        for action in workspace.window.device_tool_actions:
            action.triggered.connect(partial(self.open, by_name[action.text()]))

    def window(self, key):
        w = self.workspace
        containers = dict(power=w.power_windows, serial=w.serial_windows, dut=w.dut_windows,
                          upgrade=w.upgrade_windows, parameter=w.parameter_writer.windows, onu=w.onu_query.windows)
        return containers[IDS[key]].get(key)

    def open(self, key):
        if self.workspace.closing or not self.workspace.ready:
            return
        dialog = self.window(key) or self.editors.get(key)
        if dialog is not None:
            dialog.showNormal()
            dialog.raise_()
            dialog.activateWindow()
        elif key not in self.pending.values() and key not in self.launching:
            self.request('tool_read', key)

    def request(self, operation, key, *args):
        if key in self.pending.values():
            return
        ticket = self.workspace.submit(operation, key, *args)
        if ticket is not None:
            self.pending[ticket] = key
            if key in self.editors:
                self.editors[key].setEnabled(False)

    def handle(self, result):
        key = self.pending.pop(result.identifier, None)
        if key is None:
            if result.operation.endswith('_show') or result.operation == 'single_power_options':
                self.launching.discard(result.project_id)
            return False
        if self.workspace.closing:
            return True
        editor = self.editors.get(key)
        if editor is not None:
            editor.setEnabled(True)
        if result.error:
            if editor is not None:
                editor.feedback.setText(result.error, state='error')
            else:
                self.workspace.window.statusBar().showMessage(result.error, state='error')
            return True
        if result.operation == 'tool_read' and not result.payload.get('resume'):
            editor = ToolSetup(self, key, result.payload)
            self.editors[key] = editor
            editor.finished.connect(lambda _: self.editors.pop(key, None))
            editor.show()
        elif result.operation == 'tool_import':
            if editor is not None:
                editor.fill(result.payload, imported=True)
        elif result.operation == 'tool_login':
            self.workspace.window.statusBar().showMessage('已保存独立 DUT 登录设置', state='completed')
        else:
            if editor is not None:
                self.import_sources[key] = editor.source
                self.remember[key] = editor.remember.isChecked()
                editor.accept()
            self.launch(key)
        return True

    def launch(self, key):
        w = self.workspace
        self.active = True
        self.launching.add(key)
        w.parameter_writer.login_drafts.pop(key, None)
        if IDS[key] == 'power':
            w.open_power_for(key)
            if key not in w._power_options.values():
                self.launching.discard(key)
        else:
            dispatch = dict(serial=w._serial_submit, upgrade=w._upgrade_submit, dut=w._dut_submit,
                            parameter=w.parameter_writer.submit, onu=w.onu_query.submit)
            dispatch[IDS[key]](key, 'show', {})
            queues = (w._serial_requests, w._upgrade_requests, w._dut_requests,
                      w.parameter_writer.requests, w.onu_query.requests)
            if not any(request[0] == key for queue in queues for request in queue.values()):
                self.launching.discard(key)

    def bind(self, key, dialog):
        if key not in IDS:
            return
        header = dialog.findChild(ModuleHeader)
        if self.import_sources.get(key):
            header.set_caption(header.accessibleName() + ' · 导入自 ' + self.import_sources[key])
        if IDS[key] == 'dut':
            header.actions.addWidget(button('保存登录设置', lambda: self.request(
                'tool_login', key, dialog.token, dialog.username.text(), dialog.password.text(),
                dialog.remember_password.isChecked())))
        if IDS[key] == 'serial':
            dialog.directory_button.setText('打开日志目录')
        if IDS[key] not in ('power', 'serial'):
            dialog.remember_password = QCheckBox('记住密码')
            dialog.remember_password.setChecked(self.remember.get(key, False))
            header.actions.addWidget(dialog.remember_password)
        header.actions.addWidget(button('更换配置…', partial(self.change, key, dialog)))
        dialog.finished.connect(lambda _: self.finished(key))

    def change(self, key, dialog):
        if IDS[key] == 'serial':
            active = any(view.get('monitoring') or view.get('closing') for view in dialog.views.values())
        else:
            active = getattr(dialog, 'active', False)
        if getattr(dialog, 'busy', False) or active:
            self.workspace.window.statusBar().showMessage('当前工具仍在运行，请先安全停止', state='warning')
            return
        self.reopen.add(key)
        dialog.close()

    def finished(self, key):
        if key in self.reopen:
            self.reopen.discard(key)
            QTimer.singleShot(0, lambda: self.open(key))

    def close(self):
        self.reopen.clear()
        for editor in tuple(self.editors.values()):
            editor.setEnabled(True)
            editor.reject()
