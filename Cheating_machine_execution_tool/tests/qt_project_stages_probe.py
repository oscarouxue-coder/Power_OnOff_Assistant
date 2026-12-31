"""Windows private-desktop review of project phase navigation."""
from dataclasses import replace
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from PySide6.QtTest import QTest
from qt_test_guard import install_qt_test_scope
from src.models.workbench_presentation import SavedChannelBinding
from src.ui.qt.main_window import MainWindow
from src.ui.qt.project_stages import PREPARE, MONITOR, aging_recovered
from src.ui.qt.theme import apply_theme
from src.ui.qt.visual_preview_data import preview_snapshots


class ProjectStageTests(unittest.TestCase):
    def setUp(self):
        self.scope = install_qt_test_scope(self)
        apply_theme(self.scope.app)
        projects, logs, _ = preview_snapshots()
        self.power = replace(projects[0], task_operation='aging.start', channel_snapshot_label='本次任务配置快照')
        self.aging = projects[1]
        self.ready = replace(projects[4], saved_revision='sample', directory='demo', can_configure=True,
            saved_channel_bindings=tuple(
            SavedChannelBinding(c.number, True, c.vlan, c.port, f'COM102/CH{c.number}') for c in self.power.channels),
            mapped_channels=tuple(range(1, 9)), channels=tuple(
                replace(c, state='unknown', cycle=None, stage='', detail='') for c in self.power.channels))
        self.done = replace(self.power, state='stopped', state_text='已停止', finished_text='结束于 2026-12-16 14:50:20',
                            task_stage='安全停止完成', can_stop=False, active_task_count=0, history_job=self.power.run_id,
                            channels=tuple(c if c.state == 'failed' else replace(c, state='stopped', stage='已停止')
                                           for c in self.power.channels))
        window = self.window = MainWindow((self.ready, self.power, self.aging), logs)
        self.addCleanup(window.close)
        window.resize(1366, 768)
        window.show()
        self.detail = window.detail
        self.addCleanup(apply_theme, self.scope.app, 9)
        QTest.qWait(50)

    def capture(self, name):
        QTest.qWait(190)
        folder = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if folder:
            self.assertTrue(self.window.grab().save(str(Path(folder) / ('stages-' + name + '.png'))))

    def test_stage_navigation_preview(self):
        d = self.detail
        tabs = d.phase_tabs
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())], ['测试准备', '运行监控'])
        self.assertFalse(hasattr(d, 'result_panel'))
        self.assertFalse(hasattr(d, 'view_result'))
        self.capture('overview')
        for p, name in ((self.ready, 'prepare'), (self.aging, 'aging'), (self.power, 'power'), (self.done, 'finished')):
            self.window.set_projects((self.ready, p if p is self.done else self.power, self.aging))
            self.window.select_project(p.project_id)
            self.assertEqual(tabs.currentIndex(), PREPARE if p is self.ready else MONITOR)
            self.assertEqual(d.setup_panel.isVisible(), p is self.ready)
            self.assertFalse(d.task_notice.isVisible())
            self.capture(name)
            if p is self.power:
                self.assertEqual(d.channels._columns, 4)
                self.assertEqual(d.execution_scroll.horizontalScrollBar().maximum(), 0)
                self.assertLessEqual(d.channels.tiles[-1].mapTo(d.execution_scroll.viewport(),
                    d.channels.tiles[-1].rect().bottomLeft()).y(), d.execution_scroll.viewport().height())

    def test_stage_switch_waits_for_admission_and_respects_reading(self):
        window, d = self.window, self.detail
        window.select_project(self.ready.project_id)
        active = replace(self.power, project_id=self.ready.project_id,
                         saved_channel_bindings=self.ready.saved_channel_bindings)
        window.follow_admitted_run(self.aging.project_id, active.run_id)
        self.assertEqual(d.phase_tabs.currentIndex(), PREPARE)
        window.follow_admitted_run(active.project_id, active.run_id)
        self.assertEqual(d.phase_tabs.currentIndex(), PREPARE)
        window.set_projects((active, self.aging))
        self.assertEqual(d.phase_tabs.currentIndex(), MONITOR)
        d.phase_tabs.setCurrentIndex(PREPARE)
        window.set_projects((replace(active, elapsed='06:22:00'), self.aging))
        self.assertTrue(d.setup_panel.isVisible())
        self.assertFalse(d.summary.isVisible())
        window.resize(800, 520)
        QTest.qWait(60)
        scroll = d.execution_scroll.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 10)
        scroll.setValue(10)
        finished = replace(self.done, project_id=active.project_id,
                           saved_channel_bindings=active.saved_channel_bindings)
        window.set_projects((finished, self.aging))
        QTest.qWait(60)
        self.assertEqual(scroll.value(), 10)
        self.assertFalse(d.task_notice.isVisible())
        self.assertTrue(d.setup_panel.isVisible())
        window.show_dashboard()
        window.select_project(finished.project_id)
        self.assertEqual(d.phase_tabs.currentIndex(), MONITOR)
        actions = d.results.menu().actions()
        self.assertEqual([a.text() for a in actions], ['挂测历史…', '任务与日志…', '复制交接摘要', '导出交接摘要…'])
        self.assertTrue(actions[1].isEnabled())
        requests = []
        d.shortcut_requested.connect(lambda *args: requests.append(args))
        actions[0].trigger()
        actions[1].trigger()
        self.assertEqual(requests, [('power_history', finished, None, None), ('project_history', finished, None, None)])
        with patch('src.ui.qt.project_detail.QApplication.clipboard') as clipboard:
            actions[2].trigger()
            self.assertIn(finished.name, clipboard.return_value.setText.call_args.args[0])
        exports = []
        d.handover_requested.connect(lambda project, text: exports.append((project, text)))
        actions[3].trigger()
        self.assertEqual(exports[0][0], finished)
        self.assertTrue(exports[0][1])
        window.set_projects((replace(finished, state='unknown', unresolved_tasks=True, history_job=''),))
        self.assertTrue(actions[1].isEnabled())
        self.assertTrue(d.task_notice.isVisible())
        self.assertIn('待核实', d.task_notice.text())
        self.assertTrue(actions[0].isEnabled())
        window.show_dashboard()
        window.select_project(finished.project_id)
        self.assertEqual(d.phase_tabs.currentIndex(), MONITOR)

    def test_stage_actions_and_narrow_geometry(self):
        d = self.detail
        self.window.horizontal.setSizes((258, 1108))
        initial = self.window.horizontal.sizes()[0]
        self.window.toggle_sidebar()
        self.assertTrue(self.window.sidebar.isHidden())
        self.window.toggle_sidebar()
        QTest.qWait(240)
        self.assertTrue(self.window._slide_clip.isHidden())
        self.assertTrue(self.window.sidebar.isVisible())
        self.assertAlmostEqual(self.window.horizontal.sizes()[0], initial, delta=1)
        self.window.select_project(self.ready.project_id)
        d.quick_environment.setEnabled(False)
        self.assertFalse(d.setup_panel.environment.isEnabled())
        d.quick_environment.setEnabled(True)
        self.assertTrue(d.setup_panel.environment.isEnabled())
        seen = []
        d.upgrade_requested.connect(lambda: seen.append('upgrade'))
        d.tool_actions[2].setEnabled(True)
        d.setup_panel.shortcuts[1].click()
        self.assertEqual(seen, ['upgrade'])
        d.tool_actions[2].setEnabled(False)
        self.assertFalse(d.setup_panel.shortcuts[1].isEnabled())
        self.window.select_project(self.aging.project_id)
        d.phase_tabs.setCurrentIndex(PREPARE)
        self.assertTrue(d.setup_panel.shortcuts[0].isHidden())
        for points in (9, 10, 12):
            apply_theme(self.scope.app, points)
            self.window.resize(800, 520)
            for phase in (PREPARE, MONITOR):
                d.phase_tabs.setCurrentIndex(phase)
                QTest.qWait(50)
                self.assertEqual(d.execution_scroll.horizontalScrollBar().maximum(), 0)
                self.assertTrue(d.rect().contains(d.stop_button.mapTo(d, d.stop_button.rect().bottomRight())))
                self.assertTrue(d.rect().contains(d.results.mapTo(d, d.results.rect().bottomRight())))
        self.capture('narrow')

    def test_stage_result_scope_and_recovery(self):
        window, d = self.window, self.detail
        window.select_project(self.power.project_id)
        recovery = replace(self.power, run_id='resume', power_history_job=self.power.run_id, resume_detail='续跑中')
        window.set_projects((recovery,))
        finished = replace(self.done, power_history_job=self.power.run_id, resume_detail='续跑结束')
        window.set_projects((finished,))
        self.assertEqual(d.phase_tabs.currentIndex(), MONITOR)
        self.assertFalse(d.task_notice.isVisible())
        self.assertIn('通道运行状态', d.channel_title.text())
        self.assertTrue(finished.channel_snapshot_label)
        self.assertEqual(d.channel_title.toolTip(), finished.channel_snapshot_label)
        other = replace(self.power, run_id='check', task_operation='network.line_check')
        window.set_projects((other,))
        self.assertFalse(d.task_notice.isVisible())
        window.set_projects((replace(other, state='completed', state_text='已完成', can_stop=False,
                                      active_task_count=0, channel_snapshot_label='', finished_text='14:55'),))
        self.assertFalse(d.task_notice.isVisible())
        self.assertEqual(d.task_notice.text(), '')
        self.assertEqual(d.phase_tabs.currentIndex(), MONITOR)
        self.assertIn('当前项目配置', d.channel_title.toolTip())
        data = self.aging.test_overview
        cleared = dict(data, rows=[dict(row, state='healthy') for row in data['rows']])
        self.assertTrue(aging_recovered(self.aging, replace(self.aging, test_overview=cleared)))
        for changed in (dict(cleared, rows=[]), dict(cleared, job_id='unrelated')):
            self.assertFalse(aging_recovered(self.aging, replace(self.aging, test_overview=changed)))
        quick = replace(self.done, run_id='quick', history_job='quick')
        window.follow_admitted_run(quick.project_id, quick.run_id)
        window.set_projects((quick,))
        self.assertEqual(d.phase_tabs.currentIndex(), MONITOR)
        self.assertFalse(d.task_notice.isVisible())
        window.follow_admitted_run(quick.project_id, quick.run_id)
        self.assertEqual(d.phase_tabs.currentIndex(), MONITOR)
        self.assertFalse(d.task_notice.isVisible())
