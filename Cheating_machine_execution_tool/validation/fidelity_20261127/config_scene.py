"""Exercise the selected rows and save-review projection from one temporary project."""
import os
from pathlib import Path

from PySide6.QtWidgets import QPushButton, QTableWidget
from qt_test_guard import install_qt_test_scope
from test_qt_channel_configuration import QtChannelConfigurationTests
from src.ui.qt.channel_configuration_dialog import ChannelConfigurationDialog
from src.ui.qt.theme import apply_theme


class MappingCapture(QtChannelConfigurationTests):
    def test_editor_and_review(self):
        app = install_qt_test_scope(self).app
        apply_theme(app)
        out = Path(os.environ['DUTPILOT_UX_OUTPUT'])
        draft = self.open()
        editor = ChannelConfigurationDialog(draft)
        editor.resize(1052, 840)
        editor.show()
        editor.device_ip.setText('192.0.2.1')
        for index, vlan, port, power, physical in (
            (0, 'VLAN116', 'COM16', 'COM101', '1'),
            (1, 'VLAN115', 'COM15', 'COM102', '2'),
            (6, 'VLAN122', 'COM22', 'COM102', '7'),
        ):
            row = editor.rows[index]
            row.vlan.setCurrentText(vlan)
            row.port.setCurrentText(port)
            row.power_port.setCurrentText(power)
            row.power_channel.setCurrentIndex(row.power_channel.findData(physical))
            row.enabled.setChecked(True)
        app.processEvents()
        self.assertTrue(editor.grab().save(str(out / 'configuration-wide.png')))
        arguments = dict(token=draft.token, revision=draft.revision, **editor._input())
        preview = self.preview(draft, arguments)
        self.assertEqual(set(preview.payload['power_ports']), {'COM101', 'COM102'})
        answers = []
        editor.show_save_review(preview.payload, answers.append)
        app.processEvents()
        review = editor.save_review
        table = review.findChild(QTableWidget)
        self.assertEqual(table.rowCount(), 3)
        for index, mapping in enumerate(preview.payload['mappings']):
            for column, expected in enumerate(mapping):
                self.assertEqual(table.item(index, column).text(), expected)
        if out.name != 'before':
            self.assertGreaterEqual(table.viewport().height(), sum(table.rowHeight(i) for i in range(3)))
        self.assertTrue(review.grab().save(str(out / 'configuration-review.png')))
        next(b for b in review.findChildren(QPushButton) if b.isDefault()).click()
        self.assertEqual(answers, [False])
        self.assertEqual(editor._input()['rows'], arguments['rows'])
        self.command('channels_editor_cancel', self.identifier, dict(token=draft.token))
        fresh_preview = self.preview(draft, arguments)
        editor.show_save_review(fresh_preview.payload, answers.append)
        app.processEvents()
        next(b for b in editor.save_review.findChildren(QPushButton) if b.text() == '确认保存').click()
        self.assertEqual(answers, [False, True])
        saved = self.commit(draft, fresh_preview).payload
        self.assertEqual([r['power_com'] for r in saved.values['channels'] if r['enabled']], ['COM101', 'COM102', 'COM102'])
        editor.set_draft(saved)
        editor.close()
