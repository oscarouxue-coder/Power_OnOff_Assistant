"""Manual update check, verified download and cooperative Qt shutdown."""
from pathlib import Path
import os

from PySide6.QtCore import QStandardPaths, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QMessageBox, QPlainTextEdit, QProgressBar, QVBoxLayout

from src.models.app_update import UpdateProgressStage
from src.services.qt_app_update import QtAppUpdate, qt_release_version
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.theme import button, label


def _size(value):
    if value < 1024:
        return f'{value} B'
    if value < 1024 * 1024:
        return f'{value / 1024:.1f} KiB'
    return f'{value / (1024 * 1024):.1f} MiB'


class AppUpdateDialog(QDialog):
    def __init__(self, controller):
        super().__init__(controller.workspace.window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.controller = controller
        self.update = None
        self.saved_path = None
        self.record = None
        self.setWindowTitle('DUTPilot · 检查更新')
        available = self.screen().availableGeometry()
        self.resize(min(680, int(available.width() * .94)), min(520, int(available.height() * .90)))
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'upload', '检查软件更新'))
        self.summary = label('', 'muted')
        self.release_date = label('', 'muted')
        self.status = label('', 'muted')
        hint = label('请在测试结束并退出旧版后，将 ZIP 完整解压到新目录。先备份旧版配置，再按便携包说明迁移本机配置。', 'muted')
        for widget in (self.summary, self.release_date, self.status, hint):
            widget.setTextFormat(Qt.TextFormat.PlainText)
            widget.setWordWrap(True)
        layout.addWidget(self.summary)
        layout.addWidget(self.release_date)
        layout.addWidget(label('更新说明'))
        self.notes = QPlainTextEdit()
        self.notes.setAccessibleName('更新说明')
        self.notes.setReadOnly(True)
        layout.addWidget(self.notes, 1)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        layout.addWidget(hint)
        hint.setVisible(controller.worker.portable is None)
        row = QHBoxLayout()
        row.addStretch()
        self.export = button('另存更新包…', self._export)
        row.addWidget(self.export)
        self.export.hide()
        self.refresh = button('重新检查', self.controller.check)
        row.addWidget(self.refresh)
        self.refresh.hide()
        self.primary = button('打开所在文件夹', self._primary, 'primary')
        self.dismiss = button('暂不下载', self._dismiss)
        self.primary.setMinimumWidth(self.primary.sizeHint().width())
        self.dismiss.setMinimumWidth(self.dismiss.sizeHint().width())
        self.primary.setText('重新检查')
        self.dismiss.setText('关闭')
        row.addWidget(self.primary)
        row.addWidget(self.dismiss)
        layout.addLayout(row)

    def _export(self):
        self.controller.download(offline=True)

    def cached(self, record):
        self.record = record
        self.summary.setText(f'已下载新版 {record["version"]}')
        self.notes.setPlainText(record['notes'])
        self.release_date.setText(record['date'])
        self.release_date.setVisible(bool(record['date']))
        self.progress.setValue(100)
        self.dismiss.setText('稍后')
        self.primary.setText('重启并更新')
        self.refresh.show()
        self.export.show()
        self.show_availability()

    def show_availability(self):
        reason = self.controller.blocked_reason()
        self.primary.setEnabled(not reason)
        status = reason or '新版已就绪，可在保存工作后重启。'
        if self.status.text() != status:
            self.status.setText(status)

    def _primary(self):
        if self.record is not None:
            if not self.controller.blocked_reason():
                self.controller._start('prepare', self.record)
            return
        if self.saved_path is not None:
            directory = self.saved_path.parent
            if QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
                self.controller.worker.log(f'[检查更新] 已打开下载目录：{directory}')
            else:
                self.status.setText('无法打开下载目录，请从资源管理器打开保存位置。')
                self.controller.worker.log('[检查更新] 打开下载目录失败。')
        elif self.update is not None:
            self.controller.download()
        else:
            self.controller.check()

    def _dismiss(self):
        task = self.controller.worker.task
        if task is not None and task.kind in ('download', 'cache', 'prepare'):
            self.controller.worker.cancel()
            self.status.setText('正在取消，等待网络读取和临时文件清理…')
            self.dismiss.setEnabled(False)
        else:
            self.close()

    def starting(self, kind):
        self.primary.setEnabled(False)
        self.export.hide()
        self.refresh.hide()
        self.dismiss.setText('取消')
        self.progress.setValue(0)
        if kind == 'check':
            self.update = self.saved_path = self.record = None
            self.summary.clear()
            self.release_date.hide()
            self.primary.setText('重新检查')
            self.notes.clear()
            self.status.setText('正在检查最新正式版本…')
        else:
            message = {'prepare': '正在校验并解压新版…', 'export': '正在校验并另存更新包…'}
            self.status.setText(message.get(kind, '正在下载更新包…'))

    def show_progress(self, progress):
        total = progress.total_bytes
        percent = min(100, progress.completed_bytes * 100 // total) if total else 0
        phase = '正在校验 SHA256' if progress.stage == UpdateProgressStage.VERIFYING else '正在下载'
        size = _size(progress.completed_bytes)
        if total:
            size += f' / {_size(total)}（{percent}%）'
        self.progress.setValue(percent)
        if not self.controller.worker.task.cancel.is_set():
            self.status.setText(f'{phase} · {size}')

    def finish(self, kind, outcome, payload):
        self.primary.setEnabled(True)
        self.dismiss.setText('关闭')
        self.dismiss.setEnabled(True)
        if outcome != 'success':
            self.record = None
            self.refresh.setVisible(self.controller.worker.portable is not None)
            self.status.setText(payload)
            self.primary.setText('重新下载' if self.update else '重新检查')
        elif kind == 'check':
            self.summary.setText(f'当前版本 {payload.current_version}    最新版本 {payload.latest_version}')
            self.release_date.setText(f'发布日期 {payload.published_at or "未提供"}')
            self.release_date.show()
            self.notes.setPlainText(payload.release_notes or '此版本未填写更新说明。')
            if payload.update_available:
                self.update = payload
                self.status.setText(f'发现新版本，便携包大小 {_size(payload.package_asset.size)}。')
                self.primary.setText('下载')
                self.export.setVisible(self.controller.worker.portable is not None)
                self.dismiss.setText('暂不下载')
            else:
                self.status.setText('当前已是最新版本。')
                self.primary.setText('重新检查')
        else:
            self.record = None
            self.saved_path = payload
            self.status.setText(f'下载成功，SHA256 校验通过。\n保存位置 {payload}')
            self.progress.setValue(100)
            self.primary.setText('打开所在文件夹')


class AppUpdateController:
    def __init__(self, workspace, source_root):
        self.workspace = workspace
        self.worker = QtAppUpdate(source_root, workspace.adapter.record_update_log)
        self.dialog = None
        self.restart_version = None
        self.trial_token = os.environ.get('DUTPILOT_UPDATE_TRIAL', '') if self.worker.portable else ''

    def workspace_ready(self):
        if self.worker.portable:
            QTimer.singleShot(0, self._confirm_startup)

    def _confirm_startup(self):
        if self.workspace.closing or not self.workspace.ready:
            return
        portable = self.worker.portable
        try:
            current = qt_release_version(self.worker.source_root)
            notice = os.environ.get('DUTPILOT_UPDATE_NOTICE', '')
            if self.trial_token:
                if not portable.acknowledge(current, self.trial_token):
                    raise ValueError('启动回执与候选版本不一致')
                notice = '工作区已就绪，已更新至 ' + current
            if notice:
                self.worker.log('[检查更新] ' + notice)
                self.workspace.window.statusBar().showMessage(notice, 15000)
            if self.workspace.adapter.missing_projects:
                message = '部分项目目录已移动，请从「项目 → 最近项目 → 重新定位」选择原项目文件。'
                self.worker.log('[检查更新] ' + message)
                self.workspace.window.statusBar().showMessage(message, 20000)
            if not self.trial_token and not self.workspace.window.projects:
                self._offer_import(portable)
        except (OSError, ValueError, RuntimeError) as error:
            self.worker.log(f'[检查更新] 启动确认失败：{error}')
            self.workspace.window.statusBar().showMessage(str(error), 15000)
            if self.trial_token:
                self.workspace.request_close()

    def _offer_import(self, portable):
        marker = portable.control / 'first-run.json'
        if marker.is_file():
            return
        from src.services.portable_update import legacy_candidates, atomic_record
        candidates = legacy_candidates(portable.root)
        prompt = '是否将旧单项目配置导入独立项目？以后也可从「项目 → 导入旧配置目录」办理。'
        source = candidates[0] if len(candidates) == 1 else None
        if source:
            prompt += '\n检测到旧程序目录：' + str(source)
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        answer = QMessageBox.question(self.workspace.window, '首次使用 · 迁移旧配置', prompt, yes | no, no)
        if answer == yes:
            self.workspace.import_legacy_project(str(source) if source else None)
        atomic_record(marker, dict(offered=True))

    def open(self):
        if not self.workspace.ready or self.workspace.closing:
            return
        if self.dialog is None:
            if not self.worker.idle:
                self.workspace.window.statusBar().showMessage('正在等待更新任务收尾', 5000)
                return
            if self.worker.portable:
                self.workspace.adapter.watch_update_tasks = True
            self.dialog = AppUpdateDialog(self)
            self.dialog.finished.connect(self._closed)
            try:
                cached = self.worker.portable and self.worker.portable.cached(qt_release_version(self.worker.source_root))
            except (KeyError, TypeError, ValueError, RuntimeError, OSError) as error:
                cached = None
                self.worker.log(f'[检查更新] 无法读取更新缓存，将重新检查：{error}')
            if cached:
                self.dialog.cached(cached)
            else:
                self.check()
        self.dialog.showNormal()
        self.dialog.raise_()

    def _start(self, kind, *arguments):
        if self.dialog is not None and not self.workspace.closing:
            try:
                if self.worker.start(kind, *arguments):
                    self.dialog.starting(kind)
            except RuntimeError:
                self.dialog.finish(kind, 'error', '无法启动更新任务，请重试。')

    def check(self):
        self._start('check')

    def blocked_reason(self):
        for project in self.workspace.window.projects:
            if project.active_task_count:
                return f'{project.name} 有运行中任务，结束后可更新。'
        return self.workspace.adapter.update_blocker

    def download(self, offline=False):
        dialog = self.dialog
        if dialog is None or not self.worker.idle or (dialog.update is None and not dialog.record) or self.workspace.closing:
            return
        update = dialog.update
        if self.worker.portable and not offline:
            self._start('cache', update, None, True)
            return
        location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        release = dialog.record['version'] if dialog.record else update.latest_version
        default_path = Path(location) / f'DUTPilot_portable_{release}.zip'
        name, _ = QFileDialog.getSaveFileName(dialog, '保存新版本便携包', str(default_path), 'ZIP 压缩包 (*.zip)',
                                             options=QFileDialog.Option.DontConfirmOverwrite)
        if self.dialog is not dialog or self.workspace.closing:
            return
        if not name:
            self.worker.log('[检查更新] 已跳过下载：未选择保存位置。')
            return
        destination = Path(name)
        if not destination.suffix:
            destination = destination.with_suffix('.zip')
        overwrite = destination.exists()
        if overwrite:
            yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
            if QMessageBox.question(dialog, '确认覆盖文件', f'下载和校验成功后覆盖以下文件？\n{destination}', yes | no, no) != yes:
                self.worker.log('[检查更新] 已跳过下载：取消覆盖已有文件。')
                return
        if self.dialog is dialog and dialog.update is update:
            if dialog.record:
                self._start('export', dialog.record, destination, overwrite)
            else:
                self._start('download', update, destination, overwrite)

    def _closed(self, _result):
        dialog, self.dialog = self.dialog, None
        self.workspace.adapter.watch_update_tasks = False
        if not self.worker.idle:
            self.worker.cancel()
        elif dialog.record and not self.workspace.closing:
            self.worker.log('[检查更新] 已选择稍后更新，保留已下载版本。')
        elif dialog.update is not None and dialog.saved_path is None and not self.workspace.closing:
            self.worker.log('[检查更新] 已跳过下载：暂不下载。')

    def begin_close(self):
        self.worker.cancel()
        if self.dialog is not None:
            self.dialog.close()

    def poll(self):
        progress, result = self.worker.poll()
        if self.dialog is not None:
            if result is not None:
                kind, outcome, value = result
                if kind == 'prepare' and outcome == 'success':
                    self.dialog.dismiss.setEnabled(True)
                    self.dialog.cached(self.dialog.record)
                    if not self.blocked_reason():
                        self.workspace.request_close(update_version=value)
                elif kind == 'export' and outcome == 'success':
                    self.dialog.cached(self.dialog.record)
                    self.workspace.window.statusBar().showMessage('更新包已另存：' + str(value), 10000)
                elif kind == 'cache' and outcome == 'success':
                    self.dialog.cached(dict(version=self.dialog.update.latest_version,
                        notes=self.dialog.update.release_notes, date=self.dialog.update.published_at,
                        sha256=self.dialog.update.expected_sha256))
                else:
                    self.dialog.finish(*result)
            elif progress is not None:
                self.dialog.show_progress(progress)
            elif self.dialog.record and self.worker.idle:
                self.dialog.show_availability()
