"""Resolve a ZCode session's local, verified model binding."""
from dataclasses import asdict
from pathlib import Path

from src.core.zcode_client import project_account_id, stored_profile
from src.models.ai_diagnostics import ProviderProfile
from src.services.ai_store import profile_fingerprint


_PROJECT_CONNECTIONS = 'qt_zcode_project_connections'


def follows_project_model(store):
    value = store.setting('qt_zcode_follow_project', None)
    if isinstance(value, bool):
        return value
    return workspace_default(store.models)


def workspace_default(models):
    return models.setting('qt_zcode_default_follow_project', not models.setting('qt_zcode_connection'))


def save_cli_path(models, entry):
    legacy = models.setting('qt_zcode_connection')
    old_entry = models.setting('qt_zcode_path', legacy.get('base_url') if isinstance(legacy, dict) else None)
    models.set_setting('qt_zcode_default_follow_project', workspace_default(models))
    if old_entry != entry:
        models.set_setting('qt_zcode_connection', None)
        models.set_setting(_PROJECT_CONNECTIONS, {})
    models.set_setting('qt_zcode_path', entry)


def selected_project_model(store):
    identifier = store.setting('selected_profile', '')
    return next((model for model in store.profiles() if model.id == identifier), None)


def _entry_stamp(path):
    stat = Path(path).stat()
    return [stat.st_size, stat.st_mtime_ns]


def _connection_for(store, source):
    saved = store.models.setting(_PROJECT_CONNECTIONS, {}).get(source.id)
    if not saved or saved['source_fingerprint'] != profile_fingerprint(source):
        return None
    profile = ProviderProfile(**saved['profile'])
    if store.models.setting('qt_zcode_path') == profile.base_url:
        try:
            if saved.get('entry_stamp') == _entry_stamp(profile.base_url):
                return profile
        except OSError:
            pass
    return None


def selected_zcode_profile(store):
    if not follows_project_model(store):
        return stored_profile(store)
    source = selected_project_model(store)
    return _connection_for(store, source) if source else None


def frozen_zcode_profile(store, frozen):
    account_id = project_account_id(frozen)
    if account_id is None:
        return stored_profile(store)
    if not hasattr(store, 'models'):
        return None
    source = next((model for model in store.profiles() if model.id == account_id), None)
    return _connection_for(store, source) if source else None


def remember_verified_model(store, source, tested):
    connections = store.models.setting(_PROJECT_CONNECTIONS, {})
    connections[source.id] = dict(source_fingerprint=profile_fingerprint(source), profile=asdict(tested),
                                  entry_stamp=_entry_stamp(tested.base_url))
    store.models.set_setting(_PROJECT_CONNECTIONS, connections)


def project_credentials(store, frozen, *, source=None):
    """Open only the original credential revision under the shared store lock."""
    with store.models.lock:
        current = next((p for p in store.profiles() if p.id == project_account_id(frozen)), None)
        if (current is None
                or (source is None and frozen_zcode_profile(store, frozen) != frozen)
                or (source is not None and profile_fingerprint(current) != profile_fingerprint(source))):
            raise ValueError('DUTPilot 模型配置已变化或删除，请重新测试连接')
        return current, store.key(current)
