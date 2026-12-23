"""Show original host inventory, active workspace leases and project bindings."""
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from src.ui.qt.blocker_review import FeedbackText
from src.models.ai_session_scope import dut_label
from src.models.qt_device_inventory import inventory_lease_labels
from src.models.project_profile import adb_serial_from_key
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.theme import button


RESOURCE_TYPES = {'serial': '串口 / 电源口', 'power-channel': '程控电源通道', 'adapter': '网卡', 'dut': 'DUT', 'olt': 'OLT',
                  'source-ip': '本机源 IP', 'pon': 'PON', 'wifi': 'WiFi', 'tftp': 'TFTP', 'adb': 'ADB'}
LEASE_STATES = {'held': '已持有', 'unresolved': '受保护', 'registered': '已登记'}


def _table(key, keys, columns, flexible):
    table = QTableWidget(0, len(columns))
    table.setHorizontalHeaderLabels(columns)
    table.setAlternatingRowColors(True)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.verticalHeader().hide()
    table.column_widths = resizable_columns(table, 'devices/' + key, keys, stretch=flexible,
                                            content=[i for i in range(len(columns)) if i not in flexible])
    table.row_ids = ()
    return table


def _replace_rows(table, rows, identifiers):
    identifiers = tuple(identifiers)
    prior = table.row_ids
    selection = table.selectionModel()
    current = table.currentIndex()
    current_id = prior[current.row()] if current.isValid() and current.row() < len(prior) else None
    selected = {prior[i.row()] for i in selection.selectedRows()} if prior != identifiers else set()
    changed = table.rowCount() != len(rows)
    table.setRowCount(len(rows))
    for number, row in enumerate(rows):
        for column, value in enumerate(row):
            current = table.item(number, column)
            if current is None:
                current = QTableWidgetItem()
                table.setItem(number, column, current)
            if current.text() != value:
                current.setText(value)
                current.setToolTip(value)
                changed = True
    if prior != identifiers:
        selection.clear()
        for number, identifier in enumerate(identifiers):
            index = table.model().index(number, 0)
            if identifier in selected:
                selection.select(index, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
            if identifier == current_id:
                selection.setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)
        table.row_ids = identifiers
    if changed:
        table.column_widths.refresh_defaults()


def _read_status(values, last_read, failed):
    if last_read is None:
        return '读取失败，暂无候选' if failed else '尚未读取'
    stamp = last_read.strftime('%H:%M:%S')
    return (f'读取失败，保留 {stamp} 的 {len(values)} 条记录' if failed
            else f'{len(values)} 条 · 上次读取 {stamp}')


class DeviceInventoryDialog(QDialog):
    def __init__(self, parent, refresh):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle('DUTPilot · 设备管理')
        available = self.screen().availableGeometry()
        self.resize(min(1040, int(available.width() * .94)), min(600, int(available.height() * .90)))
        outer = QVBoxLayout(self)
        bar = ModuleHeader(self, 'devices', '设备管理')
        header = bar.actions
        self.refresh_button = button('刷新串口/网卡', refresh)
        header.addWidget(self.refresh_button)
        outer.addWidget(bar)

        self.tabs = QTabWidget()
        self.adapters = _table('adapters', ('name', 'state', 'guid', 'lease'),
                               ('网卡名称', '状态', '接口 GUID', '工作区活动租约'), (0, 2, 3))
        self.ports = _table('serial', ('port', 'lease'), ('串口', '工作区活动租约'), (1,))
        self.bindings = _table('channels', ('project', 'channel', 'selection', 'adapter', 'serial', 'power', 'source'),
                               ('项目', '样机', '通道选择', '网卡', '样机 COM', '程控电源输出', '配置来源'), (0, 3, 5, 6))
        self.adapter_status = self._add_tab('网卡', self.adapters)
        self.port_status = self._add_tab('串口', self.ports)
        self.binding_status = self._add_tab('项目通道', self.bindings)
        self.resource_table = _table('protection', ('state', 'kind', 'resource', 'project', 'project_id', 'owner'),
                                     ('保护状态', '资源类型', '资源标识', '项目', '项目 ID', 'Job / 持有者'),
                                     (2, 3, 4, 5))
        self.resource_table.setAccessibleName('工作区资源占用与保护明细')
        self.resource_status = self._add_tab('资源保护', self.resource_table)
        outer.addWidget(self.tabs, 1)
        self.lease_status = FeedbackText()
        outer.addWidget(self.lease_status)
        self._prior = None

    def _add_tab(self, title, table):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        status = FeedbackText()
        layout.addWidget(status)
        layout.addWidget(table, 1)
        self.tabs.addTab(panel, title)
        return status

    def update_inventory(self, inventory, leases, projects, refreshing):
        self.refresh_button.setEnabled(not refreshing)
        self.refresh_button.setText('正在读取…' if refreshing else '刷新串口/网卡')
        stamp = leases.sampled_at.strftime('%H:%M:%S') if leases.sampled_at else '尚未采样'
        unavailable = leases.protection_unavailable or leases.read_failed
        if unavailable:
            time_text = '上次成功采样 ' + stamp if leases.sampled_at else stamp
            self.lease_status.setText(f'工作区租约状态不可用 · {time_text}', state='warning')
        else:
            self.lease_status.setText(f'工作区活动租约 · {stamp}')
        unavailable_projects = tuple(p.name for p in projects if p.saved_channel_bindings is None)
        bound_channels = [(project, channel) for project in projects for channel in (project.saved_channel_bindings or ())]
        binding_ids = tuple((project.project_id, channel.number) for project, channel in bound_channels)
        bindings = tuple((project.name, dut_label(channel.number), '已选' if channel.enabled else '未选',
                          channel.vlan or '—', channel.port or '—',
                          '—' if project.project_type == 'service_aging' or not channel.enabled
                          else channel.power_output or '未配置', '已保存项目配置')
                         for project, channel in bound_channels)
        snapshot = (binding_ids, inventory, leases.entries, leases.power_frame_ports, unavailable,
                    leases.sampled_at is not None, bindings, len(projects), unavailable_projects)
        if snapshot == self._prior:
            return
        self._prior = snapshot
        adapter_labels, port_labels = inventory_lease_labels(leases, inventory.adapters, inventory.ports)
        adapters = [(row.alias, row.status or '未报告', row.interface_guid or '—', lease)
                    for row, lease in zip(inventory.adapters, adapter_labels)]
        ports = list(zip(inventory.ports, port_labels))
        _replace_rows(self.adapters, adapters, (row.interface_guid or row.alias for row in inventory.adapters))
        _replace_rows(self.ports, ports, inventory.ports)
        _replace_rows(self.bindings, bindings, binding_ids)
        self._show_resource_details(leases)
        self.adapter_status.setText(_read_status(adapters, inventory.adapters_at, inventory.adapters_failed),
                                  state='error' if inventory.adapters_failed else 'info')
        self.port_status.setText(_read_status(ports, inventory.ports_at, inventory.ports_failed),
                                  state='error' if inventory.ports_failed else 'info')
        status = f'{len(projects)} 个打开的项目 · {len(bindings)} 条通道记录'
        if unavailable_projects:
            status += ' · 已保存配置待核对：' + '、'.join(unavailable_projects)
        self.binding_status.setText(status, state='warning' if unavailable_projects else 'info')

    def focus_resource(self, key):
        from src.ui.qt.blocker_review import focus_widget
        if key == 'adapter:':
            return focus_widget(self.adapters)
        for row in range(self.resource_table.rowCount()):
            item = self.resource_table.item(row, 2)
            if key and item is not None and (item.text() == key or item.text().endswith(' · ' + key)):
                focus_widget(self.resource_table)
                self.resource_table.selectRow(row)
                self.resource_table.scrollToItem(item)
                return True
        focus_widget(self.resource_table)
        return not key

    def _show_resource_details(self, leases):
        entries = leases.entries
        if leases.protection_unavailable or leases.read_failed:
            summary = ('资源保护不可用，保留上次采样记录' if leases.sampled_at else
                       '资源保护不可用，暂无成功采样')
        elif leases.sampled_at is None:
            summary = '尚未采样工作区资源保护'
        elif entries:
            held = sum(entry.state == 'held' for entry in entries)
            unresolved = sum(entry.state == 'unresolved' for entry in entries)
            registered = sum(entry.state == 'registered' for entry in entries)
            summary = f'已持有 {held} 条 · 受保护 {unresolved} 条' + (f' · 已登记 {registered} 条' if registered else '')
        else:
            summary = '本次采样没有活动租约或保护记录'
        self.resource_status.setText(summary,
                                     state='warning' if leases.protection_unavailable or leases.read_failed else 'info')
        details = []
        for entry in entries:
            kind = entry.resource_key.partition(':')[0]
            identifier = entry.resource_key or '未记录'
            if kind == 'adb':
                serial = adb_serial_from_key(entry.resource_key)
                if serial is not None:
                    identifier = f'{serial} · {entry.resource_key}'
            details.append((LEASE_STATES.get(entry.state, '未知'), RESOURCE_TYPES.get(kind, kind or '未记录'),
                            identifier, entry.project_name or '未记录',
                            entry.project_id or '未记录', entry.owner_id or '未记录'))
        _replace_rows(self.resource_table, details, ((e.resource_key, e.project_id, e.owner_id) for e in entries))
