"""Regression coverage for the local baseline receipt and Git input boundary."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import baseline_receipt as receipt
import verify_baseline as baseline


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        output = redirect_stdout(StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'receipt.json'
        self.inputs = {'repository': 'repo', 'environment': 'env'}
        self.checks = [{'name': 'one', 'passed': True, 'detail': 'ok'}]

    def test_exact_hit_and_expiry(self):
        with patch.object(receipt.time, 'time', return_value=1000):
            receipt.write_receipt(self.path, self.inputs, self.checks)
        self.assertTrue(receipt.read_receipt(self.path, self.inputs, ['one'], 2800))
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['one'], 2801))
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['one'], 999))
        self.assertFalse(receipt.read_receipt(self.path, {**self.inputs, 'environment': 'changed'}, ['one'], 1001))
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['two'], 1001))

    def test_corruption_and_incomplete_checks(self):
        receipt.write_receipt(self.path, self.inputs, self.checks)
        data = json.loads(self.path.read_text())
        data['checks'][0]['passed'] = False
        self.path.write_text(json.dumps(data))
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['one']))
        self.path.write_text('{')
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['one']))
        self.path.unlink()
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['one']))

    def results(self):
        return [baseline.CheckResult(name, True, 'Ran 1 tests', ('fixture.Case.test_ok',))
                if name == 'unittest' else baseline.CheckResult(name, True, 'ok') for name in (
            'py_compile', 'compile_inventory', 'capability_coverage', 'gui_test_coverage',
            'unittest', 'required_baseline_tests',
            *[f'must_exist: {pattern}' for pattern, _ in baseline.MUST_EXIST],
            *[f'must_not_exist: {pattern}' for pattern, _ in baseline.MUST_NOT_EXIST])]

    def test_incomplete_test_inventory_is_not_reusable(self):
        receipt.write_receipt(self.path, self.inputs,
                              [{'name': 'unittest', 'passed': True, 'detail': 'Ran 2 tests',
                                'test_ids': ['example.Case.test_one']}])
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['unittest']))

    def test_dependency_content_change_invalidates_even_at_same_version(self):
        from pathlib import PurePath
        payload = self.path.parent / 'module.py'
        payload.write_text('a = 1')
        class FakeDistribution:
            files = [PurePath('module.py')]
            metadata = {'Name': 'fixture'}
            version = '1.0'
            def read_text(self, name):
                return None
            def locate_file(self, item):
                return payload.parent / item
        with patch.object(receipt.importlib.metadata, 'distributions', return_value=[FakeDistribution()]), \
                patch.object(receipt, '_runtime_files', return_value=[]):
            first = receipt._environment(payload.parent)
            payload.write_text('a = 2')
            self.assertNotEqual(first, receipt._environment(payload.parent))

    def test_force_then_hit_does_not_extend_expiry(self):
        with patch.object(baseline, '_checked_inputs', return_value=self.inputs), \
                patch.object(baseline, '_run_full', return_value=self.results()) as full:
            self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, False), 0)
            original = self.path.read_bytes()
            self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, True), 0)
            self.assertEqual(self.path.read_bytes(), original)
            full.assert_called_once()
            self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, False), 0)
            self.assertEqual(full.call_count, 2)

    def test_failure_interruption_or_changed_input_removes_old_receipt(self):
        for failure in ('failure', 'interrupt', 'changed', 'unavailable'):
            with self.subTest(failure=failure):
                receipt.write_receipt(self.path, self.inputs, self.checks)
                result = self.results()
                if failure == 'failure':
                    result = [baseline.CheckResult('unittest', False, 'failed')]
                after = None if failure == 'unavailable' else {**self.inputs, 'repository': 'changed'}
                with patch.object(baseline, '_checked_inputs', side_effect=[self.inputs, after]), \
                        patch.object(baseline, '_run_full', return_value=result,
                                     side_effect=KeyboardInterrupt if failure == 'interrupt' else None):
                    if failure == 'interrupt':
                        with self.assertRaises(KeyboardInterrupt):
                            baseline._validate_with_receipt(self.path.parent, self.path, False)
                    else:
                        self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, False), 1)
                self.assertFalse(self.path.exists())

    def test_interruption_during_fingerprint_invalidates_receipt(self):
        receipt.write_receipt(self.path, self.inputs, self.checks)
        with patch.object(baseline, '_checked_inputs', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                baseline._validate_with_receipt(self.path.parent, self.path, True)
        self.assertFalse(self.path.exists())

    def test_receipt_level_mismatch_and_quick_expiry(self):
        with patch.object(receipt.time, 'time', return_value=1000):
            receipt.write_receipt(self.path, self.inputs, self.checks, level='quick')
        self.assertTrue(receipt.read_receipt(self.path, self.inputs, ['one'], 1001, level='quick'))
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['one'], 1001, level='full'))
        self.assertFalse(receipt.read_receipt(self.path, self.inputs, ['one'], 2801, level='quick'))

    def test_quick_receipt_scope_mismatch_is_a_miss(self):
        first = {**self.inputs, 'scope': {'branch': 'dev/docs/one'}}
        other = {**self.inputs, 'scope': {'branch': 'dev/docs/two'}}
        receipt.write_receipt(self.path, first, self.checks, level='quick')
        self.assertFalse(receipt.read_receipt(self.path, other, ['one'], level='quick'))

    def test_quick_receipt_is_never_a_full_gate_hit(self):
        scope = {'branch': 'refs/heads/dev/docs/demo', 'head': 'head'}
        quick_results = [baseline.CheckResult('staged_diff', True, 'ok')] + [
            result._replace(name='quick_test_modules') if result.name == 'required_baseline_tests' else result
            for result in self.results()]
        with patch('git_validation_scope.quick_scope', return_value=scope), \
                patch.object(baseline, '_checked_inputs', return_value=self.inputs), \
                patch.object(baseline, '_run_quick', return_value=quick_results) as quick, \
                patch.object(baseline, '_run_full', return_value=self.results()) as full:
            self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, True, auto=True), 0)
            original = self.path.read_bytes()
            self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, True, auto=True), 0)
            self.assertEqual(self.path.read_bytes(), original)
            quick.assert_called_once()
            full.assert_not_called()
            self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, True), 0)
            full.assert_called_once()
            self.assertEqual(json.loads(self.path.read_text())['level'], 'full')
            self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, True, auto=True), 0)
            self.assertEqual(json.loads(self.path.read_text())['level'], 'full')
            full.assert_called_once()
            quick.assert_called_once()

    def test_unavailable_quick_fingerprint_falls_back_to_full(self):
        with patch('git_validation_scope.quick_scope', return_value={'branch': 'docs'}), \
                patch.object(baseline, '_checked_inputs', return_value=None), \
                patch.object(baseline, '_run_quick') as quick, \
                patch.object(baseline, '_run_full', return_value=self.results()) as full:
            self.assertEqual(baseline._validate_with_receipt(self.path.parent, self.path, True, auto=True), 0)
            quick.assert_not_called()
            full.assert_called_once()
            self.assertFalse(self.path.exists())


class GitInputTests(unittest.TestCase):
    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        proc = subprocess.run(['git', '-C', str(self.root), *args], env=env, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git('init', '-q')
        self.path = self.root / 'source.py'
        self.path.write_text('value = 1\n')
        self.git('add', '.')
        # Real Git hook exports repository-specific variables. Isolate fixture.
        self.env = patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                          if not k.upper().startswith('GIT_')}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_staged_and_unstaged_source_changes(self):
        first = receipt._repository(self.root)
        self.path.write_text('value = 2\n')
        with self.assertRaises(receipt.Unavailable):
            receipt._repository(self.root)
        self.git('add', '.')
        self.assertNotEqual(first, receipt._repository(self.root))
        (self.root / 'untracked.py').write_text('x = 1')
        with self.assertRaises(receipt.Unavailable):
            receipt._repository(self.root)

    def test_assume_unchanged_refuses_reuse(self):
        self.git('update-index', '--assume-unchanged', 'source.py')
        with self.assertRaises(receipt.Unavailable):
            receipt._repository(self.root)

    def test_ignored_legacy_input_change_invalidates_receipt(self):
        relative = 'Cheating_machine_execution_tool/Auto_power_on_off_tool/ignored.py'
        (self.root / '.gitignore').write_text(relative + '\n')
        self.git('add', '.gitignore')
        ignored = self.root / relative
        ignored.parent.mkdir(parents=True)
        ignored.write_text('value = 1\n')
        before = receipt._repository(self.root)
        ignored.write_text('value = 2\n')
        self.assertNotEqual(before, receipt._repository(self.root))

    def test_receipt_is_in_git_directory(self):
        self.assertEqual(receipt.receipt_path(self.root), self.root / '.git' / receipt.RECEIPT_NAME)
