"""Portable update format 1. Only the launcher selects a running payload."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import sys
import tempfile
import uuid
import zipfile


def version(value):
    match = re.fullmatch(r'[vV]?([0-9]+\.[0-9]+\.[0-9]+)', str(value))
    if not match:
        raise ValueError('便携包版本格式无效')
    return match[1]


def newer(candidate, current):
    return tuple(map(int, version(candidate).split('.'))) > tuple(map(int, version(current).split('.')))


def file_version(path):
    header = path.read_text(encoding='utf-8-sig').splitlines()
    fields = header[0].split() if header else []
    if len(fields) < 2 or fields[0] != 'DUTPilot':
        raise ValueError('缺少 DUTPilot 版本信息')
    return version(fields[1])


def atomic_record(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + '.' + uuid.uuid4().hex)
    try:
        with pending.open('x', encoding='utf-8') as out:
            json.dump(value, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def read_record(path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default


def legacy_candidates(root):
    candidates = []
    for directory in root.parent.iterdir():
        if directory == root or directory.resolve() != directory:
            continue
        config = directory / 'Auto_power_on_off_tool/config'
        if (any((directory / n).is_file() for n in ('DUTPilot.exe', 'LineCheckAssistant.exe'))
                and (config / 'test_project_config.ini').is_file()):
            candidates.append(directory)
    return candidates


PAYLOAD_MANIFEST = 'PACKAGE_FILES.json'


def payload_files(directory):
    files = {}
    for path in directory.rglob('*'):
        if path.resolve() != path.absolute() or path.is_symlink():
            raise ValueError('运行目录包含链接，已保留原文件')
        if path.is_file() and path != directory / PAYLOAD_MANIFEST:
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            files[path.relative_to(directory).as_posix()] = digest.hexdigest()
    return files


RESTART_FOR_UPDATE = 73


def installed_root():
    if not getattr(sys, 'frozen', False) or os.environ.get('DUTPILOT_LAUNCHER') != '1':
        return None
    payload = Path(sys.executable).resolve().parent
    if payload.parent.name == 'versions' and (payload.parents[1] / 'DUTPilot.exe').is_file():
        return payload.parents[1]
    return None


REQUIRED = ('DUTPilot.exe', 'VERSION_INFO.txt', 'python39.dll', 'PySide6/Qt6Core.dll',
            'PySide6/Qt6Gui.dll', 'PySide6/Qt6Widgets.dll', 'PySide6/plugins/platforms/qwindows.dll',
            'CONFIRMED_CASES.json', 'Auto_power_on_off_tool/config/config.ini')


class PortableUpdate:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.control = self.root / '.dutpilot-update'
        self.versions = self.root / 'versions'
        if self.control.resolve() != self.control or self.versions.resolve() != self.versions:
            raise ValueError('更新目录含重定向，请核对便携目录')
        self.journal = self.control / 'activation.json'
        self.receipt = self.control / 'download.json'

    def payload(self, release):
        path = self.versions / version(release)
        if path.resolve() != path:
            raise ValueError('版本目录含重定向')
        return path

    def state(self):
        initial = file_version(self.root / 'VERSION_INFO.txt')
        return read_record(self.journal, dict(current=initial))

    def cache_path(self, release, setup=False):
        return self.control / (version(release) + ('.exe' if setup else '.zip'))

    def cached(self, current):
        record = read_record(self.receipt)
        if record is not None and (not isinstance(record, dict) or type(record.get('setup', False)) is not bool or
                not all(isinstance(record.get(k), str) for k in ('version', 'sha256', 'notes', 'date')) or
                not re.fullmatch(r'[0-9a-fA-F]{64}', record['sha256'])):
            raise ValueError('下载回执无效')
        if record and newer(record['version'], current) and self.cache_path(record['version'], record.get('setup')).is_file():
            return record
        return None

    def remember(self, update):
        release = version(update.latest_version)
        try:
            old = read_record(self.receipt)
        except ValueError:
            old = None
        from src.core.setup_package import SETUP_NAME
        setup = update.package_asset.name == SETUP_NAME
        atomic_record(self.receipt, dict(version=release, setup=setup, sha256=update.expected_sha256,
                                         notes=update.release_notes, date=update.published_at))
        if isinstance(old, dict) and old.get('version') != release:
            try:
                old_cache = self.cache_path(old['version'], old.get('setup'))
                from src.core.setup_package import digest_file
                if old_cache.is_file() and digest_file(old_cache) == old.get('sha256'):
                    old_cache.unlink()
            except (ValueError, KeyError, OSError):
                pass  # An obsolete cache must not invalidate the new verified download.

    def export(self, record, destination, overwrite, cancel):
        suffix = '.exe' if record.get('setup') else '.zip'
        if destination.suffix.lower() != suffix:
            raise ValueError(f'更新包必须保存为 {suffix} 文件')
        source = self.cache_path(record['version'], record.get('setup'))
        parents = destination.resolve().parents
        if (record.get('setup') and self.root in parents) or self.versions in parents:
            raise ValueError('请另存到程序目录以外的位置')
        if destination.resolve() == source.resolve():
            raise ValueError('请选择更新缓存以外的保存位置')
        pending = destination.with_name('.' + uuid.uuid4().hex + '.part')
        try:
            digest = hashlib.sha256()
            with source.open('rb') as incoming, pending.open('xb') as out:
                for chunk in iter(lambda: incoming.read(1024 * 1024), b''):
                    if cancel.is_set():
                        raise InterruptedError('已取消另存更新包')
                    out.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != record['sha256'].lower():
                raise ValueError('缓存 SHA256 校验失败，请重新下载')
            if overwrite:
                os.replace(pending, destination)
            else:
                pending.rename(destination)
            return destination
        finally:
            pending.unlink(missing_ok=True)

    @staticmethod
    def _parts(info):
        raw = info.filename.rstrip('/')
        parts = raw.split('/')
        if (not parts or parts[0] != 'DUTPilot_portable' or '\\' in raw or
                any(not part or part in ('.', '..') or part.endswith(('.', ' ')) or
                    any(ord(c) < 32 or c in '<>:"|?*' for c in part) or
                    PureWindowsPath(part).is_reserved() for part in parts) or
                stat.S_ISLNK(info.external_attr >> 16)):
            raise ValueError('更新包包含无效或重定向的文件路径')
        return parts

    def prepare(self, record, current, cancel):
        """Hash and extract from the same open file into a private staging directory."""
        release = version(record['version'])
        if not newer(release, current) or current != self.state()['current']:
            raise ValueError('当前版本已变化，请重新检查更新')
        self.control.mkdir(exist_ok=True)
        self.versions.mkdir(exist_ok=True)
        def check():
            if cancel.is_set():
                raise InterruptedError('已取消准备更新')
        setup = record.get('setup')
        cache = self.cache_path(release, setup)
        if setup:
            from src.core.setup_package import read_setup
            src, _ = read_setup(cache, release, record['sha256'], automatic=True, check=check)
        else:
            src = cache.open('rb')
        with src, tempfile.TemporaryDirectory(dir=self.control) as temp:
            if not setup:
                digest = hashlib.sha256()
                for chunk in iter(lambda: src.read(1024 * 1024), b''):
                    check()
                    digest.update(chunk)
                if digest.hexdigest() != record['sha256'].lower():
                    raise ValueError('缓存 SHA256 校验失败，请重新下载')
            stage = Path(temp) / 'payload'
            stage.mkdir()
            contents = self.extract_payload(src, release, stage, check)
            # Reuse an identical staged version after cancelled close or failed startup.
            dest = self.payload(release)
            if dest.exists():
                if read_record(dest / PAYLOAD_MANIFEST) != contents or payload_files(dest) != contents:
                    raise ValueError(f'已有同版本目录内容不同，已保留，请核对 {dest}')
            else:
                stage.rename(dest)
            if (self.root / 'installation.json').is_file():
                from src.services.windows_install import remember_payload
                remember_payload(self.root, release)
            return release

    @classmethod
    def extract_payload(cls, src, release, stage, check):
        seen = set()
        contents = {}
        with zipfile.ZipFile(src) as bundle:
            if len(bundle.infolist()) > 10000 or sum(item.file_size for item in bundle.infolist()) > 1024 ** 3:
                raise ValueError('更新包解压大小或文件数量超过限制')
            for info in bundle.infolist():
                check()
                parts = cls._parts(info)
                if info.is_dir() or parts[1:3] != ['versions', release]:
                    continue
                relative = '/'.join(parts[3:])
                if not relative or relative.casefold() in seen:
                    raise ValueError('更新包包含重复文件')
                seen.add(relative.casefold())
                target = stage / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                file_hash = hashlib.sha256()
                with bundle.open(info) as incoming, target.open('xb') as out:
                    for chunk in iter(lambda: incoming.read(1024 * 1024), b''):
                        check()
                        file_hash.update(chunk)
                        out.write(chunk)
                if relative != PAYLOAD_MANIFEST:
                    contents[relative] = file_hash.hexdigest()
            if not (stage / 'VERSION_INFO.txt').is_file() or 'DUTPilot_portable/VERSION_INFO.txt' not in bundle.namelist():
                raise ValueError('该 ZIP 缺少可切换的版本目录，请核对发布说明或另存后手动换版')
            if bundle.read('DUTPilot_portable/VERSION_INFO.txt') != (stage / 'VERSION_INFO.txt').read_bytes():
                raise ValueError('更新包入口与运行文件版本不一致')
        if file_version(stage / 'VERSION_INFO.txt') != release or any(not (stage / n).is_file() for n in REQUIRED):
            raise ValueError('更新包版本或 Qt 运行文件不完整')
        check()
        if read_record(stage / PAYLOAD_MANIFEST) != contents:
            raise ValueError('更新包文件清单与实际内容不一致')
        return contents

    def retire(self, release):
        """Remove only an unmodified, previously managed payload after committing its successor."""
        if not release:
            return
        state = self.state()
        if release in (state.get('current'), state.get('previous')):
            return
        directory = self.payload(release)
        manifest = read_record(directory / PAYLOAD_MANIFEST)
        if not manifest or not set(REQUIRED).issubset(manifest) or payload_files(directory) != manifest:
            return
        # Refuse unknown empty folders as well, including a new project location.
        expected_dirs = {parent for name in manifest for parent in (directory / name).parents if directory in parent.parents}
        if {p for p in directory.rglob('*') if p.is_dir()} != expected_dirs:
            return
        if directory.parent != self.root / 'versions' or directory.resolve() != directory:
            raise ValueError('旧版本目录超出便携目录')
        shutil.rmtree(directory)

    def queue_activation(self, release, current):
        state = self.state()
        if state['current'] != current or not newer(release, current) or 'trial' in state:
            raise ValueError('启动版本已变化，请重新检查更新')
        atomic_record(self.journal, dict(current=current, pending=version(release),
                                         previous=state.get('previous', '')))

    def acknowledge(self, current, token):
        state = self.state()
        if state.get('trial') == current and state.get('token') == token and token:
            atomic_record(self.control / 'ready.json', dict(version=current, token=token))
            return True
        return False


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='记录便携运行文件，用于保留修改过的旧目录')
    parser.add_argument('--write-build-manifest', type=Path, required=True)
    directory = parser.parse_args().write_build_manifest.resolve()
    if not all((directory / name).is_file() for name in REQUIRED):
        parser.error('新构建的运行文件不完整')
    atomic_record(directory / PAYLOAD_MANIFEST, payload_files(directory))
