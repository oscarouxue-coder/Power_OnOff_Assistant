"""Local editor and history for device property checks."""
from copy import deepcopy
from datetime import datetime
import uuid

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QHeaderView, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QMenu,
    QSpinBox, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget)

from src.ui.qt.blocker_review import FeedbackText
from src.models.property_consistency import (ACTIONS, COMPARISONS, SOURCES, TEMPLATES,
    defaults, template_item, validate_item)
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.showcase_components import configure_password_field
from src.ui.qt.theme import DANGER, SUCCESS, V13_PALETTE, WARNING, button, label


SOURCE_NAMES = dict(zip(SOURCES, ('首次有效检测值', '逐 DUT 手动期望值', '已保存的可信参考', '挂测前手动采集值')))
ACTION_NAMES = dict(zip(ACTIONS, ('记录', '告警', '标记属性项失败')))
RULE_NAMES = {'equal': '精确一致', 'strip': '修剪空白', 'casefold': '忽略大小写',
              'strip_casefold': '修剪空白并忽略大小写', 'tolerance': '数值容差'}
STATE_NAMES = {'DISABLED': '已关闭', 'PENDING_BASELINE': '待基准', 'BASELINE_CAPTURED': '已建立基准',
               'PASS': '一致', 'MISMATCH': '不一致', 'UNKNOWN': '未知', 'SKIPPED': '跳过', 'CANCELLED': '已取消'}
STATE_COLORS = {'PASS': SUCCESS, 'MISMATCH': DANGER, 'UNKNOWN': WARNING, 'PENDING_BASELINE': WARNING}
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
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    table.horizontalHeader().setStretchLastSection(True)
    table.setMinimumHeight(210)
    return table


def _cell(table, row, column, value):
    item = QTableWidgetItem(str(value) if value is not None else '—')
    item.setToolTip(item.text())
    table.setItem(row, column, item)
    return item


def _display_time(value):
    return datetime.fromisoformat(value).astimezone().strftime('%m-%d %H:%M:%S') if value else None


class EnabledBadgeDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        caption = cell.text
        cell.text = ''
        cell.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, cell, painter, cell.widget)
        _, background, ink = V13_PALETTE.success if index.data(Qt.ItemDataRole.UserRole) else V13_PALETTE.neutral
        width = min(cell.rect.width() - 8, cell.fontMetrics.horizontalAdvance(caption) + 18)
        height = min(cell.rect.height() - 6, cell.fontMetrics.height() + 4)
        if width <= 0 or height <= 0:
            return
        badge = QRectF(0, 0, width, height)
        badge.moveCenter(QRectF(cell.rect).center())
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(badge, height / 2, height / 2)
        painter.setPen(QColor(ink))
        painter.setFont(cell.font)
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, caption)
        painter.restore()


class PropertyConsistencyPage(QWidget):
    edited = Signal()
    history_requested = Signal(object)
    export_requested = Signal(str)
    capture_requested = Signal()
    confirm_capture_requested = Signal()

    def __init__(self, value, duts, history, error, parent=None, *, project_test_type=''):
        super().__init__(parent)
        self.value = deepcopy(value)
        self.duts = duts
        self.history_before = None
        self.editor = None
        self.capture_view = None
        layout = QVBoxLayout(self)
        self.enabled = QCheckBox('启用属性一致性检测')
        self.enabled.setChecked(bool(value and value['enabled']))
        self.enabled.setEnabled(value is not None)
        layout.addWidget(self.enabled)
        if error:
            warning = label(error, 'muted')
            warning.setWordWrap(True)
            layout.addWidget(warning)
        tabs = QTabWidget()
        layout.addWidget(tabs)
        items = QWidget()
        settings = QVBoxLayout(items)
        self.aging_settings = QWidget()
        form = QFormLayout(self.aging_settings)
        form.setContentsMargins(0, 0, 0, 0)
        fallback = value or defaults()
        credentials = fallback.get('ubus_credentials', {})
        self.credential_form = QFormLayout()
        self.login_method = _choice({'ubus': 'UBUS', 'telnet': 'Telnet'}, fallback.get('login_method', 'ubus'))
        self.login_method.setMaximumWidth(320)
        self.credential_form.addRow('登录方式', self.login_method)
        self.ubus_username = QLineEdit(credentials.get('username', ''))
        self.ubus_password = QLineEdit(credentials.get('password', ''))
        configure_password_field(self.ubus_password)
        self.ubus_username.setMaxLength(500)
        self.ubus_password.setMaxLength(4096)
        for field in (self.ubus_username, self.ubus_password):
            field.setMaximumWidth(320)
            field.setEnabled(value is not None)
        self.credential_form.addRow('UBUS 登录账号', self.ubus_username)
        self.credential_form.addRow('UBUS 登录密码', self.ubus_password)
        settings.addLayout(self.credential_form)
        self._show_login_fields()
        self.login_method.currentIndexChanged.connect(self._show_login_fields)
        self.interval = self._seconds(30, 86400, fallback['aging_interval_seconds'])
        self.timeout = self._seconds(1, 30, fallback['timeout_seconds'])
        form.addRow('全业务老化检查间隔', self.interval)
        form.addRow('每台 DUT 查询超时', self.timeout)
        settings.addWidget(self.aging_settings)
        self.aging_settings.setVisible(project_test_type == 'service_aging')
        self.items = _table(('启用', '检测项', '只读查询', '基准来源', '比较规则', '适用 DUT', '异常 / 未知'))
        self.items.setItemDelegateForColumn(0, EnabledBadgeDelegate(self.items))
        for index, width in enumerate((86, 140, 145, 132, 106, 112)):
            self.items.setColumnWidth(index, width)
        self.items.cellDoubleClicked.connect(lambda row, _: self.edit_item(row))
        settings.addWidget(self.items)
        actions = QHBoxLayout()
        manage = button('检测项操作', lambda: None)
        menu = QMenu(manage)
        menu.addAction('添加检测项', lambda: self.edit_item())
        menu.addAction('编辑选中项', lambda: self.edit_item(self.items.currentRow()))
        menu.addAction('复制选中项', self.copy_item)
        menu.addAction('删除自定义项', self.delete_item)
        menu.addAction('补齐默认模板', self.restore_templates)
        manage.setMenu(menu)
        actions.addWidget(manage)
        actions.addStretch()
        settings.addLayout(actions)
        items.setEnabled(value is not None)
        tabs.addTab(items, '检测项')
        records = QWidget()
        history_layout = QVBoxLayout(records)
        self.summary = FeedbackText()
        capture_actions = QHBoxLayout()
        capture_actions.addWidget(self.summary, 1)
        self.capture_button = button('获取基准值', self.capture_requested.emit)
        self.confirm_capture_button = button('确认基准', self.confirm_capture_requested.emit, 'primary')
        self.confirm_capture_button.hide()
        capture_actions.addWidget(self.capture_button)
        capture_actions.addWidget(self.confirm_capture_button)
        history_layout.addLayout(capture_actions)
        self.history = _table(('DUT', '检测项', '结果', '期望', '实际', '基准来源', '基准时间', '完成时间', '原因', '批次'))
        for index, width in enumerate((66, 114, 88, 160, 160, 126, 112, 112, 136)):
            self.history.setColumnWidth(index, width)
        history_layout.addWidget(self.history)
        history_actions = QHBoxLayout()
        self.history_dut = _choice(dict([('', '全部 DUT'), *duts]), '')
        self.history_dut.currentIndexChanged.connect(lambda _: self.request_history())
        history_actions.addWidget(self.history_dut)
        self.latest_history = button('最新记录', self.request_history)
        history_actions.addWidget(self.latest_history)
        self.next_page = button('更早记录', self._next_history)
        history_actions.addWidget(self.next_page)
        self.export_history = button('导出属性记录', self._choose_export)
        history_actions.addWidget(self.export_history)
        history_actions.addStretch()
        history_layout.addLayout(history_actions)
        tabs.addTab(records, '基准与结果')
        self.set_history(history)
        self._show_items()
        for control, signal in ((self.enabled, self.enabled.toggled), (self.login_method, self.login_method.currentIndexChanged),
                                (self.interval, self.interval.valueChanged),
                                (self.timeout, self.timeout.valueChanged), (self.ubus_username, self.ubus_username.textChanged),
                                (self.ubus_password, self.ubus_password.textChanged)):
            signal.connect(lambda *_: self.edited.emit())

    def _show_login_fields(self):
        for field in (self.ubus_username, self.ubus_password):
            self.credential_form.setRowVisible(field, self.login_method.currentData() == 'ubus')

    @staticmethod
    def _seconds(low, high, value):
        control = QSpinBox()
        control.setRange(low, high)
        control.setSuffix(' 秒')
        control.setValue(value)
        control.setMaximumWidth(140)
        return control

    def values(self):
        if self.value is None:
            return None
        return dict(deepcopy(self.value), enabled=self.enabled.isChecked(), login_method=self.login_method.currentData(),
                    aging_interval_seconds=self.interval.value(), timeout_seconds=self.timeout.value(),
                    ubus_credentials=dict(username=self.ubus_username.text(), password=self.ubus_password.text()))

    def _show_items(self):
        rows = self.value['items'] if self.value else ()
        self.items.setRowCount(len(rows))
        names = dict(self.duts)
        for index, row in enumerate(rows):
            template = TEMPLATES[row['template']][0]
            if row['template'] == 'wifi_bssid' and row['selector'].startswith('6G/'):
                template += ' · 未支持'
            values = ('已启用' if row['enabled'] else '未启用', row['label'], template,
                      SOURCE_NAMES[row['baseline_source']], RULE_NAMES[row['comparison']],
                      ', '.join(names.get(key, key) for key in row['dut_ids']) or '全部 DUT',
                      ACTION_NAMES[row['on_mismatch']] + ' / ' + ACTION_NAMES[row['on_unknown']])
            for column, value in enumerate(values):
                cell = _cell(self.items, index, column, value)
                if column == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, row['enabled'])
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

    def edit_item(self, index=None):
        if self.value is None or index == -1 or self.editor is not None:
            return
        rows = self.value['items']
        if index is None and len(rows) >= 40:
            return
        row = template_item('lan_mac', uuid.uuid4().hex) if index is None else rows[index]
        editor = PropertyItemDialog(row, self.duts, self)
        self.editor = editor
        def saved():
            if index is None:
                rows.append(editor.result_value)
            else:
                rows[index] = editor.result_value
            self._show_items()
            self.edited.emit()
        editor.accepted.connect(saved)
        editor.finished.connect(lambda _: setattr(self, 'editor', None))
        editor.open()

    def copy_item(self):
        row = self.items.currentRow()
        if self.value is not None and row >= 0 and len(self.value['items']) < 40:
            item = deepcopy(self.value['items'][row])
            item.update(id=uuid.uuid4().hex, enabled=False, history_run='')
            self.value['items'].append(item)
            self._show_items()
            self.edited.emit()

    def delete_item(self):
        row = self.items.currentRow()
        if self.value is not None and row >= 0 and self.value['items'][row]['id'] not in TEMPLATES:
            del self.value['items'][row]
            self._show_items()
            self.edited.emit()

    def restore_templates(self):
        if self.value is None:
            return
        rows = self.value['items']
        existing = {item['id'] for item in rows}
        additions = [template_item(key) for key in TEMPLATES if key not in existing]
        if additions and len(rows) + len(additions) <= 40:
            rows.extend(additions)
            self._show_items()
            self.edited.emit()

    def _next_history(self):
        if self.history_before:
            self.request_history(self.history_before)

    def request_history(self, before=None):
        values = dict(dut=self.history_dut.currentData())
        if before is not None:
            values['before'] = before
        self.history_requested.emit(values)

    def _choose_export(self):
        path, _ = QFileDialog.getSaveFileName(self, '导出属性记录', '属性一致性检测.csv',
            'CSV (*.csv)', options=QFileDialog.Option.DontUseNativeDialog)
        if path:
            self.export_requested.emit(path)

    def set_history(self, payload):
        self.history_before = payload.get('before')
        self.next_page.setEnabled(bool(self.history_before))
        counts = payload.get('counts', {})
        passed, mismatched = counts.get('PASS', 0), counts.get('MISMATCH', 0)
        compared = passed + mismatched
        attempted = payload.get('attempted', 0)
        def rate(numerator, denominator):
            return f'{numerator / denominator:.1%}' if denominator else 'N/A'
        self.summary.setText(payload.get('error') or ' · '.join((
            '比较成功 ' + rate(compared, attempted), '一致率 ' + rate(passed, compared),
            *(f'{text} {counts[state]}' for state, text in STATE_NAMES.items() if state in counts))),
                             state='error' if payload.get('error') else 'warning' if mismatched else 'info')
        rows = payload.get('rows', ())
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
        awaiting_confirm = not view['active'] and view['state'] == 'succeeded' and not view['confirmed']
        self.confirm_capture_button.setVisible(awaiting_confirm)
        for control in (self.history_dut, self.latest_history, self.next_page, self.export_history):
            control.setEnabled(not awaiting_confirm)
        self.next_page.setEnabled(not awaiting_confirm and bool(self.history_before))
        if view['active']:
            self.summary.setText('正在获取基准值，请查看主执行日志', state='running')
            return
        self.summary.setText('基准采集已确认，保存配置后生效' if view['confirmed'] else
            '基准采集完成，请核对后确认' if view['state'] == 'succeeded' else view['error'] or '基准采集已结束',
            state='warning' if awaiting_confirm else view['state'])
        self.history.setRowCount(len(view['rows']))
        for index, row in enumerate(view['rows']):
            state = row['state']
            values = (row['dut'], row['label'], '采集成功' if state == 'BASELINE_CAPTURED' else STATE_NAMES[state],
                None, row['actual'], SOURCE_NAMES['pretest_capture'], None, _display_time(row['finished_at']),
                REASONS.get(row['reason'], row['reason']), view['job_id'])
            for column, value in enumerate(values):
                _cell(self.history, index, column, value)

    def select_capture(self, batch, item_ids):
        for item in self.value['items']:
            if item['id'] in item_ids and item['baseline_source'] == 'pretest_capture':
                item['history_run'] = batch
        self.confirm_capture_button.hide()
        for control in (self.history_dut, self.latest_history, self.export_history):
            control.setEnabled(True)
        self.next_page.setEnabled(bool(self.history_before))
        self._show_items()
        self.edited.emit()


class PropertyItemDialog(QDialog):
    def __init__(self, item, duts, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle('编辑属性检测项')
        self.item = deepcopy(item)
        self.result_value = None
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'settings'))
        form = QFormLayout()
        layout.addLayout(form)
        self.enabled = QCheckBox('启用此项')
        self.enabled.setChecked(item['enabled'])
        self.name = QLineEdit(item['label'])
        self.template = _choice({key: template[0] for key, template in TEMPLATES.items()}, item['template'])
        self.selector = QLineEdit(item['selector'])
        self.kind = QComboBox()
        self.rule = QComboBox()
        self.source = _choice(SOURCE_NAMES, item['baseline_source'])
        self.mismatch = _choice(ACTION_NAMES, item['on_mismatch'])
        self.unknown = _choice(ACTION_NAMES, item['on_unknown'])
        self.history_run = QLineEdit(item['history_run'])
        self.source.currentIndexChanged.connect(lambda _: self.history_run.setReadOnly(self.source.currentData() == 'pretest_capture'))
        self.history_run.setReadOnly(self.source.currentData() == 'pretest_capture')
        self.unit = QLineEdit(item['unit'])
        self.tolerance = QLineEdit(str(item['tolerance']))
        for title, widget in (('', self.enabled), ('名称', self.name), ('查询模板', self.template),
                ('接口 / WAN 名 / 频段与实例', self.selector), ('值类型', self.kind), ('比较规则', self.rule),
                ('基准来源', self.source), ('不一致时', self.mismatch), ('未知时', self.unknown),
                ('复用历史批次 ID', self.history_run), ('数值单位', self.unit), ('容差', self.tolerance)):
            form.addRow(title, widget)
        self.scope = QListWidget()
        self.scope.setMaximumHeight(90)
        self.expected = dict(item['expected'])
        names = dict(duts)
        for key in dict.fromkeys((*names, *item['dut_ids'], *self.expected)):
            entry = QListWidgetItem(names.get(key, key), self.scope)
            entry.setData(Qt.ItemDataRole.UserRole, key)
            entry.setCheckState(Qt.CheckState.Checked if key in item['dut_ids'] else Qt.CheckState.Unchecked)
        form.addRow('适用 DUT（未勾选表示全部）', self.scope)
        controls = QHBoxLayout()
        self.expected_dut = _choice(names, next(iter(names), None))
        self.expected_text = QLineEdit()
        controls.addWidget(self.expected_dut)
        controls.addWidget(self.expected_text)
        form.addRow('手动期望值（WAN 用 VLAN,模式）', controls)
        self.expected_dut.currentIndexChanged.connect(self._show_expected)
        self.expected_text.textEdited.connect(self._change_expected)
        self._show_expected()
        self.feedback = FeedbackText(role='muted')
        layout.addWidget(self.feedback)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.template.currentIndexChanged.connect(self._change_template)
        self.kind.currentIndexChanged.connect(self._change_kind)
        self._change_template(initial=True)

    def _change_template(self, *_args, initial=False):
        _, kind, selector = TEMPLATES[self.template.currentData()]
        kinds = (kind, 'number') if kind == 'text' and self.template.currentData() != 'serial_number' else (kind,)
        self.kind.blockSignals(True)
        self.kind.clear()
        titles = {'text': '文本', 'number': '数值', 'fields': '键值', 'mac': 'MAC'}
        for value in kinds:
            self.kind.addItem(titles[value], value)
        self.kind.setCurrentIndex(max(0, self.kind.findData(self.item['value_type'] if initial else kind)))
        self.kind.blockSignals(False)
        if not initial:
            self.selector.setText(selector)
        self._change_kind(initial=initial)

    def _change_kind(self, *_args, initial=False):
        self.rule.clear()
        for rule in COMPARISONS[self.kind.currentData()]:
            self.rule.addItem(RULE_NAMES[rule], rule)
        if initial:
            self.rule.setCurrentIndex(max(0, self.rule.findData(self.item['comparison'])))

    def _show_expected(self):
        value = self.expected.get(self.expected_dut.currentData(), '')
        if isinstance(value, dict):
            value = f"{value.get('vlan', '')},{value.get('mode', '')}"
        self.expected_text.setText(str(value))

    def _change_expected(self, value):
        key = self.expected_dut.currentData()
        if key:
            if value:
                self.expected[key] = value
            else:
                self.expected.pop(key, None)

    def _save(self):
        expected = deepcopy(self.expected)
        if self.kind.currentData() == 'fields':
            for key, value in expected.items():
                if isinstance(value, str):
                    vlan, separator, mode = value.partition(',')
                    expected[key] = dict(vlan=vlan.strip(), mode=mode.strip()) if separator else value
        item = dict(self.item, enabled=self.enabled.isChecked(), label=self.name.text(),
                    template=self.template.currentData(), selector=self.selector.text().strip(),
                    value_type=self.kind.currentData(), comparison=self.rule.currentData(), expected=expected,
                    baseline_source=self.source.currentData(), history_run=self.history_run.text().strip(),
                    on_mismatch=self.mismatch.currentData(), on_unknown=self.unknown.currentData(),
                    unit=self.unit.text(), tolerance=self.tolerance.text(),
                    dut_ids=[self.scope.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.scope.count())
                             if self.scope.item(i).checkState() == Qt.CheckState.Checked])
        try:
            self.result_value = validate_item(item)
        except ValueError as error:
            self.feedback.show_required(str(error))
            return
        self.accept()
