"""Resolve a ZCode session's local, verified model binding."""
from dataclasses import asdict
from pathlib import Path
from functools import lru_cache

from src.core.zcode_client import installed_cli, make_profile, project_account_id, provider_file, stored_profile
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


@lru_cache(maxsize=32)
def _configured_profile(path, source, entry_identity, provider_identity):
    # File identities invalidate the cached digest when the CLI or provider changes.
    return make_profile(path, source)


def _file_identity(file):
    stat = Path(file).stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def configured_zcode_profile(store, source):
    saved = stored_profile(store)
    path = store.models.setting('qt_zcode_path', '') or (saved.base_url if saved else installed_cli())
    if not path:
        raise ValueError('ZCode CLI 未配置，请在模型连接中选择本机 CLI 路径')
    provider_identity = None if source else _file_identity(provider_file())
    profile = _configured_profile(path, source, _file_identity(path), provider_identity)
    tested = _connection_for(store, source) if source else saved
    if tested and profile_fingerprint(tested) == profile_fingerprint(profile):
        return tested
    return profile


def chat_zcode_profile(store):
    if not follows_project_model(store):
        return configured_zcode_profile(store, None)
    source = selected_project_model(store)
    if source is None:
        raise ValueError('请先保存并选择项目模型')
    return configured_zcode_profile(store, source)


def frozen_zcode_profile(store, frozen):
    account_id = project_account_id(frozen)
    if not hasattr(store, 'models'):
        return stored_profile(store) if account_id is None else None
    source = next((p for p in store.profiles() if p.id == account_id), None)
    if account_id and source is None:
        return None
    try:
        current = configured_zcode_profile(store, source)
    except (OSError, ValueError):
        return None
    return current if profile_fingerprint(current) == profile_fingerprint(frozen) else None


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
                or (source is None and frozen_zcode_profile(store, frozen) is None)
                or (source is not None and profile_fingerprint(current) != profile_fingerprint(source))):
            raise ValueError('DUTPilot 模型配置已变化或删除，请核对配置后新建会话')
        return current, store.key(current)
