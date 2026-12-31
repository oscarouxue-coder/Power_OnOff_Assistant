"""Convert a closed project by moving its managed directories on the same volume."""
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from src.core.host_resource_lock import HostResourceBusy, HostResourceLock
from src.models.project import (DATA_DIRECTORY, FORMAT_VERSION, LAYOUT_JOURNAL, LEGACY_FORMAT_VERSION,
                                MANAGED_DIRECTORIES, PROJECT_FILE, ProjectContext, ProjectIdentity)
from src.services.power_worker_lifetime import guard_power_worker_review
from src.services.project_store import atomic_json


_CONVERTING = 0  # Older clients reject this temporary manifest before opening any project data.


def _entry(path, *, directory):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    attributes = getattr(info, 'st_file_attributes', 0)
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or path.resolve() != path):
        raise ValueError(f'路径类型不符或指向其他位置：{path}')
    return [info.st_dev, info.st_ino]


def _read(path):
    if _entry(path, directory=False) is None:
        raise ValueError(f'未找到项目文件：{path}')
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'项目文件格式不正确：{path}')
    return value


def _check_tree(path):
    with os.scandir(path) as children:
        for child in children:
            item = path / child.name
            directory = child.is_dir(follow_symlinks=False)
            _entry(item, directory=directory)
            if directory:
                _check_tree(item)


def _file_id(value):
    return isinstance(value, list) and len(value) == 2 and all(type(item) is int for item in value)


def _load_journal(journal):
    record = _read(journal)
    original = record.get('manifest')
    ProjectIdentity.from_manifest(original, versions=(LEGACY_FORMAT_VERSION,))
    entries = record.get('directories')
    token = record.get('token')
    stage_id = record.get('stage_id')
    if (not isinstance(token, str) or not re.fullmatch('[0-9a-f]{32}', token)
            or not isinstance(entries, dict) or 'revisions' not in entries
            or not all(name in MANAGED_DIRECTORIES and _file_id(key) for name, key in entries.items())
            or (stage_id is not None and not _file_id(stage_id))):
        raise ValueError(f'整理记录无法核实，请保留现场：{journal}')
    return record


def _stage(root, record):
    return root / ('.dutpilot-layout-' + record['token'])


def _move(source, target):
    if _entry(target, directory=True) is not None:
        raise ValueError(f'整理遇到重名目录，已保留现场：{target}')
    source.rename(target)


def _located_directories(root, container, record):
    """Verify the full move ledger before changing anything during recovery."""
    if container is not None:
        for path in container.iterdir():
            if path.name not in record['directories']:
                raise ValueError(f'整理临时目录出现未知内容，已保留现场：{path}')
    moved = []
    for name in MANAGED_DIRECTORIES:
        original = root / name
        target = container / name if container is not None else None
        source_id = _entry(original, directory=True)
        target_id = _entry(target, directory=True) if target is not None else None
        expected = record['directories'].get(name)
        if expected is not None and source_id is None and target_id == expected:
            moved.append((original, target))
        elif source_id != expected or target_id is not None:
            raise ValueError(f'原目录或整理目标已变化，已保留现场：{original}')
    return moved


def _recover(root, journal, record, current, emit):
    original = record['manifest']
    committed = {**original, 'format_version': FORMAT_VERSION}
    manifest = root / PROJECT_FILE
    stage, data = _stage(root, record), root / DATA_DIRECTORY
    stage_id, data_id = _entry(stage, directory=True), _entry(data, directory=True)
    recorded_id = record.get('stage_id')
    if ((stage_id is not None and data_id is not None)
            or (stage_id is not None and recorded_id is not None and stage_id != recorded_id)
            or (data_id is not None and data_id != recorded_id)):
        raise ValueError(f'整理目录已变化，已保留现场：{root}')
    if current == committed:
        if data_id is None or len(_located_directories(root, data, record)) != len(record['directories']):
            raise ValueError(f'整理后的数据目录无法核实，已保留现场：{data}')
        journal.unlink()
        emit('[项目目录整理] 已完成：' + original['name'])
        return '项目目录已整理，可以重新打开项目'
    if current not in (original, {**original, 'format_version': _CONVERTING}):
        raise ValueError(f'整理期间项目清单已变化，已保留现场：{manifest}')
    container = data if data_id is not None else stage if stage_id is not None else None
    moved = _located_directories(root, container, record)
    if moved and recorded_id is None:
        raise ValueError(f'整理临时目录的归属无法核实，已保留现场：{stage}')
    for source, target in reversed(moved):
        _move(target, source)
        emit(f'[项目目录整理] 已还原 {source.name}')
    if container is not None:
        container.rmdir()
    if current != original:
        atomic_json(manifest, original)
    journal.unlink()
    emit('[项目目录整理] 已恢复旧目录：' + original['name'])
    return '已恢复旧目录。可以重新打开项目，或再次发起整理'


def _convert(store, root, journal, original, context):
    data = root / DATA_DIRECTORY
    if _entry(data, directory=True) is not None:
        raise ValueError(f'已存在同名目录，请先核对其用途：{data}')
    directories = {}
    for name in MANAGED_DIRECTORIES:
        candidate = root / name
        identity = _entry(candidate, directory=True)
        if identity is not None:
            _check_tree(candidate)
            directories[name] = identity
    config = context.saved_root / 'Auto_power_on_off_tool/config'
    if _entry(config, directory=True) is None:
        raise ValueError(f'项目缺少已保存的配置：{config}')

    manifest = root / PROJECT_FILE
    record = dict(manifest=original, directories=directories, token=uuid4().hex)
    stage = _stage(root, record)
    atomic_json(journal, record)
    emit = store.emit
    try:
        atomic_json(manifest, {**original, 'format_version': _CONVERTING})
        stage.mkdir()
        record['stage_id'] = _entry(stage, directory=True)
        atomic_json(journal, record)
        for name, identity in directories.items():
            if _entry(root / name, directory=True) != identity:
                raise ValueError(f'整理前项目目录已变化：{root / name}')
            _move(root / name, stage / name)
            emit(f'[项目目录整理] 已移动 {name} → {DATA_DIRECTORY}/{name}')
        if len(_located_directories(root, stage, record)) != len(directories):
            raise ValueError(f'整理后的目录核对失败：{stage}')
        _move(stage, data)
        converted = {**original, 'format_version': FORMAT_VERSION}
        store._validate_paths(ProjectContext(root, ProjectIdentity.from_manifest(converted), store.source_root))
        atomic_json(manifest, converted)
    except (OSError, ValueError) as error:
        emit(f'[项目目录整理] 移动失败，开始恢复：{error}')
        try:
            _recover(root, journal, _load_journal(journal), _read(manifest), emit)
        except (OSError, ValueError) as recovery_error:
            raise ValueError(f'整理未完成，现场已保留。请重试整理以恢复，或核对路径 {root}。{recovery_error}') from error
        raise ValueError(f'整理失败，已恢复旧目录。{error}') from error
    return _recover(root, journal, record, converted, emit)


def migrate_project_layout(store, selected):
    supplied = Path(selected).absolute()
    if supplied.resolve() != supplied or supplied.name.casefold() != PROJECT_FILE:
        raise ValueError('请选择项目根目录中的 project.linecheck.json，项目路径须为实体目录')
    root, manifest = supplied.parent, supplied
    journal = root / LAYOUT_JOURNAL
    current = _read(manifest)
    identity = ProjectIdentity.from_manifest(current, versions=(_CONVERTING, LEGACY_FORMAT_VERSION, FORMAT_VERSION))
    emit = store.emit
    emit(f'[项目目录整理] 开始核对：{identity.name} · {root}')
    try:
        with HostResourceLock(['project:' + identity.project_id], reentrant=False):
            if _read(manifest) != current:
                raise ValueError('项目清单已变化，请重新选择项目')
            # The lease also excludes other instances and standalone project windows.
            context = ProjectContext(root, identity, store.source_root)
            guard_power_worker_review(context)
            if _entry(journal, directory=False) is not None:
                return _recover(root, journal, _load_journal(journal), current, emit)
            context = store.read_saved_context(root, expected_project_id=identity.project_id)
            if context.identity.format_version == FORMAT_VERSION:
                emit('[项目目录整理] 已采用新目录，跳过：' + identity.name)
                return '该项目已使用精简目录'
            return _convert(store, root, journal, current, context)
    except HostResourceBusy as error:
        emit('[项目目录整理] 项目占用或独占保护不可用，已停止：' + identity.name)
        raise ValueError('请先在所有 DUTPilot 实例中关闭该项目。若仍无法整理，请核对项目独占保护。') from error
    except (OSError, ValueError) as error:
        emit(f'[项目目录整理] 未完成：{error}')
        if isinstance(error, OSError):
            raise ValueError(f'无法完成目录整理，请核对路径和访问权限：{root}。{error}') from error
        raise
