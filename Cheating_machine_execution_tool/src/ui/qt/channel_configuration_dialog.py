"""Responsive local channel form. Validation and publication stay in services."""
from html import escape
from src.ui.qt.showcase_components import ModuleHeader, editable_combo_width
from src.ui.qt.layout_preferences import window_ratios
from PySide6.QtCore import QEvent, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QFormLayout, QGridLayout,
    QHBoxLayout, QInputDialog, QLayout, QLineEdit, QMenu, QPlainTextEdit, QScrollArea, QSizePolicy,
    QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)
from line_check_assistant.network_ops import adapter_alias_from_display, static_ip_for_vlan
from src.models.channel_resource_options import (
    POWER_SERIAL_OPTIONS, serial_options_for_power_serial_port, vlan_options_for_power_serial_port,
)
from src.services.adapter_rename_service import ADAPTER_NAME_HINT, adapter_has_numeric_suffix
from src.services.qt_channel_configuration import DUT_CHANNEL_DETAILS
from src.ui.qt.blocker_review import ReviewFeedback, focus_widget
from src.ui.qt.column_widths import resizable_columns
from src.ui.qt.typography import scaled, set_row_height
from src.ui.qt.theme import BACKGROUND, BORDER, SURFACE, V13_PALETTE, assert_gui_thread, button, card, label


CHANNEL_COLUMNS = ('VLAN / 网卡名称', '样机 COM', 'PC 源 IP（推导）', '程控电源 COM', '电源物理通道')
ROW_MARGIN = 6
COLUMN_GAP = 6
CHANNEL_LIMIT = 16


class ChannelRow(QWidget):
    changed = Signal()

    def __init__(self, channel, parent=None):
        super().__init__(parent)
        self.number = int(channel['section'].rsplit('_', 1)[1])
        self._column_widths = None
        self.setObjectName('ChannelMappingRow')
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(ROW_MARGIN, 4, ROW_MARGIN, 4)
        self.grid.setSpacing(COLUMN_GAP)
        dut_name = f'DUT{self.number:02d}'
        self.dut_heading = QWidget(self)
        heading = QHBoxLayout(self.dut_heading)
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(6)
        self.enabled = QCheckBox(self.dut_heading)
        self.enabled.setAccessibleName(dut_name)
        self.enabled.setChecked(channel['enabled'])
        self.dut_label = label(dut_name)
        self.dut_label.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.dut_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.update_dut_font()
        self._dut_label_pressed = False
        self.dut_label.installEventFilter(self)
        heading.addWidget(self.enabled)
        heading.addWidget(self.dut_label)
        self._review_needed = False
        self._power_conflict = False
        self._update_dut_label()
        self.vlan = QComboBox()
        self.vlan.setEditable(True)
        self.vlan.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.vlan.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.vlan.setMinimumWidth(0)
        self.vlan.addItem(channel['vlan_name'])
        self.previous_vlan = self.current_vlan = channel['vlan_name']
        self.port = QComboBox()
        self.port.setEditable(True)
        self.port.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.port.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.port.setMinimumWidth(0)
        self.port.addItem(channel['serial_port'])
        self.source = QLineEdit(channel['network_card_ip'])
        self.source.setReadOnly(True)
        self.source.setMinimumWidth(0)
        self.source.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.power_port = QComboBox()
        self.power_port.setEditable(True)
        self.power_port.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.power_port.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.power_port.setMinimumWidth(0)
        self.power_port.addItem(channel.get('power_com') or '')
        self.power_channel = QComboBox()
        self.power_channel.addItem('未配置', '')
        for number in range(1, 17):
            self.power_channel.addItem(f'CH{number}', str(number))
        physical = self.power_channel.findData(channel.get('power_channel') or '')
        self.power_channel.setCurrentIndex(max(0, physical))
        self.groups, self.captions = [], []
        for title, field in zip(CHANNEL_COLUMNS, (self.vlan, self.port, self.source, self.power_port, self.power_channel)):
            group = QWidget(self)
            layout = QVBoxLayout(group)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(3)
            caption = label(title, 'muted')
            self.captions.append(caption)
            field.setAccessibleName(f'DUT{self.number:02d} · {title}')
            layout.addWidget(caption)
            layout.addWidget(field)
            self.groups.append(group)
        self.enabled.toggled.connect(lambda *_: self.changed.emit())
        self.vlan.currentTextChanged.connect(self._vlan_changed)
        self.port.currentTextChanged.connect(lambda *_: self.changed.emit())
        self.power_port.currentTextChanged.connect(self._power_changed)
        self.power_channel.currentIndexChanged.connect(lambda *_: self.changed.emit())
        self.reflow(())

    def update_dut_font(self):
        font = self.dut_label.font()
        font.setPixelSize(scaled(15))
        font.setBold(True)
        self.dut_label.setFont(font)
        metrics = self.dut_label.fontMetrics()
        width = max(metrics.horizontalAdvance(f'DUT{number:02d}') for number in range(1, CHANNEL_LIMIT + 1))
        self.dut_label.setFixedWidth(width + 18)

    def eventFilter(self, watched, event):
        if watched is self.dut_label and event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            if event.button() == Qt.MouseButton.LeftButton:
                if event.type() == QEvent.Type.MouseButtonPress:
                    self._dut_label_pressed = self.enabled.isEnabled()
                    if self._dut_label_pressed:
                        self.enabled.setFocus(Qt.FocusReason.MouseFocusReason)
                else:
                    pressed, self._dut_label_pressed = self._dut_label_pressed, False
                    if pressed and self.enabled.isEnabled() and self.dut_label.rect().contains(event.position().toPoint()):
                        self.enabled.click()
                return True
        return super().eventFilter(watched, event)

    def set_review_needed(self, value):
        self._review_needed = value
        self.enabled.setAccessibleDescription('需要核对的通道' if value else '')
        self._update_dut_label()

    def set_power_owner(self, owner):
        self._power_conflict = bool(owner)
        self.enabled.setEnabled(not owner or self.enabled.isChecked())
        tip = f'程控电源通道已由“{owner}”占用' if owner else ''
        self.enabled.setToolTip(tip)
        self.dut_label.setToolTip(tip)
        self._update_dut_label()

    def _update_dut_label(self):
        if self._review_needed:
            state, colors = 'review', V13_PALETTE.error
            background, text, border = colors.background, colors.text, colors.symbol
        elif self._power_conflict:
            state, colors = 'blocked', V13_PALETTE.neutral
            background, text, border = colors.background, colors.text, V13_PALETTE.disabled
        elif self.enabled.isChecked():
            state = 'selected'
            background, text, border = V13_PALETTE.selected_background, V13_PALETTE.selected, V13_PALETTE.selected_background
        else:
            state, colors = 'unselected', V13_PALETTE.neutral
            background, text, border = colors.background, colors.text, BORDER
        if self.dut_label.property('dutState') != state:
            self.dut_label.setProperty('dutState', state)
            self.dut_label.setStyleSheet(f'QLabel {{ color: {text}; background-color: {background};'
                                         f' border: 1px solid {border}; border-radius: 5px; padding: 2px 8px; }}')

    def _power_changed(self, value):
        if not value.strip():
            with QSignalBlocker(self.power_channel):
                self.power_channel.setCurrentIndex(0)
        self.changed.emit()

    def _vlan_changed(self, value):
        self.previous_vlan, self.current_vlan = self.current_vlan, value
        self.changed.emit()

    def reflow(self, column_widths):
        if column_widths == self._column_widths:
            return
        self._column_widths = column_widths
        wide = bool(column_widths)
        for caption in self.captions:
            caption.setVisible(not wide)
        for widget in (self.dut_heading, *self.groups):
            self.grid.removeWidget(widget)
        if wide:
            self.grid.addWidget(self.dut_heading, 0, 0, Qt.AlignmentFlag.AlignLeft)
            for index, group in enumerate(self.groups, 1):
                self.grid.addWidget(group, 0, index)
        else:
            self.grid.addWidget(self.dut_heading, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
            for index, group in enumerate(self.groups, 1):
                line, column = divmod(index, 3)
                self.grid.addWidget(group, line, column)
        for column in range(6):
            self.grid.setColumnMinimumWidth(column, column_widths[column] if wide else 0)
            self.grid.setColumnStretch(column, int(column == 1) if wide else int(column < 3))
        self.updateGeometry()

class ChannelConfigurationDialog(QDialog):
    save_requested = Signal(object)
    reload_requested = Signal(object)
    resources_requested = Signal()
    rename_requested = Signal(object)

    def __init__(self, draft, parent=None, *, embedded=False):
        super().__init__(parent, Qt.WindowType.Widget if embedded else Qt.WindowType.Dialog)
        self.embedded = embedded
        self.service_aging = False
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle('通道配置 · ' + draft.project_name)
        if not embedded:
            self.setMinimumSize(520, 360)
        self.setStyleSheet(f'''
            QDialog {{ background: {BACKGROUND}; }}
            QWidget#ChannelMappingRow {{ background: {SURFACE}; border-bottom: 1px solid {BORDER}; }}
            QWidget#ChannelMappingRow[selectedMapping="true"] {{ background: {V13_PALETTE.hover_background}; }}
            QWidget#ChannelMappingHeader {{ background: {V13_PALETTE.neutral.background}; }}
            QWidget#ChannelMappingHeader QLabel {{ color: {V13_PALETTE.neutral.text}; font-weight: 600; }}
            QWidget#ChannelMappingHeader QLabel[powerColumn="true"] {{ color: {V13_PALETTE.brand}; }}
        ''')
        self.busy, self.dirty, self._loading = False, False, False
        self.resources_refreshing = False
        self.adapters, self.ports = [], []
        self.rows = []
        self.save_review = None
        self.power_claims = ()
        self.blocked_power_channels = set()
        self.dut_edits = {}
        self.assignments = {}
        outer = QVBoxLayout(self)
        outer.setContentsMargins(*((0, 0, 0, 0) if embedded else (16, 14, 16, 14)))
        if not embedded:
            outer.addWidget(ModuleHeader(self, 'settings'))
        globals_card = card()
        form = QHBoxLayout(globals_card)
        form.setContentsMargins(9, 6, 9, 6)
        form.addWidget(label('样机管理 IP'))
        self.device_ip = QLineEdit()
        self.device_ip.setMaximumWidth(210)
        self.device_ip.setPlaceholderText('样机管理 IPv4')
        self.show_all_resources = QCheckBox('显示所有网卡和串口')
        self.show_all_resources.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        form.addWidget(self.device_ip)
        form.addSpacing(8)
        form.addWidget(self.show_all_resources)
        form.addStretch()
        outer.addWidget(globals_card)
        tools = QHBoxLayout()
        tools.addWidget(label('通道映射', 'section'))
        self.selection_count = label('', 'muted')
        tools.addWidget(self.selection_count)
        tools.addStretch()
        self.all_button = button('全选', lambda: self.select_all(True))
        self.none_button = button('清除选择', lambda: self.select_all(False))
        self.resources_button = button('刷新串口/网卡', self.request_resources)
        tools.addWidget(self.all_button)
        tools.addWidget(self.none_button)
        tools.addWidget(self.resources_button)
        outer.addLayout(tools)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setObjectName('ConfigurationViewport')
        self.content = QWidget()
        self.content.setObjectName('ConfigurationPage')
        self.content.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.rows_layout = QVBoxLayout(self.content)
        self.rows_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(2)
        self.scroll.setWidget(self.content)
        self.assignment_form = QFormLayout()
        self.rows_layout.addLayout(self.assignment_form)
        self.add_button = button('添加 DUT', self.add_dut)
        self.add_button.setAutoDefault(False)
        self.rows_layout.addWidget(self.add_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.rows_layout.addStretch()
        self.column_header = QWidget()
        self.column_header.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.column_header.setObjectName('ChannelMappingHeader')
        self.column_header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.header_grid = QGridLayout(self.column_header)
        self.header_grid.setHorizontalSpacing(COLUMN_GAP)
        self.header_grid.setColumnStretch(1, 1)
        self.header_labels = []
        for column, title in enumerate(('DUT', *CHANNEL_COLUMNS)):
            caption = label(title)
            caption.setProperty('powerColumn', column >= 4)
            self.header_grid.addWidget(caption, 0, column)
            self.header_labels.append(caption)
        self.column_header.hide()
        self.scroll.viewport().installEventFilter(self)
        outer.addWidget(self.column_header)
        outer.addWidget(self.scroll, 1)
        self.feedback = ReviewFeedback(role='muted')
        outer.addWidget(self.feedback)
        footer = QHBoxLayout()
        self.reload_button = button('重新加载', self.request_reload)
        self.close_button = button('关闭', self.close)
        self.save_button = button('预览并保存', self.request_save, 'primary')
        footer.addWidget(self.reload_button)
        footer.addStretch()
        footer.addWidget(self.close_button)
        footer.addWidget(self.save_button)
        outer.addLayout(footer)
        if embedded:
            for control in (self.reload_button, self.close_button, self.save_button):
                control.hide()
        self.device_ip.textChanged.connect(self._changed)
        self.show_all_resources.toggled.connect(self._resource_mode_changed)
        self.set_draft(draft)
        if not embedded:
            available = self.screen().availableGeometry()
            self.resize(min(1100, int(available.width() * .9)), min(780, int(available.height() * .9)))

    def _changed(self, *_args):
        if not self._loading:
            self.dirty = True
            self.feedback.setText('有未保存的通道修改', state='dirty')
            self._update_source_ips()
            self._update_channel_options()
            self._update_power_claims()
            self._show_selected()

    def _show_selected(self):
        selected = 0
        for row in self.rows:
            checked = row.enabled.isChecked()
            selected += int(checked)
            if row.property('selectedMapping') != checked:
                row.setProperty('selectedMapping', checked)
                row.style().unpolish(row)
                row.style().polish(row)
                row.update()
        self.selection_count.setText(f'已选 {selected} / {CHANNEL_LIMIT}')
        self.add_button.setVisible(len(self.rows) < CHANNEL_LIMIT)
        self.all_button.setEnabled(not self.busy and bool(self.rows))
        self.none_button.setEnabled(not self.busy and bool(self.rows))

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            self._layout_columns()
        return super().eventFilter(watched, event)

    def refresh_typography(self):
        for row in self.rows:
            row.update_dut_font()
        self._layout_columns()

    def _layout_columns(self):
        if not self.rows:
            self.column_header.hide()
            return
        first = self.rows[0]
        # Allow for the line edit's padding and the editable combos' arrow and frame.
        widths = [first.dut_heading.sizeHint().width()]
        for field, sample, inset in ((first.vlan, '以太网 VLAN116', 0), (first.port, 'COM1024', 0),
                                     (first.source, '255.255.255.255', 26), (first.power_port, 'COM1024', 0),
                                     (first.power_channel, '未配置', 38)):
            caption = self.header_labels[len(widths)]
            field_width = (editable_combo_width(field, sample) if isinstance(field, QComboBox) and field.isEditable()
                           else field.fontMetrics().horizontalAdvance(sample) + inset)
            if field is first.power_channel:
                field_width = max(field_width, field.minimumSizeHint().width())
            widths.append(0 if caption.isHidden() else max(caption.sizeHint().width(), field_width))
        width = self.scroll.viewport().width()
        columns = sum(value > 0 for value in widths)
        wide = width >= sum(widths) + 2 * ROW_MARGIN + (columns - 1) * COLUMN_GAP
        self.column_header.setVisible(wide)
        sizes = tuple(widths) if wide else ()
        for row in self.rows:
            row.reflow(sizes)
        if wide:
            for column, size in enumerate(widths):
                self.header_grid.setColumnMinimumWidth(column, size)
            scroll_gap = self.scroll.width() - width
            self.header_grid.setContentsMargins(ROW_MARGIN, 4, ROW_MARGIN + scroll_gap, 4)

    def _update_source_ips(self):
        for row in self.rows:
            try:
                value = static_ip_for_vlan(row.vlan.currentText(), self.device_ip.text())
            except ValueError:
                value = ''
            row.source.setText(value)

    def set_draft(self, draft, *, keep_rows=False):
        assert_gui_thread()
        self._loading = True
        self.draft = draft
        self.device_ip.setText(draft.values['device_ip'])
        previous_numbers = {row.number for row in self.rows} if keep_rows else set()
        self.slots = {int(c['section'].rsplit('_', 1)[1]): c for c in draft.values['channels']}
        configured = draft.values.get('configured_channel_numbers')
        self.draft_row_numbers = (set(configured) if configured is not None else
                                  {number for number, c in self.slots.items() if c['enabled']})
        self.draft_row_numbers.update(previous_numbers)
        for row in self.rows:
            self.rows_layout.removeWidget(row)
            row.hide()
            row.deleteLater()
        self.rows.clear()
        self.dut_edits.clear()
        self.assignments.clear()
        while self.assignment_form.rowCount():
            self.assignment_form.removeRow(0)
        for dut in draft.values.get('unbound_duts', ()):
            choice = QComboBox()
            choice.addItem('选择通道或移出本批', None)
            choice.addItem('移出本批', 0)
            for number in range(1, CHANNEL_LIMIT + 1):
                choice.addItem(f'DUT{number:02d}', number)
            self.assignment_form.addRow(dut['label'], choice)
            choice.currentIndexChanged.connect(self._changed)
            self.assignments[dut['dut_id']] = choice
        for number in sorted(self.draft_row_numbers):
            self._insert_row(self.slots[number])
        self.set_service_aging(draft.values.get('service_aging', False))
        self._show_selected()
        self._loading = False
        self.dirty = False
        self.feedback.setText('' if self.embedded else '已载入项目配置', state='completed')

    def _insert_row(self, channel):
        row = ChannelRow(self._display_channel(channel, self.draft.values['power_serial_port']), self.content)
        row.changed.connect(self._changed)
        if not self.embedded:
            row.vlan.textActivated.connect(lambda name: self._adapter_selected(row, name))
        if 'dut_details' in self.draft.values:
            row.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            row.customContextMenuRequested.connect(lambda point: self._dut_menu(row, point))
        index = sum(other.number < row.number for other in self.rows)
        self.rows.insert(index, row)
        self.rows_layout.insertWidget(1 + index, row)
        return row

    def add_dut(self):
        if self.busy or len(self.rows) >= CHANNEL_LIMIT:
            return
        shown = {row.number for row in self.rows}
        number = next(number for number in range(1, CHANNEL_LIMIT + 1) if number not in shown)
        row = self._insert_row(dict(self.slots[number], enabled=False))
        self.set_service_aging(self.service_aging)
        blocked = number in self.blocked_power_channels
        with QSignalBlocker(row.enabled):
            row.enabled.setChecked(not blocked)
        self._changed()
        self.feedback.setText(f'已添加 DUT{number:02d}，' + ('电源通道被占用，暂未勾选' if blocked else '等待保存'),
                              state='warning' if blocked else 'dirty')
        self.rows_layout.activate()
        focus_widget(row.vlan)

    @staticmethod
    def _display_channel(channel, legacy_port):
        if channel.get('power_com') is None and channel.get('power_channel') is None:
            return dict(channel, power_com=legacy_port,
                        power_channel=channel['section'].rsplit('_', 1)[1] if legacy_port else '')
        return channel

    def focus_review(self, target):
        marked = [row for row in self.rows if row.number in target.channels]
        for row in self.rows:
            row.set_review_needed(row in marked)
        if target.field == 'device_ip':
            return focus_widget(self.device_ip)
        if target.field == 'assignments' or target.field == 'dut' and not marked and self.assignments:
            return focus_widget(self.assignments.get(target.reference) if target.reference else next(iter(self.assignments.values()), None))
        if target.field == 'reload':
            return focus_widget(self.reload_button)
        if target.field == 'save':
            return focus_widget(self.save_button)
        if target.field == 'resources':
            return focus_widget(self.resources_button)
        if not marked and (target.channels or not self.rows):
            return focus_widget(self.add_button) if self.add_button.isVisible() else False
        row = marked[0] if marked else self.rows[0]
        return focus_widget({'vlan': row.vlan, 'binding': row.vlan, 'port': row.port,
                             'power': row.power_port, 'power_channel': row.power_channel}.get(target.field, row.enabled))

    def _dut_menu(self, row, point):
        if self.busy or not row.enabled.isChecked():
            return
        menu = QMenu(row)
        for key, title in DUT_CHANNEL_DETAILS:
            action = menu.addAction(title + '…')
            action.triggered.connect(lambda _checked, field=key, caption=title:
                                     self._edit_dut(row, field, caption))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(row.mapToGlobal(point))

    def _edit_dut(self, row, key, title):
        if self.busy or not row.enabled.isChecked():
            return
        number = row.number
        saved = self.draft.values['dut_details'].get(number, {})
        edits = self.dut_edits.get(number, {})
        value, accepted = QInputDialog.getText(self, f'DUT{number:02d} · {title}', title,
                                               text=edits.get(key, saved.get(key, '')))
        if accepted:
            self.dut_edits.setdefault(number, {})[key] = value.strip()
            self._changed()

    def select_all(self, selected):
        for row in self.rows:
            if not selected or row.number not in self.blocked_power_channels:
                row.enabled.setChecked(selected)

    def set_power_claims(self, entries):
        claims = tuple(entry for entry in entries if entry.resource_key.startswith('power-channel:'))
        if claims != self.power_claims:
            self.power_claims = claims
            self._update_power_claims()

    def _update_power_claims(self):
        from src.core.host_resource_lock import physical_key
        claims = {entry.resource_key: entry.project_name or '其他项目或待核实任务'
                  for entry in self.power_claims if entry.project_id != self.draft.project_id}
        self.blocked_power_channels = set()
        for row in self.rows:
            port = row.power_port.currentText().strip()
            prefix = 'power-channel:' + physical_key('power:' + port).split(':', 1)[1] + ':' if port else ''
            selected = row.power_channel.currentData()
            name = ''
            for index in range(1, row.power_channel.count()):
                number = row.power_channel.itemData(index)
                owner = claims.get(prefix + number, '') if prefix and not self.service_aging else ''
                if not owner and port and not self.service_aging:
                    peer = next((other for other in self.rows if other is not row and other.enabled.isChecked()
                        and other.power_port.currentText().strip().upper() == port.upper()
                        and other.power_channel.currentData() == number), None)
                    if peer:
                        owner = f'本项目 DUT{peer.number:02d}'
                item = row.power_channel.model().item(index)
                item.setEnabled(not owner)
                item.setToolTip(f'已由“{owner}”占用' if owner else '')
                if selected == number:
                    name = owner
            if name:
                self.blocked_power_channels.add(row.number)
            # Existing conflicting saved selections may be cleared, but never
            # newly selected while another project owns the channel.
            row.set_power_owner(name)

    def set_service_aging(self, value):
        self.service_aging = value
        for caption in self.header_labels[4:]:
            caption.setVisible(not value)
        for row in self.rows:
            for group in row.groups[3:]:
                group.setVisible(not value)
        self._layout_columns()
        self._update_options()
        self._update_power_claims()

    def set_busy(self, value):
        self.busy = value
        for widget in (self.content, self.device_ip, self.show_all_resources,
                       self.reload_button, self.save_button, self.close_button):
            widget.setEnabled(not value)
        self._show_selected()
        self.resources_button.setEnabled(not value and not self.resources_refreshing)

    def request_save(self):
        if self.busy:
            return
        self.set_busy(True)
        self.feedback.setText('正在生成保存预览', state='running')
        self.save_requested.emit(dict(token=self.draft.token, revision=self.draft.revision, **self._input()))

    def show_save_review(self, preview, decided):
        review = QDialog(self)
        review.setProperty('layoutRole', 'channels/save-review')
        self.save_review = review
        review.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        review.setWindowTitle('保存前核对 · ' + self.draft.project_name)
        layout = QVBoxLayout(review)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        layout.addWidget(label('确认通道配置', 'title'))
        scope = card()
        scope_layout = QVBoxLayout(scope)
        project = label(self.draft.project_name, 'section')
        project.setTextFormat(Qt.TextFormat.PlainText)
        project.setWordWrap(True)
        scope_layout.addWidget(project)
        mappings = preview['mappings']
        selected = '、'.join(mapping[0] for mapping in mappings) or '无'
        lines = [f'管理 IP · {preview["device_ip"] or "未配置"}', f'已选通道（{len(mappings)}） · {selected}']
        if preview['uses_power'] and 'power_ports' in preview:
            lines.append('程控电源 COM · ' + ('、'.join(preview['power_ports']) or '无'))
        context = label('\n'.join(lines), 'muted')
        context.setTextFormat(Qt.TextFormat.PlainText)
        context.setWordWrap(True)
        scope_layout.addWidget(context)
        if preview['uses_power'] and 'power_ports' in preview:
            summary = QHBoxLayout()
            summary.addWidget(label(f'{len(mappings)} 个所选通道', 'section'))
            summary.addWidget(label(f"{len(preview['power_ports'])} 个电源 COM", 'section'))
            scope_layout.addLayout(summary)
        changes = preview['differences']
        if changes:
            first_change = label('本次变更 · ' + changes[0], 'section')
            first_change.setWordWrap(True)
            first_change.setMaximumHeight(first_change.fontMetrics().lineSpacing() * 2 + 6)
            scope_layout.addWidget(first_change)
        layout.addWidget(scope)
        tabs = QTabWidget()
        headers = ['样机', 'VLAN / 网卡', '样机 COM', 'PC 源 IP']
        if preview['uses_power']:
            headers.append('电源 COM / 物理通道')
        table = QTableWidget(len(mappings), len(headers))
        table.setAccessibleName('所选通道映射预览')
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        set_row_height(table, 31)
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().hide()
        for index, mapping in enumerate(mappings):
            fallback = ('', '未配置 VLAN', '按原 VLAN 映射', '源 IP 待配置', '未配置')
            for column, value in enumerate(mapping[:len(headers)]):
                item = QTableWidgetItem(value or fallback[column])
                item.setToolTip('<qt>' + escape(item.text()) + '</qt>')
                table.setItem(index, column, item)
        resizable_columns(table, 'channels/save-preview', ('channel', 'adapter', 'serial', 'source_ip', 'power')[:len(headers)],
                          variant='power' if preview['uses_power'] else 'network',
                          content=range(len(headers)), stretch=(len(headers) - 1,))
        tabs.addTab(table, '逐通道映射')
        details = QPlainTextEdit()
        details.setReadOnly(True)
        changes_text = '\n'.join(changes)
        details.setPlainText((f'映射变更\n{changes_text}\n\n' if changes else '') + preview['summary'])
        tabs.addTab(details, '完整预览')
        if preview['has_dut_edits']:
            tabs.setCurrentWidget(details)
        layout.addWidget(tabs, 1)
        impact = label('本次仅保存项目配置。启动任务时将再次核对资源可用性。' if mappings
                       else '本次将清除所有已选通道并更新项目配置版本。', 'muted')
        impact.setWordWrap(True)
        layout.addWidget(impact)
        actions = QHBoxLayout()
        actions.addStretch()
        back = button('返回修改', review.reject)
        confirm = button('确认保存', review.accept, 'primary')
        for control in (back, confirm):
            control.setAutoDefault(False)
            actions.addWidget(control)
        back.setDefault(True)
        back.setFocus()
        layout.addLayout(actions)
        def finished(result):
            self.save_review = None
            approved = result == QDialog.DialogCode.Accepted
            self.feedback.setText('正在保存项目配置' if approved else '正在取消本次预览',
                                  state='running' if approved else 'stopping')
            decided(approved)
        review.finished.connect(finished)
        available = self.screen().availableGeometry()
        rows_height = min(8, max(2, len(mappings))) * table.verticalHeader().defaultSectionSize()
        review.resize(min(680, int(available.width() * .90)), min(320 + rows_height, int(available.height() * .85)))
        review.open()
        if tabs.currentWidget() is table and not window_ratios(review):
            # Include the actual tab bar, wrapped summary and platform header
            # when choosing the height for up to eight visible mappings.
            missing = sum(table.rowHeight(i) for i in range(min(8, len(mappings)))) - table.viewport().height()
            if missing > 0:
                review.resize(review.width(), min(review.height() + missing + 2, int(available.height() * .85)))

    def _input(self):
        values = self._draft_input()
        values['device_ip'] = self.device_ip.text().strip()
        by_number = {value['number']: value for value in values['rows']}
        for row in self.rows:
            value = by_number[row.number]
            value.update(enabled=row.enabled.isChecked(), vlan_name=row.vlan.currentText().strip(),
                         serial_port=row.port.currentText().strip())
            if not self.service_aging:
                value.update(power_com=row.power_port.currentText().strip(), power_channel=row.power_channel.currentData())
        if self.assignments:
            assignments = [dict(dut_id=dut_id, number=choice.currentData())
                           for dut_id, choice in self.assignments.items() if choice.currentData() is not None]
            if assignments:
                values['assignments'] = assignments
        if self.dut_edits:
            details = [dict(number=number, **edits) for number, edits in self.dut_edits.items()
                       if by_number[number]['enabled']]
            if details:
                values['dut_details'] = details
        return values

    def _draft_input(self):
        values = self.draft.values
        rows = []
        for number, channel in sorted(self.slots.items()):
            row = dict(number=number, enabled=channel['enabled'], vlan_name=channel['vlan_name'],
                       serial_port=channel['serial_port'])
            if not self.service_aging:
                display = self._display_channel(channel, values['power_serial_port'])
                row.update(power_com=display.get('power_com') or '', power_channel=display.get('power_channel') or '')
            rows.append(row)
        return dict(device_ip=values['device_ip'], power_serial_port='', rows=rows)

    def _has_draft_changes(self):
        return ({row.number for row in self.rows} != self.draft_row_numbers
                or bool(self.dut_edits) or self._input() != self._draft_input())

    def _adapter_selected(self, row, display_name):
        alias = adapter_alias_from_display(display_name)
        if self.busy or not alias or alias not in self.adapters or adapter_has_numeric_suffix(alias):
            return
        previous = row.previous_vlan
        row.vlan.setEditText(previous)
        self.dirty = self._has_draft_changes()
        new_name, accepted = QInputDialog.getText(self, '修改网卡名称',
            f'网卡“{alias}”没有数字尾号，无法自动生成 PC 静态 IP。\n{ADAPTER_NAME_HINT}')
        if accepted:
            if not new_name.strip():
                self.feedback.show_required('请输入新网卡名称')
                return
            self.set_busy(True)
            self.rename_requested.emit(dict(token=self.draft.token, revision=self.draft.revision,
                number=row.number, old_name=alias, new_name=new_name.strip()))
        else:
            self.feedback.setText('已取消改名，原选择保留' + ('；有未保存的通道修改' if self.dirty else ''),
                                  state='dirty' if self.dirty else 'stopped')

    def apply_rename(self, payload):
        prior, base = self._input(), self._draft_input()
        previous_numbers = self.draft_row_numbers
        shown = {row.number for row in self.rows}
        dut_edits = dict(self.dut_edits)
        entered_rows = {row['number']: row for row in prior['rows']}
        original_rows = {row['number']: row for row in base['rows']}
        self.set_draft(payload['draft'], keep_rows=True)
        configured = set(self.draft.values.get('configured_channel_numbers', ()))
        self.draft_row_numbers.intersection_update(previous_numbers | configured)
        self._loading = True
        self.dut_edits.update(dut_edits)
        for assignment in prior.get('assignments', ()):
            choice = self.assignments.get(assignment['dut_id'])
            if choice is not None:
                choice.setCurrentIndex(choice.findData(assignment['number']))
        if prior['device_ip'] != base['device_ip']:
            self.device_ip.setText(prior['device_ip'])
        for row in self.rows:
            entered, original = entered_rows[row.number], original_rows[row.number]
            unpersisted = row.number in shown and row.number not in configured
            if not self.service_aging:
                if unpersisted or entered['power_com'] != original['power_com']:
                    row.power_port.setEditText(entered['power_com'])
                if unpersisted or entered['power_channel'] != original['power_channel']:
                    row.power_channel.setCurrentIndex(row.power_channel.findData(entered['power_channel']))
            if unpersisted or entered['enabled'] != original['enabled']:
                row.enabled.setChecked(entered['enabled'])
            if unpersisted or entered['serial_port'] != original['serial_port']:
                row.port.setEditText(entered['serial_port'])
            if self.slots[row.number]['section'] == payload['section']:
                row.vlan.setEditText(payload['new'])
            elif unpersisted or entered['vlan_name'] != original['vlan_name']:
                name = entered['vlan_name']
                row.vlan.setEditText(payload['new'] if adapter_alias_from_display(name).casefold() ==
                                     payload['old'].casefold() else name)
        self._loading = False
        self._update_options()
        self._update_power_claims()
        self._show_selected()
        self.dirty = self._has_draft_changes()
        self._update_source_ips()

    def request_resources(self):
        if not self.busy and not self.resources_refreshing:
            self.resources_requested.emit()

    def set_resources_refreshing(self, value):
        self.resources_refreshing = value
        self.resources_button.setEnabled(not self.busy and not value)

    @staticmethod
    def _options(combo, values):
        previous = combo.currentText()
        changed = list(values) != [combo.itemText(index) for index in range(combo.count())]
        if not changed and combo.currentIndex() == combo.findText(previous):
            return
        editor = combo.lineEdit()
        cursor, selection = editor.cursorPosition(), editor.selectionStart()
        selection_length = len(editor.selectedText())
        with QSignalBlocker(combo):
            if changed:
                combo.clear()
                combo.addItems(values)
            combo.setCurrentIndex(combo.findText(previous))
            combo.setEditText(previous)
            editor.setCursorPosition(cursor)
            if selection >= 0:
                editor.setSelection(selection, selection_length)

    def _resource_mode_changed(self, show_all):
        self._update_options()
        if show_all:
            self.request_resources()

    def _update_options(self):
        show_all = self.service_aging or self.show_all_resources.isChecked()
        for row in self.rows:
            self._options(row.power_port, ('', *self.ports) if show_all else POWER_SERIAL_OPTIONS)
        self._update_channel_options()

    def _update_channel_options(self):
        show_all = self.service_aging or self.show_all_resources.isChecked()
        for row in self.rows:
            power = row.power_port.currentText()
            adapters = vlan_options_for_power_serial_port(self.adapters, '' if show_all else power)
            ports = self.ports if show_all else serial_options_for_power_serial_port(power)
            self._options(row.vlan, adapters)
            self._options(row.port, ports)

    def finish_resources(self, values=None, error=''):
        self.set_resources_refreshing(False)
        if values is not None:
            self.adapters, self.ports = values['adapters'], values['ports']
            self._update_options()
            error = '；'.join(values['errors'])
        status = error or '串口/网卡候选已更新'
        self.feedback.setText(f'{status}；有未保存的通道修改' if self.dirty else status,
                              state='error' if error else 'dirty' if self.dirty else 'completed')

    def _discard(self, title):
        from PySide6.QtWidgets import QMessageBox
        return not self.dirty or QMessageBox.question(self, title, '放弃本窗口未保存的通道修改？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def request_reload(self):
        if not self.busy and self._discard('重新加载通道'):
            self.set_busy(True)
            self.reload_requested.emit(dict(token=self.draft.token))

    def reject(self):
        if self.embedded:
            return
        if self.busy:
            self.feedback.setText('通道操作尚未完成，请等待结果后关闭', state='waiting')
        elif self._discard('关闭通道配置'):
            super().reject()

    def closeEvent(self, event):
        if self.embedded:
            event.accept()
        else:
            # QDialog routes both window close and Escape through reject().
            super().closeEvent(event)
