"""Offline release discovery, including resume and cross-process notification state."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from src.models.app_update import AppUpdateCheckResult, UpdateCheckStatus
from src.services.app_update_schedule import UpdateSchedule
from src.services.app_update_service import AppUpdateCancelled, AppUpdateError
from src.services.project_store import atomic_json
from src.services.qt_app_update import QtAppUpdate


def available(version='v1.4.0'):
    return AppUpdateCheckResult(UpdateCheckStatus.UPDATE_AVAILABLE, '1.3.5', version, '', '', '')


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = 1_800_000_000
        self.logs = []

    def reopen(self, current='1.3.5', packaged=True):
        schedule = UpdateSchedule(self.root, atomic_json, self.logs.append, clock=lambda: self.now, packaged=packaged)
        schedule.activate(current)
        return schedule

    def test_source_stays_off_and_packaged_start_is_staggered(self):
        for frozen in (False, True):
            with patch.object(sys, 'frozen', frozen, create=True):
                owner = self.reopen(packaged=None)
            self.assertFalse(owner.due)
            if frozen:
                self.assertGreaterEqual(owner.next_due_at - self.now, 30)
                self.assertLessEqual(owner.next_due_at - self.now, 60)
                self.now = owner.next_due_at
            else:
                self.now += 10 * 86400
            self.assertEqual(owner.due, frozen)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_packaged_restart_checks_again_after_a_recent_check(self):
        first = self.reopen()
        self.now += 60
        self.assertTrue(first.due)
        first.started()

        self.now += 20
        restarted = self.reopen()
        self.assertFalse(restarted.due)
        self.assertGreaterEqual(restarted.next_due_at - self.now, 30)
        self.assertLessEqual(restarted.next_due_at - self.now, 60)
        self.now = restarted.next_due_at
        self.assertTrue(restarted.due)

    def test_one_attempt_per_day_after_failure_and_sleep_no_catch_up_loop(self):
        owner = self.reopen()
        self.now += 60
        self.assertTrue(owner.due)
        owner.started()
        self.now += 100
        self.now += 86400 - 101
        self.assertFalse(owner.due)
        self.now += 1
        self.assertTrue(owner.due)
        self.now += 4 * 86400
        self.assertTrue(owner.due)
        owner.started()
        self.assertFalse(owner.due)
        self.assertEqual(owner.next_due_at, self.now + 86400)

    def test_unread_and_notice_are_distinct_and_survive_failed_attempt_and_restart(self):
        self.reopen().checked(available('V1.4.0'), viewed=False)
        owner = self.reopen()
        self.assertTrue(owner.needs_notice)
        owner.mark_notified()
        self.now += 86400
        owner.started()
        reopened = self.reopen()
        self.assertEqual(reopened.available_version, 'v1.4.0')
        self.assertTrue(reopened.unread)
        self.assertFalse(reopened.needs_notice)
        reopened.mark_read('1.3.9')
        self.assertTrue(reopened.unread)
        reopened.mark_read('1.4.0')
        read = self.reopen()
        self.assertFalse(read.unread)
        self.assertEqual(read.available_version, 'v1.4.0')
        read.checked(available(), viewed=False)
        self.assertFalse(read.unread)
        read.checked(available('v1.4.1'), viewed=False)
        self.assertTrue(self.reopen().needs_notice)
        self.assertFalse(self.reopen(current='1.4.1').available_version)
        self.assertFalse(self.reopen(current='1.4.2').unread)

    def test_manual_result_counts_and_only_displayed_version_is_read(self):
        owner = self.reopen()
        owner.checked(available(), viewed=True)
        self.assertFalse(owner.needs_notice)
        self.assertFalse(self.reopen().unread)
        self.assertEqual(owner.next_due_at, self.now + 86400)
        restarted = self.reopen()
        self.assertGreaterEqual(restarted.next_due_at - self.now, 30)
        self.assertLessEqual(restarted.next_due_at - self.now, 60)
        owner.checked(AppUpdateCheckResult(UpdateCheckStatus.UP_TO_DATE, '1.3.5', 'v1.3.5', '', '', ''), viewed=True)
        self.assertFalse(self.reopen().available_version)

    def test_malformed_local_state_cannot_create_alert_or_suppress_checks(self):
        path = self.root / 'update_discovery.json'
        path.write_text('{')
        self.assertFalse(self.reopen().unread)
        self.assertIn('无法读取', self.logs[-1])
        atomic_json(path, dict(last_check=self.now + 200000, available_version='bad\nrelease', read_version={}))
        owner = self.reopen()
        self.assertFalse(owner.unread)
        self.now += 60
        self.assertTrue(owner.due)

    def test_worker_uses_only_manifest_and_honors_shutdown_with_pending_record(self):
        entered = threading.Event()
        service = Mock()

        def check(version, cancel, **options):
            entered.set()
            self.assertTrue(cancel.wait(5))
            raise AppUpdateCancelled('已取消')

        service.check_for_update.side_effect = check
        worker = QtAppUpdate(self.root, self.logs.append, service_factory=lambda: service)
        self.addCleanup(worker._worker.shutdown)
        self.addCleanup(worker.cancel)
        with patch('src.services.qt_app_update.qt_release_version', return_value='1.3.5'):
            self.assertTrue(worker.start('auto_check', 'v1.4.0'))
            self.assertTrue(entered.wait(3))
            self.assertFalse(worker.start('check'))
            worker.save_discovery(self.root / 'update_discovery.json', {'last_check': self.now})
            worker.cancel()
            self.assertFalse(worker.finish_close())
            worker.task.future.result(timeout=3)
            self.assertEqual(worker.poll()[1][:2], ('auto_check', 'cancelled'))
            worker._last_action_log.result(timeout=3)
        self.assertTrue(worker.finish_close())
        self.assertEqual(self.reopen().last_check, self.now)
        self.assertTrue(service.check_for_update.call_args.kwargs['manifest_only'])
        self.assertEqual(service.check_for_update.call_args.kwargs['minimum_latest_version'], 'v1.4.0')
        service.download_update.assert_not_called()
        service.close.assert_called_once()

    def test_repeated_failure_is_quiet_until_recovery(self):
        service = Mock()
        failure = AppUpdateError('模拟离线')
        service.check_for_update.side_effect = [failure, failure, available(), failure]
        worker = QtAppUpdate(self.root, self.logs.append, service_factory=lambda: service)
        self.addCleanup(worker._worker.shutdown)
        with patch('src.services.qt_app_update.qt_release_version', return_value='1.3.5'):
            for outcome in ('error', 'error', 'success', 'error'):
                self.assertTrue(worker.start('auto_check', ''))
                worker.task.future.result(timeout=3)
                self.assertEqual(worker.poll()[1][:2], ('auto_check', outcome))
        self.assertEqual(sum('模拟离线' in line for line in self.logs), 2)
        service.download_update.assert_not_called()
