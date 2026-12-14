"""Per-user Setup maintenance. Called by a private copy of the frozen launcher."""
from contextlib import ExitStack
from pathlib import Path
import shutil
import tempfile
import zipfile

from src.core.host_resource_lock import HostResourceBusy, HostResourceLock
from src.core.setup_package import digest_file, read_setup
from src.services.portable_update import (PAYLOAD_MANIFEST, PortableUpdate, atomic_record,
                                          newer, read_record, version)

KEY = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\DUTPilot'
MARKER = 'installation.json'
ROOT_FILES = ('DUTPilot.exe', 'Uninstall.exe', 'VERSION_INFO.txt', 'THIRD_PARTY_NOTICES.md',
              'BUILD_INFO.txt')


def registered_root():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as key:
            return Path(winreg.QueryValueEx(key, 'InstallLocation')[0])
    except FileNotFoundError:
        return None


def register(root, release):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, KEY) as key:
        for name, value in {
            'DisplayName': 'DUTPilot', 'DisplayVersion': release, 'InstallLocation': str(root),
            'DisplayIcon': str(root / 'DUTPilot.exe'), 'UninstallString': f'"{root / "Uninstall.exe"}"',
        }.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name in ('NoModify', 'NoRepair'):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, 1)


def _rollback_registration(root, current):
    if current:
        register(root, current)
    elif registered_root() == root:
        unregister()


def unregister():
    import winreg
    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, KEY)


def direct(path):
    if path.resolve() != path.absolute() or path.is_symlink():
        raise ValueError(f'目录或文件存在重定向，已停止操作：{path}')
    return path


def inventory(root):
    record = read_record(direct(root / MARKER))
    if (not isinstance(record, dict) or record.get('product') != 'DUTPilot'
            or Path(record.get('root', '')) != root):
        raise ValueError('此目录不属于已登记的安装版，请选择其他空目录')
    return record


def remember_payload(root, release):
    record = inventory(root)
    record['versions'][release] = digest_file(root / 'versions' / release / PAYLOAD_MANIFEST)
    atomic_record(root / MARKER, record)


def sync_version(root, release):
    """Keep the Windows display in sync with confirmed activation, including recovery."""
    if not (root / MARKER).is_file() or registered_root() != root:
        return
    record = inventory(root)
    if release not in record['versions']:
        raise ValueError('当前版本不在安装清单内')
    source = direct(root / 'versions' / version(release) / 'VERSION_INFO.txt')
    dest = direct(root / 'VERSION_INFO.txt')
    if source.is_file() and (not dest.exists() or digest_file(dest) == record['files'][dest.name]):
        if digest_file(source) != record['files'][dest.name] or not dest.exists():
            with tempfile.TemporaryDirectory(dir=root) as stage:
                replacement = Path(stage) / dest.name
                shutil.copyfile(source, replacement)
                replacement.replace(dest)
            record['files'][dest.name] = digest_file(dest)
            atomic_record(root / MARKER, record)
    register(root, release)


def _replace(cleanup, stack, stage, target, source=None):
    """Rollback all completed moves if another file or the registry is locked."""
    direct(target)
    if target.exists():
        # The backup must stay on the target volume, including redirected desktops.
        if target.parent != stage.parent:
            around = Path(cleanup.enter_context(tempfile.TemporaryDirectory(dir=target.parent)))
        else:
            around = stage
        old = around / ('backup-' + target.name)
        target.rename(old)
        stack.callback(old.rename, target)
    if source is not None:
        source.rename(target)
        stack.callback(target.rename, source)


def _shortcut(cleanup, stack, link, source):
    if not link.exists() and not source:
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    folder = Path(cleanup.enter_context(tempfile.TemporaryDirectory(dir=link.parent)))
    if source:
        shutil.copyfile(source, folder / link.name)
    _replace(cleanup, stack, folder, link, folder / link.name if source else None)


def _links(record, links, desktop):
    """Leave an existing portable shortcut alone, including on first migration."""
    names = record.setdefault('shortcuts', {})
    result = {}
    for name, original in links.items():
        alt = original.with_name('DUTPilot (安装版).lnk')
        path = alt if names.get(name) == alt.name else original
        enabled = name == 'menu' or desktop
        if not enabled and name not in record['files']:
            continue
        direct(path)
        if path.exists() and (not path.is_file() or digest_file(path) != record['files'].get(name)):
            if not enabled:
                record['files'].pop(name, None)
                continue
            if direct(alt).exists():
                raise ValueError(f'已有同名快捷方式，请先改名：{alt}')
            path = alt
        names[name] = path.name
        result[name] = path
    return result


def install(root, helper, links, setup, desktop, release):
    registered = registered_root()
    if registered and root != registered:
        raise ValueError(f'请在原位置修复或升级：{registered}')
    if not registered and root.exists() and any(root.iterdir()):
        raise ValueError('请选择空目录，不能覆盖便携版、项目或其他程序')
    record = inventory(root) if registered else dict(product='DUTPilot', root=str(root), files={}, versions={})
    update = PortableUpdate(root)
    direct(update.journal)
    state = read_record(update.journal) if registered else None
    if registered and (not state or 'trial' in state or 'pending' in state):
        raise ValueError('上次版本切换未确认，请从原快捷方式启动并安全退出后重试')
    current = version(state['current']) if state else None
    # The helper embedded by NSIS is the same launcher as in the inner ZIP.
    release = version(release)
    if current and newer(current, release):
        raise ValueError(f'当前已安装 {current}，禁止降级到 {release}')
    archive, _ = read_setup(setup, release, automatic=True)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        stage = Path(temp)
        payload = stage / 'payload'
        payload.mkdir()
        update.extract_payload(archive, release, payload, lambda: None)
        with zipfile.ZipFile(archive) as bundle:
            for name in ROOT_FILES:
                if name == 'Uninstall.exe':
                    shutil.copyfile(helper / name, stage / name)
                else:
                    (stage / name).write_bytes(bundle.read('DUTPilot_portable/' + name))
        if digest_file(stage / 'DUTPilot.exe') != digest_file(helper / 'Manager.exe'):
            raise ValueError('安装程序与内置启动器不一致')
        for name in ROOT_FILES:
            dest = direct(root / name)
            if dest.exists() and (not dest.is_file() or name not in record['files']):
                raise ValueError(f'存在未登记文件，已保留：{dest}')
        target = update.payload(release)
        if target.exists():
            if release not in record['versions']:
                raise ValueError('已有同名版本目录，未登记为安装文件')
            # Repair individual shipping files only. Retain operator additions and
            # back up modified originals outside the version before replacing them.
            old_files = read_record(direct(target / PAYLOAD_MANIFEST), {})
            if old_files and digest_file(target / PAYLOAD_MANIFEST) != record['versions'][release]:
                raise ValueError('版本清单已被修改，未覆盖原目录')
        links = _links(record, links, desktop)
        # Keep temporary directories alive until all undo actions have completed.
        with ExitStack() as cleanup, ExitStack() as rollback:
            for directory in (update.versions, update.control):
                if not directory.exists():
                    directory.mkdir()
                    rollback.callback(_empty, directory)
            if not target.exists():
                _replace(cleanup, rollback, stage, target, payload)
            else:
                for src in payload.rglob('*'):
                    if not src.is_file():
                        continue
                    relative = src.relative_to(payload)
                    dest = direct(target / relative)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.exists():
                        if not dest.is_file():
                            raise ValueError(f'文件名与原目录冲突：{dest}')
                        if digest_file(dest) == digest_file(src):
                            continue
                        if digest_file(dest) != old_files.get(relative.as_posix()):
                            backup = root / ('repair-backup-' + stage.name) / relative
                            backup.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copyfile(dest, backup)
                    _replace(cleanup, rollback, stage, dest, src)
            record['versions'][release] = digest_file(target / PAYLOAD_MANIFEST)
            for name in ROOT_FILES:
                dest = root / name
                if dest.exists() and digest_file(dest) != record['files'][name]:
                    backup = root / ('repair-backup-' + stage.name)
                    backup.mkdir(exist_ok=True)
                    shutil.copyfile(dest, backup / name)
                _replace(cleanup, rollback, stage, dest, stage / name)
                record['files'][name] = digest_file(dest)
            for name, path in links.items():
                enabled = name == 'menu' or desktop
                _shortcut(cleanup, rollback, path, helper / 'DUTPilot.lnk' if enabled else None)
                if enabled:
                    record['files'][name] = digest_file(path)
                else:
                    record['files'].pop(name, None)
            if current and current != release:
                state = dict(current=current, pending=release, previous=state.get('previous', ''))
            for path, value in ((root / MARKER, record), (update.journal, state or dict(current=release))):
                atomic_record(stage / path.name, value)
                _replace(cleanup, rollback, stage, path, stage / path.name)
            rollback.callback(_rollback_registration, root, current)
            register(root, current or release)
            rollback.pop_all()


def _remove_matching(path, expected):
    if direct(path).is_file() and digest_file(path) == expected:
        path.unlink()


def _empty(directory):
    try:
        directory.rmdir()
    except OSError:
        pass  # Operator additions are never recursively deleted.


def uninstall(root, links):
    if registered_root() != root:
        raise ValueError('无法确认安装位置，未执行卸载')
    record = inventory(root)
    update = PortableUpdate(root)
    # Validate control records and root paths before touching a working installation.
    receipt = read_record(direct(update.receipt))
    cached = None
    if receipt:
        cached = direct(update.cache_path(receipt['version'], receipt.get('setup')))
        if not isinstance(receipt.get('sha256'), str):
            raise ValueError('更新缓存记录已损坏，未执行卸载')
    for name in ROOT_FILES:
        direct(root / name)
        if name not in record['files']:
            raise ValueError('安装清单已损坏，未执行卸载')
    for path in (*links.values(), update.journal, update.control / 'first-run.json', update.control / 'ready.json'):
        direct(path)
    for release, digest in record['versions'].items():
        directory = update.payload(release)
        manifest = direct(directory / PAYLOAD_MANIFEST)
        if not manifest.is_file() or digest_file(manifest) != digest:
            continue
        folders = set()
        for name, expected in read_record(manifest).items():
            file = direct(directory / name)
            if directory not in file.resolve().parents:
                raise ValueError('安装清单中的路径超出版本目录')
            _remove_matching(file, expected)
            folders.update(p for p in file.parents if directory in p.parents)
        for folder in sorted(folders, key=lambda p: -len(p.parts)):
            _empty(folder)
        manifest.unlink()
        _empty(directory)
    _empty(update.versions)
    if cached:
        _remove_matching(cached, receipt['sha256'])
    for path in (update.receipt, update.journal, update.control / 'first-run.json', update.control / 'ready.json'):
        direct(path).unlink(missing_ok=True)
    _empty(update.control)
    for name, path in links.items():
        if name in record['files']:
            alt = path.with_name('DUTPilot (安装版).lnk')
            if record.get('shortcuts', {}).get(name) == alt.name:
                path = alt
            _remove_matching(path, record['files'][name])
    for name in ROOT_FILES:
        _remove_matching(root / name, record['files'][name])
    unregister()
    (root / MARKER).unlink()
    _empty(root)


def maintenance(helper, command, directory, menu, desktop, *args):
    root = direct(Path(directory))
    if not root.is_absolute() or root == root.parent or root.drive.startswith('\\'):
        raise ValueError('请选择本地磁盘上的独立安装目录')
    links = dict(menu=Path(menu) / 'DUTPilot.lnk', desktop=Path(desktop) / 'DUTPilot.lnk')
    try:
        with HostResourceLock(['portable:' + str(root)], reentrant=False), \
                HostResourceLock(['application:dutpilot'], namespace='workspace-instance-v1', reentrant=False):
            if command == '--dutpilot-uninstall':
                uninstall(root, links)
            else:
                setup, selected, release = args
                install(root, helper, links, Path(setup), selected == '1', release)
    except HostResourceBusy:
        raise RuntimeError('DUTPilot 正在运行或切换版本，请等待任务结束并安全退出工作台后重试。') from None
