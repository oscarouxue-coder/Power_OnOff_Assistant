"""Release discovery, manual verified download and cooperative Qt shutdown."""
from datetime import datetime
from pathlib import Path
import os

from PySide6.QtCore import QByteArray, QStandardPaths, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QTextDocument, QTextOption
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout, QMessageBox, QProgressBar, QTextEdit, QVBoxLayout

from src.ui.qt.blocker_review import FeedbackText
from src.models.app_update import UpdateProgressStage
from src.core.setup_package import SETUP_NAME
from src.services.qt_app_update import QtAppUpdate, qt_release_version
from src.services.app_update_service import AppUpdateError
from src.services.app_update_schedule import UpdateSchedule
from src.services.workspace_service import workspace_data_dir
from src.ui.qt.typography import set_sized_style
from src.ui.qt.showcase_components import ModuleHeader, semantic_icon
from src.ui.qt.theme import V13_PALETTE as P, button, card, label


def _size(value):
    if value < 1024:
        return f'{value} B'
    if value < 1024 * 1024:
        return f'{value / 1024:.1f} KiB'
    return f'{value / (1024 * 1024):.1f} MiB'


def _version(value):
    return 'v' + value.lstrip('vV')


def _local_date(value):
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is not None:
            return stamp.astimezone().strftime('%Y-%m-%d %H:%M')
    except (ValueError, OverflowError, OSError):
        pass
    return value or '未提供'


class _ReleaseDocument(QTextDocument):
    def loadResource(self, kind, url):
        # Release notes only supply text. Embedded images must not read external files.
        return QByteArray()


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
        layout.setContentsMargins(16, 0, 16, 12)
        layout.setSpacing(10)
        header = ModuleHeader(self, 'upload', '检查软件更新')
        layout.addWidget(header)
        self.badge = QFrame(header)
        self.badge.setObjectName('ReleaseBadge')
        badge_row = QHBoxLayout(self.badge)
        badge_row.setContentsMargins(9, 3, 9, 3)
        badge_row.setSpacing(5)
        self.badge_icon = label('', parent=self.badge)
        self.badge_text = label('', parent=self.badge)
        badge_row.addWidget(self.badge_icon)
        badge_row.addWidget(self.badge_text)
        header.actions.addWidget(self.badge)

        versions = card(self)
        columns = QHBoxLayout(versions)
        columns.setContentsMargins(18, 12, 18, 12)
        columns.setSpacing(18)
        self.current_caption = label('当前版本', parent=versions)
        self.latest_caption = label('最新版本', parent=versions)
        self.current_version = label('', parent=versions)
        self.latest_version = label('', parent=versions)
        for caption, number in ((self.current_caption, self.current_version), (self.latest_caption, self.latest_version)):
            if number is self.latest_version:
                divider = QFrame(versions)
                divider.setFixedWidth(1)
                divider.setStyleSheet(f'background:{P.border};')
                columns.addWidget(divider)
            column = QVBoxLayout()
            column.setSpacing(2)
            set_sized_style(caption, f'color:{P.text}; font-size:14px; font-weight:600;')
            column.addWidget(caption)
            column.addWidget(number)
            columns.addLayout(column, 1)
        set_sized_style(versions, f'QLabel[versionNumber="true"] {{color:{P.text}; font-family:"Segoe UI";'
                               f' font-size:24px; font-weight:600;}} QLabel[highlight="true"] {{color:{P.brand};}}')
        for number in (self.current_version, self.latest_version):
            number.setProperty('versionNumber', True)
        try:
            self.current_version.setText(_version(qt_release_version(controller.worker.source_root)))
        except (AppUpdateError, UnicodeError):
            self.current_version.setText('未知')
        layout.addWidget(versions)

        article = card(self)
        body = QVBoxLayout(article)
        body.setContentsMargins(14, 10, 8, 10)
        body.setSpacing(4)
        heading = QHBoxLayout()
        title = label('更新说明', parent=article)
        set_sized_style(title, f'color:{P.text}; font-size:15px; font-weight:600;')
        heading.addWidget(title)
        heading.addStretch()
        self.release_date = label('', 'muted', article)
        heading.addWidget(self.release_date)
        heading.addSpacing(5)
        body.addLayout(heading)
        self.notes = QTextEdit(article)
        self.notes.setDocument(_ReleaseDocument(self.notes))
        self.notes.setAccessibleName('更新说明')
        self.notes.setReadOnly(True)
        set_sized_style(self.notes, f'QTextEdit {{background:{P.surface}; color:{P.text}; border:0; padding:0; font-size:13px;}}')
        self.notes.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.notes.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.notes.document().setDocumentMargin(4)
        self.notes.document().setIndentWidth(20)
        body.addWidget(self.notes, 1)
        layout.addWidget(article, 1)
        self.status = FeedbackText('', 'muted')
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        row = QHBoxLayout()
        self.package_size = label('', 'muted', self)
        row.addWidget(self.package_size)
        self.package_size.hide()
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

    def _set_badge(self, text, icon, colors):
        if self.badge_text.text() == text:
            return
        self.badge.setStyleSheet(f'QFrame#ReleaseBadge {{background:{colors.background}; border-radius:10px;}}')
        self.badge_icon.setPixmap(semantic_icon(icon, colors.text).pixmap(14, 14))
        self.badge_text.setText(text)
        self.badge_text.setStyleSheet(f'color:{colors.text}; font-weight:600;')
        # Reserve the full result caption while the shorter checking state is visible.
        self.badge_text.setMinimumWidth(self.badge_text.fontMetrics().horizontalAdvance('已是最新'))

    def _set_latest(self, text, *, highlight=False, cached=False):
        self.latest_caption.setText('已下载版本' if cached else '最新版本')
        self.latest_version.setText(text)
        self.latest_version.setProperty('highlight', highlight)
        self.latest_version.style().unpolish(self.latest_version)
        self.latest_version.style().polish(self.latest_version)

    def _release_details(self, notes, date):
        self.release_date.setText('发布日期  ' + _local_date(date or ''))
        self.release_date.show()
        self.notes.document().setMarkdown(notes or '此版本未填写更新说明。', QTextDocument.MarkdownFeature.MarkdownNoHTML)
        self.notes.verticalScrollBar().setValue(0)

    def _export(self):
        self.controller.download(offline=True)

    def cached(self, record):
        self.cache_error = ''
        self.record = record
        self._set_latest(_version(record['version']), highlight=True, cached=True)
        self._set_badge('待重启', 'clock', P.warning)
        self._release_details(record['notes'], record['date'])
        self.status.show()
        self.package_size.hide()
        self.progress.hide()
        self.progress.setValue(100)
        self.dismiss.setText('稍后')
        self.primary.setText('重启并更新')
        self.refresh.show()
        self.export.show()
        self.show_availability()

    def show_availability(self):
        reason = self.controller.blocked_reason()
        self.primary.setEnabled(not reason)
        if self.cache_error and not reason:
            self.status.setText(self.cache_error, state='error')
            return
        status = reason or '新版已就绪，可在保存工作后重启。'
        if self.status.text() != status:
            self.status.setText(status, state='warning' if reason else 'completed')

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
                self.status.setText('无法打开下载目录，请从资源管理器打开保存位置。', state='error')
                self.controller.worker.log('[检查更新] 打开下载目录失败。')
        elif self.update is not None:
            self.controller.download()
        else:
            self.controller.check()

    def _dismiss(self):
        task = self.controller.worker.task
        if task is not None and task.kind in ('download', 'cache', 'prepare'):
            self.controller.worker.cancel()
            self._set_badge('取消中', 'clock', P.warning)
            self.status.setText('正在取消，等待网络读取和临时文件清理…', state='stopping')
            self.dismiss.setEnabled(False)
        else:
            self.close()

    def starting(self, kind):
        self.primary.setEnabled(False)
        self.export.hide()
        self.refresh.hide()
        self.dismiss.setText('取消')
        self.progress.setRange(0, 0)
        self.progress.setVisible(kind != 'check')
        self.package_size.hide()
        self.status.setVisible(kind != 'check')
        if kind == 'check':
            self.update = self.saved_path = self.record = None
            self._set_latest('查询中…')
            self._set_badge('检查中', 'clock', P.neutral)
            self.release_date.hide()
            self.primary.setText('重新检查')
            self.notes.clear()
            self.status.setText('正在检查最新正式版本…', state='running')
        else:
            message = {'prepare': '正在校验并解压新版…', 'export': '正在校验并另存更新包…'}
            badge = {'prepare': '准备更新', 'export': '正在另存'}
            self._set_badge(badge.get(kind, '下载中'), 'clock', P.information)
            self.status.setText(message.get(kind, '正在下载更新包…'), state='running')

    def show_progress(self, progress):
        total = progress.total_bytes
        percent = min(100, progress.completed_bytes * 100 // total) if total else 0
        phase = '正在校验 SHA256' if progress.stage == UpdateProgressStage.VERIFYING else '正在下载'
        size = _size(progress.completed_bytes)
        if total:
            size += f' / {_size(total)}（{percent}%）'
        self.progress.setRange(0, 100 if total else 0)
        self.progress.setValue(percent)
        if not self.controller.worker.task.cancel.is_set():
            if progress.stage == UpdateProgressStage.VERIFYING:
                self._set_badge('校验中', 'clock', P.information)
            self.status.setText(f'{phase} · {size}', state='running')

    def finish(self, kind, outcome, payload):
        self.progress.hide()
        self.primary.setEnabled(True)
        self.dismiss.setText('关闭')
        self.dismiss.setEnabled(True)
        if outcome != 'success':
            if kind in ('prepare', 'export') and self.record:
                self.cached(self.record)
                self.cache_error = payload
                self.status.setText(payload, state='stopped' if outcome == 'cancelled' else 'error')
                self._set_badge('已取消' if outcome == 'cancelled' else '操作失败', 'error', P.error)
                self.controller.worker.log('[检查更新] ' + str(payload))
                return
            if kind == 'check':
                self._set_latest('未获取')
            failures = {'check': '检查失败', 'prepare': '准备失败', 'export': '另存失败'}
            if outcome == 'cancelled':
                self._set_badge('已取消', 'stop', P.neutral)
            else:
                self._set_badge(failures.get(kind, '下载失败'), 'error', P.error)
            self.status.show()
            self.record = None
            self.refresh.setVisible(self.controller.worker.portable is not None)
            self.status.setText(payload, state='stopped' if outcome == 'cancelled' else 'error')
            self.primary.setText('重新下载' if self.update else '重新检查')
        elif kind == 'check':
            self.current_version.setText(_version(payload.current_version))
            self._set_latest(_version(payload.latest_version), highlight=payload.update_available)
            self._release_details(payload.release_notes, payload.published_at)
            self.status.hide()
            if payload.update_available:
                self.update = payload
                self._set_badge('发现新版', 'upload', P.information)
                label = '安装包大小' if payload.package_asset.name == SETUP_NAME else '便携包大小'
                self.package_size.setText(label + '  ' + _size(payload.package_asset.size))
                self.package_size.show()
                self.primary.setText('下载')
                self.refresh.show()
                self.export.setVisible(self.controller.worker.portable is not None)
                self.dismiss.setText('暂不下载')
            else:
                self._set_badge('已是最新', 'check', P.success)
                self.primary.setText('重新检查')
        else:
            self.record = None
            self.saved_path = payload
            self._set_badge('已下载', 'check', P.success)
            self.status.show()
            self.status.setText(f'下载成功，SHA256 校验通过。\n保存位置 {payload}', state='completed')
            self.progress.setRange(0, 100)
            self.progress.setValue(100)
            self.primary.setText('打开所在文件夹')


class AppUpdateController:
    def __init__(self, workspace, source_root, directory=None):
        self.workspace = workspace
        self.worker = QtAppUpdate(source_root, workspace.adapter.record_update_log)
        self.schedule = UpdateSchedule(directory or workspace_data_dir(), self.worker.save_discovery, self.worker.log)
        self._startup_import = None
        self._notice = ''
        self.dialog = None
        self.restart_version = None
        self.trial_token = os.environ.get('DUTPILOT_UPDATE_TRIAL', '') if self.worker.portable else ''

    def workspace_ready(self):
        if self.worker.portable:
            QTimer.singleShot(0, self._confirm_startup)
        else:
            self._activate_discovery()

    def _activate_discovery(self):
        if not self.schedule.interval_hours or self.workspace.closing:
            return
        try:
            self.schedule.activate(qt_release_version(self.worker.source_root))
        except (AppUpdateError, UnicodeError) as error:
            self.worker.log(f'[检查更新] 已跳过自动检查：{error}')
            return
        self._show_discovery()

    def import_finished(self, identifier):
        if self._startup_import is not None and self._startup_import == identifier:
            self._startup_import = None
            self._activate_discovery()

    def _show_discovery(self):
        version = self.schedule.available_version
        self.workspace.update_action.setText('检查更新…' + (f'    发现 {version}' if version else ''))
        self.workspace.window.set_update_badge(self.schedule.unread, version)
        bar = self.workspace.window.statusBar()
        if self._notice and bar.currentMessage() == self._notice and not self.schedule.unread:
            bar.clearMessage()

    def discover_if_due(self):
        schedule = self.schedule
        if not self.workspace.ready or self.workspace.closing or not schedule.interval_hours:
            return
        if self.dialog is not None:
            if schedule.unread and self.dialog.isVisible() and not self.dialog.isMinimized():
                if self.dialog.record:
                    schedule.mark_read(self.dialog.record['version'])
                elif self.dialog.update:
                    schedule.mark_read(self.dialog.update.latest_version)
                if not schedule.unread:
                    self._show_discovery()
            return
        if not self.worker.idle or self.workspace.feishu_repair.dialog or QApplication.activeModalWidget():
            return
        window = self.workspace.window
        if schedule.needs_notice and window.isVisible() and not window.isMinimized() and not window.statusBar().currentMessage():
            self._notice = f'发现 DUTPilot {schedule.available_version}，前往全局设置查看更新'
            window.statusBar().showMessage(self._notice, 10000, state='info')
            schedule.mark_notified()
        if schedule.due and self.worker.start('auto_check', schedule.available_version):
            schedule.started()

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
                self.workspace.window.statusBar().showMessage(notice, 15000,
                                                              state='completed' if self.trial_token else 'info')
            if self.workspace.adapter.missing_projects:
                message = '部分项目目录已移动，请从「项目 → 最近项目 → 重新定位」选择原项目文件。'
                self.worker.log('[检查更新] ' + message)
                self.workspace.window.statusBar().showMessage(message, 20000, state='warning')
            if not self.trial_token and not self.workspace.window.projects:
                self._offer_import(portable)
            if self._startup_import is None:
                self._activate_discovery()
        except (OSError, ValueError, RuntimeError) as error:
            self.worker.log(f'[检查更新] 启动确认失败：{error}')
            self.workspace.window.statusBar().showMessage(str(error), 15000, state='error')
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
            self._startup_import = self.workspace.import_legacy_project(str(source) if source else None)
        atomic_record(marker, dict(offered=True))

    def open(self):
        if not self.workspace.ready or self.workspace.closing:
            return
        if self.dialog is None:
            task = self.worker.task
            joining = task is not None and task.kind == 'auto_check' and not task.cancel.is_set()
            if not self.worker.idle and not joining:
                self.workspace.window.statusBar().showMessage('正在等待更新任务收尾', 5000, state='waiting')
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
                if joining:
                    for control in (self.dialog.primary, self.dialog.refresh, self.dialog.export):
                        control.setEnabled(False)
            elif joining:
                self.dialog.starting('check')
            else:
                self._start('check', False, self.schedule.available_version)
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
        self._start('check', True)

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
        setup = dialog.record.get('setup') if dialog.record else update.package_asset.name == SETUP_NAME
        default_path = Path(location) / (SETUP_NAME if setup else f'DUTPilot_portable_{release}.zip')
        title, pattern = ('保存安装包', '安装程序 (*.exe)') if setup else ('保存新版本便携包', 'ZIP 压缩包 (*.zip)')
        name, _ = QFileDialog.getSaveFileName(dialog, title, str(default_path), pattern,
                                             options=QFileDialog.Option.DontConfirmOverwrite)
        if self.dialog is not dialog or self.workspace.closing:
            return
        if not name:
            self.worker.log('[检查更新] 已跳过下载：未选择保存位置。')
            return
        destination = Path(name)
        if not destination.suffix:
            destination = destination.with_suffix('.exe' if setup else '.zip')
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
        task = self.worker.task
        # "Later" belongs to the cached package, not to the hidden discovery request.
        if task is not None and not (dialog.record and task.kind == 'auto_check'):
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
        if result and result[0] in ('check', 'auto_check'):
            kind, outcome, value = result
            cached = self.dialog is not None and self.dialog.record is not None
            if outcome == 'success' and not self.workspace.closing:
                viewed = (self.dialog is not None and not cached and self.dialog.isVisible()
                          and not self.dialog.isMinimized())
                self.schedule.checked(value, viewed=viewed)
                self._show_discovery()
            if kind == 'auto_check':
                if cached:
                    self.dialog.refresh.setEnabled(True)
                    self.dialog.export.setEnabled(True)
                    self.dialog.show_availability()
                    return
                result = ('check', outcome, value)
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
                    self.workspace.window.statusBar().showMessage('更新包已另存：' + str(value), 10000, state='completed')
                elif kind == 'cache' and outcome == 'success':
                    self.dialog.cached(dict(version=self.dialog.update.latest_version,
                        setup=self.dialog.update.package_asset.name == SETUP_NAME,
                        notes=self.dialog.update.release_notes, date=self.dialog.update.published_at,
                        sha256=self.dialog.update.expected_sha256))
                else:
                    self.dialog.finish(*result)
            elif progress is not None:
                self.dialog.show_progress(progress)
            elif self.dialog.record and self.worker.idle:
                self.dialog.show_availability()
