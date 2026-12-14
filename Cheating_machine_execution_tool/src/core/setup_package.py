"""Read the offline installer as data. Never load its code or run its entry point."""
import ctypes
from ctypes import wintypes
import hashlib
import io
import json
from pathlib import Path
import zipfile

SETUP_NAME = 'DUTPilot_Setup.exe'
SETUP_FORMAT = 1
LAUNCHER_API = 1
MAX_ARCHIVE = 512 * 1024 * 1024


def digest_file(path, check=lambda: None):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            check()
            digest.update(chunk)
    return digest.hexdigest()


def _read_resources(path, expected_digest, check):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    ptr, word = ctypes.c_void_p, wintypes.DWORD

    def bind(name, result, *types):
        func = getattr(kernel, name)
        func.argtypes, func.restype = types, result
        return func

    load = bind('LoadLibraryExW', ptr, ctypes.c_wchar_p, ptr, word)
    close = bind('FreeLibrary', wintypes.BOOL, ptr)
    find = bind('FindResourceW', ptr, ptr, ptr, ctypes.c_wchar_p)
    size = bind('SizeofResource', word, ptr, ptr)
    resource = bind('LoadResource', ptr, ptr, ptr)
    lock = bind('LockResource', ptr, ptr)
    # LOAD_LIBRARY_AS_DATAFILE_EXCLUSIVE denies writes for the duration of verification.
    path = Path(path).resolve(strict=True)
    handle = load(str(path), None, 0x40)
    if not handle:
        raise ValueError('无法以只读方式打开安装包')
    try:
        if expected_digest and digest_file(path, check) != expected_digest.lower():
            raise ValueError('安装包 SHA256 校验失败，请重新下载')

        def read(number, limit):
            entry = find(handle, number, 'DUTPILOT')
            length = size(handle, entry) if entry else 0
            if not 0 < length <= limit:
                raise ValueError('安装包缺少有效的 DUTPilot 资源')
            data = resource(handle, entry)
            address = data and lock(data)
            if not address:
                raise ValueError('无法读取安装包资源')
            return ctypes.string_at(address, length)
        return read(101, 4096), read(102, MAX_ARCHIVE)
    finally:
        close(handle)


def read_setup(path, release, expected_digest=None, *, automatic=False, check=lambda: None):
    header, data = _read_resources(path, expected_digest, check)
    meta = json.loads(header.decode('utf-8'))
    if (not isinstance(meta, dict) or meta.get('product') != 'DUTPilot'
            or meta.get('version') != release or type(meta.get('launcher')) is not int
            or meta['launcher'] < 1 or type(meta.get('format')) is not int or meta['format'] < 1):
        raise ValueError('安装包产品或版本信息不匹配')
    if automatic and (meta['format'] != SETUP_FORMAT or meta['launcher'] > LAUNCHER_API):
        raise ValueError('需要新版启动器，请另存安装包，安全退出后手动覆盖安装')
    check()
    if hashlib.sha256(data).hexdigest() != meta.get('sha256') or not zipfile.is_zipfile(io.BytesIO(data)):
        raise ValueError('安装包内的运行文件校验失败')
    return io.BytesIO(data), meta
