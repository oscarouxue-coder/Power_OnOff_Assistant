"""Run the original release checker outside the workspace command queue."""
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from src.services.portable_update import PortableUpdate, installed_root
import re
import sys
import threading
from typing import Optional

from src.models.app_update import AppUpdateProgress
from src.core.setup_package import SETUP_NAME
from src.services.app_update_service import AppUpdateCancelled, AppUpdateError, AppUpdateService
from src.services.project_store import atomic_json


def qt_release_version(source_root):
    if getattr(sys, 'frozen', False):
        version_path = Path(sys.executable).resolve().parent / 'VERSION_INFO.txt'
    else:
        version_path = Path(source_root) / 'line_check_assistant/packaging_assets/QT_VERSION_INFO.txt'
    try:
        match = re.search(r'^DUTPilot [vV]?(\d+\.\d+\.\d+)(?=\s|$)',
                          version_path.read_text(encoding='utf-8-sig'), re.MULTILINE)
    except OSError as error:
        raise AppUpdateError('无法读取 DUTPilot 版本说明') from error
    if not match:
        raise AppUpdateError('无法识别 DUTPilot 当前版本')
    return match[1]


@dataclass
class _UpdateTask:
    kind: str
    cancel: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    progress: Optional[AppUpdateProgress] = None
    result: Optional[tuple] = None
    future: Optional[Future] = None

    def report(self, progress):
        with self.lock:
            self.progress = progress


class QtAppUpdate:
    def __init__(self, source_root, log, service_factory=AppUpdateService):
        self.source_root = source_root
        self._write_log = log
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='qt-app-update')
        self._last_action_log = None
        self._last_auto_failure = ''
        root = installed_root()
        self.portable = PortableUpdate(root) if root else None
        self.service_factory = service_factory
        self.task = None

    @property
    def idle(self):
        return self.task is None

    def log(self, message):
        """Enqueue an operator action from the GUI, ordered with check and download."""
        self._last_action_log = self._worker.submit(self._write_log, message)

    def save_discovery(self, path, snapshot):
        # Share the ordered writer and its shutdown barrier. No disk flush on the UI thread.
        def save():
            try:
                atomic_json(path, snapshot)
            except OSError as error:
                self._write_log(f'[检查更新] 无法保存自动检查记录：{error}')

        self._last_action_log = self._worker.submit(save)

    @property
    def pending_work(self):
        return not self.idle or self._last_action_log is not None and not self._last_action_log.done()

    def finish_close(self):
        if self.pending_work:
            return False
        self._worker.shutdown(wait=False)
        return True

    def start(self, kind, *arguments):
        if not self.idle:
            return False
        task = _UpdateTask(kind)
        task.future = self._worker.submit(self._run, task, arguments)
        self.task = task
        return True

    def cancel(self):
        if self.task is not None:
            self.task.cancel.set()

    def poll(self):
        task = self.task
        if task is None:
            return None, None
        with task.lock:
            progress, task.progress = task.progress, None
        if not task.future.done():
            return progress, None
        self.task = None
        return progress, (task.kind, *(task.result or ('error', '更新任务意外退出，请重试。')))

    def _run(self, task, arguments):
        service = None
        try:
            if task.kind in ('check', 'auto_check', 'download', 'cache'):
                service = self.service_factory()
            if task.kind == 'prepare':
                record, = arguments
                self._write_log('[检查更新] 开始复核缓存并准备新版运行目录。')
                value = self.portable.prepare(record, qt_release_version(self.source_root), task.cancel)
                summary = '新版运行目录已准备，等待工作台安全退出'
            elif task.kind == 'export':
                value = self.portable.export(*arguments, task.cancel)
                summary = f'更新包已校验并另存至 {value}'
            elif task.kind in ('check', 'auto_check'):
                version = qt_release_version(self.source_root)
                if task.kind == 'auto_check':
                    self._write_log(f'[检查更新] 开始自动检查，当前版本 {version}。')
                    value = service.check_for_update(version, task.cancel, log=self._write_log,
                        manifest_only=True, minimum_latest_version=arguments[0])
                    self._last_auto_failure = ''
                else:
                    self._write_log(f'[检查更新] 开始手动检查，当前版本 {version}。')
                    value = service.check_for_update(version, task.cancel, log=self._write_log,
                        refresh=bool(arguments and arguments[0]),
                        minimum_latest_version=arguments[1] if len(arguments) > 1 else '')
                summary = f'发现新版 {value.latest_version}' if value.update_available else '当前已是最新版本'
            else:
                update, destination, overwrite = arguments
                if task.kind == 'cache':
                    destination = self.portable.cache_path(update.latest_version, update.package_asset.name == SETUP_NAME)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                elif self.portable and self.portable.root in destination.resolve().parents:
                    raise AppUpdateError('请另存到程序目录以外的位置')
                self._write_log(f'[检查更新] 开始下载 {update.latest_version}。')
                value = service.download_update(update, destination, task.cancel, task.report, overwrite=overwrite, log=self._write_log)
                if task.kind == 'cache':
                    self.portable.remember(update)
                summary = f'下载成功，SHA256 校验通过：{value}'
            self._write_log(f'[检查更新] {summary}。')
            task.result = ('success', value)
        except (AppUpdateCancelled, InterruptedError) as error:
            self._write_log(f'[检查更新] 操作已取消：{error}')
            task.result = ('cancelled', str(error))
        except Exception as error:
            message = str(error) if isinstance(error, AppUpdateError) else f'更新操作异常：{error}'
            if task.kind == 'auto_check':
                if message != self._last_auto_failure:
                    self._write_log(f'[检查更新] 自动检查失败，等下个周期再试：{message}')
                self._last_auto_failure = message
            else:
                self._write_log(f'[检查更新] 失败：{message}')
            task.result = ('error', message)
        finally:
            if service is not None:
                try:
                    service.close()
                except Exception as error:
                    self._write_log(f'[检查更新] 关闭网络会话异常：{error}')
