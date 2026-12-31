"""Bounded local report reads and create-only output for the interactive assistant."""
from contextlib import ExitStack, contextmanager
import codecs
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import uuid


MAX_BYTES = 128 * 1024
READ_SUFFIXES = frozenset(('.txt', '.md', '.log'))
_KEY = re.compile(
    r'''(?ix)(?<!\w)["']?(?:[a-z0-9_-]{0,64}?(?:password|passwd|passphrase|api[_-]?key|token|secret|username)|authorization|cookie|set-cookie|密码|口令|密钥|账号|用户名)["']?\s*[:=：]\s*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^,;\r\n}\]]+))''')
_PRIVATE_KEY = re.compile(r'-----BEGIN [^\r\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^\r\n]*PRIVATE KEY-----|$)')
_TOKEN = re.compile(r'(?i)\b(?:bearer\s+[\w.~/+=-]+|sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{12,}|xox[baprs]-[a-z0-9-]{10,})')
_URL_LOGIN = re.compile(r'(?i)\b(\w{2,12}://)[^/\s@]+:[^/\s@]+@')


def sanitize_report_text(value):
    if '\x00' in value or any(ord(ch) < 32 and ch not in '\t\r\n' for ch in value):
        raise ValueError('需要可读的普通文本')
    value = _PRIVATE_KEY.sub('[已隐藏私钥]', value)
    values = set()
    def mask(match):
        secret = next(s.strip() for s in match.groups() if s is not None)
        if len(secret) > 2:
            values.add(secret)
        return '[已隐藏认证字段]'
    value = _KEY.sub(mask, value)
    for secret in sorted(values, key=len, reverse=True):
        value = value.replace(secret, '[已隐藏]')
    return _TOKEN.sub('[已隐藏令牌]', _URL_LOGIN.sub(r'\1[已隐藏]@', value))


def _local_path(raw):
    raw = os.fspath(raw)
    if not isinstance(raw, str) or not raw.strip() or raw.startswith(('\\', '//')):
        raise ValueError('请选择本机普通路径')
    path = Path(raw)
    if os.name != 'nt' and ('\\' in raw or PureWindowsPath(raw).drive):
        raise ValueError('此路径不属于本机文件系统')
    if path.drive and not path.is_absolute():
        raise ValueError('驱动器相对路径不可用')
    for component in path.parts[1:] if path.anchor else path.parts:
        if (component in ('.', '..') or component.endswith(('.', ' ')) or PureWindowsPath(component).is_reserved()
                or any(ord(ch) < 32 or ch in '<>:"|?*' for ch in component)):
            raise ValueError('文件名包含不支持的路径成分')
    return path


@contextmanager
def _pin_windows_directory(path):
    # Without FILE_SHARE_DELETE the directory cannot be replaced while opening the child.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    list_directory_and_read_attributes = 0x01 | 0x80
    share_read_write = 0x01 | 0x02
    open_existing = 3
    directory_and_reparse_flags = 0x02000000 | 0x00200000
    handle = create(str(path), list_directory_and_read_attributes, share_read_write, None,
                    open_existing, directory_and_reparse_flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), '无法锁定本机目录')
    try:
        yield
    finally:
        close(handle)


def _regular(path, *, directory=False):
    info = path.lstat()
    if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or not directory and info.st_nlink != 1 or path.resolve(strict=True) != path):
        raise ValueError('路径包含重定向或不是独立的普通文件')


@contextmanager
def _parent(path, create=False):
    with ExitStack() as stack:
        for directory in (*reversed(path.parent.parents), path.parent):
            if create and directory == path.parent:
                directory.mkdir(exist_ok=True)
            if os.name == 'nt':
                stack.enter_context(_pin_windows_directory(directory))
            _regular(directory, directory=True)
        parent = None
        if os.name != 'nt':
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, parent)
        yield parent


@contextmanager
def _open_file(path, parent, create=False):
    if not create:
        _regular(path)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL) if create else os.O_RDONLY
    flags |= getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600) if parent is None else os.open(path.name, flags, 0o600, dir_fd=parent)
    with os.fdopen(fd, 'wb' if create else 'rb') as stream:
        _regular(path)
        actual = os.fstat(fd)
        if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1 or not os.path.samestat(path.stat(), actual):
            raise ValueError('所选文件在打开期间已变化')
        yield stream


def read_result_file(workspace, path):
    """Read up to 128 KiB from one explicit open-project log/history file or named chat report."""
    source = _local_path(path)
    reports = Path(workspace.directory) / 'chat_reports'
    if not source.is_absolute():
        if len(source.parts) != 1:
            raise ValueError('项目文件须指定绝对路径')
        source = reports / source
    roots = [reports]
    for ctx in tuple(workspace.projects.opened.values()):
        roots.extend((ctx.root / 'logs', ctx.history))
        if ctx.history != ctx.root / 'history' and source.is_relative_to(ctx.root / 'history'):
            source = ctx.relocated_path(source)
    if source.suffix.lower() not in READ_SUFFIXES or not any(root in source.parents for root in roots):
        raise ValueError('请选择已打开项目的日志、历史文本或当前工作区聊天报告')
    with _parent(source) as parent, _open_file(source, parent) as stream:
        data = stream.read(MAX_BYTES + 1)
    truncated = len(data) > MAX_BYTES
    data = data[:MAX_BYTES]
    encodings = ('utf-16',) if data.startswith((b'\xff\xfe', b'\xfe\xff')) else ('utf-8-sig', 'gb18030')
    for encoding in encodings:
        try:
            body = codecs.getincrementaldecoder(encoding)().decode(data, final=not truncated)
            break
        except UnicodeError:
            continue
    else:
        raise ValueError('文件不是支持编码的普通文本')
    if truncated:
        body = body.rpartition('\n')[0]
    return sanitize_report_text(body) + ('\n[仅显示开头 128 KiB 内的完整行]' if truncated else '')


def save_result_file(workspace, name, text):
    """Create one new report from the actual host-captured result and return its local path."""
    leaf = _local_path(name)
    if leaf.is_absolute() or len(leaf.parts) != 1 or leaf.suffix.lower() not in ('.txt', '.md'):
        raise ValueError('报告名称须为单个 .txt 或 .md 文件名')
    if not isinstance(text, str) or not text.strip() or len(text.encode('utf-8')) > MAX_BYTES:
        raise ValueError('没有可保存的结果，或文本超过 128 KiB')
    data = sanitize_report_text(text).encode('utf-8')
    target = Path(workspace.directory) / 'chat_reports' / leaf
    temporary = target.with_name(uuid.uuid4().hex + '.tmp')
    with _parent(target, create=True) as parent:
        with _open_file(temporary, parent, create=True) as stream:
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                temporary.unlink()
                raise
        try:
            # A reader sees the whole report. Concurrent writers cannot replace the winner.
            if os.name == 'nt':
                os.rename(temporary, target)
            else:
                os.link(temporary.name, target.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        finally:
            if os.name == 'nt':
                temporary.unlink(missing_ok=True)
            else:
                os.unlink(temporary.name, dir_fd=parent)
    return str(target)
