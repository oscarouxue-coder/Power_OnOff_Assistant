"""Private-desktop regression for the local ONU target table."""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QMessageBox, QPushButton, QStyle, QStyleOptionButton

from qt_test_guard import install_qt_test_scope
from src.ui.qt.column_widths import install_column_width_preferences
from src.services.qt_onu_query import CONNECTION_FIELDS, DISCOVERY_FIELDS
from src.ui.qt.onu_query_dialog import OnuQueryDialog
from src.ui.qt.theme import V13_PALETTE, apply_theme


class OnuTargetSelectionTests(unittest.TestCase):
    def setUp(self):
        scope = install_qt_test_scope(self)
        self.app = scope.app
        apply_theme(self.app)
        install_column_width_preferences(self.app)
        self.rows = [dict(serial_number=sn, pon_interface='demo')
                     for sn in ('DEMO003', 'DEMO001', 'DEMO002')]
        profile = dict.fromkeys(CONNECTION_FIELDS, '')
        profile.update(dict.fromkeys(DISCOVERY_FIELDS, 0))
        profile.update(olt_ip='192.0.2.10', source_ip='192.0.2.20', username='zte',
                       password='demo', shelf=1, slot=1, pon=5)
        snapshot = dict(token='demo', project='临时项目', family='C300',
            profiles={'C300': profile}, business={'C300': dict(onu_id=1, onu_type='demo',
                tcont_id=1, tcont_profile='demo', services='')}, active=False, stoppable=False,
            registered_job='', registered_family='', discovery='demo-1', discovery_family='C300',
            discovered=self.rows, action='', job='', state='')
        self.snapshot = snapshot
        self.dialog = OnuQueryDialog(snapshot, None)
        self.dialog.allow_close = True
        self.commands = QSignalSpy(self.dialog.command_requested)
        self.addCleanup(lambda: self.assertEqual(self.commands.count(), 0))
        self.page = self.dialog.provision
        self.dialog.tabs.setCurrentWidget(self.page)
        self.dialog.resize(1050, 740)
        self.dialog.show()
        self.app.processEvents()
        self.assertAlmostEqual(self.dialog.devicePixelRatioF(), float(os.environ['QT_SCALE_FACTOR']))

    def test_fold_connection_profile_preserves_results_and_active_query(self):
        dialog = self.dialog
        toggle = dialog.profile_toggle
        self.click_row(0)
        dialog.tabs.setCurrentIndex(1)
        rows = [dict(onu_interface='demo-1', serial_number='DEMO001', onu_type='demo', state='online')]
        dialog.apply_job(dict(self.snapshot, registered_job='demo-query', registered_family='C300',
                              registered_rows=rows, active=True, stoppable=True))
        table = dialog.tables['registered']
        table.selectRow(0)
        self.assertTrue(toggle.isChecked())
        self.app.processEvents()
        original_height = table.viewport().visibleRegion().boundingRect().height()
        for _ in range(2):
            QTest.mouseClick(toggle, Qt.LeftButton, pos=QPoint(toggle.width() - 4, toggle.height() // 2))
            self.app.processEvents()
            self.assertFalse(toggle.isChecked())
            self.assertGreater(table.viewport().visibleRegion().boundingRect().height(), original_height)
            self.assertTrue(dialog.stop_button.isEnabled())
            for control in (dialog.family, *dialog.inputs.values(), *dialog.scope.values(),
                            dialog.buttons['connection'], dialog.save_button):
                self.assertFalse(control.isVisible())
            QTest.keyClick(toggle, Qt.Key_Space)
            self.app.processEvents()
            self.assertTrue(dialog.family.isVisible())
            self.assertFalse(dialog.family.isEnabled())
            self.assertFalse(dialog.save_button.isEnabled())
            self.assertEqual(dialog.tabs.currentIndex(), 1)
            self.assertEqual(dialog._selected_registered(), ['demo-1'])
            self.assert_checked('DEMO003')

    def test_connection_layout_is_shared_and_restored_only_after_close(self):
        with TemporaryDirectory() as directory:
            filename = Path(directory) / 'layout.ini'
            preferences = install_column_width_preferences(self.app, filename)
            first = OnuQueryDialog(self.snapshot, None)
            first.show()
            self.assertTrue(first.profile.isVisible())
            first.profile_toggle.click()
            first.scope['pon'].setValue(7)
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Cancel):
                self.assertFalse(first.close())
            self.assertTrue(first.isVisible())
            self.assertTrue(preferences.onu_connection_expanded())

            first.allow_close = True
            self.assertTrue(first.close())
            self.assertFalse(preferences.onu_connection_expanded())
            for expanded in (False, True):
                preferences.flush()
                preferences = install_column_width_preferences(self.app, filename)
                reopened = OnuQueryDialog(dict(self.snapshot, project='另一项目'), None)
                reopened.show()
                self.assertEqual(reopened.profile_toggle.isChecked(), expanded)
                self.assertEqual(reopened.profile.isVisible(), expanded)
                reopened.profile_toggle.setChecked(True)
                reopened.allow_close = True
                self.assertTrue(reopened.close())
            preferences.flush()

    def test_connection_header_paints_right_chevron_at_each_font_size(self):
        dialog = self.dialog
        toggle = dialog.profile_toggle
        self.app.setActiveWindow(dialog)
        dialog.resize(880, 740)
        dialog.tabs.setCurrentIndex(0)
        self.addCleanup(apply_theme, self.app, 9)
        capture = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        heights = []
        for points in (9, 12):
            apply_theme(self.app, points)
            for expanded in (True, False):
                toggle.setChecked(expanded)
                dialog.tabs.tabBar().setFocus()
                self.app.processEvents()
                image = toggle.grab().toImage()
                scale = toggle.devicePixelRatioF()
                mid = image.height() // 2
                self.assertEqual(image.pixelColor(image.width() // 2, mid).name(), '#edf5f4')
                # Only the chevron paints dark pixels in this trailing inset.
                ink = [(x, y) for x in range(image.width() - round(30 * scale), image.width() - round(8 * scale))
                       for y in range(2, image.height() - 2) if image.pixelColor(x, y).red() < 180]
                self.assertTrue(ink)
                xs, ys = zip(*ink)
                self.assertLessEqual(abs((max(ys) + min(ys)) / 2 - mid), 2)
                if expanded:
                    self.assertGreater(max(xs) - min(xs), max(ys) - min(ys))
                    center_x = (min(xs) + max(xs)) // 2
                    self.assertGreater(min(y for x, y in ink if x == center_x), mid)
                else:
                    self.assertGreater(max(ys) - min(ys), max(xs) - min(xs))
                    self.assertGreater(max(x for x, y in ink if y == mid), (max(xs) + min(xs)) / 2)
                if capture and points == 9 and scale == 1:
                    bottom = dialog.tabs.mapTo(dialog, QPoint(0, 0)).y() + (85 if expanded else 165)
                    name = 'expanded.png' if expanded else 'collapsed.png'
                    self.assertTrue(dialog.grab(QRect(0, 0, dialog.width(), bottom)).save(str(Path(capture) / name)))
            heights.append(toggle.height())
            before_focus = toggle.grab().toImage()
            toggle.setFocus(Qt.FocusReason.TabFocusReason)
            self.app.processEvents()
            self.assertTrue(toggle.hasFocus())
            self.assertEqual(toggle.grab().toImage(), before_focus)
        self.assertGreater(heights[1], heights[0])

    def test_fold_keeps_unsaved_input_and_review_reveals_field(self):
        dialog = self.dialog
        self.app.setActiveWindow(dialog)
        dialog.scope['pon'].setValue(7)
        dialog.profile_toggle.click()
        self.assertTrue(dialog.profile.isHidden())
        self.assertTrue(dialog.focus_review(SimpleNamespace(field='pon')))
        self.app.processEvents()
        self.assertTrue(dialog.profile_toggle.isChecked())
        self.assertTrue(dialog.scope['pon'].hasFocus())
        self.assertEqual(dialog.scope['pon'].value(), 7)
        self.assertTrue(dialog.save_button.isEnabled())
        self.assertFalse(dialog.buttons['connection'].isEnabled())

    def test_tab_focus_keeps_selection_without_dotted_text_outline(self):
        tabs = self.dialog.tabs.tabBar()
        self.app.setActiveWindow(self.dialog)
        self.dialog.tabs.setCurrentIndex(0)
        self.assertEqual(tabs.tabText(0), '未注册 ONU')

        def selected_tab():
            return tabs.grab(tabs.tabRect(tabs.currentIndex())).toImage()

        self.addCleanup(apply_theme, self.app, 9)
        for points in (9, 12):
            apply_theme(self.app, points)
            self.dialog.save_button.setFocus()
            self.app.processEvents()
            idle = selected_tab()
            QTest.mouseClick(tabs, Qt.LeftButton, pos=tabs.tabRect(1).center())
            self.assertEqual(tabs.currentIndex(), 1)
            QTest.mouseClick(tabs, Qt.LeftButton, pos=tabs.tabRect(0).center())
            self.assertEqual(tabs.currentIndex(), 0)
            self.assertEqual(selected_tab(), idle)
            self.dialog.save_button.setFocus()
            QTest.keyClick(self.dialog.save_button, Qt.Key_Tab)
            self.assertTrue(tabs.hasFocus())
            self.assertEqual(selected_tab(), idle)
            QTest.keyClick(tabs, Qt.Key_Right)
            self.assertEqual(tabs.currentIndex(), 1)
            QTest.keyClick(tabs, Qt.Key_Left)
            self.assertEqual(tabs.currentIndex(), 0)
            image = selected_tab()
            self.assertEqual(image, idle)
            stripe = [image.pixelColor(image.width() // 2, y).name() for y in range(image.height())]
            self.assertNotIn(V13_PALETTE.info.lower(), stripe[:4])
            self.assertIn(V13_PALETTE.brand.lower(), stripe[-4:])
            QTest.keyClick(tabs, Qt.Key_Tab)
            self.assertFalse(tabs.hasFocus())
            QTest.keyClick(self.app.focusWidget(), Qt.Key_Backtab)
            self.assertTrue(tabs.hasFocus())

    def click_row(self, visual_row, *, settle=True):
        table = self.page.table
        logical = table.verticalHeader().logicalIndex(visual_row)
        control = self.page.targets[logical][1]
        rect = table.visualRect(table.model().index(logical, 0))
        self.assertEqual(control.geometry(), rect)
        option = QStyleOptionButton()
        control.initStyleOption(option)
        indicator = control.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, control)
        point = rect.topLeft() + indicator.center()
        self.assertEqual(table.indexAt(point).row(), logical)
        self.assertIs(table.viewport().childAt(point), control)
        QTest.mouseClick(self.dialog.windowHandle(), Qt.MouseButton.LeftButton,
                         pos=table.viewport().mapTo(self.dialog, point))
        self.assertEqual(table.currentRow(), logical)
        if settle:
            self.app.processEvents()

    def assert_checked(self, *serials):
        expected = set(serials)
        for row, (target, control, _) in enumerate(self.page.targets):
            self.assertEqual(self.page.table.item(row, 1).text(), target['serial_number'])
            self.assertIs(self.page.table.cellWidget(row, 0), control)
            self.assertEqual(control.isChecked(), target['serial_number'] in expected)

    def click_header(self, column):
        header = self.page.table.horizontalHeader()
        point = QPoint(header.sectionViewportPosition(column) + header.sectionSize(column) // 2,
                       header.height() // 2)
        QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.app.processEvents()

    def test_clicks_and_focus(self):
        self.click_row(0)
        self.assert_checked('DEMO003')
        self.click_row(1)
        self.assert_checked('DEMO003', 'DEMO001')
        self.page.table.setCurrentCell(0, 1)
        control = self.page.targets[1][1]
        QTest.keyClick(control, Qt.Key.Key_Space)
        self.assertEqual(self.page.table.currentRow(), 1)
        self.assert_checked('DEMO003')
        QTest.keyClick(control, Qt.Key.Key_Space)
        self.assert_checked('DEMO003', 'DEMO001')
        self.click_row(0)
        self.assert_checked('DEMO001')
        self.page.targets[2][2].setFocus()
        self.click_row(2)
        self.assert_checked('DEMO001', 'DEMO002')
        self.click_row(1)
        self.assert_checked('DEMO002')

    def test_rapid_cross_row_clicks(self):
        for _ in range(10):
            self.click_row(0, settle=False)
            self.assert_checked('DEMO003')
            self.click_row(1, settle=False)
            self.assert_checked('DEMO003', 'DEMO001')
            self.click_row(0, settle=False)
            self.assert_checked('DEMO001')
            self.click_row(1, settle=False)
            self.assert_checked()
        self.app.processEvents()

    def test_hit_immediately_after_header_reorder(self):
        self.page.table.horizontalHeader().sectionClicked.emit(1)
        self.click_row(0, settle=False)
        self.assert_checked('DEMO001')
        self.click_row(2, settle=False)
        self.assert_checked('DEMO001', 'DEMO003')

    def test_current_row_after_existing_checkbox_focus(self):
        self.page.set_discovery('demo-2', self.rows[:2])
        self.dialog.resize(840, 620)
        self.app.processEvents()
        self.click_row(0)
        self.click_row(1)
        self.click_row(1)
        self.assert_checked('DEMO003')
        self.page.table.setCurrentCell(0, 1)
        self.assertEqual(self.page.table.currentRow(), 0)
        self.click_row(1)
        self.assert_checked('DEMO003', 'DEMO001')

    def test_sort_refresh_and_bulk_selection(self):
        self.click_header(1)
        self.click_row(0)
        self.assert_checked('DEMO001')
        self.click_row(2)
        self.assert_checked('DEMO001', 'DEMO003')
        self.click_header(0)
        self.click_row(0)
        self.assert_checked('DEMO001', 'DEMO002', 'DEMO003')
        self.page.set_discovery('demo-1', self.rows)
        self.assert_checked('DEMO001', 'DEMO002', 'DEMO003')
        self.page.set_discovery('demo-2', list(reversed(self.rows)))
        self.app.processEvents()
        self.assert_checked()
        self.click_row(1)
        self.assert_checked('DEMO001')
        current = self.page.table.currentRow()
        for text, expected in (('全选', ('DEMO001', 'DEMO002', 'DEMO003')), ('清除', ())):
            button = next(control for control in self.page.findChildren(QPushButton) if control.text() == text)
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            self.app.processEvents()
            self.assert_checked(*expected)
            self.assertEqual(self.page.table.currentRow(), current)
