import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from compare_baseline_parallel import parse_output


class ParallelComparisonEvidenceTests(unittest.TestCase):
    def test_ids_outcomes_and_docstrings(self):
        output = ('test_one (test_a.Case) ... ok\n'
                  'test_two (test_a.Case.test_two)\n说明 ... skipped \'fixture\'\n'
                  'Ran 2 tests in 0.2s\n')
        records = parse_output(output, ['test_a'])
        self.assertEqual(records[('test_a.Case.test_one', 'ok')], 1)
        self.assertEqual(records[('test_a.Case.test_two', "skipped 'fixture'")], 1)

    def test_bad_count_duplicate_id_failure_and_wrong_module_rejected(self):
        for output in ('test_one (test_a.Case) ... ok\nRan 2 tests in 0.2s\n',
                       'test_one (test_a.Case) ... ok\ntest_one (test_a.Case) ... ok\nRan 2 tests in 0.2s\n',
                       'test_one (test_a.Case) ... FAIL\nRan 1 test in 0.2s\n',
                       'test_one (test_b.Case) ... ok\nRan 1 test in 0.2s\n'):
            with self.subTest(output=output), self.assertRaises(ValueError):
                parse_output(output, ['test_a'])
