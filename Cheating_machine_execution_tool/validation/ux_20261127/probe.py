"""Repeatable native presentation load with immutable, device-free input."""
from dataclasses import replace
import json
import os
from pathlib import Path
from statistics import median
import time
import unittest

import psutil
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QWidget
from qt_test_guard import install_qt_test_scope
from src.models.workbench_presentation import LogView, ProjectView
from src.ui.qt.main_window import MainWindow
from src.ui.qt.theme import apply_theme


class WorkbenchLoad(unittest.TestCase):
    def test_replay(self):
        scope = install_qt_test_scope(self)
        apply_theme(scope.app)
        output = Path(os.environ['DUTPILOT_QT_CAPTURE_DIRECTORY'])
        projects = tuple(ProjectView(str(i), f'Fixture {i}', '资源核对', '', 'running',
                                     '运行中', '—', '—', None, '', active_task_count=1)
                         for i in range(8))
        window = MainWindow(projects, (), demo=True)
        window.resize(1366, 768)
        window.show()
        QTest.qWait(60)
        process = psutil.Process()
        costs, rss, private, handles = [], [], [], []
        count = int(os.environ.get('DUTPILOT_UX_REPLAYS', '420'))
        self.assertGreaterEqual(count, 420)
        cpu_start = time.process_time()
        wall_start = time.perf_counter()
        for tick in range(count):
            started = time.perf_counter()
            index = tick % len(projects)
            rows = list(projects)
            rows[index] = replace(rows[index], elapsed=str(tick))
            projects = tuple(rows)
            window.set_projects(projects)
            window.logs.append_batch(tuple(
                LogView('12:00:00', 'INFO', str(index), f'Fixture {index}', f'receipt-{tick}-{i}')
                for i in range(24)))
            scope.app.processEvents()
            costs.append(1000 * (time.perf_counter() - started))
            if tick % 60 == 59:
                memory = process.memory_info()
                rss.append(memory.rss)
                private.append(memory.private)
                handles.append(process.num_handles())
            QTest.qWait(5)
        elapsed = time.perf_counter() - wall_start
        cpu = time.process_time() - cpu_start
        self.assertEqual(window.projects, projects)
        self.assertEqual(len(window.logs.entries), window.logs.MAX_LINES)
        last_receipt = f'receipt-{count - 1}-23'
        self.assertEqual(window.logs.entries[-1].message, last_receipt)
        self.assertIn(last_receipt, window.logs.text.toPlainText())
        stats = dict(projects=len(projects), updates=len(costs), logs=count*24,
                     elapsed_s=elapsed, cpu_s=cpu, one_core_pct=100*cpu/elapsed,
                     update_median_ms=median(costs), update_p95_ms=sorted(costs)[int(count * .95) - 1],
                     update_max_ms=max(costs), working_set_bytes=rss, private_bytes=private,
                     handles=handles, buffered=len(window.logs.entries))
        (output / 'load.json').write_text(json.dumps(stats, indent=2), encoding='utf-8')
        window.close()
        scope.app.processEvents()
        self.assertFalse(window.isVisible())

    def test_geometry(self):
        scope = install_qt_test_scope(self)
        from src.ui.qt.demo_data import projects
        window = MainWindow(projects(), (), demo=True)
        apply_theme(scope.app)
        window.showMaximized()
        QTest.qWait(60)
        self.assertTrue(window.isMaximized())
        maximized = [window.width(), window.height()]
        # Windows caps top-level clients at its desktop tracking size. Host the
        # same main window as a mapped child to exercise the full layout canvas.
        canvas = QWidget()
        self.addCleanup(canvas.close)
        canvas.show()
        window.setParent(canvas, Qt.WindowType.Widget)
        window.showNormal()
        scale = window.devicePixelRatioF()
        measurements = []
        for width, height in ((2560, 1440), (1920, 1080), (1366, 768)):
            requested = (round(width / scale), round(height / scale))
            window.resize(*requested)
            window.show_dashboard()
            QTest.qWait(45)
            self.assertEqual((window.width(), window.height()), requested)
            self.assertTrue(window.logs.fold_button.isVisible())
            window.select_project('demo-a')
            QTest.qWait(45)
            self.assertTrue(window.detail.stop_button.isVisible())
            self.assertLessEqual(window.detail.execution.width(), window.detail.execution_scroll.viewport().width())
            for toggle in (window.toggle_sidebar, window.logs.toggle_expanded):
                toggle()
                scope.app.processEvents()
                toggle()
            measurements.append(dict(physical_request=[width, height], logical=list(requested)))
        output = Path(os.environ['DUTPILOT_QT_CAPTURE_DIRECTORY'])
        (output / 'screens.json').write_text(json.dumps(dict(scale=scale, cases=measurements,
            screen=scope.app.primaryScreen().geometry().getRect(),
            maximized_client=maximized, layout_surface='mapped child widget'), indent=2), encoding='utf-8')
        window.close()
