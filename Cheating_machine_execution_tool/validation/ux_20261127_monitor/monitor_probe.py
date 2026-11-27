"""Replay identical fake observations in the production Qt presentation."""
from dataclasses import replace
import json
import os
from pathlib import Path
import statistics
import time
import unittest

import psutil
from PySide6.QtTest import QTest
from qt_test_guard import install_qt_test_scope

from src.ui.qt.main_window import MainWindow
from src.ui.qt.theme import apply_theme
from src.ui.qt.visual_preview_data import preview_snapshots


class MonitorReplay(unittest.TestCase):
    def test_native_monitor_replay(self):
        scope = install_qt_test_scope(self)
        apply_theme(scope.app)
        projects, logs, _ = preview_snapshots()
        power, aging = projects[:2]
        window = MainWindow(projects, logs, demo=True)
        self.addCleanup(window.close)
        directory = Path(os.environ['MONITOR_UX_OUTPUT'])
        window.resize(1600, 1000)
        window.show()
        for project, filename in ((power, 'power'), (aging, 'aging')):
            window.select_project(project.project_id)
            QTest.qWait(100)
            self.assertTrue(window.grab().save(str(directory / (filename + '.png'))))
        template = aging.test_overview['rows']
        rows = [dict(row, dut_id=f'DUT-{dut:02}', label=f'DUT-{dut:02}')
                for dut in range(1, 17) for row in template]
        overview = dict(aging.test_overview, rows=rows)
        detail = window.detail
        panel = detail.test_type_panel
        detail.set_project(replace(aging, test_overview=overview))
        panel.table.selectRow(2)
        selected = panel._selected()
        process = psutil.Process()
        rss = process.memory_info().rss
        durations = []
        samples = []
        cpu = time.process_time()
        start = time.perf_counter()
        for index in range(200):
            row = 4 * (index % 16)
            rows = list(rows)
            rows[row] = dict(rows[row], checks=rows[row]['checks'] + 1)
            stamp = time.perf_counter()
            detail.set_project(replace(aging, test_overview=dict(overview, rows=rows)))
            scope.app.processEvents()
            durations.append((time.perf_counter() - stamp) * 1000)
            if index % 50 == 49:
                samples.append(process.memory_info().rss - rss)
            self.assertEqual(panel.table.item(row, 4).text(), str(rows[row]['checks']))
            self.assertEqual(panel._selected(), selected)
        duration = time.perf_counter() - start
        result = dict(frames=len(durations), rows=len(rows), wall_s=duration,
                      cpu_s=time.process_time() - cpu, median_ms=statistics.median(durations),
                      p95_ms=sorted(durations)[189], max_ms=max(durations), rss_delta_bytes=samples)
        (directory / 'metrics.json').write_text(json.dumps(result, indent=2), encoding='utf-8')


class MonitorChecks(unittest.TestCase):
    def test_geometry_identity_and_read_only_drilldown(self):
        scope = install_qt_test_scope(self)
        apply_theme(scope.app)
        projects, logs, _ = preview_snapshots()
        power, aging = projects[:2]
        window = MainWindow(projects, logs, demo=True)
        self.addCleanup(window.close)
        window.show()
        scale = window.devicePixelRatioF()
        geometry = []
        for width, height in ((1366, 768), (1920, 1080), (2560, 1440), (1024, 720)):
            window.resize(round(width / scale), round(height / scale))
            for project in (power, aging):
                window.select_project(project.project_id)
                QTest.qWait(35)
                detail = window.detail
                button = detail.stop_button
                self.assertTrue(button.isVisible())
                pos = button.mapTo(window, button.rect().topRight())
                self.assertTrue(window.rect().contains(pos))
                self.assertEqual(detail.execution_scroll.horizontalScrollBar().maximum(), 0)
                if project is aging:
                    panel = detail.test_type_panel
                    detail.focus_attention()
                    self.assertEqual(panel._selected(), ('DUT-02', 'iptv'))
                    self.assertEqual(panel.table.horizontalHeader().visualIndex(13), 6)
                    self.assertEqual(panel.table.item(3, 8).text(), '—')
                    detail.set_project(replace(aging, run_id='unrelated-job'))
                    self.assertTrue(detail.aging_alert.isHidden())
                    panel.table.clearSelection()
                    detail.focus_attention()
                    self.assertFalse(panel.table.selectedItems())
                geometry.append(dict(size=[window.width(), window.height()], scale=scale, stop=[pos.x(), pos.y()]))
        window.select_project(power.project_id)
        detail = window.detail
        selected = tuple(replace(c, selected=c.number <= 4) for c in power.channels)
        detail.set_project(replace(power, channels=selected))
        tile = detail.channels.tiles[0]
        self.assertEqual(len(detail.channels.tiles), 4)
        detail.channel_scope.setCurrentIndex(1)
        self.assertEqual(len(detail.channels.tiles), 8)
        self.assertEqual(detail.channel_model.rowCount(), 8)
        changed = (replace(selected[0], stage='已收到本轮回执'), *selected[1:])
        detail.set_project(replace(power, channels=changed))
        self.assertIs(tile, detail.channels.tiles[0])
        self.assertIn('已收到本轮回执', tile.toolTip())
        detail.focus_attention()
        self.assertIsNotNone(detail._metric_dialog)
        self.assertIn('当前异常', detail._metric_dialog.windowTitle())
        Path(os.environ['MONITOR_UX_OUTPUT'], 'geometry.json').write_text(json.dumps(geometry, indent=2), encoding='utf-8')


from qt_workbench_probe import QtProjectWorkspaceTests


class MonitorSnapshot(QtProjectWorkspaceTests):
    def test_live_fake_run_opens_only_original_snapshot(self):
        from PySide6.QtWidgets import QMessageBox, QPushButton
        from unittest.mock import patch

        engine, identifier = self._configured_execution()
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            self.controller.start_test()
            self.wait_for(engine.started.is_set)
        self.wait_for(lambda: bool(self.window.detail.project.configuration_identity))
        job, run, _ = self.window.detail.project.configuration_identity
        self.assertEqual(self.window.detail.project.run_id, job)
        self.window.set_mode_message('模拟设备验证 · 正式任务与冻结配置')
        self.window.resize(1600, 1000)
        QTest.qWait(100)
        button = next(b for b in self.window.detail.configuration.findChildren(QPushButton)
                      if b.isVisible() and '完整批次配置' in b.text())
        with patch('os.startfile') as explorer:
            button.click()
            self.wait_for(lambda: explorer.called)
            root = self.controller.adapter._service.projects.opened[identifier].root
            explorer.assert_called_once_with(str(root / 'runs' / run / 'Auto_power_on_off_tool/config'), 'explore')
        target = Path(os.environ['MONITOR_UX_OUTPUT']) / 'snapshot.png'
        self.assertTrue(self.window.grab().save(str(target)))
        self.assertFalse(engine.stop_observed.is_set())
        engine.finish.set()
        self.wait_for(lambda: not self.window.detail.project.active_task_count)
