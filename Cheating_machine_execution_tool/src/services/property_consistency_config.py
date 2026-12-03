"""Read saved property settings without changing old projects on load."""
import configparser
import json
from pathlib import Path

from src.models.property_consistency import FILE_NAME, defaults, validate


def load_property_settings(directory, *, migrate_legacy=False):
    path = Path(directory) / FILE_NAME
    if path.is_symlink():
        raise ValueError('属性检测配置不能通过链接重定向')
    try:
        with path.open('rb') as stream:
            raw = stream.read(524289)
    except FileNotFoundError:
        return defaults()
    if len(raw) > 524288:
        raise ValueError('属性检测配置超出长度限制')
    try:
        value = json.loads(raw.decode('utf-8'))
        settings = validate(value)
        # Only the local configuration editor may initialize the old fields.
        # The query path never consults write-parameter credentials.
        if migrate_legacy and 'ubus_credentials' not in value:
            from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore
            try:
                old = SampleUpgradeSettingsStore(path.parent / 'sample_upgrade_settings.ini').load()
                candidate = dict(username=old.parameter_initial_username.strip(),
                    password=old.parameter_initial_password)
                settings = validate(dict(settings, ubus_credentials=candidate))
            except (OSError, ValueError, configparser.Error):
                # Invalid old write-parameter settings must not block this editor.
                pass
        return settings
    except (UnicodeError, json.JSONDecodeError, RecursionError, TypeError):
        raise ValueError('属性检测配置格式无效') from None
