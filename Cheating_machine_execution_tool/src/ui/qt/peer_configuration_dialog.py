"""Operator-owned machine pairing and per-platform access form."""
import secrets

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QLineEdit, QListWidget, QListWidgetItem, QMenu,
                               QMessageBox, QPlainTextEdit, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.column_widths import CenteredCellCheckBox, resizable_columns
from src.ui.qt.showcase_components import ModuleHeader, configure_password_field
from src.ui.qt.theme import button, label


class PeerConfigurationDialog(QDialog):
    def __init__(self, parent, kind, view):
        super().__init__(parent)
        self.view, self.kind = view, kind
        self.setWindowTitle('测试电脑与项目路由')
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'devices'))
        self.enabled = QCheckBox('正常启动时启用跨电脑项目')
        self.enabled.setChecked(view['enabled'])
        layout.addWidget(self.enabled)
        tabs = QTabWidget()
        layout.addWidget(tabs)
        local = QWidget()
        local.setProperty('moduleSurface', True)
        form = QFormLayout(local)
        tabs.addTab(local, '本机连接')
        self.fields = {}

        def field(form, key, title, value):
            edit = QLineEdit(str(value))
            self.fields[key] = edit
            form.addRow(title, edit)
            return edit

        member_page = QWidget()
        member_page.setProperty('moduleSurface', True)
        member_form = QFormLayout(member_page)
        field(member_form, 'full_group_members', '可选完全访问的群成员 ID', ', '.join(view.get('full_group_members', [])))
        if kind == 'feishu':
            field(member_form, 'full_private_members', '可选完全访问的私聊成员 ID', ', '.join(view.get('full_private_members', [])))
        self.temporary = QCheckBox('允许下列成员读取本机临时设备')
        self.temporary.setChecked(bool(view.get('temporary_group_members') or view.get('temporary_private_members')))
        member_form.addRow(self.temporary)
        groups = [('temporary_group_members', '临时设备 · 群成员 ID')]
        if kind == 'feishu':
            groups.append(('temporary_private_members', '临时设备 · 私聊成员 ID'))
        for key, title in groups:
            edit = field(member_form, key, title, ', '.join(view.get(key, [])))
            edit.setEnabled(self.temporary.isChecked())
            self.temporary.toggled.connect(edit.setEnabled)
        self.device_rules = QPlainTextEdit(view.get('device_rules', ''))
        self.device_rules.setPlaceholderText('群 成员ID 清单, COM5, 192.168.1.20>192.168.1.1\n私聊 成员open_id COM6')
        member_form.addRow('成员只读目标（每行一位）', self.device_rules)
        field(form, 'instance_id', '本机永久 ID', view['instance_id']).setReadOnly(True)
        field(form, 'alias', '电脑显示名', view['alias'])
        field(form, 'host', '监听地址', view['host'])
        field(form, 'port', '监听端口', view['port'])
        self.vpn = QCheckBox('已确认使用受保护 VPN')
        self.vpn.setChecked(view['vpn'])
        form.addRow(self.vpn)
        field(form, 'certificate', 'WSS 本机证书路径', view['certificate'])
        field(form, 'private_key', 'WSS 私钥路径', view['private_key'])
        remote = QWidget()
        remote.setProperty('moduleSurface', True)
        remote_layout = QVBoxLayout(remote)
        tabs.addTab(remote, '可信测试电脑')
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(['对端永久 ID', '地址', '端口', 'WSS', '共享密钥', '可查本机网卡和串口',
                                             '限定只读目标', '可读取本机临时设备'])
        remote_layout.addWidget(self.table)
        for peer in view['peers']:
            self.add_peer(peer)
        if not view['peers']:
            self.add_peer()
        # The native line edit hint includes its frame, padding and trailing eye action.
        default_width = self.table.horizontalHeader().defaultSectionSize()
        secret_width = self.table.cellWidget(0, 4).sizeHint().width() + 1
        endpoints_width = self.table.cellWidget(0, 6).sizeHint().width() + 1
        resizable_columns(self.table, 'gateway/peers',
                          ('instance', 'host', 'port', 'tls', 'secret', 'inventory', 'endpoints', 'temporary'),
                          widths=(230, default_width, 65, 45, secret_width, default_width, endpoints_width, 0),
                          stretch=(7,), sortable=False)
        self.vpn.toggled.connect(self.update_new_endpoints)
        actions = QHBoxLayout()
        actions.addWidget(button('添加测试电脑', self.add_peer))
        actions.addStretch()
        remote_layout.addLayout(actions)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.row_menu)
        scope = QWidget()
        scope.setProperty('moduleSurface', True)
        form = QFormLayout(scope)
        tabs.addTab(scope, '本机授权')
        tabs.addTab(member_page, '成员会话与设备')
        for page in (local, remote, scope):
            page.setEnabled(self.enabled.isChecked())
            self.enabled.toggled.connect(page.setEnabled)
        field(form, 'members', '群成员 ID（逗号分隔）', ', '.join(view['members']))
        self.group_inventory = QCheckBox('允许上述群成员查询本机网卡和串口')
        self.group_inventory.setChecked(view.get('group_inventory', False))
        form.addRow(self.group_inventory)
        field(form, 'channels', '允许通道', ', '.join(map(str, view['channels'])))
        field(form, 'capabilities', '允许能力 ID', ', '.join(view['capabilities']))
        self.private = QCheckBox('允许飞书私聊跨电脑访问')
        self.private_inventory = QCheckBox('允许上述私聊成员查询本机网卡和串口')
        self.private_inventory.setChecked(view.get('private_inventory', False))
        self.private.setChecked(view['private_enabled'])
        self.projects = QListWidget()
        if kind == 'feishu':
            form.addRow(self.private)
            members = field(form, 'private_members', '私聊成员 open_id', ', '.join(view['private_members']))
            form.addRow(self.private_inventory)
            form.addRow('上述私聊成员可访问的项目', self.projects)
            for key, name in view['projects']:
                item = QListWidgetItem(name + ' · ' + key, self.projects)
                item.setData(Qt.ItemDataRole.UserRole, key)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                check = Qt.CheckState.Checked if key in view['private_projects'] else Qt.CheckState.Unchecked
                item.setCheckState(check)
            for widget in (members, self.projects, self.private_inventory):
                widget.setEnabled(self.private.isChecked())
                self.private.toggled.connect(widget.setEnabled)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.confirm)
        buttons.rejected.connect(self.reject)
        self.feedback = FeedbackText(role='muted')
        layout.addWidget(self.feedback)
        layout.addWidget(buttons)
        self.resize(760, 470)

    def add_peer(self, peer=None):
        peer = peer or {}
        row = self.table.rowCount()
        self.table.insertRow(row)
        for col, value in enumerate((peer.get('instance_id', ''), peer.get('host', ''), peer.get('port', 18762))):
            self.table.setItem(row, col, QTableWidgetItem(str(value)))
        tls = CenteredCellCheckBox()
        tls.setChecked(peer.get('tls', not self.vpn.isChecked()))
        self.table.setCellWidget(row, 3, tls)
        secret = QLineEdit()
        secret.setAlignment(Qt.AlignmentFlag.AlignCenter)
        configure_password_field(secret)
        secret.setPlaceholderText('留空保留' if peer else '至少 32 字符')
        self.table.setCellWidget(row, 4, secret)
        inventory = CenteredCellCheckBox()
        inventory.setChecked(peer.get('host_inventory') is True)
        self.table.setCellWidget(row, 5, inventory)
        allowed = QLineEdit(', '.join(peer.get('read_endpoints', ())))
        allowed.setAlignment(Qt.AlignmentFlag.AlignCenter)
        allowed.setPlaceholderText('COM5, 源IP>目标IP')
        self.table.setCellWidget(row, 6, allowed)
        temporary = CenteredCellCheckBox()
        temporary.setChecked(peer.get('temporary_devices') is True)
        self.table.setCellWidget(row, 7, temporary)

    def update_new_endpoints(self, vpn):
        for row in range(self.table.rowCount()):
            if not self.table.item(row, 0).text() and not self.table.item(row, 1).text():
                self.table.cellWidget(row, 3).setChecked(not vpn)

    def row_menu(self, position):
        row = self.table.rowAt(position.y())
        if row >= 0:
            menu = QMenu(self)
            menu.addAction('生成并复制新共享密钥', lambda: self.generate_key(row))
            menu.addAction('移除此电脑', lambda: self.table.removeRow(row))
            menu.exec(self.table.viewport().mapToGlobal(position))

    def generate_key(self, row):
        secret = secrets.token_urlsafe(32)
        self.table.cellWidget(row, 4).setText(secret)
        QApplication.clipboard().setText(secret)
        self.feedback.setText('新密钥已复制，请在对端填写同一密钥并分别保存。', state='completed')

    def confirm(self):
        message = '下次正常启动时使用本机项目直连设置。'
        draft = self.values()
        if self.enabled.isChecked():
            group = '全群' if draft['members'] == ['*'] else '、'.join(draft['members'])
            message = f"可信电脑 {len(draft['peers'])} 台；群成员：{group}。"
            readers = [p['instance_id'] for p in draft['peers'] if p['host_inventory']]
            if readers:
                message += '\n允许查询本机网卡和串口的对端：' + '、'.join(readers)
            if draft['group_inventory']:
                message += '\n上述群成员可查询本机网卡和串口。'
            if draft['private_enabled']:
                message += f"\n允许 {len(draft['private_members'])} 名飞书私聊成员访问 {len(draft['private_projects'])} 个本机项目。"
                if draft['private_inventory']:
                    message += '\n上述私聊成员可查询本机网卡和串口。'
        message += '\n可为各自会话选择完全访问的群成员：' + ('、'.join(draft['full_group_members']) or '无')
        if draft['device_rules']:
            message += '\n允许成员读取以下本机资源：\n' + draft['device_rules']
        if draft['temporary_group_members'] or draft['temporary_private_members']:
            message += '\n允许逐次指定本机 COM 或直连子网内一台样机进行只读连接：'
            message += '群 ' + ('、'.join(draft['temporary_group_members']) or '无')
            if self.kind == 'feishu':
                message += '；私聊 ' + ('、'.join(draft['temporary_private_members']) or '无')
        for peer in draft['peers']:
            if self.enabled.isChecked() and peer['read_endpoints']:
                message += '\n' + peer['instance_id'] + ' 可读取 ' + '、'.join(peer['read_endpoints'])
            if self.enabled.isChecked() and peer['temporary_devices']:
                message += '\n' + peer['instance_id'] + ' 可逐次指定本机临时设备进行只读连接。'
        if self.kind == 'feishu':
            message += '\n可为各自会话选择完全访问的私聊成员：' + ('、'.join(draft['full_private_members']) or '无')
        answer = QMessageBox.question(self, '确认测试电脑和授权范围',
            message + '\n是否保存？Qt 设置在下次正常启动时生效，命令行和环境变量配置优先。',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self.accept()

    def values(self):
        data = {key: edit.text().strip() for key, edit in self.fields.items()}
        for key in ('members', 'channels', 'capabilities', 'private_members', 'full_group_members', 'full_private_members',
                    'temporary_group_members', 'temporary_private_members'):
            data[key] = [v.strip() for v in data.get(key, '').replace('，', ',').split(',') if v.strip()]
        if not self.temporary.isChecked():
            data.update(temporary_group_members=[], temporary_private_members=[])
        peers = []
        for row in range(self.table.rowCount()):
            values = [self.table.item(row, col).text().strip() for col in range(3)]
            peers.append(dict(instance_id=values[0], host=values[1], port=values[2],
                              host_inventory=self.table.cellWidget(row, 5).isChecked(),
                              temporary_devices=self.table.cellWidget(row, 7).isChecked(),
                              read_endpoints=[s.strip() for s in self.table.cellWidget(row, 6).text().replace('，', ',').split(',') if s.strip()],
                              tls=self.table.cellWidget(row, 3).isChecked(), key=self.table.cellWidget(row, 4).text()))
        projects = [self.projects.item(i) for i in range(self.projects.count())]
        return dict(data, peers=peers, enabled=self.enabled.isChecked(), vpn=self.vpn.isChecked(), device_rules=self.device_rules.toPlainText().strip(),
                    group_inventory=self.group_inventory.isChecked(), private_inventory=self.private_inventory.isChecked(),
                    private_enabled=self.private.isChecked(), private_projects=[p.data(Qt.ItemDataRole.UserRole)
                        for p in projects if p.checkState() == Qt.CheckState.Checked])
