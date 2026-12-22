"""Native checks of five review windows assembled from the actual Qt dialogs."""
import os
from pathlib import Path
import unittest
from html import escape
from types import SimpleNamespace

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QLineEdit, QPushButton, QVBoxLayout, QWidget
from qt_test_guard import install_qt_test_scope

from src.ui.qt.module_visual_preview import MODULES, ModuleVisualPreview
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.theme import apply_theme, button
from src.ui.qt.visual_preview import VisualPreview


SCREENSHOTS = ('serial', 'upgrade', 'dut', 'configuration', 'channels')


class ModuleVisualPreviewTests(unittest.TestCase):
    def test_compact_header_preserves_long_scope_and_wraps_all_actions(self):
        scope = install_qt_test_scope(self)
        apply_theme(scope.app)
        dialog = QDialog()
        self.addCleanup(dialog.close)
        title = 'AI 助手 · ' + '长项目名<&>' * 12
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(0, 0, 0, 0)
        header = ModuleHeader(dialog, 'chat')
        layout.addWidget(header)
        layout.addStretch()
        controls = [button(name) for name in ('目标项目', '诊断报告…', '已确认案例…', '模型连接…', '收起详情')]
        for control in controls:
            header.actions.addWidget(control)
        dialog.show()
        for width in (900, 390, 310, 900):
            with self.subTest(width=width):
                dialog.resize(width, 280)
                # A changed row count posts another layout request to the dialog.
                QTest.qWait(30)
                self.assertEqual(dialog.width(), width)
                self.assertEqual(header.scope.toolTip(), '<qt>' + escape(title) + '</qt>')
                occupied = [header.name.geometry()]
                for control in controls:
                    self.assertTrue(control.isVisible())
                    rect = control.geometry()
                    self.assertTrue(header.rect().contains(rect))
                    self.assertFalse(any(rect.intersects(previous) for previous in occupied))
                    occupied.append(rect)
                if width == 900:
                    natural_height = max(40, max(w.sizeHint().height() for w in controls) + 6)
                    self.assertIn(header.height(), (natural_height, natural_height + 1))
                else:
                    self.assertGreater(header.height(), 40)
        controls[2].hide()
        header.set_caption('AI 助手 · 工作台')
        scope.app.processEvents()
        self.assertTrue(controls[2].isHidden())
        self.assertEqual(header.scope.text(), '·  工作台')

    def test_dialog_titles_start_at_the_same_height_as_firmware(self):
        from PySide6.QtCore import QPoint
        from src.ui.qt.model_settings_dialog import ModelSettingsDialog
        from src.ui.qt.parameter_writer_dialog import ParameterWriterDialog
        from src.ui.qt.visual_preview_data import module_preview_snapshots

        scope = install_qt_test_scope(self)
        apply_theme(scope.app)
        serial, upgrade, dut, configuration, channels = module_preview_snapshots()
        settings = dict(table_path='', initial_username='', initial_password='', parallel_count=1,
                        clear_parameters=False, exit_aging=False)
        params = dict(project=upgrade['project'], token=upgrade['token'], targets=upgrade['targets'],
                      active=False, stoppable=False, job='', state='idle', stage='', settings=settings)
        project = SimpleNamespace(name=upgrade['project'], project_id=upgrade['project_id'])
        dialogs = [MODULES[1][1](upgrade), ParameterWriterDialog(params, None), ModelSettingsDialog(project, None),
                   MODULES[2][1](dut), MODULES[3][1](configuration), MODULES[4][1](channels), MODULES[0][1](serial)]
        for dialog in dialogs:
            with self.subTest(dialog=dialog.windowTitle()):
                dialog.show()
                QTest.qWait(30)
                header = dialog.findChild(ModuleHeader)
                caption = dialog.findChild(QWidget, 'WindowCaption')
                start = caption.geometry().bottom() + 1 if caption is not None else 0
                self.assertEqual(header.mapTo(dialog, QPoint()).y(), start)
                self.assertEqual(header.line.contentsMargins().top(), header.line.contentsMargins().bottom())
                if dialog is dialogs[0]:
                    center = header.name.geometry().center().y()
                self.assertLessEqual(abs(header.name.geometry().center().y() - center), 1)
                if dialog is not dialogs[-1]:
                    self.assertEqual(header.height(), 40)

    def test_real_controls_and_fixture_match_in_both_layouts(self):
        from src.ui.qt.serial_terminal_dialog import SerialTerminalDialog
        scope = install_qt_test_scope(self)
        apply_theme(scope.app)
        workbench = VisualPreview()
        self.addCleanup(workbench.close)
        workbench.show()
        entry = next(control for control in workbench.findChildren(QPushButton)
                     if control.text() == '业务窗口预览…')
        entry.click()
        preview = workbench.findChild(ModuleVisualPreview)
        self.assertIsNotNone(preview)
        self.addCleanup(preview.close)
        preview.resize(1060, 840)
        self.assertTrue(preview.isVisible())
        for index, (name, kind) in enumerate(MODULES):
            with self.subTest(module=name):
                # The serial preview uses a factory that also supplies its log buffers.
                if index == 0:
                    kind = SerialTerminalDialog
                preview.modules.setCurrentIndex(index)
                before, after = (preview.versions.widget(n) for n in range(2))
                self.assertIsInstance(before, kind)
                self.assertIsInstance(after, kind)
                self.assertEqual(before.windowTitle(), after.windowTitle())
                self.assertEqual(before.feedback.text(), after.feedback.text())
                self._check_fixture(index, before, after)
                for variant in range(2):
                    preview.variant_buttons.button(variant).click()
                    QTest.qWait(40)
                    self.assertTrue(preview.versions.widget(variant).isVisible())
                    self._capture(preview, index, variant, narrow=False)
                preview.resize(640, 520)
                QTest.qWait(40)
                self.assertLessEqual(preview.width(), 640)
                control = after.stop_button if index in (0, 1, 2) else after.save_button
                self.assertTrue(control.isVisible())
                self.assertTrue(preview.rect().contains(control.mapTo(preview, control.rect().bottomRight())))
                self._capture(preview, index, 1, narrow=True)
                preview.resize(1060, 840)

    def _check_fixture(self, index, before, after):
        if index == 0:
            self.assertEqual(after.tabs.count(), 2)
            self.assertEqual(before.views['vlan116']['output'].toPlainText(), after.views['vlan116']['output'].toPlainText())
            self.assertTrue(after.views['vlan118']['status'].property('previewIssue'))
            self.assertFalse(after.views['vlan118']['input'].isEnabled())
        elif index == 1:
            self.assertEqual(before.results.toPlainText(), after.results.toPlainText())
            self.assertIn('等待设备启动超时', after.results.toPlainText())
            self.assertEqual(after.password.echoMode(), QLineEdit.EchoMode.Password)
        elif index == 2:
            self.assertEqual(after.tabs.count(), 7)
            self.assertEqual(before.status.toPlainText(), after.status.toPlainText())
            for tab in range(after.tabs.count()):
                after.tabs.setCurrentIndex(tab)
                self.assertEqual(len(after.targets), 3)
            after.tabs.setCurrentIndex(0)
        elif index == 3:
            self.assertEqual(before.tabs.count(), after.tabs.count())
            self.assertEqual(before.draft.values, after.draft.values)
        else:
            self.assertEqual([row.number for row in after.rows], list(range(1, 9)))
            self.assertEqual(after.rows[0].dut_label.text(), 'DUT01')
            self.assertEqual(before.rows[0].source.text(), after.rows[0].source.text())
            self.assertTrue(after.rows[0].source.isReadOnly())

    def _capture(self, preview, index, variant, *, narrow):
        folder = os.environ.get('DUTPILOT_MODULE_PREVIEW_DIRECTORY')
        scale = preview.devicePixelRatioF()
        if folder and ((scale == 1 and not narrow) or (scale == 1.5 and narrow)):
            suffix = '-narrow' if narrow else ''
            version = 'after' if variant else 'before'
            path = Path(folder) / f'{SCREENSHOTS[index]}-{version}{suffix}.png'
            self.assertTrue(preview.grab().save(str(path)), str(path))
