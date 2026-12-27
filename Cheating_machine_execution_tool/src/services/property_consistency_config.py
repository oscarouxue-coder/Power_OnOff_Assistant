"""Read saved property settings without changing old projects on load."""
import configparser
import json
from pathlib import Path

from line_check_assistant.test_item_config_store import TELNET_SECTION, TelnetSettings
from src.models.property_consistency import FILE_NAME, defaults, require_property_login, simplify_rules, validate


def load_property_login(directory, settings):
    """Return only the selected project's Telnet login, never store defaults for missing credentials."""
    telnet = None
    if settings['enabled'] and settings.get('login_method') == 'telnet':
        path = Path(directory) / 'test_project_config.ini'
        if path.is_symlink():
            raise ValueError('属性检测 Telnet 配置不能通过链接重定向')
        # The general editor supplies defaults for incomplete INI sections. An
        # automatic login must never inherit an unsaved username or password.
        parser = configparser.RawConfigParser()
        parser.optionxform = str
        try:
            with path.open(encoding='utf-8') as stream:
                parser.read_file(stream)
            parser.defaults().clear()
            section = parser[TELNET_SECTION]
            telnet = TelnetSettings(
                port=section.getint('port'), timeout=section.getint('timeout'),
                telnet_no_user_password_flag=section.getint('telnet_no_user_password_flag', 0),
                user=section.get('user', ''), password=section.get('password', ''),
                input_user_flag=section.get('input_user_flag', ''),
                input_password_flag=section.get('input_password_flag', ''),
                login_success_flag=section.get('login_success_flag', ''),
                login_after_input_str=section.get('login_after_input_str', TelnetSettings.login_after_input_str))
        except (OSError, KeyError, ValueError, configparser.Error):
            raise ValueError('属性检测无法读取项目的 Telnet 登录设置，请核对并保存「测试配置 → Telnet」') from None
    require_property_login(settings, telnet)
    return telnet


def load_property_settings(directory, *, migrate_legacy=False, current_rules=False):
    path = Path(directory) / FILE_NAME
    if path.is_symlink():
        raise ValueError('属性检测配置不能通过链接重定向')
    try:
        with path.open('rb') as stream:
            raw = stream.read(524289)
    except FileNotFoundError:
        settings = defaults(include_templates=not current_rules)
        return simplify_rules(settings) if current_rules else settings
    if len(raw) > 524288:
        raise ValueError('属性检测配置超出长度限制')
    try:
        value = json.loads(raw.decode('utf-8'))
        settings = validate(value)
        # Only the local configuration editor may initialize the old fields.
        # The query path never consults write-parameter credentials.
        if migrate_legacy and settings['login_method'] == 'ubus' and 'ubus_credentials' not in value:
            from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore
            try:
                old = SampleUpgradeSettingsStore(path.parent / 'sample_upgrade_settings.ini').load()
                candidate = dict(username=old.parameter_initial_username.strip(),
                    password=old.parameter_initial_password)
                settings = validate(dict(settings, ubus_credentials=candidate))
            except (OSError, ValueError, configparser.Error):
                # Invalid old write-parameter settings must not block this editor.
                pass
        return simplify_rules(settings) if current_rules else settings
    except (UnicodeError, json.JSONDecodeError, RecursionError, TypeError):
        raise ValueError('属性检测配置格式无效') from None
