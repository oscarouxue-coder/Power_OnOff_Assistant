"""WiFi partial configuration using the currently selected SSID and available choices."""
from PySide6.QtCore import QRegularExpression, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QGridLayout, QHBoxLayout, QLineEdit,
                               QScrollArea, QStyledItemDelegate, QVBoxLayout, QWidget)

from src.models.ai_session_scope import dut_label
from src.models.dut_config_models import DUT_WIFI_BANDS
from src.models.dut_wifi_6g import SECURITY_6G
from src.models.dut_wifi_form import (WIFI_CHANNEL_OPTIONS, WIFI_SSID_INDEX_OPTIONS, editor_wifi_choices, editor_wifi_conflict,
                                      wifi_choice_options, wifi_editor_defaults)
from src.services.dut_advanced_config_service import wifi_ssid_increment_choices
from src.ui.qt.blocker_review import FeedbackText, focus_widget
from src.ui.qt.dut_optional_fields import OptionalChoice, OptionalDutPanel, field_value, load_field
from src.ui.qt.theme import V13_PALETTE, button, label


_SWITCHES = ('enabled', 'hidden', 'wmm_enabled', 'dual_band_enabled')
_RADIO_FIELDS = ('channel', 'channel_bandwidth', 'operating_mode')
_MANUAL_6G_FIELDS = (*_RADIO_FIELDS, 'transmit_power')
_INCREMENT_REQUIRED_STYLE = f'''
QComboBox {{
    background-color: {V13_PALETTE.error.background};
    border-color: {V13_PALETTE.error.symbol};
}}
'''


class DutWifiChannelDialog(QDialog):
    def __init__(self, band, peer_band, ssid_index, targets, channel_options, settings, draft, parent):
        super().__init__(parent)
        self.setWindowTitle(f'按 DUT 配置信道 · {band} WiFi · SSID {ssid_index}')
        self.resize(720 if peer_band else 470, min(520, 140 + len(targets) * 37))
        self.inputs = {}
        radios = {'channel': band}
        if peer_band:
            radios['peer_channel'] = peer_band
        self.radios = radios
        previous = {row['channel_id']: row for row in draft}
        layout = QVBoxLayout(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        content = QWidget(scroll)
        grid = QGridLayout(content)
        grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        headings = ['DUT', 'VLAN']
        for offset, radio_band in enumerate(radios.values()):
            headings.extend((f'{radio_band} 当前信道', f'{radio_band} 目标信道'))
            grid.setColumnStretch(3 + 2 * offset, 1)
        for column, title in enumerate(headings):
            grid.addWidget(label(title, parent=content), 0, column, Qt.AlignmentFlag.AlignHCenter)
        for row, target in enumerate(sorted(targets, key=lambda item: item['number']), 1):
            number = target['number']
            name = dut_label(number)
            snapshot = channel_options.get(str(number), {})
            peer = settings.get('peer_radio', {})
            options = editor_wifi_choices(snapshot['profile'], bool(peer_band), settings.get('operating_mode', ''),
                peer.get('operating_mode', ''), six_ghz=band == '6G', width=settings.get('channel_bandwidth', ''),
                peer_width=peer.get('channel_bandwidth', '')) if snapshot else {}
            for column, value in enumerate((name, target['vlan'])):
                grid.addWidget(label(value, parent=content), row, column, Qt.AlignmentFlag.AlignHCenter)
            self.inputs[number] = {}
            for offset, (key, radio_band) in enumerate(radios.items()):
                current_key = 'current' if key == 'channel' else 'peer_current'
                current = label(snapshot.get(current_key) or '未知', parent=content)
                grid.addWidget(current, row, 2 + 2 * offset, Qt.AlignmentFlag.AlignHCenter)
                items = options.get(key) if snapshot else WIFI_CHANNEL_OPTIONS.get(radio_band)
                editor = self._editor(content, items, previous.get(number, {}).get(key))
                editor.setAccessibleName(f'{name} {radio_band} 目标信道')
                self.inputs[number][key] = editor
                grid.addWidget(editor, row, 3 + 2 * offset)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        self.feedback = FeedbackText()
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button('应用到本页', self._review, kind='primary', parent=self))
        actions.addWidget(button('取消', self.reject, parent=self))
        layout.addLayout(actions)

    @staticmethod
    def _editor(parent, items, value):
        if items is None:
            editor = QLineEdit(value or '', parent)
            editor.setPlaceholderText('信道编号或 auto')
            editor.setMaxLength(16)
            editor.setValidator(QRegularExpressionValidator(QRegularExpression(r'(?i:auto)|0*[1-9][0-9]*'), editor))
            return editor
        editor = OptionalChoice()
        editor.setParent(parent)
        if value and value not in items:
            items = (value, *items)
            editor.setToolTip('保留的信道与当前选项不兼容，请核对协议和带宽')
        editor.set_options(items, value)
        if not items:
            editor.setToolTip('该 DUT 未报告可用信道')
        return editor

    def assignments(self):
        rows = []
        for number, editors in self.inputs.items():
            row = {'channel_id': number}
            for key, editor in editors.items():
                if value := field_value(editor):
                    channel = value.strip().lower()
                    row[key] = (channel.lstrip('0') or '0') if channel.isascii() and channel.isdecimal() else channel
            rows.append(row)
        return rows

    def _review(self):
        rows = self.assignments()
        for row in rows:
            number = row['channel_id']
            for key, radio_band in self.radios.items():
                if key == 'peer_channel' and not any(key in entry for entry in rows):
                    continue
                editor = self.inputs[number][key]
                if key not in row or (isinstance(editor, QLineEdit) and not editor.hasAcceptableInput()):
                    message = '请输入正整数信道或 auto' if key in row else '请选择目标信道'
                    self.feedback.show_required(f'{dut_label(number)} · {radio_band} · {message}')
                    focus_widget(editor)
                    return
        self.accept()


class _SlotDelegate(QStyledItemDelegate):
    """Show slot details in the popup without changing the actual index text."""
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.text = index.data(Qt.ItemDataRole.ToolTipRole) or option.text


class DutWifiPanel(OptionalDutPanel):
    dual_changed = Signal(object)
    conflict_changed = Signal()
    channel_batch_requested = Signal()
    increment_position_changed = Signal()

    def __init__(self, feature, parent=None):
        super().__init__(feature, parent)
        self.band = DUT_WIFI_BANDS[feature]
        self.peer_band = {'2.4G': '5G', '5G': '2.4G'}.get(self.band, '')
        self.channel_assignments = ()
        self._target_channels = {}
        self._shared = {}
        self._conflict = ''
        self._edited = set()
        self._slot_options = None
        # Static choices are available for manual entry on the two original bands.
        # Never use their example SSID, password or selected values to fill fields.
        self._fallback = wifi_choice_options(wifi_editor_defaults(feature)) if self.peer_band else {}
        choices = self._options({})
        titles = {'ssid_index': 'SSID 索引', 'ssid': 'WiFi 名称', 'password': 'WiFi 密码',
            'security_mode': '认证 / 加密模式', 'enabled': 'WiFi 开关', 'hidden': '隐藏 SSID',
            'dual_band_enabled': '双频合一', 'ssid_increment': 'SSID 递增', 'ssid_increment_segment': '递增位置',
            'channel': self.band + ' 信道', 'channel_bandwidth': self.band + ' 带宽',
            'operating_mode': self.band + ' 协议',
            'transmit_power': '公共发射功率 %' if self.peer_band else '发射功率 %',
            'max_associations': '最大接入数', 'wmm_enabled': 'WMM 开关',
            'peer_channel': self.peer_band + ' 信道', 'peer_channel_bandwidth': self.peer_band + ' 带宽',
            'peer_operating_mode': self.peer_band + ' 协议'}
        for key, title in titles.items():
            if not self.peer_band and (key.startswith('peer_') or key == 'dual_band_enabled'):
                continue
            if key == 'ssid_index':
                widget = QComboBox()
                widget.addItems(WIFI_SSID_INDEX_OPTIONS)
                widget.setItemDelegate(_SlotDelegate(widget))
            elif key == 'ssid_increment':
                widget = QCheckBox(title)
            elif key == 'ssid_increment_segment':
                widget = QComboBox()
                widget.setPlaceholderText('请选择递增位置')
            elif key in choices or key in _SWITCHES:
                widget = OptionalChoice(switch=key in _SWITCHES)
            else:
                widget = QLineEdit()
            self.inputs[key] = self.add_field(title, widget, password=key == 'password')
            # load_field and set_options block signals. Only track explicit edits so
            # a write on the other tab can discard stale autofill without losing them.
            if self.peer_band and key not in ('ssid_index', 'ssid_increment_segment'):
                changed = (widget.currentIndexChanged if isinstance(widget, QComboBox) else
                           widget.textChanged if isinstance(widget, QLineEdit) else widget.toggled)
                changed.connect(lambda _, name=key: self._edited.add(name))

        self.inputs['security_mode'].currentTextChanged.connect(self.update_rules)
        self.inputs['transmit_power'].currentTextChanged.connect(self.update_rules)
        for key in _RADIO_FIELDS:
            self.inputs[key].currentTextChanged.connect(self.update_rules)
            if self.peer_band:
                self.inputs['peer_' + key].currentTextChanged.connect(self.update_rules)
        if self.peer_band:
            self.inputs['dual_band_enabled'].currentIndexChanged.connect(self._dual_changed)
        self.inputs['ssid_index'].currentIndexChanged.connect(self._slot_tooltip)
        self.inputs['ssid_index'].currentTextChanged.connect(self.query_index_changed)
        self.inputs['ssid'].textChanged.connect(self._reset_increment_segment)
        self.inputs['ssid_increment'].toggled.connect(self._reset_increment_segment)
        self.inputs['ssid_increment_segment'].currentIndexChanged.connect(self.increment_position_changed)
        self._load_values({})
        self.finish_form()

    def text(self, key):
        widget = self.inputs[key]
        return widget.currentText() if isinstance(widget, QComboBox) else widget.text()

    def _reset_increment_segment(self, *_):
        selector = self.inputs['ssid_increment_segment']
        choices = wifi_ssid_increment_choices(self.text('ssid')) if self.inputs['ssid_increment'].isChecked() else ()
        with QSignalBlocker(selector):
            selector.clear()
            if len(choices) > 1:
                for position, (digits, next_ssid) in enumerate(choices, 1):
                    selector.addItem(f'第 {position} 段 · {digits} → {next_ssid}', position)
            selector.setCurrentIndex(-1)
        self.form.setRowVisible(selector, selector.count() > 0)
        self.increment_position_changed.emit()

    def set_increment_position_required(self, required):
        selector = self.inputs['ssid_increment_segment']
        selector.setStyleSheet(_INCREMENT_REQUIRED_STYLE if required else '')

    def _dual_changed(self, *_):
        self.update_rules()
        self.dual_changed.emit(field_value(self.inputs['dual_band_enabled']))

    def set_dual(self, checked):
        load_field(self.inputs['dual_band_enabled'], checked)
        # Mirrored state belongs to the tab that made the change.
        self._edited.discard('dual_band_enabled')
        self.update_rules()

    @property
    def ready(self):
        return not self._conflict

    def create_page_menu(self, field=None):
        menu = super().create_page_menu(field)
        if field is None or field in (self.inputs['channel'], self.inputs.get('peer_channel')):
            menu.addAction('按 DUT 配置信道…', self.channel_batch_requested.emit)
            if self.channel_assignments:
                menu.addAction('清除逐台信道', self.clear_channel_assignments)
        return menu

    def set_channel_assignments(self, assignments):
        self.channel_assignments = tuple(assignments)
        self.update_rules()
        self.input_changed.emit()

    def clear_channel_assignments(self):
        if self.channel_assignments:
            self.set_channel_assignments(())

    def _assigned_channel_fields(self):
        if not self.channel_assignments:
            return ()
        return ('channel', 'peer_channel') if 'peer_channel' in self.channel_assignments[0] else ('channel',)

    def _show_manual_channel_menu(self, point):
        widget = self.inputs['channel']
        self._show_page_menu(widget.lineEdit().mapToGlobal(point), widget)

    def _slot_tooltip(self):
        selector = self.inputs['ssid_index']
        selector.setToolTip(selector.currentData(Qt.ItemDataRole.ToolTipRole) or '')

    def _set_slots(self, slots):
        selector = self.inputs['ssid_index']
        current = selector.currentText()
        if slots is None:
            slots = tuple((n, '') for n in WIFI_SSID_INDEX_OPTIONS)
        if current and not any(n == current for n, _ in slots):
            # A single-band-only index must not silently turn into another SSID.
            slots = ((current, f'{current} · 仅单频可用'), *slots)
        if self._slot_options == slots:
            return
        self._slot_options = slots
        with QSignalBlocker(selector):
            selector.clear()
            for index, description in slots:
                selector.addItem(index, index)
                if description:
                    selector.setItemData(selector.count() - 1, description, Qt.ItemDataRole.ToolTipRole)
                    selector.setItemData(selector.count() - 1, description, Qt.ItemDataRole.AccessibleTextRole)
            selector.setCurrentText(current)
        self._slot_tooltip()

    def _options(self, values):
        if not self.query_id:
            if self.peer_band:
                return self._fallback
            return dict.fromkeys(_MANUAL_6G_FIELDS, ()) | {'security_mode': SECURITY_6G}
        return editor_wifi_choices(self._shared, bool(values.get('dual_band_enabled')),
                                   values.get('operating_mode', ''), values.get('peer_operating_mode', ''),
                                   six_ghz=not self.peer_band, width=values.get('channel_bandwidth') or '',
                                   peer_width=values.get('peer_channel_bandwidth') or '')

    def update_rules(self):
        values = {key: field_value(widget) for key, widget in self.inputs.items()
                  if isinstance(widget, OptionalChoice)}
        self._apply_choices(values)

    def _apply_choices(self, values):
        options = self._options(values)
        dual = values.get('dual_band_enabled') is True
        if not dual and 'peer_channel' in self._assigned_channel_fields():
            self.channel_assignments = tuple(dict(channel_id=row['channel_id'], channel=row['channel'])
                                             for row in self.channel_assignments)
        assigned = self._assigned_channel_fields()
        slots = self._shared.get('ssid_slots')
        self._set_slots(self._shared.get('dual_ssid_slots', slots) if dual else slots)
        # A protocol change can clear one width. Recompute channels against each
        # DUT's retained width without affecting the other radio.
        cleared = {key: '' for key in ('channel_bandwidth', 'peer_channel_bandwidth')
                   if values.get(key) and values[key] not in options.get(key, ())}
        if cleared:
            options = self._options(dict(values, **cleared))
        unavailable = []
        for key, items in options.items():
            widget = self.inputs[key]
            manual = not (self.peer_band or self.query_id) and key in _MANUAL_6G_FIELDS and key not in assigned
            if widget.isEditable() != manual:
                with QSignalBlocker(widget):
                    widget.setEditable(manual)
                    if manual:
                        widget.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
                        if key == 'channel':
                            widget.lineEdit().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                            widget.lineEdit().customContextMenuRequested.connect(self._show_manual_channel_menu)
            if manual:
                widget.setPlaceholderText('')
                widget.set_options(items, values.get(key), manual=True)
                continue
            if key in assigned:
                widget.set_options((), None, allow_empty=True)
                with QSignalBlocker(widget):
                    widget.setPlaceholderText(f'已分配 {len(self.channel_assignments)} 台')
                    widget.setCurrentIndex(-1)
                continue
            widget.setPlaceholderText('')
            outside = values.get(key) and values[key] not in items
            if outside and (key in ('channel', 'peer_channel') or not self.query_id):
                # Keep a now-incompatible selection visible until the operator corrects it.
                items = (values[key], *items)
                if not self.query_id and (dual or not key.startswith('peer_')):
                    unavailable.append(values[key])
            widget.set_options(items, values.get(key), allow_empty=key == 'channel')
        # Switching to dual mode can remove the previously selected authentication
        # from the common choices. Never convert its cached key to a password-only write.
        if values.get('security_mode') and not self.text('security_mode'):
            load_field(self.inputs['password'], '')
            self._edited.discard('password')
        secured = self.text('security_mode') not in ('None', 'OWE')
        self.form.setRowVisible(self.inputs['password'], secured)
        if self.peer_band:
            for key in _RADIO_FIELDS:
                self.form.setRowVisible(self.inputs['peer_' + key], dual)
        previous = self._conflict
        actual = {key: self.text(key) for key in options}
        actual.update(band=self.band, ssid_index=self.text('ssid_index'), dual_band_enabled=dual)
        self._conflict = (editor_wifi_conflict(self._shared, actual, six_ghz=not self.peer_band, assigned_channels=assigned)
                          if self._shared else '')
        if unavailable:
            self._conflict = f"保留的选项 {'、'.join(unavailable)} 超出手填范围，请改选、清空该项或重新查询"
        if not self._conflict:
            for row in self.channel_assignments:
                number = row['channel_id']
                profile = self._target_channels.get(str(number), {}).get('profile')
                if profile:
                    requested = dict(actual, **{key: row[key] for key in assigned})
                    issue = editor_wifi_conflict(profile, requested, six_ghz=not self.peer_band)
                    if issue:
                        self._conflict = f'{dut_label(number)} · {issue}'
                        break
        if self._conflict:
            self.feedback.setText(self._conflict, state='error')
        elif previous:
            self.feedback.setText(f'{self.band} 参数冲突已解除' if any(actual[k] for k in options) else '',
                                  state='completed')
        if previous != self._conflict:
            self.conflict_changed.emit()

    def settings(self):
        values = dict(band=self.band, ssid_index=self.text('ssid_index'))
        assigned = self._assigned_channel_fields()
        for key in ('ssid', 'password', 'security_mode', 'transmit_power', 'max_associations',
                    *_SWITCHES, *_RADIO_FIELDS):
            if key not in self.inputs or key in assigned:
                continue
            if key == 'password' and self.text('security_mode') in ('None', 'OWE'):
                continue
            value = field_value(self.inputs[key])
            if value is not None:
                normalize = key == 'max_associations' or (not self.peer_band and key in _MANUAL_6G_FIELDS)
                values[key] = value.strip() if normalize else value
                if not self.peer_band and key == 'channel':
                    values[key] = values[key].lower()
        if values.get('dual_band_enabled'):
            peer = {key: self.text('peer_' + key) for key in _RADIO_FIELDS
                    if 'peer_' + key not in assigned and self.text('peer_' + key)}
            if 'transmit_power' in values:
                peer['transmit_power'] = values['transmit_power']
            if peer:
                values['peer_radio'] = dict(band=self.peer_band, **peer)
        return values

    def _load_values(self, settings, *, keep_action=False):
        values = dict(settings)
        peer = values.pop('peer_radio', None) or {}
        values.update({'peer_' + key: peer[key] for key in _RADIO_FIELDS if key in peer})
        for key, widget in self.inputs.items():
            if key in ('ssid_index', 'ssid_increment_segment'):
                continue
            widget.setEnabled(True)
            if key == 'ssid_increment' and keep_action:
                continue
            if not isinstance(widget, OptionalChoice) or widget.switch:
                load_field(widget, values.get(key))
        self._apply_choices(values)
        # The user must choose the increment position again after any new query.
        self._reset_increment_segment()

    def clear_page(self):
        self.channel_assignments = ()
        self._load_values({})
        self._edited.clear()
        self.input_changed.emit()

    def invalidate_query(self, *, keep_slots=False):
        self.query_id = ''
        self._target_channels = {}
        self._shared = {key: self._shared[key] for key in ('ssid_slots', 'dual_ssid_slots')
                        if keep_slots and self._shared.get(key)}
        self.clear_page()
        self.feedback.clear()

    def invalidate_from_peer(self):
        """Drop stale query values while keeping independently typed settings."""
        self._target_channels = {}
        if not self.query_id:
            self._shared = {}
            self._set_slots(None)
            self.update_rules()
            return
        draft = {key: field_value(self.inputs[key]) for key in self._edited if key != 'ssid_increment'}
        segment = self.inputs['ssid_increment_segment']
        position = segment.currentData()
        if 'ssid' in draft:
            draft['ssid_increment'] = self.inputs['ssid_increment'].isChecked()
        self.query_id = ''
        self._shared = {}
        self._load_values(draft)
        if position is not None and draft.get('ssid_increment'):
            segment.setCurrentIndex(segment.findData(position))
        if not self._conflict:
            self.feedback.setText(f'{self.peer_band} 配置已提交，旧查询已失效，可重新查询或手动填写。', state='info')

    def set_query(self, query):
        if query['query_id'] == self.last_query_id:
            return
        self.last_query_id = query['query_id']
        if not query['all_succeeded'] or query['settings'] is None:
            self.invalidate_query()
            message = '查询未全部成功，已清空本页配置。可手动填写。'
            self.feedback.setText(message, state='error')
            return
        self.query_id = self.last_query_id
        self._shared = query['choices']
        self._target_channels = query.get('target_channels', {})
        self._edited.clear()
        self._load_values(query['settings'], keep_action=True)
        if not self._conflict:
            self.feedback.setText('已回填所选样机的共同参数，空白项不下发', state='completed')
