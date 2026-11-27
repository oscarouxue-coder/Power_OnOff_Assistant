"""Audit native Esc and title-bar close against the unsaved edit prompt."""
from unittest import TestCase
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox
from qt_test_guard import install_qt_test_scope
from src.models.qt_configuration import ConfigurationDraft
from src.services.qt_channel_configuration import channel_environment
from src.ui.qt.channel_configuration_dialog import ChannelConfigurationDialog


class CloseProbe(TestCase):
    def test_escape_and_window_close_preserve_edit_until_confirmed(self):
        app = install_qt_test_scope(self).app
        dialog = ChannelConfigurationDialog(ConfigurationDraft('id', '临时项目', 'token', 'rev', channel_environment()))
        dialog.show()
        dialog.device_ip.setText('192.0.2.1')
        app.processEvents()
        self.assertTrue(dialog.dirty)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as prompt:
            QTest.keyClick(dialog, Qt.Key_Escape)
            self.assertTrue(dialog.isVisible())
            self.assertEqual(prompt.call_count, 1)
            self.assertFalse(dialog.close())
            self.assertEqual(prompt.call_count, 2)
            prompt.return_value = QMessageBox.StandardButton.Yes
            self.assertTrue(dialog.close())
            self.assertEqual(prompt.call_count, 3)
