"""Supported unittest entry: preflight before imports, strict GUI runtime guard."""
from pathlib import Path
import gc
import os
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


def main(argv=None):
    from verify_gui_test_coverage import check
    started = time.perf_counter()
    errors = check(ROOT)
    if errors:
        print('GUI_TEST_COVERAGE_FAILED\n' + '\n'.join(errors), file=sys.stderr)
        return 1
    print(f'GUI_TEST_COVERAGE_OK ({time.perf_counter() - started:.2f}s)', flush=True)
    sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
    os.environ['PYTHONUTF8'] = '1'
    os.environ['PYTHONIOENCODING'] = 'utf-8'
    # Normalize Windows short temp paths for existing parent/child comparisons.
    temporary = str(Path(tempfile.gettempdir()).resolve())
    for name in ('TEMP', 'TMP', 'TMPDIR'):
        os.environ[name] = temporary
    tempfile.tempdir = temporary
    from qt_test_guard import active_guard
    qt_guard = active_guard()
    if qt_guard is not None:
        program = unittest.main(module=None, argv=[sys.argv[0], *(sys.argv[1:] if argv is None else argv)], exit=False)
        return report_result(program, qt_guard.report())

    from tk_test_windows import StrictTkGuard
    with StrictTkGuard() as guard:
        module_times = {}
        gc_seconds = 0.0
        count = 0
        class GuardedResult(unittest.TextTestResult):
            def startTest(self, test):
                # unittest removes the previous case only after stopTest.
                # Reclaim its destroyed Tk/Variable cycles here on the main
                # thread, before this test can start a worker that triggers GC.
                nonlocal gc_seconds
                self.case_started = time.perf_counter()
                gc_started = time.perf_counter()
                gc.collect()
                gc_seconds += time.perf_counter() - gc_started
                guard.test_id = test.id()
                super().startTest(test)

            def stopTest(self, test):
                guard.finish_test()
                super().stopTest(test)
                guard.test_id = ''
                nonlocal count
                count += 1
                module = type(test).__module__
                module_times[module] = module_times.get(module, 0.0) + time.perf_counter() - self.case_started
                if count % 100 == 0:
                    print(f'TEST_PROGRESS: {count} completed; elapsed={time.perf_counter() - started:.2f}s; GC={gc_seconds:.2f}s', flush=True)

        class GuardedRunner(unittest.TextTestRunner):
            resultclass = GuardedResult

        program = unittest.main(module=None, argv=[sys.argv[0], *(sys.argv[1:] if argv is None else argv)],
                                testRunner=GuardedRunner, exit=False)
        gc_started = time.perf_counter()
        gc.collect()
        gc_seconds += time.perf_counter() - gc_started
        guard.finish_test()
        print(f'TEST_GC: {gc_seconds:.3f}s ({count + 1} collections)', flush=True)
        for module, seconds in sorted(module_times.items(), key=lambda item: -item[1]):
            print(f'TEST_MODULE: {module} {seconds:.3f}s', flush=True)
    return report_result(program, guard.report())


def report_result(program, report):
    print(f"GUI_RUNTIME_REPORT: {report}", flush=True)
    if not program.result.testsRun:
        print('No tests executed; refusing an empty successful run', file=sys.stderr)
    return 0 if program.result.testsRun and program.result.wasSuccessful() and report['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
