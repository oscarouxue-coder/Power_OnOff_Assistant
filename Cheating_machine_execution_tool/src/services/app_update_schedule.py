"""Workspace-wide discovery of official releases. No package or activation state."""
import json
import math
from pathlib import Path
import random
import sys
import time

from src.services.app_update_service import AppUpdateError, AppUpdateService


def _version(value):
    if not isinstance(value, str) or len(value) > 64:
        return ''
    try:
        return 'v' + '.'.join(map(str, AppUpdateService.parse_version(value)))
    except (AppUpdateError, ValueError):
        return ''


class UpdateSchedule:
    """One owner on the Qt thread. Only value snapshots go to the update writer."""

    def __init__(self, directory, save, log, *, clock=time.time, packaged=None):
        if packaged is None:
            packaged = getattr(sys, 'frozen', False)
        self.interval_hours = 24 if packaged else 0
        self._path = Path(directory) / 'update_discovery.json'
        self._save = save
        self._log = log
        self._clock = clock
        self.next_due_at = math.inf
        self.last_check = 0
        self.available_version = ''
        self.read_version = ''
        self.notified_version = ''

    def activate(self, current_version):
        if not self.interval_hours:
            return
        now = self._clock()
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError('更新记录格式错误')
            checked = data.get('last_check')
            if type(checked) in (float, int) and 0 < checked <= now:
                self.last_check = checked
            self.read_version = _version(data.get('read_version'))
            self.notified_version = _version(data.get('notified_version'))
            latest = _version(data.get('available_version'))
            if latest and AppUpdateService.parse_version(latest) > AppUpdateService.parse_version(current_version):
                self.available_version = latest
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as error:
            self._log(f'[检查更新] 无法读取自动检查记录，将重新检查：{error}')
        # Every packaged launch gets one discovery attempt, even if a previous
        # process checked recently. The normal 24-hour interval resumes after it.
        self.next_due_at = now + random.randint(30, 60)

    @property
    def due(self):
        return bool(self.interval_hours and self._clock() >= self.next_due_at)

    @property
    def unread(self):
        return bool(self.available_version and self.available_version != self.read_version)

    @property
    def needs_notice(self):
        return self.unread and self.available_version != self.notified_version

    def _persist(self):
        self._save(self._path, dict(last_check=self.last_check, available_version=self.available_version,
                                    read_version=self.read_version, notified_version=self.notified_version))

    def started(self):
        # Account for failed attempts and exits as well. Reopening must not retry in a loop.
        self.last_check = self._clock()
        self.next_due_at = self.last_check + self.interval_hours * 3600
        self._persist()

    def checked(self, result, *, viewed):
        if not self.interval_hours:
            return
        self.available_version = _version(result.latest_version) if result.update_available else ''
        if viewed and self.available_version:
            self.read_version = self.available_version
        self.started()

    def mark_read(self, version):
        if self.unread and _version(version) == self.available_version:
            self.read_version = self.available_version
            self._persist()

    def mark_notified(self):
        self.notified_version = self.available_version
        self._persist()
