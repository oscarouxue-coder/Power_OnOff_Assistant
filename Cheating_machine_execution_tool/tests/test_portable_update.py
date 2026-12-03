"""Exercise the package handoff with disposable directories and child processes."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

from run_dutpilot_launcher import launch, start_version
from src.core.host_resource_lock import HostResourceLock
from src.services.portable_update import PAYLOAD_MANIFEST, PortableUpdate, REQUIRED, atomic_record, legacy_candidates
from src.services.qt_workspace_adapter import QtWorkspaceAdapter


def release_archive(release='1.4.0', *, extra=None, missing=''):
    prefix = 'DUTPilot_portable/'
    header = f'DUTPilot V{release}\n'
    output = io.BytesIO()
    import zipfile
    with zipfile.ZipFile(output, 'w') as bundle:
        bundle.writestr(prefix + 'VERSION_INFO.txt', header)
        manifest = {}
        for name in REQUIRED:
            if name != missing:
                data = (header if name == 'VERSION_INFO.txt' else name).encode()
                bundle.writestr(prefix + 'versions/' + release + '/' + name, data)
                manifest[name] = hashlib.sha256(data).hexdigest()
        bundle.writestr(prefix + 'versions/' + release + '/' + PAYLOAD_MANIFEST, json.dumps(manifest))
        if extra:
            bundle.writestr(prefix + extra, b'unsafe')
    return output.getvalue()


class PortableUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'DUTPilot_portable'
        self.root.mkdir()
        self.update = PortableUpdate(self.root)
        self.update.control.mkdir()
        self.update.payload('1.3.0').mkdir(parents=True)
        (self.root / 'VERSION_INFO.txt').write_text('DUTPilot V1.3.0\n')
        self.cancel = threading.Event()

    def download(self, data=None, release='1.4.0'):
        data = data if data is not None else release_archive(release)
        self.update.cache_path(release).write_bytes(data)
        self.update.remember(Mock(latest_version='v' + release, expected_sha256=hashlib.sha256(data).hexdigest(),
                                  release_notes='notes', published_at='today'))
        return self.update.cached('1.3.0')

    def test_later_reopen_export_prepare_and_retry_preserve_current(self):
        record = self.download()
        reopened = PortableUpdate(self.root)
        self.assertEqual(reopened.cached('1.3.0'), record)
        exported = self.root / 'offline.zip'
        reopened.export(record, exported, False, self.cancel)
        self.assertEqual(exported.read_bytes(), reopened.cache_path('1.4.0').read_bytes())
        for _ in range(2):
            self.assertEqual(reopened.prepare(record, '1.3.0', self.cancel), '1.4.0')
            self.assertEqual(reopened.state(), dict(current='1.3.0'))
        existing = reopened.payload('1.4.0') / 'operator.txt'
        existing.write_text('preserve')
        with self.assertRaisesRegex(ValueError, '已有同版本'):
            reopened.prepare(record, '1.3.0', self.cancel)
        self.assertEqual(existing.read_text(), 'preserve')

    def test_retention_keeps_previous_and_modified_or_locked_payload(self):
        self.update.prepare(self.download(), '1.3.0', self.cancel)
        old = self.update.payload('1.4.0')
        atomic_record(self.update.journal, dict(current='1.6.0', previous='1.4.0'))
        self.update.retire('1.4.0')
        self.assertTrue(old.exists())
        atomic_record(self.update.journal, dict(current='1.7.0', previous='1.6.0'))
        (old / 'operator-project').mkdir()
        self.update.retire('1.4.0')
        self.assertTrue(old.is_dir())
        (old / 'operator-project').rmdir()
        self.update.retire('1.4.0')
        self.assertFalse(old.exists())

    def test_rejects_bad_cache_escape_incomplete_and_cancel(self):
        record = self.download()
        self.update.cache_path('1.4.0').write_bytes(b'bad')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            self.update.prepare(record, '1.3.0', self.cancel)
        for name in ('versions/1.4.0/../escaped', 'versions/1.4.0/NUL.txt', 'versions/1.4.0/C:foo'):
            record = self.download(release_archive(extra=name))
            with self.assertRaisesRegex(ValueError, '路径'):
                self.update.prepare(record, '1.3.0', self.cancel)
        record = self.download(release_archive(missing='DUTPilot.exe'))
        with self.assertRaisesRegex(ValueError, '不完整'):
            self.update.prepare(record, '1.3.0', self.cancel)
        self.cancel.set()
        with self.assertRaises(InterruptedError):
            self.update.prepare(record, '1.3.0', self.cancel)
        self.assertFalse(self.update.payload('1.4.0').exists())
        self.assertFalse(self.update.journal.exists())

    def test_actual_child_ready_receipt_promotes_only_after_confirmed_close(self):
        record = self.download()
        self.update.prepare(record, '1.3.0', self.cancel)
        self.update.queue_activation('1.4.0', '1.3.0')
        def start(path, args, token, notice):
            self.assertEqual(self.update.state()['current'], '1.3.0')
            code = ('import sys; from src.services.portable_update import PortableUpdate; '
                    'assert PortableUpdate(sys.argv[1]).acknowledge(sys.argv[2],sys.argv[3])')
            return subprocess.Popen([sys.executable, '-c', code, str(self.root), path.name, token])
        proc = start_version(self.update, [], start)
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual(self.update.state(), dict(current='1.4.0', previous='1.3.0'))

    def test_stable_entry_waits_for_old_process_and_forwards_only_peer_setting_after_restart(self):
        record = self.download()
        self.update.prepare(record, '1.3.0', self.cancel)
        calls = []

        def start(path, args, token, notice):
            calls.append((path.name, list(args)))
            if token:
                self.assertTrue(self.update.acknowledge(path.name, token))
                return Mock(wait=lambda: 0, poll=lambda: 0)

            def finish_close():
                self.assertEqual(len(calls), 1)
                self.update.queue_activation('1.4.0', '1.3.0')
                from src.services.portable_update import RESTART_FOR_UPDATE
                return RESTART_FOR_UPDATE
            return Mock(wait=finish_close)

        args = ['--project-peers', 'peers.json', 'old-project']
        self.assertEqual(launch(self.update, args, start), 0)
        self.assertEqual(calls, [('1.3.0', args), ('1.4.0', args[:2])])
        self.assertEqual(self.update.state(), dict(current='1.4.0', previous='1.3.0'))

    def test_failure_interruption_and_concurrent_launch(self):
        self.download()
        self.update.queue_activation('1.4.0', '1.3.0')
        notices = []
        def fails(path, arguments, token, notice):
            notices.append((path.name, notice))
            return Mock(poll=lambda: 1)
        with HostResourceLock(['portable:' + str(self.root)], reentrant=False):
            with self.assertRaisesRegex(RuntimeError, '切换'):
                start_version(self.update, [], fails)
        start_version(self.update, [], fails)
        self.assertEqual([x[0] for x in notices], ['1.4.0', '1.3.0'])
        self.assertIn('恢复', notices[-1][1])
        atomic_record(self.update.journal, dict(current='1.3.0', trial='1.4.0', token='other'))
        self.assertFalse(self.update.acknowledge('1.4.0', 'stale'))
        start_version(self.update, [], fails)
        self.assertIn('未确认', notices[-1][1])
        self.assertEqual(self.update.state()['current'], '1.3.0')

    def test_legacy_discovery_excludes_current_and_requires_config(self):
        old = self.root.parent / 'old'
        config = old / 'Auto_power_on_off_tool/config'
        config.mkdir(parents=True)
        (old / 'DUTPilot.exe').touch()
        self.assertEqual(legacy_candidates(self.root), [])
        (config / 'test_project_config.ini').touch()
        self.assertEqual(legacy_candidates(self.root), [old])

    def test_busy_worker_rejects_before_any_stop_or_persist(self):
        adapter = Mock()
        adapter._update_busy_reason.return_value = '项目有设备任务'
        with self.assertRaisesRegex(ValueError, '设备任务'):
            QtWorkspaceAdapter._admit_update_close(adapter)
        adapter._service.maintenance.begin.assert_not_called()
        adapter._closing.set.assert_not_called()
        adapter._service.write_session.assert_not_called()
