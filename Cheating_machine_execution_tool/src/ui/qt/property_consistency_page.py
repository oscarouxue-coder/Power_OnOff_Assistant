"""Local editor and history for device property checks."""
from collections import Counter
from copy import deepcopy
from datetime import datetime
import uuid

from PySide6.QtCore import QPoint, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QHBoxLayout, QLayout, QLineEdit, QListWidget, QListWidgetItem, QMenu,
    QPlainTextEdit, QScrollArea, QSpinBox, QSplitter, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.command_expectation_table import DutExpectationTable
from src.ui.qt.layout_preferences import SplitterLayout
from src.models.command_checks import (MAX_CONDITIONS, MAX_ITEMS, RULES as COMMAND_RULES,
                                       describe, has_dut_expectations, validate_item as validate_command_item)
from src.models.property_consistency import (ACTIONS, PROPERTY_RETRY_COUNT_DEFAULT, PROPERTY_RETRY_COUNT_MAX,
    PROPERTY_RETRY_COUNT_MIN, SOURCES, TEMPLATES, capture_item, defaults as property_defaults,
    simplify_rules, template_item, validate_item)
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.showcase_components import configure_password_field
from src.ui.qt.theme import DANGER, SUCCESS, V13_PALETTE, WARNING, button, label


SOURCE_NAMES = dict(zip(SOURCES, ('首次有效检测值', '逐 DUT 手动期望值', '已保存的可信参考', '挂测前手动采集值')))
ACTION_NAMES = dict(zip(ACTIONS, ('记录', '告警', '标记属性项失败')))
STATE_NAMES = {'DISABLED': '已关闭', 'PENDING_BASELINE': '待基准', 'BASELINE_CAPTURED': '已建立基准',
               'PASS': '一致', 'MISMATCH': '不一致', 'UNKNOWN': '未知', 'SKIPPED': '跳过', 'CANCELLED': '已取消'}
STATE_COLORS = {'PASS': SUCCESS, 'MISMATCH': DANGER, 'UNKNOWN': WARNING, 'PENDING_BASELINE': WARNING}
CUSTOM_QUERY = 'custom_query'
RETRY_COUNT_LABEL = '重试次数'
QUERY_CATEGORIES = {
    'MAC 地址': ('lan_mac', 'wan_mac', 'wifi_bssid'),
    '设备信息': ('serial_number', 'software_version', 'hardware_version'),
    'WAN 配置': ('wan_service',),
    '自定义命令': (CUSTOM_QUERY,),
}
SELECTOR_LABELS = {'lan_mac': 'LAN 接口', 'wan_mac': 'WAN 连接名', 'wifi_bssid': '频段 / 实例',
                   'wan_service': 'WAN 连接名'}
REASONS = {'timeout': '查询超时', 'connection_failed': '连接失败', 'protocol_error': '协议响应异常',
           'telnet_settings_invalid': '请核对已保存的 Telnet 登录设置', 'telnet_login_failed': 'Telnet 登录失败',
           'telnet_post_login_unsupported': '属性检测不支持该 Telnet 登录后命令',
           'telnet_permission_denied': 'Telnet 查询权限不足', 'telnet_command_failed': 'Telnet 只读查询失败',
           'telnet_service_missing': 'DUT 缺少属性查询服务', 'telnet_path_forbidden': '属性查询路径未获准',
           'window_expired': '检测窗口已过', 'window_closed': '检测窗口已关闭',
           'window_too_short': '既有等待时间不足', 'no_final_cycle_window': '末轮无附加查询窗口',
           'power_only_no_readiness': '仅上下电，缺少就绪证据', 'device_not_ready': '设备未就绪',
           'binding_unverified': '无法核实当前网卡', 'binding_changed': '网卡身份已变化',
           'binding_missing': '缺少通道映射', 'lease_missing': '缺少适用的网卡租约',
           'stop_requested': '任务停止', 'resource_busy': '采集资源忙', 'schedule_gap': '错过计划周期',
           'management_target_mismatch': '管理地址与原测试目标不同', 'invalid_value': '属性值无效',
           'field_missing': '设备未返回字段', 'unsupported': '查询未支持',
           'credentials_unconfigured': '未保存属性一致性检测 UBUS 登录凭据', 'baseline_missing': '缺少适用基准',
           'baseline_invalid': '基准值无效', 'baseline_identity_changed': '基准身份已变化',
           'historical_baseline_mismatch': '历史基准与当前设备或配置不匹配'}


def _choice(options, value):
    widget = QComboBox()
    for key, text in options.items():
        widget.addItem(text, key)
    widget.setCurrentIndex(max(0, widget.findData(value)))
    return widget


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.verticalHeader().hide()
    table.setMinimumHeight(210)
    return table


def _cell(table, row, column, value):
    item = QTableWidgetItem(str(value) if value is not None else '—')
    item.setToolTip(item.text())
    table.setItem(row, column, item)
    return item


def _scope_dut_label(names, inactive_dut_ids, key):
    name = names.get(key, '已移除的 DUT')
    return f'{name}（通道未启用）' if key in inactive_dut_ids else name


def _display_time(value):
    return datetime.fromisoformat(value).astimezone().strftime('%m-%d %H:%M:%S') if value else None


class TestItemsPage(QWidget):
    edited = Signal()
    defaults_load_requested = Signal()
    defaults_save_requested = Signal()
    history_requested = Signal(object)
    export_requested = Signal(str)
    capture_requested = Signal()
    confirm_capture_requested = Signal()

    def __init__(self, value, duts, history, error, commands, parent=None, *, baselines=None, project_name='', project_test_type='',
                 inactive_dut_ids=frozenset(), embedded=False, initial_retry_count=PROPERTY_RETRY_COUNT_DEFAULT):
        super().__init__(parent)
        self.value = simplify_rules(value) if value is not None else None
        self.embedded_retry_count = initial_retry_count if embedded else None
        self.commands = deepcopy(commands)
        self.embedded = embedded
        self.duts = duts
        self.inactive_dut_ids = inactive_dut_ids
        self.project_test_type = project_test_type
        self.history_before = None
        self.editor = None
        self.capture_view = None
        self.capture_values = {}
        self.latest_by_item_dut = {}
        self.captures_by_batch_item_dut = {}
        self.overview_error = history.get('error', '')
        self.saved_baselines = baselines or {}
        self.visible_items = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if error:
            warning = label(error, 'muted')
            warning.setWordWrap(True)
            layout.addWidget(warning)
        headers = ('检测名称', '查询模板 / 命令', '判断规则', '适用 DUT',
                   '基准 / 重试次数' if value is not None else RETRY_COUNT_LABEL)
        self.items = _table((*headers, '最新结果') if value is not None else headers)
        item_columns = ('name', 'query', 'rule', 'scope')
        if value is None:
            resizable_columns(self.items, 'test-items/list', (*item_columns, 'retries'), variant='commands',
                              widths=(132, 182, 145, 105, 0), stretch=(2, 4), sortable=False)
        else:
            resizable_columns(self.items, 'test-items/list', (*item_columns, 'baseline', 'result'), variant='combined',
                              widths=(114, 146, 100, 88, 156, 0), stretch=(2, 5), sortable=False)
        self.items.cellDoubleClicked.connect(lambda row, _: self.edit_item(row))
        actions = QHBoxLayout()
        self.add_item_button = button('添加检测项', lambda: self.edit_item())
        actions.addWidget(self.add_item_button)
        actions.addStretch()
        self.actions = actions
        layout.addLayout(actions)
        self.items_splitter = splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(12)
        splitter.addWidget(self.items)
        # Reserve the space released by an upward drag without shrinking the page.
        self.items_blank = QWidget()
        splitter.addWidget(self.items_blank)
        if not embedded:
            self.items_blank.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.items_blank.customContextMenuRequested.connect(self._blank_context_menu)
        splitter.setStretchFactor(0, 1)
        splitter.setSizes((1, 0))
        handle = splitter.handle(1)
        grip = QWidget(handle)
        grip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        grip.setFixedSize(44, 4)
        grip.setStyleSheet(f'background: {V13_PALETTE.disabled}; border-radius: 2px;')
        handle_layout = QHBoxLayout(handle)
        handle_layout.setContentsMargins(0, 0, 0, 0)
        handle_layout.addWidget(grip, alignment=Qt.AlignmentFlag.AlignCenter)
        handle.setToolTip('拖动调整检测项表格高度')
        handle.setAccessibleName('检测项表格高度调节条')
        SplitterLayout(splitter, 'test-items/wizard' if embedded else 'test-items/configuration')
        layout.addWidget(splitter, 1)
        self.items.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.items.customContextMenuRequested.connect(self._context_menu)
        self.records = QDialog(self)
        self.records.setWindowTitle(f'属性记录 · {project_name}' if project_name else '属性记录')
        available = self.screen().availableGeometry()
        self.records.resize(min(1050, available.width()), min(555, available.height()))
        records_layout = QVBoxLayout(self.records)
        filters = QHBoxLayout()
        self.history_item = _choice({'': '全部检测项'}, '')
        self.history_item.setAccessibleName('检测项')
        filters.addWidget(self.history_item)
        self.history_dut = _choice(dict([('', '全部 DUT'), *duts]), '')
        self.history_dut.setAccessibleName('DUT')
        filters.addWidget(self.history_dut)
        filters.addStretch()
        records_layout.addLayout(filters)
        self.record_tabs = QTabWidget()
        records_layout.addWidget(self.record_tabs, 1)

        baseline_page = QWidget()
        baseline_layout = QVBoxLayout(baseline_page)
        self.baseline_feedback = FeedbackText()
        capture_actions = QHBoxLayout()
        capture_actions.addWidget(self.baseline_feedback, 1)
        self.confirm_capture_button = button('确认基准', self.confirm_capture_requested.emit, 'primary')
        self.confirm_capture_button.hide()
        capture_actions.addWidget(self.confirm_capture_button)
        baseline_layout.addLayout(capture_actions)
        self.baseline_table = _table(('DUT', '检测项', '基准值', '采集时间', '状态', '原因'))
        resizable_columns(self.baseline_table, 'test-items/baselines',
                          ('dut', 'item', 'value', 'captured-at', 'status', 'reason'),
                          widths=(82, 138, 175, 135, 150, 0), stretch=(5,), sortable=False)
        baseline_layout.addWidget(self.baseline_table)
        self.record_tabs.addTab(baseline_page, '当前基准')

        self.history_page = QWidget()
        history_layout = QVBoxLayout(self.history_page)
        self.summary = FeedbackText()
        history_layout.addWidget(self.summary)
        self.history = _table(('DUT', '检测项', '结果', '期望', '实际', '基准来源', '基准时间', '完成时间', '原因', '批次'))
        resizable_columns(self.history, 'test-items/history',
                          ('dut', 'item', 'result', 'expected', 'actual', 'source', 'baseline-time', 'finish-time',
                           'reason', 'batch'),
                          widths=(66, 114, 88, 160, 160, 126, 112, 112, 136, 0), stretch=(9,), sortable=False)
        history_layout.addWidget(self.history)
        history_actions = QHBoxLayout()
        self.latest_history = button('最新记录', lambda: self.request_history())
        history_actions.addWidget(self.latest_history)
        self.next_page = button('更早记录', self._next_history)
        history_actions.addWidget(self.next_page)
        self.export_history = button('导出项目属性记录', self._choose_export)
        history_actions.addWidget(self.export_history)
        history_actions.addStretch()
        close_records = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_records.button(QDialogButtonBox.StandardButton.Close).setText('关闭')
        close_records.rejected.connect(self.records.reject)
        history_layout.addLayout(history_actions)
        self.record_tabs.addTab(self.history_page, '检测记录')
        records_layout.addWidget(close_records)
        self.record_tabs.setCurrentWidget(self.history_page)
        self.record_tabs.currentChanged.connect(self._record_selection_changed)
        self.history_item.currentIndexChanged.connect(self._record_selection_changed)
        self.history_dut.currentIndexChanged.connect(self._record_selection_changed)
        self.set_history(history)
        if 'overview' not in history:
            self._show_items()

    def _context_menu(self, point: QPoint):
        row = self.items.indexAt(point).row()
        if row < 0 and self.embedded:
            return
        menu = QMenu(self)
        item_id = ''
        if row >= 0:
            kind, index = self.visible_items[row]
            self.items.selectRow(row)
            menu.addAction('编辑选中项', lambda: self.edit_item(row))
            copy_action = menu.addAction('复制选中项', self.copy_item)
            copy_action.setEnabled(self._can_add(kind))
            menu.addAction('删除选中项', self.delete_item)
            if kind == 'command':
                if row > 0:
                    menu.addAction('上移命令', lambda: self._move_command(row, -1))
                if row + 1 < len(self.visible_items) and self.visible_items[row + 1][0] == 'command':
                    menu.addAction('下移命令', lambda: self._move_command(row, 1))
            else:
                item_id = self.value['items'][index]['id']
        else:
            self._add_default_actions(menu)
        self._add_property_actions(menu, item_id)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.items.viewport().mapToGlobal(point))

    def _blank_context_menu(self, point):
        menu = QMenu(self)
        self._add_default_actions(menu)
        self._add_property_actions(menu)
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.items_blank.mapToGlobal(point))

    def _add_property_actions(self, menu, item_id=''):
        if self.value is not None and not self.embedded:
            menu.addSeparator()
            if item_id:
                menu.addAction('获取基准值', self.capture_requested.emit)
            menu.addAction('查看属性记录…', lambda: self.show_records(item_id))

    def _add_default_actions(self, menu):
        load = menu.addAction('加载默认检查项', self.defaults_load_requested.emit)
        save = menu.addAction('保存为默认检查项', self.defaults_save_requested.emit)
        load.setEnabled(self.value is not None)
        save.setEnabled(self.value is not None and bool(self.visible_items))

    def apply_default_items(self, items):
        self.commands['items'] = items['command_items']
        self.value['items'] = items['property_items']
        self.value['enabled'] = bool(items['property_items'])
        self.capture_view = None
        self.capture_values.clear()
        self.items.setCurrentCell(-1, -1)
        self._show_items()
        self.edited.emit()

    def _move_command(self, row, offset):
        _, index = self.visible_items[row]
        _, destination = self.visible_items[row + offset]
        rows = self.commands['items']
        rows[index], rows[destination] = rows[destination], rows[index]
        self._show_items()
        self.items.selectRow(row + offset)
        self.edited.emit()

    def values(self):
        if self.embedded_retry_count is not None:
            return dict(property_defaults(include_templates=False), retry_count=self.embedded_retry_count)
        return simplify_rules(self.value) if self.value is not None else None

    @property
    def retry_count(self):
        if self.value is not None:
            return self.value.get('retry_count', PROPERTY_RETRY_COUNT_DEFAULT)
        return self.embedded_retry_count

    def _can_add(self, kind):
        if kind == 'command':
            return len(self.commands['items']) < MAX_ITEMS
        return self.value is not None and len(self.value['items']) < 40

    def _show_items(self):
        commands = self.commands['items']
        properties = self.value['items'] if self.value else ()
        self.add_item_button.setEnabled(self._can_add('command') or self._can_add('property'))
        selected = self.items.currentRow()
        selected_item = self.visible_items[selected] if 0 <= selected < len(self.visible_items) else None
        self.visible_items = [(kind, index) for kind, items in (('command', commands), ('property', properties))
                              for index, item in enumerate(items) if item['enabled']]
        self.items.setRowCount(len(self.visible_items))
        self.items.clearSelection()
        self.items.setCurrentCell(-1, -1)
        names = dict(self.duts)
        retry_count = self.retry_count
        for position, (kind, index) in enumerate(self.visible_items):
            row = commands[index] if kind == 'command' else properties[index]
            dut_names = ', '.join(_scope_dut_label(names, self.inactive_dut_ids, key)
                                  for key in row.get('dut_ids', ()))
            if kind == 'command':
                if has_dut_expectations(row) and not row.get('dut_ids'):
                    dut_names = '待配置'
                self._show_row(position, row['name'], row['command'], describe(row),
                               dut_names or '全部 DUT', f'{retry_count} 次' if retry_count is not None else '—')
                if self.value is not None:
                    _cell(self.items, position, 5, '待配置' if dut_names == '待配置' else None)
            else:
                template = TEMPLATES[row['template']][0]
                if row['template'] == 'wifi_bssid' and row['selector'].startswith('6G/'):
                    template += ' · 未支持'
                self._show_row(position, row['label'], template, '精确一致', dut_names or '全部 DUT')
                self._show_property_overview(position, row)
        if selected_item in self.visible_items:
            self.items.selectRow(self.visible_items.index(selected_item))

    def _show_property_overview(self, position, item):
        dut_ids = [key for key, _ in self.duts if key not in self.inactive_dut_ids
                   and (not item['dut_ids'] or key in item['dut_ids'])]
        if not dut_ids:
            _cell(self.items, position, 4, None)
            _cell(self.items, position, 5, '无适用的已启用 DUT')
            return
        item_id = item['id']
        previews = self.capture_values if self._awaiting_confirmation() else {}
        baselines = [self.captures_by_batch_item_dut.get((item['history_run'], item_id, dut)) for dut in dut_ids]
        results = [self.latest_by_item_dut.get((item_id, dut)) for dut in dut_ids]
        preview_values = [previews.get((item_id, dut)) for dut in dut_ids]
        if len(dut_ids) == 1:
            baseline, result, preview = baselines[0], results[0], preview_values[0]
            base = f'待确认 · {preview}' if preview is not None else baseline if baseline is not None else '待采集'
            state = result['state'] if result else ''
            status = STATE_NAMES[state] if result else '未检测'
            if result and result['actual'] is not None:
                status += f" · {result['actual']}"
        else:
            recorded = sum(value is not None for value in baselines)
            to_confirm = sum(value is not None for value in preview_values)
            base = (f'待确认 {to_confirm}/{len(dut_ids)}' if to_confirm else
                    f'已采集 {recorded}/{len(dut_ids)}' if recorded else '待采集')
            counts = Counter(result['state'] if result else '' for result in results)
            status = ' · '.join(f'{name} {counts[key]}' for key, name in (*STATE_NAMES.items(), ('', '未检测'))
                                if counts[key])
            state = next((key for key in ('MISMATCH', 'UNKNOWN', 'PENDING_BASELINE', 'PASS') if counts[key]), '')
        baseline_cell = _cell(self.items, position, 4, base)
        baseline_cell.setToolTip(f"{SOURCE_NAMES['pretest_capture']} · {base}")
        result_cell = _cell(self.items, position, 5, status)
        if self.overview_error and not self._awaiting_confirmation():
            baseline_cell.setText('—')
            baseline_cell.setToolTip(self.overview_error)
            result_cell.setText('记录暂不可用')
            result_cell.setToolTip(self.overview_error)
        if state in STATE_COLORS:
            result_cell.setForeground(QColor(STATE_COLORS[state]))

    def _show_row(self, index, *fields):
        for column, value in enumerate(fields):
            _cell(self.items, index, column, value)

    def edit_item(self, index=None, *, settings_error='', copying=False):
        if index == -1 or self.editor is not None:
            return
        commands = self.commands['items']
        properties = self.value['items'] if self.value is not None else []
        command_item = property_item = None
        source = self.visible_items[index] if index is not None else None
        adding = copying or (source is None and not settings_error)
        if source is not None:
            kind, source_index = source
            if copying and not self._can_add(kind):
                return
            if kind == 'command':
                command_item = commands[source_index]
            else:
                property_item = properties[source_index]
                if copying:
                    property_item = dict(property_item, id=uuid.uuid4().hex, history_run='')
        elif adding:
            if self._can_add('property'):
                property_item = capture_item(template_item('lan_mac', uuid.uuid4().hex))
            if self._can_add('command'):
                command_item = dict(name='', enabled=True, command='', attempts=PROPERTY_RETRY_COUNT_DEFAULT,
                                    conditions=[dict(rule='contains', expected='')])
            if command_item is None and property_item is None:
                return
        editor = TestItemDialog(self.duts, self, property_item=property_item, command_item=command_item,
                                adding=adding, settings=self.value, project_test_type=self.project_test_type,
                                settings_error=settings_error,
                                inactive_dut_ids=self.inactive_dut_ids, retry_count=self.retry_count)
        self.editor = editor

        def saved():
            changed = False
            if editor.settings_result is not None and self.value is not None:
                changed = any(self.value.get(key) != value for key, value in editor.settings_result.items())
                self.value.update(editor.settings_result)
            if self.embedded_retry_count is not None:
                retry_count = editor.retry_count.value()
                changed = retry_count != self.embedded_retry_count
                self.embedded_retry_count = retry_count
            target = source
            if editor.result_value is not None:
                rows = commands if editor.query_template() == CUSTOM_QUERY else properties
                if adding:
                    position = source[1] + 1 if copying and rows is commands else len(rows)
                    rows.insert(position, editor.result_value)
                    target = ('command' if rows is commands else 'property', position)
                else:
                    rows[target[1]] = editor.result_value
                changed = True
            if changed:
                self._show_items()
                if target in self.visible_items:
                    self.items.selectRow(self.visible_items.index(target))
                self.edited.emit()
        editor.accepted.connect(saved)
        editor.finished.connect(lambda _: setattr(self, 'editor', None))
        editor.open()
        if settings_error and editor.settings is not None:
            editor.settings.focus_login()

    def copy_item(self):
        self.edit_item(self.items.currentRow(), copying=True)

    def delete_item(self):
        row = self.items.currentRow()
        if row < 0:
            return
        kind, index = self.visible_items[row]
        if kind == 'command':
            del self.commands['items'][index]
        else:
            del self.value['items'][index]
        self._show_items()
        self.edited.emit()

    def _next_history(self):
        if self.history_before:
            self.request_history(self.history_before)

    def show_records(self, item_id='', *, baseline=False):
        items = {'': '全部检测项'}
        for rows in (self.latest_by_item_dut.values(), self.saved_baselines.get('rows', ()),
                     (self.capture_view or {}).get('rows', ())):
            items.update((row['item_id'], row['label']) for row in rows)
        if self.value is not None:
            items.update((item['id'], item['label']) for item in self.value['items'])
        with QSignalBlocker(self.history_item), QSignalBlocker(self.history_dut), QSignalBlocker(self.record_tabs):
            self.history_item.clear()
            for key, name in items.items():
                self.history_item.addItem(name, key)
            self.history_item.setCurrentIndex(max(0, self.history_item.findData(item_id)))
            self.history_dut.setCurrentIndex(0)
            self.record_tabs.setCurrentIndex(0 if baseline else 1)
        self._record_selection_changed()
        if not self.records.isVisible():
            self.records.open()

    def _record_selection_changed(self):
        if self.record_tabs.currentWidget() is self.history_page:
            self.request_history()
        else:
            self._render_baselines()

    def request_history(self, before=None):
        values = dict(dut=self.history_dut.currentData(), item=self.history_item.currentData(), checks_only=True)
        if before is not None:
            values['before'] = before
        else:
            self.history.setRowCount(0)
            values['include_overview'] = True
        self.history_before = None
        self.next_page.setEnabled(False)
        self.summary.setText('正在读取属性记录', state='running')
        self.history_requested.emit(values)

    def _choose_export(self):
        path, _ = QFileDialog.getSaveFileName(self.records, '导出项目属性记录', '属性一致性检测.csv',
            'CSV (*.csv)', options=QFileDialog.Option.DontUseNativeDialog)
        if path:
            self.export_requested.emit(path)

    def set_history(self, payload):
        if 'overview' in payload and not self._awaiting_confirmation():
            self.overview_error = ''
            self.latest_by_item_dut.clear()
            self.captures_by_batch_item_dut.clear()
            for row in payload['overview']:
                key = (row['item_id'], row['dut_id'])
                if row['slot'] == 'pretest_capture':
                    self.captures_by_batch_item_dut[(row['run_id'], *key)] = row['expected']
                else:
                    self.latest_by_item_dut[key] = row
            self._show_items()
        selection = (self.history_item.currentData(), self.history_dut.currentData())
        if self.record_tabs.currentWidget() is not self.history_page or tuple(payload.get('selection', selection)) != selection:
            return
        self.history_before = payload.get('before')
        self.next_page.setEnabled(bool(self.history_before))
        counts = payload.get('counts', {})
        passed, mismatched = counts.get('PASS', 0), counts.get('MISMATCH', 0)
        compared = passed + mismatched
        attempted = payload.get('attempted', 0)
        def rate(numerator, denominator):
            return f'{numerator / denominator:.1%}' if denominator else 'N/A'
        rows = payload.get('rows', ())
        statistics = ' · '.join((
            '比较成功 ' + rate(compared, attempted), '一致率 ' + rate(passed, compared),
            *(f'{text} {counts[state]}' for state, text in STATE_NAMES.items() if state in counts)))
        self.summary.setText(payload.get('error') or (statistics if rows else '暂无检测记录'),
                             state='error' if payload.get('error') else 'warning' if mismatched else 'info')
        self.history.setRowCount(len(rows))
        for index, row in enumerate(rows):
            reason = row['reason']
            values = (row['dut'], row['label'], STATE_NAMES[row['state']], row['expected'], row['actual'],
                      SOURCE_NAMES[row['baseline_source']], _display_time(row.get('baseline_at')),
                      _display_time(row['finished_at']), REASONS.get(reason, reason), row['run_id'])
            for column, value in enumerate(values):
                cell = _cell(self.history, index, column, value)
                if column == 2 and row['state'] in STATE_COLORS:
                    cell.setForeground(QColor(STATE_COLORS[row['state']]))
                if column in (6, 7):
                    when = row.get('baseline_at') if column == 6 else row['finished_at']
                    if when:
                        cell.setToolTip(when)

    def set_capture_view(self, view):
        if view is None or view == self.capture_view:
            return
        self.capture_view = view
        if view['active']:
            self._render_baselines()
            return
        self.capture_values = {(row['item_id'], row['dut_id']): row['actual']
                               for row in view['rows'] if row['state'] == 'BASELINE_CAPTURED'}
        if self._awaiting_confirmation():
            self.overview_error = ''
            self.latest_by_item_dut.clear()
            self.captures_by_batch_item_dut.clear()
            self.saved_baselines = {
                'rows': [dict(row, value=None, captured_at=None, available=False)
                         for row in self.saved_baselines.get('rows', ())]
            }
            self.show_records(baseline=True)
        else:
            self._render_baselines()
        self._show_items()

    def _awaiting_confirmation(self):
        view = self.capture_view
        return bool(view and not view['active'] and view['state'] == 'succeeded' and not view['confirmed'])

    def _render_baselines(self):
        view = self.capture_view
        awaiting = self._awaiting_confirmation()
        self.confirm_capture_button.setVisible(awaiting)
        rows = []
        if view and not view['active'] and view['state'] == 'succeeded':
            status = '待确认' if awaiting else '待保存'
            rows.extend((row, row['actual'], row['finished_at'], status, '', WARNING) for row in view['rows'])
            message = ('采集成功，旧属性历史已清空，请核对并确认基准' if awaiting
                       else '基准已确认，保存项目配置后生效')
            feedback_state = 'warning'
        else:
            message = self.saved_baselines.get('error', '')
            feedback_state = 'error' if message else 'info'
            for row in self.saved_baselines.get('rows', ()):
                status = '已生效' if row['available'] else '缺失或已失效'
                rows.append((row, row['value'], row['captured_at'], status, '', SUCCESS if row['available'] else WARNING))
            if view:
                if view['active']:
                    message, feedback_state = '正在获取基准值', 'running'
                else:
                    cancelled = view['state'] == 'stopped'
                    message = view['error'] or ('本次采集已取消' if cancelled else '本次采集失败')
                    feedback_state = 'stopped' if cancelled else 'error'
                    for row in view['rows']:
                        state, reason = row['state'], row['reason']
                        status = '采集成功' if state == 'BASELINE_CAPTURED' else STATE_NAMES[state]
                        rows.append((row, row['actual'], row['finished_at'], f'本次采集 · {status}',
                                     REASONS.get(reason, reason), STATE_COLORS.get(state, WARNING)))
        item_id, dut_id = self.history_item.currentData(), self.history_dut.currentData()
        visible = [(row, value, when, status, reason, color) for row, value, when, status, reason, color in rows
                   if (not item_id or row['item_id'] == item_id) and (not dut_id or row['dut_id'] == dut_id)]
        self.baseline_feedback.setText(message or ('' if visible else '暂无基准值'), state=feedback_state)
        self.baseline_table.setRowCount(len(visible))
        for index, (row, value, when, status, reason, color) in enumerate(visible):
            values = (row['dut'], row['label'], value, _display_time(when), status, reason or None)
            for column, value in enumerate(values):
                cell = _cell(self.baseline_table, index, column, value)
                if column == 3 and when:
                    cell.setToolTip(when)
                elif column == 4:
                    cell.setForeground(QColor(color))

    def select_capture(self, batch, item_ids):
        for item in self.value['items']:
            if item['id'] in item_ids and item['baseline_source'] == 'pretest_capture':
                item['history_run'] = batch
        if self.capture_view is not None and batch == self.capture_view['job_id']:
            self.captures_by_batch_item_dut.update({(batch, *key): value for key, value in self.capture_values.items()})
            self.capture_view = dict(self.capture_view, confirmed=True)
            self._render_baselines()
            self.records.accept()
        self._show_items()
        self.edited.emit()


class PropertySettingsFields(QWidget):
    def __init__(self, settings, project_test_type):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        form = QFormLayout()
        layout.addLayout(form)
        self.login_method = _choice({'ubus': 'UBUS', 'telnet': 'Telnet'}, settings['login_method'])
        credentials = settings['ubus_credentials']
        self.ubus_username = QLineEdit(credentials['username'])
        self.ubus_username.setMaxLength(500)
        self.ubus_password = QLineEdit(credentials['password'])
        self.ubus_password.setMaxLength(4096)
        configure_password_field(self.ubus_password)
        self.retry_count = self.retry_field(settings.get('retry_count', PROPERTY_RETRY_COUNT_DEFAULT))
        form.addRow('属性检测登录方式', self.login_method)
        form.addRow(RETRY_COUNT_LABEL, self.retry_count)
        form.addRow('UBUS 登录账号', self.ubus_username)
        form.addRow('UBUS 登录密码', self.ubus_password)
        self.credential_form = form
        self.login_method.currentIndexChanged.connect(self._show_login_fields)
        self._show_login_fields()

        self.aging_settings = QWidget()
        aging_form = QFormLayout(self.aging_settings)
        aging_form.setContentsMargins(0, 0, 0, 0)
        self.interval = self._number(30, 86400, settings['aging_interval_seconds'], ' 秒')
        self.timeout = self._number(1, 30, settings['timeout_seconds'], ' 秒')
        aging_form.addRow('全业务老化检查间隔', self.interval)
        aging_form.addRow('每台 DUT 查询超时', self.timeout)
        layout.addWidget(self.aging_settings)
        self.aging_settings.setVisible(project_test_type == 'service_aging')

    def focus_login(self):
        if self.login_method.currentData() == 'ubus':
            field = self.ubus_password if self.ubus_username.text().strip() else self.ubus_username
        else:
            field = self.login_method
        field.setFocus()

    def _show_login_fields(self):
        for field in (self.ubus_username, self.ubus_password):
            self.credential_form.setRowVisible(field, self.login_method.currentData() == 'ubus')

    @staticmethod
    def _number(low, high, value, suffix):
        control = QSpinBox()
        control.setRange(low, high)
        control.setValue(value)
        control.setSuffix(suffix)
        control.setMaximumWidth(140)
        return control

    @classmethod
    def retry_field(cls, value):
        control = cls._number(PROPERTY_RETRY_COUNT_MIN, PROPERTY_RETRY_COUNT_MAX, value, ' 次')
        control.setToolTip('包含首次执行。填 5 最多执行 5 次，填 1 只执行一次。')
        return control

    def values(self):
        return dict(login_method=self.login_method.currentData(),
                    retry_count=self.retry_count.value(), aging_interval_seconds=self.interval.value(),
                    timeout_seconds=self.timeout.value(),
                    ubus_credentials=dict(username=self.ubus_username.text(), password=self.ubus_password.text()))


class TestItemDialog(QDialog):
    def __init__(self, duts, parent, *, property_item, command_item, adding, settings=None, project_test_type='',
                 settings_error='', inactive_dut_ids=frozenset(), retry_count=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle('补全属性检测登录' if settings_error else ('添加检测项' if adding else '编辑检测项'))
        available = self.screen().availableGeometry()
        self.resize(min(590, available.width()), min(660, int(available.height() * .9)))
        self.result_value = None
        self.settings_result = None
        self.item = deepcopy(property_item)
        self.duts = dict(duts)
        self.inactive_dut_ids = inactive_dut_ids
        self.adding = adding
        self.category = None
        self.scope = None
        self.property_template = None
        self.selectors = {}
        initial = property_item if property_item is not None else command_item
        self.item_forms = []

        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'settings'))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        if initial is not None:
            form = QFormLayout()
            self.item_forms.append(form)
            body_layout.addLayout(form)
            name = initial.get('label', initial.get('name', ''))
            self.name = QLineEdit(name)
            self.name.setMaxLength(100)
            templates = {key: value[0] for key, value in TEMPLATES.items()} if property_item is not None else {}
            default = property_item['template'] if property_item is not None else CUSTOM_QUERY
            self.suggested_name = templates.get(default, '') if adding else None
            if command_item is not None:
                templates[CUSTOM_QUERY] = '自定义查询命令'
            form.addRow('名称', self.name)
            if adding:
                self._build_query_choices(form, templates, default)
            else:
                self.template = _choice(templates, default)
                form.addRow('查询模板', self.template)

        self.settings = None
        self.retry_count = None
        if settings is not None:
            self.settings = PropertySettingsFields(settings, project_test_type)
            self.retry_count = self.settings.retry_count
            body_layout.addWidget(self.settings)
            self.item_forms.append(self.settings.credential_form)
        elif initial is not None and retry_count is not None:
            self.retry_count = PropertySettingsFields.retry_field(retry_count)
            form.addRow(RETRY_COUNT_LABEL, self.retry_count)
        self.property_fields = self._build_property_fields() if property_item is not None else None
        self.command_fields = self._build_command_fields(command_item) if command_item is not None else None
        for fields in (self.property_fields, self.command_fields):
            if fields is not None:
                body_layout.addWidget(fields)
        if initial is not None:
            scope_form = QFormLayout()
            self.item_forms.append(scope_form)
            self.scope_label = label('适用 DUT（未勾选表示全部）')
            scope_form.addRow(self.scope_label, self._build_scope(initial))
            body_layout.addLayout(scope_form)
            if self.command_fields is not None:
                self.scope.itemChanged.connect(self._refresh_dut_expectations)
                body_layout.addWidget(self.expected_table)
        body_layout.addStretch()
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)

        self.feedback = FeedbackText(role='muted')
        if self.command_fields is not None:
            self.expected_table.paste_feedback.connect(self._expectation_paste_feedback)
        if settings_error:
            self.feedback.show_required(settings_error)
        layout.addWidget(self.feedback)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save if initial is not None else self._accept_settings)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        if initial is not None:
            self._align_item_forms()
            self.template.currentIndexChanged.connect(self._change_template)
            if adding:
                self.category.currentIndexChanged.connect(self._change_category)
                self._change_category()
            else:
                self._change_template()

    def _align_item_forms(self):
        labels = []
        for form in self.item_forms:
            for row in range(form.rowCount()):
                entry = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
                if entry is not None:
                    labels.append(entry.widget())
        width = max(label.sizeHint().width() for label in labels)
        for widget in labels:
            widget.setMinimumWidth(width)

    def _build_query_choices(self, form, templates, default):
        self.query_form = form
        self.category_templates = {
            category: {key: templates[key] for key in keys if key in templates}
            for category, keys in QUERY_CATEGORIES.items() if any(key in templates for key in keys)
        }
        category = next(category for category, options in self.category_templates.items() if default in options)
        self.template_by_category = {category: default}
        self.category = _choice({name: name for name in self.category_templates}, category)
        self.template = QComboBox()
        form.addRow('查询类型', self.category)
        form.addRow('查询模板', self.template)

    def _change_category(self):
        category = self.category.currentData()
        with QSignalBlocker(self.template):
            self.template.clear()
            for key, name in self.category_templates.get(category, {}).items():
                self.template.addItem(name, key)
            self.template.setCurrentIndex(max(0, self.template.findData(self.template_by_category.get(category))))
        self.query_form.setRowVisible(self.template, self.template.count() > 1)
        self._change_template()

    def _build_command_fields(self, item):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        form = QFormLayout()
        self.item_forms.append(form)
        layout.addLayout(form)
        self.command = QLineEdit(item['command'])
        self.command.setMaxLength(4096)
        self.legacy_attempts = item['attempts']
        form.addRow('检测命令', self.command)
        self.expected_source = _choice({'shared': '统一期望值', 'per_dut': '按 DUT 填写'},
                                       'per_dut' if has_dut_expectations(item) else 'shared')
        form.addRow('期望值来源', self.expected_source)
        self.expected_source.currentIndexChanged.connect(self._refresh_dut_expectations)
        self.expected_table = DutExpectationTable()
        self.conditions = []
        condition_fields = QWidget()
        condition_controls = QVBoxLayout(condition_fields)
        condition_controls.setContentsMargins(0, 0, 0, 0)
        condition_controls.setSpacing(6)
        self.condition_layout = QVBoxLayout()
        self.condition_layout.setContentsMargins(0, 0, 0, 0)
        self.condition_layout.setSpacing(6)
        condition_controls.addLayout(self.condition_layout)
        form.addRow('比较规则', condition_fields)
        condition_controls.addWidget(label('全部条件满足才通过'))
        self.add_button = button('添加条件', lambda: self.add_condition('contains', ''))
        condition_controls.addWidget(self.add_button, 0, Qt.AlignmentFlag.AlignLeft)
        for index, condition in enumerate(item['conditions']):
            self.add_condition(condition['rule'], condition.get('expected', ''),
                               {key: values[index] for key, values in item.get('expected_by_dut', {}).items()})
        return panel

    def add_condition(self, rule, expected, dut_values=None):
        if len(self.conditions) >= MAX_CONDITIONS:
            return
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        choice = _choice(COMMAND_RULES, rule)
        text = QPlainTextEdit(expected)
        text.setPlaceholderText('匹配内容')
        text.setStyleSheet('QPlainTextEdit { padding-top: 2px; padding-bottom: 2px; }')
        row = container, choice, text
        remove = button('删除', lambda: self._remove_condition(row))
        layout.addWidget(choice)
        layout.addWidget(text, 1)
        layout.addWidget(remove)
        self.condition_layout.addWidget(container)
        choice.ensurePolished()
        text.setFixedHeight(choice.sizeHint().height())
        self.conditions.append(row)
        self.expected_table.add_condition(choice, dut_values or {})
        choice.currentIndexChanged.connect(self._refresh_dut_expectations)
        self.add_button.setEnabled(len(self.conditions) < MAX_CONDITIONS)
        self._refresh_dut_expectations()

    def _remove_condition(self, row):
        self.conditions.remove(row)
        self.expected_table.remove_condition(row[1])
        self.condition_layout.removeWidget(row[0])
        row[0].hide()
        row[0].deleteLater()
        self.add_button.setEnabled(True)
        self._refresh_dut_expectations()

    def _build_property_fields(self):
        item = self.item
        panel = QWidget()
        form = QFormLayout(panel)
        self.item_forms.append(form)
        form.setContentsMargins(0, 0, 0, 0)
        self.selector = QLineEdit(item['selector'])
        self.mismatch = _choice(ACTION_NAMES, item['on_mismatch'])
        form.addRow('接口 / WAN 名 / 频段与实例', self.selector)
        form.addRow('不一致时', self.mismatch)
        self.selectors[item['template']] = item['selector']
        return panel

    def _build_scope(self, item):
        self.scope = QListWidget()
        self.scope.setMaximumHeight(90)
        self.scope.setAccessibleName('适用 DUT')
        selected = item.get('dut_ids', ())
        active = [key for key in self.duts if key not in self.inactive_dut_ids]
        for key in dict.fromkeys((*active, *selected)):
            entry = QListWidgetItem(_scope_dut_label(self.duts, self.inactive_dut_ids, key), self.scope)
            entry.setData(Qt.ItemDataRole.UserRole, key)
            entry.setCheckState(Qt.CheckState.Checked if key in selected else Qt.CheckState.Unchecked)
        return self.scope

    def _selected_duts(self):
        return [self.scope.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.scope.count())
                if self.scope.item(i).checkState() == Qt.CheckState.Checked]

    def _command_values(self):
        fields = dict(command=self.command.text(), attempts=self.legacy_attempts)
        if self.expected_source.currentData() == 'per_dut':
            if not self._selected_duts():
                self.scope.setFocus()
                raise ValueError('请选择适用 DUT，并填写每台的期望值')
            fields['conditions'] = [dict(rule=choice.currentData()) for _, choice, _ in self.conditions]
            fields['expected_by_dut'] = self.expected_table.expectations()
        else:
            fields['conditions'] = [dict(rule=choice.currentData(), expected=text.toPlainText())
                                    for _, choice, text in self.conditions]
        return fields

    def _refresh_dut_expectations(self):
        if self.scope is None or self.command_fields is None:
            return
        per_dut = self.query_template() == CUSTOM_QUERY and self.expected_source.currentData() == 'per_dut'
        self.scope_label.setText('适用 DUT（必选）' if per_dut else '适用 DUT（未勾选表示全部）')
        for _, _, text in self.conditions:
            text.setVisible(not per_dut)
        rows = [(key, self.duts.get(key, ''), _scope_dut_label(self.duts, self.inactive_dut_ids, key))
                for key in self._selected_duts()] if per_dut else []
        self.expected_table.set_grid(rows, [(choice, f'条件 {index} · {choice.currentText()}')
                                             for index, (_, choice, _) in enumerate(self.conditions, 1)])
        self.expected_table.setVisible(bool(rows))

    def _expectation_paste_feedback(self, error):
        if error:
            self.feedback.show_required(error)
        else:
            self.feedback.setText('已粘贴逐 DUT 期望值', state='completed')

    def query_template(self):
        return self.template.currentData()

    def _change_template(self):
        template = self.query_template()
        if self.category is not None:
            self.template_by_category[self.category.currentData()] = template
        custom = template == CUSTOM_QUERY
        if self.command_fields is not None:
            self.command_fields.setVisible(custom)
            self._refresh_dut_expectations()
        if self.property_fields is not None:
            self.property_fields.setVisible(not custom)
        if self.suggested_name is not None:
            previous = self.suggested_name
            self.suggested_name = '' if custom else TEMPLATES[template][0]
            if self.name.text() == previous:
                self.name.setText(self.suggested_name)
        if custom or template == self.property_template:
            return
        if self.property_template is not None:
            self.selectors[self.property_template] = self.selector.text()
        self.property_template = template
        self.selector.setText(self.selectors.get(template, TEMPLATES[template][2]))
        form = self.property_fields.layout()
        if self.category is not None and template in SELECTOR_LABELS:
            form.labelForField(self.selector).setText(SELECTOR_LABELS[template])
        form.setRowVisible(self.selector, template in SELECTOR_LABELS)

    def _save(self):
        dut_ids = self._selected_duts()
        try:
            template = self.query_template()
            if template == CUSTOM_QUERY:
                fields = self._command_values()
                if self.adding and self.retry_count is not None:
                    fields['attempts'] = self.retry_count.value()
                self.result_value = validate_command_item(dict(name=self.name.text(), enabled=True,
                    dut_ids=dut_ids, **fields))
            else:
                item = self.item
                selector = self.selector.text().strip()
                batch = item['history_run'] if (template, selector) == (item['template'], item['selector']) else ''
                self.result_value = validate_item(capture_item(dict(item, enabled=True,
                    label=self.name.text(), template=template, selector=selector, history_run=batch,
                    on_mismatch=self.mismatch.currentData(), dut_ids=dut_ids)))
        except ValueError as error:
            self.feedback.show_required(str(error))
            return
        self._accept_settings()

    def _accept_settings(self):
        if self.settings is not None:
            self.settings_result = self.settings.values()
        self.accept()
