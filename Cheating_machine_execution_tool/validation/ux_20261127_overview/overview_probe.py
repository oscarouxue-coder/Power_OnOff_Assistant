"""Native comparison with immutable fictional snapshots, without a workspace backend."""
from dataclasses import replace
import json
import os
from pathlib import Path
import statistics
import time
import unittest

import psutil
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt
from qt_test_guard import install_qt_test_scope
from src.models.workbench_presentation import AttentionView, LogView
from src.ui.qt.main_window import MainWindow
from src.ui.qt.theme import apply_theme
from src.ui.qt.visual_preview_data import preview_snapshots


class OverviewEvidence(unittest.TestCase):
    def test_overview_layout_sizes_and_panes(self):
        scope = install_qt_test_scope(self)
        apply_theme(scope.app)
        out = Path(os.environ['OVERVIEW_EVIDENCE'])
        projects, logs, health = preview_snapshots()
        window = MainWindow(projects, logs)
        self.addCleanup(window.close)
        window.dashboard.system_health.show()
        window.dashboard.system_health.update_status(health, .1, 100, 4, projects)
        window.show()
        scale = window.devicePixelRatioF()
        display = window.screen().geometry()
        evidence = []
        for physical in ((1366, 768), (1920, 1080), (2560, 1440)):
            logical = [round(n / scale) for n in physical]
            window.resize(*logical)
            QTest.qWait(80)
            board = window.dashboard
            for control in (board.attention.locate, board.search, board.cards_button, window.logs.fold_button):
                self.assertTrue(control.isVisibleTo(window))
                self.assertTrue(window.rect().contains(control.mapTo(window, control.rect().bottomRight())))
            self.assertFalse(board.cards.horizontalScrollBar().maximum())
            evidence.append(dict(requested_px=physical, requested_logical=logical,
                                 actual_logical=[window.width(), window.height()], scale=scale,
                                 screen_logical=[display.width(), display.height()],
                                 rows=board.proxy.rowCount(), log_expanded=window.logs.expanded,
                                 sidebar_visible=window.sidebar.isVisible()))
            if scale == 1.5 and physical == (1366, 768):
                self.assertTrue(window.grab().save(str(out / 'narrow-overview.png')))
        window.showMaximized()
        QTest.qWait(60)
        self.assertTrue(window.isMaximized())
        for toggle, widget in ((window.toggle_sidebar, window.sidebar), (window.logs.toggle_expanded, window.logs.text)):
            visible = widget.isVisible()
            toggle()
            self.assertNotEqual(widget.isVisible(), visible)
            toggle()
            self.assertEqual(widget.isVisible(), visible)
        self.assertEqual(window.dashboard.proxy.index(0, 0).data(Qt.ItemDataRole.UserRole).project_id, projects[0].project_id)
        (out / 'geometry.json').write_text(json.dumps(evidence, indent=2), encoding='utf-8')

    def test_capture_and_replay(self):
        scope = install_qt_test_scope(self)
        apply_theme(scope.app)
        out = Path(os.environ['OVERVIEW_EVIDENCE'])
        projects, logs, health = preview_snapshots()
        first = replace(projects[0], attention_records=(AttentionView(
            'DUT-03', 3, '14:38:49', 'PON 注册超时', '等待设备注册超时'),))
        projects = (first, *projects[1:])
        window = MainWindow(projects, logs)
        self.addCleanup(window.close)
        window.resize(1550, 930)
        window.dashboard.system_health.show()
        window.dashboard.system_health.update_status(health, .1, 100, 4, projects)
        window.show()
        QTest.qWait(150)
        self.assertTrue(window.grab().save(str(out / 'overview.png')))
        process = psutil.Process()
        baseline = process.memory_info().rss
        nav_resets, timings = [], []
        window.navigation_model.modelReset.connect(lambda: nav_resets.append(1))
        cpu = time.process_time()
        wall = time.perf_counter()
        for index in range(240):
            started = time.perf_counter()
            window.set_projects((replace(first, elapsed=f'06:{index // 60:02d}:{index % 60:02d}'), *projects[1:]))
            batch = tuple(LogView('14:39:01', 'INFO', first.project_id, first.name,
                                  f'Fake log {index}-{n}', first.run_id, 1) for n in range(16))
            window.logs.append_batch(batch)
            scope.app.processEvents()
            timings.append((time.perf_counter() - started) * 1000)
        elapsed = time.perf_counter() - wall
        cpu_seconds = time.process_time() - cpu
        expected = 240 * 16 + len(logs)
        self.assertEqual(len(window.logs.entries), expected)
        self.assertIn('Fake log 239-15', window.logs.text.toPlainText())
        self.assertEqual(window.dashboard.proxy.rowCount(), len(projects))
        metrics = dict(ticks=len(timings), log_lines=expected, display_blocks=window.logs.text.blockCount(),
                       wall_seconds=elapsed, process_cpu_seconds=cpu_seconds, core_percent=100*cpu_seconds/elapsed,
                       rss_before=baseline, rss_after=process.memory_info().rss,
                       update_median_ms=statistics.median(timings), update_p95_ms=sorted(timings)[227],
                       navigation_resets=len(nav_resets), scale=window.devicePixelRatioF())
        (out / 'metrics.json').write_text(json.dumps(metrics, indent=2), encoding='utf-8')
        if out.name == 'after':
            window.select_project(first.project_id)
            panel = window.logs
            panel.scope.setCurrentIndex(panel.scope.findData(1))
            if not panel.expanded:
                panel.toggle_expanded()
            scope.app.processEvents()
            self.assertEqual(panel.scope_id, first.project_id)
            self.assertTrue(window.grab().save(str(out / 'project-channel-log.png')))
