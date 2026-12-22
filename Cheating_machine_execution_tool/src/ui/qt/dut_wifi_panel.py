"""WiFi partial configuration using the currently selected SSID and available choices."""
from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QLineEdit, QStyledItemDelegate

from src.models.dut_config_models import DUT_WIFI_BANDS
from src.models.dut_wifi_form import (WIFI_SSID_INDEX_OPTIONS, editor_wifi_choices, editor_wifi_conflict,
                                      wifi_choice_options, wifi_editor_defaults)
from src.services.dut_advanced_config_service import wifi_ssid_increment_choices
from src.ui.qt.dut_optional_fields import OptionalChoice, OptionalDutPanel, field_value, load_field


_SWITCHES = ('enabled', 'hidden', 'wmm_enabled', 'dual_band_enabled')
_RADIO_FIELDS = ('channel', 'channel_bandwidth', 'operating_mode')


class _SlotDelegate(QStyledItemDelegate):
    """Show slot details in the popup without changing the actual index text."""
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.text = index.data(Qt.ItemDataRole.ToolTipRole) or option.text


class DutWifiPanel(OptionalDutPanel):
    dual_changed = Signal(object)
    conflict_changed = Signal()

    def __init__(self, feature, parent=None):
        super().__init__(feature, parent)
        self.band = DUT_WIFI_BANDS[feature]
        self.peer_band = {'2.4G': '5G', '5G': '2.4G'}.get(self.band, '')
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
                    selector.addItem(f'{digits} → {next_ssid}', position)
            selector.setCurrentIndex(-1)
        self.form.setRowVisible(selector, selector.count() > 0)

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
        return bool((self.peer_band or self.query_id) and not self._conflict)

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
        if not self.query_id and self.peer_band:
            return self._fallback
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
            outside = values.get(key) and values[key] not in items
            if outside and (key in ('channel', 'peer_channel') or not self.query_id):
                # Keep a now-incompatible selection visible until the operator corrects it.
                items = (values[key], *items)
                if not self.query_id and (dual or not key.startswith('peer_')):
                    unavailable.append(values[key])
            self.inputs[key].set_options(items, values.get(key))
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
        self._conflict = (editor_wifi_conflict(self._shared, actual, six_ghz=not self.peer_band)
                          if self._shared else '')
        if unavailable:
            self._conflict = f"保留的选项 {'、'.join(unavailable)} 超出手填范围，请改选、清空该项或重新查询"
        if self._conflict:
            self.feedback.setText(self._conflict, state='error')
        elif previous:
            self.feedback.setText(f'{self.band} 参数冲突已解除' if any(actual[k] for k in options) else '',
                                  state='completed')
        if previous != self._conflict:
            self.conflict_changed.emit()

    def settings(self):
        values = dict(band=self.band, ssid_index=self.text('ssid_index'))
        for key in ('ssid', 'password', 'security_mode', 'transmit_power', 'max_associations',
                    *_SWITCHES, *_RADIO_FIELDS):
            if key not in self.inputs:
                continue
            if key == 'password' and self.text('security_mode') in ('None', 'OWE'):
                continue
            value = field_value(self.inputs[key])
            if value is not None:
                values[key] = value.strip() if key == 'max_associations' else value
        if values.get('dual_band_enabled'):
            peer = {key: self.text('peer_' + key) for key in _RADIO_FIELDS if self.text('peer_' + key)}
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
            widget.setEnabled(bool(self.peer_band or self.query_id))
            if key == 'ssid_increment' and keep_action:
                continue
            if not isinstance(widget, OptionalChoice) or widget.switch:
                load_field(widget, values.get(key))
        self._apply_choices(values)
        # The user must choose the increment position again after any new query.
        self._reset_increment_segment()

    def clear_page(self):
        self._load_values({})
        self._edited.clear()
        self.input_changed.emit()

    def invalidate_query(self, *, keep_slots=False):
        self.query_id = ''
        self._shared = {key: self._shared[key] for key in ('ssid_slots', 'dual_ssid_slots')
                        if keep_slots and self._shared.get(key)}
        self.clear_page()
        self.feedback.clear()

    def invalidate_from_peer(self):
        """Drop stale query values while keeping independently typed settings."""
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
            message = '查询未全部成功，已清空本页配置。' + ('可手动填写。' if self.peer_band else '请重新查询。')
            self.feedback.setText(message, state='error')
            return
        self.query_id = self.last_query_id
        self._shared = query['choices']
        self._edited.clear()
        self._load_values(query['settings'], keep_action=True)
        if not self._conflict:
            self.feedback.setText('已回填所选样机的共同参数，空白项不下发', state='completed')
