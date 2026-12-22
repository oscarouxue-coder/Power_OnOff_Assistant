"""Capture offline function-icon evidence from the production views on a private desktop."""
import os
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QEnterEvent, QHoverEvent, QIcon, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QTabWidget, QToolBar, QToolButton, QWidget
from qt_test_guard import install_qt_test_scope

from src.ui.qt.main_window import MainWindow
from src.ui.qt.model_settings_dialog import ModelSettingsDialog
from src.ui.qt.project_wizard import ProjectWizard
from src.ui.qt.theme import V13_PALETTE, apply_theme
from src.ui.qt.visual_preview_data import POWER, preview_snapshots


class FunctionIconTests(unittest.TestCase):
    def setUp(self):
        self.scope = install_qt_test_scope(self)
        apply_theme(self.scope.app)
        projects, logs, _ = preview_snapshots()
        self.window = MainWindow(projects, logs)
        self.addCleanup(self.window.close)
        self.window.mode_label.setText('离线模拟')
        # Unbound actions. Only the widgets are enabled, with no business controller.
        for control in (self.window.resource_refresh_action, self.window.ai_chat_action,
                        self.window.devices_action, self.window.settings_button):
            control.setEnabled(True)
        self.window.resize(1440, 900)
        self.toolbar = self.window.findChild(QToolBar, 'GlobalHeader')

    def capture(self, widget, scene):
        QTest.qWait(180)
        scale = float(os.environ['QT_SCALE_FACTOR'])
        self.assertAlmostEqual(widget.devicePixelRatioF(), scale)
        output = os.environ.get('DUTPILOT_FUNCTION_ICON_CAPTURE')
        if output:
            path = Path(output) / f'{scene}-{scale:g}.png'
            self.assertTrue(widget.grab().save(str(path)), str(path))

    def test_offline_pages(self):
        window = self.window
        window.show()
        self.capture(window, 'overview')
        self.assertEqual(window.dashboard.summary.accessibleName(), '共 6 个项目 · 运行中 2 · 需关注 2 · 等待中 1')
        window.select_project(POWER)
        self.capture(window, 'detail')
        self.assertEqual(window.detail.overview_title.text(), '运行概览')
        window.show_dashboard()
        window.resize(800, 520)
        self.capture(window, 'narrow')
        self.assertEqual(window.dashboard.cards.horizontalScrollBar().maximum(), 0)
        wizard = ProjectWizard(window)
        self.addCleanup(wizard.close)
        wizard.show()
        wizard.test_type.setCurrentIndex(1)
        self.capture(wizard, 'wizard')
        wizard.test_type.setCurrentIndex(0)
        wizard.hide()
        settings = ModelSettingsDialog(window.projects[0], window)
        self.addCleanup(settings.close)
        settings.show()
        QTest.qWait(50)
        self.assertTrue(settings.fields['name'].isVisible())
        self.assertEqual(settings.key.text(), '')

    def test_toolbar_brand_and_sidebar(self):
        window = self.window
        window.show()
        row = window.menuWidget().layout()
        toggle, brand, subtitle = [row.itemAt(i).widget() for i in range(3)]
        self.assertEqual(toggle.accessibleName(), '折叠 / 展开项目导航')
        self.assertEqual((brand.text(), subtitle.text()), ('DUTPilot', '综合测试工作台'))
        self.assertNotIn('D', [label.text() for label in window.menuWidget().findChildren(QLabel)])
        self.assertTrue(all(widget.isVisible() for widget in (toggle, brand, subtitle)))
        self.capture(window, 'overview')
        window.select_project(POWER)
        window.show_dashboard()
        window.resize(800, 520)
        self.capture(window, 'narrow')
        self.assertTrue(window.sidebar.isHidden())
        for width, height in ((800, 520), (1440, 900)):
            window.resize(width, height)
            QTest.qWait(60)
            self.assertTrue(all(widget.isVisible() for widget in (toggle, brand, subtitle)))
            hidden = window.sidebar.isHidden()
            for expected in (not hidden, hidden):
                toggle.setFocus()
                QTest.keyClick(toggle, Qt.Key.Key_Space)
                self.assertEqual(window.sidebar.isHidden(), expected)
            self.assertEqual(window.dashboard.summary.accessibleName(), '共 6 个项目 · 运行中 2 · 需关注 2 · 等待中 1')

    def test_native_window_inherits_01_application_icon(self):
        import ctypes
        from ctypes import wintypes
        from src.ui.qt import application

        app = self.scope.app
        self.addCleanup(app.setWindowIcon, app.windowIcon())
        # The isolation guard already created QApplication and established DPI.
        # Run the launcher's own resource lookup and setWindowIcon on that app.
        with patch.object(application, 'QApplication', return_value=app), patch.object(application, 'QGuiApplication'):
            self.assertIs(application._create_application(), app)
        expected = QIcon(str(Path(__file__).resolve().parents[1] / 'assets/icons/DUTPilot-01.ico'))
        self.assertTrue(expected.availableSizes())
        window = MainWindow()
        self.addCleanup(window.close)
        window.show()
        QTest.qWait(100)
        for size in expected.availableSizes():
            reference = expected.pixmap(size, 1.0).toImage()
            self.assertEqual(window.windowIcon().pixmap(size, 1.0).toImage(), reference)
        user32 = ctypes.windll.user32
        message = user32.SendMessageW
        message.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        message.restype = ctypes.c_ssize_t
        # WM_GETICON (small and large) with the documented class-icon fallback.
        class_icon = user32.GetClassLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user32.GetClassLongW
        class_icon.argtypes = (wintypes.HWND, ctypes.c_int)
        class_icon.restype = ctypes.c_void_p
        # Compare native to native, including Qt/Windows alpha and mask conversion.
        reference_window = QWidget()
        self.addCleanup(reference_window.close)
        reference_window.setWindowIcon(expected)
        reference_window.show()
        QTest.qWait(40)

        def read_icon(widget, kind, class_index):
            hwnd = int(widget.winId())
            handle = message(hwnd, 0x007F, kind, 0) or class_icon(hwnd, class_index)
            self.assertTrue(handle)
            image = QImage.fromHICON(handle)
            self.assertFalse(image.isNull())
            return image

        for kind, class_index in ((0, -34), (1, -14)):
            with self.subTest(native_icon=kind):
                self.assertEqual(read_icon(window, kind, class_index), read_icon(reference_window, kind, class_index))

    def test_actions_states_and_type_metadata(self):
        from src.models.project_profile import TEST_TYPES
        from src.ui.qt.showcase_components import semantic_icon, test_type_symbol

        window = self.window
        window.show()
        calls = []
        self.assertNotIn('AI 模型连接', [action.text() for action in self.toolbar.actions()])
        expected = ((window.resource_refresh_action, '刷新串口/网卡', 'refresh'),
                    (window.ai_chat_action, 'Ai助手', 'chat'),
                    (window.devices_action, '设备管理', 'devices'))
        for action, title, symbol in expected:
            control = self.toolbar.widgetForAction(action)
            self.assertIs(control.defaultAction(), action)
            self.assertEqual((control.text(), control.accessibleName()), (title, title))
            self.assertEqual(control.iconSize(), QSize(16, 16))
            self.assertEqual(control.icon().cacheKey(), semantic_icon(symbol, '#DDECEF', on_dark=True).cacheKey())
            action.triggered.connect(lambda checked=False, key=title: calls.append(key))
            control.setFocus()
            QTest.keyClick(control, Qt.Key.Key_Space)
            self.assertEqual(calls[-1], title)
            for mode, ink in ((QIcon.Mode.Normal, '#ddecef'), (QIcon.Mode.Active, '#ffffff'),
                              (QIcon.Mode.Disabled, '#a1acb9')):
                image = control.icon().pixmap(QSize(16, 16), window.devicePixelRatioF(), mode).toImage()
                self.assertEqual(image.width(), round(16 * window.devicePixelRatioF()))
                self.assertTrue(any(image.pixelColor(x, y).name() == ink and image.pixelColor(x, y).alpha() > 200
                                    for x in range(image.width()) for y in range(image.height())))
        self.assertEqual(calls, [title for _, title, _ in expected])
        self.assertEqual(window.resource_refresh_action.toolTip(), '只读刷新本机串口和网卡候选')
        self.assertEqual(window.settings_button.accessibleName(), '全局设置')
        refresh = self.toolbar.widgetForAction(window.resource_refresh_action)
        self.scope.app.setActiveWindow(window)
        refresh.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        refresh.setFocus(Qt.FocusReason.TabFocusReason)
        self.assertTrue(refresh.hasFocus())
        hovered = refresh.grab().toImage()
        colors = {hovered.pixelColor(x, y).name() for x in range(hovered.width()) for y in range(hovered.height())}
        self.assertIn('#166569', colors)
        refresh.clearFocus()
        self.assertEqual(refresh.grab().toImage(), hovered)
        refresh.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
        window.resource_refresh_action.setEnabled(False)
        disabled = refresh.grab().toImage()
        self.assertNotEqual(disabled, hovered)
        QTest.keyClick(refresh, Qt.Key.Key_Space)
        self.assertEqual(len(calls), len(expected))
        self.assertFalse(window.dashboard.cards_button.icon().isNull())
        self.assertFalse(window.dashboard.list_button.icon().isNull())
        for key, symbol in (('power_cycle', 'power-cycle'), ('service_aging', 'heartbeat')):
            self.assertEqual(test_type_symbol(key, '其它类型'), symbol)
            self.assertEqual(test_type_symbol('', TEST_TYPES[key]), symbol)
        self.assertIsNone(test_type_symbol('future_type', '自动开关机'))
        self.assertIsNone(test_type_symbol('', '样机升级'))
        power, aging = window.projects[:2]
        unknown = replace(aging, project_id='other', project_type='unsupported', name=power.name)
        window.set_projects((power, aging, unknown))
        for project, symbol in ((aging, 'heartbeat'), (power, 'power-cycle'), (unknown, None)):
            window.select_project(project.project_id)
            view = window.detail.type_symbol
            self.assertEqual(view.isVisible(), bool(symbol))
            if symbol:
                self.assertEqual(view.icon.cacheKey(), semantic_icon(symbol).cacheKey())

        window.show_dashboard()
        for width, height in ((1440, 900), (800, 520)):
            window.resize(width, height)
            QTest.qWait(60)
            board = window.dashboard
            self.assertEqual((window.width(), window.height()), (width, height))
            self.assertGreaterEqual(board.summary.width(), board.summary.sizeHint().width())
            board.list_button.click()
            self.assertEqual(board.views.currentWidget(), board.table)
            board.cards_button.click()
            self.assertEqual(board.views.currentWidget(), board.cards)

    def test_ready_header_releases_space_and_preserves_status_and_refresh(self):
        from tempfile import TemporaryDirectory
        from src.models.workbench_presentation import WorkspaceHealthView
        from src.services.qt_workspace_adapter import ProjectCommandResult
        from src.ui.qt.workspace_controller import WorkspaceController

        window = MainWindow(demo=False)
        self.addCleanup(window.close)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        adapter = Mock()
        adapter.closed.is_set.return_value = False
        adapter.health_snapshot.return_value = WorkspaceHealthView(None, 0, 32, 0, 0, None, None, None, None)
        controller = WorkspaceController(window, Path(temporary.name), adapter=adapter)
        controller.timer.stop()
        self.addCleanup(controller.app_update.worker.finish_close)
        self.addCleanup(setattr, window, '_close_coordinator', None)
        toolbar = window.findChild(QToolBar, 'GlobalHeader')
        mode = next(action for action in toolbar.actions() if toolbar.widgetForAction(action) is window.mode_label)
        refresh = window.resource_refresh_action
        window.resize(1440, 900)
        window.show()
        QTest.qWait(30)
        self.assertTrue(window.mode_label.isVisible())
        self.assertIn('加载', window.mode_label.text())
        loading_offset = toolbar.actionGeometry(refresh).x()

        def deliver(result):
            adapter.take_updates.return_value = ((), (), (result,))
            controller.poll()
            self.scope.app.processEvents()

        deliver(ProjectCommandResult(1, 'initialization_failed', error='模拟项目服务错误'))
        self.assertEqual(window.mode_label.text(), '项目服务加载失败')
        self.assertEqual(window.statusBar().currentMessage(), '模拟项目服务错误')
        bar = window.statusBar()
        self.assertEqual(bar.feedback.state, 'error')
        self.assertTrue(bar.feedback.status_icon.isVisible())
        bar.showMessage('同一条回执', state='running')
        bar.showMessage('同一条回执', 20, state='completed')
        self.assertEqual(bar.feedback.state, 'completed')
        QTest.qWait(80)
        self.assertEqual(bar.currentMessage(), '')
        self.assertTrue(bar.feedback.isHidden())
        self.assertEqual(window.logs.entries[-1].message, '模拟项目服务错误')
        deliver(ProjectCommandResult(2, 'ready', payload=((), '模拟最近项目读取提示')))
        self.assertEqual(window.statusBar().currentMessage(), '模拟最近项目读取提示')
        self.assertLess(toolbar.actionGeometry(refresh).x(), loading_offset)
        for width, height in ((1440, 900), (800, 520)):
            window.resize(width, height)
            self.capture(window.menuWidget(), f'ready-header-{width}')
            self.assertFalse(mode.isVisible())
            self.assertFalse(window.mode_label.isVisible())
            self.assertEqual(window.mode_label.text(), '')
            row = window.menuWidget().layout()
            self.assertEqual(row.count(), 5)
            self.assertEqual(row.itemAt(2).widget().text(), '综合测试工作台')
            self.assertIsNotNone(row.itemAt(3).spacerItem())
            self.assertIs(row.itemAt(4).widget(), toolbar)
            control = toolbar.widgetForAction(refresh)
            self.assertTrue(control.isVisible() and control.isEnabled())
            adapter.submit.return_value = 3
            QTest.mouseClick(control, Qt.LeftButton)
            adapter.submit.assert_called_with('refresh_inventory')
            self.assertIn('正在读取', window.statusBar().currentMessage())
            result = (ProjectCommandResult(3, 'refresh_inventory', payload={'errors': ()}) if width == 1440
                      else ProjectCommandResult(3, 'refresh_inventory', error='模拟串口枚举失败'))
            deliver(result)
            self.assertEqual(window.statusBar().currentMessage(), result.error or '串口/网卡候选已更新')
        window.resize(1440, 900)
        window.close()
        self.scope.app.processEvents()
        self.assertTrue(window.mode_label.isVisible())
        self.assertIn('收尾', window.mode_label.text())
        adapter.begin_close.assert_called_once()

    def test_assembled_toolbar_menus_and_overflow(self):
        from src.ui.qt.workspace_controller import WorkspaceController

        window = self.window
        adapter = Mock()
        with patch('src.ui.qt.ai_chat_controller.AiChatController.open') as open_chat:
            controller = WorkspaceController(window, Path(os.environ['TEMP']), adapter=adapter)
        window.show()
        controller.timer.stop()
        self.addCleanup(controller.app_update.worker.finish_close)
        self.addCleanup(setattr, window, '_close_coordinator', None)
        window.select_project(POWER)
        controller.ready = True
        controller._sync_actions()
        window.mode_label.setText('离线模拟工作区')
        project = self.toolbar.widgetForAction(controller.menu.menuAction())
        self.assertEqual(project.accessibleName(), '项目')
        self.assertFalse(project.icon().isNull())
        self.assertIs(project.defaultAction().menu(), window.project_management_button.menu())
        self.assertIs(window.settings_button.defaultAction().menu(), window.sidebar_settings_button.menu())
        self.assertIn(controller.open_action, project.defaultAction().menu().actions())
        self.assertIn(controller.update_action, window.settings_action.menu().actions())
        self.capture(window, 'workspace-detail')
        header = window.menuWidget()
        self.assertTrue(project.isVisible())
        self.assertTrue(window.settings_button.isVisible())
        chat = self.toolbar.widgetForAction(window.ai_chat_action)
        settings_controls = (window.settings_button, window.sidebar_settings_button)

        def settings_state():
            return [(control.geometry(), control.sizeHint(), control.focusPolicy(), control.accessibleName(),
                     control.text()) for control in settings_controls]

        def update_dot(control):
            image = control.grab().toImage()
            inset = round(6 * image.devicePixelRatio())
            return image.pixelColor(image.width() - inset, inset).name()

        original = settings_state()
        tips = [(control.toolTip(), control.accessibleDescription()) for control in settings_controls]
        ink = QColor(V13_PALETTE.brand).lighter(170).name()
        window.set_update_badge(True, 'v1.3.6')
        self.scope.app.processEvents()
        self.assertEqual(settings_state(), original)
        for control in settings_controls:
            self.assertEqual(update_dot(control), ink)
            self.assertIn('v1.3.6', control.toolTip())
            self.assertIn('v1.3.6', control.accessibleDescription())
            self.assertIsNone(control.childAt(control.width() - 6, 6))
        for control in (window.settings_button, project, window.project_management_button,
                        window.history_button, window.sidebar_settings_button):
            with self.subTest(chevron=control.text(), location=control.parentWidget().objectName()):
                self.assertTrue(control.isVisible() and control.isEnabled())
                self.assert_menu_chevron(control, (221, 236, 239))
                try:
                    control.setEnabled(False)
                    self.assert_menu_chevron(control, (145, 172, 180))
                finally:
                    control.setEnabled(True)

        self.assertIsNone(chat.menu())
        QTest.mouseClick(chat, Qt.LeftButton)
        open_chat.assert_called_once()
        drop_down = window.settings_action.menu()
        shown = Mock()
        drop_down.aboutToShow.connect(shown)
        QTimer.singleShot(100, drop_down.close)
        QTest.mouseClick(window.settings_button, Qt.LeftButton)
        shown.assert_called_once()
        self.assertIn(controller.font_menu.menuAction(), drop_down.actions())
        open_chat.assert_called_once()

        height = header.height()
        def check_single_row():
            y = self.toolbar.mapTo(header, QPoint(0, self.toolbar.height() // 2)).y()
            self.assertLessEqual(abs(y - height // 2), 1)
            self.assertEqual(header.height(), height)
            self.assertEqual(window.centralWidget().y(), height)
        check_single_row()
        window.resize(800, 520)
        QTest.qWait(100)
        more = self.toolbar.findChild(QToolButton, 'qt_toolbar_ext_button')
        self.assertIsNotNone(more)
        self.assertTrue(more.isVisible())
        self.assertTrue(project.isVisible())
        self.assertFalse(window.settings_button.isVisible())
        self.assertEqual(more.accessibleName(), '更多工具栏操作')
        self.assertEqual((window.width(), window.height()), (800, 520))
        check_single_row()
        self.capture(window, 'workspace-narrow')
        window.resize(1440, 900)
        QTest.qWait(100)
        window.set_update_badge(True, 'v1.3.7')
        for control in settings_controls:
            self.assertEqual(update_dot(control), ink)
            self.assertIn('v1.3.7', control.toolTip())
        window.set_update_badge(False)
        self.assertEqual([(control.toolTip(), control.accessibleDescription()) for control in settings_controls], tips)
        for control in settings_controls:
            self.assertNotEqual(update_dot(control), ink)
        window.resize(800, 520)
        QTest.qWait(100)
        # Deliberately overflow even the first command on every font/DPI.
        self.toolbar.setMaximumWidth(self.toolbar.actionGeometry(controller.menu.menuAction()).right())
        window.mode_label.setText('正在等待测试、串口、项目和更新操作收尾…')
        QTest.qWait(50)
        self.assertFalse(chat.isVisible())
        for keyboard in (False, True):
            observed = []
            def inspect_overflow():
                popup = self.scope.app.activePopupWidget()
                if popup is None:
                    return
                actions = popup.actions()
                observed.append(controller.menu.menuAction() in actions)
                observed.append(window.settings_button.isVisible() or window.settings_action in actions)
                observed.append(header.height() == height)
                observed.append(actions.count(window.ai_chat_action) == 1 and window.ai_chat_action.isEnabled())
                if controller.menu.menuAction() in actions:
                    if keyboard:
                        for _ in range(len(actions) + 1):
                            if popup.activeAction() is controller.menu.menuAction():
                                break
                            QTest.keyClick(popup, Qt.Key_Down)
                        QTest.keyClick(popup, Qt.Key_Right)
                    else:
                        pos = popup.actionGeometry(controller.menu.menuAction()).center()
                        QTest.mouseMove(popup, pos)
                        QTest.mouseClick(popup, Qt.LeftButton, pos=pos)
                    QTest.qWait(300)
                    observed.append(controller.menu.isVisible())
                    controller.menu.close()
                popup.close()
            if keyboard:
                self.scope.app.setActiveWindow(window)
                window.menuWidget().layout().itemAt(0).widget().setFocus()
                for _ in range(30):
                    if more.hasFocus():
                        break
                    QTest.keyClick(self.scope.app.focusWidget(), Qt.Key_Tab)
                self.assertTrue(more.hasFocus())
            QTimer.singleShot(100, inspect_overflow)
            if keyboard:
                QTest.keyClick(more, Qt.Key_Space)
            else:
                QTest.mouseClick(more, Qt.LeftButton)
            QTest.qWait(150)
            self.assertEqual(observed, [True] * 5, keyboard)
        adapter.submit.assert_not_called()

    def assert_menu_chevron(self, control, rgb):
        image = control.grab().toImage()
        scale = image.devicePixelRatio()
        ink_columns = {}
        for x in range(image.width() - round(28 * scale), image.width()):
            ink = []
            for y in range(image.height()):
                red, green, blue, _ = image.pixelColor(x, y).getRgb()
                if max(abs(red - rgb[0]), abs(green - rgb[1]), abs(blue - rgb[2])) <= 34:
                    ink.append(y)
            if ink:
                ink_columns[x] = ink
        self.assertTrue(ink_columns, 'menu chevron must be visible')
        left = right = max(ink_columns)
        while left - 1 in ink_columns:
            left -= 1
        points = [(x, y) for x in range(left, right + 1) for y in ink_columns[x]]
        top, bottom = min(y for _, y in points), max(y for _, y in points)
        width = right - left + 1
        self.assertTrue(round(6 * scale) <= width <= round(10 * scale), (left, right, scale))
        self.assertLessEqual(abs((top + bottom + 1) / 2 - image.height() / 2), 2 * scale)
        center = (left + right) / 2
        self.assertFalse(any(abs(x - center) <= scale and y <= top + scale for x, y in points),
                         'the top of the chevron should be open')
        self.assertTrue(all(abs(x - center) <= 2 * scale for x, y in points if y == bottom),
                        'only the middle of the chevron should reach the bottom')
        self.assertGreaterEqual(image.width() - right - 1, round(3 * scale))
        preceding_ink = max((x for x in ink_columns if x < left), default=image.width() - round(28 * scale) - 1)
        self.assertGreaterEqual(left - preceding_ink - 1, round(3 * scale), 'text must clear the chevron')

    def test_project_tools_title_and_menu_at_both_widths(self):
        window = self.window
        window.show()
        window.select_project(POWER)
        detail = window.detail
        for width in (920, 1760):
            window.resize(width, 760)
            self.scope.app.processEvents()
            controls = (detail.phase_tabs, detail.tools, detail.quick_environment, detail.quick_config, detail.results)
            self.assertEqual([detail.phase_tabs.tabText(i) for i in range(detail.phase_tabs.count())],
                             ['测试准备', '运行监控', '测试结果'])
            for index, widget in enumerate(controls):
                self.assertTrue(widget.isVisible())
                self.assertTrue(detail.rect().contains(widget.geometry()))
                for previous in controls[:index]:
                    self.assertFalse(widget.geometry().intersects(previous.geometry()))
            self.capture(detail, 'project-tools-' + str(width))
            self.assertEqual([a.text().rstrip('…') for a in detail.tools.menu().actions()],
                             [a.text() for a in window.device_tool_actions])
            self.assertTrue(all(not a.icon().isNull() for a in window.device_tool_actions))

    def test_global_subtabs_share_hover_and_selection(self):
        from src.ui.qt.configuration_dialog import ConfigurationDialog
        from src.ui.qt.dut_configuration_dialog import DutConfigurationDialog
        from src.ui.qt.visual_preview_data import module_preview_snapshots

        _, _, dut_snapshot, draft, _ = module_preview_snapshots()
        configuration = ConfigurationDialog(draft, self.window)
        dut = DutConfigurationDialog(dut_snapshot, self.window)
        dut._allow_close = True
        self.addCleanup(configuration.close)
        self.addCleanup(dut.close)
        self.window.show()
        for dialog, tabs in ((configuration, configuration.tabs.tabBar()), (dut, dut.tabs)):
            with self.subTest(dialog=type(dialog).__name__):
                dialog.show()
                self.scope.app.processEvents()
                self.assertEqual(tabs.count(), 7)
                tabs.setCurrentIndex(0)
                tabs.setTabEnabled(2, False)
                outside = QPoint(-5, -5)
                previous = outside

                def hover(index):
                    nonlocal previous
                    point = tabs.tabRect(index).center() if index is not None else outside
                    self.scope.app.sendEvent(tabs, QHoverEvent(QEvent.HoverMove, point,
                                                             tabs.mapToGlobal(point), previous))
                    previous = point
                    return tabs.grab().toImage()

                def column(image, index):
                    rect = tabs.tabRect(index)
                    scale = image.devicePixelRatio()
                    x = round((rect.left() + 5) * scale)
                    return [image.pixelColor(x, y).name() for y in range(image.height())]

                def fill(image, index):
                    return column(image, index)[round(tabs.tabRect(index).center().y() * image.devicePixelRatio())]

                idle = hover(None)
                self.assertEqual(fill(idle, 0), V13_PALETTE.selected_background.lower())
                self.assertIn(V13_PALETTE.brand.lower(), column(idle, 0))
                self.assertNotEqual(fill(idle, 1), V13_PALETTE.hover_background.lower())
                hovered = hover(1)
                self.assertEqual(fill(hovered, 1), V13_PALETTE.hover_background.lower())
                self.assertEqual(column(hovered, 0), column(idle, 0))
                bottom = max(1, round(2 * idle.devicePixelRatio()))
                self.assertEqual(column(hovered, 1)[-bottom:], column(idle, 1)[-bottom:])
                self.assertEqual(tabs.currentIndex(), 0)

                disabled = hover(2)
                self.assertEqual(column(disabled, 2), column(idle, 2))
                self.assertEqual(column(disabled, 1), column(idle, 1))
                self.assertEqual(column(hover(0), 0), column(idle, 0))
                self.assertEqual(column(hover(None), 1), column(idle, 1))
                QTest.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=tabs.tabRect(2).center())
                self.assertEqual(tabs.currentIndex(), 0)
                QTest.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=tabs.tabRect(1).center())
                self.assertEqual(tabs.currentIndex(), 1)
                self.assertEqual(fill(hover(None), 1), V13_PALETTE.selected_background.lower())
                slide = tabs._slide
                self.assertEqual(slide.animation.duration(), 150)
                self.assertTrue(slide.isVisible())
                self.assertEqual(slide.animation.startValue().left(), tabs.tabRect(0).left())
                self.assertEqual(slide.animation.endValue().left(), tabs.tabRect(1).left())
                QTest.qWait(230)
                self.assertTrue(slide.isHidden())
                selected = hover(None)
                self.assertEqual(fill(selected, 1), V13_PALETTE.selected_background.lower())
                self.assertIn(V13_PALETTE.brand.lower(), column(selected, 1))
                self.assertNotEqual(fill(selected, 0), V13_PALETTE.selected_background.lower())
                dialog.hide()

    def test_short_button_status_and_progress_transitions(self):
        from PySide6.QtWidgets import QStyleOptionProgressBar, QVBoxLayout
        from src.ui.qt.progress_widgets import CircularProgress, SyncedProgressBar
        from src.ui.qt.theme import button, flash_status

        panel = QWidget()
        self.addCleanup(panel.close)
        layout = QVBoxLayout(panel)
        control = button('确认', kind='primary')
        layout.addWidget(control)
        ring = CircularProgress()
        bar = SyncedProgressBar(ring)
        bar.setTextVisible(False)
        layout.addWidget(ring)
        layout.addWidget(bar)
        panel.show()
        self.scope.app.processEvents()

        def fill():
            image = control.grab().toImage()
            return image.pixelColor(round(9 * image.devicePixelRatio()), image.height() // 2).name()

        control.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        point = control.rect().center()
        self.scope.app.sendEvent(control, QEnterEvent(point, point, control.mapToGlobal(point)))
        self.assertEqual(control._hover.duration(), 100)
        self.assertEqual(fill(), V13_PALETTE.brand.lower())
        control._hover.setCurrentTime(22)
        self.assertNotIn(fill(), (V13_PALETTE.brand.lower(), V13_PALETTE.hover.lower()))
        control.setDown(True)
        self.assertEqual(fill(), V13_PALETTE.selected.lower())
        control.setDown(False)
        QTest.qWait(140)
        control.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        self.scope.app.sendEvent(control, QHoverEvent(QEvent.HoverMove, point, control.mapToGlobal(point), QPoint(-1, -1)))
        self.assertEqual(fill(), V13_PALETTE.hover.lower())
        flash_status(control, 'error')
        self.assertTrue(control._status_flash.isVisible())
        self.assertTrue(control._status_flash.testAttribute(Qt.WA_TransparentForMouseEvents))
        self.assertNotEqual(fill(), V13_PALETTE.hover.lower())
        flash_status(control, None)
        self.assertTrue(control._status_flash.isHidden())
        flash_status(control, 'recovered')
        ring.set_progress(20)
        bar.setValue(20)
        ring.set_progress(80)
        bar.setValue(80)
        ring._animation.setCurrentTime(60)
        option = QStyleOptionProgressBar()
        bar.initStyleOption(option)
        self.assertEqual(bar.value(), 80)
        self.assertLess(20, ring.paintedProgress)
        self.assertLess(ring.paintedProgress, 80)
        self.assertAlmostEqual(option.progress / option.maximum, ring.paintedProgress / 100, places=3)
        # A style option alone would not catch a native paint path bypassing the ring.
        image = bar.grab().toImage()
        x = round((ring.paintedProgress + bar.value()) * image.width() / 200)
        self.assertNotEqual(image.pixelColor(x, image.height() // 2).name(), V13_PALETTE.brand.lower())
        panel.hide()
        panel.show()
        self.assertTrue(control._status_flash.isHidden())
        self.assertFalse(ring.is_animating)
        self.assertEqual(ring.paintedProgress, 80)
        image = bar.grab().toImage()
        self.assertEqual(image.pixelColor(x, image.height() // 2).name(), V13_PALETTE.brand.lower())

    def test_stage_icon_family_is_distinct_and_readable(self):
        from src.ui.qt.showcase_components import semantic_icon

        rendered = []
        for name in ('dashboard', 'toolbox', 'project-tools', 'topology', 'sliders', 'inspect-check', 'workflow',
                     'report', 'diagnostic', 'compact', 'grid', 'history', 'cases', 'archive'):
            image = semantic_icon(name).pixmap(QSize(16, 16), self.window.devicePixelRatioF()).toImage()
            self.assertTrue(any(image.pixelColor(x, y).alpha() > 190
                                for x in range(image.width()) for y in range(image.height())), name)
            self.assertNotIn(image, rendered, name)
            rendered.append(image)

    def test_global_subtabs_keep_narrow_scroll_navigation(self):
        widget = QTabWidget()
        self.addCleanup(widget.close)
        widget.setUsesScrollButtons(True)
        for title in ('Telnet', '测试项', 'WiFi', '项目信息', '开关机运行参数', '消息推送'):
            widget.addTab(QWidget(), title)
        widget.resize(230, 180)
        widget.show()
        self.scope.app.processEvents()
        tabs = widget.tabBar()
        buttons = [control for control in tabs.findChildren(QToolButton) if control.isVisible()]
        self.assertEqual(len(buttons), 2)
        right = next(control for control in buttons if control.arrowType() == Qt.ArrowType.RightArrow)
        before = tabs.tabRect(5).x()
        for _ in range(tabs.count()):
            if not right.isEnabled():
                break
            QTest.mouseClick(right, Qt.MouseButton.LeftButton)
        self.assertLess(tabs.tabRect(5).x(), before)
        point = tabs.tabRect(5).center()
        self.assertTrue(tabs.rect().contains(point))
        QTest.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(widget.currentIndex(), 5)

    def test_keyboard_focus_keeps_control_and_item_borders_unchanged(self):
        from PySide6.QtWidgets import (QCheckBox, QComboBox, QLineEdit, QListWidget, QPlainTextEdit,
                                       QPushButton, QRadioButton, QSpinBox,
                                       QTableWidget, QTableWidgetItem, QTreeWidget, QTreeWidgetItem,
                                       QVBoxLayout)
        from src.ui.qt.component_showcase import ProgressSlider

        panel = QWidget()
        self.addCleanup(panel.close)
        layout = QVBoxLayout(panel)
        button = QPushButton('Action')
        check = QCheckBox('Check')
        radio = QRadioButton('Radio')
        listing = QListWidget()
        tree = QTreeWidget()
        table = QTableWidget(2, 1)
        for text in ('First', 'Second'):
            listing.addItem(text)
            QTreeWidgetItem(tree, [text])
        for row in range(2):
            table.setItem(row, 0, QTableWidgetItem(str(row)))
        field = QLineEdit()
        combo = QComboBox()
        combo.addItems(('First', 'Second'))
        spin = QSpinBox()
        editor = QPlainTextEdit()
        editor.setFixedHeight(45)
        slider = ProgressSlider(Qt.Orientation.Horizontal)
        controls = (button, check, radio, listing, tree, table, field, combo, spin, editor, slider)
        for widget in controls:
            layout.addWidget(widget)
        panel.show()
        self.scope.app.setActiveWindow(panel)
        self.scope.app.processEvents()

        def appearance(widget, surface):
            image = surface.grab().toImage()
            if widget in (field, spin, editor):
                # Text editors have a real caret and can select text on Tab.
                w, h = image.width(), image.height()
                edge = round(3 * image.devicePixelRatio())
                return (image.copy(0, 0, w, edge), image.copy(0, h - edge, w, edge),
                        image.copy(0, 0, edge, h), image.copy(w - edge, 0, edge, h))
            return image

        for widget in controls:
            with self.subTest(widget=type(widget).__name__):
                view = widget in (listing, tree, table)
                surface = widget.viewport() if view else widget
                if view:
                    widget.setCurrentIndex(widget.model().index(0, 0))
                widget.setFocus(Qt.FocusReason.TabFocusReason)
                self.assertTrue(widget.hasFocus())
                if view:
                    QTest.keyClick(widget, Qt.Key_Down)
                    self.assertEqual(widget.currentIndex().row(), 1)
                    self.assertTrue(widget.selectionModel().isSelected(widget.currentIndex()))
                    if widget in (listing, tree):
                        # Windows changes the native selection fill on blur. Check the selected
                        # row's edge, then compare the entire current row without that fill.
                        row = surface.grab(widget.visualRect(widget.currentIndex())).toImage()
                        x = row.width() - round(8 * row.devicePixelRatio())
                        self.assertEqual(len({row.pixel(x, y) for y in range(1, row.height() - 1)}), 1)
                        widget.clearSelection()
                    if widget is table:
                        cell = table.visualRect(table.currentIndex())
                        image = surface.grab(cell).toImage()
                        self.assertEqual(image.pixelColor(image.width() // 2, image.height() // 2).name(),
                                         V13_PALETTE.selected_background.lower())
                elif widget in (check, radio):
                    QTest.keyClick(widget, Qt.Key_Space)
                    self.assertTrue(widget.isChecked())
                elif widget is field:
                    QTest.keyClicks(widget, 'abc')
                    self.assertEqual(field.text(), 'abc')
                elif widget is editor:
                    QTest.keyClicks(editor, 'abc')
                    self.assertEqual(editor.toPlainText(), 'abc')
                elif widget is slider:
                    QTest.keyClick(slider, Qt.Key_Right)
                    self.assertEqual(slider.value(), 1)
                elif widget in (spin, combo):
                    QTest.keyClick(widget, Qt.Key_Up if widget is spin else Qt.Key_Down)
                    self.assertEqual(spin.value() if widget is spin else combo.currentIndex(), 1)
                before = appearance(widget, surface)
                widget.clearFocus()
                self.assertFalse(widget.hasFocus())
                self.assertEqual(before, appearance(widget, surface))
