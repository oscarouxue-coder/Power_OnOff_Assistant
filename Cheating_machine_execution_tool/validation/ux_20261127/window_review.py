"""Exercise secondary windows from an isolated, configured workspace."""
import json
import os
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Event
from unittest.mock import patch

from PySide6.QtCore import QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QScrollArea
from qt_workbench_probe import QtProjectWorkspaceTests
from qt_visual_preview_probe import ProjectOverviewTests


class RecoveryDisplay(ProjectOverviewTests):
    def test_recovered_batch_in_overview_and_detail(self):
        from PySide6.QtWidgets import QLabel
        from src.services.power_run_overview import project_power_attention

        rows = [dict(row, current_status='success', had_failure=bool(row['failure']),
                     resumed_after_failure=bool(row['failure'])) for row in self.power.test_overview['rows']]
        power = replace(self.power, channels=tuple(replace(channel, state='success') for channel in self.power.channels),
                        channel_text='8 个通道', task_stage='续跑成功', test_overview=dict(
                            self.power.test_overview, rows=rows, caught_up=True))
        power = project_power_attention(power, None, {})
        self.window.set_projects((power,))
        model = self.window.dashboard.model
        self.assertEqual(model.index(0, 5).data(), '0')
        self.assertEqual(model.index(0, 7).data(), '1 轮')
        self.window.select_project(power.project_id)
        detail = self.window.detail
        self.assertEqual(self._values(detail.cycle_metrics)[-2:], ('1 轮', '0'))
        detail.cycle_metrics.cards[-1].click()
        dialog = detail._metric_dialog
        self.assertIn('原批次回执已确认异常通道恢复', [label.text() for label in dialog.findChildren(QLabel)])
        dialog.close()


class WindowReview(QtProjectWorkspaceTests):
    def test_reply_cancel_during_independent_run(self):
        from PySide6.QtWidgets import QMessageBox
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService

        entered, release = Event(), Event()
        class Client(DiagnosticModelClient):
            from qt_execution_fakes import continue_chat_intent as complete

            def complete_stream(self, history, tools, stop, on_text=None):
                entered.set()
                if release.wait(12) and stop.is_set():
                    raise InterruptedError('fixture cancellation')
                raise AssertionError('expected the scoped reply cancellation')

        engine, project = self._configured_execution()
        service = self.controller.adapter._service
        service.models.save_profile(ProviderProfile(model='test-model', context_tokens=65536), 'fixture')
        try:
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
                self.wait_for(self.window.detail.start_button.isEnabled)
                self.window.detail.start_button.click()
                self.wait_for(lambda: engine.started.is_set() and self.window.projects[0].state == 'running')
            job = self.window.projects[0].run_id
            leases = dict(service.resources.owners)
            self.assertTrue(leases)
            with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'ai-data'), \
                    patch('src.services.ai_case_store.open_shared_cases',
                          side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'cases')), \
                    patch('src.services.qt_ai_chat.AiDiagnosticService',
                       side_effect=partial(AiDiagnosticService, client_factory=Client)):
                self.window.ai_chat_action.trigger()
                windows = self.controller.ai_chat.windows
                self.wait_for(lambda: project in windows and windows[project].new_button.isEnabled())
                chat = windows[project]
                chat.new_button.click()
                self.wait_for(lambda: chat.view and chat.view.selected and not chat.busy)
                chat.composer.setPlainText('解释测试记录中的时间单位')
                chat.send_button.click()
                self.wait_for(lambda: entered.is_set() and chat.stop_button.isEnabled() and chat.view.activity
                              and chat.view.activity.source == 'model_reply' and chat.view.activity.request_id)
                request = chat.view.activity.request_id
                chat.stop_button.click()
                self.wait_for(lambda: chat.view.activity.state == 'cancelling')
                release.set()
                self.wait_for(lambda: chat.view.activity.state == 'cancelled')
                self.assertEqual(chat.view.activity.request_id, request)
                chat.close()
            self.assertFalse(engine.calls[0][0].stop_event.is_set())
            self.assertEqual(dict(service.resources.owners), leases)
            self.assertEqual((self.window.projects[0].run_id, self.window.projects[0].state), (job, 'running'))
        finally:
            release.set()
            engine.finish.set()
        self.wait_for(lambda: self.window.projects[0].state == 'completed')
        self.assertFalse(engine.stop_observed.is_set())

    def test_secondary_windows(self):
        pipeline, identifier = self._configured_execution()
        workspace = self.controller
        results = {}

        def inspect(dialog, controls):
            dialog.resize(900, 500)
            QTest.qWait(50)
            title = dialog.windowTitle()
            result = dict(size=[dialog.width(), dialog.height()], controls={})
            results[title] = result
            if dialog is workspace.onu_query.windows.get(identifier):
                dialog.tabs.setCurrentWidget(dialog.register_button.parentWidget())
                scroll = dialog.findChild(QScrollArea, 'OnuConfigurationScroll')
                self.assertIsInstance(scroll, QScrollArea)
                scroll.ensureWidgetVisible(dialog.register_button, 0, 0)
                self.assertTrue(scroll.viewport().rect().contains(dialog.register_button.rect().translated(
                    dialog.register_button.mapTo(scroll.viewport(), QPoint()))))
                if dialog.devicePixelRatioF() == 1.5:
                    capture = Path(os.environ['DUTPILOT_QT_CAPTURE_DIRECTORY']) / 'onu-compact.png'
                    self.assertTrue(dialog.grab().save(str(capture)))
                scroll.verticalScrollBar().setValue(0)
            for name in controls:
                widget = getattr(dialog, name)
                point = widget.mapTo(dialog, QPoint())
                result['controls'][name] = widget.isVisible() and dialog.rect().contains(
                    widget.rect().translated(point))
            dialog.close()

        for name, controls in (
                ('parameter_writer', ('preflight_button', 'write_button', 'stop_button')),
                ('onu_query', ('save_button', 'stop_button', 'close_button')),
                ('model_settings', ('test_button', 'save_button', 'close_button')),
                ('log_history', ('source', 'close_button'))):
            owner = getattr(workspace, name)
            owner.open()
            self.wait_for(lambda: identifier in owner.windows and not owner.windows[identifier].busy)
            inspect(owner.windows[identifier], controls)
            self.wait_for(lambda: identifier not in owner.windows)
        workspace.open_single_power()
        self.wait_for(lambda: workspace._single_power_dialog is not None)
        inspect(workspace._single_power_dialog, ('review_button',))
        workspace.open_device_inventory(refresh_initial=False)
        inspect(workspace.device_inventory_dialog, ('refresh_button', 'tabs'))
        for kind in ('feishu', 'dingtalk'):
            workspace.open_platform_configuration(kind)
            dialog = workspace.platform_configuration_dialog
            self.wait_for(lambda: dialog.view is not None)
            inspect(dialog, ('save_button', 'more', 'close_button'))
        self.assertFalse(pipeline.calls)
        directory = Path(os.environ['DUTPILOT_QT_CAPTURE_DIRECTORY'])
        (directory / 'secondary.json').write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding='utf-8')
        for title, result in results.items():
            with self.subTest(window=title):
                self.assertLessEqual(result['size'][0], 900)
                self.assertLessEqual(result['size'][1], 500)
                self.assertTrue(all(result['controls'].values()), result)
