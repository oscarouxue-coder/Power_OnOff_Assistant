"""Voice and TR069 forms for the project-scoped DUT dialog."""
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QCheckBox, QLineEdit

from src.models.dut_config_models import DutVoiceSettings
from src.models.dut_voice_tr069_form import voice_choice_options
from src.ui.qt.dut_optional_fields import OptionalChoice, OptionalDutPanel, field_value, load_field


VOICE_LABELS = {
    'line_index': '线路索引', 'account_enabled': 'SIP 账号开关',
    'display_name': '显示名称', 'auth_username': '认证账号', 'auth_password': '认证密码',
    'proxy_server': '代理服务器', 'proxy_port': '代理端口',
    'outbound_proxy': '出站代理', 'outbound_proxy_port': '出站代理端口',
    'registrar_server': '注册服务器', 'registrar_server_port': '注册服务器端口',
    'dtmf_method': 'DTMF', 'register_expires': '注册有效期', 'sip_mode': 'SIP 模式', 'digit_map': 'DigitMap',
}
TR069_LABELS = {
    'acs_url': 'ACS URL', 'acs_username': 'ACS 账号', 'acs_password': 'ACS 密码',
    'periodic_inform_enabled': '周期 Inform', 'periodic_inform_interval': 'Inform 间隔（秒）',
    'connection_request_enabled': 'HTTP 连接请求',
    'connection_request_username': '连接请求账号', 'connection_request_password': '连接请求密码',
    'certificate_enabled': '证书开关', 'manual_inform': '配置后手动 Inform',
}
_STRIPPED_FIELDS = ('proxy_server', 'proxy_port', 'outbound_proxy', 'outbound_proxy_port',
                    'registrar_server', 'registrar_server_port', 'register_expires',
                    'acs_url', 'periodic_inform_interval')


class DutVoiceTr069Panel(OptionalDutPanel):
    voice_batch_requested = Signal()

    def __init__(self, feature, parent=None):
        super().__init__(feature, parent)
        self.codecs = []
        self._choices = voice_choice_options(DutVoiceSettings()) if feature == 'voice' else {}
        self._supported = None
        self.voice_batch = None
        labels = VOICE_LABELS if feature == 'voice' else TR069_LABELS
        for key, title in labels.items():
            if key == 'manual_inform':
                widget = QCheckBox(title)
            elif key.endswith('_enabled'):
                widget = OptionalChoice(switch=True)
            elif key in self._choices:
                widget = OptionalChoice()
            else:
                widget = QLineEdit('1' if key == 'line_index' else '')
            self.inputs[key] = self.add_field(title, widget, password=key.endswith('_password'))
        if feature == 'voice':
            self.codecs = [self.add_field(f'编码 {index}', OptionalChoice()) for index in range(1, 6)]
            self.inputs['line_index'].textChanged.connect(self.query_index_changed)
        self._load_values({})
        self.finish_form()

    @property
    def line_index(self):
        return self.inputs['line_index'].text().strip() if self.feature == 'voice' else ''

    def settings(self):
        values = {}
        for key, widget in self.inputs.items():
            if key == 'line_index':
                values[key] = self.line_index
            elif key == 'manual_inform':
                values[key] = widget.isChecked()
            elif self._supported is None or key in self._supported:
                value = field_value(widget)
                if value is not None:
                    values[key] = value.strip() if key in _STRIPPED_FIELDS else value
        codecs = [item.currentText() for item in self.codecs]
        if any(codecs):
            values['codecs'] = codecs
        return values

    def _load_values(self, values, *, keep_action=False):
        for key, widget in self.inputs.items():
            if key == 'line_index':
                continue
            available = self._supported is None or key in self._supported
            widget.setEnabled(available)
            if key == 'manual_inform' and keep_action and available:
                continue
            value = values.get(key) if available else None
            if key in ('dtmf_method', 'sip_mode'):
                widget.set_options(self._choices.get(key, ()), value)
            else:
                load_field(widget, value)
        codecs = values.get('codecs', ())
        for index, widget in enumerate(self.codecs):
            widget.set_options(self._choices.get('codecs', ()), codecs[index] if index < len(codecs) else '')

    def clear_page(self):
        self.voice_batch = None
        self._load_values({})
        self.feedback.clear()
        self.input_changed.emit()

    def create_page_menu(self, field=None):
        menu = super().create_page_menu(field)
        if self.feature == 'voice':
            menu.addAction('批量配置语音账号', self.voice_batch_requested.emit)
            if self.voice_batch is not None:
                menu.addAction('取消本次语音账号分配', self.clear_voice_batch)
        return menu

    def set_voice_batch(self, batch):
        self.voice_batch = batch
        self.feedback.setText(f"已分配 {len(batch['assignments'])} 台 DUT 的语音账号", state='completed')
        self.input_changed.emit()

    def clear_voice_batch(self):
        self.voice_batch = None
        self.feedback.clear()

    def invalidate_query(self):
        self.query_id = ''
        if self.feature == 'voice':
            self._choices = voice_choice_options(DutVoiceSettings())
        self._supported = None
        self.clear_page()
        self.feedback.clear()

    def set_query(self, query):
        if query['query_id'] == self.last_query_id:
            return
        self.last_query_id = query['query_id']
        self.clear_voice_batch()
        if not query['all_succeeded'] or query['settings'] is None:
            self.invalidate_query()
            self.feedback.setText('查询未全部成功，已清空本页配置。可手动填写。', state='error')
            return
        self.query_id = self.last_query_id
        if self.feature == 'voice':
            self._choices = query['choices']
        else:
            self._supported = set(query['supported_fields'])
        self._load_values(query['settings'], keep_action=True)
        self.feedback.setText('已回填所选样机的共同参数，空白项不下发', state='completed')
