"""Explicit Qt native suite. Run only through the private-desktop child wrapper.

Not auto-discovered by the Tk-only build environment. Every case is mandatory
when selected; missing PySide6, a native plugin or isolation is a failure.
"""
import json
import os
from pathlib import Path
import sys
import threading
import tempfile
import time
import unittest
from unittest.mock import patch
from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtTest import QTest

from qt_test_guard import install_qt_test_scope
from src.models.qt_window_placement import DUT_STATUS_FEATURES
from src.models.workbench_presentation import LogView
from src.ui.qt.demo_data import logs, projects
from src.ui.qt.main_window import MainWindow
from src.ui.qt.theme import GAP, apply_theme
from src.ui.qt.workspace_controller import WorkspaceController
from scripts.gui_test_process import run_gui_child


def assert_full_editor_text(test, editor):
    """Both ends should fit simultaneously, without horizontal cursor scrolling."""
    test.assertTrue(editor.isVisible())
    editor.setCursorPosition(0)
    start = editor.cursorRect().center().x()
    editor.setCursorPosition(len(editor.text()))
    end = editor.cursorRect().center().x()
    test.assertGreaterEqual(end - start + 1, editor.fontMetrics().horizontalAdvance(editor.displayText()))


def password_eye(field):
    from PySide6.QtWidgets import QToolButton
    action, = (action for action in field.actions() if action.objectName() == 'PasswordVisibility')
    button, = (button for button in field.findChildren(QToolButton)
               if button.defaultAction() == action)
    return button


class QtNativeGuardTests(unittest.TestCase):
    def test_existing_workspace_receives_open_request_without_second_gui(self):
        from src.ui.qt.application import run_workspace, runtime_root
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'LOCALAPPDATA': directory}):
            for frozen, name in ((True, 'workspace'), (False, 'workspace-source')):
                with self.subTest(frozen=frozen), patch.object(sys, 'frozen', frozen, create=True), \
                        patch('src.core.workspace_instance.WorkspaceInstance') as lease:
                    lease.return_value.start.return_value = False
                    self.assertEqual(run_workspace('project.linecheck.json'), 0)
                    lease.assert_called_once_with(Path(directory) / 'LineCheckAssistant' / name, machine_wide=frozen)
                    lease.return_value.start.assert_called_once_with('project.linecheck.json')
                    lease.return_value.close.assert_called_once()
        portable = Path(__file__).resolve().parent / '测试便携目录'
        with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', str(portable / 'DUTPilot.exe')), \
             patch.object(sys, '_MEIPASS', str(portable / 'bundled'), create=True):
            self.assertEqual(runtime_root(), portable)

    def test_native_adapter_rejects_missing_scope_wrong_thread_and_dialog(self):
        for mode, reason in (('missing', 'missing QtTestScope'), ('thread', 'GUI main thread'),
                             ('dialog', 'Unadapted native Qt dialog'), ('tkinter', 'imported tkinter'),
                             ('_tkinter', 'imported _tkinter')):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(AssertionError, reason):
                    run_gui_child([sys.executable, 'tests/fixtures/qt_guard_probe.py', mode],
                        native_render=True, framework='qt', timeout=20,
                        capture_output=True, text=True, encoding='utf-8')

    def test_native_adapter_maps_real_windows_widget(self):
        result = run_gui_child([sys.executable, 'tests/fixtures/qt_guard_probe.py', 'managed'],
            native_render=True, framework='qt', timeout=20, capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.offscreen_report['qt']['platform'], 'windows')
        self.assertEqual(result.offscreen_report['qt']['managed_windows'], 1)

    def test_qt_repairs_restart_only_after_worker_and_single_instance_are_closed(self):
        from src.ui.qt.application import run_workspace, runtime_root

        order = []
        arguments = ['run_dutpilot_qt.py', '--project-peers', 'peers.json']
        with patch.object(sys, 'argv', arguments), \
                patch('src.core.workspace_instance.WorkspaceInstance') as instance, \
                patch('src.ui.qt.application._create_application') as create_app, \
                patch('src.ui.qt.application.MainWindow'), \
                patch('src.ui.qt.workspace_controller.WorkspaceController') as workspace, \
                patch('src.core.source_restart.launch_restart_helper') as restart:
            create_app.return_value.exec.side_effect = lambda: order.append('gui') or 0
            workspace.return_value.feishu_repair.restart_requested = True
            workspace.return_value.app_update.restart_version = None
            workspace.return_value.adapter.wait_closed.side_effect = lambda _: order.append('worker') or True
            workspace.return_value.dispose_closed_window.side_effect = lambda: order.append('dispose') or True
            instance.return_value.close.side_effect = lambda: order.append('instance')
            restart.side_effect = lambda *args, **kwargs: order.append('restart')
            self.assertEqual(run_workspace(), 0)
        self.assertEqual(order, ['gui', 'worker', 'dispose', 'instance', 'restart'])
        restart.assert_called_once_with(runtime_root(), tuple(arguments[1:]), cwd=os.getcwd())

    def test_forwarded_project_activates_existing_workspace(self):
        import queue
        from src.ui.qt.application import run_workspace

        with patch('src.core.workspace_instance.WorkspaceInstance') as instance, \
                patch('src.ui.qt.application._create_application') as create_app, \
                patch('src.ui.qt.application.MainWindow') as window, \
                patch('src.ui.qt.workspace_controller.WorkspaceController') as workspace:
            instance.return_value.requests = queue.Queue()
            instance.return_value.requests.put(dict(action='open', project='project.linecheck.json'))
            controller = workspace.return_value
            controller.ready = True
            controller.closing = False
            controller.adapter.wait_closed.return_value = True
            controller.feishu_repair.restart_requested = False
            controller.app_update.restart_version = None
            window.return_value.isMinimized.return_value = True

            def receive_request():
                window.return_value.showMaximized.assert_called_once_with()
                window.return_value.show.assert_not_called()
                controller.timer.timeout.connect.call_args.args[0]()
                return 0

            create_app.return_value.exec.side_effect = receive_request
            self.assertEqual(run_workspace(), 0)
            controller.open_project.assert_called_once_with('project.linecheck.json')
            window.return_value.showNormal.assert_called_once()
            window.return_value.raise_.assert_called_once()
            window.return_value.activateWindow.assert_called_once()
            controller.adapter.record_workspace_activation.assert_called_once_with(True)
            instance.return_value.close.assert_called_once()


class ComponentShowcaseTests(unittest.TestCase):
    def test_global_scrollbar_menus_use_chinese_and_scroll(self):
        from PySide6.QtGui import QContextMenuEvent
        from PySide6.QtWidgets import QComboBox, QMenu, QPlainTextEdit, QTableWidget
        from src.ui.qt.application import install_scrollbar_translation, runtime_root

        scope = install_qt_test_scope(self)
        app = scope.app
        translator = install_scrollbar_translation(app, runtime_root())
        self.addCleanup(app.removeTranslator, translator)
        apply_theme(app)
        vertical = ['滚动到此处', '滚动到顶部', '滚动到底部', '向上翻页', '向下翻页', '向上滚动一行', '向下滚动一行']
        horizontal = ['滚动到此处', '滚动到最左端', '滚动到最右端', '向左翻页', '向右翻页', '向左滚动', '向右滚动']

        def use_menu(bar, selection=None):
            self.assertTrue(bar.isVisible())
            titles = []
            def select():
                menu = app.activePopupWidget()
                if isinstance(menu, QMenu):
                    actions = [action for action in menu.actions() if not action.isSeparator()]
                    titles.extend(action.text() for action in actions)
                    if selection in titles:
                        rect = menu.actionGeometry(actions[titles.index(selection)])
                        QTest.mouseClick(menu, Qt.LeftButton, pos=rect.center())
                    else:
                        QTest.keyClick(menu, Qt.Key_Escape)

            # Qt can enter a nested event loop for a native scrollbar menu.
            center = bar.rect().center()
            event = QContextMenuEvent(QContextMenuEvent.Mouse, center, bar.mapToGlobal(center))
            QTimer.singleShot(0, select)
            app.sendEvent(bar, event)
            app.processEvents()
            return titles

        table = QTableWidget(100, 80)
        table.resize(360, 220)
        table.show()
        app.processEvents()
        for bar, labels in ((table.verticalScrollBar(), vertical), (table.horizontalScrollBar(), horizontal)):
            middle = (bar.minimum() + bar.maximum()) // 2
            for choice, expected in zip([None, *labels[1:]], [
                middle, bar.minimum(), bar.maximum(), middle - bar.pageStep(), middle + bar.pageStep(),
                middle - bar.singleStep(), middle + bar.singleStep(),
            ]):
                with self.subTest(choice=choice, orientation=bar.orientation()):
                    bar.setValue(middle)
                    self.assertEqual(use_menu(bar, choice), labels)
                    self.assertEqual(bar.value(), expected)
            bar.setValue(bar.minimum())
            self.assertEqual(use_menu(bar, labels[0]), labels)
            self.assertLess(abs(bar.value() - middle), (bar.maximum() - bar.minimum()) // 4)

        log = QPlainTextEdit('\n'.join(str(i) for i in range(200)))
        log.show()
        app.processEvents()
        self.assertEqual(use_menu(log.verticalScrollBar()), vertical)
        combo = QComboBox()
        combo.setMaxVisibleItems(8)
        combo.addItems([str(i) for i in range(200)])
        combo.show()
        app.processEvents()
        combo.showPopup()
        self.assertTrue(QTest.qWaitForWindowExposed(combo.view().window(), 2000))
        self.assertGreater(combo.view().verticalScrollBar().maximum(), 0, combo.view().size())
        self.assertEqual(use_menu(combo.view().verticalScrollBar()), vertical)
        combo.hidePopup()

    def test_progress_animation_reuses_transitions_and_stops_when_hidden(self):
        from PySide6.QtCore import QAbstractAnimation, QPropertyAnimation
        from src.ui.qt.component_showcase import ComponentShowcase

        scope = install_qt_test_scope(self)
        page = ComponentShowcase()
        page.show()
        scope.app.processEvents()
        for widget in (page.progress_bar, page.circular_progress):
            widget.set_progress(0, animate=False)
            animation, = widget.findChildren(QPropertyAnimation)
            starts = []
            animation.stateChanged.connect(
                lambda new, old, events=starts: events.append(new) if new == QAbstractAnimation.State.Running else None)
            widget.set_progress(80)
            animation.setCurrentTime(animation.duration() // 2)
            intermediate = widget.paintedProgress
            self.assertGreater(intermediate, 0.)
            self.assertLess(intermediate, 80.)
            for _ in range(200):
                widget.set_progress(80)
            self.assertEqual(len(starts), 1)
            widget.set_progress(25, 'warning')
            self.assertAlmostEqual(widget.paintedProgress, intermediate)
            self.assertEqual(len(starts), 2)
            widget.hide()
            self.assertFalse(widget.is_animating)
            self.assertEqual(widget.paintedProgress, 25.)
            widget.set_progress(19)
            self.assertFalse(widget.is_animating)
            self.assertEqual(widget.paintedProgress, 19.)
            widget.show()
            widget.set_progress(95)
            widget.set_progress(None, 'unavailable')
            self.assertFalse(widget.is_animating)
            self.assertEqual(widget.paintedProgress, 0.)
            self.assertEqual(widget.display_text, '未接入')
        page.close()

    def test_component_showcase_progress_states_controls_and_native_layout(self):
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QIcon
        from src.ui.qt.component_showcase import ComponentShowcase
        from src.ui.qt.theme import V13_PALETTE

        scope = install_qt_test_scope(self)
        app = scope.app
        apply_theme(app)
        page = ComponentShowcase()
        page.resize(1100, 800)
        page.show()
        QTest.qWait(50)
        self.assertTrue(page.project_cards.model().rowCount())
        self.assertGreaterEqual(len(page.badges), 8)
        self.assertTrue(page.refresh_action.accessibleName())
        icon = page.refresh_action.icon()
        for mode, state, expected in (
            (QIcon.Mode.Normal, QIcon.State.Off, V13_PALETTE.brand),
            (QIcon.Mode.Active, QIcon.State.Off, V13_PALETTE.hover),
            (QIcon.Mode.Selected, QIcon.State.Off, V13_PALETTE.selected),
            (QIcon.Mode.Normal, QIcon.State.On, V13_PALETTE.selected),
            (QIcon.Mode.Disabled, QIcon.State.On, V13_PALETTE.disabled),
            (QIcon.Mode.Disabled, QIcon.State.Off, V13_PALETTE.disabled),
        ):
            sample = icon.pixmap(QSize(32, 32), mode, state).toImage()
            colors = (sample.pixelColor(x, y) for y in range(sample.height()) for x in range(sample.width()))
            self.assertIn(expected.lower(), {color.name() for color in colors if color.alpha() == 255}, (mode, state))
        for state, value, expected in (('normal', 0, '0%'), ('warning', 47, '47%'),
                                       ('error', 100, '100%'), ('unknown', None, '未知'),
                                       ('unavailable', None, '未接入')):
            page.progress_state.setCurrentIndex(page.progress_state.findData(state))
            if value is not None:
                page.progress_slider.setValue(value)
            self.assertEqual(page.primary_action.isEnabled(), value is not None)
            for widget in (page.progress_bar, page.circular_progress):
                self.assertEqual(widget.value, value)
                self.assertEqual(widget.state, state)
                self.assertEqual(widget.display_text, expected)
                if value is None:
                    self.assertFalse(widget.is_animating)
        page.progress_state.setCurrentIndex(page.progress_state.findData('normal'))
        page.progress_slider.setValue(63)
        page.progress_slider.setFocus()
        QTest.keyClick(page.progress_slider, Qt.Key_Right)
        QTest.qWait(400)
        for widget in (page.progress_bar, page.circular_progress):
            self.assertEqual(widget.display_text, '64%')
            self.assertEqual(widget.paintedProgress, 64.)
            self.assertFalse(widget.is_animating)
        page.primary_action.click()
        self.assertTrue(page.confirm_dialog.isVisible())
        page.confirm_dialog.reject()
        rejected = page.action_feedback.text()
        page.primary_action.click()
        page.confirm_dialog.accept()
        self.assertNotEqual(rejected, page.action_feedback.text())
        page.view_state.setCurrentIndex(page.view_state.findData('empty'))
        empty = page.state_stack.currentWidget()
        page.view_state.setCurrentIndex(page.view_state.findData('loading'))
        self.assertIsNot(empty, page.state_stack.currentWidget())
        page.channel_matrix.tiles[-1].click()
        self.assertIn('DUT07', page.channel_feedback.text())
        page.log_panel.search.setText('校验超时')
        displayed = page.log_panel.text.toPlainText().splitlines()
        self.assertEqual(len(displayed), 1)
        self.assertIn('校验超时', displayed[0])
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for width, height in ((1100, 800), (740, 580)):
            page.resize(width, height)
            page.scroll_area.verticalScrollBar().setValue(0)
            app.processEvents()
            self.assertEqual(page.width(), width)
            self.assertEqual(page.scroll_area.horizontalScrollBar().maximum(), 0)
            self.assertTrue(page.scroll_area.verticalScrollBar().maximum())
            if output:
                self.assertTrue(page.grab().save(str(Path(output) / f'component-showcase-{width}.png')))
        page.close()


class QtWorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.scope = install_qt_test_scope(self)
        self.app = self.scope.app
        apply_theme(self.app)
        self.window = MainWindow(projects(), logs())
        self.window.resize(1480, 900)
        self.window.show()
        QTest.qWait(30)

    def test_tree_highlight_is_continuous_across_child_indentation(self):
        from PySide6.QtCore import QEvent, QObject, QPointF
        from PySide6.QtGui import QHoverEvent, QRegion
        from src.ui.qt.aging_inspection_preview import AgingInspectionPreview
        from src.ui.qt.theme import V13_PALETTE

        def check_row(tree, index, fill):
            self.app.processEvents()
            rect = tree.visualRect(index)
            image = tree.viewport().grab().toImage()
            scale = image.devicePixelRatio()
            seam = rect.left()
            self.assertGreater(seam, 6)

            def color(x, y):
                return image.pixelColor(int((x + .5) * scale), int((y + .5) * scale)).name()

            # Across the indentation and above the text/icon, with no interior corners or focus edge.
            y = rect.top() + 2
            self.assertEqual({color(x, y) for x in range(6, seam + 2)}, {fill})
            self.assertEqual(color(seam, rect.center().y()), fill)
            self.assertEqual(color(rect.right() - 8, rect.center().y()), fill)
            if tree is self.window.navigation:
                self.assertEqual(color(0, rect.top()), V13_PALETTE.navigation.lower())
                self.assertEqual(color(rect.right(), rect.top()), V13_PALETTE.navigation.lower())
            x = seam // 2
            edge = color(x, rect.top())
            self.assertEqual(edge, color(seam + 8, rect.top()))
            self.assertEqual(edge, fill)

        tree = self.window.navigation
        group = tree.model().index(0, 0)
        first = tree.model().index(0, 0, group)
        second = tree.model().index(1, 0, group)
        self.window.activateWindow()
        tree.setFocus()
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualRect(first).center())
        with self.subTest(view='project', state='clicked'):
            self.assertTrue(tree.hasFocus())
            check_row(tree, first, '#156761')
        QTest.keyClick(tree, Qt.Key.Key_Down)
        self.assertEqual(tree.currentIndex(), second)
        QTest.keyClick(tree, Qt.Key.Key_Return)
        self.assertEqual(self.window.selected_project, second.data(Qt.ItemDataRole.UserRole))
        self.window.sidebar_search.setFocus()
        with self.subTest(view='project', state='unfocused'):
            check_row(tree, second, '#156761')

        class RepaintObserver(QObject):
            def eventFilter(self, widget, event):
                if event.type() == QEvent.Type.Paint:
                    self.region |= event.region()
                return False

        observer = RepaintObserver()
        observer.region = QRegion()
        tree.viewport().installEventFilter(observer)
        point = QPointF(tree.visualRect(first).center())
        self.app.sendEvent(tree.viewport(), QHoverEvent(QEvent.Type.HoverMove, point,
            QPointF(tree.viewport().mapToGlobal(point.toPoint())), QPointF(tree.visualRect(second).center())))
        self.app.processEvents()
        tree.viewport().removeEventFilter(observer)
        self.assertTrue(observer.region.contains(QPoint(6, int(point.y()))), observer.region.boundingRect())
        with self.subTest(view='project', state='hover'):
            check_row(tree, first, '#144e58')
        arrow = QPoint(tree.indentation() // 2, tree.visualRect(group).center().y())
        for expanded in (False, True):
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=arrow)
            self.assertEqual(tree.isExpanded(group), expanded)

        preview = AgingInspectionPreview('项目', self.window)
        self.addCleanup(preview.close)
        preview.show()
        preview.activateWindow()
        preview.tree.setFocus()
        QTest.keyClick(preview.tree, Qt.Key.Key_Down)
        self.assertTrue(preview.title.text().endswith(preview.tree.currentItem().text(0)))
        with self.subTest(view='aging', state='focused'):
            check_row(preview.tree, preview.tree.currentIndex(), V13_PALETTE.selected_background.lower())

    def test_project_monitor_badge_uses_the_indentation_in_both_groups(self):
        from dataclasses import replace
        from PySide6.QtCore import QEvent, QPointF, QRect
        from PySide6.QtGui import QHoverEvent
        from src.ui.qt.ai_chat_dialog import AiChatDialog

        window = self.window
        tree = window.navigation
        running = replace(window.projects[0], name='开关机_NP7287XGS')
        idle = replace(window.projects[-1], name='全业务老化_NP7287XGS')
        window.set_projects((running, idle))
        window.select_project(running.project_id)
        self.app.processEvents()
        active_item = window.navigation_model.item(0).child(0)
        other_item = window.navigation_model.item(1).child(0)

        def badge_visible(item, color='#a8e9e1'):
            self.app.processEvents()
            row = tree.visualRect(item.index())
            self.assertTrue(row.isValid())
            gutter = tree.viewport().grab(QRect(0, row.y(), row.left(), row.height())).toImage()
            return any(gutter.pixelColor(x, y).name() == color
                       for x in range(gutter.width()) for y in range(gutter.height()))

        def capture(name):
            directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if directory:
                last = tree.visualRect(other_item.index()).bottomLeft()
                bottom = tree.viewport().mapTo(window.sidebar, last).y() + 6
                sidebar = window.sidebar.grab(QRect(0, 0, window.sidebar.width(), bottom))
                self.assertTrue(sidebar.save(str(Path(directory) / f'project-monitor-{name}.png')))

        self.assertFalse(badge_visible(active_item))
        self.assertFalse(badge_visible(other_item))
        capture('off')
        running = replace(running, ai_monitor_enabled=True)
        icon = active_item.icon().cacheKey()
        window.set_projects((running, idle))
        self.assertTrue(badge_visible(active_item))
        self.assertFalse(badge_visible(other_item))
        self.assertEqual(active_item.icon().cacheKey(), icon)
        self.assertIn('AI 自动诊断与监控已启用', active_item.toolTip())
        self.assertEqual(active_item.accessibleDescription(), active_item.toolTip())
        capture('on')
        from src.ui.qt.theme import V13_PALETTE
        warning = V13_PALETTE.warning.background.lower()
        for reason in ('fixture 尚未通过工具能力验证', '请在 AI 模型连接保存并选择模型'):
            window.set_projects((replace(running, ai_monitor_pause_reason=reason), idle))
            self.assertTrue(badge_visible(active_item, warning))
            self.assertFalse(badge_visible(active_item))
            self.assertFalse(badge_visible(other_item, warning))
            self.assertIn('AI 监控已启用，新异常暂停自动诊断：' + reason, active_item.toolTip())
            self.assertEqual(active_item.accessibleDescription(), active_item.toolTip())
            self.assertEqual(active_item.icon().cacheKey(), icon)
        window.set_projects((running, idle))
        self.assertTrue(badge_visible(active_item))
        self.assertFalse(badge_visible(active_item, warning))
        self.assertNotIn('暂停', active_item.toolTip())
        dialog = AiChatDialog(running, window)
        dialog.show()
        dialog.close()
        window.select_project(idle.project_id)
        self.assertTrue(badge_visible(active_item))
        point = QPointF(tree.visualRect(active_item.index()).center())
        self.app.sendEvent(tree.viewport(), QHoverEvent(QEvent.Type.HoverMove, point,
            QPointF(tree.viewport().mapToGlobal(point.toPoint())), QPointF(tree.visualRect(other_item.index()).center())))
        self.assertTrue(badge_visible(active_item))
        QTest.mouseClick(tree.viewport(), Qt.LeftButton,
                         pos=QPoint(tree.indentation(), tree.visualRect(active_item.index()).center().y()))
        self.assertEqual(window.selected_project, running.project_id)

        window.sidebar_search.setText('开关机')
        window.set_projects((replace(running, active_task_count=0, state='stopped'), idle))
        moved = window.navigation_model.item(1).child(0)
        self.assertEqual(tree.currentIndex(), moved.index())
        self.assertTrue(tree.isRowHidden(1, moved.parent().index()))
        self.assertTrue(badge_visible(moved))
        window.set_projects((replace(running, active_task_count=0, state='stopped', ai_monitor_enabled=False), idle))
        self.assertFalse(badge_visible(moved))
        self.assertNotIn('AI', moved.toolTip())

    def test_qt_busy_button_appearance_preserves_enabled_styles_and_immediate_lock(self):
        from PySide6.QtWidgets import QDialog, QHBoxLayout
        from src.ui.qt.theme import BusyButtonAppearance, button

        dialog = QDialog(self.window)
        self.addCleanup(dialog.close)
        layout = QHBoxLayout(dialog)
        controls = tuple(button('测试按钮', kind=kind) for kind in ('', 'primary', 'danger'))
        unavailable = button('不可用按钮')
        for control in (*controls, unavailable):
            layout.addWidget(control)
        unavailable.setEnabled(False)
        dialog.show()
        QTest.qWait(20)

        def color(control):
            image = control.grab().toImage()
            return image.pixelColor(image.width() // 8, image.height() // 2).name()

        before = tuple(color(control) for control in controls)
        disabled_color = color(unavailable)
        appearance = BusyButtonAppearance(dialog)
        clicks = []
        for control in controls:
            control.clicked.connect(lambda: clicks.append(True))
        appearance.update(True, *controls, unavailable)
        for control in controls:
            control.setEnabled(False)
            control.click()
        self.assertEqual(tuple(color(control) for control in controls), before)
        self.assertEqual(color(unavailable), disabled_color)
        self.assertFalse(clicks)
        QTest.qWait(150)
        appearance.update(True, *controls, unavailable)
        QTest.qWait(130)
        self.assertEqual(tuple(color(control) for control in controls), (disabled_color,) * 3)
        self.assertTrue(all(not control.isEnabled() for control in controls))
        appearance.update(False)
        for control in controls:
            control.setEnabled(True)
        self.assertEqual(tuple(color(control) for control in controls), before)
        appearance.update(True, *controls, unavailable, transient=False)
        for control in controls:
            control.setEnabled(False)
        self.assertEqual(tuple(color(control) for control in controls), (disabled_color,) * 3)

    def test_password_eye_is_inside_field_and_changes_only_display(self):
        from PySide6.QtTest import QSignalSpy
        from PySide6.QtWidgets import QDialog, QLineEdit, QVBoxLayout
        from src.ui.qt.showcase_components import configure_password_field

        dialog = QDialog(self.window)
        layout = QVBoxLayout(dialog)
        first = configure_password_field(QLineEdit('fixture-password-' * 7))
        second = configure_password_field(QLineEdit('other-fixture'))
        for field in (first, second):
            field.setFixedWidth(260)
            layout.addWidget(field)
        dialog.show()
        QTest.qWait(20)
        eye = password_eye(first)
        other = password_eye(second)
        self.assertTrue(eye.isVisible())
        self.assertTrue(first.rect().contains(eye.geometry()))
        self.assertGreater(eye.geometry().center().x(), first.width() * .8)
        self.assertAlmostEqual(first.devicePixelRatioF(), float(os.environ['QT_SCALE_FACTOR']))
        original = first.text()
        changes = QSignalSpy(first.textChanged)
        edited = QSignalSpy(first.textEdited)
        self.assertEqual(first.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(first))
        self.assertNotEqual(first.displayText(), original)
        self.assertEqual(eye.toolTip(), '显示密码')
        old_icon = eye.icon().cacheKey()
        QTest.mouseClick(eye, Qt.MouseButton.LeftButton)
        self.assertEqual(first.echoMode(), QLineEdit.EchoMode.Normal)
        self.assertEqual(first.displayText(), original)
        self.assertEqual(eye.toolTip(), '隐藏密码')
        self.assertNotEqual(eye.icon().cacheKey(), old_icon)
        self.assertEqual(second.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(second))
        first.setFocus()
        first.setCursorPosition(len(original))
        QTest.qWait(10)
        cursor = first.inputMethodQuery(Qt.InputMethodQuery.ImCursorRectangle)
        self.assertLess(cursor.right(), eye.geometry().left())
        QTest.mouseClick(eye, Qt.MouseButton.LeftButton)
        self.assertEqual(first.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(first))
        self.assertEqual(eye.toolTip(), '显示密码')
        self.assertEqual(changes.count(), 0)
        self.assertEqual(edited.count(), 0)
        self.assertEqual(first.text(), original)
        first.setEnabled(False)
        self.assertFalse(eye.isEnabled())
        QTest.mouseClick(eye, Qt.MouseButton.LeftButton)
        self.assertEqual(first.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(first))
        QTest.mouseClick(other, Qt.MouseButton.LeftButton)
        self.assertEqual(second.echoMode(), QLineEdit.EchoMode.Normal)
        self.assertEqual(first.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(first))
        dialog.close()
        dialog.deleteLater()

        # The generator contains four independent passwords, including initially empty ones.
        from src.ui.qt.parameter_writer_dialog import ParameterGenerator
        generator = ParameterGenerator(self.window)
        generator.show()
        QTest.qWait(10)
        for key, field in generator.fixed.items():
            if key.endswith('Password'):
                self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
                self.assertTrue(field.rect().contains(password_eye(field).geometry()))
            else:
                self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Normal)
                self.assertFalse(field.actions())
        generator.close()
        generator.deleteLater()

        from types import SimpleNamespace
        from src.ui.qt.model_settings_dialog import ModelSettingsDialog
        from src.ui.qt.platform_configuration_dialog import PlatformConfigurationDialog
        model = ModelSettingsDialog(SimpleNamespace(name='fixture', project_id='fixture'), self.window)
        from src.models.qt_model_settings import ModelSettingsView
        model.show_view(ModelSettingsView((), model.base, 0, '', True))
        model.show()
        QTest.qWait(10)
        self.assertTrue(model.key.isEnabled())
        model.key.setText('fixture-key')
        QTest.mouseClick(password_eye(model.key), Qt.MouseButton.LeftButton)
        self.assertEqual(model.key.echoMode(), QLineEdit.EchoMode.Normal)
        QTest.mouseClick(password_eye(model.key), Qt.MouseButton.LeftButton)
        self.assertEqual(model.key.echoMode(), QLineEdit.EchoMode.Password)
        model.close()
        platform = PlatformConfigurationDialog(
            SimpleNamespace(window=self.window, submit=lambda *_: None), None, 'dingtalk')
        platform.show()
        for key in ('client_secret', 'webhook', 'secret'):
            field = platform.fields[key]
            self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
            self.assertTrue(field.rect().contains(password_eye(field).geometry()))
        platform.close()

    def test_hidden_toolbar_recovers_from_view_menu_and_window_shortcut(self):
        from PySide6.QtGui import QContextMenuEvent
        from PySide6.QtWidgets import QToolBar

        window = self.window
        toolbar = window.findChild(QToolBar, 'GlobalHeader')
        toggle = toolbar.toggleViewAction()
        header = window.menuWidget()
        row = header.layout()
        fixed = [row.itemAt(i).widget() for i in range(3)]
        self.assertEqual(toggle.text(), '显示全局工具栏')
        self.assertEqual(toggle.shortcut().toString(), 'Ctrl+Shift+T')
        self.assertEqual(toggle.shortcutContext(), Qt.ShortcutContext.WindowShortcut)
        self.assertAlmostEqual(window.devicePixelRatioF(), float(os.environ['QT_SCALE_FACTOR']))
        self.app.setActiveWindow(window)
        def header_menu(pos, checked):
            QTest.mouseClick(window.windowHandle(), Qt.RightButton, pos=header.mapTo(window, pos))
            self.app.processEvents()
            popup = self.app.activePopupWidget()
            self.assertIsNotNone(popup)
            self.assertEqual(popup.actions(), [toggle])
            self.assertEqual(toggle.isChecked(), checked)
            return popup

        subtitle = fixed[2]
        menu = header_menu(subtitle.mapTo(header, subtitle.rect().center()), True)
        QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(toggle).center())
        self.assertFalse(toolbar.isVisible())
        QTest.keyClick(window, Qt.Key_T, Qt.ControlModifier | Qt.ShiftModifier)
        self.assertTrue(toolbar.isVisible())
        window.resize(800, 520)
        self.app.processEvents()
        self.assertEqual((window.width(), window.height()), (800, 520))
        self.assertTrue(window.sidebar.isHidden())

        def check_visible(expected):
            self.assertEqual(toolbar.isVisible(), expected)
            self.assertEqual(toggle.isChecked(), expected)
            self.assertTrue(all(control.isVisible() for control in fixed))
            self.assertTrue(window.sidebar.isHidden())

        check_visible(True)
        pos = toolbar.rect().center()
        self.app.sendEvent(toolbar, QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, pos, toolbar.mapToGlobal(pos)))
        popup = self.app.activePopupWidget()
        self.assertIsNotNone(popup)
        self.assertEqual(popup.actions().count(toggle), 1)
        QTest.mouseClick(popup, Qt.LeftButton, pos=popup.actionGeometry(toggle).center())
        check_visible(False)
        QTest.mouseClick(fixed[0], Qt.LeftButton)
        self.assertTrue(window.sidebar.isVisible())
        QTest.keyClick(fixed[0], Qt.Key_Space)
        check_visible(False)
        self.assertIs(header_menu(header.rect().center(), False), menu)
        QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(toggle).center())
        check_visible(True)

        field = window.dashboard.search
        field.setFocus()
        for visible in (False, True, False):
            QTest.keyClick(field, Qt.Key_T, Qt.ControlModifier | Qt.ShiftModifier)
            check_visible(visible)
            self.assertTrue(field.hasFocus())
        QTest.keyClick(field, Qt.Key_V, Qt.AltModifier)
        self.assertTrue(menu.isVisible())
        self.assertIs(menu.activeAction(), toggle)
        QTest.keyClick(menu, Qt.Key_Return)
        check_visible(True)

        QTest.keyClick(window, Qt.Key_T, Qt.ControlModifier | Qt.ShiftModifier)
        check_visible(False)
        fresh = MainWindow(demo=False)
        fresh.show()
        self.assertEqual(fresh.windowTitle(), 'DUTPilot')
        new_toolbar = fresh.findChild(QToolBar, 'GlobalHeader')
        self.assertTrue(new_toolbar.isVisible())
        self.assertTrue(new_toolbar.toggleViewAction().isChecked())

    def test_dut_form_construction_only_shows_the_owned_dialog(self):
        from src.ui.qt.dut_configuration_dialog import DutConfigurationDialog
        from src.ui.qt.visual_preview_data import module_preview_snapshots

        snapshot = module_preview_snapshots()[2]
        before = self.scope.runtime.created_windows
        dialog = DutConfigurationDialog(snapshot, self.window)
        dialog._allow_close = True
        self.assertEqual(self.scope.runtime.created_windows, before)
        dialog.show()
        self.app.processEvents()
        self.assertIs(dialog.parentWidget(), self.window)
        self.assertEqual(self.scope.runtime.created_windows, before + 1)
        for panel in (dialog.wan, *dialog.wifi_panels.values(), *dialog.voice_tr069_panels.values()):
            for row in panel.form.rows:
                self.assertIs(row['group'].parentWidget(), panel)
                self.assertEqual(row['group'].isHidden(), not row['visible'])
                if row['visible']:
                    self.assertGreaterEqual(panel.form.grid.indexOf(row['group']), 0)

    def test_dut_target_highlight_tracks_selection_and_keeps_result_colors(self):
        from src.ui.qt.dut_configuration_dialog import DutConfigurationDialog
        from src.ui.qt.theme import V13_PALETTE as colors
        from src.ui.qt.visual_preview_data import module_preview_snapshots

        snapshot = module_preview_snapshots()[2]
        dialog = DutConfigurationDialog(snapshot, self.window)
        dialog._allow_close = True
        dialog.show()

        def assert_selection(*selected):
            self.app.processEvents()
            for number, view in dialog.targets.items():
                checked = number in selected
                check = view['selected']
                self.assertEqual(check.isChecked(), checked)
                self.assertEqual(check.font().bold(), checked)
                if checked:
                    self.assertEqual(check.palette().color(check.foregroundRole()).name(), colors.selected.lower())
                image = view['card'].grab().toImage()
                y = image.height() // 2
                fill = colors.selected_background if checked else colors.surface
                edge = colors.brand if checked else colors.border
                self.assertEqual(image.pixelColor(round(5 * image.devicePixelRatio()), y).name(), fill.lower())
                self.assertEqual(image.pixelColor(0, y).name(), edge.lower())

        assert_selection(1, 2, 3)
        geometry = [view['card'].geometry() for view in dialog.targets.values()]
        QTest.mouseClick(dialog.clear_all, Qt.LeftButton)
        assert_selection()
        QTest.keyClick(dialog.targets[2]['selected'], Qt.Key_Space)
        assert_selection(2)
        self.assertEqual([view['card'].geometry() for view in dialog.targets.values()], geometry)
        for feature in (*DUT_STATUS_FEATURES[1:], 'telnet'):
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index(feature))
            assert_selection(2)

        result = dict(snapshot['targets'][1], stage='completed', state='success', message='TCP 23 可达')
        dialog.apply_snapshot(dict(snapshot, job_id='query-02', state='succeeded', error='', rows=[result]))
        assert_selection(2)
        for number, ink in ((1, colors.warning.text), (2, colors.success.text)):
            message = dialog.targets[number]['result'].message
            self.assertEqual(message.palette().color(message.foregroundRole()).name(), ink.lower())
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            QTest.qWait(200)
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'dut-target-selection.png')))

        dialog.apply_snapshot(dict(snapshot, active=True, job_id='query-03', state='running', rows=[]))
        self.assertFalse(dialog.targets[2]['selected'].isEnabled())
        assert_selection(2)
        failed = dict(result, stage='query', state='failed', message='等待设备响应超时')
        dialog.apply_snapshot(dict(snapshot, job_id='query-03', rows=[failed]))
        message = dialog.targets[2]['result'].message
        self.assertEqual(message.palette().color(message.foregroundRole()).name(), colors.error.text.lower())
        assert_selection(2)
        dialog.apply_snapshot(dict(snapshot, targets=snapshot['targets'][:2]))
        self.assertEqual(set(dialog.targets), {1, 2})
        assert_selection(2)
        dialog.apply_snapshot(snapshot)
        assert_selection(2, 3)
        QTest.mouseClick(dialog.select_all, Qt.LeftButton)
        assert_selection(1, 2, 3)

    def test_qt_initial_display_only_shows_intended_top_level_windows(self):
        from ctypes import WinDLL, create_unicode_buffer, wintypes
        from PySide6.QtCore import QCoreApplication, QEvent, QObject
        from PySide6.QtWidgets import QAbstractButton, QCheckBox, QComboBox, QDialog, QVBoxLayout, QWidget
        from src.ui.qt.ai_chat_dialog import AiChatDialog
        from src.ui.qt.ai_monitor_dialog import AiMonitorDialog
        from src.ui.qt.archived_logs_dialog import ArchivedLogsDialog
        from src.ui.qt.channel_history_dialog import ChannelHistoryDialog
        from src.ui.qt.log_history_dialog import LogHistoryDialog
        from src.ui.qt.log_panel import LogPanel
        from src.ui.qt.model_settings_dialog import ModelSettingsDialog
        from src.ui.qt.module_visual_preview import MODULES
        from src.ui.qt.parameter_writer_dialog import ParameterGenerator
        from src.ui.qt.power_metric_detail import PowerMetricDetailDialog
        from src.ui.qt.serial_observation_dialog import SerialObservationDialog
        from src.ui.qt.visual_preview_data import module_preview_snapshots

        events = []

        class ShowProbe(QObject):
            def eventFilter(self, widget, event):
                if event.type() == QEvent.Type.Show and isinstance(widget, QWidget) and widget.isWindow():
                    caption = (widget.text() if isinstance(widget, QAbstractButton) else
                               widget.currentText() if isinstance(widget, QComboBox) else widget.windowTitle())
                    events.append((id(widget), type(widget).__name__, caption))
                return False

        probe = ShowProbe()
        self.app.installEventFilter(probe)
        self.addCleanup(self.app.removeEventFilter, probe)
        project = self.window.projects[0]
        user32 = WinDLL('user32')
        user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
        user32.GetWindowTextLengthW.restype = wintypes.INT
        user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, wintypes.INT)
        user32.GetWindowTextW.restype = wintypes.INT

        def verify(name, factory, check=None, *, maximized=False, expected_title=None):
            with self.subTest(window=name):
                events.clear()
                window = factory()
                try:
                    before = list(events)
                    if maximized:
                        window.showMaximized()
                    else:
                        window.show()
                    self.app.processEvents()
                    self.assertTrue(window.isVisible())
                    if maximized:
                        self.assertTrue(window.isMaximized())
                    if check:
                        check(window)
                    if expected_title is not None:
                        self.assertEqual(window.windowTitle(), expected_title)
                        hwnd = int(window.winId())
                        buffer = create_unicode_buffer(user32.GetWindowTextLengthW(hwnd) + 1)
                        user32.GetWindowTextW(hwnd, buffer, len(buffer))
                        self.assertEqual(buffer.value, expected_title)
                        if hasattr(window, 'caption_title'):
                            self.assertEqual(window.caption_title.text(), expected_title)
                    self.assertEqual(before, [], 'Unexpected native windows during construction')
                    self.assertEqual([item[0] for item in events], [id(window)], str(events))
                finally:
                    window.hide()
                    window.deleteLater()
                    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

        def check_log(panel, *, history=False, raw=False):
            if not panel.expanded:
                self.assertFalse(history)
                self.assertTrue(panel.preview.isVisible())
                self.assertTrue(panel.level.isHidden())
                self.assertTrue(panel.fold_button.isVisible())
                panel.fold_button.click()
                self.app.processEvents()
                self.assertTrue(panel.expanded)
            for widget, visible in ((panel.level, not raw), (panel.fold_button, not history)):
                self.assertEqual(widget.isVisible(), visible)
                self.assertFalse(widget.isWindow())
                self.assertIs(widget.window(), panel.window())

        verify('主窗口', lambda: MainWindow(demo=False), lambda window: check_log(window.logs), maximized=True)
        verify('任务历史', lambda: LogHistoryDialog(project, self.window),
               lambda window: check_log(window.logs, history=True),
               expected_title=f'任务历史 · {project.name}')
        verify('归档日志', lambda: ArchivedLogsDialog(project, self.window),
               lambda window: check_log(window.logs, history=True, raw=True))

        # The unparented LogPanel is also reused by component previews.
        def component_host():
            host = QDialog(self.window)
            host.panel = LogPanel()
            QVBoxLayout(host).addWidget(host.panel)
            return host
        verify('日志组件', component_host, lambda window: check_log(window.panel))

        # Pure fixture values; opening a dialog never enables monitoring or requests a device operation.
        parent = QDialog(self.window)
        parent.project_name = project.name
        for chat_scope in (False, True):
            view = dict(token='flash-fixture', model='fixture', provider='fixture', chat_scope=chat_scope,
                        permission='ask', targets=[(1, 'DUT01')], active=[], policy=dict(features=['ping']),
                        status=dict(enabled=True, queued=0, running=0, cleaning=0, waiting_approval=0))

            def check_monitor(window):
                self.assertEqual(window.findChildren(QCheckBox), [window.automatic])
                self.assertEqual(window.automatic.isVisible(), not chat_scope)
                self.assertFalse(window.automatic.isWindow())
                self.assertIs(window.automatic.window(), window)
                self.assertEqual(window.automatic.isChecked(), not chat_scope)

            verify('聊天诊断授权' if chat_scope else '诊断与监控',
                   lambda: AiMonitorDialog(view, parent), check_monitor)
        parent.deleteLater()

        preview = module_preview_snapshots()
        preview_name = preview[0]['project_name']
        for index, (title, factory) in enumerate(MODULES):
            entry = 'DUT配置' if title == 'DUT 配置' else title
            verify(title, lambda: factory(preview[index]), expected_title=f'{entry} · {preview_name}')
        verify('模型连接', lambda: ModelSettingsDialog(project, self.window),
               expected_title=f'AI 模型连接 · {project.name}')
        verify('AI 助手', lambda: AiChatDialog(project, self.window), expected_title=f'AI 助手 · {project.name}')
        verify('写参串口日志', lambda: SerialObservationDialog(project.name, 'fixture', '写参', self.window),
               expected_title=f'写参串口日志 · {project.name}')
        verify('重试/失败历史', lambda: ChannelHistoryDialog(self.window, project, 'fixture', 1),
               expected_title=f'重试/失败历史 · {project.name} · DUT01')
        verify('累计成功详情', lambda: PowerMetricDetailDialog(project, 'success', self.window),
               expected_title=f'累计成功详情 · {project.name}')
        verify('参数表生成', lambda: ParameterGenerator(self.window))

    def test_module_selection_remains_neutral_while_power_is_pending(self):
        self.window.select_project(self.window.projects[0].project_id)
        detail = self.window.detail
        actions = detail.tool_actions
        requests = []
        self.assertEqual(detail.overview_title.text(), '运行概览')
        icons = [action.icon() for action in actions.values()]
        self.assertTrue(all(not icon.isNull() for icon in icons))
        self.assertEqual(len({icon.cacheKey() for icon in icons}), len(icons))
        for project_id, power_visible in (('demo-a', True), ('demo-e', False), ('demo-a', True)):
            self.window.select_project(project_id)
            self.app.processEvents()
            self.assertEqual([a.text().rstrip('…') for a in actions.values()],
                             ['自动上/下电', '样机升级', '写样机参数', 'ONU注册', '串口日志', 'DUT配置'])
            self.assertEqual(actions[1].isVisible(), power_visible)
            self.assertTrue(detail.tools.isVisible())
            self.assertTrue(detail.overview_title.isVisible())

        def power_selected():
            requests.append('power')
            actions[1].setEnabled(False)

        detail.single_power_requested.connect(power_selected)
        detail.upgrade_requested.connect(lambda: requests.append('upgrade'))
        actions[1].setEnabled(True)
        actions[2].setEnabled(True)
        actions[1].trigger()
        self.assertEqual(requests, ['power'])
        actions[1].setEnabled(True)
        menu = detail.tools.menu()
        menu.popup(detail.tools.mapToGlobal(detail.tools.rect().bottomLeft()))
        menu.setActiveAction(actions[1])
        QTest.keyClick(menu, Qt.Key_Return)
        self.assertEqual(requests, ['power', 'power'])
        menu.popup(detail.tools.mapToGlobal(detail.tools.rect().bottomLeft()))
        self.app.processEvents()
        QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(actions[2]).center())
        self.assertEqual(requests, ['power', 'power', 'upgrade'])
        self.assertTrue(detail.overview_title.isVisible())

    def test_form_wheel_scrolls_without_editing_values(self):
        from PySide6.QtWidgets import (QComboBox, QDialog, QScrollArea, QSpinBox, QStyle,
                                       QStyleOptionSpinBox, QVBoxLayout, QWidget)
        from src.ui.qt.application import FormWheelFilter

        wheel_filter = FormWheelFilter(self.app)
        self.app.installEventFilter(wheel_filter)
        self.addCleanup(self.app.removeEventFilter, wheel_filter)
        dialog = QDialog(self.window)
        area = QScrollArea()
        QVBoxLayout(dialog).addWidget(area)
        content = QWidget()
        form = QVBoxLayout(content)
        area.setWidget(content)
        area.setWidgetResizable(True)
        changes = []
        combos = []
        for editable in (False, True):
            combo = QComboBox()
            combo.setEditable(editable)
            combo.addItems([str(i) for i in range(80)])
            combo.setCurrentIndex(4)
            combo.currentTextChanged.connect(changes.append)
            combos.append(combo)
            form.addWidget(combo)
        spin = QSpinBox()
        spin.setValue(4)
        spin.valueChanged.connect(changes.append)
        form.addWidget(spin)
        form.addSpacing(1000)
        dialog.resize(320, 350)
        dialog.show()
        QTest.qWait(30)

        def wheel(widget, delta):
            window = widget.window()
            point = widget.mapTo(window, widget.rect().center())
            QTest.wheelEvent(window.windowHandle(), point, QPoint(0, delta))
            self.app.processEvents()

        bar = area.verticalScrollBar()
        for field in (*combos, spin):
            for focus in (area, field):
                focus.setFocus()
                bar.setValue(0)
                wheel(field, -120)
                self.assertGreater(bar.value(), 0)
                bar.setValue(1)
                wheel(field, 120)
                self.assertEqual(bar.value(), 0)
                self.assertEqual(changes, [])
        combo = combos[1]
        combo.showPopup()
        self.app.processEvents()
        view = combo.view()
        before = view.verticalScrollBar().value()
        wheel(view.viewport(), -120)
        self.assertGreater(view.verticalScrollBar().value(), before)
        self.assertEqual(combo.currentIndex(), 4)
        self.assertEqual(changes, [])
        index = view.indexAt(view.viewport().rect().center())
        self.assertTrue(index.isValid())
        point = view.visualRect(index).center()
        QTest.mouseMove(view.viewport(), point)
        QTest.qWait(self.app.doubleClickInterval() + 10)
        QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=point)
        self.assertEqual(combo.currentIndex(), index.row())
        QTest.keyClick(spin, Qt.Key_Up)
        self.assertEqual(spin.value(), 5)
        option = QStyleOptionSpinBox()
        spin.initStyleOption(option)
        arrow = spin.style().subControlRect(QStyle.CC_SpinBox, option, QStyle.SC_SpinBoxUp, spin)
        QTest.mouseClick(spin, Qt.LeftButton, pos=arrow.center())
        self.assertEqual(spin.value(), 6)

    def test_menu_indicator_styles_do_not_paint_non_menu_buttons(self):
        import re
        from PySide6.QtWidgets import QDialog, QMenu, QPushButton, QToolButton, QVBoxLayout, QWidget
        from src.ui.qt.project_detail import ChannelTile, OverviewMetricButton
        from src.ui.qt.theme import COMPONENT_QSS, DARK_MENU_INDICATOR_QSS, MENU_INDICATOR_QSS, SHELL_QSS

        self.window.select_project('demo-a')
        QTest.qWait(30)
        detail = self.window.detail
        metrics = [control for control in detail.findChildren(OverviewMetricButton) if control.isVisible()]
        self.assertEqual(len(metrics), 3)
        self.assertTrue(detail.channels.tiles)
        ordinary = [*metrics, *detail.channels.tiles, self.window.overview_button,
                    self.window.templates_button, self.window.sidebar_devices_button,
                    detail.matrix_button, detail.table_button]
        dialog = QDialog(self.window)
        layout = QVBoxLayout(dialog)
        for state in ('plain', 'disabled', 'checked', 'primary'):
            control = QPushButton()
            control.setFixedSize(180, 60)
            control.setObjectName(state)
            if state == 'disabled':
                control.setEnabled(False)
            elif state == 'checked':
                control.setCheckable(True)
                control.setChecked(True)
            elif state == 'primary':
                control.setProperty('kind', 'primary')
            layout.addWidget(control)
            ordinary.append(control)
        plain_tool = QToolButton()
        plain_tool.setFixedSize(180, 60)
        layout.addWidget(plain_tool)
        ordinary.append(plain_tool)

        menus = []
        for state in ('normal menu', 'checked menu', 'primary menu', 'disabled menu'):
            control = QPushButton()
            control.setFixedSize(180, 60)
            control.setObjectName(state)
            menu = QMenu(control)
            menu.addAction('菜单内容')
            control.setMenu(menu)
            if state == 'checked menu':
                control.setCheckable(True)
                control.setChecked(True)
            elif state == 'primary menu':
                control.setProperty('kind', 'primary')
            elif state == 'disabled menu':
                control.setEnabled(False)
            layout.addWidget(control)
            menus.append(control)
        dialog.show()
        QTest.qWait(30)

        for control in ordinary:
            self.assertIsNone(control.menu(), control.objectName())
            control.setFixedSize(control.size())
        QTest.qWait(30)

        def capture(control, center_only=False):
            pixmap = control.grab()
            image = pixmap.toImage()
            if center_only:
                margin = round(30 * pixmap.devicePixelRatio())
                return image.copy(0, 0, image.width() - margin, image.height())
            return image

        controls = [(control, False) for control in ordinary] + [(control, True) for control in menus]
        tile_sizes = {control: control.size() for control in ordinary if isinstance(control, ChannelTile)}
        themed = [capture(control, middle) for control, middle in controls]
        local_styles = [(widget, widget.styleSheet()) for widget in self.window.findChildren(QWidget)
                        if DARK_MENU_INDICATOR_QSS in widget.styleSheet()]
        def without_arrow_images(stylesheet):
            for rules in (MENU_INDICATOR_QSS, DARK_MENU_INDICATOR_QSS):
                stylesheet = stylesheet.replace(rules, re.sub(r'image: url\("[^"]+"\);', 'image: none;', rules))
            return stylesheet

        try:
            for widget, stylesheet in local_styles:
                widget.setStyleSheet(without_arrow_images(stylesheet))
            self.app.setStyleSheet(without_arrow_images(COMPONENT_QSS + SHELL_QSS))
            QTest.qWait(30)
            for (control, middle), current in zip(controls, themed):
                with self.subTest(control=control.accessibleName() or control.objectName() or control.text()):
                    reference = capture(control, middle)
                    if isinstance(control, ChannelTile):
                        # The style engine reapplies the QSS minimum height during polish.
                        # Preserve the layout check, then compare the entire tile at the
                        # original size so both bottom corners have the same pixel origin.
                        scale = reference.devicePixelRatio()
                        self.assertEqual(reference.width(), current.width())
                        self.assertLessEqual(abs(reference.height() - current.height()), round(4 * scale))
                        if control.size() != tile_sizes[control]:
                            control.setFixedSize(tile_sizes[control])
                            self.assertEqual(control.size(), tile_sizes[control])
                            reference = capture(control)
                    if reference != current and os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY'):
                        folder = Path(os.environ['DUTPILOT_QT_CAPTURE_DIRECTORY'])
                        name = 'indicator-' + str(controls.index((control, middle)))
                        reference.save(str(folder / (name + '-reference.png')))
                        current.save(str(folder / (name + '-current.png')))
                    self.assertEqual(reference, current,
                                     '菜单箭头样式影响了非菜单区域')
        finally:
            for widget, stylesheet in local_styles:
                widget.setStyleSheet(stylesheet)
            apply_theme(self.app)
        dialog.close()

    def test_global_menu_indicators_are_single_centered_and_native(self):
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import (QComboBox, QDialog, QMenu, QPushButton, QStyle,
                                       QStyleOptionComboBox, QToolButton, QVBoxLayout, QWidget)
        from src.ui.qt.theme import WORKBENCH_QSS

        dialog = QDialog(self.window)
        layout = QVBoxLayout(dialog)
        push = QPushButton('目标项目')
        tool = QToolButton()
        tool.setText('会话操作')
        tool.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        dark_header = QWidget()
        dark_header.setObjectName('GlobalHeader')
        dark_header.setStyleSheet(WORKBENCH_QSS)
        dark_layout = QVBoxLayout(dark_header)
        dark = QPushButton('项目')
        dark_layout.addWidget(dark)

        class ObservedCombo(QComboBox):
            def __init__(self):
                super().__init__()
                self.popup_requests = 0

            def showPopup(self):
                self.popup_requests += 1
                super().showPopup()

        combo = ObservedCombo()
        combo.addItems(tuple(f'选项 {index}' for index in range(40)))
        plain = QPushButton('普通操作')
        for control in (push, tool, dark):
            menu = QMenu(control)
            menu.addAction('菜单内容')
            control.setMenu(menu)
            control.setMinimumWidth(140)
        for control in (push, tool, dark_header, combo, plain):
            layout.addWidget(control)
        dialog.show()
        QTest.qWait(30)

        def verify_indicator(control, color):
            pixmap = control.grab()
            image = pixmap.toImage()
            scale = pixmap.devicePixelRatio()
            wanted = QColor(color)
            points = [(x, y) for x in range(round((control.width() - 25) * scale),
                                            round((control.width() - 3) * scale))
                      for y in range(round(4 * scale), round((control.height() - 4) * scale))
                      if max(abs(image.pixelColor(x, y).red() - wanted.red()),
                             abs(image.pixelColor(x, y).green() - wanted.green()),
                             abs(image.pixelColor(x, y).blue() - wanted.blue())) <= 30]
            self.assertTrue(points, (control.text() if hasattr(control, 'text') else 'combo', color))
            xs, ys = zip(*points)
            self.assertLessEqual(max(xs) - min(xs), 12 * scale)
            self.assertLessEqual(max(ys) - min(ys), 12 * scale)
            self.assertLessEqual(abs((max(ys) + min(ys)) / (2 * scale) - control.height() / 2), 2)

        for control, normal, disabled in ((push, '#64748B', '#A1ACB9'),
                                           (tool, '#64748B', '#A1ACB9'),
                                           (dark, '#DDECEF', '#91ACB4'),
                                           (combo, '#64748B', '#A1ACB9')):
            verify_indicator(control, normal)
            control.setEnabled(False)
            verify_indicator(control, disabled)
            control.setEnabled(True)

        push.setCheckable(True)
        push.setChecked(True)
        verify_indicator(push, '#DDECEF')
        push.setEnabled(False)
        verify_indicator(push, '#A1ACB9')
        push.setEnabled(True)
        push.setChecked(False)
        push.setCheckable(False)

        option = QStyleOptionComboBox()
        combo.initStyleOption(option)
        arrow = combo.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxArrow, combo)
        edit = combo.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, combo)
        self.assertTrue(arrow.isValid(), arrow)
        self.assertFalse(arrow.intersects(edit))
        self.assertEqual(combo.style().hitTestComplexControl(QStyle.CC_ComboBox, option, arrow.center(), combo),
                         QStyle.SC_ComboBoxArrow)
        combo.setFocus()
        QTest.keyClick(combo, Qt.Key_Down)
        self.assertEqual(combo.currentIndex(), 1)
        QTest.mouseClick(combo, Qt.LeftButton, pos=arrow.center())
        self.assertEqual(combo.popup_requests, 1)
        combo.hidePopup()
        for control in (push, tool, dark):
            opened = []
            def close_popup(control=control, opened=opened):
                opened.append(self.app.activePopupWidget() is control.menu())
                control.menu().hide()
            QTimer.singleShot(0, close_popup)
            QTest.mouseClick(control, Qt.LeftButton, pos=control.rect().center())
            QTest.qWait(30)
            self.assertEqual(opened, [True])
        dialog.close()

    def test_global_spin_boxes_match_form_and_preserve_native_behavior(self):
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import (QDialog, QDoubleSpinBox, QFormLayout, QLineEdit,
                                       QSpinBox, QStyle, QStyleOptionSpinBox)
        from src.ui.qt.firmware_upgrade_dialog import FirmwareUpgradeDialog
        from src.ui.qt.onu_provision_page import OnuProvisionPage
        from src.ui.qt.theme import COMPONENT_QSS, SHELL_QSS, SPIN_BOX_QSS

        snapshot = dict(token='preview', project='示例项目', power='COM102、COM104',
                        username='', password='', active=False, stoppable=False, job='', items=[],
                        defaults=dict(upgrade_mode='全包升级', transfer_method='Tftp指令',
                                      boot_entry_method='账号密码登录', parallel_count=1,
                                      restore_factory=False, firmware_path=''),
                        targets=[dict(number=i, vlan=f'VLAN{115+i}', adapter='', host='192.168.1.1',
                                      port=f'COM{15+i}', power_mapping=f'COM102/CH{i}') for i in range(1, 4)])
        directory = os.environ.get('DUTPILOT_SPIN_CAPTURE_DIRECTORY')
        if directory:
            self.app.setStyleSheet(COMPONENT_QSS.replace(SPIN_BOX_QSS, '') + SHELL_QSS)
        upgrade = FirmwareUpgradeDialog(snapshot, self.window)
        upgrade.allow_close = True
        upgrade.show()
        QTest.qWait(30)
        if directory:
            self.assertTrue(upgrade.grab().save(str(Path(directory) / 'upgrade-before.png')))
            apply_theme(self.app)
            QTest.qWait(30)
            self.assertTrue(upgrade.grab().save(str(Path(directory) / 'upgrade-after.png')))
        self.assertLessEqual(abs(upgrade.parallel.height() - upgrade.firmware.height()), 1)
        self.assertEqual(upgrade.parallel.value(), 1)
        self.assertEqual((upgrade.parallel.minimum(), upgrade.parallel.maximum()), (1, 8))

        form = QDialog(self.window)
        layout = QFormLayout(form)
        normal = QLineEdit('普通输入框')
        integer = QSpinBox()
        integer.setRange(0, 8)
        integer.setMaximumWidth(76)
        narrow = QSpinBox()
        narrow.setRange(0, 64)
        narrow.setValue(64)
        narrow.setMaximumWidth(76)
        decimal = QDoubleSpinBox()
        decimal.setRange(-100, 100)
        decimal.setSingleStep(0.25)
        decimal.setValue(1.25)
        layout.addRow('普通', normal)
        layout.addRow('整数', integer)
        layout.addRow('紧凑整数', narrow)
        layout.addRow('小数', decimal)
        form.show()
        QTest.qWait(30)

        def controls(spin):
            option = QStyleOptionSpinBox()
            spin.initStyleOption(option)
            style = spin.style()
            rects = tuple(style.subControlRect(QStyle.CC_SpinBox, option, sub, spin) for sub in
                          (QStyle.SC_SpinBoxUp, QStyle.SC_SpinBoxDown, QStyle.SC_SpinBoxEditField))
            up, down, edit = rects
            self.assertGreaterEqual(up.width(), 22)
            self.assertGreaterEqual(up.height(), 12)
            self.assertGreaterEqual(down.height(), 12)
            self.assertFalse(up.intersects(down))
            self.assertFalse(up.intersects(edit))
            self.assertFalse(down.intersects(edit))
            self.assertTrue(spin.rect().contains(up))
            self.assertTrue(spin.rect().contains(down))
            return up, down

        def has_arrow(spin, rect, color):
            pixmap = spin.grab()
            image = pixmap.toImage()
            scale = pixmap.devicePixelRatio()
            wanted = QColor(color)
            pixels = (image.pixelColor(x, y)
                      for y in range(round((rect.top() + 2) * scale), round((rect.bottom() - 1) * scale))
                      for x in range(round((rect.left() + 5) * scale), round((rect.right() - 4) * scale)))
            darkest = min(pixels, key=lambda pixel: pixel.red() + pixel.green() + pixel.blue())
            distance = max(abs(darkest.red() - wanted.red()), abs(darkest.green() - wanted.green()),
                           abs(darkest.blue() - wanted.blue()))
            self.assertLessEqual(distance, 36, (darkest.name(), color))
            return True

        for spin in (integer, narrow, decimal):
            self.assertEqual(spin.height(), normal.height())
            controls(spin)
        up, down = controls(integer)
        self.assertEqual(integer.text(), '0')
        self.assertGreaterEqual(narrow.lineEdit().width(), narrow.fontMetrics().horizontalAdvance(narrow.text()) + 4,
                                (narrow.size(), narrow.sizeHint(), narrow.minimumSizeHint(),
                                 narrow.minimumWidth(), narrow.maximumWidth(), narrow.lineEdit().geometry()))
        if directory:
            self.assertTrue(integer.grab().save(str(Path(directory) / 'minimum-state.png')))
        self.assertTrue(has_arrow(integer, up, '#64748B'))
        self.assertTrue(has_arrow(integer, down, '#A1ACB9'))
        QTest.mouseClick(integer, Qt.LeftButton, pos=down.center())
        self.assertEqual(integer.value(), 0)
        QTest.mouseClick(integer, Qt.LeftButton, pos=up.center())
        self.assertEqual(integer.value(), 1)
        QTest.keyClick(integer, Qt.Key_Up)
        self.assertEqual(integer.value(), 2)
        integer.lineEdit().selectAll()
        QTest.keyClicks(integer.lineEdit(), '8')
        QTest.keyClick(integer, Qt.Key_Return)
        self.assertEqual(integer.value(), 8)
        self.assertTrue(has_arrow(integer, up, '#A1ACB9'))
        self.assertTrue(has_arrow(integer, down, '#64748B'))
        QTest.mouseClick(integer, Qt.LeftButton, pos=up.center())
        self.assertEqual(integer.value(), 8)
        QTest.mouseClick(integer, Qt.LeftButton, pos=down.center())
        self.assertEqual(integer.value(), 7)
        integer.setEnabled(False)
        self.assertTrue(has_arrow(integer, up, '#A1ACB9'))
        self.assertTrue(has_arrow(integer, down, '#A1ACB9'))
        integer.setEnabled(True)
        integer.setReadOnly(True)
        self.assertTrue(has_arrow(integer, up, '#A1ACB9'))
        self.assertTrue(has_arrow(integer, down, '#A1ACB9'))
        QTest.keyClick(integer, Qt.Key_Down)
        QTest.mouseClick(integer, Qt.LeftButton, pos=down.center())
        self.assertEqual(integer.value(), 7)
        QTest.mouseClick(decimal, Qt.LeftButton, pos=controls(decimal)[0].center())
        self.assertEqual(decimal.value(), 1.5)

        settings = {'C300': dict(onu_id=1, onu_type='示例', tcont_id=1, tcont_profile='示例', services='')}
        onu = OnuProvisionPage(settings, 'C300')
        onu.resize(960, 500)
        onu.set_discovery('example', [dict(serial_number='DEMO0001', pon_interface='示例PON')])
        onu.show()
        QTest.qWait(30)
        cell = onu.targets[0][2]
        controls(cell)
        self.assertGreaterEqual(onu.table.rowHeight(0), cell.sizeHint().height())
        self.assertEqual(cell.text(), '自动')
        self.assertGreaterEqual(cell.lineEdit().width(), cell.fontMetrics().horizontalAdvance('自动') + 4)
        cell.setValue(cell.maximum())
        self.assertGreaterEqual(cell.lineEdit().width(), cell.fontMetrics().horizontalAdvance(cell.text()) + 4)
        if directory:
            self.assertTrue(onu.grab().save(str(Path(directory) / 'onu-table.png')))

    def test_feedback_elides_batch_receipts_without_shrinking_chat(self):
        from dataclasses import replace
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QHelpEvent, QTextDocument
        from PySide6.QtWidgets import QApplication, QToolTip
        from src.models.qt_ai_chat import ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog

        dialog = AiChatDialog(self.window.projects[0], self.window)
        self.addCleanup(dialog.close)
        self.addCleanup(apply_theme, self.app, self.app.dutpilot_base_points)
        view = ChatWorkspaceView((), '', (), decision_state='completed')
        title = '已删除 10 条全局会话'
        receipt = '\n'.join([title] + [f'会话 {index} <b>DUT&日志</b> 已删除' for index in range(1, 11)])
        feedback = dialog.feedback
        dialog.show()

        def show(text):
            dialog.show_view(replace(view, decision_notice=text))
            self.app.processEvents()

        def layout_positions():
            return (feedback.height(), dialog.transcript.height(), dialog.send_button.mapTo(
                dialog, dialog.send_button.rect().center()).y())

        for points in (9, 12):
            apply_theme(self.app, points)
            for width in (900, 1320):
                dialog.resize(width, 650)
                show(title)
                self.assertEqual(feedback.message.text(), title)
                positions = layout_positions()
                show(receipt)
                self.assertEqual(feedback.message.text(), title + '…')
                self.assertEqual(positions, layout_positions())
                self.assertEqual(feedback.text(), receipt)
                self.assertEqual(feedback.message.accessibleName(), receipt)
        center = feedback.message.rect().center()
        QApplication.sendEvent(feedback.message, QHelpEvent(
            QEvent.Type.ToolTip, center, feedback.message.mapToGlobal(center)))
        tip = QTextDocument()
        tip.setHtml(QToolTip.text())
        self.assertEqual(tip.toPlainText(), receipt)
        QToolTip.hideText()

        long_line = '核对设备连接状态 ' * 48
        show(long_line)
        wide = feedback.message.text()
        dialog.resize(900, 650)
        self.app.processEvents()
        narrow = feedback.message.text()
        self.assertTrue(narrow.endswith('…'))
        self.assertLess(len(narrow), len(wide))
        apply_theme(self.app, 9)
        self.app.processEvents()
        self.assertGreater(len(feedback.message.text()), len(narrow))
        show('\n\r\n' + receipt)
        self.assertEqual(feedback.message.text(), title + '…')
        feedback.clear()
        self.assertEqual((feedback.text(), feedback.message.text(), feedback.toolTip()), ('', '', ''))

    def test_chat_focused_combo_popup_keeps_option_text_visible(self):
        from PySide6.QtTest import QSignalSpy
        from src.models.qt_ai_chat import ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog

        dialog = AiChatDialog(self.window.projects[0], None)
        dialog.show_view(ChatWorkspaceView((), '', (), project_permission='ask', permission_revision='fixture'))
        dialog.set_busy(False)
        dialog.resize(1320, 650)
        dialog.show()

        def open_popup(combo):
            self.app.setActiveWindow(dialog)
            combo.setFocus()
            self.app.processEvents()
            self.assertTrue(combo.isVisible() and combo.isEnabled())
            combo.showPopup()
            view = combo.view()
            self.assertTrue(QTest.qWaitForWindowExposed(view.window(), 2000))
            # The private desktop needs an active popup to paint the focused item.
            self.app.setActiveWindow(view.window())
            view.setFocus()
            self.assertTrue(view.isVisible())
            self.assertTrue(view.hasFocus())
            return view

        for combo in (dialog.engine, dialog.permission_choice):
            with self.subTest(combo=combo.accessibleName()):
                original = combo.currentIndex()
                activated = QSignalSpy(combo.activated)
                view = open_popup(combo)
                self.addCleanup(combo.hidePopup)
                QTest.keyClick(view, Qt.Key_Home)
                for row in range(combo.count()):
                    if row:
                        QTest.keyClick(view, Qt.Key_Down)
                    index = view.currentIndex()
                    self.assertEqual(index.row(), row)
                    # Measure the label itself so empty row space cannot satisfy the ink check.
                    label = view.visualRect(index).adjusted(3, 2, -3, -2)
                    label.setWidth(min(label.width(), view.fontMetrics().horizontalAdvance(combo.itemText(row))))
                    image = view.viewport().grab(label).toImage()
                    ink = sum(image.pixelColor(x, y).lightness() < 120
                              for y in range(image.height()) for x in range(image.width()))
                    self.assertGreater(ink, 10, combo.itemText(row))
                QTest.keyClick(view, Qt.Key_Escape)
                self.assertFalse(view.isVisible())
                self.assertEqual(combo.currentIndex(), original)
                self.assertEqual(activated.count(), 0)

                view = open_popup(combo)
                target = (original + 1) % combo.count()
                QTest.keyClick(view, Qt.Key_Home)
                for _ in range(target):
                    QTest.keyClick(view, Qt.Key_Down)
                QTest.keyClick(view, Qt.Key_Return)
                self.assertFalse(view.isVisible())
                self.assertEqual(activated.count(), 1)
                self.assertEqual(activated.at(0), [target])
                view = open_popup(combo)
                index = view.model().index(original, 0)
                QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=view.visualRect(index).center())
                self.assertFalse(view.isVisible())
                self.assertEqual(activated.count(), 2)
                self.assertEqual(activated.at(1), [original])

    def test_qt_monitor_confirms_only_checked_project_channels(self):
        from PySide6.QtGui import QPalette
        from PySide6.QtWidgets import QLabel
        from src.models.ai_diagnostics import MonitorStatus
        from src.models.qt_ai_chat import ChatSessionView, ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog
        from src.ui.qt.theme import V13_PALETTE

        dialog = AiChatDialog(self.window.projects[0], self.window)
        self.assertFalse(dialog.monitor_button.isEnabled())
        self.assertEqual(dialog.monitor_button.text(), '实时监控与诊断（● 加载中）')
        self.assertTrue(dialog.monitor_status.isHidden())
        from dataclasses import replace
        view = ChatWorkspaceView((), '', (), project_permission='ask', permission_revision='fixture-revision')
        dialog.show_view(view)
        dialog.set_busy(False)
        dialog.show()
        submitted = []
        dialog.action_requested.connect(lambda op, args: submitted.append((op, args)))
        self.assertIsNone(dialog.new_button.menu())
        for width in (1320, 900):
            dialog.resize(width, 650)
            for status, state, tasks, color in (
                    (None, '加载中', '', V13_PALETTE.neutral.text),
                    (MonitorStatus(), '未启用', '', V13_PALETTE.neutral.text),
                    (MonitorStatus(enabled=True), '已启用', '', V13_PALETTE.success.text),
                    (MonitorStatus(enabled=True, queued=2, running=1), '已启用', '排队 2 · 诊断中 1', V13_PALETTE.information.text),
                    (MonitorStatus(enabled=True, pause_reason='模型待验证'), '已暂停', '模型待验证', V13_PALETTE.warning.text),
                    (MonitorStatus(cleaning=1), '未启用', '收尾中 1', V13_PALETTE.warning.text),
                    (MonitorStatus(enabled=True, queued=2, running=1, cleaning=1, waiting_approval=3),
                     '已启用', '排队 2 · 诊断中 1 · 收尾中 1 · 待批准 3', V13_PALETTE.warning.text),
                    (MonitorStatus(enabled=True), '已启用', '', V13_PALETTE.success.text)):
                dialog.show_view(replace(view, monitor_status=status))
                self.app.processEvents()
                self.assertTrue(dialog.monitor_button.isVisible())
                self.assertEqual(dialog.monitor_button.text(), f'实时监控与诊断（● {state}）')
                self.assertIn(color, dialog.monitor_button.styleSheet())
                self.assertEqual(dialog.monitor_button.palette().color(QPalette.ColorRole.ButtonText).name(),
                                 color.lower())
                self.assertIn(state, dialog.monitor_button.toolTip())
                self.assertGreaterEqual(dialog.monitor_button.width(), dialog.monitor_button.sizeHint().width())
                self.assertLess(dialog.new_button.geometry().bottom(), dialog.monitor_button.geometry().top())
                self.assertLess(dialog.monitor_button.geometry().bottom(), dialog.sessions.geometry().top())
                self.assertEqual(dialog.monitor_status.text(), tasks)
                self.assertEqual(dialog.monitor_status.isVisible(), bool(tasks))
                if tasks:
                    self.assertIn(tasks, dialog.monitor_button.toolTip())
                    feedback = dialog.monitor_status
                    self.assertEqual(feedback.message.palette().color(feedback.message.foregroundRole()).name(),
                                     color.lower())
                    self.assertTrue(feedback.status_icon.isVisible())
                    self.assertLess(dialog.monitor_button.geometry().bottom(), dialog.monitor_status.geometry().top())
                    self.assertLess(dialog.monitor_status.geometry().bottom(), dialog.sessions.geometry().top())
                    self.assertGreaterEqual(dialog.monitor_status.height(),
                                            dialog.monitor_status.heightForWidth(dialog.monitor_status.width()))
        dialog.show_view(replace(view, snapshot_generation=2, monitor_status=MonitorStatus(enabled=True)))
        dialog.show_view(replace(view, snapshot_generation=1, monitor_status=MonitorStatus()))
        self.assertEqual(dialog.monitor_button.text(), '实时监控与诊断（● 已启用）')
        self.assertTrue(dialog.monitor_status.isHidden())
        dialog.set_busy(True)
        self.assertFalse(dialog.monitor_button.isEnabled())
        QTest.mouseClick(dialog.monitor_button, Qt.LeftButton)
        self.assertFalse(submitted)
        dialog.set_busy(False)
        self.assertTrue(dialog.monitor_button.isEnabled())
        dialog.show_view(view)
        target_view = replace(view, selected='thread-a', sessions=(ChatSessionView('thread-a', '模拟会话', 'DUT01', 'fixture', '运行中'),),
                              writable=True, target_choices=(1, 3),
                              selected_targets=(1,), running=True)
        dialog.show_view(target_view)
        dialog.target_menu.aboutToShow.emit()
        first, third = dialog.target_menu.actions()
        self.assertEqual((first.text(), first.isChecked(), third.text(), third.isChecked()),
                         ('DUT01', True, 'DUT03', False))
        third.trigger()
        self.assertEqual(submitted.pop(), ('ai_chat_targets', ('thread-a', (1, 3))))
        dialog.show_view(view)
        choice = dialog.permission_choice
        self.assertTrue(choice.isVisible())
        self.assertLess(choice.mapTo(dialog, choice.rect().bottomLeft()).y(),
                        dialog.composer.mapTo(dialog, dialog.composer.rect().topLeft()).y())
        self.assertTrue(dialog.stop_button.isHidden())
        self.assertTrue(dialog.send_button.isVisible())
        choice.activated.emit(choice.findData('full_access'))
        self.assertEqual(submitted.pop(), ('ai_chat_set_permission', ('fixture-revision', 'full_access')))
        self.assertEqual(choice.currentData(), 'ask')
        dialog.show_view(replace(view, project_permission='full_access'))
        self.assertEqual(choice.currentData(), 'full_access')
        QTest.mouseClick(dialog.monitor_button, Qt.LeftButton)
        self.assertEqual(submitted.pop(), ('ai_chat_monitor_settings', ()))
        monitor_view = dict(token='fixture', model='fixture', provider='fixture',
            permission='ask', targets=[(2, 'CH2'), (7, 'CH7')], active=[], policy=dict(features=['ping']),
            status=dict(enabled=False, queued=0, running=0, cleaning=0, waiting_approval=0))
        all_features = ('power', 'telnet', 'wifi', 'ping')
        enabled_status = dict(monitor_view['status'], enabled=True)
        dialog.show_monitor(dict(monitor_view, permission='full_access'))
        panel = dialog.monitor_dialog
        primary = panel.apply_button
        self.assertNotIn('连续异常次数', [label.text() for label in panel.findChildren(QLabel)])
        self.assertEqual(panel.keywords.placeholderText(), '可选，匹配时提前诊断')
        self.assertEqual(panel.codes.placeholderText(), panel.keywords.placeholderText())
        panel.cooldown.setValue(80)
        panel.keywords.setText('待确认')
        for enabled, checked, full_label, ask_label in (
                (False, False, '确认授权所选通道完全访问', '确认监控设置'),
                (False, True, '授权完全访问并开启监控', '应用设置并开启监控'),
                (True, True, '确认授权所选通道完全访问', '确认监控设置'),
                (True, False, '确认完全访问设置并关闭监控', '应用设置并关闭监控'),
                (False, False, '确认授权所选通道完全访问', '确认监控设置')):
            panel.automatic.setChecked(checked)
            panel.update_status(enabled_status if enabled else monitor_view['status'])
            self.assertEqual(panel.automatic.isChecked(), checked)
            self.assertEqual((panel.cooldown.value(), panel.keywords.text()), (80, '待确认'))
            self.assertEqual(primary.menu() is not None, enabled)
            for permission, label in (('full_access', full_label), ('ask', ask_label)):
                panel.permission.setCurrentIndex(panel.permission.findData(permission))
                self.assertEqual(primary.text(), label)
        panel.reject()
        self.assertEqual(submitted, [])

        dialog.show_monitor(dict(monitor_view, status=enabled_status, active=[2]))
        panel = dialog.monitor_dialog
        panel.channels.item(0).setCheckState(Qt.Unchecked)
        panel.keywords.setText('丢弃此次编辑')
        primary = panel.apply_button
        menu = primary.menu()
        self.assertEqual([action.text() for action in menu.actions()], ['关闭自动监控'])
        opened = []
        def select_close():
            opened.append((menu.isVisible(), list(submitted)))
            QTest.keyClick(menu, Qt.Key_Down)
            QTest.keyClick(menu, Qt.Key_Return)
            menu.close()
        QTimer.singleShot(0, select_close)
        QTest.mouseClick(primary, Qt.LeftButton, pos=QPoint(primary.width() - 5, primary.height() // 2))
        self.app.processEvents()
        self.assertEqual(opened, [(True, [])])
        self.assertEqual(submitted, [('ai_chat_monitor_off', ())])
        submitted.clear()
        dialog.show_monitor(dict(monitor_view, policy={}))
        panel = dialog.monitor_dialog
        self.assertFalse(panel.automatic.isChecked())
        panel.channels.item(0).setCheckState(Qt.Checked)
        panel.automatic.setFocus(Qt.TabFocusReason)
        self.assertIs(panel.focusWidget(), panel.automatic)
        self.assertTrue(panel.automatic.font().bold())
        self.assertGreaterEqual(panel.automatic.width(), panel.automatic.sizeHint().width())
        QTest.keyClick(panel.automatic, Qt.Key_Space)
        panel.apply_button.setFocus(Qt.TabFocusReason)
        QTest.keyClick(panel.apply_button, Qt.Key_Space)
        self.assertEqual(submitted.pop(), ('ai_chat_monitor_apply',
            ('fixture', (2,), all_features, 60, (), (), True, 'ask')))
        dialog.show_monitor(monitor_view)
        panel = dialog.monitor_dialog
        panel.automatic.click()
        panel.reject()
        self.assertEqual(submitted, [])
        dialog.show_monitor(monitor_view)
        panel = dialog.monitor_dialog
        self.assertFalse(panel.automatic.isChecked())
        self.assertTrue(panel.engine.isHidden())
        self.assertIn('fixture', panel.model_label.text())
        panel.update_status(dict(enabled=True, queued=0, running=0, cleaning=0, waiting_approval=0,
                                 pause_reason='等待验证', selected_model='全局模型 B'))
        self.assertIn('全局模型 B', panel.model_label.text())
        self.assertIn('等待验证', panel.status.text())
        panel.channels.item(1).setCheckState(Qt.Checked)
        panel.automatic.setChecked(True)
        panel.cooldown.setValue(75)
        panel.keywords.setText('断流;超时')
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.app.processEvents()
            self.assertTrue(panel.grab().save(str(Path(output) / 'qt-channel-diagnostics.png')))
        QTest.mouseClick(panel.apply_button, Qt.LeftButton)
        self.assertEqual(submitted, [('ai_chat_monitor_apply',
            ('fixture', (7,), all_features, 75, ('断流', '超时'), (), True, 'ask'))])
        submitted.clear()
        dialog.show_monitor(dict(token='chat-fixture', model='fixture', provider='fixture', chat_scope=True,
            permission='auto_review', targets=[(2, 'CH2'), (7, 'CH7')], active=[], policy=dict(features=['ping']),
            status=dict(enabled=True, queued=0, running=0, cleaning=0, waiting_approval=0)))
        panel = dialog.monitor_dialog
        self.assertIn('聊天诊断授权', panel.windowTitle())
        self.assertTrue(panel.automatic.isHidden())
        self.assertFalse(panel.automatic.isChecked())
        self.assertEqual([panel.channels.item(i).checkState() for i in range(2)], [Qt.Checked, Qt.Checked])
        QTest.mouseClick(panel.apply_button, Qt.LeftButton)
        self.assertEqual(submitted, [('ai_chat_monitor_apply',
            ('chat-fixture', (2, 7), ('ping',), 60, (), (), False, 'auto_review'))])
        submitted.clear()
        question = '查询 DUT07 的软件版本'
        dialog.show_view(replace(target_view, running=False))
        dialog.composer.setPlainText(question)
        authorization = dict(token='send-fixture', model='fixture', provider='fixture', chat_scope=True,
            permission='ask', targets=[(2, 'DUT02'), (7, 'DUT07')], active=[7], required_channels=(7,),
            reason='尚未确认聊天诊断授权', policy=dict(features=['ping']),
            status=dict(enabled=False, queued=0, running=0, cleaning=0, waiting_approval=0))
        dialog.show_monitor(authorization, submitted=('thread-a', question))
        panel = dialog.monitor_dialog
        self.assertFalse(panel.engine.isEnabled())
        self.assertEqual([panel.channels.item(i).checkState() for i in range(2)], [Qt.Unchecked, Qt.Checked])
        panel.channels.item(1).setCheckState(Qt.Unchecked)
        self.assertFalse(panel.apply_button.isEnabled())
        panel.reject()
        self.assertEqual(dialog.composer.toPlainText(), question)
        self.assertIn('已取消授权', dialog.feedback.text())
        self.assertEqual(submitted, [('ai_chat_cancel_authorization', ('send-fixture',))])
        submitted.clear()
        from types import SimpleNamespace
        from unittest.mock import Mock
        from src.models.qt_ai_chat import ChatAuthorizationReview
        from src.services.qt_workspace_adapter import ProjectCommandResult
        from src.ui.qt.ai_chat_controller import AiChatController
        workspace = SimpleNamespace(window=self.window, closing=False, submit=Mock(return_value=2))
        controller = AiChatController(workspace)
        controller.windows = {dialog.project_id: dialog}
        controller.report_windows = controller.case_windows = {}
        controller.requests = {1: dialog}
        controller.submitted_inputs = {1: ('thread-a', question)}
        controller.handle_result(ProjectCommandResult(1, 'ai_chat_send', dialog.project_id,
                                                       payload=ChatAuthorizationReview(authorization)))
        def submit_authorization(op, args):
            controller.submit(dialog, op, args)
        dialog.action_requested.connect(submit_authorization)
        QTest.mouseClick(dialog.monitor_dialog.apply_button, Qt.LeftButton)
        self.assertEqual(submitted, [('ai_chat_monitor_apply',
            ('send-fixture', (7,), ('ping',), 60, (), (), False, 'ask'))])
        self.assertEqual(dialog.composer.toPlainText(), question)
        self.assertEqual(controller.submitted_inputs[2], ('thread-a', question))
        controller.handle_result(ProjectCommandResult(2, 'ai_chat_monitor_apply', dialog.project_id,
                                                       payload=replace(target_view, running=False)))
        self.assertEqual(dialog.composer.toPlainText(), '')
        dialog.action_requested.disconnect(submit_authorization)
        controller.polling = {dialog.project_id}
        controller.requests[3] = dialog
        controller.handle_result(ProjectCommandResult(3, 'ai_chat_poll', dialog.project_id,
            payload=ChatAuthorizationReview(authorization, ('thread-a', question))))
        self.assertEqual(dialog.composer.toPlainText(), question)
        self.assertEqual(dialog.authorization_input, ('send-fixture', ('thread-a', question)))
        dialog.monitor_dialog.reject()
        self.assertEqual(dialog.composer.toPlainText(), question)
        from PySide6.QtWidgets import QPushButton
        pending = dict(id='pending-monitor', name='read_dut_state', fingerprint='fixture',
            target=dict(channel=7, vlan='vlan107', port='COM7', bind_ip='192.0.2.7', host='192.0.2.1', telnet_port=23),
            params=dict(category='system'), assessment=dict(reason='模拟首次登录'))
        dialog.show_view(replace(view, monitor_approval=pending))
        review = dialog.monitor_card
        self.assertTrue(review.isVisible())
        self.assertIn('项目自动监控', review.summary.text())
        review.expand.click()
        self.assertIn('category', review.details.toPlainText())
        reject = next(b for b in review.findChildren(QPushButton) if b.text() == '拒绝')
        QTest.mouseClick(reject, Qt.LeftButton)
        self.assertEqual(submitted[-1], ('ai_chat_monitor_decide', ('pending-monitor', 'fixture', False)))
        from src.models.qt_ai_chat import ChatOperationReview
        session = ChatSessionView('sid', '模拟对话', 'DUT07', 'fixture', '等待')
        review = ChatOperationReview('sid', 'operator-token', 'DUT07 · 本机串口操作')
        waiting = replace(view, selected='sid', sessions=(session,), operator_review=review, monitor_approval=pending)
        dialog.show_view(waiting)
        self.assertTrue(dialog.session_card.isVisible() and dialog.monitor_card.isVisible())
        dialog.session_card.expand.click()
        self.assertIn('DUT07', dialog.session_card.details.toPlainText())
        dialog.session_card.decide(False)
        self.assertEqual(submitted[-1], ('ai_chat_operator_confirm', ('sid', 'operator-token', False)))
        dialog.show_view(view)
        self.assertTrue(dialog.session_card.isHidden() and dialog.monitor_card.isHidden())
        dialog.show_view(waiting)
        self.assertTrue(dialog.session_card.isVisible())
        dialog.close()

    def test_qt_native_round_chat_states(self):
        from dataclasses import replace
        from src.models.qt_ai_chat import ChatMessageView, ChatOperationReview, ChatSessionView, ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog

        dialog = AiChatDialog(self.window.projects[0], self.window)
        self.addCleanup(dialog.close)
        session = ChatSessionView('rounds', '开关机排查', 'DUT03', '离线样本', '可继续')
        base = ChatWorkspaceView((session,), session.identifier, (), writable=True, selected_targets=(3,),
                                 target_choices=(3, 4))
        answer = ChatMessageView('assistant', 'DUT03 第 2 轮重试后成功。', '', 'text')
        question = ChatMessageView('assistant', '要看哪一台 DUT？', '', 'text')
        states = dict(first=base, restored=replace(base, messages=(answer,)),
                      running=replace(base, running=True, draft='正在核对当前轮记录'),
                      input=replace(base, messages=(question,)),
                      approval=replace(base, operator_review=ChatOperationReview(
                          session.identifier, 'preview', '模拟项目 · DUT03 · 4 轮开关机测试')))
        dialog.resize(1320, 720)
        dialog.show()
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for name, view in states.items():
            dialog.show_view(view)
            dialog.set_busy(False)
            QTest.qWait(20)
            self.assertTrue(dialog.composer.isVisible())
            self.assertEqual(dialog.session_card.isVisible(), name == 'approval')
            self.assertEqual(dialog.stop_button.isVisible(), name == 'running')
            self.assertEqual(dialog.send_button.isVisible(), name != 'running')
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / f'round-chat-{name}.png')))

    def test_qt_chat_menu_buttons_use_themed_controls(self):
        from dataclasses import replace
        from src.models.qt_ai_chat import ChatSessionView, ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog
        from src.ui.qt.theme import V13_PALETTE

        dialog = AiChatDialog(self.window.projects[0], self.window)
        view = ChatWorkspaceView((ChatSessionView('fixture', '模拟会话', 'DUT01', 'fixture', '等待'),),
                                 'fixture', (), writable=True, project_permission='ask',
                                 target_choices=(1, 3, 7), selected_targets=(1,))
        dialog.show_view(view)
        dialog.set_busy(False)
        dialog.resize(1320, 720)
        dialog.show()
        QTest.qWait(30)
        if not dialog.detail_toggle.isChecked():
            dialog.detail_toggle.click()
        target, session = dialog.target_button, dialog.detail_menu
        self.assertEqual(target.text(), '当前目标：DUT01')
        self.assertEqual(session.text(), '会话操作')
        from PySide6.QtWidgets import QPushButton
        self.assertNotIn('目标项目', [btn.text() for btn in dialog.findChildren(QPushButton)])
        self.assertFalse({'预览本步', '准备操作', '确认本步'} & {btn.text() for btn in dialog.findChildren(QPushButton)})
        self.assertIs(target.menu(), dialog.target_menu)
        self.assertIs(session.menu(), dialog.session_menu)

        def background(control):
            pixmap = control.grab()
            scale = pixmap.devicePixelRatio()
            return pixmap.toImage().pixelColor(round(7 * scale), round(control.height() / 2 * scale)).name()

        for control in (target, session):
            self.assertTrue(control.isVisible())
            self.assertTrue(control.isEnabled())
            self.assertGreaterEqual(control.height(), dialog.send_button.height() - 2)
            self.assertGreaterEqual(control.width(), control.fontMetrics().horizontalAdvance(control.text()) + 30)
        self.assertEqual(background(target), V13_PALETTE.hover_background.lower())
        self.assertEqual(background(session), V13_PALETTE.surface.lower())

        submitted = []
        dialog.action_requested.connect(lambda op, args: submitted.append((op, args)))
        # InstantPopup opens the entire button, not just its indicator.
        for control in (target, session):
            opened = []
            def close_popup():
                opened.append(self.app.activePopupWidget() is control.menu())
                control.menu().hide()
            QTimer.singleShot(0, close_popup)
            QTest.mouseClick(control, Qt.LeftButton, pos=QPoint(12, control.height() // 2))
            self.assertEqual(opened, [True])
        self.assertEqual(submitted, [])
        self.assertEqual([item.isChecked() for item in target.menu().actions()], [True, False, False])
        target.menu().actions()[1].trigger()
        self.assertEqual(submitted.pop(), ('ai_chat_targets', ('fixture', (1, 3))))

        dialog.show_view(replace(view, selected_targets=(1, 3, 7)))
        dialog.resize(900, 650)
        QTest.qWait(30)
        self.assertEqual(target.text(), '当前目标：DUT01、DUT03、DUT07')
        self.assertGreaterEqual(target.width(), target.fontMetrics().horizontalAdvance(target.text()) + 30)
        self.assertLess(target.geometry().right(), dialog.permission_choice.geometry().left())
        dialog.resize(1320, 720)
        QTest.qWait(30)
        dialog.set_busy(True)
        for control in (target, session):
            self.assertFalse(control.isEnabled())
            self.assertEqual(background(control), V13_PALETTE.background.lower())
        dialog.set_busy(False)
        dialog.show_view(view)
        dialog.configure_workspace_panel()
        QTest.qWait(30)
        self.assertNotIn('目标项目', [btn.text() for btn in dialog.findChildren(QPushButton)])
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'ai-chat-menu-buttons.png')))
        dialog.close()

    def test_qt_chat_keeps_typing_focus_after_send(self):
        from dataclasses import replace
        from PySide6.QtWidgets import QDialog, QLineEdit, QVBoxLayout
        from src.models.qt_ai_chat import ChatSessionView, ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog
        from src.ui.qt.workspace_ai_window import WorkspaceAiWindow

        host = WorkspaceAiWindow(self.window)
        self.addCleanup(host.close)
        project = self.window.projects[0]
        session = ChatSessionView('fixture', '模拟会话', '', 'fixture', '等待')
        view = ChatWorkspaceView((session,), session.identifier, (), writable=True)
        for workspace in (False, True):
            panel_project = replace(project, project_id='', name='工作台') if workspace else project
            dialog = AiChatDialog(panel_project, host)
            host.add_panel(dialog)
            dialog.configure_workspace_panel()
            dialog.show_view(view)
            dialog.set_busy(False)
            host.activate(dialog)
            self.app.setActiveWindow(host)
            sent = []

            def submit(operation, args):
                sent.append((operation, args))
                dialog.set_busy(True)

            dialog.action_requested.connect(submit)
            for trigger in ('mouse', 'enter'):
                with self.subTest(workspace=workspace, trigger=trigger):
                    sent.clear()
                    dialog.composer.setPlainText('first')
                    dialog.composer.setFocus()
                    if trigger == 'mouse':
                        QTest.mouseClick(dialog.send_button, Qt.LeftButton)
                    else:
                        QTest.keyClick(self.app.focusWidget(), Qt.Key_Return)
                    self.assertTrue(dialog.busy)
                    self.assertTrue(dialog.composer.hasFocus())
                    QTest.keyClicks(self.app.focusWidget(), 'x')
                    QTest.keyClick(self.app.focusWidget(), Qt.Key_Return, Qt.AltModifier)
                    QTest.keyClick(self.app.focusWidget(), Qt.Key_Return)
                    self.assertEqual(dialog.composer.toPlainText(), 'first')
                    dialog.set_busy(False)
                    dialog.acknowledge_input(session.identifier, 'first')
                    dialog.show_view(replace(view, running=True))
                    QTest.keyClicks(self.app.focusWidget(), 'next')
                    dialog.show_view(view)
                    self.assertEqual(dialog.composer.toPlainText(), 'next')
                    self.assertEqual(sent, [('ai_chat_send', (session.identifier, 'first'))])

            QTest.mouseClick(dialog.send_button, Qt.LeftButton)
            QTest.mouseClick(dialog.transcript.viewport(), Qt.LeftButton)
            dialog.set_busy(False)
            dialog.acknowledge_input(session.identifier, 'next')
            dialog.show_view(view)
            self.assertTrue(dialog.transcript.hasFocus())

            dialog.composer.setPlainText('third')
            QTest.mouseClick(dialog.send_button, Qt.LeftButton)
            prompt = QDialog(host)
            field = QLineEdit()
            QVBoxLayout(prompt).addWidget(field)
            prompt.open()
            self.app.setActiveWindow(prompt)
            field.setFocus()
            dialog.set_busy(False)
            dialog.show_view(view)
            self.assertIs(self.app.activeModalWidget(), prompt)
            self.assertTrue(field.hasFocus())
            prompt.reject()

            self.app.setActiveWindow(host)
            QTest.mouseClick(dialog.send_button, Qt.LeftButton)
            self.app.setActiveWindow(self.window)
            dialog.set_busy(False)
            dialog.show_view(view)
            self.assertIs(self.app.activeWindow(), self.window)

        # A reply can move the same conversation between its project and workspace panels.
        host.activate(dialog)
        self.app.setActiveWindow(host)
        dialog.composer.setPlainText('handoff')
        QTest.mouseClick(dialog.send_button, Qt.LeftButton)
        target = host.stack.widget(0)
        host.activate(target, reveal=False)
        dialog.set_busy(False)
        dialog.acknowledge_input(session.identifier, 'handoff')
        self.assertTrue(target.composer.hasFocus())
        target.composer.clear()
        QTest.keyClicks(self.app.focusWidget(), 'followup')
        self.assertEqual(target.composer.toPlainText(), 'followup')

    def test_qt_chat_formats_markdown_preserves_selection_and_uses_original_shortcuts(self):
        from dataclasses import replace
        from PySide6.QtGui import QFont, QTextCursor
        from src.models.qt_ai_chat import ChatMessageView, ChatSessionView, ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog

        dialog = AiChatDialog(self.window.projects[0], self.window)
        session = ChatSessionView('fixture', '合成排查', '普通问答', '合成模型', '等待')
        stamp = '2026-11-20T23:58:00'
        markdown = ('# 诊断标题\n**保留强调**与 `vlan107`\n- 列表示例\n'
                    '```text\n  合成代码 **保持原样**\n```\n[外部地址](https://example.test)\n<img src="local.png">')
        messages = (
            ChatMessageView('user', '最早保留选区 **用户原文**', stamp, 'text'),
            ChatMessageView('assistant', markdown, stamp, 'text'),
            *(ChatMessageView('user', f'合成历史行 {n}', stamp, 'text') for n in range(36)),
        )
        state = ChatMessageView('system', '当前会话状态', stamp, 'text')
        view = ChatWorkspaceView((session,), 'fixture', messages + (state,), writable=True, latest_status=state)
        dialog.show_view(view)
        dialog.set_busy(False)
        dialog.show()
        QTest.qWait(30)
        transcript = dialog.transcript
        shown = transcript.toPlainText()
        self.assertIn('诊断标题', shown)
        self.assertNotIn('# 诊断标题', shown)
        self.assertIn('**用户原文**', shown)
        self.assertIn('  合成代码 **保持原样**', shown)
        self.assertIn('[外部地址](https://example.test)', shown)
        self.assertIn('<img src="local.png">', shown)
        self.assertNotIn('当前会话状态', shown)
        self.assertIn('当前会话状态', dialog.latest_status.text())
        document = transcript.document()
        self.assertEqual(document.find('保留强调').charFormat().fontWeight(), QFont.Weight.Bold)
        self.assertIn('Consolas', document.find('vlan107').charFormat().fontFamilies())
        self.assertFalse(document.find('外部地址').charFormat().isAnchor())
        selected = document.find('最早保留选区')
        transcript.setTextCursor(selected)
        scroll = transcript.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 3)
        position = scroll.value()
        self.assertGreater(position, 0)
        delta = []
        document.contentsChange.connect(lambda start, *_: delta.append(start))
        updated_state = replace(state, text='只更新当前状态')
        dialog.show_view(replace(view, latest_status=updated_state))
        self.assertFalse(delta)
        for draft in ('```text\n未关闭', '```text\n已关闭的流式代码\n```'):
            dialog.show_view(replace(view, draft=draft, running=True, latest_status=updated_state))
            self.assertEqual(transcript.textCursor().selectedText(), '最早保留选区')
            self.assertEqual(scroll.value(), position)
        self.assertFalse('```' in transcript.toPlainText())
        self.assertTrue(delta and min(delta) >= selected.selectionEnd())
        final = ChatMessageView('assistant', '最终 **合成结论**', stamp, 'text')
        dialog.show_view(replace(view, messages=view.messages + (final,), latest_status=updated_state))
        self.assertEqual(transcript.textCursor().selectedText(), '最早保留选区')
        self.assertNotIn('流式代码', transcript.toPlainText())
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            scroll.setValue(0)
            self.assertTrue(dialog.grab().save(str(Path(output) / 'ai-chat-formatted-transcript.png')))

        actions = []
        dialog.action_requested.connect(lambda operation, args: actions.append((operation, args)))
        dialog.composer.setPlainText('第一行')
        dialog.composer.moveCursor(QTextCursor.MoveOperation.End)
        QTest.keyClick(dialog.composer, Qt.Key.Key_Return, Qt.KeyboardModifier.AltModifier)
        dialog.composer.insertPlainText('第二行')
        self.assertFalse(actions)
        self.assertTrue(dialog.send_button.isEnabled())
        QTest.keyClick(dialog.composer, Qt.Key.Key_Return)
        QTest.keyClick(dialog.composer, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(actions, [('ai_chat_send', ('fixture', '第一行\n第二行'))] * 2)
        dialog.show_view(replace(view, business_input_token='fixture-ticket'))
        dialog.composer.setPlainText('密码=private-fixture')
        QTest.keyClick(dialog.composer, Qt.Key.Key_Return)
        submitted = actions[-1][1][1]
        self.assertEqual(submitted, '/补参 fixture-ticket 密码=private-fixture')
        dialog.begin_send_preview(1, 'fixture', submitted)
        self.assertNotIn('private-fixture', transcript.toPlainText())
        dialog.acknowledge_input('fixture', submitted)
        self.assertEqual(dialog.composer.toPlainText(), '')
        dialog.track_reply((view.selected, submitted), replace(view, running=True))
        self.assertNotIn('fixture', dialog.pending_inputs)
        from qt_agent_input_probe import check_password_prompt
        check_password_prompt(self, dialog, view, actions)
        dialog.close()

    def test_qt_report_and_chat_share_reply_formatting(self):
        from dataclasses import replace
        from PySide6.QtGui import QFont
        from src.models.qt_ai_chat import ChatMessageView, ChatSessionView, ChatWorkspaceView
        from src.models.qt_ai_reports import ReportDetail, ReportRow, ReportView
        from src.ui.qt.ai_chat_dialog import AiChatDialog
        from src.ui.qt.ai_report_dialog import AiReportDialog

        project = self.window.projects[0]
        report = AiReportDialog(project, self.window)
        chat = AiChatDialog(project, self.window)
        self.addCleanup(report.close)
        self.addCleanup(chat.close)
        markdown = ('# DUT01 诊断报告\n\n### 1. 已观察事实\n**事实 A**　设备返回了命令输出。\n'
                    '- 检查状态为 `retry`，当前记录为 `attempt=0:4`。\n  - 核对回显的结束标记。\n\n'
                    '### 2. 回显节选\n```text\n  ONU State: O2\n\t**日志原文**\n```')
        evidence = '## 原始日志\n\t**字段**  `retry`\nC:\\logs\\_raw.log'
        row = ReportRow('sample', 'DUT01 命令回显检查', '2026-12-10 10:15:00', '1', '', '', '完成', False)
        detail = ReportDetail(row.identifier, markdown, evidence, 'r1')
        report.show_view(ReportView((row,), detail))
        stamp = row.created
        session = ChatSessionView('chat', 'DUT01 命令回显检查', '普通问答', '测试模型', '可继续')
        messages = (ChatMessageView('user', 'DUT01 为什么重试？', stamp, 'text'),
                    ChatMessageView('assistant', markdown, stamp, 'text'))
        chat.show_view(ChatWorkspaceView((session,), 'chat', messages, writable=True))
        chat.set_busy(False)
        report.show()
        chat.show()
        QTest.qWait(50)
        for editor in (report.analysis, chat.transcript):
            document = editor.document()
            self.assertTrue(editor.isReadOnly())
            self.assertNotIn('###', editor.toPlainText())
            self.assertEqual(document.find('1. 已观察事实').charFormat().fontWeight(), QFont.Weight.Bold)
            self.assertEqual(document.find('事实 A').charFormat().fontWeight(), QFont.Weight.Bold)
            self.assertIn('Consolas', document.find('attempt=0:4').charFormat().fontFamilies())
            self.assertIn('  ONU State: O2\n\t**日志原文**', editor.toPlainText())
            self.assertGreater(document.find('核对回显').blockFormat().leftMargin(),
                               document.find('检查状态').blockFormat().leftMargin())
        self.assertTrue(chat.transcript.toPlainText().endswith(report.analysis.toPlainText()))
        self.assertTrue(report.analysis.toPlainText().startswith('DUT01 诊断报告'))
        report.evidence.selectAll()
        self.assertEqual(report.evidence.textCursor().selection().toPlainText(), evidence)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            for widget, name in ((report, 'diagnostic-report'), (chat, 'ai-chat')):
                self.assertTrue(widget.grab().save(str(Path(output) / (name + '.png'))))

        original_points = self.app.dutpilot_base_points
        with patch.object(self.app, 'dutpilot_column_widths', None, create=True):
            try:
                apply_theme(self.app, 12)
                for editor in (report.analysis, chat.transcript):
                    title = editor.document().find('1. 已观察事实').charFormat()
                    self.assertAlmostEqual(title.fontPointSize(), 11 * 12 / 9, places=2)
                    self.assertIn('Consolas', editor.document().find('retry').charFormat().fontFamilies())
            finally:
                apply_theme(self.app, original_points)

        long_text = ('已观察事实：\n```text\n原因假设\n```\n' + '返回字段' * 100 + '\n等待下一轮\n' * 60)
        long_detail = replace(detail, analysis=long_text, revision='r2')
        report.resize(620, 360)
        report.show_detail(long_detail)
        QTest.qWait(30)
        editor = report.analysis
        self.assertEqual(editor.document().find('已观察事实：').charFormat().fontWeight(), QFont.Weight.Bold)
        self.assertNotEqual(editor.document().find('原因假设').charFormat().fontWeight(), QFont.Weight.Bold)
        self.assertEqual(editor.horizontalScrollBar().maximum(), 0)
        editor.setTextCursor(editor.document().find('等待下一轮'))
        scroll = editor.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 2)
        offset = scroll.value()
        self.assertGreater(offset, 0)
        for refreshed in (long_detail, replace(long_detail, analysis=long_text + '结束', revision='r3')):
            report.show_detail(refreshed)
            self.assertEqual(editor.textCursor().selectedText(), '等待下一轮')
            self.assertEqual(scroll.value(), offset)
        report.show_detail(replace(long_detail, identifier='another'))
        self.assertEqual(scroll.value(), 0)
        self.assertFalse(editor.textCursor().hasSelection())
        report.show_detail(None)
        self.assertEqual(editor.toPlainText(), '')

        from src.models.qt_ai_chat import ReportSupplement
        ticket = ReportSupplement('chat', row.identifier, 'fixture-turn')
        running = replace(chat.view, source_report=row.identifier, history_analysis=True, running=True)
        actions = []
        chat.action_requested.connect(lambda operation, args: actions.append((operation, args)))
        chat.show_view(running)
        chat.composer.setPlainText('补充现场时间')
        self.assertFalse(chat.send_button.isVisible())
        chat.show_view(replace(running, report_supplement=ticket))
        self.app.processEvents()
        self.assertTrue(chat.send_button.isVisible() and chat.send_button.isEnabled())
        self.assertTrue(chat.stop_button.isVisible() and chat.stop_button.isEnabled())
        chat.send_button.click()
        self.assertEqual(actions, [('ai_chat_send', ('chat', '补充现场时间', ticket))])

    def test_qt_reading_summary_and_tables_survive_streaming_and_resize(self):
        from dataclasses import replace
        from src.ui.qt.theme import V13_PALETTE
        from PySide6.QtGui import QFont
        from src.models.qt_ai_chat import ChatMessageView, ChatSessionView, ChatWorkspaceView
        from src.models.qt_ai_reports import ReportDetail, ReportRow, ReportView
        from src.services.qt_ai_reports import report_reading
        from src.ui.qt.ai_chat_dialog import AiChatDialog
        from src.ui.qt.ai_report_dialog import AiReportDialog

        project = self.window.projects[0]
        report = AiReportDialog(project, self.window)
        chat = AiChatDialog(project, self.window)
        self.addCleanup(report.close)
        self.addCleanup(chat.close)
        row = ReportRow('fixture', 'DUT03 · PON 注册检测异常', '2026-12-13 14:32:16', '3', '', '', '完成', False)
        table = ('| 检查项 | 期望 | 实测 |\n| --- | --- | --- |\n'
                 '| 设备登录 | 成功 | 成功 |\n| PON 状态 | `O5` | **O2** |\n| 光功率 | — | 未采集 |')
        payload = dict(channel=3, status='完成', report=(
            'DUT03 · 诊断报告\n\n诊断结论：第 128 轮 PON 注册检测失败，根因待核实。\n'
            '关键依据：连续 3 次回显均为 `O2`，期望为 `O5`。[E1]\n'
            '优先检查：核对故障时刻的接收光功率。\n\n## 已观察事实\n' + table +
            '\n\n## 原因假设\n缺少同期光功率和注册记录，暂时无法区分光链路异常和注册条件未满足。'
            '\n## 建议检查步骤\n1. 对照上一轮正常注册时的光功率。\n2. 核对 OLT 侧同期注册记录。'
            '\n\n本地恢复状态：无临时修改'))
        detail = ReportDetail(row.identifier, payload['report'], '保留原文', '1', reading=report_reading(payload))
        report.show_view(ReportView((row,), detail))
        session = ChatSessionView('chat', 'DUT03 注册情况', '普通问答', '测试模型', '可继续')
        answer = ('DUT03 本轮没有达到预期的 O5 状态。\n\n'
                  '设备有回显，连续 3 次查询都返回 `O2`。\n\n' + table +
                  '\n\n**建议先核对**故障时刻的接收光功率，再查看 OLT 侧注册记录。')
        messages = (ChatMessageView('user', 'DUT03 为什么失败了？', row.created, 'text'),
                    ChatMessageView('assistant', answer, row.created, 'text'))
        chat.show_view(ChatWorkspaceView((session,), 'chat', messages, writable=True))
        chat.set_busy(False)
        report.show()
        chat.show()
        QTest.qWait(60)
        transcript = chat.transcript
        self.assertEqual(transcript.document().find('本轮没有').charFormat().fontWeight(), QFont.Weight.Bold)
        self.assertLess(report.analysis.toPlainText().index('优先检查'), report.analysis.toPlainText().index('已观察事实'))
        summary = report.analysis.document().find('AI 判断').currentTable()
        self.assertEqual(summary.cellAt(0, 0).format().background().color().name(),
                         V13_PALETTE.hover_background.lower())
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            for widget, name in ((report, 'summary'), (chat, 'direct-answer')):
                self.assertTrue(widget.grab().save(str(Path(output) / (name + '.png'))))
        points = self.app.dutpilot_base_points
        try:
            report.resize(640, 420)
            chat.resize(720, 520)
            for size in (9, 10, 12):
                apply_theme(self.app, size)
                QTest.qWait(40)
                for editor in (report.analysis, transcript):
                    self.assertNotIn('| ---', editor.toPlainText())
                    grid = editor.document().find('设备登录').currentTable()
                    self.assertEqual((grid.rows(), grid.columns()), (4, 3))
                    self.assertEqual(editor.horizontalScrollBar().maximum(), 0)
                    self.assertTrue(editor.document().find('优先检查' if editor is report.analysis else '建议先核对').hasSelection())
            transcript.setTextCursor(transcript.document().find('设备登录'))
            for draft in (table, table + '\n部分回复', '| 未闭合', ''):
                transcript.show_messages('chat', messages, draft)
                self.assertEqual(transcript.textCursor().selectedText(), '设备登录')
                self.assertEqual(transcript.toPlainText().count('设备登录'), 2 if draft.startswith(table) else 1)
            report.analysis.setTextCursor(report.analysis.document().find('连续 3 次'))
            report.show_detail(replace(detail, revision='2'))
            self.assertEqual(report.analysis.textCursor().selectedText(), '连续 3 次')
            report.show_detail(replace(detail, reading=replace(detail.reading, recovery='恢复待完成')))
            self.assertIn('恢复待完成', report.analysis.toPlainText())
            wiring = '接线预览\nDUT03\tCOM3\tCH03'
            transcript.show_messages('wiring', (ChatMessageView('assistant', wiring, row.created, 'wiring_draft'),), '')
            self.assertIn(wiring, transcript.toPlainText())
            self.assertTrue(transcript.document().find('COM3').blockFormat().tabPositions())
        finally:
            apply_theme(self.app, points)

    def test_qt_session_list_distinguishes_threads_and_preserves_selection_on_refresh(self):
        from dataclasses import replace
        from PySide6.QtGui import QColor
        from src.models.qt_ai_chat import ChatSessionView, ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog, SESSION_ROW_ROLE, session_list_parts
        from src.ui.qt.theme import V13_PALETTE

        dialog = AiChatDialog(self.window.projects[0], self.window)
        self.addCleanup(dialog.close)
        stamp = '2026-11-29T12:19:55+08:00'
        first = ChatSessionView('s0', '查询 DUT01 软件版本' * 12, 'DUT01', 'deepseek-flash', '可继续',
                                created=stamp, job_label='DUT01 · 查询版本 · 已完成')
        second = replace(first, identifier='s1', title='另外的排查', target='DUT02', engine='zcode',
                         job_label='', status='失败，可继续')
        blank = replace(first, identifier='s2', title='新会话', target='普通问答', job_label='')
        waiting = replace(first, identifier='s3', job_label='DUT01 · 固件升级', list_status='等待固件适配确认')
        rows = (first, second, blank, waiting, *(replace(blank, identifier=f's{i}') for i in range(4, 24)))
        view = ChatWorkspaceView(rows, 's0', (), writable=True)
        dialog.show_view(view)
        dialog.resize(1000, 620)
        dialog.show()
        QTest.qWait(50)
        listing = dialog.sessions
        self.assertEqual(session_list_parts(first), ('DUT01 · 查询版本', '已完成', '原生 · deepseek-flash'))
        self.assertEqual(session_list_parts(second), ('DUT02', '失败，可继续', 'ZCode · deepseek-flash'))
        self.assertEqual(session_list_parts(blank)[1], '可继续')
        self.assertEqual(session_list_parts(replace(first, busy=True))[1], '处理中')
        self.assertEqual(session_list_parts(replace(blank, busy=True, status='等待操作员批准'))[1], '等待操作员批准')
        self.assertEqual(session_list_parts(waiting)[:2], ('DUT01 · 固件升级', '等待固件适配确认'))
        self.assertIn(waiting.list_status, listing.item(3).toolTip())
        self.assertIn(waiting.list_status, listing.item(3).text())
        item = listing.item(0)
        self.assertEqual(item.data(SESSION_ROW_ROLE), first)
        self.assertIn(first.title, item.toolTip())
        self.assertIn('2026-11-29 12:19:55', item.toolTip())
        self.assertIn('原生 Agent', item.toolTip())
        self.assertEqual(listing.currentItem().data(Qt.ItemDataRole.UserRole), 's0')
        area = listing.visualItemRect(item)
        self.assertGreater(area.height(), listing.fontMetrics().height() * 3)
        self.assertGreater(area.width(), 100)
        image = listing.viewport().grab().toImage()
        for i, color in [(0, V13_PALETTE.success.symbol), (1, V13_PALETTE.error.symbol), (3, V13_PALETTE.warning.symbol)]:
            listing.scrollToItem(listing.item(i))
            QTest.qWait(20)
            bounds = listing.visualItemRect(listing.item(i)).intersected(listing.viewport().rect())
            pixels = listing.viewport().grab().toImage()
            scale = pixels.devicePixelRatio()
            self.assertTrue(any(pixels.pixelColor(int(x * scale), int(y * scale)).name() == QColor(color).name()
                                for x in range(bounds.left(), bounds.right())
                                for y in range(bounds.top(), bounds.bottom())), (i, bounds, color))
        self.assertGreater(area.width() - listing.fontMetrics().horizontalAdvance(waiting.list_status), 30)
        self.assertIn(QColor(V13_PALETTE.brand).name(),
                      [image.pixelColor(int((area.x() + x) * image.devicePixelRatio()),
                                        int((area.y() + area.height() // 2) * image.devicePixelRatio())).name()
                       for x in range(2, 7)])
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(listing.grab().save(str(Path(output) / 'ai-session-list.png')))
        scroll = listing.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 2)
        offset = scroll.value()
        self.assertGreater(offset, 0)
        refreshed = (replace(first, busy=True), *rows[1:])
        dialog.show_view(replace(view, sessions=refreshed))
        QTest.qWait(30)
        self.assertEqual(listing.currentItem().data(Qt.ItemDataRole.UserRole), 's0')
        self.assertEqual(scroll.value(), offset)
        self.assertEqual(listing.horizontalScrollBar().maximum(), 0)
        self.assertEqual(listing.item(0).data(SESSION_ROW_ROLE).busy, True)

    def test_qt_chat_wait_indicator_tracks_only_current_turn(self):
        from dataclasses import replace
        from src.models.qt_ai_chat import ChatActivityView, ChatMessageView, ChatSessionView, ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog

        dialog = AiChatDialog(self.window.projects[0], self.window)
        self.addCleanup(dialog.close)
        row = ChatSessionView('a', '会话甲', '普通问答', '模拟模型', '可继续')
        history = tuple(ChatMessageView('assistant', f'历史 {i}', '', 'text') for i in range(40))
        view = ChatWorkspaceView((row,), 'a', history, writable=True, ordinary_chat=True)
        dialog.show_view(view)
        dialog.show()
        transcript = dialog.transcript
        label = transcript.wait_label
        question = '这次请求'
        dialog.begin_send_preview(7, 'a', question)
        self.assertEqual(label.text(), '正在思考')
        self.assertEqual(transcript.toPlainText().count(question), 1)
        self.assertNotIn(question, str(dialog.view.messages))
        QTest.qWait(50)
        self.assertTrue(label.isVisible())
        self.assertTrue(transcript.viewport().rect().contains(label.geometry()), label.geometry())
        selected = transcript.document().find(question)
        transcript.setTextCursor(selected)
        transcript.follow_latest()
        changes = []
        transcript.document().contentsChange.connect(lambda *args: changes.append(args))
        from PySide6.QtTest import QSignalSpy
        self.assertTrue(QSignalSpy(label.timer.timeout).wait(900))
        self.assertFalse(changes)
        self.assertEqual(transcript.textCursor().selectedText(), question)
        scroll = transcript.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 3)
        position = scroll.value()
        self.assertTrue(label.isHidden())
        self.assertFalse(label.timer.isActive())
        QTest.qWait(350)
        self.assertEqual(scroll.value(), position)
        self.assertNotIn('正在思考', transcript.toPlainText())
        dialog.finish_send_preview(6)  # late completion from a different request
        self.assertEqual(label.text(), '正在思考')
        other = replace(view, selected='b', sessions=(replace(row, identifier='b'),), messages=())
        dialog.show_view(other)
        self.assertTrue(label.isHidden())
        self.assertNotIn(question, transcript.toPlainText())
        dialog.show_view(view)
        self.assertEqual(transcript.toPlainText().count(question), 1)
        dialog.finish_send_preview(7)
        self.assertTrue(label.isHidden())
        user = ChatMessageView('user', question, '', 'text')
        routing = ChatActivityView('a', 'conversation', '', 'running')
        active = replace(view, messages=history + (user,), running=True, activity=routing, routing=True)
        dialog.show_view(active)
        self.assertEqual(label.text(), '正在识别目标')
        self.assertEqual(transcript.toPlainText().count(question), 1)
        model = replace(active, routing=False, activity=ChatActivityView('a', 'model_reply', 'r', 'running'))
        dialog.show_view(model)
        self.assertEqual(label.text(), '正在思考')
        old = replace(view, sessions=(replace(row, status='等待你回复'),))
        workspace = replace(model, selected='root', workspace_turn=('root', 'r'), workspace_project_id='project',
                            workspace_links=(('project', 'a', 'root'),))
        dialog.show_view(workspace.project_reply('project', old))
        self.assertEqual(label.text(), '正在思考')
        self.assertIn('正在思考', dialog.status.text())
        dialog.show_view(workspace.project_reply('another-project', old))
        self.assertTrue(label.isHidden())
        blocked = replace(old, sessions=(replace(row, list_status='等待通道授权'),))
        self.assertIs(workspace.project_reply('project', blocked), blocked)
        for state in (replace(model, draft='第一段正文'), replace(model, page_cursor=42),
                      replace(model, activity=replace(model.activity, state='cancelling')),
                      replace(model, sessions=(replace(row, busy=True, status='等待操作员批准'),)),
                      replace(model, activity=replace(model.activity, state='failed'), running=False)):
            dialog.show_view(state)
            self.assertTrue(label.isHidden())
            self.assertFalse(label.timer.isActive())
        final = replace(view, messages=history + (user, ChatMessageView('assistant', '完整回复', '', 'text')))
        dialog.show_view(final)
        self.assertTrue(label.isHidden())
        self.assertEqual(transcript.toPlainText().count(question), 1)
        dialog.set_local_evidence_pending(True)
        dialog.show_local_evidence('核对观测', '已受理', ChatActivityView('a', 'local_evidence', '9', 'accepted'))
        self.assertEqual(label.text(), '正在查询本地记录')
        dialog.set_local_evidence_pending(False)
        dialog.show_local_evidence('核对观测', '已取消', ChatActivityView('a', 'local_evidence', '9', 'cancelled'))
        self.assertTrue(label.isHidden())

    def test_qt_chat_follows_latest_without_interrupting_history_reading(self):
        from dataclasses import replace
        from PySide6.QtCore import QPoint, QPointF
        from PySide6.QtGui import QWheelEvent
        from PySide6.QtWidgets import QAbstractButton, QAbstractSlider
        from src.models.qt_ai_chat import ChatMessageView, ChatSessionView, ChatWorkspaceView
        from src.ui.qt.ai_chat_dialog import AiChatDialog

        dialog = AiChatDialog(self.window.projects[0], self.window)
        self.addCleanup(dialog.close)
        session = ChatSessionView('fixture', '滚动定位', '普通问答', '合成模型', '等待')
        stamp = '2026-11-29T23:05:00'
        messages = tuple(ChatMessageView('assistant', f'历史消息 {n}\n' + '合成换行内容\n' * 6,
                                         stamp, 'text') for n in range(36))
        view = ChatWorkspaceView((session,), 'fixture', messages, writable=True, next_cursor=42)
        dialog.show_view(view)
        dialog.set_busy(False)
        dialog.show()
        scroll = dialog.transcript.verticalScrollBar()
        buttons = {button.text() for button in dialog.findChildren(QAbstractButton)}
        self.assertTrue({'更早消息', '最新消息'}.isdisjoint(buttons))
        body = dialog.conversation.layout()
        self.assertEqual(body.indexOf(dialog.transcript), body.indexOf(dialog.latest_status) + 1)

        def bottom():
            QTest.qWait(30)
            self.assertGreater(scroll.maximum(), 0)
            self.assertEqual(scroll.value(), scroll.maximum())

        def up():
            scroll.triggerAction(QAbstractSlider.SliderAction.SliderPageStepSub)
            self.assertLess(scroll.value(), scroll.maximum())
            return scroll.value()

        bottom()
        # Repeated long draft reflows and viewport size changes may expand the
        # scrollbar range after show_view/resizeEvent has returned.
        pending = ChatMessageView('assistant', 'DUT01 正在等待设备请求固件', stamp, 'native_job:fixture')
        dialog.show_view(replace(view, messages=messages + (pending,)))
        self.assertIn(pending.text, dialog.transcript.toPlainText())
        transferring = replace(pending, text='DUT01 正在传输固件')
        dialog.show_view(replace(view, messages=messages + (transferring,)))
        self.assertNotIn(pending.text, dialog.transcript.toPlainText())
        self.assertEqual(dialog.transcript.toPlainText().count(transferring.text), 1)
        for draft in ('生成中\n' * 20, '继续生成\n' * 75):
            dialog.show_view(replace(view, draft=draft, running=True))
            bottom()
        dialog.resize(dialog.width() - 100, dialog.height() - 80)
        bottom()
        # A real wheel gesture must win over an already queued layout follow.
        dialog.show_view(replace(view, draft='继续生成\n' * 76, running=True))
        viewport = dialog.transcript.viewport()
        point = viewport.rect().center()
        wheel = QWheelEvent(QPointF(point), QPointF(viewport.mapToGlobal(point)), QPoint(), QPoint(0, 120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.ScrollUpdate, False)
        self.app.sendEvent(viewport, wheel)
        position = scroll.value()
        self.assertLess(position, scroll.maximum())
        final = replace(view, messages=messages + (ChatMessageView('assistant', '最终回复\n' * 80, stamp, 'text'),))
        dialog.show_view(replace(view, draft='仍然生成\n' * 100, running=True))
        QTest.qWait(30)
        self.assertEqual(scroll.value(), position)
        dialog.show_view(final)
        QTest.qWait(30)
        self.assertEqual(scroll.value(), position)

        actions = []
        dialog.action_requested.connect(lambda operation, args: actions.append((operation, args)))
        page_text = dialog.transcript.toPlainText()
        scroll.triggerAction(QAbstractSlider.SliderAction.SliderToMinimum)
        dialog.show_view(replace(final, context='仅状态刷新'))
        QTest.qWait(30)
        self.assertEqual(scroll.value(), 0)
        self.assertEqual(dialog.transcript.toPlainText(), page_text)
        self.assertEqual(actions, [])
        scroll.triggerAction(QAbstractSlider.SliderAction.SliderToMaximum)
        bottom()
        dialog.show_view(replace(final, draft='新回复\n' * 120, running=True))
        bottom()

        dialog.show_view(final)
        bottom()

        up()
        dialog.composer.setPlainText('新问题')
        QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
        self.assertEqual(actions[-1], ('ai_chat_send', ('fixture', '新问题')))
        bottom()
        up()
        other = replace(session, identifier='other')
        dialog.show_view(replace(view, sessions=(session, other), selected='other'))
        bottom()

    def test_live_logs_apply_batches_at_capacity_without_rebuilding_document(self):
        panel = self.window.logs
        panel.clear_display()
        panel.set_export_enabled(True)
        panel.set_scope('project-a', '合成项目', 'job-a', (7,))
        panel.scope.setCurrentIndex(panel.scope.findData(7))
        initial = tuple(
            LogView('09:10:11', 'INFO', 'project-a', '合成项目', f'批量记录 {number:04d}', 'job-a', 7)
            for number in range(panel.MAX_LINES)
        )
        panel.append_batch(initial)
        scroll = panel.text.verticalScrollBar()
        panel.auto_scroll.setChecked(False)
        scroll.setValue(scroll.maximum() // 2)
        previous_position = scroll.value()
        self.assertGreater(previous_position, 0)
        self.assertEqual(panel.text.document().blockCount(), panel.MAX_LINES)
        hidden = LogView('09:10:12', 'INFO', 'project-b', '其它项目', '不可见', 'job-a', 7)
        multiline = LogView('09:10:12', 'ERROR', 'project-a', '合成项目',
                            '新异常 😀\r\n第二行', 'job-a', 7)
        tail = LogView('09:10:12', 'INFO', 'project-a', '合成项目', '最新通道记录', 'job-a', 7)

        with patch.object(panel.text, 'setPlainText', wraps=panel.text.setPlainText) as rebuild:
            panel.append_batch((hidden, multiline, tail))
            rebuild.assert_not_called()
        visible = panel.text.toPlainText()
        self.assertEqual(scroll.value(), previous_position)
        self.assertEqual(visible.count('\n') + 1, panel.MAX_LINES - 1)
        self.assertIn('批量记录 0004', visible.split('\n', 1)[0])
        self.assertIn('新异常 😀\n第二行', visible)
        self.assertTrue(visible.endswith('最新通道记录'))
        self.assertNotIn('不可见', visible)

        exports = []
        panel.export_requested.connect(lambda entries, _description: exports.append(entries))
        panel.request_export()
        self.assertEqual(exports, [initial[4:] + (multiline, tail)])
        with patch.object(panel.text, 'setPlainText', wraps=panel.text.setPlainText) as rebuild:
            for batch in range(32):
                rows = tuple(LogView('09:10:13', 'INFO', 'project-a', '合成项目',
                    f'持续批次 {batch:02d}/{number:02d}', 'job-a', 7) for number in range(20))
                panel.append_batch(rows)
            rebuild.assert_not_called()
        self.assertEqual(panel.text.document().blockCount(), panel.MAX_LINES - 1)
        self.assertIn('批量记录 0644', panel.text.toPlainText().split('\n', 1)[0])
        self.assertTrue(panel.text.toPlainText().endswith('持续批次 31/19'))
        self.assertEqual(scroll.value(), previous_position)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(self.window.grab().save(str(Path(output) / 'live-log-batch-at-capacity.png')))
        panel.level.setCurrentText('ERROR')
        self.assertTrue(panel.text.toPlainText().endswith('新异常 😀\n第二行'))
        panel.auto_scroll.setChecked(True)
        next_error = LogView('09:10:13', 'ERROR', 'project-a', '合成项目', '后续异常', 'job-a', 7)
        panel.append_batch((next_error,))
        self.assertTrue(panel.text.toPlainText().endswith('后续异常'))
        self.assertEqual(scroll.value(), scroll.maximum())
        self.assertEqual(exports[0][-1], tail)
        panel.clear_display()
        self.assertFalse(panel.export_button.isEnabled())
        self.assertEqual(panel.text.toPlainText(), '')

    def test_global_log_filter_pins_project_identity_across_navigation_and_close(self):
        from dataclasses import replace

        first, second = (replace(project, name='同名') for project in self.window.projects[:2])
        self.window.set_projects((first, second))
        panel = self.window.logs
        panel.clear_display()
        panel.set_export_enabled(True)
        rows = (
            LogView('10:00', 'INFO', '', '工作区', '全局记录'),
            LogView('10:01', 'ERROR', first.project_id, '同名', '超时 A'),
            LogView('10:02', 'ERROR', second.project_id, '同名', '超时 B'),
            LogView('10:03', 'INFO', first.project_id, '同名', '已恢复 A'),
            LogView('10:04', 'WARN', 'closed-id', '旧项目', '旧缓冲'),
        )
        panel.append_batch(rows)
        combo = panel.project_filter
        combo.showPopup()
        self.app.processEvents()
        combo.hidePopup()
        self.assertGreater(combo.findData('closed-id'), 0)
        self.assertIn(first.project_id, combo.itemText(combo.findData(first.project_id)))
        combo.setCurrentIndex(combo.findData(''))
        self.assertEqual(tuple(panel._selected), (rows[0],))
        combo.setCurrentIndex(combo.findData(first.project_id))
        self.assertIn(first.project_id, combo.toolTip())
        panel.level.setCurrentText('ERROR')
        panel.search.setText('超时')
        self.assertEqual(tuple(panel._selected), (rows[1],))
        exports = []
        panel.export_requested.connect(lambda entries, description: exports.append((entries, description)))
        panel.request_export()
        self.window.select_project(second.project_id)
        self.assertFalse(combo.isVisible())
        self.assertEqual(tuple(panel._selected), (rows[2],))
        self.window.show_dashboard()
        self.assertTrue(combo.isVisible())
        self.window.set_projects((second,))
        self.assertEqual(tuple(panel._selected), (rows[1],))
        panel.clear_display()
        self.assertEqual(combo.currentData(), first.project_id)
        with patch.object(panel.text, 'setPlainText', wraps=panel.text.setPlainText) as rebuild:
            panel.append_batch((rows[2], rows[1]))
            rebuild.assert_not_called()
        self.assertEqual(tuple(panel._selected), (rows[1],))
        self.assertEqual(exports[0][0], (rows[1],))
        self.assertIn(first.project_id, exports[0][1])

    def test_archive_ids_and_log_project_names_fit_available_width(self):
        from types import SimpleNamespace
        from PySide6.QtWidgets import QStyleOptionComboBox
        from src.ui.qt.archived_logs_dialog import ArchivedLogsDialog
        from src.ui.qt.log_panel import LogPanel

        identifier = 'DDDDDDDD-DDDD-DDDD-DDDD-DDDDDDDDDDDD'
        project = SimpleNamespace(name='路由器双频稳定性测试', project_id=identifier, test_overview={})
        archive = ArchivedLogsDialog(project, self.window, projects=(project,))
        archive.source.setCurrentIndex(archive.source.findData('events'))
        archive.show()
        archive.event_project.setEditText(identifier)
        archive.event_dut.setEditText(identifier)
        for width, same_row in ((1050, True), (590, False), (1050, True)):
            archive.resize(width, 620)
            self.app.processEvents()
            self.assertEqual(archive.event_project.y() == archive.event_dut.y(), same_row)
            for key, box in (('project_id', archive.event_project), ('dut_id', archive.event_dut)):
                self.assertEqual(archive.filters()[key], identifier)
                assert_full_editor_text(self, box.lineEdit())

        panel = LogPanel(global_project_filter=True)
        panel.resize(1080, 300)
        panel.show()
        panel.set_global_projects((project,))
        combo = panel.project_filter
        combo.setCurrentIndex(combo.findData(identifier))
        self.app.processEvents()
        option = QStyleOptionComboBox()
        combo.initStyleOption(option)
        self.assertGreaterEqual(combo._label_width(option), combo.fontMetrics().horizontalAdvance(project.name))
        project.name *= 5
        panel.set_global_projects((project,))
        panel.resize(720, 300)
        self.app.processEvents()
        combo.initStyleOption(option)
        self.assertLess(combo._label_width(option), combo.fontMetrics().horizontalAdvance(project.name))
        self.assertIn(project.name, combo.toolTip())
        self.assertEqual(combo.currentData(), identifier)
        panel.close()
        archive.close()

    def test_overview_metrics_and_filter_follow_project_identity_and_latest_evidence(self):
        from dataclasses import replace

        base = self.window.projects[0]
        busy = replace(base, project_id='a', active_task_count=3, attention_count=2,
                       success_count=7, failure_count=2)
        waiting = replace(base, project_id='b', state='queued', state_text='等待资源',
                          active_task_count=0, observed_active_task_count=2)
        done = replace(base, project_id='c', state='idle', state_text='空闲',
                       overview_state='completed', active_task_count=0)
        uncertain = replace(base, project_id='d', state='unknown', state_text='待核实',
                            unresolved_tasks=True, active_task_count=0,
                            success_count=None, failure_count=None)
        self.window.set_projects((replace(busy, state='completed'), waiting, done, uncertain, busy))
        board = self.window.dashboard
        self.assertEqual(self.window.navigation_model.item(0).rowCount(), 2)
        caption = '共 4 个项目 · 运行中 1 · 需关注 2 · 等待中 1'
        self.assertEqual(board.summary.accessibleName(), caption)
        for key, expected in (('running', {'a'}), ('queued', {'b'}), ('completed', {'c'}),
                              ('attention', {'a', 'd'}), ('unknown', {'d'}), ('active', {'a', 'b'})):
            board.state_filter.setCurrentIndex(board.state_filter.findData(key))
            self.assertEqual(board.summary.accessibleName(), caption)
            for view in (board.table, board.cards):
                model = view.model()
                self.assertEqual({model.index(row, 0).data(Qt.UserRole).project_id
                                  for row in range(model.rowCount())}, expected)
        for row, expected in ((0, ('7', '2')), (3, ('—', '—'))):
            self.assertEqual(tuple(board.model.index(row, col).data() for col in (6, 7)), expected)
        board.clear_project_filter()
        for width in (1480, 850):
            self.window.resize(width, 750)
            self.app.processEvents()
            summary = board.summary
            self.assertTrue(summary.isVisible())
            self.assertGreaterEqual(summary.width(), summary.sizeHint().width())
            self.assertTrue(board.filter_bar.rect().contains(summary.geometry()))
            controls = (board.search, board.state_filter, board.cards_button, board.list_button)
            for control in controls:
                self.assertTrue(board.filter_bar.rect().contains(control.geometry()),
                                (width, board.filter_bar.size(), control, control.geometry()))
                self.assertFalse(control.geometry().intersects(summary.geometry()))
            if width == 850:
                self.assertLess(summary.geometry().bottom(), min(control.y() for control in controls))
            else:
                self.assertLess(summary.geometry().right(), board.search.x())
                self.assertLessEqual(summary.y(), board.search.geometry().center().y())
                self.assertGreaterEqual(summary.geometry().bottom(), board.search.geometry().center().y())

    def test_demo_metrics_keep_task_and_health_distinct(self):
        self.assertEqual(self.window.dashboard.summary.accessibleName(), '共 5 个项目 · 运行中 3 · 需关注 1 · 等待中 1')
        aging = self.window.projects[-1]
        self.assertEqual(aging.state, 'pending')
        self.assertIsNone(aging.progress)
        self.assertFalse(aging.channels)
        self.assertIn('演示', self.window.mode_label.text())
        self.assertFalse(self.window.detail.start_button.isEnabled())
        self.assertFalse(self.window.detail.stop_button.isEnabled())

    def test_round_caption_keeps_batch_tooltip_legible_across_projects(self):
        from dataclasses import replace
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QHelpEvent
        from PySide6.QtWidgets import QToolTip
        from src.ui.qt.typography import scaled

        running = replace(projects()[0], project_type='power_cycle', progress_text='各 DUT 至少完成 68 / 100 轮')
        pending = replace(projects()[1], project_type='power_cycle', progress_text='尚无实时轮次数据',
                          progress=None, run_id='')
        self.window.set_projects((running, pending))
        caption = self.window.detail.progress_text
        self.addCleanup(apply_theme, self.app, self.app.dutpilot_base_points)
        self.addCleanup(QToolTip.hideText)

        def hover(project):
            self.window.select_project(project.project_id)
            self.app.processEvents()
            self.assertTrue(caption.isVisible())
            self.assertEqual(caption.accessibleName(), project.progress_text)
            self.assertEqual(caption.fontInfo().pixelSize(), scaled(30))
            center = caption.rect().center()
            self.app.sendEvent(caption, QHelpEvent(QEvent.Type.ToolTip, center, caption.mapToGlobal(center)))
            QTest.qWait(350)  # Let the native tooltip finish its show/hide animation.

        for points in (9, 12):
            with self.subTest(points=points):
                apply_theme(self.app, points)
                hover(running)
                self.assertEqual(QToolTip.text(), '任务或批次：' + running.run_id)
                tip, = (w for w in self.app.topLevelWidgets() if w.isVisible() and w.windowType() == Qt.ToolTip)
                image = tip.grab().toImage()
                # Exclude the border: a populated tooltip can still render as a solid block.
                inset = round(3 * image.devicePixelRatio())
                levels = [image.pixelColor(x, y).lightness() for y in range(inset, image.height() - inset)
                          for x in range(inset, image.width() - inset)]
                self.assertTrue(levels, tip.size())
                self.assertGreater(max(levels) - min(levels), 120, (min(levels), max(levels)))
                self.assertLess(tip.fontInfo().pixelSize(), caption.fontInfo().pixelSize())
                QToolTip.hideText()
                QTest.qWait(350)
                hover(pending)
                self.assertEqual(caption.toolTip(), '')
                self.assertFalse(QToolTip.isVisible())

    def test_project_status_is_consistent_across_navigation_cards_table_and_detail(self):
        from dataclasses import replace
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QColor, QIcon
        from src.services.power_worker_lifetime import UNVERIFIED
        from src.ui.qt.showcase_components import project_status_style
        from src.ui.qt.theme import V13_PALETTE

        dashboard = self.window.dashboard
        base = replace(projects()[0], name='样机验证项目', channels=(), channel_text='已选 1 通道',
                       progress=None, progress_text='等待原业务进度事件', success_count=None, failure_count=None)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        cases = (
            ('queued', '等待执行', '准备执行', V13_PALETTE.information),
            ('running', '运行中 !', '开关机测试', V13_PALETTE.success),
            ('stopping', '停止中', '开关机测试', V13_PALETTE.warning),
            ('stopped', '已停止', '安全停止完成', V13_PALETTE.neutral),
            ('finishing', '收尾中', '执行完成', V13_PALETTE.information),
            ('completed', '已完成', '执行完成', V13_PALETTE.success),
            ('completed', '已确认手动重启', '执行完成', V13_PALETTE.success),
            ('failed', '部分失败', '执行失败', V13_PALETTE.error),
            ('unchecked', '完成（含未校验）', '执行完成', V13_PALETTE.warning),
            ('unknown', '历史任务待核实', '结果未知', V13_PALETTE.neutral),
            ('recovery_required', '需要恢复确认', '', V13_PALETTE.warning),
            ('stopped', '未执行', '未执行', V13_PALETTE.neutral),
            ('idle', '空闲', '', V13_PALETTE.neutral),
            ('pending', '待接入', '', V13_PALETTE.neutral),
            ('future-state', '来自旧项目的状态', '原业务执行中', V13_PALETTE.neutral),
        )
        for state, caption, stage_text, palette in cases:
            with self.subTest(state=state, caption=caption):
                resume_detail = 'DUT02 · 续跑中' if state == 'running' else ''
                row = replace(base, state=state, state_text=caption, active_task_count=int(state == 'running'),
                              test_type={'failed': '全流程测试', 'unchecked': '挂测前预测试'}.get(state, base.test_type),
                              progress_text=caption, attention_count=int(state in ('failed', 'unknown')),
                              task_stage=stage_text, resume_detail=resume_detail)
                self.window.set_projects((row,))
                self.window.show_dashboard()
                self.app.processEvents()
                group = self.window.navigation_model.item(0 if row.active_task_count else 1)
                item = group.child(0)
                self.assertEqual(item.data(Qt.ItemDataRole.UserRole), row.project_id)
                self.assertIn(caption, item.toolTip())
                idx = dashboard.proxy.index(0, 2)
                self.assertEqual(idx.data(), caption)
                table_icon = idx.data(Qt.ItemDataRole.DecorationRole)
                self.assertFalse(table_icon.isNull())
                self.assertEqual(item.icon().cacheKey(), table_icon.cacheKey())
                style = project_status_style(state)
                self.assertEqual(style.color, palette.symbol)
                if state == 'failed':
                    for mode in (QIcon.Mode.Normal, QIcon.Mode.Selected):
                        symbol = table_icon.pixmap(QSize(48, 48), mode, QIcon.State.On).toImage()
                        colors = {symbol.pixel(x, y) for y in range(symbol.height()) for x in range(symbol.width())}
                        self.assertIn(QColor(style.ink).rgb(), colors)
                        self.assertIn(QColor(style.background).rgb(), colors)
                card_rect = dashboard.cards.visualRect(dashboard.proxy.index(0, 0))
                self.assertTrue(card_rect.isValid())
                card_rect.setHeight(52)
                header = dashboard.cards.viewport().grab(card_rect).toImage()
                sampled = {header.pixel(x, y) for x in range(0, header.width(), 2)
                           for y in range(0, header.height(), 2)}
                self.assertIn(QColor(style.background).rgb(), sampled)
                if output and state == 'failed':
                    self.assertTrue(self.window.grab().save(str(Path(output) / 'project-status-overview.png')))
                self.window.select_project(row.project_id)
                self.assertEqual(self.window.detail.state.text(), caption)
                self.assertEqual(self.window.detail.state.accessibleName(), caption)
                stage = self.window.detail.stage
                self.assertEqual(stage.isHidden(), not stage_text)
                if stage_text:
                    expected = f'当前阶段：{stage_text}'
                    if resume_detail:
                        expected += f' · {resume_detail}'
                    self.assertEqual(stage.text(), expected)
                    # The phase description may contain an error while the task keeps running.
                    # Only the lifecycle badge carries the project colour.
                    palette = V13_PALETTE.neutral
                    self.assertEqual(stage.palette().color(stage.foregroundRole()), QColor(palette.text))
                    image = stage.grab().toImage()
                    middle = image.height() // 2
                    self.assertEqual(image.pixelColor(image.width() - 16, middle), QColor(palette.background))
                    self.assertEqual(image.pixelColor(1, middle), QColor(palette.symbol))
                if output and state == 'unchecked':
                    self.app.processEvents()
                    self.assertTrue(self.window.grab().save(str(Path(output) / 'project-status-unchecked.png')))
        self.window.resize(900, 720)
        self.window.set_projects((replace(base, state='unknown', state_text=UNVERIFIED),))
        self.app.processEvents()
        badge = self.window.detail.state
        self.assertEqual(badge.text(), UNVERIFIED)
        self.assertEqual(badge.toolTip(), UNVERIFIED)
        self.assertEqual(badge.accessibleName(), UNVERIFIED)
        self.assertTrue(self.window.detail.rect().contains(badge.mapTo(self.window.detail, badge.rect().bottomRight())))

    def test_channel_matrix_and_list_share_the_same_snapshots(self):
        from dataclasses import replace
        from PySide6.QtWidgets import QStyle, QStyleOptionButton
        from src.ui.qt.showcase_components import STATUS_STYLES
        from src.ui.qt.theme import V13_PALETTE

        self.window.select_project('demo-a')
        detail = self.window.detail
        before = self.window.projects
        QTest.mouseClick(detail.table_button, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        self.assertEqual(detail.channel_model.channels, detail.channels.channels)
        self.assertEqual(detail.channel_model.rowCount(), 3)
        self.assertEqual([detail.channel_model.index(i, 0).data(Qt.ItemDataRole.UserRole)
                          for i in range(3)], [1, 2, 7])
        self.assertEqual([detail.channel_model.index(i, 0).data() for i in range(3)], ['DUT01', 'DUT02', 'DUT07'])
        table = detail.channel_table
        table.horizontalHeader().sectionClicked.emit(0)
        table.horizontalHeader().sectionClicked.emit(0)
        first = table.indexAt(QPoint(2, 2))
        self.assertEqual(first.data(Qt.ItemDataRole.UserRole), 7)
        with patch.object(detail, 'open_channel') as open_channel:
            table.doubleClicked.emit(first)
            open_channel.assert_called_once_with(7)
        table.horizontalHeader().actions()[0].trigger()
        self.assertEqual(self.window.projects, before)
        self.assertFalse(detail.channel_edit_button.isEnabled())
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for width, height in ((1366, 768), (1000, 700)):
            self.window.resize(width, height)
            self.app.processEvents()
            self.assertEqual(detail.channel_table.horizontalScrollBar().maximum(), 0)
            self.assertLessEqual(detail.channel_table.width(), detail.execution_scroll.viewport().width())
            if output:
                self.assertTrue(self.window.grab().save(str(Path(output) / f'channel-list-{width}.png')))
        QTest.mouseClick(detail.matrix_button, Qt.MouseButton.LeftButton)
        self.assertEqual(detail.channel_modes.currentIndex(), 0)

        project = before[0]
        long_vlan = 'VLAN-设备环境-' + '设备通道' * 12
        idle_channels = tuple(replace(channel, state='unknown', cycle=None, selected=True)
                              for channel in project.channels[:8])
        idle = replace(project, channels=(idle_channels[0],
            replace(idle_channels[1], port=''), replace(idle_channels[2], vlan=''),
            replace(idle_channels[3], vlan='', port=''), replace(idle_channels[4], vlan=long_vlan),
            *idle_channels[5:], *project.channels[8:]))
        self.window.resize(1480, 900)
        self.window.set_projects((idle, *before[1:]))
        QTest.qWait(30)
        self.assertTrue(detail.channels.isVisible())

        def tile_colors(tile):
            pixmap = tile.grab()
            image = pixmap.toImage()
            left = round(pixmap.devicePixelRatio())
            center = image.height() // 2
            return (image.pixelColor(image.width() - 7, center).name(),
                    image.pixelColor(left, center).name())

        self.assertEqual(detail.channels.channels, idle.channels[:8])
        self.assertEqual(detail.channel_model.channels, idle.channels[:8])
        self.assertEqual(len(detail.channels.tiles), 8)
        for index, tile in enumerate(detail.channels.tiles):
            channel = idle.channels[index]
            self.assertTrue(tile.isVisible())
            self.assertEqual(tile.text().splitlines()[:2], [f'DUT{channel.number:02d}  未知', '已选'])
            self.assertEqual(tile_colors(tile), (V13_PALETTE.selected_background.lower(), V13_PALETTE.brand.lower()))
            self.assertEqual(detail.channel_model.index(index, 3).data(), channel.vlan or '未配置')
            self.assertEqual(detail.channel_model.index(index, 4).data(), channel.port or '未配置')
            binding_lines = tile.text().splitlines()[2:]
            if channel.vlan == long_vlan:
                self.assertEqual(len(binding_lines), 1)
                self.assertTrue(binding_lines[0].startswith('VLAN-'))
                self.assertTrue(binding_lines[0].endswith('… / COM20'))
                self.assertIn(long_vlan + ' / COM20', tile.toolTip())
            else:
                binding = ' / '.join(filter(None, (channel.vlan, channel.port)))
                self.assertEqual(binding_lines, [binding] if binding else [])

        tile = detail.channels.tiles[0]
        selected_text = tile.text()
        selected_render = tile.grab().toImage()
        try:
            tile.setText(selected_text.replace('\n已选', '', 1))
            self.assertEqual(tile.grab().toImage(), selected_render,
                             'The selection marker should not change the painted channel title')
        finally:
            tile.setText(selected_text)

        for width, height in ((1366, 768), (800, 440), (1480, 900)):
            self.window.resize(width, height)
            QTest.qWait(30)
            self.assertEqual(detail.execution_scroll.horizontalScrollBar().maximum(), 0)
            for tile in detail.channels.tiles:
                self.assertTrue(detail.channels.rect().contains(tile.geometry()), (detail.channels.rect(), tile.geometry()))
                option = QStyleOptionButton()
                tile.initStyleOption(option)
                content = tile.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, tile)
                lines = tile.text().splitlines()
                metrics = tile.fontMetrics()
                text_width = max(metrics.horizontalAdvance(line) for line in lines)
                text_height = metrics.height() + (len(lines) - 1) * metrics.lineSpacing()
                self.assertGreaterEqual(content.width(), text_width + tile.iconSize().width() + 4,
                                        (tile.text(), tile.size(), content, text_width))
                self.assertGreaterEqual(content.height(), text_height)

        first, second = detail.channels.tiles[:2]
        self.app.setActiveWindow(self.window)
        first.setFocus(Qt.FocusReason.TabFocusReason)
        self.assertTrue(first.hasFocus())
        before_focus = second.grab().toImage()
        QTest.keyClick(first, Qt.Key.Key_Tab)
        self.assertTrue(second.hasFocus())
        self.assertEqual(second.grab().toImage(), before_focus)
        self.assertEqual(tile_colors(second)[1], V13_PALETTE.brand.lower())
        QTest.mouseClick(first, Qt.MouseButton.LeftButton)
        dialog = detail.dialogs[-1]
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.windowTitle(), f'DUT01 · 通道快照 · {detail.project.caption}')
        dialog.close()

        for state, style, caption in (('running', 'running', '运行中'), ('success', 'healthy', '正常'),
                                     ('failed', 'error', '异常'), ('retry', 'warning', '重试中')):
            updated = replace(idle, channels=(replace(idle.channels[0], state=state, cycle=4, stage='检测线路'),
                                             *idle.channels[1:]))
            self.window.set_projects((updated, *before[1:]))
            self.app.processEvents()
            tile = detail.channels.tiles[0]
            self.assertTrue(tile.isVisible())
            self.assertEqual(tile.text().splitlines(),
                             [f'DUT01  {caption}', '已选', '已完成 4 轮 · 检测线路', 'VLAN116 / COM16'])
            fill = {'running': '#f4fbf8', 'success': '#ecf9f1'}.get(state, STATUS_STYLES[style].background.lower())
            self.assertEqual(tile_colors(tile), (fill, V13_PALETTE.brand.lower()))

        empty = replace(idle, channels=tuple(replace(channel, selected=False) for channel in idle.channels))
        self.window.set_projects((empty, *before[1:]))
        self.assertEqual(detail.channels.tiles, [])
        self.assertEqual(detail.channel_model.rowCount(), 0)
        self.assertTrue(detail.no_channels.isVisible())
        self.assertFalse(detail.channel_modes.isVisible())
        self.window.set_projects(before)
        self.assertEqual(len(detail.channels.tiles), 3)
        self.assertTrue(detail.channel_modes.isVisible())
        self.assertFalse(detail.no_channels.isVisible())

    def test_channel_snapshot_reuses_project_and_dut(self):
        from dataclasses import replace
        from src.models.project_review import ReviewTarget
        from src.ui.qt.blocker_review import BlockerReview
        from src.ui.qt.showcase_components import ModuleHeader

        first, second = self.window.projects[:2]
        first = replace(first, directory=r'C:\A\项目')
        second = replace(second, name=first.name, directory=r'C:\B\项目', channels=first.channels)
        self.window.set_projects((first, second))
        self.window.select_project(first.project_id)
        detail = self.window.detail
        tile = detail.channels.tiles[0]
        QTest.mouseClick(tile, Qt.MouseButton.LeftButton)
        dialog, = detail.dialogs
        self.assertFalse(dialog.isModal())
        scope = dialog.findChild(ModuleHeader).scope
        self.assertGreaterEqual(scope.contentsRect().width(), scope.fontMetrics().horizontalAdvance(scope.text()))
        dialog.setGeometry(64, 64, 674, 370)
        self.app.processEvents()
        geometry = dialog.geometry()
        for _ in range(9):
            QTest.mouseClick(tile, Qt.MouseButton.LeftButton)
        self.assertEqual(list(detail.dialogs), [dialog])
        self.assertEqual(dialog.geometry(), geometry)

        detail.table_button.click()
        dialog.showMinimized()
        self.app.processEvents()
        self.assertTrue(dialog.isMinimized())
        with patch.object(dialog, 'activateWindow', wraps=dialog.activateWindow) as activate:
            detail.channel_table.doubleClicked.emit(detail.channel_model.index(0, 0))
            activate.assert_called_once()
        self.assertFalse(dialog.isMinimized())
        self.assertTrue(dialog.isVisible())
        self.assertTrue(BlockerReview(self)._show_workspace_page(first.project_id, ReviewTarget('project', 'channel', (1,))))
        self.assertEqual(list(detail.dialogs), [dialog])
        detail.matrix_button.click()
        detail.channels.tiles[1].click()
        other_dut = detail.dialogs[-1]
        self.assertTrue(other_dut.windowTitle().startswith('DUT02 · '))
        self.window.select_project(second.project_id)
        detail.channels.tiles[0].click()
        other_project = detail.dialogs[-1]
        self.assertEqual(len(detail.dialogs), 3)
        self.assertTrue(all(item.isVisible() for item in detail.dialogs))
        self.assertNotEqual(dialog.windowTitle(), other_project.windowTitle())
        for item, project in zip((dialog, other_project), self.window.projects):
            self.assertEqual(item.windowTitle(), f'DUT01 · 通道快照 · {project.caption}')

        self.window.set_projects((replace(first, name='新项目名'), second))
        self.assertEqual(dialog.windowTitle(), 'DUT01 · 通道快照 · 新项目名')
        self.assertEqual(dialog.findChild(ModuleHeader).accessibleName(), dialog.windowTitle())
        self.window.select_project(first.project_id)
        detail.channels.tiles[0].click()
        self.assertEqual(set(detail.dialogs), {dialog, other_dut, other_project})
        self.window.set_projects((second,))
        self.assertEqual(list(detail.dialogs), [other_project])
        self.window.select_project(second.project_id)
        other_project.close()
        detail.channels.tiles[0].click()
        self.app.processEvents()
        reopened, = detail.dialogs
        self.assertIsNot(reopened, other_project)
        self.assertTrue(reopened.isVisible())
        self.window.show_dashboard()
        self.assertTrue(reopened.isVisible())
        self.window.set_projects(())
        self.assertFalse(detail.dialogs)

    def test_channel_snapshot_refreshes_fields_and_actions(self):
        from dataclasses import replace
        from PySide6.QtWidgets import QLabel, QPushButton

        project = self.window.projects[0]
        self.window.select_project(project.project_id)
        detail = self.window.detail
        history, resumes = [], []
        detail.channel_history_requested.connect(lambda *args: history.append(args))
        detail.resume_requested.connect(lambda *args: resumes.append(args))
        detail.channels.tiles[0].click()
        dialog, = detail.dialogs

        def visible_text(kind):
            return {w.text(): w for w in dialog.findChildren(kind) if w.isVisible()}

        failed = replace(project.channels[0], state='failed', cycle=71, total=200, vlan='VLAN103', port='COM3',
                         power_output='COM101/CH16', stage='检测线路', detail='超时 <原始原因>', can_resume=True)
        updated = replace(project, channels=(failed,), power_history_job='job-a', power_history_events=((1, 2),))
        self.window.set_projects((updated,))
        self.assertIn('68', visible_text(QLabel))
        self.assertNotIn('重试/失败历史…', visible_text(QPushButton))
        detail.channels.tiles[0].click()
        self.assertTrue({'异常', '71', '200', 'VLAN103', 'COM3', 'COM101/CH16', '检测线路', '超时 <原始原因>'}
                        <= visible_text(QLabel).keys())
        actions = visible_text(QPushButton)
        actions['重试/失败历史…'].click()
        resume = actions['从失败轮次继续…']
        self.window.show_dashboard()
        self.assertFalse(resume.isEnabled())
        self.window.select_project(project.project_id)
        self.assertTrue(resume.isEnabled())
        self.window.set_projects((replace(updated, power_history_job='job-b'),))
        self.assertFalse(resume.isEnabled())
        self.assertFalse(actions['重试/失败历史…'].isEnabled())
        resume.click()
        actions['重试/失败历史…'].click()
        self.assertFalse(resumes)
        self.assertEqual(history, [(project.project_id, 'job-a', 1)])
        self.window.set_projects((project,))
        detail.channels.tiles[0].click()
        self.assertFalse({'程控电源输出', '状态详情', '超时 <原始原因>'} & visible_text(QLabel).keys())
        self.assertFalse({'重试/失败历史…', '从失败轮次继续…'} & visible_text(QPushButton).keys())
        self.window.set_projects((replace(updated, power_history_job='job-b'),))
        for _ in range(3):
            detail.channels.tiles[0].click()
        self.assertEqual(list(detail.dialogs), [dialog])
        visible_text(QPushButton)['重试/失败历史…'].click()
        self.assertEqual(history, [(project.project_id, 'job-a', 1), (project.project_id, 'job-b', 1)])
        visible_text(QPushButton)['从失败轮次继续…'].click()
        self.assertEqual(resumes, [(project.project_id, 1)])
        self.assertFalse(detail.dialogs)

    def test_live_refresh_preserves_navigation_selection_and_config_controls(self):
        from dataclasses import replace
        from PySide6.QtCore import QPersistentModelIndex
        self.window.select_project('demo-a')
        first_control = self.window.detail.config_layout.itemAt(0).widget()
        model_index = QPersistentModelIndex(self.window.dashboard.model.index(0, 0))
        group = self.window.navigation_model.index(1, 0)
        self.window.navigation.setExpanded(group, False)
        updated = tuple(replace(p, elapsed='02:36:19') if p.project_id == 'demo-a' else p for p in self.window.projects)
        self.window.set_projects(updated)
        self.app.processEvents()
        self.assertTrue(model_index.isValid())
        self.assertEqual(self.window.selected_project, 'demo-a')
        self.assertEqual(self.window.navigation.currentIndex().data(Qt.ItemDataRole.UserRole), 'demo-a')
        self.assertFalse(self.window.navigation.isExpanded(self.window.navigation_model.index(1, 0)))
        self.assertIs(self.window.detail.config_layout.itemAt(0).widget(), first_control)
        from PySide6.QtWidgets import QLabel, QPushButton
        detail = self.window.detail
        if detail.project.run_id:
            self.assertFalse(detail.technical_button.isChecked())
            detail.technical_button.click()
            self.assertTrue(detail.technical_button.isChecked())
            self.assertTrue(any(detail.project.run_id in field.text() and not field.isHidden()
                                for field in detail.configuration.findChildren(QLabel)))
        for source, title in [('本次任务配置快照', '任务配置快照'), ('', '测试配置')]:
            updated = tuple(replace(p, channel_snapshot_label=source) if p.project_id == 'demo-a' else p
                            for p in updated)
            self.window.set_projects(updated)
            row = detail.config_layout.itemAt(0).widget()
            self.assertIn(title, [item.text() for item in row.findChildren(QLabel)])
            self.assertFalse(row.findChildren(QPushButton))
            self.assertIs(detail.edit_button, detail.quick_config)
            self.assertEqual(detail.quick_config.text(), '测试配置…')
        aging = tuple(replace(p, project_type='service_aging') if p.project_id == 'demo-a' else p
                      for p in updated)
        self.window.set_projects(aging)
        self.assertEqual(detail.quick_config.text(), '老化计划…')
        self.assertEqual(detail.edit_button.text(), '编辑配置…')
        self.assertIs(detail.edit_button.parentWidget(), detail.config_layout.itemAt(0).widget())
        self.window.set_projects(updated)
        self.assertIs(detail.edit_button, detail.quick_config)
        for width in (900, 1480):
            self.window.resize(width, 768)
            QTest.qWait(30)
            self.assertEqual(detail.width() < 850, width == 900)
            capture = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if capture and width == 900:
                self.assertTrue(self.window.grab().save(str(Path(capture) / 'compact-project-controls.png')))
            for control in (detail.pipeline_button, detail.environment_button, detail.start_button, detail.stop_button):
                self.assertTrue(control.isVisibleTo(self.window))
                self.assertTrue(detail.rect().contains(control.mapTo(detail, control.rect().topLeft())))
                self.assertTrue(detail.rect().contains(control.mapTo(detail, control.rect().bottomRight())))

    def test_cards_table_search_and_navigation_share_identity(self):
        dashboard = self.window.dashboard
        cards = dashboard.cards
        cards.setCurrentIndex(dashboard.proxy.index(0, 0))
        self.window.activateWindow()
        dashboard.search.setFocus()
        edge = cards.visualRect(cards.currentIndex())
        edge.setHeight(4)
        self.assertTrue(cards.isVisible() and edge.width() > 0)
        before_focus = cards.viewport().grab(edge).toImage()
        cards.setFocus(Qt.FocusReason.TabFocusReason)
        self.app.processEvents()
        self.assertTrue(cards.hasFocus())
        self.assertEqual(cards.viewport().grab(edge).toImage(), before_focus)
        dashboard.set_mode(1)
        dashboard.search.setText('上下电')
        self.assertEqual(dashboard.proxy.rowCount(), 2)
        dashboard.state_filter.setCurrentIndex(dashboard.state_filter.findData('attention'))
        self.assertEqual(dashboard.proxy.rowCount(), 0)
        dashboard.search.clear()
        self.assertEqual(dashboard.proxy.rowCount(), 1)
        index = dashboard.proxy.index(0, 0)
        dashboard._selected(index)
        self.assertEqual(self.window.selected_project, 'demo-c')
        self.assertIs(self.window.pages.currentWidget(), self.window.detail)
        self.window.show_dashboard()
        self.assertEqual(self.window.dashboard.model.rowCount(), 5)

    def test_single_card_uses_available_width_and_logs_are_draggable(self):
        self.window.set_projects(projects()[:1])
        self.app.processEvents()
        view = self.window.dashboard.cards
        self.assertGreaterEqual(view.gridSize().width(), view.viewport().width() - 2)
        self.assertGreaterEqual(view.visualRect(view.model().index(0, 0)).width(), view.viewport().width() * .9)
        handle = self.window.vertical.handle(1)
        old = self.window.vertical.sizes()[1]
        start = handle.rect().center()
        target = start + QPoint(0, -70)
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(handle, target, delay=20)
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=target)
        QTest.qWait(20)
        self.assertGreater(self.window.vertical.sizes()[1], old + 20)
        self.window.logs.toggle_expanded()
        self.app.processEvents()
        self.assertFalse(self.window.logs.text.isVisible())
        self.window.logs.toggle_expanded()
        self.app.processEvents()
        self.assertTrue(self.window.logs.text.isVisible())

    def test_layout_ratios_reload_window_pages_and_visible_splitter_panes(self):
        import ctypes
        from ctypes import wintypes
        from PySide6.QtWidgets import QDialog, QInputDialog
        from src.ui.qt.ai_chat_dialog import AiChatDialog
        from src.ui.qt.column_widths import ColumnWidthPreferences
        from src.ui.qt.layout_preferences import install_window_layout, prepare_window_layout, window_ratios

        def drag(splitter, index, delta):
            handle = splitter.handle(index)
            start = handle.rect().center()
            QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(handle, start + delta, delay=20)
            QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=start + delta)
            QTest.qWait(30)
            sizes = splitter.sizes()
            return [size / sum(sizes) for size in sizes]

        def install(filename):
            store = ColumnWidthPreferences(self.app, filename)
            install_window_layout(self.app, store)
            return store

        def uninstall(store):
            self.app.removeEventFilter(store.window_events)
            self.app.removeNativeEventFilter(store.native_events)
            del self.app.dutpilot_layout

        def native_resize(window, width, height):
            # Deliver Windows sizing-loop messages to the real native window.
            send = ctypes.windll.user32.SendMessageW
            handle = wintypes.HWND(int(window.winId()))
            send(handle, 0x0231, 0, 0)
            QTest.qWait(20)
            bounds = window.screen().availableGeometry()
            window.resize(min(width, int(bounds.width() * .92)), min(height, int(bounds.height() * .86)))
            send(handle, 0x0232, 0, 0)
            QTest.qWait(20)
            self.assertTrue(window_ratios(window), store._values)

        def check_ratio(splitter, expected):
            QTest.qWait(35)
            sizes = splitter.sizes()
            for actual, ratio in zip(sizes, expected):
                self.assertLessEqual(abs(actual - ratio * sum(sizes)), 2,
                                     (sizes, expected, splitter.getRange(1), splitter.size(),
                                      splitter.window().size(), splitter.window().screen().availableGeometry()))

        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / 'layout.ini'
            store = install(filename)
            try:
                window = MainWindow(projects(), logs())
                bounds = window.screen().availableGeometry()
                fallback_width = min(1600, int(bounds.width() * .94))
                fallback_height = min(900, int(bounds.height() * .92))
                window.resize(fallback_width, fallback_height)
                fallback_size = window.size()
                prepare_window_layout(window)
                window.showMaximized()
                QTest.qWait(30)
                self.assertTrue(window.isMaximized())
                self.assertEqual(window_ratios(window), ())
                window.showNormal()
                QTest.qWait(30)
                self.assertEqual(window.size(), fallback_size)
                window.resize(1280, 900)
                QTest.qWait(30)
                overview = drag(window.vertical, 1, QPoint(0, -58))
                window.select_project(projects()[0].project_id)
                QTest.qWait(30)
                if not window.logs.expanded:
                    window.logs.toggle_expanded()
                    QTest.qWait(30)
                detail = drag(window.vertical, 1, QPoint(0, -37))
                self.assertAlmostEqual(window._log_ratio(), detail[1], delta=.002)
                self.assertGreater(abs(overview[1] - detail[1]), .02)
                native_resize(window, 1210, 865)
                normal_size = window.size()
                saved_ratios = window_ratios(window)
                window.showMaximized()
                window.showNormal()
                check_ratio(window.vertical, detail)
                child = QDialog(window)
                child.setProperty('layoutRole', 'test/detail')
                child.show()
                native_resize(child, 576, 354)
                child.close()
                prompt = QInputDialog(window)
                prompt.show()
                native_resize(prompt, 510, 190)
                prompt_size = prompt.size()
                prompt.close()
                chat = AiChatDialog(projects()[0], window)
                chat.resize(1280, 650)
                chat.show()
                QTest.qWait(30)
                three = drag(chat.splitter, 1, QPoint(62, 0))
                chat.close()
                window.close()
                store.flush()
            finally:
                uninstall(store)
            store = install(filename)
            try:
                restored = MainWindow(projects(), logs())
                prepare_window_layout(restored)
                restored.showMaximized()
                QTest.qWait(30)
                self.assertTrue(restored.isMaximized())
                self.assertEqual(window_ratios(restored), saved_ratios)
                restored.showNormal()
                QTest.qWait(30)
                self.assertEqual(restored.size(), normal_size)
                check_ratio(restored.vertical, overview)
                restored.select_project(projects()[1].project_id)
                check_ratio(restored.vertical, detail)
                restored.logs.toggle_expanded()
                restored.logs.toggle_expanded()
                check_ratio(restored.vertical, detail)
                restored.show_dashboard()
                check_ratio(restored.vertical, overview)
                child = QDialog(restored)
                child.setProperty('layoutRole', 'test/detail')
                child.show()
                self.assertEqual((child.width(), child.height()), (576, 354))
                prompt = QInputDialog(restored)
                prompt.show()
                self.assertEqual(prompt.size(), prompt_size)
                prompt.close()
                chat = AiChatDialog(projects()[0], restored)
                chat.resize(1160, 600)
                chat.show()
                check_ratio(chat.splitter, three)
                chat.close()
                child.close()
                restored.close()
            finally:
                uninstall(store)

    def test_project_switch_keeps_snapshots_and_filters_logs(self):
        original = self.window.projects
        for _ in range(8):
            self.window.select_project('demo-a')
            self.window.select_project('demo-b')
            self.window.show_dashboard()
        self.assertIs(self.window.projects, original)
        self.window.select_project('demo-a')
        text = self.window.logs.text.toPlainText()
        self.assertIn('第68轮', text)
        self.assertNotIn('校验超时', text)
        self.assertEqual([channel.number for channel in self.window.detail.channels.channels], [1, 2, 7])
        self.window.detail.open_channel(1)
        self.app.processEvents()
        self.assertTrue(self.window.detail.dialogs[-1].isVisible())

    def test_project_log_scope_tracks_selected_duts_on_refresh_and_project_switch(self):
        from dataclasses import replace

        first, second = self.window.projects[:2]

        def with_selected(project, *numbers):
            return replace(project, channels=tuple(
                replace(channel, selected=channel.number in numbers) for channel in first.channels))

        first_pair = with_selected(first, 1, 2)
        second_pair = with_selected(second, 2, 7)
        self.window.set_projects((first_pair, second_pair))
        self.window.select_project(first.project_id)
        scope = self.window.logs.scope

        def choices():
            return [scope.itemText(index) for index in range(scope.count())]

        self.assertEqual(choices(), ['项目全部', '当前任务', 'DUT01', 'DUT02'])
        scope.setCurrentIndex(scope.findData(2))
        self.assertEqual(self.window.logs.text.toPlainText(), '')
        self.window.set_projects((with_selected(first, 2, 7), second_pair))
        self.assertEqual(scope.currentData(), 2)
        self.assertEqual(choices(), ['项目全部', '当前任务', 'DUT02', 'DUT07'])
        self.window.set_projects((with_selected(first), second_pair))
        self.assertEqual(choices(), ['项目全部', '当前任务'])
        self.assertEqual(scope.currentData(), 'project')
        self.assertIn('第68轮', self.window.logs.text.toPlainText())
        self.window.select_project(second.project_id)
        self.assertEqual(choices(), ['项目全部', '当前任务', 'DUT02', 'DUT07'])
        scope.setCurrentIndex(scope.findData(7))
        self.assertIn('检测结果到达', self.window.logs.text.toPlainText())

    def test_log_buffer_is_bounded_and_event_loop_stays_responsive(self):
        entries = [LogView('00:00:00', 'INFO', 'demo-a', '演示', 'payload-' + str(n)) for n in range(12000)]
        self.window.logs.append_batch(entries)
        self.assertLessEqual(len(self.window.logs.entries), 5000)
        self.assertLessEqual(self.window.logs.text.document().blockCount(), 5000)
        self.assertIn('payload-11999', self.window.logs.text.toPlainText())
        ticks = []
        timer = QTimer(self.window)
        timer.timeout.connect(lambda: ticks.append(True))
        timer.start(10)
        QTest.qWait(80)
        timer.stop()
        self.assertGreaterEqual(len(ticks), 2)
        self.window.logs.clear_display()
        self.assertEqual(self.window.logs.text.toPlainText(), '')

    def test_background_thread_cannot_update_presentation(self):
        errors = []
        def worker():
            try:
                self.window.set_projects(())
            except RuntimeError as error:
                errors.append(str(error))
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(self.window.projects), 5)

    def test_responsive_layout_and_native_captures(self):
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        directory = Path(output) if output else None
        if directory:
            directory.mkdir(parents=True, exist_ok=True)
        scale = self.window.devicePixelRatioF()
        results = []
        for width, height in ((1920, 1080), (1366, 768)):
            requested = (round(width / scale), round(height / scale))
            self.window.resize(*requested)
            self.window.show_dashboard()
            QTest.qWait(40)
            self.assertLessEqual(self.window.width(), requested[0] + 2)
            self.assertLessEqual(self.window.height(), requested[1] + 2)
            self.assertEqual(self.window.dashboard.cards.horizontalScrollBar().maximum(), 0)
            self.assertTrue(self.window.logs.fold_button.isVisible())
            suffix = f'{width}x{height}-{scale:g}'
            if directory:
                self.assertTrue(self.window.grab().save(str(directory / f'overview-{suffix}.png')))
            cards = self.window.dashboard.cards
            rectangles = [[cards.visualRect(cards.model().index(n, 0)).x(),
                           cards.visualRect(cards.model().index(n, 0)).y(),
                           cards.visualRect(cards.model().index(n, 0)).width()]
                          for n in range(cards.model().rowCount())]
            if width == 1920 and scale == 1:
                self.assertEqual([r[1] for r in rectangles[:4]], [0, 0, 0, 0])
            self.window.select_project('demo-a')
            QTest.qWait(40)
            detail = self.window.detail
            self.assertLessEqual(detail.execution.width(), detail.execution_scroll.viewport().width())
            self.assertTrue(detail.start_button.isVisible())
            self.assertTrue(detail.stop_button.isVisible())
            if directory:
                self.assertTrue(self.window.grab().save(str(directory / f'detail-{suffix}.png')))
            results.append(dict(physical_request=[width, height], logical_request=requested,
                actual_logical=[self.window.width(), self.window.height()], dpr=scale,
                card_rectangles=rectangles, card_viewport=[cards.viewport().width(), cards.viewport().height()],
                card_grid=[self.window.dashboard.cards.gridSize().width(), self.window.dashboard.cards.gridSize().height()]))
        self.window.select_project('demo-e')
        self.app.processEvents()
        self.assertFalse(self.window.detail.progress.isVisible())
        if directory:
            self.window.grab().save(str(directory / f'aging-pending-{scale:g}.png'))
            (directory / f'geometry-{scale:g}.json').write_text(json.dumps(results, indent=2) + '\n', encoding='utf-8')


class QtProjectWorkspaceTests(unittest.TestCase):
    def setUp(self):
        from qt_execution_fakes import block_live_model_transport, install_native_fixture_locks
        from src.core.ai_client import DiagnosticModelClient
        self._offline_model_request = DiagnosticModelClient._request
        block_live_model_transport(self)
        install_native_fixture_locks(self)
        self.scope = install_qt_test_scope(self)
        self.app = self.scope.app
        for target, empty in (('src.core.network_adapter.read_adapter_identities', ()),
                              ('src.core.serial_inventory.list_serial_port_names', [])):
            enumeration = patch(target, return_value=empty)
            enumeration.start()
            self.addCleanup(enumeration.stop)
        self.temporary = tempfile.TemporaryDirectory(prefix='qt-real-project-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        startup_windows = self.scope.runtime.created_windows
        self.window = MainWindow(demo=False)
        apply_theme(self.scope.app)
        self.controller = WorkspaceController(self.window, Path(__file__).resolve().parents[1], directory=self.root / 'workspace')
        self.addCleanup(self.close_workspace)
        self.window.resize(1366, 768)
        self.window.show()
        self.wait_for(lambda: self.controller.ready)
        self.startup_window_count = self.scope.runtime.created_windows - startup_windows

    def test_qt_global_font_presets_update_open_windows_and_keep_active_task(self):
        from collections import defaultdict, deque
        from src.ui.qt.serial_terminal_dialog import SerialTerminalDialog
        from src.ui.qt.visual_preview_data import module_preview_snapshots
        from PySide6.QtWidgets import QBoxLayout, QMessageBox
        from src.ui.qt.app_update_dialog import AppUpdateDialog
        from src.ui.qt.column_widths import ColumnWidthPreferences
        from src.ui.qt.typography import base_points

        engine, project = self._configured_execution()
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes):
            self.wait_for(self.window.detail.start_button.isEnabled)
            self.window.detail.start_button.click()
            self.wait_for(lambda: engine.started.is_set() and self.window.projects[0].state == 'running')
        active = self.window.projects[0].run_id
        self.window.show_all_projects()
        panel = self.window.logs
        panel.search.setText('字号测试')
        panel.auto_scroll.setChecked(False)
        document = panel.text.document()
        settings = self.window.settings_action.menu()
        self.assertIs(settings, self.window.sidebar_settings_button.menu())
        menu = self.controller.font_menu
        self.assertIn(menu.menuAction(), settings.actions())
        actions = {a.data(): a for a in menu.actions()}
        self.assertTrue(actions[9].isChecked())
        dialog = AppUpdateDialog(self.controller.app_update)
        self.addCleanup(dialog.close)
        dialog.show()
        serial = SerialTerminalDialog(module_preview_snapshots()[0], defaultdict(deque))
        self.addCleanup(serial.close)
        serial.show()
        terminal = next(iter(serial.views.values()))['output']
        terminal_before = terminal.toPlainText()
        ini = self.root / 'appearance.ini'
        store = ColumnWidthPreferences(self.app, ini)
        with patch.object(self.app, 'dutpilot_column_widths', store, create=True):
            try:
                for number, points in enumerate((10, 12, 9, 12)):
                    panel.append_batch((LogView('12:00:00', 'INFO', project, '测试项目', f'字号测试{number}', active),))
                    actions[points].trigger()
                    self.app.processEvents()
                    self.assertEqual([a.data() for a in actions.values() if a.isChecked()], [points])
                    self.assertEqual(base_points(), points)
                    for widget in (menu, self.window.sidebar_settings_button, panel.search, panel.text):
                        self.assertAlmostEqual(widget.font().pointSizeF(), points, places=1, msg=type(widget).__name__)
                    self.assertEqual(panel.text.font().family(), 'Consolas')
                    self.assertAlmostEqual(terminal.font().pointSizeF(), points * 10 / 9, places=1)
                    self.assertEqual(terminal.font().family(), 'Consolas')
                    self.assertEqual(terminal.toPlainText(), terminal_before)
                    self.assertEqual(dialog.current_caption.font().pixelSize(), round(14 * points / 9))
                    self.assertEqual(self.window.dashboard.cards.gridSize().height(), round(174 * points / 9))
                    self.assertEqual(self.window.dashboard.table.verticalHeader().defaultSectionSize(), round(38 * points / 9))
                    self.assertIs(panel.text.document(), document)
                    self.assertEqual(panel.search.text(), '字号测试')
                    self.assertFalse(panel.auto_scroll.isChecked())
                    for index in range(number + 1):
                        self.assertIn(f'字号测试{index}', panel.text.toPlainText())
                    capture = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
                    if capture and number in (2, 3):
                        path = Path(capture) / f'workspace-font-{points}pt.png'
                        self.assertTrue(self.window.grab().save(str(path)))
                later = AppUpdateDialog(self.controller.app_update)
                self.addCleanup(later.close)
                later.show()
                self.assertEqual(later.current_caption.font().pixelSize(), dialog.current_caption.font().pixelSize())
                self.window.resize(820, 720)
                QTest.qWait(50)
                self.assertEqual(panel.toolbar_rows.direction(), QBoxLayout.Direction.TopToBottom)
                for control in (panel.search, panel.export_button, panel.fold_button):
                    self.assertTrue(control.isVisible())
                    self.assertTrue(panel.rect().contains(control.mapTo(panel, control.rect().bottomRight())))
                self.assertEqual(self.window.projects[0].run_id, active)
                self.assertEqual(self.window.projects[0].state, 'running')
                self.assertEqual(len(engine.calls), 1)
                store.flush()
                with patch.object(self.app, 'dutpilot_column_widths', None):
                    apply_theme(self.app)
                    self.assertEqual(base_points(), 9)
                with patch.object(self.app, 'dutpilot_column_widths', ColumnWidthPreferences(self.app, ini)):
                    apply_theme(self.app)
                    self.assertEqual(base_points(), 12)
                store.remember_font_points('broken')
                store.flush()
                with patch.object(self.app, 'dutpilot_column_widths', ColumnWidthPreferences(self.app, ini)):
                    apply_theme(self.app)
                    self.assertEqual(base_points(), 9)
            finally:
                apply_theme(self.app, 9)
                engine.finish.set()

    def test_qt_project_question_continues_from_visible_composer_once(self):
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply
        from test_qt_workspace_chat import WorkspaceChatTests
        fixture = WorkspaceChatTests()
        fixture.root, fixture.results, fixture.adapter = self.root, {}, self.controller.adapter
        fixture.model()
        project = fixture.power_project('开关机_NP7287XGS', 'power')
        route = fixture.command('workspace_chat_new', project, 'native')
        backend = fixture.adapter._ai_chats[project]
        session = route.project_view.selected
        original = '帮我升级开关机_NP7287XGS项目的DUT01'
        prompt = '请提供固件包路径、升级类型、传输方式和是否恢复出厂。'
        backend.conversation.message(session, 'user', original)
        backend.conversation.message(session, 'assistant', prompt, 'question')
        backend.store.update_chat(session, status='等待你回复', pending=dict(id='q1', question=prompt, reason='升级参数'))
        self.controller.submit('refresh')
        self.wait_for(lambda: any(p.project_id == project for p in self.window.projects))
        self.window.select_project(project)
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: project in chat.windows and chat.windows[project].view and
                      chat.windows[project].view.project_question and not chat.windows[project].busy)
        panel = chat.windows[project]
        answer = '①升级类型＝全包升级；\n\n②传输方式＝Tftp指令；\n\n③不需要恢复出厂。'
        missing = '请提供固件包的绝对路径。'
        entered, release = threading.Event(), threading.Event()
        requests = []
        class Client(DiagnosticModelClient):
            def complete_stream(self, history, tools, stop, on_text=None):
                requests.append(history[-1]['content'])
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('模拟回复未释放')
                return ModelReply('', [dict(id='missing-file', name='ask_user',
                                 arguments=dict(question=missing, reason='需要真实固件路径'))], history)
        backend.conversation.context_attempts.add((backend.diagnostic.profile.base_url, backend.diagnostic.profile.model))
        with patch.object(backend.diagnostic, 'client_factory', Client), \
                patch('src.core.ai_client.DiagnosticModelClient.complete') as router, \
                patch.object(backend.conversation.global_capabilities, 'execute') as device:
            try:
                panel.composer.setPlainText(answer)
                panel.send_button.click()
                self.assertFalse(panel.send_button.isEnabled())
                self.wait_for(lambda: entered.is_set() or panel.feedback.text() or
                              any(m['kind'] == 'error' for m in backend.store.chat_items(session)[-2:]))
                self.assertTrue(entered.is_set(), (panel.feedback.text(), backend.store.chat_items(session)[-3:]))
                self.wait_for(lambda: panel.view.running and not panel.busy)
                self.assertEqual(panel.transcript.wait_label.text(), '正在思考')
                self.assertIn('正在思考', panel.status.text())
            finally:
                release.set()
            self.wait_for(lambda: not panel.view.running and missing in panel.transcript.toPlainText())
            self.assertEqual(panel.view.selected, session)
            self.assertNotEqual(panel.view.project_question.question_id, 'q1')
            self.assertEqual([m.text for m in panel.view.messages if m.role == 'user'].count(answer), 1)
            self.assertTrue(panel.transcript.wait_label.isHidden())
            self.assertEqual(len(requests), 1)
            self.assertIn('q1', requests[0])
            self.assertIn('Tftp指令', requests[0])
            router.assert_not_called()
            device.assert_not_called()

    def test_qt_failed_project_handoff_stays_in_transcript(self):
        from test_qt_workspace_chat import WorkspaceChatTests
        fixture = WorkspaceChatTests()
        fixture.root, fixture.results, fixture.adapter = self.root, {}, self.controller.adapter
        fixture.model()
        project = fixture.power_project('开关机_NP7287XGS', 'power')
        route = fixture.command('workspace_chat_new', project, 'native')
        self.controller.submit('refresh')
        self.wait_for(lambda: any(p.project_id == project for p in self.window.projects))
        self.window.select_project(project)
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: project in chat.windows and chat.windows[project].view and not chat.windows[project].busy)
        panel = chat.windows[project]
        question = '帮我升级开关机_NP7287XGS项目的DUT01'
        notice = '这条消息未送达项目会话'
        bad = fixture.action('project_request', fields={'operation': 'upgrade'})
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=[bad, bad]) as model, \
                patch.object(fixture.adapter._ai_chats[project].conversation, 'send') as send:
            panel.composer.setPlainText(question)
            panel.send_button.click()
            self.wait_for(lambda: notice in panel.transcript.toPlainText())
            self.assertEqual(model.call_count, 2)
            send.assert_not_called()
        chat.host.close()
        self.window.ai_chat_action.trigger()
        self.wait_for(lambda: chat.host.isVisible() and chat.host.stack.currentWidget().view and
                      notice in chat.host.stack.currentWidget().transcript.toPlainText())
        reopened = chat.host.stack.currentWidget()
        self.assertEqual(reopened.workspace_selection, ('', route.root))
        self.assertEqual(reopened.transcript.toPlainText().count(notice), 1)
        self.assertTrue(reopened.transcript.wait_label.isHidden())

    def test_qt_power_round_followup_from_visible_composer(self):
        from test_power_round_chat import PowerRoundChatTests
        from src.models.ai_diagnostics import ModelReply
        fixture = PowerRoundChatTests()
        fixture.root, fixture.results = self.root, {}
        fixture.adapter = self.controller.adapter
        fixture.model()
        project, sid, execution = fixture.sample()
        self.controller.submit('refresh')
        self.wait_for(lambda: any(p.project_id == project for p in self.window.projects))
        self.window.select_project(project)
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: chat.host and chat.host.isVisible() and chat.host.stack.currentWidget().view)
        rounds = [('DUT03 为什么离线？', ModelReply('先区分启动和网络阶段。', [], []), '先区分启动和网络阶段'),
                  ('我指本次开关机那轮。', fixture.action('project_request', fields=dict(rounds={})), '第4轮 执行中'),
                  ('之前三轮呢？', fixture.action('power_rounds', fields=dict(previous_rounds=True, count=3)),
                   '第2轮 成功 · 有重试'),
                  ('想看第二轮的依据', fixture.action('power_rounds', fields=dict(cycle=2)), '事件 #68、#67'),
                  ('把这套办法留给下次', fixture.action('round_method', fields=dict(operation='draft')), '修订草稿 1'),
                  ('确认入库', None, '已保存本项目方法'),
                  ('改查 DUT07 当前这轮', fixture.action('use_skill', skill='power-round-review'), '未配置调试串口')]
        for question, decision, expected in rounds:
            panel = chat.host.stack.currentWidget()
            self.wait_for(lambda: panel.send_button.isVisible() and not panel.busy)
            with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=decision):
                panel.composer.setPlainText(question)
                panel.send_button.click()
                self.wait_for(lambda: expected in chat.host.stack.currentWidget().transcript.toPlainText()
                              and expected in self.controller.adapter._workspace_chat._recent_messages(sid)[-1]['text']
                              and not chat.host.stack.currentWidget().busy and not chat.host.stack.currentWidget().view.running)
            self.assertEqual(self.controller.adapter._workspace_chat.selected, sid)
        self.assertNotIn('DUT04-private', chat.host.stack.currentWidget().transcript.toPlainText())
        jobs = execution.capabilities.jobs
        self.assertEqual(jobs.project_status.records['gui-original']['state'], 'running')
        with patch.object(jobs, 'cancel', side_effect=AssertionError('关闭聊天请求了任务控制')) as cancel:
            chat.host.close()
            self.wait_for(lambda: not chat.host.isVisible())
            cancel.assert_not_called()
        self.assertEqual(jobs.project_status.records['gui-original']['state'], 'running')

    def test_qt_web_search_grant_and_verified_citation_click(self):
        from PySide6.QtGui import QTextCursor
        from PySide6.QtWidgets import QMessageBox
        from src.models.ai_diagnostics import ProviderProfile
        from test_ai_web_search import gateway_reply

        model = self.controller.adapter._service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.controller.adapter._models().store(None).set_setting('selected_profile', model.id)
        self.window.show_all_projects()
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: '' in chat.windows and not chat.windows[''].busy and chat.host.isVisible())
        panel = chat.windows['']
        panel.new_button.click()
        self.wait_for(lambda: not panel.busy and panel.web_search_action.isVisible())
        action = panel.web_search_action
        self.assertEqual(action.text(), '允许访问公开互联网')
        self.assertFalse(action.isChecked())
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            action.trigger()
        self.assertFalse(panel.view.web_search_enabled)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            action.trigger()
        self.wait_for(lambda: not panel.busy and panel.view.web_search_enabled and action.isChecked())

        receipt = gateway_reply()
        message = receipt['choices'][0]['message']
        message['content'] += ' 另有 https://example.com/other'
        with patch('src.core.ai_client.DiagnosticModelClient._request', return_value=receipt) as network:
            panel.composer.setPlainText('帮我总结最近的 AI 热点')
            panel.send_button.click()
            self.wait_for(lambda: '厂商公告' in panel.transcript.toPlainText() and not panel.busy)
            network.assert_called_once()
            transcript = panel.transcript
            source = transcript.document().find('厂商公告')
            url = 'https://example.com/releases'
            self.assertEqual(source.charFormat().anchorHref(), url)
            self.assertFalse(transcript.document().find('example.com/other').charFormat().isAnchor())
            source.setPosition(source.selectionStart() + 2, QTextCursor.MoveMode.MoveAnchor)
            point = transcript.cursorRect(source).center()
            self.assertEqual(transcript.anchorAt(point), url)
            with patch('src.ui.qt.ai_chat_transcript.QDesktopServices.openUrl') as browser:
                QTest.mouseClick(transcript.viewport(), Qt.MouseButton.LeftButton, pos=point)
                self.assertEqual(browser.call_args.args[0].toString(), url)

            with patch('src.core.ai_client.DiagnosticModelClient.complete') as router:
                for expected, question in enumerate(('x上有什么关于openai公司人员发表的推文吗？',
                                                     '百度上有什么关于openai公司人员发表的推文吗？'), 2):
                    panel.composer.setPlainText(question)
                    panel.send_button.click()
                    self.wait_for(lambda: not panel.busy and network.call_count == expected
                                  and transcript.toPlainText().count('未找到可核实原帖') == expected - 1)
                self.assertIn('当前模型网关的公开网页检索', transcript.toPlainText())
                for expected, question in enumerate(('bilibili的今天热门视频有哪些?', 'github上有什么好玩的项目?'), 4):
                    panel.composer.setPlainText(question)
                    panel.send_button.click()
                    self.wait_for(lambda: not panel.busy and network.call_count == expected
                                  and panel.view.messages[-1].kind == 'web_search'
                                  and panel.view.messages[-2].text == question)
                    self.assertIn('厂商公布模型更新', panel.view.messages[-1].text)
                router.assert_not_called()

            from datetime import datetime, timezone
            clock = (datetime(2026, 12, 3, 17, 2, 3, tzinfo=timezone.utc), '授时测试', 'https://clock.example.com/')
            with patch('src.core.public_web.network_time', return_value=clock) as time_query:
                panel.composer.setPlainText('现在北京时间几点？')
                panel.send_button.click()
                self.wait_for(lambda: not panel.busy and '2026-12-04 01:02:03' in transcript.toPlainText())
                time_query.assert_called_once()
            action.trigger()
            self.wait_for(lambda: not panel.busy and not panel.view.web_search_enabled and not action.isChecked())
            panel.composer.setPlainText('联网搜索 Wi-Fi 7')
            panel.send_button.click()
            self.wait_for(lambda: '请在当前会话菜单开启' in transcript.toPlainText())
            self.assertEqual(network.call_count, 5)

        from src.models.ai_diagnostics import ModelReply
        call = dict(name='workspace_request', arguments='{"action":"list_projects"}')
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=ModelReply('', [call, call], [])) as router:
            panel.composer.setPlainText('请介绍现有的测试项目')
            panel.send_button.click()
            self.wait_for(lambda: '请具体说一下你希望我先做哪一项' in transcript.toPlainText())
            self.assertEqual(panel.view.activity.state, 'not_started')
            router.assert_called_once()

        project_call = dict(name='workspace_request', arguments='{"action":"project_request"}')
        search_call = dict(name='workspace_request', arguments='{"action":"public_operation",'
                           '"fields":{"operation":"web.search","query":"Codeberg"}}')
        with patch('src.core.ai_client.DiagnosticModelClient.complete',
                   return_value=ModelReply('', [project_call, search_call], [])) as router, \
                patch('src.core.ai_client.DiagnosticModelClient.search_web') as search:
            panel.composer.setPlainText('那个项目有什么更新？')
            panel.send_button.click()
            self.wait_for(lambda: '你想先查本地项目，还是查公开资料？' in transcript.toPlainText())
            self.assertEqual(panel.view.activity.state, 'not_started')
            router.assert_called_once()
            search.assert_not_called()

    def test_qt_workspace_startup_only_shows_main_window(self):
        self.assertTrue(self.window.isVisible())
        self.assertEqual(self.startup_window_count, 1)

    def test_feishu_sdk_repair_is_opt_in_and_requests_safe_close(self):
        from PySide6.QtWidgets import QMessageBox
        from unittest.mock import Mock
        from src.services.feishu_dependency_repair import FeishuDependencyRepair

        lease, installer = Mock(), Mock()

        def repair(root, gate):
            return FeishuDependencyRepair(root, gate, installer=installer, lease_factory=lambda _: lease)

        controller = self.controller.feishu_repair
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
            controller.open()
        self.assertEqual(confirm.call_args.args[-1], QMessageBox.StandardButton.No)
        self.assertIsNone(controller.dialog)
        installer.assert_not_called()
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                patch('src.services.qt_feishu_repair.find_spec', return_value=None), \
                patch('src.services.qt_feishu_repair.FeishuDependencyRepair', side_effect=repair), \
                patch('src.services.feishu_dependency_repair.source_environment', return_value=self.root):
            controller.open()
            self.assertTrue(controller.dialog.isVisible())
            self.assertFalse(controller.dialog.close())
            self.wait_for(lambda: self.controller.adapter.closed.is_set())
        self.assertTrue(self.controller.closing)
        self.assertTrue(controller.restart_requested)
        installer.assert_called_once()
        lease.close.assert_called_once()

    def test_platform_binding_copies_only_the_current_waiting_message(self):
        from PySide6.QtWidgets import QApplication, QToolTip
        from src.services.qt_workspace_adapter import ProjectCommandResult

        self.controller.submit('create', self.root / 'binding-copy', '绑定消息验证')
        self.wait_for(lambda: self.controller._current() is not None)
        for kind, platform in (('feishu', '飞书'), ('dingtalk', '钉钉')):
            self.controller.open_platform_configuration(kind)
            dialog = self.controller.platform_configuration_dialog
            self.wait_for(lambda: dialog.view is not None)
            feedback = dialog.feedback
            dialog.timer.setInterval(60000)  # Deliver deterministic polling results below.

            def state(code, candidate=None, error=''):
                dialog.handle_result(ProjectCommandResult(dialog.request, 'platform_binding_state',
                    error=error, payload=dict(code=code, candidate=candidate)))

            with self.subTest(platform=platform), patch.object(QApplication, 'clipboard') as clipboard, \
                    patch.object(QToolTip, 'showText', wraps=QToolTip.showText) as tip, \
                    patch.object(self.controller, 'submit') as submit, \
                    patch.object(self.controller.adapter, '_record') as log:
                clip = clipboard.return_value
                clip.text.return_value = '绑定 ABCD1234'
                feedback.message.setFixedWidth(110)
                state('ABCD1234')
                self.app.processEvents()
                self.assertTrue(feedback.message.text().endswith('…'))
                self.assertIn(feedback.text(), feedback.toolTip())
                self.assertIn('点击复制绑定消息', feedback.toolTip())
                self.assertEqual(feedback.message.cursor().shape(), Qt.CursorShape.PointingHandCursor)
                QTest.mouseClick(feedback.message, Qt.MouseButton.RightButton)
                clip.setText.assert_not_called()
                for widget in (feedback.message, feedback.status_icon, feedback):
                    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)
                    clip.setText.assert_called_with('绑定 ABCD1234')
                    self.assertIn('已复制绑定消息', QToolTip.text())
                    self.assertEqual(tip.call_args.args[-1], 1500)
                    state('ABCD1234')
                    self.assertEqual(feedback.state, 'waiting')
                self.assertEqual(clip.setText.call_count, 3)
                self.assertIn(platform, log.call_args.args[0].message)
                self.assertNotIn('ABCD1234', log.call_args.args[0].message)
                QTest.mousePress(feedback.message, Qt.MouseButton.LeftButton)
                state('8765DCBA')
                QTest.mouseRelease(feedback.message, Qt.MouseButton.LeftButton)
                self.assertEqual(clip.setText.call_count, 3)
                QTest.mouseClick(feedback.message, Qt.MouseButton.LeftButton)
                clip.setText.assert_called_with('绑定 8765DCBA')
                self.assertIn('复制失败', QToolTip.text())  # Clipboard still holds the old text.
                self.assertEqual(log.call_args.args[0].level, 'ERROR')
                clip.setText.side_effect = RuntimeError('clipboard unavailable')
                QTest.mouseClick(feedback.message, Qt.MouseButton.LeftButton)
                self.assertIn('复制失败', tip.call_args.args[1])
                clip.setText.reset_mock()
                for args in (('8765DCBA', {'group': 'g'}), ('',), ('', None, '轮询失败')):
                    state('8765DCBA')
                    state(*args)
                    self.assertNotIn('点击复制', feedback.toolTip())
                    self.assertNotEqual(feedback.cursor().shape(), Qt.CursorShape.PointingHandCursor)
                    QTest.mouseClick(feedback.message, Qt.MouseButton.LeftButton)
                clip.setText.assert_not_called()
                submit.assert_not_called()
                state('8765DCBA')
                dialog.cancel_binding_action.trigger()
                QTest.mouseClick(feedback.message, Qt.MouseButton.LeftButton)
                dialog.handle_result(ProjectCommandResult(dialog.request, 'platform_binding_cancel', payload=dialog.view))
                QTest.mouseClick(feedback.status_icon, Qt.MouseButton.LeftButton)
                clip.setText.assert_not_called()
                QToolTip.hideText()
            dialog.close()

    def test_platform_status_separates_notifications_and_refreshes_only_during_close(self):
        from types import SimpleNamespace
        from src.services.qt_workspace_adapter import ProjectCommandResult

        self.controller.submit('create', self.root / 'platform-status', '平台状态验证')
        self.wait_for(lambda: self.controller._current() is not None)
        service = self.controller.adapter._service
        store = service.platform_config('feishu')
        name = '挂测群<&>' * 32
        store.save(dict(store.load(), app_id='cli_fixture', app_secret='fixture', corp='tenant',
                        group='fixture', group_name=name, push_enabled=True))
        for _ in range(2):
            self.controller.open_platform_configuration('feishu')
            dialog = self.controller.platform_configuration_dialog
            self.wait_for(lambda: dialog.view is not None)
            self.assertIn('直连已停用 · 挂测通知已启用', dialog.connection.text())
            self.assertEqual(dialog.feedback.state, 'completed')
            self.assertEqual(dialog.feedback.text(), '已绑定群：' + name)
            self.assertTrue(dialog.feedback.message.text().endswith('…'))
            self.assertIn('挂测群&lt;&amp;&gt;' * 32, dialog.feedback.toolTip())
            self.assertFalse(dialog.timer.isActive())
            for button in (dialog.save_button, dialog.bind_button):
                self.assertFalse(button.isEnabled())
                self.assertEqual(button.toolTip(), '请先停用飞书挂测通知。')
            self.assertTrue(dialog.close())
        store.save(dict(store.load(), push_enabled=False, group_name='平台测试群'))

        for kind in ('feishu', 'dingtalk'):
            stream = SimpleNamespace(idle=False)
            with self.subTest(kind=kind), patch.object(service.platforms[kind], 'transport', stream):
                self.controller.open_platform_configuration(kind)
                dialog = self.controller.platform_configuration_dialog
                self.wait_for(lambda: dialog.view is not None)
                self.assertEqual(dialog.feedback.state, 'stopping')
                self.assertEqual(dialog.timer.interval(), 500)
                self.assertTrue(dialog.timer.isActive())
                self.assertFalse(dialog.save_button.isEnabled())
                self.assertIn('正在关闭', dialog.bind_button.toolTip())
                if kind == 'feishu':
                    dialog.handle_result(ProjectCommandResult(dialog.request, 'platform_binding_confirm', payload=dialog.view))
                    self.assertIn('群绑定成功', dialog.feedback.text())
                    dialog._closing_since -= 16
                    self.wait_for(lambda: dialog.feedback.state == 'warning')
                    self.assertEqual(dialog.timer.interval(), 2000)
                    self.assertFalse(dialog.save_button.isEnabled())
                    self.assertIn('尚未关闭', dialog.feedback.text())
                    stream.idle = True
                    self.wait_for(dialog.save_button.isEnabled)
                    self.assertEqual(dialog.feedback.text(), '群绑定成功：平台测试群')
                    self.assertEqual(dialog.feedback.state, 'completed')
                else:
                    dialog.handle_result(ProjectCommandResult(dialog.request, 'platform_binding_cancel', payload=dialog.view))
                    self.assertIn('已取消群绑定', dialog.feedback.text())
                    dialog.poll()
                    self.assertIsNotNone(dialog._refresh_id)
                    dialog.peer_check.trigger()
                    self.wait_for(lambda: '仅本机项目模式' in dialog.feedback.text())
                    receipt = dialog.feedback.text()
                    stream.idle = True
                    self.wait_for(dialog.save_button.isEnabled)
                    self.assertEqual(dialog.feedback.text(), receipt)
                self.assertTrue(dialog.bind_button.isEnabled())
                self.assertEqual(dialog.save_button.toolTip(), '')
                self.assertFalse(dialog.timer.isActive())
                self.assertTrue(dialog.close())

    def test_platform_close_refresh_preserves_input_trial_receipt_and_immediate_exit(self):
        from types import SimpleNamespace
        from src.services.qt_workspace_adapter import ProjectCommandResult

        self.controller.submit('create', self.root / 'refresh-exit', '状态复查')
        self.wait_for(lambda: self.controller._current() is not None)
        stream = SimpleNamespace(idle=False)
        with patch.object(self.controller.adapter._service.platforms['feishu'], 'transport', stream):
            self.controller.open_platform_configuration('feishu')
            dialog = self.controller.platform_configuration_dialog
            self.wait_for(lambda: dialog.view is not None)
            dialog.handle_result(ProjectCommandResult(dialog.request, 'platform_binding_state',
                payload=dict(code='', candidate=None, view=dialog.view)))
            self.assertIn('已结束或过期', dialog.feedback.text())
            with patch.object(self.controller, 'submit', side_effect=[8101, 8102]) as submit:
                dialog._binding_request('platform_trial_start')
                dialog.handle_result(ProjectCommandResult(8101, 'platform_trial_start',
                    payload=dict(busy=True, message='正在试发')))
                self.assertEqual(dialog.timer.interval(), 500)
                dialog.poll()
                submit.assert_called_with('platform_trial_state', dialog.project_id, 'feishu')
                dialog.handle_result(ProjectCommandResult(8102, 'platform_trial_state',
                    payload=dict(busy=False, message='已试发', state='completed')))
            self.assertEqual(dialog.feedback.text(), '已试发')
            dialog.fields['app_id'].setText('cli_unsaved')
            stream.idle = True
            self.wait_for(dialog.save_button.isEnabled)
            self.assertEqual(dialog.feedback.text(), '已试发')
            self.assertEqual(dialog.fields['app_id'].text(), 'cli_unsaved')
            self.assertFalse(dialog.bind_button.isEnabled())
            dialog.fields['app_id'].clear()
            self.assertTrue(dialog.close())

            stream.idle = False
            self.controller.open_platform_configuration('feishu')
            dialog = self.controller.platform_configuration_dialog
            self.wait_for(lambda: dialog.view is not None)
            store = self.controller.adapter._service.platform_config('feishu')
            store.save(dict(store.load(), app_id='cli_external_change', app_secret='fixture'))
            stream.idle = True
            self.wait_for(lambda: dialog.feedback.state == 'warning')
            self.assertIn('配置已变化', dialog.feedback.text())
            self.assertFalse(dialog.timer.isActive())
            self.assertFalse(dialog.save_button.isEnabled())
            self.assertEqual(dialog.fields['app_id'].text(), '')
            self.assertTrue(dialog.close())

            stream.idle = False
            self.controller.open_platform_configuration('feishu')
            dialog = self.controller.platform_configuration_dialog
            self.wait_for(lambda: dialog.view is not None)
            dialog.poll()
            self.assertIsNotNone(dialog._refresh_id)
            self.assertTrue(dialog.close())
            self.assertFalse(dialog.timer.isActive())
            self.assertIsNone(self.controller.platform_configuration_dialog)

    def test_platform_credential_dialog_masks_secret_and_saves_only_after_confirmation(self):
        from PySide6.QtWidgets import QLineEdit, QMessageBox

        self.controller.submit('create', self.root / 'platform-project', '接入验证项目')
        self.wait_for(lambda: self.controller._current() is not None)
        self.controller.open_platform_configuration('feishu')
        dialog = self.controller.platform_configuration_dialog
        self.wait_for(lambda: dialog.view is not None)
        self.assertEqual(dialog.fields['app_secret'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(dialog.fields['app_secret']))
        dialog.fields['app_id'].setText('cli_fixture')
        dialog.fields['app_secret'].setText('fixture-secret')
        store = self.controller.adapter._service.platform_config('feishu')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            dialog.save_button.click()
        self.assertFalse(store.path.exists())
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as confirm:
            dialog.save_button.click()
        self.assertEqual(confirm.call_args.args[-1], QMessageBox.StandardButton.No)
        self.wait_for(lambda: dialog.feedback.text().startswith('已保存。'))
        self.assertEqual(dialog.fields['app_secret'].text(), '')
        self.assertFalse(store.load()['enabled'])
        dialog.peer_check.trigger()
        self.wait_for(lambda: '仅本机项目模式' in dialog.feedback.text())
        from uuid import uuid4
        from src.services.qt_peer_settings import settings_path
        service = self.controller.adapter._service
        store.save(dict(store.load(), corp='fixture-tenant', group='fixture-group'))
        service.set_remote_projects([self.controller._current().project_id])
        with patch.dict(os.environ, LOCALAPPDATA=str(self.root)):
            dialog.peer_edit.trigger()
            self.wait_for(lambda: dialog.peer_editor is not None and dialog.peer_editor.isVisible())
            editor = dialog.peer_editor
            self.assertTrue(editor.fields['instance_id'].isReadOnly())
            self.assertFalse(editor.private.isChecked())
            self.assertFalse(editor.projects.isEnabled())
            self.assertEqual(editor.table.cellWidget(0, 4).echoMode(), QLineEdit.EchoMode.Password)
            self.assertIsNotNone(password_eye(editor.table.cellWidget(0, 4)))
            editor.enabled.setChecked(True)
            from PySide6.QtWidgets import QTabWidget
            editor.findChild(QTabWidget).setCurrentIndex(1)
            self.app.processEvents()
            secret_field = editor.table.cellWidget(0, 4)
            eye = password_eye(secret_field)
            QTest.mouseClick(eye, Qt.LeftButton)
            self.assertEqual(secret_field.echoMode(), QLineEdit.EchoMode.Normal)
            for field in (secret_field, editor.table.cellWidget(0, 6)):
                field.setText(field.placeholderText())
                assert_full_editor_text(self, field)
                field.clear()
            QTest.mouseClick(eye, Qt.LeftButton)
            self.assertEqual(secret_field.echoMode(), QLineEdit.EchoMode.Password)
            editor.private.setChecked(True)
            self.assertTrue(editor.projects.isEnabled())
            editor.projects.item(0).setCheckState(Qt.CheckState.Checked)
            editor.fields['members'].setText('group-member')
            editor.fields['private_members'].setText('private-member')
            editor.fields['host'].setText('127.0.0.1')
            editor.vpn.setChecked(True)
            editor.table.item(0, 0).setText(str(uuid4()))
            editor.table.item(0, 1).setText('127.0.0.2')
            secret = uuid4().hex
            editor.table.cellWidget(0, 4).setText(secret)
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
                editor.confirm()
            self.assertFalse(settings_path(service).exists())
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
                editor.confirm()
            self.wait_for(lambda: dialog.feedback.text().startswith('测试电脑配置已保存'))
            stored = settings_path(service).read_text(encoding='utf-8')
            self.assertNotIn(secret, stored)
            self.assertTrue(json.loads(stored)['feishu_private'])
            self.assertIsNone(service.peer_runtime)
        self.assertTrue(dialog.close())

    def test_qt_controlled_extension_preview_starts_unchecked_and_approves_only_reviewed_hash(self):
        from PySide6.QtWidgets import QFileDialog

        self.controller.submit('create', self.root / 'extension-project', '审阅项目')
        self.wait_for(lambda: self.controller._current() is not None)
        self.controller.open_extensions()
        dialog = self.controller.extensions_dialog
        self.wait_for(dialog.import_button.isEnabled)
        path = self.root / 'review.json'
        fixture = dict(id='local_fixture', name='查询通道', version='1', description='模拟审阅',
                       target_capability='channels.list', input_schema=dict(type='object', additionalProperties=False),
                       arguments={}, bindings={}, allowed_channels=[1])
        path.write_text(json.dumps(fixture, ensure_ascii=False), encoding='utf-8')
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(path), 'JSON')):
            dialog.import_button.click()
        self.wait_for(lambda: dialog.review is not None)
        self.assertFalse(dialog.review.accepted_review.isChecked())
        self.assertFalse(dialog.review.approve.isEnabled())
        dialog.review.accepted_review.setChecked(True)
        dialog.review.approve.click()
        self.wait_for(lambda: dialog.rows.count() == 1)
        self.assertIn('local_fixture', dialog.rows.item(0).text())
        self.assertTrue(dialog.close())

    def test_feishu_notification_network_preserves_drafts_and_checks_adapter(self):
        from PySide6.QtWidgets import QMessageBox
        from unittest.mock import Mock

        service = self.controller.adapter._service
        network = service.feishu_notification_network
        network.actual = '办公有线（192.0.2.21）'
        sender = Mock(pending_retries=3)
        network.register(sender)
        adapter = dict(name='办公有线', ip='192.0.2.21', index=8, guid='abcd-1234')
        self.controller.open_platform_configuration('feishu')
        dialog = self.controller.platform_configuration_dialog
        self.wait_for(dialog.network_action.isEnabled)
        self.assertFalse(dialog.project_id)
        self.assertFalse(dialog.save_button.isEnabled())
        with patch('src.core.feishu_network.list_adapters', return_value=[adapter]):
            dialog.network_action.trigger()
            self.wait_for(lambda: dialog.network_editor is not None and dialog.network_editor.isVisible())
        editor = dialog.network_editor
        self.assertEqual(editor.mode.currentData(), 'auto')
        self.assertEqual(editor.actual.text(), network.actual)
        self.assertEqual(editor.pending.text(), '3 条')
        self.assertFalse(editor.adapter.isVisible())
        editor.mode.setCurrentIndex(editor.mode.findData('fixed'))
        self.app.processEvents()
        self.assertTrue(editor.adapter.isVisible())
        self.assertFalse(editor.save_button.isEnabled())
        editor.adapter.setCurrentIndex(0)
        self.assertIn(adapter['ip'], editor.adapter.currentText())
        self.assertIn(adapter['name'], editor.adapter.currentText())
        self.assertNotIn(adapter['guid'], editor.adapter.currentText())
        self.assertFalse(editor.adapter.geometry().intersects(editor.actual.geometry()))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as question:
            editor.save_button.click()
        self.assertEqual(question.call_args.args[-1], QMessageBox.StandardButton.No)
        self.assertFalse(network.path.exists())
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                patch('src.core.feishu_network.adapters_ipv4', return_value=[]) as current:
            editor.save_button.click()
            self.assertFalse(editor.save_button.isEnabled())
            self.wait_for(lambda: editor.feedback.state == 'error')
            self.assertFalse(network.path.exists())
            self.assertTrue(editor.isVisible())
            current.return_value = [dict(adapter, up=True, addresses=[(adapter['ip'], 24)])]
            editor.save_button.click()
            self.wait_for(lambda: dialog.network_editor is None)
        self.assertEqual(json.loads(network.path.read_text(encoding='utf-8')), dict(mode='fixed', guid=adapter['guid']))
        self.assertEqual(dialog.feedback.state, 'completed')
        self.assertTrue(dialog.close())

        self.controller.submit('create', self.root / 'connection-project', '通知出口')
        self.wait_for(lambda: self.controller._current() is not None)
        self.controller.open_platform_configuration('feishu')
        dialog = self.controller.platform_configuration_dialog
        self.wait_for(dialog.network_action.isEnabled)
        dialog.fields['app_id'].setText('cli_unsaved')
        with patch('src.core.feishu_network.list_adapters', return_value=[]):
            dialog.network_action.trigger()
            self.wait_for(lambda: dialog.network_editor is not None)
        editor = dialog.network_editor
        self.assertEqual(editor.mode.currentData(), 'fixed')
        self.assertFalse(editor.save_button.isEnabled())
        self.assertEqual(editor.feedback.state, 'warning')
        editor.mode.setCurrentIndex(editor.mode.findData('system'))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            editor.save_button.click()
            self.wait_for(lambda: dialog.network_editor is None)
        self.assertEqual(json.loads(network.path.read_text(encoding='utf-8')), dict(mode='system', guid=''))
        self.assertEqual(dialog.fields['app_id'].text(), 'cli_unsaved')
        self.assertFalse(service.platform_config('feishu').path.exists())
        dialog.fields['app_id'].clear()
        self.assertTrue(dialog.close())
        self.controller.open_platform_configuration('dingtalk')
        dialog = self.controller.platform_configuration_dialog
        self.wait_for(lambda: dialog.view is not None)
        self.assertFalse(dialog.network_action.isVisible())
        self.assertTrue(dialog.close())

    def test_qt_feishu_automatic_notifications_require_local_confirmation(self):
        from PySide6.QtWidgets import QMessageBox

        self.controller.submit('create', self.root / 'notification-project', '通知项目')
        self.wait_for(lambda: self.controller._current() is not None)
        project = self.controller._current()
        service = self.controller.adapter._service
        context = service.projects.opened[project.project_id]
        (context.config_dir / 'test_project_config.ini').write_text(
            '[project_info]\nproject_name=通知项目\n', encoding='utf-8')
        original_revision = context.saved_root
        self.controller.submit('save', project.project_id)
        self.wait_for(lambda: context.saved_root != original_revision)
        store = service.platform_config('feishu')
        store.save(dict(store.defaults(), app_id='cli_fixture', app_secret='fixture-secret',
                        group='confirmed-group', corp='tenant', group_name='群'))
        self.controller.open_platform_configuration('feishu')
        dialog = self.controller.platform_configuration_dialog
        self.wait_for(dialog.notify_action.isEnabled)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            dialog.notify_action.trigger()
        self.assertFalse(store.load()['push_enabled'])
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as confirm:
            dialog.notify_action.trigger()
        self.assertIn('confirmed-group', confirm.call_args.args[2])
        self.wait_for(lambda: dialog.view['notifications_enabled'])
        self.assertTrue(store.load()['push_enabled'])
        self.assertFalse(store.load()['enabled'])
        self.assertEqual(dialog.feedback.state, 'completed')
        self.assertEqual(dialog.feedback.text(), '挂测通知已启用。已绑定群：群')
        self.assertFalse(dialog.timer.isActive())
        self.assertTrue(dialog.trial_action.isEnabled())
        self.assertTrue(dialog.notify_action.isEnabled())
        self.assertTrue(dialog.close())

    def test_qt_history_requests_safe_stop_only_after_local_confirmation(self):
        from PySide6.QtWidgets import QMessageBox
        from src.models.qt_log_history import HistoryJob, HistoryPage
        from src.ui.qt.log_history_dialog import LogHistoryDialog

        self.controller.submit('create', self.root / 'job-project', '任务项目')
        self.wait_for(lambda: self.controller._current() is not None)
        dialog = LogHistoryDialog(self.controller._current(), self.window)
        dialog.show()
        dialog.show_jobs(HistoryPage((HistoryJob('active-fixture', 'aging.start', 'running', 'now'),), None))
        receipts = []
        dialog.stop_requested.connect(receipts.append)
        self.assertTrue(dialog.stop_action.isEnabled())
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
            dialog.stop_action.trigger()
        self.assertEqual(confirm.call_args.args[-1], QMessageBox.StandardButton.No)
        self.assertFalse(receipts)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.stop_action.trigger()
        self.assertEqual(receipts, ['active-fixture'])
        dialog.show_job_state('active-fixture', 'stop_requested')
        dialog.set_busy(False)
        self.assertFalse(dialog.stop_action.isEnabled())
        self.assertTrue(dialog.close())

    def wait_for(self, predicate):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            self.scope.app.processEvents()
            if predicate():
                return
            # QTest.qWait holds the binding's GIL on this PySide version;
            # QApplication.exec normally releases it. Yield explicitly while
            # this test pumps events so the real file worker can make progress.
            time.sleep(.01)
        self.fail('Qt project result did not arrive: ' + self.window.statusBar().currentMessage() +
                  ' / ' + self.window.mode_label.text())

    def close_workspace(self):
        from PySide6.QtWidgets import QMessageBox
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            for dialog in tuple(self.controller.configuration_editors.values()):
                dialog.close()
            for dialog in tuple(self.controller.ai_chat.case_windows.values()):
                dialog.close()
        self.controller.timer.stop()
        self.window._close_coordinator = None
        if not self.controller.adapter.closed.is_set():
            self.controller.adapter.begin_close({p.project_id: 'discard' for p in self.window.projects})
        self.assertTrue(self.controller.adapter.wait_closed(5))
        self.window.close()

    def test_workbench_shortcuts_bind_original_project_and_task(self):
        from PySide6.QtWidgets import QMessageBox
        from dataclasses import replace
        from src.models.workbench_presentation import SavedChannelBinding
        from src.services.project_model_presets import ProjectModelPresets
        from src.services.capability_jobs import CapabilityJobs
        from types import SimpleNamespace
        controller, window = self.controller, self.window
        controller.submit('create', self.root / 'scope', '快捷操作')
        self.wait_for(lambda: bool(window.selected_project))
        project = controller._current()
        key = project.project_id
        detail = window.detail
        self.assertNotIn('原型', detail.pipeline_button.toolTip())
        self.assertIn('确认', detail.pipeline_button.toolTip())
        self.assertIn(detail.config_toggle.text(), ('查看配置', '收起配置'))
        self.assertEqual(detail.quick_config.text(), '测试配置…')
        self.assertIs(detail.edit_button, detail.quick_config)
        destination = self.root / '交接摘要.txt'
        with patch('PySide6.QtWidgets.QFileDialog.getSaveFileName', return_value=(str(destination), '')):
            detail.results.menu().actions()[-1].trigger()
        self.wait_for(lambda: not controller._log_export_pending)
        summary = destination.read_text(encoding='utf-8-sig')
        self.assertIn('DUTPilot · 交接摘要', summary)
        self.assertIn('快捷操作', summary)
        self.assertNotIn('已通过', summary)
        self.assertEqual(window.statusBar().feedback.state, 'completed')
        detail.feedback_requested.emit(key, '交接摘要已复制')
        self.assertEqual(window.statusBar().feedback.state, 'completed')
        origin = replace(project, run_id='older')
        with patch.object(controller.log_history, 'locate') as locate:
            controller._shortcut('logs', origin, 1, None)
            locate.assert_not_called()
            self.assertEqual(window.statusBar().feedback.state, 'error')
        row = SavedChannelBinding(1, True, '', 'COM3', '')
        window.set_projects((replace(project, dut='Model-A', saved_channel_bindings=(row,)),))
        self.assertIn('DUT01', detail.preparation.text())
        window.dashboard.search.setText('model-a')
        self.assertEqual(window.dashboard.proxy.rowCount(), 1)
        window.dashboard.summary.linkActivated.emit('attention')
        self.assertEqual(window.dashboard.state_filter.currentData(), 'attention')
        window.dashboard.matches.click()
        self.assertEqual(window.dashboard.proxy.rowCount(), 1)
        window.set_projects((project,))
        jobs = CapabilityJobs(self.root / 'scope' / 'history' / 'ai' / 'business', SimpleNamespace())
        try:
            with jobs.db:
                for index in range(53):
                    jobs.db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (f'task-{index}', f'task-{index}', '', 'fixture', '', 'aging.start', 'succeeded',
                         '', index, index, '{}', 'null'))
            jobs.event('task-0', 'aging', '{"channel":1,"text":"matched"}')
            jobs.event('task-0', 'aging', '{"channel":2,"text":"excluded"}')
        finally:
            jobs.close()
        controller.log_history.locate(key, 'task-0', 1)
        history = controller.log_history.windows[key]
        self.wait_for(lambda: not history.busy)
        self.assertEqual(history.jobs.currentData(), 'task-0')
        self.assertEqual(history.logs.scope.currentData(), 1)
        self.assertIn('matched', history.logs.text.toPlainText())
        self.assertNotIn('excluded', history.logs.text.toPlainText())
        self.assertIs(history.job_operations.menu(), history.job_menu)
        history.close()
        store = ProjectModelPresets(self.root / 'workspace')
        store.save(dict(model='LAB-T1', test_type='service_aging', optional_steps=[],
                        type_config={'target_hours': 48, 'collectors': []}), 0)
        window.templates_button.click()
        page = window.templates_page
        self.wait_for(lambda: controller.project_wizard.catalog_request is None)
        self.assertIn('48', page.plan.text(), (page.models.count(), page.models.toolTip(), page.models.currentIndex()))
        page.create.click()
        self.wait_for(lambda: controller.project_wizard.dialog and not controller.project_wizard.dialog.busy)
        wizard = controller.project_wizard.dialog
        self.assertEqual(wizard.model.text(), 'LAB-T1')
        self.assertEqual(wizard.test_type.currentData(), 'service_aging')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            wizard.reject()

    def test_qt_navigation_opens_saved_template_sources_and_cached_devices(self):
        from dataclasses import replace
        from src.services.qt_host_inventory import HostInventoryReading

        window, controller = self.window, self.controller
        self.assertEqual(window.navigation_model.item(0).text(), '活动项目（0）')
        self.assertIn('0 个项目', window.project_status.text())
        QTest.mouseClick(window.templates_button, Qt.MouseButton.LeftButton)
        self.assertTrue(window.templates_page.empty.isVisible())
        self.assertIs(window.pages.currentWidget(), window.templates_page)
        self.assertTrue(window.templates_button.isChecked())
        self.assertFalse(window.overview_button.isChecked())
        QTest.mouseClick(window.templates_button, Qt.MouseButton.LeftButton)
        self.assertIs(window.pages.currentWidget(), window.dashboard)
        self.assertFalse(window.templates_button.isChecked())
        self.assertTrue(window.overview_button.isChecked())
        QTest.mouseClick(window.templates_button, Qt.MouseButton.LeftButton)
        self.assertIs(window.pages.currentWidget(), window.templates_page)
        self.assertTrue(window.templates_button.isChecked())
        self.assertFalse(window.overview_button.isChecked())
        names = ('source-a', 'source-b')
        for count, folder in enumerate(names, 1):
            controller.submit('create', self.root / folder, '同名配置来源')
            self.wait_for(lambda: len(window.projects) == count and bool(window.selected_project))
        before = {folder: (self.root / folder / 'project.linecheck.json').read_bytes() for folder in names}
        self.assertIn(controller.duplicate_action, window.project_management_button.menu().actions())
        self.assertIs(window.sidebar_settings_button.menu(), window.settings_button.defaultAction().menu())
        self.assertIn(controller.history_action, window.history_button.menu().actions())
        self.assertIn(controller.archived_logs_action, window.history_button.menu().actions())

        window.sidebar_search.setText('未匹配的名字')
        window.templates_button.click()
        page = window.templates_page
        self.assertIs(window.pages.currentWidget(), page)
        self.assertEqual(window.selected_project, '')
        self.assertEqual(page.model.rowCount(), 2)
        self.assertEqual({page.model.index(i, 0).data() for i in range(2)},
                         {'同名配置来源（source-a）', '同名配置来源（source-b）'})
        first, second = (page.model.index(i, 0).data(Qt.ItemDataRole.UserRole) for i in range(2))
        self.assertNotEqual(first, second)
        expected = next(project for project in window.projects if project.project_id == first)
        self.assertTrue(expected.saved_revision)
        self.assertEqual(page.model.index(0, 1).data(Qt.ItemDataRole.ToolTipRole), expected.saved_revision)
        QTest.mouseClick(window.templates_button, Qt.MouseButton.LeftButton)
        self.assertIs(window.pages.currentWidget(), window.dashboard)
        self.assertFalse(window.templates_button.isChecked())
        self.assertTrue(window.overview_button.isChecked())
        QTest.mouseClick(window.templates_button, Qt.MouseButton.LeftButton)
        self.assertIs(window.pages.currentWidget(), page)
        self.assertTrue(window.templates_button.isChecked())
        self.assertFalse(window.overview_button.isChecked())
        self.assertEqual(page.model.rowCount(), 2)
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            self.assertTrue(window.grab().save(str(Path(directory) / 'saved-project-template-index.png')))
        original = window.projects
        last = replace(expected, dirty=True)
        window.set_projects((*original, last))
        self.assertEqual(len(window.projects), 2)
        self.assertEqual(page.model.rowCount(), 2)
        self.assertEqual(page.model.index(0, 2).data(), '有未保存更改')
        self.assertEqual(window.navigation_model.item(1).rowCount(), 2)
        window.set_projects(original)
        page.table.setCurrentIndex(page.model.index(0, 1))
        QTest.keyClick(page.table, Qt.Key.Key_Return)
        self.assertEqual(window.selected_project, first)
        self.assertIs(window.pages.currentWidget(), window.detail)
        self.assertFalse(window.templates_button.isChecked())
        self.assertFalse(window.overview_button.isChecked())
        self.assertEqual({folder: (self.root / folder / 'project.linecheck.json').read_bytes() for folder in names},
                         before)
        window.sidebar_search.clear()
        group = window.navigation_model.index(0, 0)
        QTest.mouseClick(window.navigation.viewport(), Qt.MouseButton.LeftButton,
                         pos=window.navigation.visualRect(group).center())
        self.assertIs(window.pages.currentWidget(), window.dashboard)
        self.assertEqual(window.dashboard.proxy.rowCount(), 0)
        window.overview_button.click()
        self.assertEqual(window.dashboard.proxy.rowCount(), 2)
        window.toggle_sidebar()
        self.assertFalse(window.sidebar.isVisible())
        window.toggle_sidebar()
        self.assertTrue(window.sidebar_devices_button.isVisible())

        reading = HostInventoryReading(('COM171',), ())
        with patch('src.services.qt_workspace_adapter.read_host_inventory', return_value=reading) as read:
            window.sidebar_devices_button.click()
            dialog = controller.device_inventory_dialog
            self.assertIsNotNone(dialog)
            self.assertIsNone(controller._inventory_request)
            read.assert_not_called()
            dialog.refresh_button.click()
            self.wait_for(lambda: dialog.ports.rowCount() == 1 and dialog.refresh_button.isEnabled())
            dialog.close()
            window.sidebar_devices_button.click()
            self.assertEqual(controller.device_inventory_dialog.ports.item(0, 0).text(), 'COM171')
            self.assertEqual(read.call_count, 1)
            controller.device_inventory_dialog.close()

    def test_qt_device_management_shows_readonly_inventory_and_active_workspace_leases(self):
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.network_adapter import AdapterIdentity
        from src.services.qt_host_inventory import HostInventoryReading

        identities = (AdapterIdentity('VLAN171', '{6bcb3b12-76f5-4074-a56e-32e120e539af}', 'Up'),
                      AdapterIdentity('实验室网卡', '{23bbf243-b27e-4e15-bd02-af44ae00ade7}', 'Down'))
        readings = (HostInventoryReading(('COM171', 'COM172'), identities), HostInventoryReading((), None))
        with patch('src.services.qt_workspace_adapter.read_host_inventory', side_effect=readings) as read:
            self.assertTrue(self.window.devices_action.isEnabled())
            self.window.devices_action.trigger()
            dialog = self.controller.device_inventory_dialog
            self.assertIsNotNone(dialog)
            self.assertEqual(dialog.bindings.horizontalHeaderItem(1).text(), '样机')
            self.wait_for(lambda: dialog.adapters.rowCount() == 2 and dialog.refresh_button.isEnabled())
            self.assertEqual(dialog.adapters.item(0, 2).text(), identities[0].interface_guid)
            self.assertEqual(dialog.ports.item(1, 0).text(), 'COM172')
            self.window.devices_action.trigger()
            self.assertIs(self.controller.device_inventory_dialog, dialog)
            self.assertEqual(read.call_count, 1)

            self.controller.submit('create', self.root / 'inventory-project', '模拟开关机项目')
            self.wait_for(lambda: len(self.window.projects) == 1)
            project = self.window.projects[0]
            workspace = self.controller.adapter._service
            context = workspace.projects.opened[project.project_id]
            config = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
            config.save([ChannelConfig('channel_7', vlan_name='VLAN171', serial_port='COM171', enabled=True)],
                        power_serial_port='COM172')
            self.controller.submit('save', project.project_id)
            self.wait_for(lambda: dialog.bindings.rowCount() == 1)
            self.assertEqual([dialog.bindings.item(0, i).text() for i in range(5)],
                             ['模拟开关机项目', 'DUT07', '已选', 'VLAN171', 'COM171'])
            self.assertEqual(dialog.bindings.item(0, 5).text(), 'COM172 / CH7')
            self.assertEqual(dialog.ports.item(1, 1).text(), '无活动租约')

            resources = workspace.resources
            from src.services.workspace_resources import power_registration_owner

            owner = 'native-inventory-fixture'
            power_key = 'power-channel:com172:4'
            registered = power_registration_owner(project.project_id, power_key)
            resources.acquire(registered, project.project_id, project.name, (power_key,))
            resources.acquire(owner, project.project_id, project.name, ('adapter:VLAN171', 'power:COM171', power_key))
            try:
                held = '已持有 · ' + project.name
                self.wait_for(lambda: dialog.adapters.item(0, 3).text() == held)
                self.assertEqual(dialog.ports.item(0, 1).text(), held)
                self.assertEqual(dialog.ports.item(1, 1).text(), 'CH4 · ' + held)
                self.assertEqual(dialog.adapters.item(1, 3).text(), '无活动租约')
                output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
                if output:
                    self.assertTrue(dialog.grab().save(str(Path(output) / 'device-inventory.png')))
                dialog.refresh_button.click()
                self.wait_for(lambda: '读取失败' in dialog.adapter_status.text() and dialog.refresh_button.isEnabled())
                self.assertEqual(dialog.adapters.rowCount(), 2)
                self.assertEqual(dialog.ports.rowCount(), 0)
                self.assertEqual(read.call_count, 2)
            finally:
                resources.release(owner)
                resources.release(registered)
            self.wait_for(lambda: dialog.adapters.item(0, 3).text() == '无活动租约')
            dialog.close()
            self.assertIsNone(self.controller.device_inventory_dialog)
            self.window.devices_action.trigger()
            self.assertEqual(self.controller.device_inventory_dialog.adapters.rowCount(), 2)
            self.assertEqual(read.call_count, 2)
            self.controller.device_inventory_dialog.close()

            self.controller.submit('create', self.root / 'second-inventory', '第二项目')
            self.wait_for(lambda: len(self.window.projects) == 2)
            second = next(p for p in self.window.projects if p.project_id != project.project_id)
            second_config = ChannelConfigStore(workspace.projects.opened[second.project_id].config_dir / 'network_card_ip.ini')
            second_config.save([ChannelConfig('channel_3', enabled=True)], power_serial_port='')
            config.save_power_mapping([
                ChannelConfig('channel_1', enabled=True, power_com='COM102', power_channel='1'),
                ChannelConfig('channel_3', enabled=True, power_com='COM104', power_channel='10'),
                ChannelConfig('channel_10', enabled=True, power_com='COM102', power_channel='2'),
            ])
            self.controller.submit('save', second.project_id)
            self.controller.submit('save', project.project_id)
            self.window.devices_action.trigger()
            table = self.controller.device_inventory_dialog.bindings
            self.wait_for(lambda: table.rowCount() == 4)
            rows = {tuple(table.item(i, col).text() for col in (0, 1, 5)) for i in range(table.rowCount())}
            self.assertEqual(rows, {(project.name, 'DUT01', 'COM102 / CH1'), (project.name, 'DUT03', 'COM104 / CH10'),
                                    (project.name, 'DUT10', 'COM102 / CH2'), (second.name, 'DUT03', '未配置')})
            second_context = workspace.projects.opened[second.project_id]
            (second_context.saved_root / 'Auto_power_on_off_tool/config/network_card_ip.ini').unlink()
            self.wait_for(lambda: table.rowCount() == 3 and second.name in
                          self.controller.device_inventory_dialog.binding_status.text())
            self.assertTrue(all(table.item(row, 0).text() == project.name for row in range(3)))
            self.controller.device_inventory_dialog.close()

    def test_qt_remote_menus_offer_project_scope_and_platform_settings(self):
        settings = self.window.settings_action.menu()
        project = self.window.project_management_button.menu()
        for menu in (settings, project):
            self.assertIn(self.controller.remote_scope_action, menu.actions())
            self.assertFalse(any('多实例接入' in action.text() or '网关' in action.text() for action in menu.actions()))
        self.assertIn(self.controller.platform_settings_menu.menuAction(), settings.actions())
        self.assertTrue(self.controller.platform_settings_menu.isEnabled())
        self.controller.open_platform_configuration('feishu')
        dialog = self.controller.platform_configuration_dialog
        self.wait_for(lambda: dialog.peer_check.isEnabled())
        self.assertEqual(dialog.project_id, '')
        self.assertFalse(dialog.save_button.isEnabled())
        dialog.peer_check.trigger()
        self.wait_for(lambda: '仅本机项目模式' in dialog.feedback.text())
        self.assertTrue(dialog.close())

    def test_qt_table_sorting_keeps_source_rows_selection_and_preferences(self):
        import subprocess
        from PySide6.QtWidgets import QTreeWidget
        from src.ui.qt.column_widths import install_column_width_preferences, resizable_columns
        from src.ui.qt.device_inventory_dialog import _replace_rows, _table
        from src.ui.qt.table_sorting import SortableTreeItem

        previous = self.app.dutpilot_column_widths
        self.addCleanup(setattr, self.app, 'dutpilot_column_widths', previous)
        filename = self.root / 'sorting.ini'
        preferences = install_column_width_preferences(self.app, filename)
        columns = ('port', 'rate')

        def make_table():
            table = _table('sorting-test', columns, ('串口', '成功率'), (1,))
            table.setParent(self.window, Qt.WindowType.Window)
            table.resize(360, 220)
            table.show()
            _replace_rows(table, [('COM10', '—'), ('COM2', '9.9%'), ('COM1', '10.1%')], (10, 2, 1))
            self.app.processEvents()
            return table

        def click(header, column):
            pos = QPoint(header.sectionViewportPosition(column) + header.sectionSize(column) // 2,
                         header.height() // 2)
            QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=pos)
            self.app.processEvents()

        def ports():
            rows = table.verticalHeader()
            return [table.item(rows.logicalIndex(i), 0).text() for i in range(rows.count())]

        table = make_table()
        header = table.horizontalHeader()
        table.selectRow(0)
        click(header, 0)
        self.assertEqual(ports(), ['COM1', 'COM2', 'COM10'])
        self.assertEqual(table.currentItem().text(), 'COM10')
        click(header, 1)
        self.assertEqual(ports(), ['COM2', 'COM1', 'COM10'])
        click(header, 1)
        self.assertEqual(ports(), ['COM1', 'COM2', 'COM10'])
        _replace_rows(table, [('COM2', '11%'), ('COM10', '—'), ('COM1', '10.1%')], (2, 10, 1))
        self.app.processEvents()
        self.assertEqual(ports(), ['COM2', 'COM1', 'COM10'])
        self.assertEqual(table.currentItem().text(), 'COM10')
        table.column_widths.set_columns(columns, variant='second')
        self.assertEqual(ports(), ['COM2', 'COM10', 'COM1'])
        table.column_widths.set_columns(columns)
        self.assertEqual(ports(), ['COM2', 'COM1', 'COM10'])

        preferences.flush()
        stored = subprocess.check_output([sys.executable, '-c',
            'import sys; from PySide6.QtCore import QSettings; '
            'print(QSettings(sys.argv[1], QSettings.Format.IniFormat).value(sys.argv[2]))',
            str(filename), 'sorting/v1/devices/sorting-test/main'],
            text=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
        self.assertEqual(stored.strip(), 'desc/rate')
        table.close()
        reloaded = install_column_width_preferences(self.app, filename)
        table = make_table()
        self.assertEqual(ports(), ['COM1', 'COM2', 'COM10'])
        table.horizontalHeader().actions()[0].trigger()
        self.assertEqual(ports(), ['COM10', 'COM2', 'COM1'])
        reloaded.flush()
        self.assertNotIn('desc/rate', filename.read_text(encoding='utf-8'))

        tree = QTreeWidget(self.window)
        tree.setHeaderLabels(('工具', '证据'))
        resizable_columns(tree, 'test/tree', ('tool', 'evidence'))
        for i, name in enumerate(('DUT10', 'DUT2')):
            parent = SortableTreeItem(i, (name, ''))
            tree.addTopLevelItem(parent)
            for j, child in enumerate(('COM10', 'COM2')):
                parent.addChild(SortableTreeItem(j, (child, '')))
        tree.header().sectionClicked.emit(0)
        self.assertEqual(tree.topLevelItem(0).text(0), 'DUT2')
        self.assertEqual(tree.topLevelItem(0).child(0).text(0), 'COM2')
        tree.header().actions()[0].trigger()
        self.assertEqual(tree.topLevelItem(0).text(0), 'DUT10')
        self.assertEqual(tree.topLevelItem(0).child(0).text(0), 'COM10')

    def test_qt_column_widths_drag_restore_and_survive_column_switches(self):
        import subprocess

        from src.ui.qt.aging_inspection_preview import AgingInspectionPreview
        from src.ui.qt.column_widths import install_column_width_preferences

        previous = self.app.dutpilot_column_widths
        self.addCleanup(setattr, self.app, 'dutpilot_column_widths', previous)
        from PySide6.QtCore import QSettings
        filename = self.root / 'column-widths.ini'
        legacy = QSettings(str(filename), QSettings.Format.IniFormat)
        legacy.setValue('columns/v1/devices/serial/main/port', 142)
        legacy.setValue('columns/v2/devices/serial/main/port', 'nan')
        legacy.sync()
        preferences = install_column_width_preferences(self.app, filename)
        self.addCleanup(preferences.deleteLater)

        def drag(header, logical, delta):
            viewport = header.viewport()
            width = header.sectionSize(logical)
            pos = QPoint(header.sectionViewportPosition(logical) + width - 2, viewport.height() // 2)
            self.assertTrue(viewport.rect().contains(pos), (logical, pos, viewport.rect()))
            QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=pos)
            target = pos + QPoint(delta, 0)
            QTest.mouseMove(viewport, target, delay=20)
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=target)
            self.app.processEvents()
            self.assertEqual(header.sectionSize(logical), width + delta)
            return width + delta

        self.controller.open_device_inventory(refresh_initial=False)
        dialog = self.controller.device_inventory_dialog
        dialog.tabs.setCurrentIndex(1)
        self.app.processEvents()
        header = dialog.ports.horizontalHeader()
        self.assertEqual(header.sectionSize(0), 142)
        original_viewport = dialog.ports.viewport().width()
        saved_last = drag(header, 1, -62)
        saved_first = drag(header, 0, 83)
        self.assertFalse(header.isSortIndicatorShown())
        dialog.resize(dialog.width() - 160, dialog.height())
        self.app.processEvents()
        factor = dialog.ports.viewport().width() / original_viewport
        self.assertLess(factor, 1)
        self.assertEqual((header.sectionSize(0), header.sectionSize(1)),
                         (round(saved_first * factor), round(saved_last * factor)))
        self.assertGreater(dialog.ports.horizontalScrollBar().maximum(), 0)
        dialog.close()
        preferences.flush()
        self.assertTrue(filename.is_file())
        reopened_width = subprocess.check_output([sys.executable, '-c',
            'import sys; from PySide6.QtCore import QSettings; '
            'print(QSettings(sys.argv[1], QSettings.Format.IniFormat).value(sys.argv[2]))',
            str(filename), 'columns/v2/devices/serial/main/lease'],
            text=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
        self.assertAlmostEqual(float(reopened_width), saved_last / original_viewport)

        reloaded = install_column_width_preferences(self.app, filename)
        self.addCleanup(reloaded.deleteLater)
        self.controller.open_device_inventory(refresh_initial=False)
        dialog = self.controller.device_inventory_dialog
        dialog.tabs.setCurrentIndex(1)
        self.app.processEvents()
        header = dialog.ports.horizontalHeader()
        self.assertEqual((header.sectionSize(0), header.sectionSize(1)), (saved_first, saved_last))
        self.controller.submit('create', self.root / 'column-project', '新项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        self.assertEqual((header.sectionSize(0), header.sectionSize(1)), (saved_first, saved_last))
        dialog.close()

        reloaded.remember_ratios('columns/v2/devices/serial/main/port', (1.35,))
        self.controller.open_device_inventory(refresh_initial=False)
        dialog = self.controller.device_inventory_dialog
        dialog.tabs.setCurrentIndex(1)
        self.app.processEvents()
        self.assertEqual(dialog.ports.columnWidth(0), round(1.35 * dialog.ports.viewport().width()))
        self.assertGreater(dialog.ports.horizontalScrollBar().maximum(), 0)
        dialog.close()

        preview = AgingInspectionPreview('宽度测试', self.window)
        preview.show()
        self.app.processEvents()
        header = preview.table.horizontalHeader()
        single_width = drag(header, 0, 48)
        preview.views.setCurrentIndex(1)
        self.app.processEvents()
        self.assertEqual(header.count(), 4)
        comparison_width = drag(header, 0, 85)
        self.assertNotEqual(comparison_width, single_width)
        preview.views.setCurrentIndex(0)
        self.wait_for(lambda: header.sectionSize(0) == single_width)
        preview.views.setCurrentIndex(1)
        self.wait_for(lambda: header.sectionSize(0) == comparison_width)
        preview.close()

    def test_qt_device_resource_details_follow_real_leases_and_unresolved_protection(self):
        from PySide6.QtWidgets import QAbstractItemView

        controller = self.controller
        manager = controller.adapter._service.resources
        for suffix in ('a', 'b'):
            controller.submit('create', self.root / ('lease-project-' + suffix), '同名项目')
        self.wait_for(lambda: len(self.window.projects) == 2)
        a, b = self.window.projects
        with patch('src.services.qt_workspace_adapter.read_host_inventory') as read:
            self.window.sidebar_devices_button.click()
            dialog = controller.device_inventory_dialog
            self.assertEqual([dialog.tabs.tabText(i) for i in range(dialog.tabs.count())],
                             ['网卡', '串口', '项目通道', '资源保护'])
            dialog.tabs.setCurrentIndex(3)
            self.wait_for(lambda: '没有活动租约' in dialog.resource_status.text())
            table = dialog.resource_table
            self.assertEqual(table.rowCount(), 0)
            self.assertEqual(table.editTriggers(), QAbstractItemView.EditTrigger.NoEditTriggers)

            def records():
                return {tuple(table.item(row, col).text() for col in range(table.columnCount()))
                        for row in range(table.rowCount())}

            owner_a, owner_b = 'native-power-owner', 'native-dut-owner'
            manager.acquire(owner_a, a.project_id, a.name, ('power:COM153',))
            try:
                manager.acquire(owner_b, b.project_id, b.name, ('dut:hardware:fixture-b', 'adb:4142'))
                try:
                    row_a = ('已持有', '串口 / 电源口', 'serial:com153', a.name, a.project_id, owner_a)
                    row_b = ('已持有', 'DUT', 'dut:hardware:fixture-b', b.name, b.project_id, owner_b)
                    row_adb = ('已持有', 'ADB', 'AB · adb:4142', b.name, b.project_id, owner_b)
                    self.wait_for(lambda: records() == {row_a, row_b, row_adb})
                    self.assertEqual(dialog.resource_status.text(), '已持有 3 条 · 受保护 0 条')
                    self.window.select_project(a.project_id)
                    table.selectRow(0)
                    self.window.select_project(b.project_id)
                    self.assertEqual(records(), {row_a, row_b, row_adb})
                    manager.release(owner_a, uncertain=True)
                    unknown = ('受保护', *row_a[1:])
                    self.wait_for(lambda: records() == {unknown, row_b, row_adb})
                    self.assertEqual(dialog.resource_status.text(), '已持有 2 条 · 受保护 1 条')
                    dialog.close()
                    self.window.sidebar_devices_button.click()
                    dialog = controller.device_inventory_dialog
                    table = dialog.resource_table
                    dialog.tabs.setCurrentIndex(3)
                    self.wait_for(lambda: records() == {unknown, row_b, row_adb})
                    self.assertIn(owner_a, manager.unknown_for(a.project_id))
                    self.assertIn(owner_b, manager.owners)
                finally:
                    manager.release(owner_b)
            finally:
                if owner_a in manager.owners:
                    manager.release(owner_a)
                if owner_a in manager.unknown_for(a.project_id):
                    manager.resolve(owner_a)
            self.wait_for(lambda: not records() and '没有活动租约' in dialog.resource_status.text())
            with patch.object(manager, 'hardware_error', '模拟保护不可用'):
                self.wait_for(lambda: '资源保护不可用' in dialog.resource_status.text())
                self.assertNotIn('没有活动租约', dialog.resource_status.text())
            self.wait_for(lambda: '没有活动租约' in dialog.resource_status.text())
            read.assert_not_called()
            dialog.close()

    def test_portable_update_later_busy_and_restart_preserves_session(self):
        self._verified_update_restart(False)

    def test_setup_update_later_busy_and_restart_preserves_session(self):
        self._verified_update_restart(True)

    def _verified_update_restart(self, setup):
        from unittest.mock import Mock
        from src.services.app_update_service import AppUpdateService
        from src.services.portable_update import PortableUpdate
        from test_portable_update import release_archive
        from test_app_update import release_payload
        import hashlib
        import json

        self.controller.submit('create', self.root / 'dut-project', '挂测项目')
        self.wait_for(lambda: self.controller._current() is not None)
        identifier = self.controller._current().project_id
        owner = self.controller.app_update
        portable = PortableUpdate(self.root)
        owner.worker.portable = portable
        (self.root / 'VERSION_INFO.txt').write_text('DUTPilot V1.3.6')
        data = release_archive()
        client = Mock()
        package_name = 'DUTPilot_Setup.exe' if setup else 'DUTPilot_portable.zip'
        release = release_payload(version='v1.4.0', package_name=package_name)
        if setup:
            header = dict(product='DUTPilot', format=1, launcher=1, version='1.4.0',
                          sha256=hashlib.sha256(data).hexdigest())
            resources = patch('src.core.setup_package._read_resources',
                              return_value=(json.dumps(header).encode(), data))
            resources.start()
            self.addCleanup(resources.stop)
            data = b'fixture installer'
        release['assets'][0]['size'] = len(data)
        client.latest_release.return_value = release
        client.read_text_asset.return_value = hashlib.sha256(data).hexdigest() + '  ' + package_name
        client.download_asset.side_effect = lambda url, path, cancel, report: path.write_bytes(data)
        if setup:
            from src.core.github_release_client import GitHubReleaseClient
            from test_update_manifest import published
            client = GitHubReleaseClient(session=Mock())
            client.read_manifest = Mock(return_value=published('v1.4.0', data))
            client.latest_tag = Mock(return_value='v1.4.0')
            client.read_text_asset = Mock(return_value=hashlib.sha256(data).hexdigest() + '  ' + package_name)
            client.download_asset = Mock(side_effect=lambda url, path, cancel, report: path.write_bytes(data))
        owner.worker.service_factory = lambda: AppUpdateService(client)
        self.controller.update_action.trigger()
        self.wait_for(lambda: owner.dialog.update is not None)
        self.assertIn('安装包大小' if setup else '便携包大小', owner.dialog.package_size.text())
        if setup:
            client.latest_tag.assert_not_called()
            client.read_text_asset.assert_not_called()
            self.assertTrue(owner.dialog.refresh.isVisible())
            owner.dialog.refresh.click()
            self.wait_for(lambda: owner.worker.idle)
            client.latest_tag.assert_called_once()
            self.assertEqual(client.read_manifest.call_args.args[0], 'v1.4.0')
            self.assertIsNotNone(owner.dialog.update)
        owner.dialog.primary.click()
        self.wait_for(lambda: owner.dialog.record is not None)
        self.assertEqual(portable.cache_path('1.4.0', setup).read_bytes(), data)
        self.assertEqual(owner.dialog.latest_caption.text(), '已下载版本')
        self.assertEqual(owner.dialog.latest_version.text(), 'v1.4.0')
        self.assertEqual(owner.dialog.badge_text.text(), '待重启')
        self.assertTrue(owner.dialog.progress.isHidden())
        owner.dialog.dismiss.click()
        self.assertIsNone(owner.dialog)
        with patch.object(owner, 'blocked_reason', return_value='测试尚在运行'):
            self.controller.update_action.trigger()
            self.assertFalse(owner.dialog.primary.isEnabled())
            self.assertIn('测试尚在运行', owner.dialog.status.text())
        self.wait_for(lambda: owner.dialog.primary.isEnabled())
        client.download_asset.assert_called_once()
        with patch.object(self.controller, '_close_choice', return_value=None):
            owner.dialog.primary.click()
            self.wait_for(lambda: owner.worker.idle)
            self.assertFalse(self.controller.closing)
            self.assertFalse(portable.journal.exists())
        owner.dialog.primary.click()
        self.wait_for(lambda: self.controller.adapter.closed.is_set() and not self.window.isVisible())
        self.assertTrue(self.controller.adapter.update_close_complete)
        self.assertEqual(owner.restart_version, '1.4.0')
        session = json.loads((self.root / 'workspace/workspace_session.json').read_text(encoding='utf-8'))
        self.assertEqual(session['selected_project'], identifier)
        self.assertEqual(session['projects'][0]['project_id'], identifier)

    def _offline_auto_updates(self):
        from unittest.mock import Mock
        from src.core.github_release_client import GitHubReleaseClient
        from src.services.app_update_service import AppUpdateService
        from test_update_manifest import published

        owner = self.controller.app_update
        client = GitHubReleaseClient(session=Mock())
        client.read_manifest = Mock(return_value=published())
        client.latest_tag = Mock(return_value='v1.4.0')
        # A fresh cache per task models checks separated by hours without real sleeps.
        owner.worker.service_factory = lambda: AppUpdateService(client)
        settings = self.window.settings_action.menu()
        self.assertIs(settings, self.window.sidebar_settings_button.menu())
        self.assertIn(self.controller.update_action, settings.actions())
        self.assertFalse(any('自动检查' in action.text() for action in settings.actions()))
        self.assertEqual(owner.schedule.interval_hours, 0)
        return owner, client

    def test_qt_auto_update_unread_and_busy_status(self):
        from test_update_manifest import published

        owner, client = self._offline_auto_updates()
        bar = self.window.statusBar()
        buttons = (self.window.settings_button, self.window.sidebar_settings_button)
        notices = []
        bar.messageChanged.connect(lambda text: notices.append(text) if '发现 DUTPilot v' in text else None)
        owner.schedule.next_due_at = 0
        owner.poll()
        self.assertTrue(owner.worker.idle)
        client.read_manifest.assert_not_called()

        def due():
            previous = client.read_manifest.call_count
            owner.schedule.next_due_at = 0
            self.wait_for(lambda: client.read_manifest.call_count > previous and owner.worker.idle)
            self.assertEqual(client.read_manifest.call_count, previous + 1)
            self.assertIsNone(owner.dialog)

        owner.schedule.interval_hours = 24
        bar.showMessage('正在执行预备测试', state='running')
        due()
        self.assertEqual(bar.currentMessage(), '正在执行预备测试')
        self.assertFalse(notices)
        self.assertIn('v1.4.0', self.controller.update_action.text())
        for button in buttons:
            self.assertIn('v1.4.0', button.toolTip())
        self.assertEqual(len(self.window._update_badges), 2)
        for badge in self.window._update_badges:
            self.assertFalse(badge.isHidden())
            self.assertTrue(badge.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        bar.clearMessage()
        self.wait_for(lambda: '发现 DUTPilot v1.4.0' in bar.currentMessage())
        bar.clearMessage()
        due()
        self.assertEqual(len(notices), 1)
        self.controller.update_action.trigger()
        self.wait_for(lambda: owner.dialog is not None and owner.dialog.update is not None)
        self.assertEqual(owner.dialog.latest_version.text(), 'v1.4.0')
        self.assertEqual(owner.schedule.read_version, 'v1.4.0')
        self.assertIn('v1.4.0', self.controller.update_action.text())
        self.assertTrue(all(badge.isHidden() for badge in self.window._update_badges))
        owner.dialog.dismiss.click()
        due()
        self.assertEqual(len(notices), 1)
        self.assertTrue(all(badge.isHidden() for badge in self.window._update_badges))

        client.read_manifest.return_value = published('v1.4.1')
        bar.clearMessage()
        due()
        self.wait_for(lambda: '发现 DUTPilot v1.4.1' in bar.currentMessage())
        self.assertEqual(len(notices), 2)
        for button in buttons:
            self.assertIn('v1.4.1', button.toolTip())
        client.session.get.assert_not_called()
        self.wait_for(lambda: not owner.worker.pending_work)

    def test_qt_auto_update_waits_for_first_import_and_keeps_notice_on_failure(self):
        from PySide6.QtWidgets import QMessageBox
        from src.core.github_release_client import GitHubReleaseError
        from src.services.app_update_schedule import UpdateSchedule
        from src.services.portable_update import PortableUpdate
        from src.services.project_store import atomic_json

        owner, client = self._offline_auto_updates()
        owner.worker.portable = PortableUpdate(self.root / 'installation')
        now = 1_800_000_000
        directory = self.root / 'workspace'
        atomic_json(directory / 'update_discovery.json', dict(
            last_check=now - 60, available_version='v1.4.0', notified_version='v1.4.0'))
        owner.schedule = UpdateSchedule(directory, owner.worker.save_discovery, owner.worker.log,
                                        clock=lambda: now, packaged=True)
        client.read_manifest.side_effect = GitHubReleaseError('模拟网络不可用')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                patch.object(self.controller, 'import_legacy_project', return_value=1234) as submit:
            owner.workspace_ready()
            self.wait_for(lambda: submit.called)
        now += 120
        owner.import_finished(1233)
        owner.discover_if_due()
        client.read_manifest.assert_not_called()
        self.assertNotIn('v1.4.0', self.controller.update_action.text())
        owner.import_finished(1234)
        self.assertIn('v1.4.0', self.controller.update_action.text())
        self.assertTrue(owner.schedule.unread)
        self.assertFalse(owner.schedule.needs_notice)
        now += 29
        owner.discover_if_due()
        self.assertTrue(owner.worker.idle)
        now += 31
        self.wait_for(lambda: client.read_manifest.called and not owner.worker.pending_work)
        self.assertEqual(client.read_manifest.call_count, 1)
        client.session.get.assert_not_called()
        self.assertIsNone(owner.dialog)
        self.assertIn('v1.4.0', self.window.settings_button.toolTip())
        self.assertNotIn('v1.4.0', self.window.statusBar().currentMessage())
        self.assertEqual(owner.schedule.next_due_at, now + 86400)
        self.assertFalse(owner.worker.portable.receipt.exists())

    def test_qt_auto_update_manual_join_and_cached_priority(self):
        from src.services.portable_update import PortableUpdate
        from test_update_manifest import published

        owner, client = self._offline_auto_updates()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def blocked_manifest(tag, cancel_event, log, **options):
            entered.set()
            if not release.wait(8):
                raise RuntimeError('fixture manifest was not released')
            return published(client.latest_tag.return_value)

        client.read_manifest.side_effect = blocked_manifest
        owner.schedule.interval_hours = 24
        owner.schedule.next_due_at = 0
        self.wait_for(entered.is_set)
        self.assertEqual(owner.worker.task.kind, 'auto_check')
        self.assertIsNone(owner.dialog)
        self.controller.update_action.trigger()
        self.assertTrue(owner.dialog.isVisible())
        self.assertEqual(owner.dialog.badge_text.text(), '检查中')
        release.set()
        self.wait_for(lambda: owner.worker.idle and owner.dialog.update is not None)
        self.assertEqual(owner.dialog.latest_version.text(), 'v1.4.0')
        self.assertEqual(owner.schedule.read_version, 'v1.4.0')
        client.read_manifest.assert_called_once()
        client.latest_tag.assert_not_called()

        portable = PortableUpdate(self.root)
        owner.worker.portable = portable
        package = portable.cache_path('1.4.0', setup=True)
        package.parent.mkdir(parents=True, exist_ok=True)
        package.write_bytes(b'test setup')
        portable.remember(owner.dialog.update)
        owner.dialog.dismiss.click()
        entered.clear()
        release.clear()
        client.latest_tag.return_value = 'v1.4.1'
        owner.schedule.next_due_at = 0
        self.wait_for(entered.is_set)
        self.controller.update_action.trigger()
        self.assertEqual(owner.dialog.latest_caption.text(), '已下载版本')
        self.assertEqual(owner.dialog.latest_version.text(), 'v1.4.0')
        self.assertFalse(owner.dialog.primary.isEnabled())
        owner.dialog.dismiss.click()
        self.assertIsNone(owner.dialog)
        self.assertFalse(owner.worker.task.cancel.is_set())
        self.controller.update_action.trigger()
        self.assertEqual(owner.dialog.latest_version.text(), 'v1.4.0')
        release.set()
        self.wait_for(lambda: owner.worker.idle and owner.dialog.primary.isEnabled())
        self.assertEqual(owner.dialog.badge_text.text(), '待重启')
        self.assertEqual(owner.dialog.latest_version.text(), 'v1.4.0')
        self.assertEqual(owner.schedule.read_version, 'v1.4.0')
        self.assertIn('v1.4.1', self.window.settings_button.toolTip())
        self.assertEqual(client.read_manifest.call_count, 2)
        owner.dialog.refresh.click()
        self.wait_for(lambda: owner.worker.idle and owner.dialog.update is not None)
        client.latest_tag.assert_called_once()
        self.assertEqual(owner.dialog.latest_version.text(), 'v1.4.1')
        self.assertEqual(owner.schedule.read_version, 'v1.4.1')
        self.assertTrue(all(badge.isHidden() for badge in self.window._update_badges))
        self.assertEqual(package.read_bytes(), b'test setup')
        self.assertFalse(portable.journal.exists())
        client.session.get.assert_not_called()
        owner.dialog.dismiss.click()
        self.wait_for(lambda: not owner.worker.pending_work)

    def test_qt_manual_update_uses_verified_download_and_waits_for_cancel_cleanup(self):
        from unittest.mock import Mock
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        from datetime import datetime, timezone
        from PySide6.QtWidgets import QLabel
        from src.core.github_release_client import DownloadCancelled, GitHubReleaseError
        from src.services.app_update_service import AppUpdateService
        from test_app_update import ZIP_CONTENT, ZIP_HASH, release_payload

        app_update = self.controller.app_update
        client = Mock()
        current = release_payload(version='v1.3.6')
        current['body'] = ('## 本版更新\n\n'
                           '- 使用 Qt 多项目工作台集中查看各项目的挂测进度、设备状态和串口日志。\n'
                           '- 开关机挂测支持同一项目组合多台程控电源，并按 DUT 查看历史轮次。\n\n'
                           '## 下载与升级\n\n'
                           '1. 下载完整便携包和校验文件。\n'
                           '2. 运行 `Get-FileHash .\\DUTPilot_portable.zip -Algorithm SHA256`，核对文件哈希。')
        current['published_at'] = '2026-12-08T15:13:14Z'
        newer = release_payload(version='v1.4.0')
        newer['body'] = current['body'].replace('本版更新', '修复与新增功能')
        client.latest_release.side_effect = [current, GitHubReleaseError('离线检查失败'), newer, newer]
        client.read_text_asset.return_value = ZIP_HASH + '  DUTPilot_portable.zip'
        app_update.worker.service_factory = lambda: AppUpdateService(client)
        self.assertTrue(self.window.settings_button.isEnabled())
        client.latest_release.assert_not_called()
        self.controller.update_action.trigger()
        dialog = app_update.dialog
        self.assertEqual(dialog.current_version.text(), 'v1.3.6')
        self.assertEqual(dialog.latest_version.text(), '查询中…')
        self.assertEqual(dialog.badge_text.text(), '检查中')
        self.wait_for(lambda: app_update.worker.idle)
        self.assertEqual(dialog.badge_text.text(), '已是最新')
        self.assertEqual(dialog.latest_version.text(), 'v1.3.6')
        self.assertFalse(dialog.latest_version.property('highlight'))
        self.assertTrue(dialog.progress.isHidden())
        self.assertFalse(any('先备份旧版配置' in w.text() for w in dialog.findChildren(QLabel)))
        dialog.layout().activate()
        notes_card = dialog.notes.parentWidget()
        footer_gap = dialog.primary.y() - notes_card.geometry().bottom() - 1
        self.assertEqual(footer_gap, dialog.layout().spacing())
        local = datetime(2026, 12, 8, 15, 13, tzinfo=timezone.utc).astimezone()
        self.assertEqual(dialog.release_date.text(), f'发布日期  {local:%Y-%m-%d %H:%M}')
        self.assertEqual(dialog.notes.document().firstBlock().blockFormat().headingLevel(), 2)
        self.assertIn('Get-FileHash', dialog.notes.toPlainText())
        self.assertEqual(dialog.notes.horizontalScrollBar().maximum(), 0)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            QTest.qWait(60)
            self.assertTrue(dialog.grab().save(str(Path(output) / 'app-update-current.png')))
        dialog.primary.click()
        self.wait_for(lambda: app_update.worker.idle)
        self.assertEqual(dialog.badge_text.text(), '检查失败')
        self.assertEqual(dialog.latest_version.text(), '未获取')
        self.assertIn('离线检查失败', dialog.status.text())
        self.assertTrue(dialog.status.isVisible())
        self.assertTrue(dialog.notes.document().isEmpty())
        dialog.primary.click()
        self.wait_for(lambda: dialog.update is not None)
        self.assertEqual(dialog.badge_text.text(), '发现新版')
        self.assertEqual(dialog.latest_version.text(), 'v1.4.0')
        self.assertTrue(dialog.latest_version.property('highlight'))
        self.assertTrue(dialog.package_size.isVisible())
        self.assertTrue(dialog.progress.isHidden())
        QTest.qWait(60)  # Qt posts the layout request after the asynchronous caption change.
        for widget in (dialog.current_caption, dialog.latest_caption, dialog.current_version, dialog.latest_version,
                       dialog.badge_text, dialog.primary, dialog.dismiss):
            self.assertTrue(widget.isVisible())
            self.assertGreaterEqual(widget.width(), widget.fontMetrics().horizontalAdvance(widget.text()), widget.text())
            self.assertTrue(dialog.rect().contains(widget.mapTo(dialog, widget.rect().bottomRight())))
        self.assertLess(dialog.current_version.mapTo(dialog, dialog.current_version.rect().topRight()).x(),
                        dialog.latest_version.mapTo(dialog, QPoint()).x())
        self.assertIn('修复与新增功能', dialog.notes.toPlainText())
        released = datetime(2026, 10, 16, 1, tzinfo=timezone.utc).astimezone()
        self.assertEqual(dialog.release_date.text(), f'发布日期  {released:%Y-%m-%d %H:%M}')
        self.assertFalse(dialog.progress.isTextVisible())
        self.assertLessEqual(dialog.height(), dialog.screen().availableGeometry().height())
        if output:
            QTest.qWait(60)
            self.assertTrue(dialog.grab().save(str(Path(output) / 'app-update-found.png')))

        destination = self.root / 'existing.zip'
        destination.write_bytes(b'keep original destination')
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(destination), 'ZIP')), \
                patch.object(QMessageBox, 'question', return_value=no) as confirm:
            dialog.primary.click()
            self.assertEqual(confirm.call_args.args[-1], no)
        client.download_asset.assert_not_called()

        def stream(data):
            def download(_url, path, _cancel, progress):
                path.write_bytes(data)
                progress(len(data), len(data))
            return download

        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(destination), 'ZIP')), \
                patch.object(QMessageBox, 'question', return_value=yes):
            client.download_asset.side_effect = stream(b'x' + ZIP_CONTENT[1:])
            dialog.primary.click()
            self.wait_for(lambda: 'SHA256 校验失败' in dialog.status.text())
            self.assertEqual(dialog.badge_text.text(), '下载失败')
            self.assertTrue(dialog.progress.isHidden())
            self.assertEqual(destination.read_bytes(), b'keep original destination')
            self.assertEqual(tuple(self.root.glob('.*.part')), ())
            client.download_asset.side_effect = stream(ZIP_CONTENT)
            dialog.primary.click()
            self.wait_for(lambda: dialog.saved_path == destination)
        self.assertEqual(destination.read_bytes(), ZIP_CONTENT)
        self.assertIn('SHA256 校验通过', dialog.status.text())
        self.assertEqual(dialog.badge_text.text(), '已下载')
        self.assertTrue(dialog.progress.isHidden())
        self.assertEqual(dialog.progress.value(), 100)
        log_started, allow_write = threading.Event(), threading.Event()
        write_log = app_update.worker._write_log
        def slow_action_log(message):
            log_started.set()
            if not allow_write.wait(5):
                raise RuntimeError('fixture log was not released')
            write_log(message)
        with patch.object(QDesktopServices, 'openUrl', return_value=True) as open_folder, \
                patch.object(app_update.worker, '_write_log', side_effect=slow_action_log):
            try:
                dialog.primary.click()
                self.wait_for(log_started.is_set)
                self.assertEqual(Path(open_folder.call_args.args[0].toLocalFile()), self.root)
                ticks = []
                QTimer.singleShot(0, lambda: ticks.append(True))
                self.wait_for(lambda: bool(ticks))
                self.assertFalse(app_update.worker.finish_close())
            finally:
                allow_write.set()

        dialog.close()
        self.controller.update_action.trigger()
        self.wait_for(lambda: app_update.dialog is not None and app_update.dialog.update is not None)
        dialog = app_update.dialog
        pending = self.root / 'pending.zip'
        entered, stopping, release = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def cancellable(_url, path, cancel, progress):
            path.write_bytes(b'partial')
            progress(7, len(ZIP_CONTENT))
            entered.set()
            if cancel.wait(6):
                stopping.set()
            release.wait(6)
            raise DownloadCancelled('测试取消')

        client.download_asset.side_effect = cancellable
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(pending), 'ZIP')):
            dialog.primary.click()
        self.wait_for(lambda: entered.is_set() and dialog.progress.value() > 0)
        self.assertTrue(dialog.progress.isVisible())
        self.controller.submit('create', self.root / 'independent-project', '网络读取期间的项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        self.assertFalse(app_update.worker.idle)
        dialog.dismiss.click()
        self.assertEqual(dialog.badge_text.text(), '取消中')
        self.assertFalse(dialog.dismiss.isEnabled())
        self.controller.request_close()
        self.wait_for(lambda: stopping.is_set() and self.controller.adapter.closed.is_set())
        self.assertTrue(self.window.isVisible())
        self.assertFalse(app_update.worker.idle)
        self.assertFalse(self.controller._release_destroyed_workspace())
        self.assertIs(app_update.workspace, self.controller)
        release.set()
        self.wait_for(lambda: app_update.worker.idle and not self.window.isVisible())
        self.assertFalse(pending.exists())
        self.assertEqual(tuple(self.root.glob('.*.part')), ())
        self.assertEqual(destination.read_bytes(), ZIP_CONTENT)
        log = (self.root / 'workspace' / 'workspace.log').read_text(encoding='utf-8')
        self.assertIn('操作已取消', log)
        self.assertIn('SHA256 校验失败', log)
        self.assertFalse(self.controller._workspace_refs_released)

    def test_native_new_project_dialog_calls_original_store_and_switches_without_tasks(self):
        from qt_project_wizard_probe import complete_new_dialog
        self.controller.new_project()
        destination = complete_new_dialog(self, self.root, '真实临时项目A')
        self.wait_for(lambda: len(self.window.projects) == 1)
        first = self.window.projects[0]
        self.assertEqual(self.window.selected_project, first.project_id)
        self.assertEqual(destination, self.root / '真实临时项目A_开关机挂测')
        self.assertTrue((destination / 'project.linecheck.json').is_file())
        self.assertTrue(self.window.detail.start_button.isEnabled())
        self.assertEqual(first.active_task_count, 0)
        self.assertIn('create', self.window.logs.text.toPlainText())
        self.controller.submit('create', self.root / 'project-b', '真实临时项目B')
        self.wait_for(lambda: len(self.window.projects) == 2)
        self.window.select_project(first.project_id)
        self.controller.save_project()
        self.wait_for(lambda: 'save' in self.window.logs.text.toPlainText())
        self.window.show_dashboard()
        self.assertEqual(self.window.dashboard.summary.accessibleName(), '共 2 个项目 · 运行中 0 · 需关注 0')
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            Path(output).mkdir(parents=True, exist_ok=True)
            self.assertTrue(self.window.grab().save(str(Path(output) / 'real-project-overview.png')))

    def test_qt_project_menu_shortcuts_and_directory_follow_selected_project(self):
        from PySide6.QtWidgets import QDialog, QFileDialog
        from qt_project_wizard_probe import complete_new_dialog

        menu = self.controller.menu
        menu.popup(self.window.mapToGlobal(QPoint(80, 80)))
        self.wait_for(menu.isVisible)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(menu.grab().save(str(Path(output) / 'project-commands.png')))
        menu.hide()
        self.window.activateWindow()
        self.wait_for(self.window.isActiveWindow)
        self.assertFalse(self.controller.directory_action.isEnabled())
        ctrl = Qt.KeyboardModifier.ControlModifier
        QTest.keyClick(self.window, Qt.Key.Key_N, ctrl)
        first = complete_new_dialog(self, self.root, '项目 A')
        first_id = self.window.selected_project
        self.controller.submit('create', self.root / '项目 B', '项目 B')
        self.wait_for(lambda: len(self.window.projects) == 2)
        self.controller.submit('close', first_id)
        self.wait_for(lambda: len(self.window.projects) == 1)
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(first / 'project.linecheck.json'), '')):
            QTest.keyClick(self.window, Qt.Key.Key_O, ctrl)
            self.wait_for(lambda: self.window.selected_project == first_id)
        with patch('os.startfile') as explorer:
            self.controller.directory_action.trigger()
            self.wait_for(lambda: explorer.called)
            explorer.assert_called_once_with(str(first), 'explore')
        with patch.object(self.controller, 'submit', wraps=self.controller.submit) as submit:
            QTest.keyClick(self.window, Qt.Key.Key_S, ctrl)
            submit.assert_called_once_with('save', first_id)
            dialog = QDialog(self.window)
            try:
                dialog.show()
                dialog.activateWindow()
                self.wait_for(dialog.isActiveWindow)
                QTest.keyClick(dialog, Qt.Key.Key_S, ctrl)
                self.assertEqual(submit.call_count, 1)
            finally:
                dialog.close()

    def test_qt_recent_menu_reopens_project_and_forgets_without_closing(self):
        from PySide6.QtWidgets import QFileDialog

        first_path = self.root / 'recent-a'
        self.controller.submit('create', first_path, '研发 & 测试')
        self.wait_for(lambda: len(self.window.projects) == 1)
        identifier = self.window.projects[0].project_id
        self.controller.submit('close', identifier)
        self.wait_for(lambda: not self.window.projects)
        self.controller.submit('create', self.root / 'recent-b', '回归项目')
        self.wait_for(lambda: len(self.window.projects) == 1 and len(self.controller._recent_projects) == 2)

        submenu = self.controller.recent_menu
        submenu.popup(self.window.mapToGlobal(QPoint(60, 60)))
        self.wait_for(submenu.isVisible)
        self.assertEqual([action.text() for action in submenu.actions()], ['回归项目', '研发 && 测试'])
        self.assertEqual(submenu.actions()[1].toolTip(), str(first_path))
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            Path(output).mkdir(parents=True, exist_ok=True)
            self.assertTrue(submenu.grab().save(str(Path(output) / 'recent-projects-menu.png')))
        with patch.object(QFileDialog, 'getOpenFileName', side_effect=AssertionError('recent opens saved path')):
            submenu.actions()[1].trigger()
            submenu.hide()
            self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project == identifier)
        self.assertEqual(self.window.projects[0].active_task_count, 0)
        self.controller.forget_recent_action.trigger()
        self.wait_for(lambda: len(self.controller._recent_projects) == 1)
        self.assertEqual(self.window.selected_project, identifier)
        self.assertEqual(len(self.window.projects), 2)
        self.assertTrue((first_path / 'project.linecheck.json').exists())

    def test_workspace_history_deletes_from_menu_and_manager_without_confirmation(self):
        from PySide6.QtWidgets import QMessageBox

        self.window.show_all_projects()
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: '' in chat.windows and chat.host.isVisible() and not chat.windows[''].busy)
        panel = chat.windows['']

        def new_chat():
            before = panel.view.selected
            panel.new_button.click()
            self.wait_for(lambda: not panel.busy and panel.view.selected and panel.view.selected != before)
            return panel.view.selected

        first = new_chat()
        second = new_chat()
        with patch.object(QMessageBox, 'question') as question, patch.object(QMessageBox, 'exec') as confirm:
            self.wait_for(lambda: panel.sessions.currentItem() is not None)
            point = panel.sessions.visualItemRect(panel.sessions.currentItem()).center()
            panel.sessions.customContextMenuRequested.emit(point)
            self.assertTrue(panel.session_menu.isVisible())
            panel.delete_action.trigger()
            panel.session_menu.hide()
            self.wait_for(lambda: not panel.busy and second not in {r.identifier for r in panel.view.sessions})
            self.assertIn('已删除 1 条全局会话', panel.feedback.text())
            new_chat()
            panel.manage_button.click()
            manager = panel.manager
            self.wait_for(lambda: manager.isVisible() and not manager.busy and len(manager.rows) == 2)
            manager.delete_button.click()
            self.wait_for(lambda: not manager.busy and set(manager.rows) == {first})
            self.assertIn('已删除 1 条全局会话', manager.feedback.text())
            self.assertEqual(manager.clear_button.text(), '清空当前来源')
            manager.clear_button.click()
            self.wait_for(lambda: not manager.busy and not manager.rows and not panel.sessions.count())
            manager.close()

            from src.models.ai_diagnostics import ProviderProfile
            self.controller.submit('create', self.root / 'linked-delete', '关联删除验证')
            self.wait_for(lambda: bool(self.window.selected_project))
            project = self.window.selected_project
            adapter = self.controller.adapter
            profile = adapter._service.models.save_profile(ProviderProfile(model='fixture-delete'), 'fixture')
            adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: project in chat.windows and not chat.windows[project].busy)
            linked = chat.windows[project]
            linked.new_button.click()
            self.wait_for(lambda: not linked.busy and linked.view.selected and
                          (project, linked.view.selected) in chat.workspace_links)
            root = chat.workspace_links[project, linked.view.selected]
            self.wait_for(lambda: linked.workspace_selection == ('', root) and linked.sessions.currentItem())
            linked.sessions.customContextMenuRequested.emit(linked.sessions.visualItemRect(linked.sessions.currentItem()).center())
            self.assertTrue(linked.session_menu.isVisible())
            linked.delete_action.trigger()
            linked.session_menu.hide()
            self.wait_for(lambda: not panel.busy and not linked.view.sessions and not panel.view.sessions)
            self.assertFalse(chat.workspace_links)

            linked.new_button.click()
            self.wait_for(lambda: not linked.busy and (project, linked.view.selected) in chat.workspace_links)
            child = linked.view.selected
            orphan = chat.workspace_links[project, child]
            self.controller.submit('forget_recent', project)
            self.wait_for(lambda: not self.controller._recent_projects)
            self.controller.submit('close', project, 'discard')
            self.wait_for(lambda: not self.window.projects and project not in chat.windows)
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: not panel.busy and panel.view.selected == orphan
                          and any('暂不可访问' in m.text for m in panel.view.messages))
            panel.manage_button.click()
            manager = panel.manager
            self.wait_for(lambda: manager.isVisible() and not manager.busy and set(manager.rows) == {orphan})
            manager.clear_button.click()
            self.wait_for(lambda: not manager.busy and not manager.rows and not panel.sessions.count())
            self.assertIn('已从工作台删除，原项目聊天记录保留', manager.feedback.text())
            self.assertNotIn((project, child), chat.workspace_links)
            self.assertNotIn((project, child), chat.project_index)
            question.assert_not_called()
            confirm.assert_not_called()

    def test_qt_session_manager_confirms_exact_batch_and_keeps_other_chat_input(self):
        from PySide6.QtWidgets import QInputDialog, QMessageBox
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_case_store import open_shared_cases

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-manage'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'manager-case-fixture')):
            self.controller.submit('create', self.root / 'chat-manager', '会话管理验证项目')
            self.wait_for(lambda: self.window.selected_project and self.window.ai_chat_action.isEnabled())
            identifier = self.window.selected_project
            workspace = self.controller.adapter._service
            profile = workspace.models.save_profile(ProviderProfile(model='fixture-manager'), 'synthetic-manager-key')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.window.ai_chat_action.trigger()
            chat = self.controller.ai_chat
            self.wait_for(lambda: identifier in chat.windows and not chat.windows[identifier].busy)
            dialog = chat.windows[identifier]
            dialog.new_button.click()
            self.wait_for(lambda: not dialog.busy and bool(dialog.view.selected))
        active = dialog.view.selected
        store = self.controller.adapter._ai_chats[identifier].store
        record = store.chat(active)
        old_time = '2026-10-20 早班交接（旧格式时间，保留原文）'
        store.create_chat(dict(record, id='old-first', created=old_time, title='历史会话一'))
        store.create_chat(dict(record, id='old-second', created='2026-10-21T08:45:00', title='历史会话二'))
        for number in range(90):
            store.append_chat(active, {'role': 'user', 'text': f'长记录用于检查阅读位置 {number}'})
        # The fixture populates the archive directly. Open its latest page before
        # comparing the reading position across operations on unrelated records.
        self.assertTrue(chat.submit(dialog, 'ai_chat_page', (active, None)))
        self.wait_for(lambda: not dialog.busy and '长记录用于检查阅读位置 89' in dialog.transcript.toPlainText())
        dialog.composer.setPlainText('当前未发送内容')
        dialog.manage_button.click()
        manager = dialog.manager
        self.wait_for(lambda: not dialog.busy and not manager.busy and manager.table.rowCount() == 3)
        root = dialog.workspace_selection[1]
        self.assertEqual(manager._selected(), (root,))
        self.assertEqual(manager.counts.text(), '共 3 个会话，已选 1 个')
        self.assertEqual(manager.table.horizontalHeaderItem(2).text(), '引擎')
        self.assertEqual(dialog.sessions.accessibleName(), 'AI 会话')
        transcript = dialog.transcript.toPlainText()
        vertical = dialog.transcript.verticalScrollBar()
        self.assertGreater(vertical.maximum(), 0)
        # Actual scrollbar action takes precedence over a deferred layout-follow timer.
        from PySide6.QtWidgets import QAbstractSlider
        vertical.setSliderPosition(vertical.maximum() // 2)
        vertical.triggerAction(QAbstractSlider.SliderAction.SliderMove)
        offset = vertical.value()
        self.assertLess(offset, vertical.maximum())
        manager.none_button.click()
        self.assertFalse(manager.delete_button.isEnabled())
        aliases = {raw: key for key, (_, raw, _) in manager.sources.items()}
        first, second = (list(manager.rows).index(aliases[key]) for key in ('old-first', 'old-second'))
        self.assertEqual(manager.table.item(first, 5).text(), '会话管理验证项目')
        manager.select_button.click()
        manager.clear_button.click()
        self.assertIn('同一来源', manager.feedback.text())
        def keep_mixed(prompt):
            self.assertIn('全局会话', prompt.text())
            self.assertIn('会话管理验证项目', prompt.text())
            return QMessageBox.StandardButton.No
        with patch.object(QMessageBox, 'exec', autospec=True, side_effect=keep_mixed):
            manager.delete_button.click()
        self.assertEqual(manager.table.rowCount(), 3)
        self.assertEqual(manager.table.item(first, 0).text(), old_time)
        self.assertEqual(manager.table.item(first, 0).toolTip(), old_time)
        self.assertEqual(manager.table.item(first, 2).text(), '原生 Agent')
        self.assertEqual(manager.table.item(first, 3).text(), 'fixture-manager')
        history_item = next(dialog.sessions.item(index) for index in range(dialog.sessions.count())
                            if dialog.sessions.item(index).data(Qt.ItemDataRole.UserRole) == 'old-first')
        self.assertIn(old_time, history_item.text())
        self.assertIn('fixture-manager', history_item.text())
        self.assertIn('普通问答', history_item.text())
        def select_row(row, modifiers=Qt.KeyboardModifier.NoModifier):
            index = manager.table.model().index(row, 1)
            point = manager.table.visualRect(index).center()
            QTest.mouseClick(manager.table.viewport(), Qt.MouseButton.LeftButton, modifiers, point)
        select_row(first)
        with patch.object(QInputDialog, 'getText', return_value=('更名后的历史会话', True)):
            manager.menu.actions()[0].trigger()
            self.wait_for(lambda: not manager.busy and manager.rows[aliases['old-first']].title == '更名后的历史会话')
        self.assertEqual(manager._selected(), (aliases['old-first'],))
        select_row(second, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(set(manager._selected()), {aliases['old-first'], aliases['old-second']})
        manager.resize(760, 460)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            QTest.qWait(50)
            self.assertTrue(manager.grab().save(str(Path(output) / 'ai-session-manager.png')))
        def decline(prompt):
            self.assertEqual(prompt.defaultButton(), prompt.button(QMessageBox.StandardButton.No))
            self.assertEqual(prompt.escapeButton(), prompt.button(QMessageBox.StandardButton.No))
            self.assertIn('从「会话管理验证项目」永久删除以下 2 个会话', prompt.text())
            self.assertIn('更名后的历史会话', prompt.text())
            return QMessageBox.StandardButton.No
        with patch.object(QMessageBox, 'exec', autospec=True, side_effect=decline):
            manager.delete_button.click()
        self.assertEqual(manager.feedback.text(), '已取消删除')
        self.assertEqual(manager.table.rowCount(), 3)
        with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Yes):
            manager.delete_button.click()
            self.wait_for(lambda: not manager.busy and manager.table.rowCount() == 1)
        self.assertEqual(dialog.view.selected, active)
        self.assertEqual(dialog.composer.toPlainText(), '当前未发送内容')
        self.assertEqual(dialog.transcript.toPlainText(), transcript)
        self.assertEqual(vertical.value(), offset)
        self.assertIn('已删除 2 个原项目会话', manager.feedback.text())
        store.create_chat(dict(record, id='before-confirmation', title='本批选中记录'))
        manager.refresh_button.click()
        self.wait_for(lambda: not manager.busy and len(manager.rows) == 2)
        before = next(key for key, (_, raw, _) in manager.sources.items() if raw == 'before-confirmation')
        select_row(list(manager.rows).index(before))
        def add_during_confirmation(prompt):
            self.assertIn('永久删除以下 1 个会话', prompt.text())
            store.create_chat(dict(record, id='new-during-confirmation', created='2026-11-21T08:45:00', title='确认期间新增'))
            return QMessageBox.StandardButton.Yes
        with patch.object(QMessageBox, 'exec', autospec=True, side_effect=add_during_confirmation):
            manager.clear_button.click()
            self.wait_for(lambda: not manager.busy and any(s[1] == 'new-during-confirmation' for s in manager.sources.values()))
        self.assertEqual({raw for _, raw, _ in manager.sources.values()}, {root, 'new-during-confirmation'})
        self.assertEqual(dialog.view.selected, active)
        self.assertEqual(dialog.composer.toPlainText(), '当前未发送内容')
        manager.refresh_button.click()
        self.wait_for(lambda: not manager.busy)
        self.assertEqual(manager.table.rowCount(), 2)
        manager.close()
        self.assertIsNone(dialog.manager)
        dialog.close()

    def test_pc_continuous_diagnosis_uses_local_scope_and_keeps_query_evidence(self):
        from qt_execution_fakes import model_for_project_handoff
        model_for_project_handoff(self)
        from dataclasses import replace
        from qt_execution_fakes import continue_chat_intent
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_store import profile_fingerprint

        requests = []
        waiting_for_stop = threading.Event()
        def reply(client, history, tools, stop, on_text=None):
            requests.append({tool['name'] for tool in tools})
            if len(requests) == 3:
                return ModelReply('模拟常规排障完成', [], history + [dict(role='assistant', content='模拟常规排障完成')])
            if len(requests) > 3:
                waiting_for_stop.set()
                if stop.wait(10):
                    raise InterruptedError('模拟模型收到原停止事件')
                raise AssertionError('本机诊断未收到停止事件')
            if len(requests) == 1:
                calls = [dict(id='snapshot', name='read_pc_environment', arguments='{}'),
                         dict(id='unavailable', name='read_dut_state', arguments='{}')]
                turn = dict(role='assistant', content=None, tool_calls=[dict(id=c['id'], type='function',
                    function=dict(name=c['name'], arguments=c['arguments'])) for c in calls])
                return ModelReply('', calls, history + [turn])
            return ModelReply('模拟电脑取证完成', [], history + [dict(role='assistant', content='模拟电脑取证完成')])

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'pc-legacy'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'pc-cases')), \
                patch.object(DiagnosticModelClient, 'complete', continue_chat_intent), \
                patch.object(DiagnosticModelClient, 'complete_stream', reply), \
                patch('src.services.ai_pc_conversation.read_network_state',
                      side_effect=lambda category, *_: 'fixture-' + category) as readings, \
                patch('src.services.project_diagnostic_transport.ProjectDiagnosticTransport.open', side_effect=AssertionError('DUT I/O')) as device:
            self.controller.submit('create', self.root / 'pc-project', '本机取证项目')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            project = self.window.selected_project
            models = self.controller.adapter._service.models
            profile = models.save_profile(ProviderProfile(model='pc-fixture', context_tokens=65536), 'fixture-key')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
            self.window.ai_chat_action.trigger()
            windows = self.controller.ai_chat.windows
            self.wait_for(lambda: project in windows and not windows[project].busy)
            dialog = windows[project]
            self.assertIsNone(dialog.new_button.menu())
            self.assertGreaterEqual(dialog.new_button.height(), dialog.manage_button.height())
            self.assertEqual(dialog.new_button.width(), dialog.manage_button.width())
            dialog.new_button.click()
            self.wait_for(lambda: not dialog.busy and bool(dialog.view.selected))
            self.assertFalse(dialog.view.pc_diagnosis)
            original = self.controller.adapter._ai_chats[project].store
            self.assertEqual(original.chat(dialog.view.selected)['scope'], 'general')
            readings.assert_not_called()
            dialog.composer.setPlainText('查询本机环境')
            QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: '模拟电脑取证完成' in dialog.transcript.toPlainText() and not dialog.view.running)
            selected = dialog.view.selected
            execution_id = dialog.view.execution_id
            record = original.chat(execution_id)
            self.assertEqual((record['scope'], record['target'], record['diagnosis_only']), ('pc', None, True))
            self.assertIn('只读取证', dialog.status.text())
            self.assertIn('本机电脑', dialog.status.text())
            self.assertEqual([item.args[0] for item in readings.call_args_list], ['addresses', 'route', 'wifi'])
            device.assert_not_called()
            self.assertIn('read_pc_environment', requests[0])
            self.assertFalse(requests[0] & {'run_local_command', 'write_local_file', 'read_dut_state'})
            self.assertIn('fixture-route', repr(original.chat_evidence(execution_id)))
            dialog.close()
            self.wait_for(lambda: project not in windows)
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: project in windows and not windows[project].busy)
            self.assertEqual(windows[project].view.selected, selected)
            self.assertTrue(windows[project].view.pc_diagnosis)
            self.assertEqual(readings.call_count, 3)
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(windows[project].grab().save(str(Path(output) / 'pc-diagnosis.png')))

            dialog = windows[project]
            dialog.composer.setPlainText('帮我实际修复刚才的问题')
            dialog.send_button.click()
            self.wait_for(lambda: '模拟常规排障完成' in dialog.transcript.toPlainText() and not dialog.view.running)
            self.assertEqual(dialog.view.selected, selected)
            self.assertEqual(dialog.view.execution_id, execution_id)
            self.assertFalse(dialog.view.pc_diagnosis)
            self.assertIn('本机电脑', dialog.status.text())
            self.assertIn('常规排障', dialog.status.text())
            self.assertNotIn('update_diagnostic_plan', requests[-1])
            dialog.composer.setPlainText('继续核对')
            QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: waiting_for_stop.is_set() and dialog.stop_button.isEnabled()
                          and not dialog.view.routing and not dialog.busy)
            self.assertTrue(dialog.view.pc_diagnosis)
            self.assertIn('只读取证', dialog.status.text())
            dialog.composer.setPlainText('补充当前现象')
            self.assertTrue(dialog.send_button.isEnabled())
            QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and not dialog.view.routing
                          and '补充当前现象' in dialog.transcript.toPlainText()
                          and any(message['role'] == 'user' and message['text'] == '补充当前现象'
                                  for message in original.chat_items(execution_id)))
            QTest.mouseClick(dialog.stop_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and not dialog.view.running)
            self.assertEqual((len(requests), readings.call_count), (4, 3))
            execution = self.controller.adapter._executions[project]
            chat = self.controller.adapter._ai_chats[project]
            self.assertIs(chat.conversation.context, execution.ai_evidence)
            waiting_for_stop.clear()
            dialog.composer.setPlainText('等待批次切换')
            QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: waiting_for_stop.is_set() and dialog.stop_button.isEnabled())
            execution.observe_ai_event(dict(type='diagnostic_start', run_id='next-fixture-run'))
            self.wait_for(lambda: not dialog.view.running)
            self.assertTrue(any('新批次已开始' in message['text'] for message in original.chat_items(execution_id)))
            self.assertFalse(chat.conversation.collection_status(execution_id)['enabled'])
            dialog.new_button.click()
            self.wait_for(lambda: not dialog.busy and dialog.view.selected != selected)
            self.assertEqual(original.chat(dialog.view.selected)['run_id'], 'next-fixture-run')
            self.assertFalse(chat.conversation.collection_status(dialog.view.selected)['enabled'])
            waiting_for_stop.clear()
            dialog.composer.setPlainText('查询本机环境')
            dialog.send_button.click()
            self.wait_for(lambda: waiting_for_stop.is_set() and dialog.view.pc_diagnosis and not dialog.busy)
            self.assertTrue(chat.conversation.collection_status(dialog.view.execution_id)['enabled'])
            dialog.stop_button.click()
            self.wait_for(lambda: not dialog.view.running and not dialog.busy)
            self.assertEqual(readings.call_count, 3)

    def test_qt_supplement_receipts_survive_late_snapshots_and_only_confirm_next_transport(self):
        from qt_execution_fakes import model_for_project_handoff
        model_for_project_handoff(self)
        import json
        from dataclasses import replace
        from functools import partial
        from contextlib import ExitStack
        from unittest.mock import Mock
        from test_ai_core import FakeResponse, chat
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService
        from src.services.ai_session_router import LOCAL_PC_ROUTE_INSTRUCTIONS as ROUTE_INSTRUCTIONS
        from src.services.ai_store import profile_fingerprint

        entered = [threading.Event() for _ in range(3)]
        release = [threading.Event() for _ in range(3)]
        body_entered, body_release = threading.Event(), threading.Event()
        requests, routes = [], []
        for event in (*release, body_release):
            self.addCleanup(event.set)

        class HeldResponse(FakeResponse):
            def iter_content(inner, size):
                body_entered.set()
                if not body_release.wait(10):
                    raise AssertionError('Fake body timeout')
                yield from super().iter_content(size)

        def transport(method, url, **kwargs):
            if method == 'GET':
                return FakeResponse({'data': []})
            payload = kwargs['json']
            messages = payload['messages']
            if messages[0]['content'] == ROUTE_INSTRUCTIONS:
                routes.append(1)
                data = json.loads(messages[1]['content'])
                current = data['current']
                decision = dict(intent='continue', scope=current['scope'], channel=current['channel'],
                                question=data['message'], clarification='')
                if current['scope'] == 'general':
                    decision.update(intent='switch', scope='pc', pc_mode='diagnose')
                return FakeResponse(chat(json.dumps(decision)))
            index = len(requests)
            if index >= len(entered):
                raise AssertionError('unexpected diagnostic transport')
            requests.append(payload)
            entered[index].set()
            if not release[index].wait(10):
                raise AssertionError('Fake transport timeout')
            return HeldResponse(chat('second response')) if index == 1 else FakeResponse(chat('first response'))

        class Client(DiagnosticModelClient):
            _request = self._offline_model_request
            def __init__(inner, profile, key, redactor):
                session = Mock()
                session.request.side_effect = transport
                super().__init__(profile, key, redactor, session=session)

        with ExitStack() as stack:
            stack.enter_context(patch('src.services.ai_project_store.default_ai_data_dir',
                                      return_value=self.root / 'receipt-legacy'))
            stack.enter_context(patch('src.services.ai_case_store.open_shared_cases',
                side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'receipt-cases')))
            stack.enter_context(patch('src.services.qt_ai_chat.AiDiagnosticService',
                side_effect=partial(AiDiagnosticService, client_factory=Client)))
            live = stack.enter_context(patch('requests.sessions.Session.request',
                                            side_effect=AssertionError('real model transport')))
            try:
                self.controller.submit('create', self.root / 'receipt-project', '补充回执专项')
                self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
                project = self.window.selected_project
                models = self.controller.adapter._service.models
                profile = models.save_profile(ProviderProfile(model='fixture-receipt', context_tokens=65536), 'synthetic-fixture')
                self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
                models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
                self.window.ai_chat_action.trigger()
                windows = self.controller.ai_chat.windows
                self.wait_for(lambda: project in windows and not windows[project].busy)
                dialog = windows[project]
                dialog.new_button.click()
                self.wait_for(lambda: bool(dialog.view.selected) and not dialog.busy)
                def send(text):
                    dialog.composer.setPlainText(text)
                    self.assertTrue(dialog.send_button.isEnabled())
                    dialog.send_button.click()
                send('查询本机环境')
                self.wait_for(lambda: entered[0].is_set() and dialog.view.running and not dialog.view.routing and not dialog.busy)
                session_id = dialog.view.selected
                self.assertTrue(dialog.view.pc_diagnosis)
                old_a = dialog.view
                for count in (1, 2):
                    send('重复补充')
                    self.wait_for(lambda: not dialog.busy and not dialog.view.routing and dialog.transcript.toPlainText().count('诊断补充（已接收）') == count)
                received = dialog.view
                dialog.show_view(old_a)
                self.assertEqual(dialog.transcript.toPlainText().count('诊断补充（已接收）'), 2)
                release[0].set()
                self.wait_for(entered[1].is_set)
                self.assertEqual(dialog.transcript.toPlainText().count('诊断补充（已接收）'), 2)
                release[1].set()
                self.wait_for(lambda: body_entered.is_set() and dialog.transcript.toPlainText().count('已带入下一次请求') == 2)
                confirmed = dialog.transcript.toPlainText()
                dialog.show_view(received)
                dialog.show_view(old_a)
                self.assertEqual(dialog.transcript.toPlainText(), confirmed)
                dialog.stop_button.click()
                body_release.set()
                self.wait_for(lambda: not dialog.busy and not dialog.view.running)
                self.assertEqual(dialog.transcript.toPlainText().count('已带入下一次请求'), 2)
                self.assertEqual([sum(m.get('content') == '重复补充' for m in payload['messages']) for payload in requests], [0, 2])
                send('合成问题 C')
                self.wait_for(lambda: entered[2].is_set() and not dialog.busy and not dialog.view.routing and dialog.view.running)
                send('取消前补充')
                self.wait_for(lambda: not dialog.busy and not dialog.view.routing and '诊断补充（已接收）' in dialog.transcript.toPlainText())
                cancel_snapshot = dialog.view
                dialog.stop_button.click()
                release[2].set()
                self.wait_for(lambda: not dialog.busy and not dialog.view.running)
                self.assertIn('诊断补充（已取消，未派发）', dialog.transcript.toPlainText())
                dialog.show_view(cancel_snapshot)
                self.assertIn('诊断补充（已取消，未派发）', dialog.transcript.toPlainText())
                old_session = dialog.view
                dialog.new_button.click()
                self.wait_for(lambda: not dialog.busy and dialog.view.selected != session_id)
                dialog.show_view(old_session)
                self.assertNotIn('重复补充', dialog.transcript.toPlainText())
                self.assertNotEqual(dialog.view.selected, session_id)
                dialog.sessions.setCurrentRow(next(i for i in range(dialog.sessions.count())
                    if dialog.sessions.item(i).data(Qt.ItemDataRole.UserRole) == session_id))
                self.wait_for(lambda: not dialog.busy and dialog.view.selected == session_id)
                self.assertEqual(dialog.transcript.toPlainText().count('已带入下一次请求'), 2)
                self.assertIn('已取消，未派发', dialog.transcript.toPlainText())
                self.assertEqual(len(requests), 3)
                self.assertEqual(len(routes), 2)
                dialog.close()
                self.wait_for(lambda: project not in windows)
                self.window.ai_chat_action.trigger()
                self.wait_for(lambda: project in windows and not windows[project].busy)
                dialog = windows[project]
                self.assertEqual(dialog.view.selected, session_id)
                self.assertEqual(dialog.transcript.toPlainText().count('已带入下一次请求'), 2)
                self.assertIn('已取消，未派发', dialog.transcript.toPlainText())
                live.assert_not_called()
            finally:
                for event in (*release, body_release):
                    event.set()

    def test_qt_periodic_refresh_reports_read_failure_without_blocking_other_actions(self):
        from PySide6.QtWidgets import QMessageBox

        self.controller.submit('create', self.root / 'refresh', '自动刷新的模拟项目')
        self.wait_for(lambda: len(self.window.projects) == 1 and self.window.selected_project)
        selected = self.window.selected_project
        adapter = self.controller.adapter
        dirty = adapter._service.projects.dirty
        failures = []
        refreshes = []
        take_updates = adapter.take_updates

        def fail_once(context):
            if not failures:
                failures.append(context.identity.project_id)
                raise PermissionError('simulated read sharing violation')
            return dirty(context)

        def observe():
            projects, logs, results = take_updates()
            refreshes.extend(r.error for r in results if r.operation == 'refresh')
            return projects, logs, results

        with patch.object(adapter._service.projects, 'dirty', side_effect=fail_once), \
                patch.object(adapter, 'take_updates', side_effect=observe), \
                patch.object(QMessageBox, 'warning', return_value=QMessageBox.StandardButton.Ok) as modal:
            self.wait_for(lambda: any(refreshes) and '自动刷新失败' in self.window.statusBar().currentMessage())
            self.assertTrue(self.window.refresh_warning.isVisible())
            self.assertEqual(failures, [selected])
            self.assertEqual(self.window.selected_project, selected)
            self.assertEqual([p.project_id for p in self.window.projects], [selected])
            self.wait_for(lambda: refreshes and not refreshes[-1])
            self.assertTrue(self.window.refresh_warning.isHidden())
            self.assertNotIn('自动刷新失败', self.window.statusBar().currentMessage())
            modal.assert_not_called()
            self.controller.submit('open', self.root / 'missing-project')
            self.wait_for(lambda: modal.called)
            self.assertIn('项目操作未完成', modal.call_args.args)
            self.assertEqual(self.window.selected_project, selected)

    def test_qt_chat_reads_only_the_open_project_serial_monitor(self):
        from qt_execution_fakes import model_for_project_handoff
        model_for_project_handoff(self)
        from contextlib import ExitStack
        from dataclasses import replace
        from functools import partial
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from qt_serial_fakes import SerialHarness
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.models.serial_models import SerialSettings
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService
        from src.services.ai_store import profile_fingerprint

        marker = 'SERIAL-RX-7963'
        offered = []

        class Client(DiagnosticModelClient):
            from qt_execution_fakes import continue_chat_intent as complete

            def complete_stream(self, history, tools, stop, on_text=None):
                offered.append({tool['name'] for tool in tools})
                if len(offered) == 1:
                    return ModelReply('', [dict(id='fixture-read', name='read_serial_log', arguments={})], history)
                if marker not in str(history):
                    raise AssertionError('串口输出未送达模拟模型')
                answer = '本次读取到模拟串口输出 ' + marker
                return ModelReply(answer, [], history + [dict(role='assistant', content=answer)])

        with ExitStack() as guards:
            guards.enter_context(patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'models'))
            guards.enter_context(patch('src.services.ai_case_store.open_shared_cases',
                side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'cases')))
            guards.enter_context(patch('src.services.qt_ai_chat.AiDiagnosticService',
                side_effect=partial(AiDiagnosticService, client_factory=Client)))
            physical = guards.enter_context(patch('serial.Serial', side_effect=AssertionError('physical serial')))
            harness = SerialHarness().start()
            guards.callback(harness.stop)
            self.controller.submit('create', self.root / 'serial-chat', '串口材料')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            project = self.window.selected_project
            adapter = self.controller.adapter
            service = adapter._service
            ctx = service.projects.opened[project]
            port = 'COM7963'
            ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini').save([ChannelConfig('channel_7',
                enabled=True, serial_port=port, vlan_name='VLAN107', network_card_ip='192.0.2.7', device_manage_ip='192.0.2.1')])
            profile = service.models.save_profile(ProviderProfile(model='fixture', context_tokens=65536), 'fixture-key')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            service.models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
            self.controller.submit('serial_show', project)
            self.wait_for(lambda: project in adapter._executions and adapter._executions[project].terminal is not None)
            manager = adapter._executions[project].manager
            session = manager.acquire_monitor('fixture', SerialSettings(port))
            guards.callback(manager.release, 'fixture', port, wait=True)
            harness.drivers[port].input.put(marker.encode('ascii'))
            self.wait_for(lambda: session.cursor() == len(marker))
            self.window.ai_chat_action.trigger()
            windows = self.controller.ai_chat.windows
            self.wait_for(lambda: project in windows and not windows[project].busy)
            dialog = windows[project]
            QTest.mouseClick(dialog.new_button, Qt.MouseButton.LeftButton)
            global_panel = windows['']
            self.wait_for(lambda: (dialog.view and dialog.view.selected and not dialog.busy)
                          or (global_panel.view and global_panel.view.selected and not global_panel.busy
                              and global_panel.feedback.text()))
            self.assertTrue(dialog.view.selected, global_panel.feedback.text())
            dialog.composer.setPlainText('通道7 读取这条串口的近期输出')
            QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
            try:
                self.wait_for(lambda: (marker in dialog.transcript.toPlainText() and not dialog.view.running)
                              or bool(dialog.feedback.text()))
            except AssertionError as error:
                self.fail(f'{error}; status={dialog.status.text()}; offered={offered}; '
                          f'transcript={dialog.transcript.toPlainText()}; latest={dialog.view.latest_status}')
            self.assertFalse(dialog.feedback.text(), dialog.feedback.text())
            self.assertIn('可读取已打开串口', dialog.status.text())
            self.assertTrue(dialog.view.passive_serial)
            self.assertEqual(offered[0], {'ask_user', 'read_test_evidence', 'read_serial_log'})
            self.assertEqual(manager.existing_session(SerialSettings(port)), session)
            self.assertFalse(harness.drivers[port].writes)
            physical.assert_not_called()
            out = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if out:
                self.assertTrue(dialog.grab().save(str(Path(out) / 'ai-passive-serial.png')))
            dialog.permission_action.trigger()
            self.wait_for(lambda: dialog.progress_dialog is not None and not dialog.busy)
            self.assertIn('本会话实时取证：仅可读取已打开的本项目串口', dialog.progress_text.toPlainText())

    def test_qt_chat_switches_to_configured_local_channel_without_model_or_device(self):
        from qt_execution_fakes import model_for_project_handoff
        model_for_project_handoff(self)
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_case_store import open_shared_cases

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'models'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'cases')):
            self.controller.submit('create', self.root / 'channel', '通道路由')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            project = self.window.selected_project
            service = self.controller.adapter._service
            config = service.projects.opened[project].config_dir / 'network_card_ip.ini'
            ChannelConfigStore(config).save([ChannelConfig('channel_7', enabled=True, vlan_name='VLAN107',
                serial_port='COM7963', network_card_ip='192.0.2.7', device_manage_ip='192.0.2.1')])
            profile = service.models.save_profile(ProviderProfile(model='fixture', context_tokens=65536), 'fixture-key')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.window.ai_chat_action.trigger()
            chat = self.controller.ai_chat
            self.wait_for(lambda: project in chat.windows and not chat.windows[project].busy)
            dialog = chat.windows[project]
            QTest.mouseClick(dialog.new_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: dialog.view and dialog.view.selected and not dialog.busy)
            general = dialog.view.selected
            backend = self.controller.adapter._ai_chats[project]
            self.assertEqual(dialog.new_button.text(), '新建会话')
            self.assertNotIn('普通问答', dialog.status.text())
            with patch.object(backend.conversation, 'send', side_effect=AssertionError('仅切换会话')) as submit, \
                    patch.object(backend.diagnostic, 'client_factory', side_effect=AssertionError('无需模型识别')) as model:
                dialog.composer.setPlainText('切换到 dut07')
                QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: not dialog.busy and dialog.view.selected_targets == (7,))
                self.assertEqual(dialog.view.selected, general)
                self.assertIn('DUT07', dialog.status.text().replace(' ', ''))
                self.assertIn('可读取已打开串口', dialog.status.text())
                self.assertTrue(dialog.view.passive_serial)
                self.assertFalse(backend.conversation.collection_status(backend.selected)['enabled'])
                self.assertFalse(backend.access.permission_revision)
                self.assertEqual(dialog.composer.toPlainText(), '')
                self.assertFalse(dialog.stop_button.isEnabled())
                self.assertTrue(dialog.view.writable)
                self.assertEqual(backend.store.chat(backend.selected)['target']['port'], 'COM7963')
                output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
                if output:
                    self.assertTrue(dialog.grab().save(str(Path(output) / 'ai-local-channel-switch.png')))
                submit.assert_not_called()
                model.assert_not_called()

            import json
            import threading
            from src.core.ai_client import DiagnosticModelClient
            from src.models.ai_diagnostics import ModelReply
            from src.services.ai_session_router import LOCAL_PC_ROUTE_INSTRUCTIONS as ROUTE_INSTRUCTIONS

            entered, release = threading.Event(), threading.Event()
            channel_session = dialog.view.selected
            intents = []

            class Client(DiagnosticModelClient):
                def complete(self, history, tools, stop):
                    assert history[0]['content'] == ROUTE_INSTRUCTIONS and not tools
                    request = json.loads(history[1]['content'])
                    intents.append(request['message'])
                    entered.set()
                    assert release.wait(6)
                    if request['message'].startswith('模拟识别失败'):
                        return ModelReply('invalid-json', [], history)
                    return ModelReply(json.dumps(dict(intent='switch', scope='device', channel=7,
                        question='', clarification='')), [], history)

            with patch.object(backend.diagnostic, 'client_factory', Client), \
                    patch.object(backend.conversation, 'send', side_effect=AssertionError('仅切换会话')) as submit:
                QTest.mouseClick(dialog.new_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: not dialog.busy and dialog.view.selected != channel_session)
                second_thread = dialog.view.selected
                question = '请把排查对象换到七号测试位'
                try:
                    dialog.composer.setPlainText(question)
                    QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
                    self.wait_for(lambda: entered.is_set() and dialog.view.routing and not dialog.busy)
                    self.assertIn('正在识别会话目标', dialog.status.text())
                    self.assertTrue(dialog.stop_button.isEnabled())
                    self.assertEqual(dialog.view.messages[-1].text, question)
                    if output:
                        self.assertTrue(dialog.grab().save(str(Path(output) / 'ai-natural-target-pending.png')))
                finally:
                    release.set()
                self.wait_for(lambda: not dialog.view.routing and dialog.view.selected_targets == (7,))
                self.assertEqual(dialog.view.selected, second_thread)
                self.assertIn('DUT07', dialog.status.text().replace(' ', ''))
                self.assertEqual(intents, [question])
                for suffix, replacement in [('重试', ''), ('保留新输入', '手工输入的下一条')]:
                    entered.clear()
                    release.clear()
                    failed = '模拟识别失败' + suffix + '，请把排查对象换到另一个测试位'
                    try:
                        dialog.composer.setPlainText(failed)
                        QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
                        self.wait_for(lambda: entered.is_set() and dialog.view.routing and not dialog.busy)
                        if replacement:
                            dialog.composer.setPlainText(replacement)
                    finally:
                        release.set()
                    self.wait_for(lambda: dialog.view.retry_input == failed and not dialog.view.routing)
                    self.assertEqual(dialog.composer.toPlainText(), replacement or failed)
                    self.assertIn('目标识别失败', dialog.latest_status.text())
                submit.assert_not_called()

            # The actual Qt send/selection/render path, with a synthetic completed
            # business receipt. Device execution and authorization are independently
            # covered by the NativeBusinessTests Fake-device job regression.
            ChannelConfigStore(config).save([
                ChannelConfig('channel_' + str(n), enabled=True, vlan_name='VLAN10' + str(n),
                              serial_port='COM796' + str(n), network_card_ip='192.0.2.' + str(n),
                              device_manage_ip='192.0.2.1') for n in (7, 8)])
            QTest.mouseClick(dialog.new_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and dialog.view.selected != second_thread)
            version_thread = dialog.view.selected
            profile = backend._session_profile(backend.store.chat(backend.selected))
            sent = []

            def fake_version_receipt(identifier, text, **kwargs):
                from src.models.capabilities import fingerprint
                session = backend.store.chat(identifier)
                turn = backend.conversation.global_access.valid(session)
                target = session['target']['channel']
                self.assertEqual(turn.fixed, ('device.version', {'channel_ids': [target]}))
                sent.append((target, text, kwargs['_user_text']))
                backend.conversation.message(identifier, 'user', kwargs['_user_text'])
                job = 'fixture-' + str(target)
                backend.store.update_chat(identifier, qt_operator_jobs={job: '查询版本'}, qt_global_job_root=turn.root,
                    last_product_job=dict(job=job, capability='device.version', channels=[target]))
                receipt = dict(job_id=job, state='succeeded', capability_id='device.version', session_id=identifier,
                               principal=fingerprint(('local', turn.root, project)), request={'arguments': {'channel_ids': [target]}})
                with patch.object(backend.operator_actions.execution.capabilities.jobs, '_row', return_value=receipt):
                    backend.operator_actions.publish_jobs(identifier, backend.store.chat(identifier))

            with patch.object(backend.access, 'active', return_value=True), \
                    patch.object(backend.access, 'profile', profile), \
                    patch.object(backend, '_local_business_adapter'), \
                    patch.object(backend.conversation, 'send', side_effect=fake_version_receipt), \
                    patch.object(backend.diagnostic, 'client_factory', side_effect=AssertionError('版本查询无需模型识别')) as model:
                for n, question in ((7, '查询DUT07的软件版本'), (8, '再查询DUT08的')):
                    dialog.composer.setPlainText(question)
                    QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
                    self.wait_for(lambda: not dialog.busy and dialog.view.selected_targets == (n,))
                    self.assertEqual(dialog.view.selected, version_thread)
                    self.assertEqual(dialog.target_button.text(), '当前目标：DUT%02d' % n)
                    thread = next(row for row in dialog.view.sessions if row.identifier == version_thread)
                    self.assertEqual(thread.title, '查询DUT07的软件版本')
                    self.assertEqual(thread.job_label, 'DUT%02d · 查询版本 · 已完成' % n)
                    self.assertTrue(any(m.text.endswith(question) for m in dialog.view.messages if m.role == 'user'))
                    self.assertEqual(dialog.composer.toPlainText(), '')
                    if n == 7:
                        dialog.close()
                        self.wait_for(lambda: project not in chat.windows)
                        self.window.ai_chat_action.trigger()
                        self.wait_for(lambda: project in chat.windows and chat.windows[project].view is not None
                                      and not chat.windows[project].busy)
                        dialog = chat.windows[project]
                        self.assertEqual(dialog.view.selected, version_thread)
                        self.assertEqual(dialog.view.selected_targets, (7,))
                self.assertEqual(sent, [(7, '查询DUT07的软件版本', '查询DUT07的软件版本'),
                                        (8, '查询DUT08的软件版本', '再查询DUT08的')])
                model.assert_not_called()

    def test_qt_ordinary_reply_event_cancelled_without_body_keeps_request_identity(self):
        from functools import partial
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService

        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        class Client(DiagnosticModelClient):
            from qt_execution_fakes import continue_chat_intent as complete

            def complete_stream(inner, history, tools, stop, on_text=None):
                if tools:
                    raise AssertionError('ordinary reply received tools')
                if release.is_set():
                    from src.core.ai_client import ModelRequestTimeout
                    raise ModelRequestTimeout('读取超时（ReadTimeout）', reason='read_timeout', timeout=inner.profile.timeout)
                entered.set()
                if not release.wait(8) or stop.is_set():
                    raise InterruptedError('fixture cancellation')
                raise AssertionError('fixture expected cancellation')

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'event-legacy'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'event-cases')), \
                patch('src.services.qt_ai_chat.AiDiagnosticService', side_effect=partial(AiDiagnosticService, client_factory=Client)):
            self.controller.submit('create', self.root / 'event-project', '会话状态专项')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            project = self.window.selected_project
            profile = self.controller.adapter._service.models.save_profile(
                ProviderProfile(model='event-fixture', context_tokens=65536), 'synthetic-fixture')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.window.ai_chat_action.trigger()
            windows = self.controller.ai_chat.windows
            self.wait_for(lambda: project in windows and not windows[project].busy)
            dialog = windows[project]
            # This regression owns the original project-only reply, which has no
            # global tool grant. The paired workspace regression uses the Send button.
            chat = self.controller.ai_chat
            self.assertTrue(chat.submit(dialog, 'ai_chat_new', ('native',)))
            self.wait_for(lambda: dialog.view and dialog.view.selected and not dialog.busy)
            dialog.composer.setPlainText('合成无正文取消')
            self.assertTrue(chat.submit(dialog, 'ai_chat_send', (dialog.view.selected, dialog.composer.toPlainText()),
                                        model_reviewed=True))
            try:
                self.wait_for(lambda: entered.is_set() and dialog.view.activity is not None and
                    dialog.view.activity.source == 'model_reply' and dialog.stop_button.isEnabled())
                active = dialog.view
                request_id = active.activity.request_id
                self.assertTrue(request_id)
                self.assertIn('模型回复 · 运行中', dialog.latest_status.toolTip())
                self.assertIn(request_id, dialog.latest_status.toolTip())
                self.assertIn('等待正文', dialog.latest_status.toolTip())
                self.assertNotIn(request_id, dialog.transcript.toPlainText())
                dialog.stop_button.click()
                self.wait_for(lambda: dialog.view.activity is not None and dialog.view.activity.state == 'cancelling')
                self.assertEqual(dialog.view.activity.request_id, request_id)
            finally:
                release.set()
            self.wait_for(lambda: not dialog.busy and not dialog.view.running)
            self.assertEqual(dialog.view.activity.state, 'cancelled')
            self.assertEqual(dialog.view.activity.request_id, request_id)
            self.assertTrue(dialog.latest_status.text().startswith('已按操作停止模型回复'))
            self.assertIn('本次未收到回复正文', dialog.request_info.text())
            self.assertIn('fixture cancellation', dialog.latest_status.toolTip())
            dialog.show_view(active)
            self.assertEqual(dialog.view.activity.state, 'cancelled')
            self.assertNotIn(request_id, dialog.transcript.toPlainText())
            cancelled_view = dialog.view
            dialog.resize(1417, 840)
            self.assertTrue(chat.submit(dialog, 'ai_chat_send', (dialog.view.selected, '是 DUT01 的适配固件'),
                                        model_reviewed=True))
            try:
                self.wait_for(lambda: dialog.view.activity and dialog.view.activity.headline == '模型回复超时（60 秒）'
                              and not dialog.busy and not dialog.view.running)
            except AssertionError as exc:
                self.fail(f'{exc}; {dialog.latest_status.text()}; {dialog.request_info.text()}')
            self.assertTrue(dialog.latest_status.text().startswith('模型回复超时（60 秒）'))
            self.assertIn('本次未收到回复正文', dialog.request_info.text())
            self.assertIn('DUT01 升级尚未启动', dialog.request_info.text())
            self.assertNotEqual(dialog.view.activity.request_id, request_id)
            if not dialog.request_info.isVisible():
                dialog.detail_toggle.click()
            self.wait_for(dialog.request_info.isVisible)
            self.assertEqual(dialog.latest_status.text(), '模型回复超时（60 秒）')
            capture = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if capture:
                self.assertTrue(dialog.grab().save(str(Path(capture) / 'model-reply-timeout.png')))
            dialog.new_button.click()
            self.wait_for(lambda: not dialog.busy and dialog.view.selected != cancelled_view.selected)
            dialog.show_view(cancelled_view)
            self.assertNotIn(request_id, dialog.latest_status.toolTip())
            self.assertNotEqual(dialog.view.selected, cancelled_view.selected)

    def test_qt_reopened_chat_displays_only_its_saved_context_usage_as_history(self):
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.qt_ai_chat import CHAT_PAGE

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-chat'), \
             patch('src.services.ai_case_store.open_shared_cases',
                   side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'chat-cases')):
            root = self.root / 'historical-context'
            self.controller.submit('create', root, '合成历史用量')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            project = self.window.selected_project
            profile = self.controller.adapter._service.models.save_profile(
                ProviderProfile(model='fixture-context', context_tokens=65536), 'synthetic-context-key')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.window.ai_chat_action.trigger()
            chat = self.controller.ai_chat
            self.wait_for(lambda: project in chat.windows and not chat.windows[project].busy)
            dialog = chat.windows[project]
            store = self.controller.adapter._model_settings.stores[project]
            snapshot = dict(identity=dict(capacity=65536), state='completed', basis='reply',
                source='api', input_tokens=12, output_tokens=3, total_tokens=15,
                updated='2026-11-25T10:00:00+08:00')
            estimated = dict(identity=dict(capacity=0), state='cancelled', basis='input',
                source='estimate', input_tokens=27, output_tokens=None, total_tokens=27,
                updated='2026-11-25T10:01:00+08:00')
            sessions = []
            for value in (snapshot, estimated, None, None):
                previous = dialog.view.selected
                dialog.new_button.click()
                self.wait_for(lambda: dialog.view.selected and dialog.view.selected != previous and not dialog.busy)
                identifier = dialog.view.selected
                sessions.append(identifier)
                if value is not None:
                    store.update_chat(identifier, context_usage=value)
            store.append_chat(sessions[0], {'role': 'user', 'text': '前一页的留存消息'})
            for number in range(CHAT_PAGE):
                store.append_chat(sessions[0], {'role': 'user', 'text': f'最近一页消息 [{number}]'})
            child = dict(store.chat(sessions[3]), id='fixture-upgrade-execution')
            store.create_chat(child)
            store.bind_chat_execution(sessions[3], child['id'], dict(thread_execution=child['id']))
            store.update_chat(sessions[3], qt_route_usage=dict(snapshot, request_kind='intent_route',
                              model='fixture-context', input_tokens=200, output_tokens=24, total_tokens=224))
            store.save_job_reply(child['id'], 'fixture-job', '固件升级已完成')
            dialog.close()
            self.wait_for(lambda: project not in chat.windows)
            self.controller.submit('close', project, 'discard')
            self.wait_for(lambda: not self.window.projects)
            self.controller.submit('open', root)
            self.wait_for(lambda: self.window.selected_project == project and self.window.ai_chat_action.isEnabled())
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: project in chat.windows and not chat.windows[project].busy)
            dialog = chat.windows[project]

            def select(identifier):
                row = next(i for i in range(dialog.sessions.count())
                           if dialog.sessions.item(i).data(Qt.ItemDataRole.UserRole) == identifier)
                dialog.sessions.setCurrentRow(row)
                self.wait_for(lambda: dialog.view.selected == identifier and not dialog.busy)
                self.assertFalse(dialog.view.running)

            select(sessions[0])
            historical = dialog.view
            self.assertIsNone(historical.page_cursor)
            self.assertIsNotNone(historical.next_cursor)
            transcript = dialog.transcript.toPlainText()
            self.assertIn('最近一页消息 [0]', transcript)
            self.assertIn(f'最近一页消息 [{CHAT_PAGE - 1}]', transcript)
            self.assertNotIn('前一页的留存消息', transcript)
            self.assertIn('已保存历史用量（非当前请求）', dialog.usage.toolTip())
            self.assertIn('接口返回：输入 12，输出 3，合计 15 Token', dialog.usage.toolTip())
            self.assertIn('记录当时上限 65,536', dialog.usage.toolTip())
            self.assertEqual(dialog.usage.text(), '上次请求 · 答复 · 0.02%')
            self.assertEqual(dialog.usage_value.text(), '15 / 65,536 Token')
            self.assertEqual(dialog.usage_progress.value(), 2)
            self.assertFalse(dialog.usage_progress.isHidden())
            self.assertIs(dialog.usage.parentWidget(), dialog.scope_info.parentWidget())
            self.assertIs(dialog.usage_progress.parentWidget(), dialog.scope_info.parentWidget())
            select(sessions[1])
            self.assertIn('UTF-8 字节估算', dialog.usage.toolTip())
            self.assertIn('输入约 27 Token', dialog.usage.toolTip())
            self.assertIn('完整回复用量未知', dialog.usage.toolTip())
            self.assertIn('原请求取消', dialog.usage.toolTip())
            self.assertIn('用量未核实', dialog.usage.text())
            self.assertTrue(dialog.usage_progress.isHidden())
            self.assertTrue(dialog.usage_value.isHidden())
            self.assertNotIn('合计 15', dialog.usage.toolTip())
            select(sessions[3])
            self.assertIn('固件升级已完成', dialog.transcript.toPlainText())
            self.assertEqual(dialog.usage.text(), '本步未调用模型\n上次请求 · 目标识别 · 0.34%')
            self.assertEqual(dialog.usage_value.text(), '224 / 65,536 Token')
            self.assertEqual(dialog.usage_progress.value(), 34)
            select(sessions[2])
            self.assertIn('已保存历史用量未知', dialog.usage.toolTip())
            dialog.show_view(historical)
            self.assertEqual(dialog.view.selected, sessions[2])
            self.assertNotIn('合计 15', dialog.usage.toolTip())
            select(sessions[0])
            self.assertIn('合计 15', dialog.usage.toolTip())
            reopened = self.controller.adapter._model_settings.stores[project]
            self.assertEqual(reopened.chat(sessions[0])['context_usage'], snapshot)
            self.assertEqual(reopened.chat(sessions[1])['context_usage'], estimated)
            self.assertFalse(reopened.chat(sessions[2]).get('context_usage'))
            from src.models.qt_ai_chat import ChatContextUsageView
            from src.ui.qt.theme import V13_PALETTE
            for used, color in ((79, V13_PALETTE.brand), (80, V13_PALETTE.warning.symbol),
                                (95, V13_PALETTE.error.symbol), (120, V13_PALETTE.error.symbol)):
                dialog._show_context_usage(ChatContextUsageView('预计输入', used, 100, True))
                self.assertEqual(dialog.usage_progress.property('usageColor'), color)
                self.assertEqual(dialog.usage_progress.value(), min(used * 100, 10000))
                self.assertIn(f'约 {used}.00%', dialog.usage.text())
            dialog._show_context_usage(ChatContextUsageView('上下文用量', 23))
            self.assertTrue(dialog.usage_progress.isHidden())
            self.assertEqual(dialog.usage_value.text(), '23 / 上限未知 Token')
            self.assertNotIn('%', dialog.usage.text())
            dialog._show_context_usage(historical.context_usage)
            dialog.resize(900, 700)
            QTest.qWait(30)
            if not dialog.detail_toggle.isChecked():
                dialog.detail_toggle.click()
            QTest.qWait(30)
            self.assertTrue(dialog.usage.isVisible())
            self.assertTrue(dialog.usage_progress.isVisible())
            self.assertTrue(dialog.usage_value.isVisible())
            self.assertLessEqual(dialog.usage_value.geometry().right(), dialog.scope_info.parentWidget().width())

    def test_qt_ai_chat_sends_and_reopens_original_persisted_history(self):
        from qt_execution_fakes import model_for_project_handoff
        model_for_project_handoff(self)
        from functools import partial
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService

        release = threading.Event()
        self.addCleanup(release.set)

        class Client(DiagnosticModelClient):
            from qt_execution_fakes import continue_chat_intent as complete

            def complete_stream(self, history, tools, stop, on_text=None):
                on_text('合成回复片段')
                if not release.wait(6) or stop.is_set():
                    raise InterruptedError('界面验证超时或取消')
                reply = '合成回复结果'
                return ModelReply(reply, [], history + [dict(role='assistant', content=reply)])

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-chat'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'chat-case-fixture')), \
                patch('src.services.qt_ai_chat.AiDiagnosticService', side_effect=partial(AiDiagnosticService, client_factory=Client)):
            self.controller.submit('create', self.root / 'chat-a', 'AI 会话项目 A')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            first = self.window.selected_project
            profile = self.controller.adapter._service.models.save_profile(
                ProviderProfile(model='fixture-chat', context_tokens=65536), 'synthetic-chat-key')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.assertEqual(self.window.ai_chat_action.text(), 'Ai助手')
            self.window.ai_chat_action.trigger()
            chat = self.controller.ai_chat
            self.wait_for(lambda: first in chat.windows and not chat.windows[first].busy)
            dialog = chat.windows[first]
            self.assertFalse(dialog.send_button.isEnabled())
            self.assertEqual(dialog.windowTitle(), 'AI 助手 · AI 会话项目 A')
            self._assert_ai_project_title(chat.host, 'AI 会话项目 A')
            self.assertLessEqual(dialog.width(), dialog.screen().availableGeometry().width())
            self.assertLessEqual(dialog.height(), dialog.screen().availableGeometry().height())
            QTest.mouseClick(dialog.new_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: dialog.view is not None and dialog.view.selected and not dialog.busy)
            chosen = dialog.view.selected
            dialog.composer.setPlainText('合成测试问题')
            self.assertTrue(dialog.send_button.isEnabled(), dialog.status.text())
            QTest.mouseClick(dialog.send_button, Qt.MouseButton.LeftButton)
            try:
                self.wait_for(lambda: dialog.feedback.text() or
                    ('合成回复片段' in dialog.transcript.toPlainText() and dialog.stop_button.isEnabled()))
                self.assertFalse(dialog.feedback.text(), dialog.feedback.text())
                self.assertIn('合成回复片段', dialog.transcript.toPlainText())
                self.assertTrue(dialog.stop_button.isEnabled())
                running_view = dialog.view
                request_id = running_view.activity.request_id
                self.assertIn('当前答复请求记录', dialog.usage.toolTip())
                self.assertIn('预计输入', dialog.usage.text())
                self.assertIn('约', dialog.usage_value.text())
                self.assertIn('模型回复 · 运行中', dialog.latest_status.toolTip())
                self.assertIn(request_id, dialog.latest_status.toolTip())
                self.assertNotIn(request_id, dialog.transcript.toPlainText())
                self.window.show_all_projects()
                self.window.ai_chat_action.trigger()
                self.wait_for(lambda: chat.host.stack.currentWidget() is dialog and not chat.windows[''].busy)
                self.assertEqual(dialog.view.selected, chosen)
                self._assert_ai_project_title(chat.host, 'AI 会话项目 A')
                self.assertTrue(dialog.view.running)
                self.window.select_project(first)
                self.window.ai_chat_action.trigger()
                self.assertIs(chat.host.stack.currentWidget(), dialog)
                self.assertEqual(dialog.view.selected, chosen)
                self._assert_ai_project_title(chat.host, 'AI 会话项目 A')
                dialog.close()
                self.wait_for(lambda: first not in chat.windows)
                self._assert_ai_project_title(chat.host, 'AI 会话项目 A')
                self.window.ai_chat_action.trigger()
                self.wait_for(lambda: first in chat.windows and not chat.windows[first].busy)
                dialog = chat.windows[first]
                self.assertEqual(dialog.view.selected, chosen)
                self._assert_ai_project_title(chat.host, 'AI 会话项目 A')
            finally:
                release.set()
            self.wait_for(lambda: '合成回复结果' in dialog.transcript.toPlainText() and not dialog.stop_button.isEnabled())
            self.assertIn('合成测试问题', dialog.transcript.toPlainText())
            self.assertNotIn('合成回复片段', dialog.transcript.toPlainText())
            self.assertEqual(dialog.view.activity.request_id, request_id)
            self.assertIn('模型回复 · 已完成', dialog.latest_status.toolTip())
            dialog.show_view(running_view)
            self.assertIn('模型回复 · 已完成', dialog.latest_status.toolTip())
            self.assertIn('65,536', dialog.usage_value.text())
            self.assertIn('非当前请求', dialog.usage.toolTip())
            self.assertEqual(dialog.composer.toPlainText(), '')
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / 'ai-chat-window.png')))
            self.assertTrue(dialog.progress_action.isEnabled())
            dialog.permission_action.trigger()
            self.wait_for(lambda: dialog.progress_dialog is not None and not dialog.busy)
            self.assertIn('会话权限', dialog.progress_dialog.windowTitle())
            self.assertIn('当前会话权限：', dialog.progress_text.toPlainText())
            dialog.review_action.trigger()
            self.wait_for(lambda: not dialog.busy and '没有待确认操作' in dialog.feedback.text())
            from PySide6.QtWidgets import QPushButton
            review = dict(session_id=chosen, id='fixture-action', fingerprint='fixture-fingerprint',
                          scope='pc', target=None, name='模拟查询', assessment={'reason': '人工确认'},
                          params={'资源': '测试夹具'})
            with patch.object(dialog, '_submit') as submit:
                dialog.review_action_result(chosen, review)
                if output:
                    self.assertTrue(dialog.session_card.grab().save(str(Path(output) / 'session-approval.png')))
                dialog.show_view(dialog.view)
                self.assertTrue(dialog.session_card.isHidden())
                submit.assert_not_called()
                for decision, title in ((False, '拒绝'), (True, '批准本次操作')):
                    dialog.review_action_result(chosen, review)
                    controls = {b.text(): b for b in dialog.session_card.findChildren(QPushButton)}
                    controls[title].click()
                    submit.assert_called_with('ai_chat_decide', chosen, 'fixture-action', 'fixture-fingerprint', decision)
            dialog.progress_action.trigger()
            self.wait_for(lambda: dialog.progress_dialog is not None and not dialog.busy)
            retained = dialog.progress_dialog
            self.assertTrue(dialog.progress_text.isReadOnly())
            self.assertIn('本会话尚未开始连续诊断', dialog.progress_text.toPlainText())
            store = self.controller.adapter._model_settings.stores[first]
            store.update_chat(chosen, diagnostic_task=dict(goal='核对留存材料', steps=[dict(status='completed', text='原步骤')],
                checks=[dict(tool='原检查', evidence_id='历史证据', failed=True)], findings=[], reason='已停止'))
            dialog.progress_action.trigger()
            self.wait_for(lambda: not dialog.busy and '已检查：原步骤' in dialog.progress_text.toPlainText())
            self.assertIs(dialog.progress_dialog, retained)
            self.assertLessEqual(retained.width(), retained.screen().availableGeometry().width())
            self.assertLessEqual(retained.height(), retained.screen().availableGeometry().height())
            self.assertRegex(dialog.progress_text.toPlainText(), r'原检查[^\n]*历史证据[^\n]*失败/受阻')
            self.assertIn('结束原因：已停止', dialog.progress_text.toPlainText())
            if output:
                self.assertTrue(retained.grab().save(str(Path(output) / 'ai-chat-progress.png')))
            dialog.composer.setPlainText('未发送的草稿')
            QTest.mouseClick(dialog.new_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and dialog.view.selected != chosen)
            self.assertEqual(dialog.composer.toPlainText(), '')
            self.assertIsNone(dialog.progress_dialog)
            dialog.show_progress(chosen, '过期回执')
            dialog.show_permissions(chosen, '旧偏好', '旧权限', False)
            self.assertIsNone(dialog.progress_dialog)
            self.assertNotIn('合成回复结果', dialog.transcript.toPlainText())
            self.controller.submit('create', self.root / 'chat-b', 'AI 会话项目 B')
            self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != first)
            second = self.window.selected_project
            self.window.ai_chat_action.trigger()
            chat.select_workspace_project(second)
            self.wait_for(lambda: second in chat.windows and not chat.windows[second].busy)
            self.assertFalse(chat.windows[second].view.sessions)
            self.assertFalse(chat.windows[second].progress_action.isEnabled())
            self.assertFalse(chat.windows[second].permission_action.isEnabled())
            self.assertEqual(chat.windows[second].composer.toPlainText(), '')
            dialog.sessions.setCurrentRow(next(i for i in range(dialog.sessions.count())
                if dialog.sessions.item(i).data(Qt.ItemDataRole.UserRole) == chosen))
            self.wait_for(lambda: not dialog.busy and dialog.view.selected == chosen)
            self.assertEqual(dialog.composer.toPlainText(), '未发送的草稿')
            dialog.composer.setPlainText('/任务')
            self.wait_for(lambda: dialog.commands.isVisible() and dialog.commands.count() >= 2)
            tasks = next(dialog.commands.item(i) for i in range(dialog.commands.count())
                         if dialog.commands.item(i).text() == '/任务列表')
            QTest.mouseClick(dialog.commands.viewport(), Qt.MouseButton.LeftButton,
                             pos=dialog.commands.visualItemRect(tasks).center())
            self.assertEqual(dialog.composer.toPlainText(), '/任务列表')
            self.assertIn('合成回复结果', dialog.transcript.toPlainText())
            dialog.progress_action.trigger()
            self.wait_for(lambda: dialog.progress_dialog is not None and not dialog.busy)
            self.assertIn('已检查：原步骤', dialog.progress_text.toPlainText())
            dialog.close()
            self.wait_for(lambda: first not in chat.windows)

    def test_qt_ai_report_confirmation_binds_the_project_and_report_ids(self):
        from PySide6.QtWidgets import QInputDialog, QMessageBox
        from src.services.ai_case_store import open_shared_cases

        chat = self.controller.ai_chat
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-reports'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'report-case-fixture')):
            self.controller.submit('create', self.root / 'reports-a', '诊断报告项目 A')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            first = self.window.selected_project
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: first in chat.windows and not chat.windows[first].busy)
            first_chat = chat.windows[first]
            store = self.controller.adapter._model_settings.stores[first]
            payload = dict(report='## 原始分析\n<img src="https://invalid.example/fixture">',
                           evidence='[1] 原始证据', question='合成诊断报告', channel=3, provider='fixture',
                           model='fixture-model', status='完成')
            store.save_report('fixture-report-a', payload)
            sample = ('已观察事实\n第 24 轮启动后，通道 3 的连通性检查超时。\n\n本地证据\n'
                      '串口记录包含启动完成标记，检查结果仍为超时。\n\n建议检查\n核对该通道的网卡绑定和检查时间。')
            store.save_report('fixture-report-b', dict(payload, question='第 24 轮连通性样例', report=sample))
            QTest.mouseClick(first_chat.reports_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: first in chat.report_windows and bool(chat.report_windows[first].rows))
            dialog = chat.report_windows[first]
            self.assertEqual(dialog.project_id, first)
            self.assertFalse(dialog.busy)
            self.assertLessEqual(dialog.height(), dialog.screen().availableGeometry().height())
            first_chat.close()
            self.assertTrue(dialog.isVisible())

            items = {dialog.reports.item(row).data(Qt.ItemDataRole.UserRole): dialog.reports.item(row)
                     for row in range(dialog.reports.count())}
            QTest.mouseClick(dialog.reports.viewport(), Qt.MouseButton.LeftButton,
                             pos=dialog.reports.visualItemRect(items['fixture-report-a']).center())
            self.wait_for(lambda: not dialog.busy and dialog.detail.identifier == 'fixture-report-a')
            self.assertEqual(dialog.reports.selectedItems(), [items['fixture-report-a']])
            self.assertEqual(dialog.analysis.toPlainText(), '原始分析\n<img src="https://invalid.example/fixture">')
            self.assertEqual(dialog.evidence.toPlainText(), payload['evidence'])

            active = dialog.detail.identifier
            with patch.object(QInputDialog, 'getText', return_value=('显示名称', True)):
                dialog.rename_action.trigger()
                self.wait_for(lambda: dialog.rows[active].title == '显示名称')
            self.assertEqual(store.report(active)['report'], payload['report'])
            display = next(dialog.reports.item(row) for row in range(dialog.reports.count())
                           if dialog.reports.item(row).data(Qt.ItemDataRole.UserRole) == 'fixture-report-b')
            QTest.mouseClick(dialog.reports.viewport(), Qt.MouseButton.LeftButton,
                             pos=dialog.reports.visualItemRect(display).center())
            self.wait_for(lambda: not dialog.busy and dialog.analysis.toPlainText() == sample)
            QTest.mouseClick(dialog.refresh_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy)
            self.assertEqual(dialog.detail.identifier, 'fixture-report-b')
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / 'ai-diagnostic-reports.png')))

            def decline(prompt):
                self.assertEqual(prompt.defaultButton(), prompt.button(QMessageBox.StandardButton.No))
                self.assertIn('诊断报告项目 A', prompt.text())
                self.assertIn('fixture-report-a', prompt.text())
                self.assertIn('fixture-report-b', prompt.text())
                return QMessageBox.StandardButton.No

            with patch.object(QMessageBox, 'exec', new=decline):
                dialog.clear_action.trigger()
            self.assertEqual(dialog.feedback.text(), '已取消删除')
            self.assertEqual(len(store.reports()), 2)

            self.controller.submit('create', self.root / 'reports-b', '诊断报告项目 B')
            self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != first)
            second = self.window.selected_project
            self.window.ai_chat_action.trigger()
            chat.select_workspace_project(second)
            self.wait_for(lambda: second in chat.windows and not chat.windows[second].busy)
            other = self.controller.adapter._model_settings.stores[second]
            other.save_report('fixture-report-a', dict(payload, report='项目 B 分析'))

            def approve(prompt):
                self.assertIn('诊断报告项目 A', prompt.text())
                store.save_report('arrived-during-confirmation', payload)
                return QMessageBox.StandardButton.Yes

            with patch.object(QMessageBox, 'exec', new=approve):
                dialog.clear_action.trigger()
            self.wait_for(lambda: set(dialog.rows) == {'arrived-during-confirmation'} and not dialog.busy)
            self.assertEqual(dialog.feedback.text(), '已删除 2 份报告')
            self.assertEqual(other.report('fixture-report-a')['report'], '项目 B 分析')

            # As in a monitored retry: no analysis, and the only remaining report is recovered.
            incident = dict(id='recovered', scenario='ra0', scope={}, cycle=238, recovered=True, normal=[], notes=[],
                            rows=[dict(kind='check', time=100, matched=False, output='ra0: No such device'),
                                  dict(kind='check', time=163, matched=True, output='ra0 UP')])
            store.save_report('recovered', dict(payload, report='', incident=incident, status='已恢复 · 留证完成'))
            store.delete_reports(['arrived-during-confirmation'])
            self.wait_for(lambda: dialog.recovered.isVisible() and len(dialog.rows) == 1)
            self.assertIn('仅留证（1）', dialog.recovered.text())
            self.assertEqual(dialog.reports.count(), 0)
            self.assertIsNone(dialog.detail)
            self.assertIn('已收起', dialog.metadata.text())
            QTest.mouseClick(dialog.recovered, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and dialog.detail and dialog.detail.identifier == 'recovered')
            self.assertIn('第 238 轮', dialog.reports.currentItem().text())
            self.assertIn('已恢复', dialog.analysis.toPlainText())
            dialog.reports.clearSelection()
            store.save_report('failed', dict(payload, status='失败'))
            self.wait_for(lambda: dialog.reports.count() == 2)
            self.assertEqual(dialog.detail.identifier, 'recovered')
            self.assertEqual(dialog._selected(), ())
            dialog.reports.selectAll()
            QTest.mouseClick(dialog.recovered, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and dialog.detail and dialog.detail.identifier == 'failed')
            dialog.reports.selectAll()
            self.assertEqual(dialog._selected(), ('failed',))
            self.assertIn('失败', dialog.reports.currentItem().text())
            def decline_all(prompt):
                self.assertIn('已收起的 1 份', prompt.text())
                self.assertIn('以下 2 份', prompt.text())
                return QMessageBox.StandardButton.No
            with patch.object(QMessageBox, 'exec', new=decline_all):
                dialog.clear_action.trigger()
            with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Yes):
                dialog.delete_action.trigger()
            self.wait_for(lambda: not dialog.busy and set(dialog.rows) == {'recovered'})
            self.assertEqual(store.report('recovered')['incident'], incident)
            self.controller.submit('close', first)
            self.wait_for(lambda: first not in chat.report_windows and len(self.window.projects) == 1)

    def test_qt_ai_report_handoff_confirms_legacy_target_without_sending(self):
        from dataclasses import asdict
        from PySide6.QtWidgets import QComboBox, QDialogButtonBox
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import DiagnosticTarget, ProviderProfile
        from src.services.ai_case_store import open_shared_cases

        chat = self.controller.ai_chat
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-handoff'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'handoff-case-fixture')), \
                patch('src.services.ai_conversation_service.AiConversationService.send', side_effect=AssertionError('handoff must not send')) as send, \
                patch('src.services.ai_diagnostic_service.AiDiagnosticService.submit', side_effect=AssertionError('handoff must not collect')) as collect:
            self.controller.submit('create', self.root / 'handoff-a', '接手报告项目 A')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            first = self.window.selected_project
            workspace = self.controller.adapter._service
            profile = workspace.models.save_profile(ProviderProfile(model='handoff-fixture'), 'synthetic-handoff-key')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: first in chat.windows and not chat.windows[first].busy)
            store = self.controller.adapter._model_settings.stores[first]
            config = ChannelConfigStore(workspace.projects.opened[first].config_dir / 'network_card_ip.ini')
            config.save([ChannelConfig('channel_7', vlan_name='vlan107', network_card_ip='192.0.2.10',
                                       device_manage_ip='192.0.2.1')])
            original = DiagnosticTarget(7, 'vlan142', 'COM42', '192.0.2.88', '192.0.2.2')
            store.save_report('snap-fixture', dict(report='带快照的合成报告', channel=7, target=asdict(original)))
            store.save_report('old-fixture', dict(report='旧报告合成分析', channel=7))
            chat.windows[first].reports_button.click()
            self.wait_for(lambda: first in chat.report_windows and chat.report_windows[first].detail is not None)
            report = chat.report_windows[first]
            items = {report.reports.item(row).data(Qt.ItemDataRole.UserRole): report.reports.item(row)
                     for row in range(report.reports.count())}
            report.reports.setCurrentItem(items['old-fixture'])
            self.wait_for(lambda: not report.busy and report.detail.identifier == 'old-fixture')
            chat.windows[first].close()
            report.handoff_button.click()
            self.wait_for(lambda: report.handoff_confirmation is not None)
            prompt = report.handoff_confirmation
            from src.ui.qt.blocker_review import FeedbackText
            instruction = prompt.findChild(FeedbackText)
            self.assertTrue(instruction.message.wordWrap())
            self.assertEqual(instruction.message.text(), instruction.text())
            target = prompt.findChild(QComboBox)
            buttons = prompt.findChild(QDialogButtonBox)
            cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
            self.assertEqual(target.currentIndex(), 0)
            self.assertTrue(cancel.isDefault())
            self.assertFalse(buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled())
            cancel.click()
            self.wait_for(lambda: report.feedback.text() == '已取消关联')
            self.assertEqual(store.chats(), [])

            report.handoff_button.click()
            self.wait_for(lambda: report.handoff_confirmation is not None)
            prompt = report.handoff_confirmation
            target = prompt.findChild(QComboBox)
            self.assertIn('COM7', target.itemText(1))
            target.setCurrentIndex(1)
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(prompt.grab().save(str(Path(output) / 'ai-report-handoff.png')))
            prompt.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()
            self.wait_for(lambda: first in chat.windows and chat.windows[first].view is not None and not chat.windows[first].busy)
            session = chat.windows[first]
            self.assertFalse(session.send_button.isEnabled())
            self.assertEqual(store.chat(session.view.selected)['source_report_id'], 'old-fixture')
            self.assertIn('关联报告 · old-fixture', session.evidence_info.text())
            report.reports.setCurrentItem(items['snap-fixture'])
            self.wait_for(lambda: not report.busy and report.detail.identifier == 'snap-fixture')
            report.handoff_button.click()
            self.wait_for(lambda: store.chat(session.view.selected)['source_report_id'] == 'snap-fixture')
            self.wait_for(lambda: '关联报告 · snap-fixture' in session.evidence_info.text())
            self.assertIsNone(report.handoff_confirmation)
            self.assertEqual(store.chat(session.view.selected)['target'], asdict(original))
            send.assert_not_called()
            collect.assert_not_called()

    def test_qt_reopens_local_device_chat_from_an_older_power_run(self):
        from dataclasses import asdict
        from functools import partial
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import DiagnosticTarget, ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService

        requests = []

        class Client(DiagnosticModelClient):
            def complete_stream(self, history, tools, stop, on_text=None):
                requests.append(history)
                reply = '旧批次串口曾报告链路中断，需结合当时日志核对。'
                return ModelReply(reply, [], history + [dict(role='assistant', content=reply)])

        chat = self.controller.ai_chat
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'old-models'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'old-cases')), \
                patch('src.services.qt_ai_chat.AiDiagnosticService',
                      side_effect=partial(AiDiagnosticService, client_factory=Client)):
            self.controller.submit('create', self.root / 'old-device', '设备历史项目')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            project = self.window.selected_project
            profile = self.controller.adapter._service.models.save_profile(
                ProviderProfile(model='历史分析模拟模型', context_tokens=65536), 'synthetic')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: project in chat.windows and not chat.windows[project].busy)
            service = self.controller.adapter._ai_chats[project]
            store = service.store
            identifier = 'old-device-session'
            row = dict(id=identifier, created='2026-11-01 09:00:00', title='通道 7 上次挂测',
                       target=asdict(DiagnosticTarget(7, 'vlan107', 'COM7', '192.0.2.10', '192.0.2.1')),
                       profile=asdict(profile), settings={}, run_id='previous-power-run', status='可继续', pending=None)
            store.create_chat(row)
            service.conversation.add_evidence(identifier, '原串口留存日志', '已留存链路中断')
            chat.windows[project].close()
            self.wait_for(lambda: project not in chat.windows)
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: project in chat.windows and chat.windows[project].sessions.count() > 0)
            dialog = chat.windows[project]
            for i in range(dialog.sessions.count()):
                item = dialog.sessions.item(i)
                if item.data(Qt.ItemDataRole.UserRole) == identifier:
                    dialog.sessions.setCurrentItem(item)
                    break
            self.wait_for(lambda: dialog.view and dialog.view.selected == identifier and not dialog.busy)
            self.assertIn('仅分析留存材料', dialog.status.text())
            self.assertFalse(requests)
            dialog.composer.setPlainText('请解释当时的串口记录')
            self.assertTrue(dialog.send_button.isEnabled())
            dialog.send_button.click()
            self.wait_for(lambda: '结合当时日志核对' in dialog.transcript.toPlainText() and not dialog.view.running)
            self.assertIn('已留存链路中断', str(requests[0]))
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / 'archived-device-chat.png')))

    def test_qt_ai_report_dialog_follows_up_on_retained_material(self):
        from dataclasses import asdict
        from functools import partial
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import DiagnosticTarget, ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService

        requests = []
        cancelled = threading.Event()

        class Client(DiagnosticModelClient):
            def complete_stream(self, history, tools, stop, on_text=None):
                requests.append((history, tuple(tools)))
                if len(requests) > 1:
                    on_text('后续请求正在生成')
                    if stop.wait(6):
                        cancelled.set()
                    raise InterruptedError('停止模拟回复')
                reply = '留存报告只表明第 24 轮连通性检查超时，原因仍待核实。'
                return ModelReply(reply, [], history + [dict(role='assistant', content=reply)])

        chat = self.controller.ai_chat
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-analysis'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'analysis-case-fixture')), \
                patch('src.services.qt_ai_chat.AiDiagnosticService', side_effect=partial(AiDiagnosticService, client_factory=Client)):
            self.controller.submit('create', self.root / 'report-analysis', '历史报告分析项目')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            identifier = self.window.selected_project
            workspace = self.controller.adapter._service
            profile = workspace.models.save_profile(ProviderProfile(model='history-fixture', context_tokens=65536), 'synthetic-analysis-key')
            self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: identifier in chat.windows and not chat.windows[identifier].busy)
            store = self.controller.adapter._model_settings.stores[identifier]
            target = DiagnosticTarget(7, 'vlan107', 'COM7', '192.0.2.10', '192.0.2.1')
            store.save_report('analysis-fixture', dict(question='第 24 轮连通性超时', report='留存证据：第 24 轮连通性检查超时。',
                              channel=7, target=asdict(target), run_id='sample-run'))
            dialog = chat.windows[identifier]
            dialog.reports_button.click()
            self.wait_for(lambda: identifier in chat.report_windows and chat.report_windows[identifier].detail is not None)
            chat.report_windows[identifier].handoff_button.click()
            self.wait_for(lambda: dialog.view.history_analysis)
            self.assertIn('仅分析留存材料', dialog.status.text())
            self.assertNotIn('发送问题后按需采集', dialog.transcript.toPlainText())
            self.assertEqual(requests, [])
            dialog.composer.setPlainText('第 24 轮报告能确认什么？')
            self.assertTrue(dialog.send_button.isEnabled())
            dialog.send_button.click()
            self.wait_for(lambda: '原因仍待核实' in dialog.transcript.toPlainText() and not dialog.view.running)
            self.assertIn('留存证据', str(requests[0][0]))
            self.assertEqual(requests[0][1], ())
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / 'ai-report-analysis.png')))
            dialog.composer.setPlainText('补充一个问题')
            dialog.send_button.click()
            self.wait_for(lambda: dialog.stop_button.isEnabled() and '后续请求正在生成' in dialog.transcript.toPlainText())
            dialog.stop_button.click()
            self.wait_for(lambda: cancelled.is_set() and not dialog.view.running)
            self.assertIn('原因仍待核实', dialog.transcript.toPlainText())
            incident = dict(id='live-ra0', scope={'software_platform': 'openWRT'}, scenario='ra0',
                            cycle=2, rows=[dict(kind='check', time=123, output='ra0: No such device',
                                                matched=False)], notes=[], normal=[], method=None)
            store.save_report('live-ra0', dict(question='ra0 首次失败', incident=incident, channel=7,
                                              target=asdict(target), run_id='sample-run'))
            panel = chat.report_windows[identifier]
            panel._submit('ai_report_open', 'live-ra0')
            self.wait_for(lambda: panel.detail and panel.detail.identifier == 'live-ra0' and not panel.busy)
            self.assertTrue(panel.method_action.isEnabled())
            self.assertIn('No such device', panel.evidence.toPlainText())
            panel.method_action.trigger()
            self.wait_for(lambda: '没有已保存' in dialog.transcript.toPlainText())
            event_session = dialog.view.selected
            panel.handoff_button.click()
            self.wait_for(lambda: not panel.busy)
            self.assertEqual(dialog.view.selected, event_session)
            self.assertEqual(len(requests), 2)

    def test_qt_ai_case_confirmation_keeps_source_and_shared_revision(self):
        from PySide6.QtWidgets import QMessageBox
        from src.services.ai_case_store import open_shared_cases

        chat = self.controller.ai_chat
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-cases'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'shared-cases')):
            self.controller.submit('create', self.root / 'case-a', '案例项目 A')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            first = self.window.selected_project
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: first in chat.windows and not chat.windows[first].busy)
            store = self.controller.adapter._model_settings.stores[first]
            store.save_report('fixture-source', {'report': '合成模型推测，未经人工核实'})
            chat.windows[first].reports_button.click()
            self.wait_for(lambda: first in chat.report_windows and chat.report_windows[first].detail is not None)

            self.controller.submit('create', self.root / 'case-b', '案例项目 B')
            self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != first)
            second = self.window.selected_project
            self.window.ai_chat_action.trigger()
            chat.select_workspace_project(second)
            self.wait_for(lambda: second in chat.windows and not chat.windows[second].busy)
            chat.windows[second].cases_button.click()
            self.wait_for(lambda: second in chat.case_windows and not chat.case_windows[second].busy)
            other = chat.case_windows[second]
            self.assertEqual(other.cases.count(), 0)

            chat.report_windows[first].case_action.trigger()
            self.wait_for(lambda: first in chat.case_windows and chat.case_windows[first].report_id == 'fixture-source')
            dialog = chat.case_windows[first]
            self.assertEqual(dialog.project_id, first)
            self.assertEqual(dialog._values(), ('',) * 5)
            self.assertLessEqual(dialog.height(), dialog.screen().availableGeometry().height())
            case = ('通道 3 连通性样例', '验证机使用了错误的出站网卡', '换回已保存的通道网卡',
                    '合成复测通过', '样例设备 V1')
            for field, value in zip(dialog.fields, case):
                field.setText(value)
            with patch.object(QMessageBox, 'question', return_value=no) as confirm:
                dialog.save_button.click()
                self.assertEqual(confirm.call_args.args[-1], no)
                self.assertIn('各项目', confirm.call_args.args[2])
            self.assertEqual(store.cases(), [])
            self.assertEqual(dialog._values(), case)
            with patch.object(QMessageBox, 'question', return_value=yes):
                dialog.save_button.click()
                self.wait_for(lambda: dialog.row is not None and not dialog.busy)
            self.assertEqual(dialog.row.report_id, 'fixture-source')
            other.refresh_button.click()
            self.wait_for(lambda: other.cases.count() == 1 and not other.busy)
            other.cases.setCurrentRow(0)
            self.assertEqual(other.row, dialog.row)
            prior = dialog.row.version
            other.fields[-1].setText('B 未保存修改')
            dialog.fields[-1].setText('样例设备 V2')
            with patch.object(QMessageBox, 'question', return_value=yes):
                dialog.save_button.click()
                self.wait_for(lambda: dialog.row.version > prior and not dialog.busy)
                other.save_button.click()
                self.wait_for(lambda: '已被其它项目修改' in other.feedback.text())
            self.assertEqual(other.fields[-1].text(), 'B 未保存修改')

            dialog.toggle_button.click()
            self.wait_for(lambda: not dialog.busy and not dialog.row.active)
            self.assertEqual(store.cases(), [])
            with patch.object(QMessageBox, 'question', return_value=no) as confirm:
                self.controller.close_project()
                self.assertEqual(confirm.call_args.args[1], '放弃未保存的修改')
            self.assertIn(second, chat.case_windows)
            self.assertEqual(other.fields[-1].text(), 'B 未保存修改')
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / 'ai-confirmed-cases.png')))
            with patch.object(QMessageBox, 'question', return_value=no) as confirm:
                dialog.delete_button.click()
                self.assertEqual(confirm.call_args.args[-1], no)
            self.assertEqual(len(store.cases(include_inactive=True)), 1)
            with patch.object(QMessageBox, 'question', return_value=yes):
                dialog.delete_button.click()
                self.wait_for(lambda: dialog.cases.count() == 0 and dialog.row is None)
            self.assertTrue(store.report('fixture-source'))
            self.controller.submit('close', first)
            self.wait_for(lambda: first not in chat.case_windows and second in chat.case_windows and len(self.window.projects) == 1)

    def test_qt_empty_workspace_reopens_waiting_input_receipt(self):
        from src.models.ai_conversation import timestamp

        self.assertFalse(self.window.projects)
        adapter = self.controller.adapter
        store = adapter._models().store(None)
        session = 'saved-power-setup'
        store.create_chat(dict(id=session, created=timestamp(), title='挂测准备', workspace_conversation=True,
                               project='closed-project', engine='native', setup_id='saved-setup'))
        store.set_setting('workspace_chat_selected', session)
        store.set_setting('workspace_chat_setup_owner', session)
        prompt = '请补充 DUT01 的电源接线和样机串口。'
        receipt = dict(role='assistant', kind='workspace_local', text=prompt, created=timestamp(),
                       workspace_request_id='power-request', operation_state='waiting_input')
        store.append_chat(session, receipt)

        with patch.object(adapter, 'record_ai_receipt_error', wraps=adapter.record_ai_receipt_error) as errors:
            self.window.ai_chat_action.trigger()
            chat = self.controller.ai_chat
            self.wait_for(lambda: chat.host and chat.host.isVisible())
            panel = chat.windows['']
            self.assertEqual(panel.view.selected, session)
            for _ in range(2):
                generation = panel.view.snapshot_generation
                self.wait_for(lambda: panel.view.snapshot_generation > generation)
                self.assertIn('等待补充信息', panel.request_info.text())
                self.assertIn(prompt, panel.transcript.toPlainText())

            store.append_chat(session, dict(receipt, operation_state='unrecognized_state'))
            self.wait_for(lambda: '状态待核实' in panel.request_info.text())
            self.assertIn(prompt, panel.request_info.text())
            errors.assert_not_called()

    def test_qt_wiring_retry_chat_recovers_original_message(self):
        from qt_execution_fakes import workspace_action_reply
        from src.models.ai_diagnostics import ProviderProfile

        self.controller.submit('create_typed', self.root / 'wiring', '接线专项',
            dict(model='fixture', test_type='power_cycle', optional_steps=[], type_config={'target_cycles': 10}))
        self.wait_for(lambda: len(self.window.projects) == 1)
        store = self.controller.adapter._models().store(None)
        profile = store.save_profile(ProviderProfile(model='fixture-native'), 'fixture-key')
        store.set_setting('selected_profile', profile.id)
        chat = self.controller.ai_chat
        chat.open_setup(self.window.projects[0].project_id)
        self.wait_for(lambda: '' in chat.windows and chat.windows[''].view and chat.windows[''].view.setup_view
                      and not chat.windows[''].busy)
        panel = chat.windows['']
        bad = workspace_action_reply('setup_fields', fields={'unexpected': 1})
        fixed = workspace_action_reply('setup_fields', fields={'rows': [dict(number=3, power_com='COM104')]})
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=[bad, bad, fixed]) as model:
            panel.composer.setPlainText('DUT03 的电源是 COM104')
            panel.send_button.click()
            self.wait_for(lambda: panel.view.setup_view.get('wiring_retry') and not panel.busy)
            self.assertIn('本条接线未录入', panel.transcript.toPlainText())
            panel.composer.setPlainText('重新解析上一条接线')
            panel.send_button.click()
            self.wait_for(lambda: 'COM104' in (panel.view.setup_view.get('wiring') or '') and not panel.busy)
            self.assertIn('DUT03\t', panel.transcript.toPlainText())
            self.assertFalse(panel.view.setup_view.get('wiring_retry'))
            self.assertEqual(model.call_count, 3)
        completed = workspace_action_reply('setup_fields', fields={'device_ip': '192.168.1.1',
            'rows': [dict(number=3, vlan_name='VLAN127', serial_port='COM27', power_channel=10)]})
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=completed):
            panel.composer.setPlainText('DUT03：VLAN127网卡，调试串口 COM27，CH10\n管理 IP 是 192.168.1.1')
            panel.send_button.click()
            self.wait_for(lambda: panel.view.setup_view.get('review') and not panel.busy)
            self.assertIn('DUT03\tVLAN127\tCOM27\tCOM104\tCH10\t', panel.transcript.toPlainText())
            self.assertIn('确认本步', panel.view.setup_view['prompt'])
        panel.composer.setPlainText('确认本步')
        panel.send_button.click()
        self.wait_for(lambda: panel.view.setup_view['stage'] == 'configuration' and not panel.busy)
        panel.composer.setPlainText('不推送')
        panel.send_button.click()
        self.wait_for(lambda: panel.view.setup_view['prompt'] == '最终失败时要推送吗？' and not panel.busy)
        for _ in range(2):
            panel._show_transcript()
            transcript = panel.transcript.toPlainText()
            self.assertEqual(transcript.count('最终失败时要推送吗？'), 1)
            self.assertIn('已记下，重试时不推送。', transcript)
            self.assertNotIn('"reviewed"', transcript)
            self.assertNotIn('七个测试配置标签', transcript)

    def _click_model_settings(self, dialog):
        from PySide6.QtWidgets import QPushButton
        control, = (item for item in dialog.header.findChildren(QPushButton) if item.text() == '模型连接…')
        self.assertTrue(control.isVisible() and control.isEnabled())
        control.click()

    def test_qt_independent_device_windows_are_scoped(self):
        from src.services.independent_tools import IDS
        from PySide6.QtWidgets import QMessageBox
        tools = self.controller.independent
        output = os.environ.get('DUTPILOT_TOOL_CAPTURE_DIRECTORY')
        def capture(widget, name):
            if output:
                Path(output).mkdir(parents=True, exist_ok=True)
                self.app.processEvents()
                self.assertTrue(widget.grab().save(str(Path(output) / (name + '.png'))))
        self.assertTrue(self.window.device_tools_action.isEnabled())
        self.assertEqual(self.window.projects, ())
        self.assertEqual([action.text() for action in self.window.device_tool_actions],
                         ['自动上/下电', '样机升级', '写样机参数', 'ONU注册', '串口日志', 'DUT配置'])
        if output:
            menu = self.window.device_tools_menu
            menu.popup(self.window.device_tools_button.mapToGlobal(self.window.device_tools_button.rect().bottomLeft()))
            capture(menu, 'device-tools-menu')
            menu.hide()
        for key, action in zip(IDS, self.window.device_tool_actions):
            action.trigger()
            self.wait_for(lambda: key in tools.editors)
            editor = tools.editors[key]
            action.trigger()
            self.assertIs(editor, tools.editors[key])
            editor.populate()
            self.assertEqual(len(editor.load_button.menu().actions()), 3)
            if IDS[key] == 'upgrade':
                editor.remember.setChecked(True)
                editor.fill(dict(editor.data, import_source='测试项目 · 版本 123', remember=True), imported=True)
                self.assertFalse(editor.remember.isChecked())
                self.assertIn('测试项目 · 版本 123', editor.header.accessibleName())
            if IDS[key] != 'onu':
                values = dict(adapter_alias='vlan101', vlan_name='vlan101', power_com='COM99',
                              power_channel='2', serial_port='COM101', network_card_ip='192.168.1.2',
                              device_manage_ip='192.168.1.1')
                editor.table.setRowCount(0)
                editor.add_row(values)
            capture(editor, key + '-setup')
            editor.apply(False)
            self.wait_for(lambda: tools.window(key) is not None)
            dialog = tools.window(key)
            capture(dialog, key)
            self.assertIn('独立模式', dialog.windowTitle())
            self.assertTrue(dialog.isVisible())
            action.trigger()
            self.assertIs(dialog, tools.window(key))
            self.assertFalse(self.window.selected_project)
            self.assertFalse(self.window.projects)
        self.assertEqual(len({tools.window(k) for k in IDS}), 6)
        _, selected = self._configured_execution()
        capture(self.window, 'project-tools')
        self.window.detail.tool_actions[5].trigger()
        self.wait_for(lambda: selected in self.controller.serial_windows)
        self.assertEqual(len(self.controller.serial_windows), 2)
        self.assertTrue(all(tools.window(k).isVisible() for k in IDS))
        self.window.device_tool_actions[4].trigger()
        self.assertEqual(self.window.selected_project, selected)
        key = 'independent-serial'
        tools.change(key, tools.window(key))
        self.wait_for(lambda: key in tools.editors)
        editor = tools.editors[key]
        editor.populate()
        opened = editor.load_button.menu().actions()[0].menu()
        opened.actions()[0].trigger()
        self.wait_for(lambda: editor.isEnabled() and editor.table.rowCount() == 2)
        self.assertEqual(editor.table.cellWidget(1, 1).currentText(), 'COM7')
        self.assertEqual(self.window.selected_project, selected)
        editor.apply(False)
        self.wait_for(lambda: tools.window(key) is not None)
        self.assertEqual([v['port'] for v in tools.window(key).views.values()], ['COM1', 'COM7'])
        self.window.detail.tool_actions[1].trigger()
        self.wait_for(lambda: selected in self.controller.power_windows)
        dialog = self.controller.power_windows[selected]
        self.window.show_dashboard()
        self.assertFalse(self.window.selected_project)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as review:
            dialog.review_button.click()
            self.wait_for(lambda: review.called)
            self.assertIn('模拟设备验证项目', review.call_args.args[2])
            self.assertIn('COM102', review.call_args.args[2])
        self.assertIn('COM99/CH2', tools.window('independent-power').port.text())
        self.assertFalse(self.window.selected_project)

    def test_qt_empty_workspace_enters_native_power_setup(self):
        from qt_execution_fakes import workspace_action_reply
        from src.models.ai_diagnostics import ModelReply, ProviderProfile

        self.wait_for(lambda: self.controller.ready and self.window.ai_chat_action.isEnabled())
        self.assertFalse(self.window.projects)
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: '' in chat.windows and chat.windows[''].view is not None
                      and not chat.windows[''].busy and chat.host.isVisible())
        dialog = chat.windows['']
        self.assertTrue(dialog.isVisible())
        self.assertIsNone(dialog.view.setup_view)
        self._assert_ai_project_title(chat.host, '工作台')
        self._click_model_settings(dialog)
        self.wait_for(lambda: '' in self.controller.model_settings.windows
                      and not self.controller.model_settings.windows[''].busy)
        settings = self.controller.model_settings.windows['']
        self.assertTrue(settings.zcode.isVisible())
        self.assertIn(settings.cli_menu.menuAction(), settings.account_menu.actions())
        settings.close()
        store = self.controller.adapter._models().store(None)
        model = store.save_profile(ProviderProfile(model='fixture-native'), 'fixture-key')
        store.set_setting('selected_profile', model.id)
        replies = [workspace_action_reply('setup'), workspace_action_reply('setup_fields', fields={
            'create': {'name': '隔离候选', 'directory': str(self.root)}})]
        dialog.new_button.click()
        self.wait_for(lambda: not dialog.busy and bool(dialog.view.selected))
        root = dialog.view.selected
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=replies) as complete:
            dialog.composer.setPlainText('从头准备开关机挂测')
            dialog.send_button.click()
            self.wait_for(lambda: not dialog.busy and dialog.view.setup_view is not None
                          and not dialog.view.setup_view['busy'])
            transcript = dialog.transcript.toPlainText()
            self.assertEqual(transcript.count('请告诉我新项目的名称和保存位置'), 1)
            self.assertLess(transcript.index('从头准备开关机挂测'),
                            transcript.index('请告诉我新项目的名称和保存位置'))
            self.assertEqual(complete.call_count, 1)
            dialog.composer.setPlainText('样机已接线，请新建隔离候选开关机挂测项目')
            dialog.send_button.click()
            self.wait_for(lambda: not dialog.busy and dialog.view.setup_view is not None
                          and not dialog.view.setup_view['busy'] and '隔离候选' in dialog.view.setup_view['draft'])
            self.assertEqual(complete.call_count, 2)
        self.assertEqual(dialog.view.selected, root)
        self.assertIsNone(self.controller.power_setup.dialog)
        self.assertFalse(self.window.projects)
        self.wait_for(lambda: not dialog.busy and dialog.view.setup_view['review'])
        self.assertIn('隔离候选', dialog.transcript.toPlainText())
        self.assertFalse(self.window.projects)
        self._assert_ai_project_title(chat.host, '工作台')
        dialog.new_button.click()
        self.wait_for(lambda: not dialog.busy and dialog.view.selected != root)
        with patch('src.core.ai_client.DiagnosticModelClient.complete',
                   return_value=workspace_action_reply('power_preview')):
            dialog.composer.setPlainText('线路接好了，帮我挂测好吗？')
            dialog.send_button.click()
            self.wait_for(lambda: dialog.view.resume_setup_session == root and not dialog.busy)
        dialog.composer.setPlainText('继续原会话')
        dialog.send_button.click()
        self.wait_for(lambda: not dialog.busy and dialog.view.selected == root and dialog.view.setup_view)
        self.assertIn('隔离候选', dialog.view.setup_view['review']['summary'])
        self.assertFalse(self.window.projects)
        dialog.composer.setPlainText('这个项目不建了')
        dialog.send_button.click()
        self.wait_for(lambda: not dialog.busy and dialog.view.setup_view is None)
        self.assertIn('已放弃新建项目「隔离候选」。', dialog.transcript.toPlainText())
        self.assertNotIn('请核对本步预览', dialog.transcript.toPlainText())
        self.assertFalse(self.window.projects)
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=workspace_action_reply(
                'setup', fields={'create': {'name': '隔离候选', 'directory': str(self.root)}})):
            dialog.composer.setPlainText('重新准备挂测，在原目录新建隔离候选')
            dialog.send_button.click()
            self.wait_for(lambda: not dialog.busy and dialog.view.setup_view and dialog.view.setup_view['review'])
        dialog.composer.setPlainText('确认本步')
        dialog.send_button.click()
        self.wait_for(lambda: not dialog.busy and dialog.view.setup_view['stage'] == 'environment')
        self.assertEqual([p.name for p in self.window.projects], ['隔离候选'])

    def _install_caption_icon_fixture(self):
        from PySide6.QtGui import QIcon
        original = self.app.windowIcon()
        icon = QIcon(str(Path(__file__).resolve().parents[1] / 'assets/icons/DUTPilot-01.ico'))
        self.assertFalse(icon.isNull())
        self.addCleanup(self.app.setWindowIcon, original)
        self.app.setWindowIcon(icon)

    def _assert_ai_project_title(self, host, name):
        from ctypes import WinDLL, create_unicode_buffer, wintypes
        from html import escape
        expected = 'DUTPilot AI 助手' + (' · ' + name if name != '工作台' else '')
        self.assertEqual(host.windowTitle(), expected)
        self.assertEqual(host.caption_title.text(), expected)
        self.assertLess(host.caption_title.geometry().right(), host.pin_button.geometry().left())
        panel = host.stack.currentWidget()
        if panel is not None:
            self.assertEqual(panel.header.name.text(), 'DUTPilot AI 助手')
            self.assertEqual(panel.header.scope.text(), '·  ' + name if name != '工作台' else '')
            self.assertEqual(panel.header.accessibleName(), expected)
            self.assertEqual(panel.header.scope.toolTip(), '<qt>' + escape(expected) + '</qt>')
            from PySide6.QtWidgets import QPushButton
            self.assertNotIn('目标项目', [button.text() for button in panel.findChildren(QPushButton)])
            if panel.reports_button.isVisible():
                self.assertLess(panel.header.scope.geometry().right(), panel.reports_button.geometry().left())
        user32 = WinDLL('user32')
        user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
        user32.GetWindowTextLengthW.restype = wintypes.INT
        user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, wintypes.INT)
        user32.GetWindowTextW.restype = wintypes.INT
        hwnd = int(host.winId())
        buffer = create_unicode_buffer(user32.GetWindowTextLengthW(hwnd) + 1)
        user32.GetWindowTextW(hwnd, buffer, len(buffer))
        self.assertEqual(buffer.value, expected)

    def _assert_caption_frame(self, window):
        from ctypes import WinDLL, byref, sizeof, c_void_p, wintypes
        from PySide6.QtCore import QSize
        label = window.caption_icon
        self.assertTrue(label.isVisible())
        pixmap = label.pixmap()
        self.assertFalse(pixmap.isNull())
        expected = self.app.windowIcon().pixmap(QSize(16, 16), window.devicePixelRatioF())
        self.assertEqual(pixmap.toImage(), expected.toImage())
        self.assertEqual((label.width(), label.height()), (16, 16))
        self.assertLess(label.geometry().right(), window.pin_button.geometry().left())
        self.assertEqual(window._caption_frame_result, (0, 0))
        self.assertEqual(window._caption_transition_result, 0)
        dwmapi = WinDLL('dwmapi')
        dwmapi.DwmGetWindowAttribute.argtypes = (wintypes.HWND, wintypes.DWORD, c_void_p, wintypes.DWORD)
        dwmapi.DwmGetWindowAttribute.restype = wintypes.LONG
        enabled = wintypes.BOOL()
        result = dwmapi.DwmGetWindowAttribute(int(window.winId()), 1, byref(enabled), sizeof(enabled))
        self.assertEqual(result, 0)  # DWMWA_NCRENDERING_ENABLED
        self.assertTrue(enabled.value)

    def _assert_pinnable_caption(self, window, user32):
        from ctypes import byref, wintypes
        user32.ClientToScreen.argtypes = (wintypes.HWND, wintypes.LPPOINT)
        user32.ClientToScreen.restype = wintypes.BOOL
        hwnd = int(window.winId())
        scale = window.devicePixelRatioF()

        def hit_test(x, y):
            point = wintypes.POINT(round(x * scale), round(y * scale))
            self.assertTrue(user32.ClientToScreen(hwnd, byref(point)))
            lparam = (point.x & 0xffff) | ((point.y & 0xffff) << 16)
            return user32.SendMessageW(hwnd, 0x0084, 0, lparam)

        style = user32.GetWindowLongW(hwnd, -16)
        self.assertEqual(style & 0xC00000, 0xC00000)  # WS_CAPTION for native transitions
        self.assertTrue(style & 0x40000)  # resize frame
        self.assertFalse(user32.GetWindowLongW(hwnd, -20) & 0x80000)  # no layered opacity animation
        self.assertEqual(window.pin_button.geometry().right() + 1, window.caption_minimize.x())
        self.assertEqual(window.caption_minimize.geometry().right() + 1, window.caption_maximize.x())
        self.assertEqual(window.caption_maximize.geometry().right() + 1, window.caption_close.x())
        self.assertFalse(window.caption_maximize.isEnabled())
        self.assertEqual((window.pin_button.iconSize().width(), window.pin_button.iconSize().height()), (16, 16))
        self.assertEqual(window._caption.geometry().top(), 0)
        self.assertEqual(hit_test(25, 15), 2)  # HTCAPTION: drag and native system menu
        self.assertEqual(hit_test(window.pin_button.geometry().center().x(), 15), 1)
        self.assertEqual(hit_test(1, window.height() // 2), 10)  # HTLEFT: resize
        self._assert_caption_frame(window)

    def _assert_pin_switch_no_flash(self, window, user32):
        from PySide6.QtCore import QEvent, QObject
        from src.ui.qt.showcase_components import _caption_user32

        class WindowEvents(QObject):
            def __init__(self):
                super().__init__()
                self.changes = []

            def eventFilter(self, watched, event):
                if event.type() in (QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.WinIdChange,
                                    QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.WindowStateChange):
                    self.changes.append(event.type())
                return False

        hwnd = int(window.winId())
        geometry, state, focus = window.geometry(), window.windowState(), window.focusWidget()
        events = WindowEvents()
        messages = []
        record = messages.append
        window.installEventFilter(events)
        window.window_state_changed.connect(record)

        def is_pinned():
            return bool(user32.GetWindowLongW(hwnd, -20) & 0x8)

        def check_state(pinned):
            self.assertEqual(is_pinned(), pinned)
            self.assertEqual(window.pin_action.isChecked(), pinned)
            self.assertEqual(window.pin_button.isChecked(), pinned)
            self.assertEqual(window.pin_button.toolTip(), '取消窗口置顶' if pinned else '窗口置顶')
            self.assertEqual(int(window.winId()), hwnd)
            self.assertEqual(window.geometry(), geometry)
            self.assertEqual(window.windowState(), state)
            self.assertIs(window.focusWidget(), focus)
            self.assertTrue(window.isVisible())
            self._assert_caption_frame(window)

        try:
            self.assertFalse(is_pinned())
            with patch.object(window, '_apply_system_frame', wraps=window._apply_system_frame) as refresh:
                for pinned in (True, False, True, False):
                    count = len(messages)
                    window.pin_button.click()
                    self.wait_for(lambda: len(messages) > count)
                    self.assertEqual(messages[-1], '已置顶' if pinned else '已取消置顶',
                                     f'pin={pinned}, HWND={hwnd}, existing={window.internalWinId()}, actual={is_pinned()}')
                    check_state(pinned)
                self.assertEqual(messages, ['已置顶', '已取消置顶'] * 2)
                messages.clear()
                # Multiple queued requests must finish in the order clicked.
                for _ in range(4):
                    window.pin_button.click()
                self.wait_for(lambda: len(messages) == 4)
                self.assertEqual(messages, ['已置顶', '已取消置顶'] * 2)
                check_state(False)
                messages.clear()
                with patch.object(_caption_user32(), 'SetWindowPos', return_value=0):
                    window.pin_button.click()
                    self.wait_for(lambda: messages == ['窗口置顶失败'])
                    check_state(False)
                window.pin_button.click()
                self.wait_for(is_pinned)
                check_state(True)
                messages.clear()
                with patch.object(_caption_user32(), 'SetWindowPos', return_value=0):
                    window.pin_button.click()
                    self.wait_for(lambda: messages == ['取消窗口置顶失败'])
                    check_state(True)
                window.pin_button.click()
                self.wait_for(lambda: not is_pinned())
                check_state(False)
                refresh.assert_not_called()
            self.assertEqual(events.changes, [])
        finally:
            window.removeEventFilter(events)
            window.window_state_changed.disconnect(record)

    def test_qt_session_switch_keeps_new_button_visually_stable(self):
        from PySide6.QtGui import QColor
        from src.models.ai_diagnostics import ProviderProfile
        from src.ui.qt.ai_chat_dialog import WORKSPACE_SCOPE_ROLE
        from src.ui.qt.theme import V13_PALETTE

        models = self.controller.adapter._service.models
        profile = models.save_profile(ProviderProfile(model='switch-fixture'), 'fixture-key')
        self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
        self.window.show_all_projects()
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: '' in chat.windows and not chat.windows[''].busy and chat.host.isVisible())
        panel = chat.windows['']
        button = panel.new_button
        for _ in range(2):
            button.click()
            self.wait_for(lambda: not panel.busy and bool(panel.view.selected))
        first, second = (row.identifier for row in panel.view.sessions)
        self.assertEqual(panel.view.selected, first)
        panel.composer.setPlainText('保留草稿')

        def color(control=button):
            image = control.grab().toImage()
            return image.pixelColor(image.width() // 8, image.height() // 2).name()

        def select(identifier):
            item = next(panel.sessions.item(i) for i in range(panel.sessions.count())
                        if panel.sessions.item(i).data(WORKSPACE_SCOPE_ROLE) == ('', identifier))
            QTest.mouseClick(panel.sessions.viewport(), Qt.MouseButton.LeftButton,
                             pos=panel.sessions.visualItemRect(item).center())

        brand = QColor(V13_PALETTE.brand).name()
        self.assertEqual(color(), brand)
        manage_color = color(panel.manage_button)
        geometry = button.geometry()
        service = self.controller.adapter._workspace_chat
        execute = service.execute
        release = threading.Event()
        self.addCleanup(release.set)
        entered = threading.Event()
        fail = False

        def delayed(operation, args):
            if operation == 'workspace_chat_select':
                entered.set()
                if not release.wait(6):
                    raise TimeoutError('隔离测试未释放会话切换')
                if fail:
                    raise ValueError('模拟会话加载失败')
            return execute(operation, args)

        with patch.object(service, 'execute', side_effect=delayed), \
                patch.object(chat.host, 'showNormal', wraps=chat.host.showNormal) as reveal:
            for target in (second, first, second):
                release.clear()
                select(target)
                self.assertTrue(panel.busy)
                self.assertFalse(button.isEnabled())
                self.assertEqual(color(), brand)
                self.assertFalse(panel.manage_button.isEnabled())
                self.assertEqual(color(panel.manage_button), manage_color)
                self.assertEqual(button.geometry(), geometry)
                button.click()
                release.set()
                self.wait_for(lambda: not panel.busy and panel.view.selected == target)
                self.assertTrue(button.isEnabled())
                self.assertEqual(color(), brand)
                self.assertEqual(len(panel.view.sessions), 2)
                if target == first:
                    self.assertEqual(panel.composer.toPlainText(), '保留草稿')
            release.clear()
            entered.clear()
            fail = True
            select(first)
            self.assertEqual(color(), brand)
            self.wait_for(entered.is_set)
            QTest.qWait(300)
            self.assertTrue(panel.busy)
            self.assertFalse(button.isEnabled())
            self.assertEqual(color(), QColor('#F3F4F6').name())
            self.assertEqual(color(panel.manage_button), QColor(V13_PALETTE.background).name())
            release.set()
            self.wait_for(lambda: not panel.busy)
            self.assertIn('模拟会话加载失败', panel.feedback.text())
            self.assertTrue(button.isEnabled())
            self.assertEqual(color(), brand)
            reveal.assert_not_called()

        # Other busy operations retain immediate disabled styling.
        panel.set_busy(True)
        self.assertFalse(button.isEnabled())
        self.assertEqual(color(), QColor('#F3F4F6').name())
        panel.set_busy(False)
        self.assertEqual(color(), brand)
        button.click()
        self.wait_for(lambda: not panel.busy and len(panel.view.sessions) == 3)

    def test_qt_model_output_limit_reaches_project_transcript_and_request_details(self):
        from unittest.mock import Mock
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile

        self.controller.submit('create', self.root / 'animation', '动画项目')
        self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
        adapter = self.controller.adapter
        profile = adapter._service.models.save_profile(ProviderProfile(model='deepseek-fixture', max_output=8192), 'fixture-key')
        adapter._models().store(None).set_setting('selected_profile', profile.id)
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        project = self.window.selected_project
        self.wait_for(lambda: project in chat.windows and chat.windows[project].view and not chat.windows[project].busy)
        panel = chat.windows[project]
        if not panel.view.selected:
            panel.new_button.click()
            self.wait_for(lambda: panel.view.selected and not panel.busy)
        response = Mock(status_code=200)
        response.iter_content.return_value = iter([
            b'data: {"choices":[{"delta":{"reasoning_content":"private-thought"}}]}\n\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'])
        with patch.object(DiagnosticModelClient, '_request', self._offline_model_request), \
                patch('requests.Session.request', return_value=response) as transport:
            panel.composer.setPlainText('请做一个动画给我打开，private-prompt')
            self.wait_for(panel.send_button.isEnabled)
            panel.send_button.click()
            self.wait_for(lambda: transport.called)
            self.wait_for(lambda: panel.view.activity and panel.view.activity.state == 'failed' and not panel.busy)
            transport.assert_called_once()
        detail = panel.view.activity
        self.assertIn('达到输出上限', detail.headline)
        self.assertIn(detail.headline, panel.request_info.text())
        self.assertIn(detail.headline, panel.transcript.toPlainText())
        self.assertIn('可要求精简回复，或调整最大输出 Token。', panel.transcript.toPlainText())
        self.assertIn(detail.detail, panel.request_info.text())
        self.assertIn(detail.request_id, panel.request_info.text())
        logs = (self.root / 'workspace/workspace.log').read_text(encoding='utf-8')
        lines = [line for line in logs.splitlines() if detail.request_id in line]
        summary, = [line for line in lines if '正文字符' in line]
        for token in (profile.model, profile.protocol, '耗时', '8192 Token', 'HTTP 200', '正文字符 0', '结束原因 length'):
            self.assertIn(token, summary)
        self.assertTrue(any(detail.headline in line for line in lines), lines)
        for private in ('private-prompt', 'private-thought', 'fixture-key'):
            self.assertNotIn(private, '\n'.join(lines))
        with patch.object(DiagnosticModelClient, 'complete', return_value=ModelReply('精简版已完成', [], [])):
            panel.composer.setPlainText('改成精简版')
            panel.send_button.click()
            self.wait_for(lambda: '精简版已完成' in panel.transcript.toPlainText())
            self.assertNotIn(detail.request_id, panel.request_info.text())

    def test_qt_stop_workspace_reply_releases_project_before_late_model_returns(self):
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from qt_execution_fakes import workspace_action_reply

        self.controller.submit('create', self.root / 'stop-project', '全业务老化_NP7287XGS')
        self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
        project = self.window.selected_project
        adapter = self.controller.adapter
        model = adapter._service.models.save_profile(ProviderProfile(model='stop-fixture'), 'fixture-key')
        adapter._models().store(None).set_setting('selected_profile', model.id)
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: project in chat.windows and chat.windows[project].view and not chat.windows[project].busy)
        dialog = chat.windows[project]
        if not dialog.view.selected:
            dialog.new_button.click()
            self.wait_for(lambda: dialog.view.selected and not dialog.busy)
        questions = ['查一下《全业务老化_NP7287XGS》的DUT01的软件版本', '你好']
        gates = [threading.Event(), threading.Event()]
        calls = []
        handoff = threading.Event()
        self.addCleanup(handoff.set)

        def delayed(history, tools, stop, on_text=None):
            question = history[-1]['content']
            calls.append(question)
            self.assertFalse(any(m['role'] == 'user' and m['content'] in questions for m in history[:-1]))
            if question in questions:
                i = questions.index(question)
                if i:
                    on_text('保留这段文字')
                if not gates[i].wait(30):
                    raise AssertionError('模型收尾应由测试释放')
                on_text('过期的追加文字')
                return workspace_action_reply('project_request')
            if question == '再次查询版本':
                if not handoff.wait(15):
                    raise AssertionError('等待转交信号')
                return workspace_action_reply('project_request')
            return ModelReply('下一轮已完成', [], [])

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=delayed), \
                patch.object(adapter._project_chat(adapter._context(project)), '_send',
                             side_effect=AssertionError('已停止的版本查询被转交')) as project_send:
            try:
                for i, question in enumerate(questions):
                    dialog.composer.setPlainText(question)
                    self.wait_for(dialog.send_button.isEnabled)
                    dialog.send_button.click()
                    self.wait_for(lambda: dialog.view.workspace_turn and dialog.stop_button.isEnabled()
                                  and question in calls and (not i or dialog.view.draft == '保留这段文字'))
                    root, request = dialog.view.workspace_turn
                    if i:
                        # A delayed click for the first request cannot cancel its successor.
                        self.controller.submit('workspace_chat_stop', root, first, 0)
                    else:
                        first = request
                    dialog.stop_button.click()
                    self.assertFalse(dialog.stop_button.isEnabled())
                    self.assertFalse(dialog.transcript.wait_label.isVisible())
                    dialog.stop_button.click()
                    self.wait_for(lambda: not dialog.view.running and dialog.view.activity
                                  and dialog.view.activity.state == 'cancelled' and not dialog.busy)
                    self.assertEqual(dialog.view.activity.request_id, request)
                    self.assertIn('本轮已停止', dialog.transcript.toPlainText())
                    self.assertIs(chat.host.stack.currentWidget(), dialog)
                    self.assertFalse(gates[i].is_set())
                self.assertIn('保留这段文字', dialog.transcript.toPlainText())
                dialog.composer.setPlainText('再发一条')
                self.wait_for(dialog.send_button.isEnabled)
                dialog.send_button.click()
                self.wait_for(lambda: '下一轮已完成' in dialog.transcript.toPlainText())
            finally:
                for gate in gates:
                    gate.set()
            self.wait_for(lambda: not adapter._workspace_chat.detached)
            self.assertNotIn('过期的追加文字', dialog.transcript.toPlainText())

            # Let the worker finish routing, keeping the GUI reply in its queue.
            # A click at this boundary must still prevent the project admission.
            dialog.composer.setPlainText('再次查询版本')
            dialog.send_button.click()
            self.wait_for(lambda: dialog.stop_button.isEnabled() and dialog.view.workspace_turn)
            _, last = dialog.view.workspace_turn
            service = adapter._workspace_chat
            worker = service.pending[root].thread
            handoff.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertTrue(chat.submit(chat.windows[''], 'ai_chat_poll', ()))
            deadline = time.monotonic() + 3
            while service._request_record(root, last).get('operation_state') != 'forwarding':
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            dialog.stop_button.click()
            self.wait_for(lambda: dialog.view.activity and dialog.view.activity.request_id == last
                          and dialog.view.activity.state == 'cancelled')
            self.assertEqual(calls, [*questions, '再发一条', '再次查询版本'])
            self.assertEqual(sum(m['kind'] == 'stopped_reply' for m in service.store.chat_items(root)), 3)
            log = (self.root / 'workspace' / 'workspace.log').read_text(encoding='utf-8')
            self.assertNotIn('workspace_chat_stop失败', log)
            for number in (first, request, last):
                self.assertEqual(log.count(f'请求 {number} · 本轮已停止'), 1)
            project_send.assert_not_called()

    def test_qt_unified_workspace_chat_keeps_session_across_entries(self):
        from ctypes import WinDLL, wintypes
        from src.models.ai_diagnostics import ModelReply, ProviderProfile

        self._install_caption_icon_fixture()

        user32 = WinDLL('user32')
        user32.IsWindow.argtypes = (wintypes.HWND,)
        user32.IsWindow.restype = wintypes.BOOL
        user32.GetWindowLongW.argtypes = (wintypes.HWND, wintypes.INT)
        user32.GetWindowLongW.restype = wintypes.LONG
        user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
        user32.GetWindow.restype = wintypes.HWND
        user32.IsIconic.argtypes = (wintypes.HWND,)
        user32.IsIconic.restype = wintypes.BOOL
        user32.SendMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.SendMessageW.restype = wintypes.LPARAM

        self.controller.submit('create', self.root / 'shared-one', '全局项目甲')
        self.wait_for(lambda: len(self.window.projects) == 1)
        first = self.window.projects[0].project_id
        self.controller.submit('create', self.root / 'shared-two', '全局项目乙')
        self.wait_for(lambda: len(self.window.projects) == 2)
        second = next(p.project_id for p in self.window.projects if p.project_id != first)
        models = self.controller.adapter._service.models
        model = models.save_profile(ProviderProfile(model='unified-fixture'), 'fixture-key')
        self.controller.adapter._models().store(None).set_setting('selected_profile', model.id)
        self.window.show_all_projects()
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: '' in chat.windows and not chat.windows[''].busy and chat.host.isVisible())
        global_panel = chat.windows['']
        host = chat.host
        first_hwnd = int(host.winId())
        self._assert_ai_project_title(host, '工作台')
        self.assertTrue(user32.GetWindowLongW(int(host.winId()), -16) & 0x20000)
        self.assertFalse(user32.GetWindow(int(host.winId()), 4))
        self.assertFalse(user32.GetWindowLongW(int(host.winId()), -20) & 0x88)
        geometry = host.geometry()
        self.assertTrue(host.pin_button.isVisible())
        self.assertFalse(host.pin_button.isChecked())
        self._assert_pinnable_caption(host, user32)
        self._assert_pin_switch_no_flash(host, user32)
        host.pin_button.click()
        self.wait_for(lambda: user32.GetWindowLongW(int(host.winId()), -20) & 0x8)
        self.assertEqual(host.geometry(), geometry)
        self.assertTrue(host.pin_button.isChecked())
        self._assert_caption_frame(host)
        self._capture_serial(host._caption, 'ai-assistant-caption.png')
        # Only an explicit assistant entry changes scope; the main project's
        # selection alone must not make a new workbench chat project-bound.
        self.window.select_project(first)
        self._assert_ai_project_title(host, '工作台')
        global_panel.new_button.click()
        self.wait_for(lambda: not global_panel.busy and bool(global_panel.view.selected))
        workbench_root = global_panel.view.selected
        self.assertFalse(global_panel.view.workspace_project_id)
        self.assertIs(host.stack.currentWidget(), global_panel)
        self.assertIn('未指定目标', global_panel.scope_info.text())
        release_reply = threading.Event()
        def delayed_reply(*_args, **_kwargs):
            if not release_reply.wait(8):
                raise TimeoutError('等待测试释放首条答复')
            return ModelReply('工作台模拟正文', [], [], {'prompt_tokens': 123, 'completion_tokens': 45})

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=delayed_reply):
            global_panel.composer.setPlainText('你好')
            global_panel.send_button.click()
            try:
                self.assertEqual(global_panel.transcript.wait_label.text(), '正在思考')
                self.assertEqual(global_panel.transcript.toPlainText().count('你好'), 1)
                self.wait_for(lambda: global_panel.view.running and not global_panel.busy)
                self.assertEqual(global_panel.transcript.wait_label.text(), '正在思考')
                self.assertEqual(global_panel.transcript.toPlainText().count('你好'), 1)
                capture = os.environ.get('DUTPILOT_QT_CHAT_WAIT_CAPTURE')
                if capture:
                    self.assertTrue(global_panel.transcript.grab().save(capture))
                chat.submit(global_panel, 'ai_chat_send', (workbench_root, '切换项目 全局项目乙'))
                self.wait_for(lambda: second in chat.windows and not global_panel.busy)
                chat.submit(chat.windows[second], 'ai_chat_send', (chat.windows[second].view.selected, '切换到项目 全局项目甲'))
                self.wait_for(lambda: first in chat.windows and host.stack.currentWidget() is chat.windows[first]
                              and not global_panel.busy)
                empty = chat.windows[first]
                self.assertEqual(empty.sessions.count(), 1)
                self.assertEqual(empty.workspace_selection, ('', workbench_root))
                self.assertIn('你好', empty.transcript.toPlainText())
                self.assertTrue(empty.new_button.isEnabled())
            finally:
                release_reply.set()
            service = self.controller.adapter._workspace_chat
            self.wait_for(lambda: workbench_root not in service.pending and not service.detached)
            self.assertIs(host.stack.currentWidget(), empty)
            empty.composer.setPlainText('清除默认项目')
            empty.send_button.click()
            self.wait_for(lambda: global_panel.view.activity is not None and
                          global_panel.view.activity.state == 'completed' and not global_panel.busy
                          and host.stack.currentWidget() is global_panel)
        self.assertIn('已完成', global_panel.request_info.text())
        self.assertTrue(global_panel.transcript.wait_label.isHidden())
        self.assertEqual(global_panel.transcript.toPlainText().count('你好'), 1)
        self.assertIn('168', global_panel.usage_value.text())
        self.assertIn('上限未知', global_panel.usage_value.text())
        self.assertEqual(global_panel.evidence_info.text(), '暂无关联批次或报告')
        request_id = global_panel.view.activity.request_id
        rejected = '此次发送被拒绝'
        with patch.object(self.controller.adapter._workspace_chat, '_send', side_effect=ValueError('模拟发送失败')):
            global_panel.composer.setPlainText(rejected)
            global_panel.send_button.click()
            self.assertEqual(global_panel.transcript.wait_label.text(), '正在思考')
            self.wait_for(lambda: not global_panel.busy and '模拟发送失败' in global_panel.feedback.text())
        self.assertTrue(global_panel.transcript.wait_label.isHidden())
        self.assertNotIn(rejected, global_panel.transcript.toPlainText())
        self.assertEqual(global_panel.composer.toPlainText(), rejected)
        global_panel.composer.setPlainText('工作台草稿')
        global_panel.new_button.click()
        self.wait_for(lambda: not global_panel.busy and bool(global_panel.view.selected))
        root = global_panel.view.selected
        self.assertNotEqual(root, workbench_root)
        from qt_execution_fakes import workspace_action_reply
        switch_model = patch('src.core.ai_client.DiagnosticModelClient.complete',
                             return_value=workspace_action_reply('switch_project'))
        switch_model.start()
        self.addCleanup(switch_model.stop)
        global_panel.composer.setPlainText('切换项目 ' + first)
        global_panel.send_button.click()
        host.caption_minimize.click()
        self.wait_for(lambda: host.isMinimized() and user32.IsIconic(int(host.winId())))
        self.wait_for(lambda: first in chat.windows and host.stack.currentWidget() is chat.windows[first]
                      and chat.windows[first].workspace_selection == ('', root))
        self.assertTrue(host.isMinimized())
        self.assertFalse(self.window.isMinimized())
        self._assert_ai_project_title(host, '全局项目甲')
        user32.SendMessageW(int(host.winId()), 0x112, 0xF120, 0)
        self.wait_for(lambda: not host.isMinimized() and not user32.IsIconic(int(host.winId())))
        self._assert_ai_project_title(host, '全局项目甲')
        self.assertTrue(user32.GetWindowLongW(int(host.winId()), -20) & 0x8)
        self._assert_caption_frame(host)
        a = chat.windows[first]
        self.assertTrue(host.pin_button.isChecked())
        self.assertEqual(host.pin_button.toolTip(), '取消窗口置顶')
        a.model_settings_requested.emit()
        self.wait_for(lambda: '' in self.controller.model_settings.windows)
        model_window = self.controller.model_settings.windows['']
        self.wait_for(lambda: model_window.isVisible() and not model_window.busy)
        model_hwnd = int(model_window.winId())
        self.assertEqual(user32.GetWindow(model_hwnd, 4), int(host.winId()))
        model_window.close()
        self.assertFalse(user32.IsWindow(model_hwnd))
        a.reports_requested.emit()
        self.wait_for(lambda: first in chat.report_windows and not chat.report_windows[first].busy)
        reports = chat.report_windows[first]
        self.assertEqual(user32.GetWindow(int(reports.winId()), 4), int(host.winId()))
        reports.close()
        first_chunk, finish = threading.Event(), threading.Event()
        def stream_reply(*_args, on_text, **_kwargs):
            if not first_chunk.wait(6):
                raise TimeoutError('等待测试首段')
            on_text('项目首段')
            if not finish.wait(6):
                raise TimeoutError('等待测试完整答复')
            return ModelReply('项目完整答复', [], [])

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=stream_reply):
            try:
                a.composer.setPlainText('项目里的一条消息')
                a.send_button.click()
                self.assertEqual(a.transcript.wait_label.text(), '正在思考')
                self.wait_for(lambda: not a.busy and a.view.running)
                for _ in range(4):
                    QTest.qWait(200)
                    self.assertEqual(a.transcript.wait_label.text(), '正在思考')
                    self.assertTrue(a.transcript.toPlainText().endswith('项目里的一条消息'))
                first_chunk.set()
                self.wait_for(lambda: '项目首段' in a.transcript.toPlainText())
                self.assertTrue(a.transcript.wait_label.isHidden())
            finally:
                first_chunk.set()
                finish.set()
            self.wait_for(lambda: not a.view.running and '项目完整答复' in a.transcript.toPlainText())
            self.assertEqual(a.transcript.toPlainText().count('项目里的一条消息'), 1)
        a.composer.setPlainText('切换项目 ' + second)
        a.send_button.click()
        self.assertEqual(a.transcript.wait_label.text(), '正在思考')
        self.wait_for(lambda: second in chat.windows and host.stack.currentWidget() is chat.windows[second]
                      and chat.windows[second].workspace_selection == ('', root))
        b = chat.windows[second]
        self.assertFalse(a.transcript.wait_label.timer.isActive())
        self.assertTrue(b.transcript.wait_label.isHidden())
        self._assert_ai_project_title(host, '全局项目乙')
        self._capture_serial(host._caption, 'ai-assistant-project-caption.png')
        self._capture_serial(b.header, 'ai-assistant-project-header.png')
        self.assertTrue(host.pin_button.isChecked())
        b.composer.setPlainText('保留的输入草稿')
        self.assertEqual(int(host.winId()), first_hwnd)  # pin, minimize and restore kept the window
        self.assertTrue(host.close())
        self.assertFalse(host.isVisible())
        self.assertFalse(user32.IsWindow(first_hwnd))
        self.window.select_project(first)
        self.assertEqual(host.windowTitle(), 'DUTPilot AI 助手 · 全局项目乙')
        self.window.ai_chat_action.trigger()
        self.wait_for(host.isVisible)
        reopened_hwnd = int(host.internalWinId())
        self.assertTrue(user32.IsWindow(reopened_hwnd))
        self.window.ai_chat_action.trigger()
        self.wait_for(lambda: host.isVisible() and host.stack.currentWidget() is b and not global_panel.busy)
        self.assertEqual(int(host.internalWinId()), reopened_hwnd)
        host.caption_close.click()
        self.assertTrue(host.isHidden())
        self.assertFalse(user32.IsWindow(reopened_hwnd))
        self.window.ai_chat_action.trigger()
        self.wait_for(host.isVisible)
        self.assertEqual(host.windowOpacity(), 1.0)
        self._assert_pinnable_caption(host, user32)
        self.assertIs(chat.host, host)
        self.assertIs(host.stack.currentWidget(), b)
        self._assert_ai_project_title(host, '全局项目乙')
        self.assertEqual(b.workspace_selection, ('', root))
        self.assertEqual(a.sessions.count(), 2)
        self.assertEqual(b.sessions.count(), 2)
        host.close()
        self.window.show_all_projects()
        self.window.ai_chat_action.trigger()
        self.wait_for(host.isVisible)
        self.assertEqual(host.windowOpacity(), 1.0)
        self.wait_for(lambda: host.stack.currentWidget() is b and not global_panel.busy)
        self.assertEqual(b.workspace_selection, ('', root))
        chat.select_workspace_session('', workbench_root)
        self.wait_for(lambda: host.stack.currentWidget() is global_panel and not global_panel.busy
                      and global_panel.view.selected == workbench_root)
        self._assert_ai_project_title(host, '工作台')
        self.assertEqual(global_panel.composer.toPlainText(), '工作台草稿')
        self.assertEqual(global_panel.view.activity.request_id, request_id)
        self.assertIn('已完成', global_panel.request_info.text())
        self.assertIn('168', global_panel.usage_value.text())
        self.assertEqual(chat.workspace_links[(second, b.view.selected)], root)
        chat.select_workspace_session('', root)
        self.wait_for(lambda: host.stack.currentWidget() is b and not global_panel.busy)
        self.window.select_project(second)
        host.close()
        self.window.ai_chat_action.trigger()
        self.wait_for(host.isVisible)
        self.assertEqual(host.windowOpacity(), 1.0)
        self.assertIs(host.stack.currentWidget(), b)
        self._assert_ai_project_title(host, '全局项目乙')
        self.assertEqual(b.composer.toPlainText(), '保留的输入草稿')
        self.assertEqual(b.workspace_selection, ('', root))
        self.assertTrue(host.pin_button.isChecked())
        host.pin_button.click()
        self.wait_for(lambda: not user32.GetWindowLongW(int(host.winId()), -20) & 0x8)
        self.assertFalse(host.pin_button.isChecked())
        self.assertEqual(host.pin_button.toolTip(), '窗口置顶')
        self.assertEqual(b.composer.toPlainText(), '保留的输入草稿')
        self.assertEqual(host.geometry(), geometry)
        self._assert_caption_frame(host)
        user32.SendMessageW(int(host.winId()), 0x031E, 0, 0)  # WM_DWMCOMPOSITIONCHANGED
        self._assert_caption_frame(host)
        self.assertEqual(host.geometry(), geometry)
        messages = {'[AI 助手] 已置顶', '[AI 助手] 已取消置顶', '[AI 助手] 已最小化', '[AI 助手] 已恢复窗口'}
        self.wait_for(lambda: messages <= {entry.message for entry in self.window.logs.entries})
        host.caption_minimize.click()
        self.wait_for(host.isMinimized)
        self.window.select_project(first)
        user32.SendMessageW(int(host.winId()), 0x112, 0xF120, 0)
        self.wait_for(lambda: not host.isMinimized())
        self.assertIs(host.stack.currentWidget(), b)
        self.assertEqual(b.composer.toPlainText(), '保留的输入草稿')
        self._assert_caption_frame(host)
        self._assert_ai_project_title(host, '全局项目乙')
        # An earlier workspace route may complete after a later explicit
        # project entry. It updates its own conversation but cannot steal focus.
        self.window.show_all_projects()
        self.window.ai_chat_action.trigger()
        self.wait_for(lambda: not global_panel.busy and host.stack.currentWidget() is b)
        chat.select_workspace_session('', workbench_root)
        self.wait_for(lambda: host.stack.currentWidget() is global_panel and not global_panel.busy
                      and global_panel.view.selected == workbench_root)
        service = self.controller.adapter._workspace_chat
        original_switch = service._switch
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def delayed_switch(*args):
            entered.set()
            if not release.wait(6):
                raise TimeoutError('隔离测试未释放路由')
            return original_switch(*args)

        with patch.object(service, '_switch', side_effect=delayed_switch):
            global_panel.composer.setPlainText('切换项目 ' + first)
            global_panel.send_button.click()
            self.wait_for(entered.is_set)
            self.window.select_project(second)
            self.window.ai_chat_action.trigger()
            self.assertIs(host.stack.currentWidget(), global_panel)
            self.assertTrue(host.close())
            release.set()
            self.wait_for(lambda: not global_panel.busy and any(
                row.identifier == workbench_root and row.workspace_project_id == first
                for row in global_panel.view.sessions))
            self.assertFalse(host.internalWinId())  # the pending route completed in the background
            self.assertIs(host.stack.currentWidget(), global_panel)
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: host.isVisible() and host.stack.currentWidget() is a)
            self._assert_ai_project_title(host, '全局项目甲')
        a.composer.setPlainText('清除默认项目')
        a.send_button.click()
        self.wait_for(lambda: host.stack.currentWidget() is global_panel and not global_panel.busy)
        self._assert_ai_project_title(host, '工作台')
        # A new conversation derives its target from the displayed assistant
        # scope, even if the main window has since selected another project.
        self.window.select_project(second)
        self.window.ai_chat_action.trigger()
        self.wait_for(lambda: not global_panel.busy and host.stack.currentWidget() is global_panel)
        previous = b.view.selected
        self.window.select_project(first)
        global_panel.new_button.click()
        self.wait_for(lambda: host.stack.currentWidget() is b and b.view.selected != previous
                      and not global_panel.busy)
        self.assertEqual(global_panel.view.workspace_project_id, second)
        last_root = b.workspace_selection[1]
        self._assert_ai_project_title(host, '全局项目乙')

        original_scope = service._open_workbench_scope
        scope_entered, scope_release = threading.Event(), threading.Event()
        self.addCleanup(scope_release.set)

        def delayed_scope():
            scope_entered.set()
            if not scope_release.wait(6):
                raise TimeoutError('隔离测试未释放工作台入口')
            return original_scope()

        with patch.object(service, '_open_workbench_scope', side_effect=delayed_scope):
            self.window.show_all_projects()
            self.window.ai_chat_action.trigger()
            self.wait_for(scope_entered.is_set)
            self.window.select_project(first)
            self.window.ai_chat_action.trigger()
            scope_release.set()
            self.wait_for(lambda: not global_panel.busy and host.stack.currentWidget() is b
                          and b.workspace_selection == ('', last_root))
            self._assert_ai_project_title(host, '全局项目乙')
        scope_entered.clear()
        scope_release.clear()
        with patch.object(service, '_open_workbench_scope', side_effect=delayed_scope):
            self.window.show_all_projects()
            self.window.ai_chat_action.trigger()
            self.wait_for(scope_entered.is_set)
            host.caption_close.click()
            scope_release.set()
            self.wait_for(lambda: not global_panel.busy)
            self.assertTrue(host.isHidden())
            self.assertFalse(host.internalWinId())
        self.window.ai_chat_action.trigger()
        self.wait_for(lambda: host.isVisible() and host.stack.currentWidget() is b)
        host.caption_minimize.click()
        self.wait_for(host.isMinimized)
        self.window.close()
        self.wait_for(lambda: self.controller.adapter.closed.is_set() and not self.window.isVisible())
        self.assertFalse(host.isVisible())

    def test_qt_native_skill_teaching_and_readonly_replay_in_project(self):
        from src.models.ai_diagnostics import ProviderProfile
        from qt_execution_fakes import workspace_action_reply

        _, project = self._configured_execution(numbers=(1,), name='技能台架')
        model = self.controller.adapter._service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.controller.adapter._models().store(None).set_setting('selected_profile', model.id)
        self.window.select_project(project)
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: project in chat.windows and not chat.windows[project].busy)
        panel = chat.windows[project]

        def send(text, expected):
            panel.composer.setPlainText(text)
            self.assertTrue(panel.send_button.isEnabled(), panel.feedback.text())
            panel.send_button.click()
            try:
                self.wait_for(lambda: expected in panel.transcript.toPlainText() and not panel.busy)
            except AssertionError as error:
                self.fail(f'{error} / {panel.feedback.text()} / {panel.transcript.toPlainText()}')

        if not panel.view.selected:
            panel.new_button.click()
            self.wait_for(lambda: panel.view.selected and not panel.busy)
        send('你会记录已经学会的技能吗？', '默认保存在当前项目')
        send('以后我问「交班前看一眼」，先列参测目标，再看挂测配置缺项', '技能草稿 ·')
        send('确认保存技能', '已保存本项目技能')
        execution = self.controller.adapter._execution(self.controller.adapter._context(project))
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=workspace_action_reply('power_preview')), \
                patch.object(execution, 'power_configuration_status', return_value='模拟配置已核对') as read, \
                patch.object(execution, 'prepare') as launch:
            send('交班前看一眼', '模拟配置已核对')
            read.assert_called_once()
            launch.assert_not_called()

    def test_chat_presents_next_poll_after_another_receipt_raises(self):
        from src.services.qt_workspace_adapter import ProjectCommandResult

        self.controller.submit('create', self.root / 'receipt-project', '回执测试')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project, = self.window.projects
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: project.project_id in chat.windows and not chat.windows[project.project_id].busy)
        workspace, panel = chat.windows[''], chat.windows[project.project_id]
        chat.next_poll = float('inf')
        self.wait_for(lambda: not chat.polling)
        # Use synthetic ticket numbers, separate from the adapter's live commands.
        send_id, poll_id = -11, -12
        chat.requests[send_id] = panel
        chat.submitted_inputs[send_id] = (panel.view.selected, '模拟已发送的问题')
        chat.workspace_requests[poll_id] = (workspace, 'workspace_chat_poll', (), chat.presentation_generation)
        chat.polling.add('')
        self.assertFalse(chat.handle_result(ProjectCommandResult(-10, 'workspace_chat_poll')))
        self.assertIn('', chat.polling)
        batch = (ProjectCommandResult(send_id, 'ai_chat_send', project.project_id, payload=panel.view),
                 ProjectCommandResult(poll_id, 'workspace_chat_poll', payload=workspace.view))
        adapter = self.controller.adapter
        with patch.object(adapter, 'take_updates', return_value=(tuple(self.window.projects), (), batch)), \
                patch.object(panel, 'track_reply', side_effect=RuntimeError('fixture-private-detail')) as failed, \
                patch.object(workspace, 'show_view', wraps=workspace.show_view) as presented:
            self.controller.poll()
        failed.assert_called_once()
        presented.assert_called_once_with(batch[1].payload)
        self.assertNotIn('', chat.polling)
        self.assertNotIn(poll_id, chat.workspace_requests)
        chat.next_poll = 0
        self.wait_for(lambda: any(entry.level == 'ERROR' and
                      entry.message.endswith('请求 #-11 · ai_chat_send · RuntimeError') for entry in self.window.logs.entries))
        self.assertFalse(any('fixture-private-detail' in entry.message for entry in self.window.logs.entries))

    def test_named_version_query_from_workspace_approves_and_reads_requested_dut(self):
        from dataclasses import replace
        from PySide6.QtWidgets import QPushButton
        from line_check_assistant.config_store import ChannelConfigStore
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.services.device_project_info_service import DeviceProjectInfo
        from qt_execution_fakes import configure_project, workspace_action_reply

        name = '全业务老化_NP7287XGS'
        _, project = self._configured_execution(numbers=(1, 2), name=name)
        model = self.controller.adapter._service.models.save_profile(ProviderProfile(model='fixture'), 'private-version-test-key')
        self.controller.adapter._models().store(None).set_setting('selected_profile', model.id)
        self.window.show_all_projects()
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: '' in chat.windows and not chat.windows[''].busy)
        workspace = chat.windows['']
        workspace.new_button.click()
        self.wait_for(lambda: workspace.view.selected and not workspace.busy)
        question = '查一下《全业务老化_NP7287XGS》的DUT01的软件版本'
        replies = [workspace_action_reply('project_request'),
                   ModelReply('{"risk":"ordinary","reason":"读取已点名样机的版本"}', [], [])]
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=replies), \
                patch('src.services.capability_device_services.query_device_project_info',
                      return_value=DeviceProjectInfo('fixture-V1', 'fixture-T1', 'fixture-time')) as read:
            workspace.composer.setPlainText(question)
            workspace.send_button.click()
            self.wait_for(lambda: project in chat.windows and chat.windows[project].session_card.isVisible())
            panel = chat.windows[project]
            self.assertIs(chat.host.stack.currentWidget(), panel)
            self.assertEqual(panel.session_card.summary.text(), f'待确认 · 查询《{name}》DUT01 的软件版本')
            self.assertIn(question, panel.transcript.toPlainText())
            read.assert_not_called()
            approve = next(b for b in panel.session_card.findChildren(QPushButton) if b.text() == '批准本次操作')
            QTest.mouseClick(approve, Qt.MouseButton.LeftButton)
            try:
                self.wait_for(lambda: 'DUT01 的软件版本是 fixture-V1' in panel.transcript.toPlainText())
            except AssertionError as error:
                self.fail(f'{error}\n{panel.feedback.text()}\n{panel.transcript.toPlainText()}')
            read.assert_called_once()
            self.assertEqual(read.call_args.args[0].bind_ip, '192.0.2.1')

        second_name = '开关机_NP7287XGS'
        self.controller.submit('create', self.root / 'original-default', second_name)
        self.wait_for(lambda: len(self.window.projects) == 2)
        default = next(p.project_id for p in self.window.projects if p.name == second_name)
        service = self.controller.adapter._service
        context = service.projects.opened[default]
        configure_project(service, context, numbers=(1,), power_port='COM103')
        channels = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
        channel, = channels.load()
        channels.save([replace(channel, network_card_ip='192.0.2.101', serial_port='COM21')], 'COM103')
        service.projects.save(context)
        self.controller.submit('refresh')
        self.wait_for(lambda: any(p.project_id == default and p.saved_revision == context.identity.revision
                                  for p in self.window.projects))
        root = workspace.view.selected
        model_started, release = threading.Event(), threading.Event()

        def delayed_reply(history, **options):
            if options.get('tools'):
                model_started.set()
                if not release.wait(6):
                    raise AssertionError('模型未等到测试放行')
                return replies[0]
            return replies[1]

        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=delayed_reply), \
                patch('src.services.capability_device_services.query_device_project_info',
                      return_value=DeviceProjectInfo('second-V1', 'second-T1', 'test-time')) as read:
            panel.composer.setPlainText(f'查一下《{second_name}》的DUT01的软件版本')
            panel.send_button.click()
            try:
                self.wait_for(lambda: model_started.is_set() and workspace.view.running)
                generation = workspace.view.snapshot_generation
                self.wait_for(lambda: workspace.view.running and workspace.view.snapshot_generation > generation)
            finally:
                release.set()
            self.wait_for(lambda: default in chat.windows and chat.windows[default].session_card.isVisible())
            second = chat.windows[default]
            self.assertIs(chat.host.stack.currentWidget(), second)
            self.assertEqual(workspace.view.selected, root)
            self.assertEqual(second.session_card.summary.text(), f'待确认 · 查询《{second_name}》DUT01 的软件版本')
            read.assert_not_called()
            approve = next(b for b in second.session_card.findChildren(QPushButton) if b.text() == '批准本次操作')
            QTest.mouseClick(approve, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: 'DUT01 的软件版本是 second-V1' in second.transcript.toPlainText()
                          and not workspace.view.running)
            read.assert_called_once()
            self.assertEqual(read.call_args.args[0].bind_ip, '192.0.2.101')
            self.assertFalse(any('回执显示失败' in entry.message for entry in self.window.logs.entries))

        original = chat.windows[default]
        once = f'这次只查《{name}》的DUT02的软件版本'
        with patch('src.core.ai_client.DiagnosticModelClient.complete', side_effect=replies), \
                patch('src.services.capability_device_services.query_device_project_info',
                      return_value=DeviceProjectInfo('cross-V2', 'cross-T2', 'test-time')) as read:
            original.composer.setPlainText(once)
            original.send_button.click()
            self.wait_for(lambda: original.session_card.isVisible() and original.session_card.isEnabled())
            self.assertEqual(original.session_card.summary.text(), f'待确认 · 查询《{name}》DUT02 的软件版本')
            session, action, _ = original.session_card.request
            self.assertFalse(chat.submit(original, 'ai_chat_decide', (session, action, 'expired', True)))
            read.assert_not_called()
            approve = next(b for b in original.session_card.findChildren(QPushButton) if b.text() == '批准本次操作')
            QTest.mouseClick(approve, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: 'DUT02 的软件版本是 cross-V2' in original.transcript.toPlainText())
            read.assert_called_once()
            self.assertEqual(read.call_args.args[0].bind_ip, '192.0.2.2')
            self.assertEqual(workspace.view.workspace_project_id, default)
            self.assertIs(chat.host.stack.currentWidget(), original)

    def test_global_assistant_one_turn_project_and_temporary_telnet_target(self):
        from src.models.ai_diagnostics import ProviderProfile
        from qt_execution_fakes import workspace_action_reply
        self.controller.submit('create', self.root / 'target-one', '测试甲组')
        self.wait_for(lambda: len(self.window.projects) == 1)
        one = self.window.selected_project
        self.controller.submit('create', self.root / 'target-two', '测试乙组')
        self.wait_for(lambda: len(self.window.projects) == 2)
        two = self.window.selected_project
        model = self.controller.adapter._service.models.save_profile(ProviderProfile(model='target-fixture'), 'fixture')
        self.controller.adapter._models().store(None).set_setting('selected_profile', model.id)
        self.window.select_project(one)
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: one in chat.windows and not chat.windows[one].busy)
        a = chat.windows[one]
        a.new_button.click()
        self.wait_for(lambda: a.workspace_selection and a.workspace_selection[1] and not a.busy)
        root = a.workspace_selection[1]
        panel = chat.windows['']
        a.permission_choice.activated.emit(a.permission_choice.findData('full_access'))
        self.wait_for(lambda: not panel.busy and panel.view.project_permission == 'full_access')
        dispatch = chat.submit
        submitted_requests = []
        def fake_forward(source, op, args, **options):
            if options.get('model_reviewed') and op == 'ai_chat_send':
                self.assertEqual(source.project_id, two)
                submitted_requests.append(options['workspace_receipt'])
                backend = self.controller.adapter._ai_chats[two]
                backend.conversation.message(args[0], 'user', args[1])
                backend.conversation.message(args[0], 'assistant', '乙组实际测试回执')
                return True
            return dispatch(source, op, args, **options)
        with patch.object(chat, 'submit', side_effect=fake_forward), patch(
                'src.core.ai_client.DiagnosticModelClient.complete', side_effect=[
                    workspace_action_reply('project_request', target='DUT01'),
                    workspace_action_reply('project_request')]) as model_calls:
            a.composer.setPlainText('这次只查测试乙组的 DUT01 版本')
            a.send_button.click()
            self.wait_for(lambda: '乙组实际测试回执' in a.transcript.toPlainText())
            self.assertEqual(model_calls.call_count, 2)
            self.assertEqual(len(submitted_requests), 1)
            self.assertEqual(submitted_requests[0][0], root)
            service = self.controller.adapter._workspace_chat
            self.wait_for(lambda: service._request_record(*submitted_requests[0]).get('operation_state') == 'handed_off')
        self.assertIs(chat.host.stack.currentWidget(), a)
        self.assertFalse(a.view.running)
        self.assertEqual(a.transcript.toPlainText().count('这次只查测试乙组的 DUT01 版本'), 1)
        self.assertEqual(panel.view.workspace_project_id, one)
        nic = dict(name='fixture-nic', guid='a2bc949c-2624-44d2-a976-3cd0697a4b44', up=True,
                   addresses=[('192.0.2.12', 24)])
        with patch('src.services.workspace_public_tools.adapters_ipv4', return_value=[nic]), patch(
                'src.services.workspace_public_tools.open_bound_telnet_socket') as socket:
            a.composer.setPlainText('Telnet 连接 192.0.2.15 源IP 192.0.2.12')
            a.send_button.click()
            self.wait_for(lambda: chat.host.stack.currentWidget() is panel and '192.0.2.15' in panel.status.text())
            socket.assert_called_once_with('192.0.2.12', '192.0.2.15', 23, 5)
            self.assertEqual(panel.view.selected, root)
            panel.composer.setPlainText('切换项目 测试甲组')
            panel.send_button.click()
            self.wait_for(lambda: chat.host.stack.currentWidget() is a and not panel.busy)
            self.assertEqual(a.workspace_selection, ('', root))
            self.assertTrue(self.controller.adapter._workspace_chat.public_tools.is_open(root))
            a.composer.setPlainText('关闭当前连接')
            a.send_button.click()
            self.wait_for(lambda: not self.controller.adapter._workspace_chat.public_tools.is_open(root))
            socket.return_value.close.assert_called_once()

    def test_qt_parallel_model_test_shows_first_result_and_ignores_closed_window(self):
        controller = self.controller.model_settings
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: '' in chat.windows and chat.windows[''].isVisible())
        self._click_model_settings(chat.windows[''])
        self.wait_for(lambda: '' in controller.windows and not controller.windows[''].busy)
        form = controller.windows['']
        cli = self.root / 'fixture-cli.exe'
        cli.touch()
        form.zcode.setText(str(cli))
        form.zcode.setModified(True)
        form.zcode.returnPressed.emit()
        self.wait_for(lambda: not form.busy and '已保存' in form.feedback.text())
        form.fields['name'].setText('并行测试')
        form.model.setCurrentText('fixture-model')
        form.key.setText('fixture-key')
        names = ('原生 Agent', 'ZCode CLI')
        for first, reopen in ((0, False), (1, False), (0, True)):
            entered = [threading.Event(), threading.Event()]
            release = [threading.Event(), threading.Event()]

            def probe(index, stop):
                entered[index].set()
                if not release[index].wait(10):
                    raise AssertionError('模拟引擎未放行')
                return ('可自动诊断', '模拟通过') if index == 0 else ('可问答', '工具调用超时；主动采集禁用')

            with self.subTest(first=first, reopen=reopen), patch(
                    'src.services.qt_model_settings.DiagnosticModelClient.test_connection', side_effect=lambda stop: probe(0, stop)), patch(
                    'src.services.qt_model_settings.ZCodeClient.test_connection', side_effect=lambda stop: probe(1, stop)):
                QTest.mouseClick(form.test_button, Qt.MouseButton.LeftButton)
                try:
                    self.wait_for(lambda: all(event.is_set() for event in entered))
                    self.assertEqual(form.feedback.text().count('测试中'), 2)
                    if reopen:
                        form.close()
                        self._click_model_settings(chat.windows[''])
                        self.wait_for(lambda: '' in controller.windows and not controller.windows[''].busy)
                        form = controller.windows['']
                        original = form.feedback.text()
                    release[first].set()
                    if reopen:
                        # Observe delivery of the old progress receipt through the actual UI poll.
                        with patch.object(controller, 'handle_result', wraps=controller.handle_result) as handle:
                            self.wait_for(lambda: any(c.args[0].operation == 'ai_model_test_progress' for c in handle.call_args_list))
                        self.assertEqual(form.feedback.text(), original)
                    else:
                        expected = '工具通过' if first == 0 else '工具调用超时'
                        self.wait_for(lambda: expected in form.feedback.text())
                        self.assertTrue(form.feedback.isVisibleTo(form))
                        self.assertIn(names[1-first] + ' · 测试中', form.feedback.text())
                        self.assertIn(' 秒', form.feedback.text())
                        self.assertFalse(form.test_button.isEnabled())
                finally:
                    for event in release:
                        event.set()
                self.wait_for(lambda: not controller.requests and not form.busy)
                self.assertTrue(form.test_button.isEnabled())
                if reopen:
                    self.assertEqual(form.feedback.text(), original)
                else:
                    rows = form.feedback.text().splitlines()
                    self.assertTrue(rows[0].startswith('原生 Agent · 问答通过 · 工具通过'))
                    self.assertTrue(rows[1].startswith('ZCode CLI · 问答通过 · 工具调用超时'))

    def test_qt_model_settings_use_shared_store_and_original_client(self):
        from PySide6.QtWidgets import QInputDialog, QLineEdit, QMessageBox
        from src.services.ai_case_store import open_shared_cases

        class Client:
            calls = []

            def __init__(self, profile, key, redactor, emit=None):
                self.profile = profile
                self.key = key

            def model_details(self, stop):
                self.calls.append(('models', self.profile.source_ip, self.key))
                return [{'id': 'fixture-model', 'context_tokens': 40960}]

            def test_connection(self, stop):
                self.calls.append(('test', self.profile.source_ip, self.key))
                return '可自动诊断', '模拟验证通过'

            def close(self):
                pass

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-ai'), \
                patch('src.services.ai_case_store.open_shared_cases',
                   side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'case-fixture')), \
                patch('src.services.qt_model_settings.ZCodeClient.test_connection', return_value=('可问答', '模拟工具不兼容')), \
                patch('src.services.qt_model_settings.DiagnosticModelClient', Client), \
                patch('src.services.qt_model_settings.list_source_ips', return_value=(
                    dict(name='模拟网卡', ip='192.0.2.25', available=True),)), \
                patch('src.services.qt_model_settings.require_source_ip', side_effect=lambda ip: ip):
            self.controller.submit('create', self.root / 'qt-model-a', '模型配置项目 A')
            self.wait_for(lambda: len(self.window.projects) == 1 and self.window.ai_chat_action.isEnabled())
            first = self.window.selected_project
            self.window.ai_chat_action.trigger()
            chat = self.controller.ai_chat
            self.wait_for(lambda: first in chat.windows and chat.host.stack.currentWidget() is chat.windows[first])
            self._click_model_settings(chat.windows[first])
            controller = self.controller.model_settings
            self.wait_for(lambda: '' in controller.windows and not controller.windows[''].busy)
            form = controller.windows['']
            self.assertEqual(set(controller.windows), {''})
            self.assertTrue(form.draft)
            self.assertEqual(form.key.echoMode(), QLineEdit.EchoMode.Password)
            self.assertIsNotNone(password_eye(form.key))
            output_tokens = form.fields['max_output']
            self.assertTrue(output_tokens.isEditable())
            self.assertEqual([output_tokens.itemText(i) for i in range(output_tokens.count())],
                             ['1024', '2048', '4096', '8192', '16384', '32768', '无限制'])
            self.assertEqual(output_tokens.currentText(), '8192')
            self.assertEqual(output_tokens.width(), form.fields['timeout'].width())
            for text in ('123456', '1048576'):
                output_tokens.setEditText(text)
                assert_full_editor_text(self, output_tokens.lineEdit())
            output_tokens.setCurrentIndex(output_tokens.findText('4096'))
            self.assertEqual(output_tokens.currentText(), '4096')
            form.fields['name'].setText('模拟模型配置')
            form.model.setCurrentText('fixture-model')
            form.key.setText('synthetic-model-key')
            entry = self.root / '安装 目录' / 'zcode.cjs'
            entry.parent.mkdir()
            entry.touch()
            browse, = [a for a in form.zcode.actions() if a.text() == '浏览 ZCode CLI…']
            with patch('src.ui.qt.model_settings_dialog.QFileDialog.getOpenFileName', return_value=(str(entry), '')):
                browse.trigger()
            self.wait_for(lambda: not form.busy and '已保存本机 CLI 路径' in form.feedback.text())
            self.assertEqual(form.zcode.text(), str(entry.resolve()))
            alternate = entry.with_name('zcode-cli.exe')
            alternate.touch()
            form.zcode.setFocus()
            form.zcode.setText(str(alternate))
            QTest.keyClick(form.zcode, Qt.Key.Key_Return)
            self.wait_for(lambda: not form.busy and
                          self.controller.adapter._service.models.setting('qt_zcode_path') == str(alternate.resolve()))
            self.assertIn(form.cli_menu.menuAction(), form.account_menu.actions())
            self.assertNotIn('测试连接…', [a.text() for a in form.cli_menu.actions()])
            self.assertNotIn('跟随当前模型', [action.text() for action in form.cli_menu.actions()])
            self.assertEqual(form.fields['name'].text(), '模拟模型配置')
            self.assertEqual(form.key.text(), 'synthetic-model-key')
            with patch.object(QInputDialog, 'getItem', return_value=('模拟网卡 | 192.0.2.25', True)):
                QTest.mouseClick(form.source, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: form.source_ip == '192.0.2.25')
            self.assertFalse(self.controller.adapter._service.models.profiles())

            QTest.mouseClick(form.refresh_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not form.busy and form.model.findText('fixture-model') >= 0)
            self.assertIn('40960', form.capacity.text())
            self.assertIn('fixture-model', form.zcode_model.text())
            self.assertEqual(form.key.text(), '')
            self.assertEqual(form.base.max_output, 4096)
            self.assertEqual(output_tokens.currentText(), '4096')
            output_tokens.lineEdit().selectAll()
            QTest.keyClicks(output_tokens.lineEdit(), '12345')
            self.assertEqual(output_tokens.currentText(), '12345')
            QTest.mouseClick(form.test_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not form.busy and '模拟验证通过' in form.results.text())
            self.assertEqual(Client.calls, [('models', '192.0.2.25', 'synthetic-model-key'),
                                           ('test', '192.0.2.25', 'synthetic-model-key')])
            self.assertIn('原生 Agent · fixture-model · 问答通过 · 工具通过', form.results.text())
            self.assertIn('ZCode CLI · fixture-model · 问答通过 · 工具未通过', form.results.text())
            saved = form.base
            self.assertTrue(saved.tested_fingerprint)
            self.assertEqual(saved.max_output, 12345)
            self.assertEqual(output_tokens.currentText(), '12345')
            self.assertEqual(output_tokens.count(), 7)
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(form.grab().save(str(Path(output) / 'ai-model-settings.png')))
            output_tokens.setCurrentIndex(output_tokens.findText('无限制'))
            QTest.mouseClick(form.save_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not form.busy and form.base.max_output is None)
            form.copy_action.trigger()
            self.assertTrue(form.draft)
            self.assertNotEqual(form.base.id, saved.id)
            self.assertEqual(form.source_ip, saved.source_ip)
            self.assertEqual(form.key.text(), '')
            self.assertEqual(output_tokens.currentText(), '无限制')
            QTest.mouseClick(form.save_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not form.busy and len(form.view.profiles) == 2)
            with self.assertRaisesRegex(ValueError, '尚未配置密钥'):
                self.controller.adapter._service.models.key(form.base)
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
                form.delete_action.trigger()
                self.assertEqual(confirm.call_args.args[-1], QMessageBox.StandardButton.No)
            self.assertEqual(len(form.view.profiles), 2)

            self.controller.submit('create', self.root / 'qt-model-b', '模型配置项目 B')
            self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != first)
            second = self.window.selected_project
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: second in chat.windows and chat.windows[second].isVisible())
            self._click_model_settings(chat.windows[second])
            self.wait_for(lambda: '' in controller.windows and not controller.windows[''].busy)
            self.assertIs(controller.windows[''], form)
            selected_id = form.base.id
            form.close()
            controller.open_for_current()
            self.wait_for(lambda: '' in controller.windows and not controller.windows[''].busy)
            second_form = controller.windows['']
            self.assertEqual(len(second_form.view.profiles), 2)
            self.assertEqual(second_form.base.id, selected_id)
            self.assertEqual(second_form.fields['max_output'].currentText(), '无限制')
            assert_full_editor_text(self, second_form.fields['max_output'].lineEdit())
            second_form.fields['max_output'].setCurrentText('32768')
            QTest.mouseClick(second_form.save_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not second_form.busy and second_form.base.max_output == 32768)
            second_form.provider.setCurrentText('MiniMax')
            self.wait_for(lambda: not second_form.busy and second_form.draft and second_form.base.provider == 'MiniMax')
            self.assertEqual(second_form.fields['max_output'].currentText(), '8192')
            second_form.fields['max_output'].setEditText('4096')
            new_action, = [action for action in second_form.account_menu.actions() if action.text() == '新增配置']
            new_action.trigger()
            self.assertTrue(second_form.draft)
            self.assertEqual(second_form.fields['max_output'].currentText(), '8192')
            self.assertNotIn('synthetic-model-key', self.window.logs.text.toPlainText())


    def test_qt_reopens_after_stale_resource_without_reviewing_verdict(self):
        root = self.root / 'interrupted-project'
        self.controller.submit('create', root, '旧任务项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        identifier = self.window.projects[0].project_id
        service = self.controller.adapter._service
        context = service.projects.opened[identifier]
        owner = f'serial-session:{identifier}:COM16'
        snapshot = service.projects.snapshot(context)
        service.status.begin(context, 'earlier-job', snapshot, 'firmware.upgrade')
        service.status.complete('earlier-job', state='unknown')
        service.resources.acquire(owner, identifier, context.identity.name, ('serial:qt-native-stale-fixture',))
        service.resources.release(owner, uncertain=True)

        old_adapter = self.controller.adapter
        self.window.close()
        self.wait_for(lambda: old_adapter.closed.is_set() and not self.window.isVisible())
        self.window = MainWindow(demo=False)
        with patch('src.services.power_worker_lifetime.power_worker_notice', return_value=''), \
                patch('serial.Serial', side_effect=AssertionError('recovery must never open serial')):
            self.controller = WorkspaceController(self.window, Path(__file__).resolve().parents[1],
                                                  directory=self.root / 'workspace')
            self.window.resize(1366, 768)
            self.window.show()
            self.wait_for(lambda: self.controller.ready and len(self.window.projects) == 1)
            self.window.select_project(identifier)
            self.wait_for(lambda: self.window.detail.start_button.isEnabled())
        service = self.controller.adapter._service
        self.assertFalse(service.resources.unknown_for(identifier))
        self.assertFalse(hasattr(self.controller, 'unknown_task_action'))
        self.assertEqual(self.window.projects[0].state, 'unknown')
        ledger = json.loads((snapshot / 'run.json').read_text(encoding='utf-8'))
        self.assertEqual(ledger['state'], 'unknown')
        self.assertFalse(ledger.get('reconciled'))

    def test_qt_system_health_shows_live_observations_and_collapses(self):
        self.controller.submit('create', self.root / 'health-project', '系统状态验证项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.projects[0]
        self.window.show_dashboard()
        panel = self.window.dashboard.system_health
        self.wait_for(lambda: '回调间隔' in panel.values[0].text() and '最近写入成功' in panel.values[2].text())
        self.assertIn('暂无任务日志', panel.values[3].text())
        self.assertIn('暂无手动枚举记录', panel.values[5].text())
        self.wait_for(lambda: '串口 / 电源 0' in panel.values[4].text())

        adapter = self.controller.adapter
        writer = adapter._log_writer
        self.assertTrue(writer.flush())
        baseline_failures = adapter.health_snapshot().log_write_failures
        target = LogView('09:10:11', 'INFO', project.project_id, project.name, '模拟任务进度', 'synthetic-job')
        failed_batches = []
        allow_recovery = threading.Event()
        write_text = writer._write_text

        def fail_target_batch(batch):
            if any(entry is target for _, entry in batch):
                failed_batches.append(len(batch))
                raise PermissionError('synthetic write denial')
            if failed_batches:
                # Keep the failure visible until the real native panel observes it.
                allow_recovery.wait(10)
            write_text(batch)

        with patch.object(writer, '_write_text', side_effect=fail_target_batch):
            try:
                adapter._record(target)
                self.wait_for(lambda: '最近写入失败' in panel.values[2].text())
            finally:
                allow_recovery.set()
        self.assertTrue(writer.flush())
        self.assertEqual(len(failed_batches), 1)
        expected_failures = baseline_failures + failed_batches[0]
        self.assertEqual(adapter.health_snapshot().log_write_failures, expected_failures)
        self.assertIn('需关注 0', panel.values[3].text())
        self.assertIn('最近收到任务日志', panel.values[3].text())
        self.window.resource_refresh_action.trigger()
        self.wait_for(lambda: '最近枚举完成' in panel.values[5].text() and '最近写入成功' in panel.values[2].text())
        self.assertTrue(panel.values[2].text().splitlines()[0].endswith(f'失败累计 {expected_failures}'),
                        panel.values[2].text())

        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        self.assertTrue(panel.scroll.isHidden())
        self.assertIn('串口 / 电源 0', panel.resource_summary.text())
        for size, filename, columns in (((1366, 768), 'system-health-overview.png', 3),
                                        ((830, 580), 'system-health-compact.png', 2)):
            self.window.resize(*size)
            if columns == 2 and self.window.sidebar.isHidden():
                self.window.toggle_sidebar()
            self.wait_for(lambda: panel.columns == columns)
            self.assertTrue(panel.scroll.isHidden())
            if columns == 2 and output:
                self.assertTrue(self.window.grab().save(str(Path(output) / 'system-health-compact-folded.png')))
            QTest.mouseClick(panel.toggle, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: panel.scroll.isVisible() and all(
                value.heightForWidth(value.width()) <= value.height() for value in panel.values))
            if columns == 3:
                self.wait_for(lambda: panel.scroll.verticalScrollBar().maximum() == 0)
                cards = self.window.dashboard.cards
                index = cards.model().index(0, 0)
                self.wait_for(lambda: cards.viewport().rect().contains(
                    cards.visualRect(index).adjusted(1, 1, -GAP, -GAP)))
            if output:
                self.assertTrue(self.window.grab().save(str(Path(output) / filename)))
            for value in panel.values:
                self.assertTrue(panel.details.rect().contains(value.mapTo(panel.details, value.rect().bottomRight())))
                self.assertLessEqual(value.heightForWidth(value.width()), value.height(), f'{size}: {value.text()}')
            self.assertEqual(panel.scroll.horizontalScrollBar().maximum(), 0)
            last_item = panel.values[-1]
            panel.scroll.ensureWidgetVisible(last_item, 0, 0)
            viewport = panel.scroll.viewport()
            self.assertTrue(viewport.rect().contains(last_item.mapTo(viewport, last_item.rect().bottomRight())))
            if columns == 3:
                QTest.mouseClick(panel.toggle, Qt.MouseButton.LeftButton)

        expanded_height = panel.height()
        QTest.mouseClick(panel.toggle, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: panel.scroll.isHidden() and panel.height() < expanded_height)
        QTest.mouseClick(panel.toggle, Qt.MouseButton.LeftButton)
        self.wait_for(panel.scroll.isVisible)

    def test_qt_live_power_logs_display_dut_and_physical_channel_separately(self):
        prefix = '[业务任务 67d12ef2][pipeline] '
        start = prefix + '[旧工具Logs][INFO] *******通道 【3】 开始第1次测试*******'
        power = prefix + '[执行开关机测试] 下发程控电源指令：项目 CH03：COM104，CH10，上电'
        for message in (start, power):
            self.controller.adapter._record(LogView('13:38:54', 'INFO', '', 'NP7287XGS', message))
        panel = self.window.logs
        self.wait_for(lambda: 'DUT03：COM104，CH10，上电' in panel.text.toPlainText())
        visible = panel.text.toPlainText()
        self.assertIn('******* DUT03 开始第1次测试 *******', visible)
        self.assertNotIn('项目 CH03', visible)
        self.assertNotIn('通道 【3】', visible)
        panel.search.setText('DUT03')
        self.assertIn('DUT03 开始第1次测试', panel.text.toPlainText())
        self.assertIn('DUT03：COM104，CH10，上电', panel.text.toPlainText())

    def test_qt_live_ai_log_is_summarized_and_archived_original_stays_readable(self):
        from concurrent.futures import ThreadPoolExecutor
        from PySide6.QtGui import QColor
        from src.ui.qt.theme import WARNING

        messages = (
            '[AI对话] 会话12345678收到问题，进入排查队列；其它会话继续',
            '[AI对话] 会话12345678模型请求成功',
            '[AI对话] 操作12345678结束：{"action_state":"unknown","stdout":"合成未核实原始输出"}',
            '[AI对话] 操作abcdef12结束：{"action_state":"failed","error":"合成可见失败"}',
            '[AI对话] 会话12345678本轮结束；恢复状态：无临时修改',
        )

        def write():
            for message in messages:
                self.controller.adapter._record(LogView('09:10:11', 'INFO', '', '合成 AI', message))

        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(write).result(timeout=5)
        panel = self.window.logs
        self.wait_for(lambda: '本轮结束' in panel.text.toPlainText())
        visible = panel.text.toPlainText()
        self.assertIn('开始排查（已入队）', visible)
        self.assertIn('合成可见失败', visible)
        self.assertNotIn('模型请求成功', visible)
        self.assertNotIn('合成未核实原始输出', visible)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(self.window.grab().save(str(Path(output) / 'ai-live-log-summary.png')))
        panel.level.setCurrentText('WARN')
        self.assertIn('结果待核实', panel.text.toPlainText())
        self.assertNotIn('本轮结束', panel.text.toPlainText())
        self.assertNotIn('合成可见失败', panel.text.toPlainText())
        self.app.processEvents()
        line = panel.text.document().findBlockByNumber(0)
        self.assertTrue(any(item.format.foreground().color() == QColor(WARNING) for item in line.layout().formats()))

        self.controller.archived_logs_action.trigger()
        self.wait_for(lambda: self.controller.archived_logs.dialog is not None)
        archive = self.controller.archived_logs.dialog
        self.wait_for(lambda: not archive.busy and '合成未核实原始输出' in archive.logs.text.toPlainText())
        archived = archive.logs.text.toPlainText()
        for message in messages:
            self.assertIn(message, archived)

    def test_qt_archived_logs_pages_original_workspace_and_serial_text_with_local_export(self):
        from PySide6.QtWidgets import QFileDialog

        path = self.root / 'archive-project'
        self.controller.submit('create', path, '归档项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        identifier = self.window.projects[0].project_id
        service = self.controller.adapter._service
        workspace_file = service.directory / 'workspace.log'
        with workspace_file.open('a', encoding='utf-8') as stream:
            stream.write('\n'.join(f'既有工作区原文-{index:03d}' for index in range(145)) + '\n')
        serial_directory = path / 'logs/serial'
        serial_directory.mkdir(parents=True)
        serial_file = serial_directory / 'vlan101_COM1_20261120.log'
        serial_file.write_text('2026-11-20_01:02:03 RX 启动原文\n2026-11-20_01:02:04 TX 发送原文\n', encoding='utf-8')
        original_serial = serial_file.read_bytes()

        self.controller.archived_logs_action.trigger()
        self.wait_for(lambda: self.controller.archived_logs.dialog is not None)
        dialog = self.controller.archived_logs.dialog
        self.wait_for(lambda: not dialog.busy and '原文-144' in dialog.logs.text.toPlainText())
        self.assertNotIn('原文-000', dialog.logs.text.toPlainText())
        self.assertNotIn('INFO', dialog.logs.text.toPlainText())
        self.assertTrue(dialog.older.isEnabled())
        QTest.mouseClick(dialog.older, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy and '原文-000' in dialog.logs.text.toPlainText())
        dialog.source.setCurrentIndex(dialog.source.findData('serial'))
        self.wait_for(lambda: not dialog.busy and '启动原文' in dialog.logs.text.toPlainText())
        expected = '2026-11-20_01:02:03 RX 启动原文\n2026-11-20_01:02:04 TX 发送原文'
        self.assertEqual(dialog.logs.text.toPlainText(), expected)
        self.assertTrue(dialog.logs.level.isHidden())
        self.assertEqual(dialog.project_id, identifier)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            directory = Path(output)
            directory.mkdir(parents=True, exist_ok=True)
            self.assertTrue(dialog.grab().save(str(directory / 'archived-serial-log.png')))
        dialog.logs.search.setText('启动')
        self.assertEqual(dialog.logs.text.toPlainText(), expected.splitlines()[0])
        exported = self.root / 'serial-filter.txt'
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(exported), '')):
            QTest.mouseClick(dialog.logs.export_button, Qt.MouseButton.LeftButton)
        self.wait_for(exported.is_file)
        contents = exported.read_text(encoding='utf-8-sig')
        self.assertIn(expected.splitlines()[0], contents)
        self.assertNotIn('发送原文', contents)
        self.assertEqual(serial_file.read_bytes(), original_serial)
        # A log can be rotated out of the directory while its newest page is open.
        with serial_file.open('a', encoding='utf-8') as stream:
            stream.writelines(f'archived line {n}\n' for n in range(180))
        dialog.latest.click()
        self.wait_for(lambda: not dialog.busy and dialog.older.isEnabled())
        serial_file.rename(serial_file.with_suffix('.rotated'))
        dialog.refresh_files.click()
        self.wait_for(lambda: not dialog.busy and dialog.files.count() == 0)
        self.assertIsNone(dialog.cursor)
        self.assertFalse(dialog.older.isEnabled())
        self.assertFalse(dialog.latest.isEnabled())
        self.assertEqual(dialog.logs.text.toPlainText(), '')
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'archived-empty-after-refresh.png')))
        main_directory = path / 'logs/main'
        monitor_directory = main_directory / 'resource_monitor'
        monitor_directory.mkdir(parents=True)
        main_file = main_directory / 'line_check_20261120_113355.log'
        main_file.write_text('\n'.join(f'项目主原文-{i:03d}' for i in range(132)) + '\n', encoding='utf-8')
        (monitor_directory / 'transport_history_20261120_113355_000123.jsonl').write_text(
            '{"sample":"资源采样"}\n', encoding='utf-8')
        dialog.logs.search.clear()
        dialog.source.setCurrentIndex(dialog.source.findData('project'))
        self.wait_for(lambda: not dialog.busy and '资源采样' in dialog.logs.text.toPlainText())
        self.assertEqual(dialog.files.count(), 2)
        dialog.files.setCurrentIndex(1)
        self.wait_for(lambda: not dialog.busy and '项目主原文-131' in dialog.logs.text.toPlainText())
        self.assertNotIn('项目主原文-000', dialog.logs.text.toPlainText())
        dialog.older.click()
        self.wait_for(lambda: not dialog.busy and '项目主原文-000' in dialog.logs.text.toPlainText())
        self.assertNotIn('发送原文', dialog.logs.text.toPlainText())
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'archived-project-main.png')))
        dialog.close()


    def test_qt_remote_scope_confirm_binds_project_ids_and_cancel_preserves_grants(self):
        workspace = self.controller.adapter._service
        self.controller.submit('create', self.root / 'scope-a', '同名项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        first = self.window.selected_project
        self.controller.submit('create', self.root / 'scope-b', '同名项目')
        self.wait_for(lambda: len(self.window.projects) == 2)
        second = self.window.selected_project
        workspace.set_remote_projects([first])
        access = workspace.directory / 'remote_projects.json'
        original = access.read_bytes()
        with patch.object(workspace, 'set_remote_projects', side_effect=AssertionError('unexpected write')):
            self.controller.remote_scope_action.trigger()
            dialog = self.controller.remote_scope_dialog
            self.wait_for(lambda: dialog.table.rowCount() == 2)
            rows = {dialog.table.item(index, 1).text(): dialog.table.item(index, 2).text() for index in range(2)}
            self.assertEqual(rows, {first: '已授权', second: '未授权'})
            self.controller.submit('close', first)
            self.wait_for(lambda: len(self.window.projects) == 1)
            dialog.refresh_button.click()
            self.wait_for(lambda: dialog.request is None)
            names = {dialog.table.item(i, 1).text(): dialog.table.item(i, 0).text()
                     for i in range(dialog.table.rowCount())}
            self.assertEqual(names, {first: '未打开的项目', second: '同名项目'})
            directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'remote-project-scope.png')))
        self.assertEqual(access.read_bytes(), original)
        from PySide6.QtWidgets import QMessageBox
        dialog.checks[second].setChecked(True)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Cancel) as question:
            dialog.save_button.click()
            self.assertIn(first, question.call_args.args[2])
            self.assertIn(second, question.call_args.args[2])
            self.assertEqual(question.call_args.args[-1], QMessageBox.StandardButton.Cancel)
        self.assertEqual(access.read_bytes(), original)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.save_button.click()
            self.wait_for(lambda: not dialog.saving and dialog.feedback.text() == '已保存远程项目范围')
        self.assertEqual(workspace.remote_projects, {second})
        self.assertEqual(json.loads(access.read_text(encoding='utf-8')), [second])
        dialog.close()

    def test_qt_imported_connection_uses_confirmed_local_choice_without_connecting(self):
        from src.services.dingtalk_remote_store import RemoteConfigStore

        def open_dialog():
            self.controller.imported_connection_action.trigger()
            self.wait_for(lambda: self.controller._imported_connection_dialog is not None)
            return self.controller._imported_connection_dialog

        dialog = open_dialog()
        self.assertIn('暂无', dialog.candidates.currentText())
        self.assertFalse(dialog.apply_button.isEnabled())
        dialog.close()
        workspace = self.controller.adapter._service
        candidate_dir = workspace.directory / 'platforms/imported/0123456789abcdef0123'
        candidate = RemoteConfigStore(workspace.source_root, directory=candidate_dir)
        candidate.save(dict(client_id='incoming-fixture', client_secret='private-fixture-value', isolated=True))
        (candidate_dir / 'source.json').write_text(json.dumps({'name': '旧工作区验证'}), encoding='utf-8')
        existing = workspace.platform_config('dingtalk')
        existing.save(dict(client_id='previous-fixture'))
        original = existing.path.read_bytes()

        dialog = open_dialog()
        self.assertFalse(dialog.apply_button.isEnabled())
        self.assertEqual(dialog.candidates.itemText(1), '钉钉 · 旧工作区验证 · 01234567')
        dialog.candidates.setCurrentIndex(1)
        self.assertTrue(dialog.apply_button.isEnabled())
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            directory = Path(output)
            directory.mkdir(parents=True, exist_ok=True)
            self.assertTrue(dialog.grab().save(str(directory / 'imported-connection-choice.png')))
        QTest.mouseClick(dialog.cancel_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: self.controller._imported_connection_dialog is None)
        self.assertEqual(existing.path.read_bytes(), original)

        dialog = open_dialog()
        dialog.candidates.setCurrentIndex(1)
        with patch('socket.socket', side_effect=AssertionError('selecting config cannot connect')):
            QTest.mouseClick(dialog.apply_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: self.controller._imported_connection_dialog is None)
        saved = existing.load()
        self.assertEqual(saved['client_id'], 'incoming-fixture')
        self.assertEqual(saved['client_secret'], 'private-fixture-value')
        self.assertFalse(saved['enabled'])
        self.assertIsNone(workspace.platforms['dingtalk'].transport)
        self.assertFalse(workspace.remote_projects)
        self.assertIn('钉钉接入配置已保存', self.window.statusBar().currentMessage())

    def test_qt_legacy_import_menu_uses_original_backup_and_selects_new_project(self):
        config = self.root / 'legacy' / 'config'
        config.mkdir(parents=True)
        source = config / 'test_project_config.ini'
        original = b'[project_info]\nproject_name = Legacy\n[telnet]\nrequest_url = http://192.0.2.200\n'
        source.write_bytes(original)
        destination = self.root / 'imported'
        with patch('PySide6.QtWidgets.QFileDialog.getExistingDirectory', side_effect=(str(config), str(destination))), \
             patch('PySide6.QtWidgets.QInputDialog.getText', return_value=('导入验证项目', True)), \
             patch('serial.Serial', side_effect=AssertionError('legacy import cannot open serial')):
            self.controller.import_action.trigger()
            self.wait_for(lambda: len(self.window.projects) == 1 and bool(self.window.selected_project))
        project = self.window.projects[0]
        self.assertEqual(project.name, '导入验证项目')
        self.assertEqual(project.project_id, self.window.selected_project)
        self.assertEqual(project.active_task_count, 0)
        self.assertEqual(source.read_bytes(), original)
        self.assertTrue((destination / 'project.linecheck.json').is_file())
        self.assertTrue(any('备份及SHA256校验完成' in entry.message for entry in self.window.logs.entries))
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.window.show_dashboard()
            self.app.processEvents()
            self.assertTrue(self.window.grab().save(str(Path(output)/'real-project-imported.png')))

    def test_close_waits_for_actual_worker_cleanup(self):
        self.controller.submit('create', self.root / 'closing', '关闭验证')
        self.wait_for(lambda: len(self.window.projects) == 1)
        workspace = self.controller.adapter._service
        project = self.window.projects[0].project_id
        stopping, finished = threading.Event(), threading.Event()
        closing_states = []
        self.controller.closing_changed.connect(closing_states.append)

        class PlatformTransport:
            def begin_close(self):
                stopping.set()

            @property
            def idle(self):
                return finished.is_set()

        with patch.object(workspace.platforms['feishu'], 'transport', PlatformTransport()):
            try:
                self.window.close()
                self.wait_for(stopping.is_set)
                self.assertEqual(closing_states, [True])
                self.assertTrue(self.window.isVisible())
                self.assertIn(project, workspace.projects.opened)
                self.assertFalse(self.controller.adapter.closed.is_set())
                self.assertFalse(self.controller._release_destroyed_workspace())
                self.assertIs(self.controller.log_history.workspace, self.controller)
                output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
                if output:
                    self.assertTrue(self.window.grab().save(str(Path(output)/'workspace-closing.png')))
            finally:
                finished.set()
            self.wait_for(lambda: self.controller.adapter.closed.is_set())
        self.assertFalse(workspace.projects.opened)
        self.wait_for(lambda: not self.window.isVisible())
        self.assertFalse(self.controller.adapter.thread.is_alive())

    def test_closed_workbench_releases_owner_refs_only_after_qt_disposal(self):
        from shiboken6 import isValid

        controller = self.controller
        children = tuple(getattr(controller, name) for name in controller._WORKSPACE_OWNERS)
        self.assertEqual(len(children), 14)
        self.assertIn(controller.independent, children)
        self.assertIn(controller.power_setup, children)
        self.assertTrue(all(child.workspace is controller for child in children))
        self.assertFalse(controller.dispose_closed_window())
        queued = []
        QTimer.singleShot(0, lambda: queued.append(all(child.workspace is controller for child in children)))
        self.window.close()
        self.wait_for(lambda: not self.window.isVisible() and controller.adapter.closed.is_set() and
                      not controller.adapter.thread.is_alive())
        self.assertEqual(queued, [True])
        self.assertTrue(isValid(self.window))
        self.assertFalse(controller._release_destroyed_workspace())
        self.assertTrue(all(child.workspace is controller for child in children))
        self.assertTrue(self.doCleanups())  # original QtTestScope destroys the window and children
        self.app.processEvents()
        self.assertFalse(isValid(self.window))
        self.assertFalse(isValid(controller))
        self.assertFalse(isValid(controller.timer))
        self.assertTrue(controller._workspace_refs_released)
        self.assertTrue(all(child.workspace is None for child in children))
        self.assertTrue(controller.dispose_closed_window())
        self.assertTrue(controller._release_destroyed_workspace())

    def test_closed_workbench_retains_owner_refs_when_final_archive_unconfirmed(self):
        controller = self.controller
        writer = controller.adapter._log_writer
        self.assertTrue(writer.flush())
        with patch.object(writer, '_write_text', side_effect=OSError('synthetic write failure')), \
             patch('src.services.workspace_event_log._write_events', side_effect=OSError('synthetic archive failure')):
            self.window.close()
            self.wait_for(lambda: not self.window.isVisible() and controller.adapter.closed.is_set() and
                          not controller.adapter.thread.is_alive())
        self.assertTrue(callable(writer.report))
        self.assertFalse(controller.dispose_closed_window())
        self.assertTrue(self.doCleanups())
        self.app.processEvents()
        self.assertFalse(controller._workspace_refs_released)
        self.assertTrue(all(getattr(controller, name).workspace is controller for name in controller._WORKSPACE_OWNERS))

    def _configured_execution(self, numbers=(1, 7), *, name='模拟设备验证项目'):
        from qt_execution_fakes import ControlledPipeline, configure_project
        self.controller.submit('create', self.root / 'power-test', name)
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.projects[0]
        workspace = self.controller.adapter._service
        identities = configure_project(workspace, workspace.projects.opened[project.project_id], numbers=numbers)
        self.controller.submit('refresh')
        self.wait_for(lambda: f'已选 {len(numbers)}' in self.window.projects[0].channel_text)
        engine = ControlledPipeline()
        self.addCleanup(engine.release_stop.set)
        self.addCleanup(engine.finish.set)
        for item in (
            patch('src.core.network_adapter.read_adapter_identities', return_value=identities),
            patch('src.services.capability_device_services.PipelineOrchestrator', engine.factory),
            patch('serial.Serial', side_effect=AssertionError('physical hardware forbidden')),
        ):
            item.start()
            self.addCleanup(item.stop)
        return engine, project.project_id

    def test_qt_single_power_uses_selected_port_and_requires_local_confirmation(self):
        from functools import partial
        from PySide6.QtWidgets import QMessageBox
        from src.core.power_supply import channel_power_frame
        from src.services.power_on_service import turn_off_selected_channels
        from test_power_supply import FakeSerial

        pipeline, identifier = self._configured_execution()
        fake = FakeSerial()
        waits = []
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')

        def capture(widget, name):
            if output:
                Path(output).mkdir(parents=True, exist_ok=True)
                self.assertTrue(widget.grab().save(str(Path(output) / name)))

        def review(expected, answer):
            self.wait_for(lambda: self.window.detail.tool_actions[1].isEnabled())
            self.window.detail.tool_actions[1].trigger()
            self.wait_for(lambda: self.controller.power_windows.get(identifier) is not None)
            dialog = self.controller.power_windows.get(identifier)
            self.assertEqual(dialog.project_id, identifier)
            self.assertIn('DUT01 → COM102/CH1', dialog.port.text())
            self.assertIn('DUT07 → COM102/CH7', dialog.port.text())
            dialog.action.setCurrentIndex(dialog.action.findData('down'))
            self.assertTrue(dialog.rect().contains(dialog.review_button.geometry()))
            capture(dialog, 'single-power-selector.png')

            def confirm(parent, title, summary, buttons, default):
                self.assertEqual(title, '确认单次自动上/下电')
                for value in ('模拟设备验证项目', 'DUT01、DUT07', '下电', expected):
                    self.assertIn(value, summary)
                self.assertEqual(default, QMessageBox.StandardButton.No)
                return answer

            with patch('PySide6.QtWidgets.QMessageBox.question', side_effect=confirm) as question:
                QTest.mouseClick(dialog.review_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: question.called)
            self.wait_for(lambda: self.controller.power_windows.get(identifier) is None)
            self.wait_for(lambda: not self.controller._preparing)

        ports = []

        def open_serial(**options):
            ports.append(options['port'])
            return fake

        with patch('src.services.qt_single_power.turn_off_selected_channels',
                   partial(turn_off_selected_channels, serial_factory=open_serial, sleep_fn=waits.append)):
            review('DUT01 → COM102/CH1', QMessageBox.StandardButton.No)
            self.assertFalse(self.window.projects[0].run_id)
            self.assertFalse(ports)
            review('仅关闭所列通道', QMessageBox.StandardButton.Yes)
            self.wait_for(lambda: self.window.projects[0].state == 'completed' and self.window.projects[0].can_start)
            project = self.window.projects[0]
            self.assertEqual(project.test_type, '单次下电')
            self.assertEqual(project.configuration[0], ('本次电源操作', (('动作', '下电'), ('本次电源口', 'COM102'))))
            self.assertIn(('程控电源串口', 'COM102'), dict(project.configuration)['基础参数'])
            self.assertEqual(ports, ['COM102', 'COM102'])
            self.assertEqual(fake.writes, [channel_power_frame(channel, False) for channel in (1, 7)])
            self.assertEqual(waits, [1])
            capture(self.window, 'single-power-completion.png')
        self.assertFalse(pipeline.calls)

    def test_qt_parameter_window_real_preflight_cancel_and_safe_stop(self):
        from PySide6.QtWidgets import QLineEdit, QMessageBox
        from test_qt_parameter_writer import ParameterHarness, make_table
        _, identifier = self._configured_execution()
        harness = ParameterHarness()
        self.addCleanup(harness.release.set)
        table = make_table(self.root / 'synthetic-parameters.xlsx')
        self.window.detail.tool_actions[3].trigger()
        windows = self.controller.parameter_writer.windows
        self.wait_for(lambda: identifier in windows)
        dialog = windows[identifier]
        execution = self.controller.adapter._executions[identifier]
        execution.capabilities.parameters.runner = harness.run
        self.assertFalse(dialog.clear.isChecked())
        self.assertFalse(dialog.exit_aging.isChecked())
        self.assertEqual(dialog.parallel.value(), 1)
        self.assertEqual(dialog.password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(dialog.password))
        dialog.targets[1].setChecked(False)
        dialog.username.setText('fixture-parameter-user')
        dialog.password.setText('fixture-parameter-password')
        missing = self.root / 'missing-parameters.xlsx'
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(missing), '')):
            dialog._choose()
            self.wait_for(lambda: not dialog.busy and '文件不存在' in dialog.feedback.text())
        self.assertEqual(dialog.path.text(), '')
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(table), '')):
            dialog._choose()
            self.wait_for(lambda: not dialog.busy and '预检通过' in dialog.results.toPlainText())
        QTest.mouseClick(dialog.save_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy and dialog.write_button.isEnabled())
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for name, size in (('wide', (760, 660)), ('small', (560, 430))):
            dialog.resize(*size)
            self.app.processEvents()
            self.assertTrue(dialog.write_button.isVisible())
            self.assertLess(dialog.close_button.geometry().right(), dialog.width())
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / ('parameters-' + name + '.png'))))
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as question:
            QTest.mouseClick(dialog.write_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and question.called)
        self.assertIn('DUT07 · vlan107 / COM7', str(question.call_args))
        self.assertIn('读回校验全部 15 项', str(question.call_args))
        self.assertNotIn('fixture-parameter-password', str(question.call_args))
        self.assertFalse(harness.calls)
        harness.release.clear()
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.write_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: harness.entered.is_set() and not dialog.busy and dialog.stoppable)
            dialog.close()
            self.assertIs(windows[identifier], dialog)
            self.assertFalse(execution.idle)
            QTest.mouseClick(dialog.stop_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and '清理' in dialog.feedback.text())
            self.assertFalse(execution.idle)
        harness.release.set()
        self.wait_for(lambda: '模拟工厂模式清理完成' in dialog.results.toPlainText())
        self.assertEqual([item.vlan for item in harness.calls[0][0]], ['vlan107'])
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'parameters-stop-result.png')))
        dialog.close()
        self.wait_for(lambda: identifier not in windows)
        self.window.detail.tool_actions[3].trigger()
        self.wait_for(lambda: identifier in windows)
        reopened = windows[identifier]
        self.assertEqual(reopened.path.text(), str(table))
        self.assertIn('模拟工厂模式清理完成', reopened.results.toPlainText())

    def test_qt_dut_and_parameter_writer_share_project_login_draft(self):
        from PySide6.QtWidgets import QLineEdit, QMessageBox
        from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore

        identifier, dut = self._open_dut_fixture()
        writers = self.controller.parameter_writer
        context = self.controller.adapter._service.projects.opened[identifier]
        path = context.config_dir / 'sample_upgrade_settings.ini'
        previous = path.read_bytes() if path.exists() else None

        def login(dialog):
            return dialog.username.text(), dialog.password.text()

        writers.open()
        self.wait_for(lambda: identifier in writers.windows and not writers.windows[identifier].busy)
        writer = writers.windows[identifier]
        self.assertEqual(login(writer), login(dut))
        self.assertEqual(writer.password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(writer.password))
        self.assertEqual(dut.password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(dut.password))
        writer.username.setText(' shared-fixture-user ')
        self.assertEqual(dut.username.text(), ' shared-fixture-user ')
        dut.password.setText('shared-fixture-password')
        self.assertEqual(writer.password.text(), 'shared-fixture-password')
        self.assertEqual(path.read_bytes() if path.exists() else None, previous)

        dut.targets[1]['selected'].setChecked(False)
        self.dut_harness.release.clear()
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QMessageBox, 'warning') as warning:
            dut.preview('query')
            self.assertTrue(writer.username.isReadOnly())
            self.assertTrue(writer.password.isReadOnly())
            self.wait_for(lambda: warning.called or dut.active and self.dut_harness.started.is_set())
            self.assertFalse(warning.called, dut.feedback.text())
            self.assertTrue(writer.username.isReadOnly())
        self.dut_harness.release.set()
        self.wait_for(lambda: not dut.active and 'TCP 23=可达' in dut.status.toPlainText())
        self.assertFalse(writer.username.isReadOnly())
        self.assertEqual([request.username for request in self.dut_harness.calls], ['shared-fixture-user'])
        self.assertEqual([request.password for request in self.dut_harness.calls], ['shared-fixture-password'])
        writer.password.setText('saved-fixture-password')
        self.assertEqual(dut.status.toPlainText(), '')

        with patch.object(SampleUpgradeSettingsStore, 'save', side_effect=OSError('synthetic write failure')):
            QTest.mouseClick(writer.save_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not writer.busy and '保存未完成' in writer.feedback.text())
        self.assertEqual(login(writer), login(dut))
        self.assertEqual(path.read_bytes() if path.exists() else None, previous)
        QTest.mouseClick(writer.save_button, Qt.MouseButton.LeftButton)
        self.assertTrue(dut.password.isReadOnly())
        self.wait_for(lambda: not writer.busy and '已保存' in writer.feedback.text())
        saved = ('shared-fixture-user', 'saved-fixture-password')
        self.assertEqual(login(writer), saved)
        self.assertEqual(login(dut), saved)
        data = SampleUpgradeSettingsStore(path).load()
        self.assertEqual((data.parameter_initial_username, data.parameter_initial_password), saved)
        self.assertNotIn(saved[1], self.window.logs.text.toPlainText())

        writer.password.setText('discard-fixture-password')
        dut.close()
        self.wait_for(lambda: identifier not in self.controller.dut_windows)
        self.controller.open_dut()
        self.wait_for(lambda: identifier in self.controller.dut_windows)
        dut = self.controller.dut_windows[identifier]
        self.assertEqual(login(dut), login(writer))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Discard):
            writer.close()
            self.wait_for(lambda: identifier not in writers.windows)
        self.assertEqual(login(dut), saved)

        self.controller.submit('create', self.root / 'different-login', '独立凭据项目')
        self.wait_for(lambda: len(self.window.projects) == 2)
        other = next(project.project_id for project in self.window.projects if project.project_id != identifier)
        self.window.select_project(other)
        writers.open()
        self.wait_for(lambda: other in writers.windows and not writers.windows[other].busy)
        other_writer = writers.windows[other]
        self.assertNotEqual(login(other_writer), saved)
        other_writer.password.setText('other-project-password')
        self.assertEqual(login(dut), saved)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Discard):
            other_writer.close()
            self.wait_for(lambda: other not in writers.windows)

    def test_qt_full_upgrade_without_power_requires_manual_restart_acknowledgement(self):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QPlainTextEdit, QPushButton
        from line_check_assistant.config_store import ChannelConfigStore
        from test_qt_firmware_upgrade import UpgradeHarness
        _, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[identifier]
        store = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
        store.save(store.load(), '')
        workspace.projects.save(context)
        harness = UpgradeHarness()
        self.addCleanup(harness.finished.set)
        path = self.root / 'fixture-manual.bin'
        path.write_bytes(b'synthetic firmware for manual restart UI')
        handle = patch('src.services.qt_firmware_upgrade.inspect_upgrade_network', return_value=[])
        handle.start()
        self.addCleanup(handle.stop)
        self.controller.open_upgrade()
        self.wait_for(lambda: identifier in self.controller.upgrade_windows)
        dialog = self.controller.upgrade_windows[identifier]
        execution = self.controller.adapter._executions[identifier]
        execution.upgrade.observation.engine = harness.dispatch
        dialog.mode.setCurrentText('全包升级')
        dialog.transfer.setCurrentText('Tftp Put')
        dialog.firmware.setText(str(path))
        dialog.targets[1].setChecked(False)
        dialog.username.setText('fixture-upgrade-user')
        dialog.password.setText('fixture-upgrade-secret')
        dialog.save_button.click()
        self.wait_for(lambda: dialog.preview_button.isEnabled() and '已保存' in dialog.feedback.text())
        self.assertIn('手动重启', dialog.power_label.text())
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'firmware-manual-ready.png')))

        def decide(top, accepted):
            self.assertEqual(top.windowTitle(), '确认样机手动重启')
            details = top.findChild(QPlainTextEdit)
            self.assertTrue(details.isReadOnly())
            for text in ('SHA256', 'DUT07', 'COM7', '已重启，继续升级'):
                self.assertIn(text, details.toPlainText())
            self.assertNotIn('fixture-upgrade-secret', details.toPlainText())
            box = top.findChild(QDialogButtonBox)
            self.assertTrue(box.button(QDialogButtonBox.StandardButton.Cancel).isDefault())
            proceed = next(button for button in top.findChildren(QPushButton) if '继续升级' in button.text())
            self.assertFalse(proceed.autoDefault())
            if directory and not accepted:
                top.show()
                self.app.processEvents()
                self.assertTrue(top.grab().save(str(Path(directory) / 'firmware-manual-confirm.png')))
                top.close()
            return QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected

        with patch.object(QDialog, 'exec', new=lambda top: decide(top, False)):
            dialog.preview_button.click()
            self.wait_for(lambda: not dialog.busy and '已取消' in dialog.feedback.text())
        self.assertFalse(harness.calls)
        with patch.object(QDialog, 'exec', new=lambda top: decide(top, True)):
            dialog.preview_button.click()
            self.wait_for(lambda: not dialog.busy and '模拟引擎结果' in dialog.results.toPlainText())
        method, requests, _ = harness.calls[0]
        self.assertEqual(method, 'Tftp Put')
        self.assertEqual([r.power_serial_port for r in requests], [''])

    def test_qt_firmware_preview_cancel_and_safe_stop_survive_window_reopen(self):
        from PySide6.QtWidgets import QLineEdit, QMessageBox
        from src.ui.qt.showcase_components import ModuleHeader
        from test_qt_firmware_upgrade import UpgradeHarness
        _, identifier = self._configured_execution()
        harness = UpgradeHarness()
        self.addCleanup(harness.finished.set)
        handle = patch('src.services.qt_firmware_upgrade.inspect_upgrade_network', return_value=[])
        handle.start()
        self.addCleanup(handle.stop)
        path = self.root / 'fixture.bin'
        path.write_bytes(b'firmware for native GUI simulation')
        self.window.detail.tool_actions[2].trigger()
        self.wait_for(lambda: identifier in self.controller.upgrade_windows)
        execution = self.controller.adapter._executions[identifier]
        execution.upgrade.observation.engine = harness.dispatch
        dialog = self.controller.upgrade_windows[identifier]
        dialog.firmware.setText(str(path))
        dialog.mode.setCurrentText('页面升级')
        dialog.targets[1].setChecked(False)
        dialog.username.setText('fixture-upgrade-user')
        dialog.password.setText('fixture-upgrade-secret')
        self.assertEqual(dialog.password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(dialog.password))
        self.assertFalse(dialog.preview_button.isEnabled())
        QTest.mouseClick(dialog.save_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: dialog.preview_button.isEnabled() and '已保存' in dialog.feedback.text())
        self.assertFalse(harness.calls)
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            dialog.mode.setCurrentText('全包升级')
            self.app.processEvents()
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'firmware-full.png')))
            dialog.mode.setCurrentText('页面升级')
        for name, size in (('wide', (780, 680)), ('small', (510, 440))):
            dialog.resize(*size)
            self.app.processEvents()
            self.assertEqual(dialog.findChild(ModuleHeader).height(), 40)
            self.assertTrue(dialog.preview_button.isVisible())
            self.assertLessEqual(dialog.close_button.geometry().right(), dialog.width())
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / ('firmware-' + name + '.png'))))
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as question:
            QTest.mouseClick(dialog.preview_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: question.called and not dialog.busy)
        self.assertIn('SHA256', str(question.call_args))
        self.assertIn('DUT07', str(question.call_args))
        self.assertNotIn('fixture-upgrade-secret', str(question.call_args))
        self.assertFalse(harness.calls)
        harness.finished.clear()
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.preview_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: harness.entered.is_set() and not dialog.busy)
            dialog.close()
            self.wait_for(lambda: identifier not in self.controller.upgrade_windows)
            self.assertFalse(execution.idle)
            self.controller.open_upgrade()
            self.wait_for(lambda: identifier in self.controller.upgrade_windows)
            reopened = self.controller.upgrade_windows[identifier]
            self.assertEqual(reopened.username.text(), 'fixture-upgrade-user')
            self.assertTrue(reopened.stop_button.isEnabled())
            QTest.mouseClick(reopened.stop_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not reopened.busy and '停止' in reopened.feedback.text())
            self.assertFalse(execution.idle)
        harness.finished.set()
        self.wait_for(lambda: '模拟安全停止' in reopened.results.toPlainText())
        self.assertEqual(harness.calls[0][0], '页面升级')
        self.assertEqual([request.vlan for request in harness.calls[0][1]], ['vlan107'])

    def test_qt_full_upgrade_logs_are_readonly_and_close_with_engine(self):
        from PySide6.QtWidgets import QMessageBox
        from test_qt_firmware_upgrade import UpgradeHarness
        _, identifier = self._configured_execution()
        harness = UpgradeHarness()
        harness.finished.clear()
        self.addCleanup(harness.finished.set)
        handle = patch('src.services.qt_firmware_upgrade.inspect_upgrade_network', return_value=[])
        handle.start()
        self.addCleanup(handle.stop)
        path = self.root / 'fixture.bin'
        path.write_bytes(b'firmware for native GUI simulation')
        self.controller.open_serial()
        self.wait_for(lambda: identifier in self.controller.serial_windows)
        manual = self.controller.serial_windows[identifier]
        self.controller.open_upgrade()
        self.wait_for(lambda: identifier in self.controller.upgrade_windows)
        execution = self.controller.adapter._executions[identifier]
        execution.upgrade.observation.engine = harness.dispatch
        dialog = self.controller.upgrade_windows[identifier]
        dialog.mode.setCurrentText('全包升级')
        dialog.transfer.setCurrentText('Tftp Put')
        dialog.firmware.setText(str(path))
        dialog.targets[1].setChecked(False)
        dialog.username.setText('fixture-upgrade-user')
        dialog.password.setText('fixture-upgrade-secret')
        QTest.mouseClick(dialog.save_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: dialog.preview_button.isEnabled() and '已保存' in dialog.feedback.text())
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.preview_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: identifier in self.controller.job_serial_windows)
        logs = self.controller.job_serial_windows[identifier]
        self.wait_for(lambda: '原升级串口模拟输出' in logs.views['vlan107'][1].toPlainText()
                      and '原引擎已开始' in dialog.results.toPlainText())
        output = logs.views['vlan107'][1]
        self.assertTrue(output.isReadOnly())
        self.assertNotIn('fixture-secret-hidden', output.toPlainText())
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            self.assertTrue(logs.grab().save(str(Path(directory) / 'firmware-serial-observation.png')))
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'firmware-live-target.png')))
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.upgrade_windows)
        self.assertIs(self.controller.job_serial_windows[identifier], logs)
        self.assertFalse(execution.idle)
        harness.finished.set()
        self.wait_for(lambda: execution.idle and identifier not in self.controller.job_serial_windows)
        self.assertIs(self.controller.serial_windows[identifier], manual)
        self.assertFalse(harness.sessions['vlan107'].subscribers)

    def test_qt_parameter_serial_observation_waits_for_stop_and_leaves_manual_terminal(self):
        from PySide6.QtWidgets import QMessageBox
        from test_qt_parameter_writer import ParameterSerialHarness, make_table, use_serial_fallback
        _, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        use_serial_fallback(workspace, workspace.projects.opened[identifier])
        harness = ParameterSerialHarness(self.root)
        harness.release.clear()
        self.addCleanup(harness.release.set)
        table = make_table(self.root / 'synthetic-serial-parameters.xlsx')
        self.controller.open_serial()
        self.wait_for(lambda: identifier in self.controller.serial_windows)
        manual = self.controller.serial_windows[identifier]
        self.window.detail.tool_actions[3].trigger()
        self.wait_for(lambda: identifier in self.controller.parameter_writer.windows)
        dialog = self.controller.parameter_writer.windows[identifier]
        execution = self.controller.adapter._executions[identifier]
        execution.capabilities.parameters.runner = harness.run
        dialog.username.setText('fixture-parameter-user')
        dialog.password.setText('fixture-parameter-private')
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(table), '')):
            dialog._choose()
            self.wait_for(lambda: not dialog.busy and '预检通过' in dialog.results.toPlainText())
        QTest.mouseClick(dialog.save_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy and dialog.write_button.isEnabled())
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.write_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and identifier in self.controller.job_serial_windows)
            monitor = self.controller.job_serial_windows[identifier]
            self.assertIn('写参串口日志', monitor.windowTitle())
            self.assertEqual(monitor.tabs.count(), 2)
            monitor.tabs.setCurrentWidget(monitor.views['vlan107'][0])
            output = monitor.views['vlan107'][1]
            self.wait_for(lambda: 'vlan107 原写参串口模拟输出' in output.toPlainText())
            self.assertTrue(output.isReadOnly())
            self.assertNotIn('fixture-hidden-serial-write', output.toPlainText())
            directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if directory:
                self.assertTrue(monitor.grab().save(str(Path(directory) / 'parameters-serial-observation.png')))
            QTest.mouseClick(dialog.stop_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and '清理' in dialog.feedback.text())
            self.assertFalse(execution.idle)
            self.assertIs(self.controller.job_serial_windows[identifier], monitor)
        harness.release.set()
        self.wait_for(lambda: execution.idle and identifier not in self.controller.job_serial_windows)
        self.assertIs(self.controller.serial_windows[identifier], manual)
        self.assertTrue(all(not serial.subscribers for serial in harness.sessions.values()))

    def test_qt_onu_profiles_discovery_and_stop_from_project_details(self):
        from PySide6.QtWidgets import QLineEdit, QMessageBox
        from test_qt_onu_query import OnuHarness, configure_onu
        _, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        store = configure_onu(workspace, workspace.projects.opened[identifier])
        harness = OnuHarness()
        self.addCleanup(harness.finished.set)
        self.window.detail.tool_actions[4].trigger()
        windows = self.controller.onu_query.windows
        self.wait_for(lambda: identifier in windows)
        dialog = windows[identifier]
        execution = self.controller.adapter._executions[identifier]
        execution.capabilities.onu.registration_factory = harness.factory
        dialog.profile_toggle.setChecked(True)
        self.assertEqual(dialog.family.currentText(), 'C300')
        self.assertEqual(dialog.inputs['olt_ip'].text(), '192.0.2.153')
        self.assertEqual(dialog.inputs['password'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(dialog.inputs['password']))
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as confirm:
            QTest.mouseClick(dialog.buttons['unregistered'], Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and confirm.called)
        self.assertIn('gpon-olt_1/2/1', str(confirm.call_args))
        self.assertNotIn('private', str(confirm.call_args))
        self.assertFalse(harness.calls)
        self.assertTrue(dialog.profile.isVisible())
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.buttons['unregistered'], Qt.MouseButton.LeftButton)
            self.wait_for(lambda: dialog.tables['unregistered'].rowCount() == 1 and not dialog.active)
        self.assertTrue(dialog.profile.isHidden())
        table = dialog.tables['unregistered']
        self.assertEqual(table.item(0, 2).text(), 'SD-41（配置模板）')
        self.assertEqual(table.item(0, 3).text(), 'GPON（根据接口推断）')
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-discovery-C300.png')))
        dialog.profile_toggle.click()
        self.assertTrue(dialog.family.isVisible())
        dialog.family.setCurrentText('C600')
        self.assertEqual(table.rowCount(), 0)
        self.assertEqual(dialog.inputs['olt_ip'].text(), '192.0.2.156')
        self.assertEqual(dialog.inputs['source_ip'].text(), '192.0.2.60')
        dialog.scope['pon'].setValue(6)
        self.assertFalse(dialog.buttons['unregistered'].isEnabled())
        QTest.mouseClick(dialog.save_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy and dialog.buttons['unregistered'].isEnabled())
        self.assertEqual(store.load().c600_pon, 6)
        self.assertEqual(store.load().c300_pon, 1)
        page = dialog.provision
        self.assertNotIn('模板', [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())])
        dialog.tabs.setCurrentWidget(page)
        dialog.resize(565, 455)
        self.app.processEvents()
        self.assertTrue(dialog.close_button.isVisible())
        self.assertLess(dialog.close_button.geometry().right(), dialog.width())
        query = page.templates_button
        self.assertEqual(query.text(), '模板查询')
        self.assertTrue(query.isVisible())
        self.assertEqual(query.y(), page.save_button.y())
        self.assertLess(query.geometry().right(), page.save_button.x())
        self.assertGreaterEqual(query.x(), 0)
        self.assertLess(page.preview_button.geometry().right(), page.width())
        onu, dba = page.fields['onu_type'], page.fields['tcont_profile']
        onu.setEditText('Manual ONU')
        dba.setEditText('Manual DBA')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes) as confirm:
            harness.entered.clear()
            harness.finished.clear()
            QTest.mouseClick(query, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: harness.entered.is_set() and not dialog.busy and dialog.stoppable)
            self.assertFalse(query.isEnabled())
            self.assertTrue(dialog.profile.isHidden())
            dialog.profile_toggle.click()
            self.assertTrue(dialog.profile.isVisible())
            self.assertFalse(dialog.family.isEnabled())
            harness.finished.set()
            self.wait_for(lambda: not dialog.active and query.isEnabled())
            confirm.assert_called_once()
            self.assertTrue(dialog.profile.isVisible())
            self.assertIs(dialog.tabs.currentWidget(), page)
            self.assertEqual((onu.currentText(), dba.currentText()), ('Manual ONU', 'Manual DBA'))
            self.assertEqual([onu.itemText(i) for i in range(onu.count())], ['Fixture template（GPON）'])
            self.assertEqual([dba.itemText(i) for i in range(dba.count())], ['Fixture template（1G）'])
            self.assertEqual(store.load().c600_onu_type, 'Fixture-C600-Template')
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-templates-C600-small.png')))
            self.assertTrue(dialog.buttons['connection'].isVisible())
            harness.entered.clear()
            harness.finished.clear()
            QTest.mouseClick(dialog.buttons['connection'], Qt.MouseButton.LeftButton)
            self.wait_for(lambda: harness.entered.is_set() and not dialog.busy and dialog.stoppable)
            self.assertTrue(dialog.profile.isVisible())
            dialog.close()
            self.assertIs(windows[identifier], dialog)
            QTest.mouseClick(dialog.stop_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: harness.stop_seen.is_set() and not dialog.busy)
            self.assertFalse(execution.idle)
        harness.finished.set()
        self.wait_for(lambda: execution.idle and not dialog.busy and not dialog.stoppable
                      and '已停止' in dialog.feedback.text())
        self.assertTrue(dialog.profile.isVisible())
        from src.ui.qt.theme import V13_PALETTE
        self.assertEqual(dialog.feedback.state, 'stopped')
        dialog.tabs.setCurrentIndex(0)
        from PySide6.QtWidgets import QScrollArea
        from src.ui.qt.showcase_components import semantic_icon
        dialog.resize(880, 720)
        dialog.findChild(QScrollArea, 'OnuConfigurationScroll').verticalScrollBar().setValue(0)
        receipt = dict(active=False, stoppable=False, registered_job='', registered_family='',
                       discovery='', discovery_family='', action='connection', job='offline-receipt',
                       family='C600', stale=False)
        feedback = dialog.feedback
        for action, state, message, expected, color, symbol in (
            ('connection', 'succeeded', 'OLT Telnet 登录成功', 'completed', V13_PALETTE.success.text, 'check'),
            ('connection', 'failed', 'OLT Telnet 登录失败', 'error', V13_PALETTE.error.text, 'error'),
            ('save', 'unknown', '保存回执待核实', 'warning', V13_PALETTE.warning.text, 'warning'),
        ):
            dialog.apply_job(dict(receipt, action=action, state=state, message=message))
            self.app.processEvents()
            self.assertEqual(feedback.state, expected)
            self.assertIn(message, feedback.text())
            self.assertEqual(feedback.message.palette().color(feedback.message.foregroundRole()).name(), color.lower())
            self.assertTrue(feedback.status_icon.isVisible())
            self.assertFalse(feedback.status_icon.pixmap().isNull())
            self.assertEqual(feedback.status_icon.pixmap().toImage(), semantic_icon(symbol, color).pixmap(16, 16).toImage())
            self.assertLess(feedback.status_icon.geometry().right(), feedback.message.geometry().left())
            output = os.environ.get('DUTPILOT_QT_FEEDBACK_CAPTURE')
            if output and expected == 'completed':
                self.assertTrue(dialog.grab().save(str(Path(output) / 'onu-login-success.png')))
        feedback.clear()
        self.assertEqual(feedback.text(), '')
        self.assertTrue(feedback.status_icon.isHidden())
        dialog.close()
        self.wait_for(lambda: identifier not in windows)
        self.controller.onu_query.open()
        self.wait_for(lambda: identifier in windows)
        reopened = windows[identifier]
        self.assertIsNot(reopened, dialog)
        self.assertEqual(reopened.family.currentText(), 'C600')
        self.assertEqual(reopened.scope['pon'].value(), 6)
        self.assertEqual(reopened.provision.fields['services'].toPlainText(), '1,171,170')
        self.assertEqual([call[0:2] for call in harness.calls],
                         [('unregistered', 'C300'), ('templates', 'C600'), ('connection', 'C600')])

    def test_qt_onu_batch_registration_uses_readonly_preview_and_confirmed_ids(self):
        from PySide6.QtWidgets import QMessageBox
        from test_qt_onu_query import RegistrationHarness, configure_registration
        _, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        configure_registration(workspace, workspace.projects.opened[identifier])
        harness = RegistrationHarness()
        self.addCleanup(harness.finished.set)
        self.window.detail.tool_actions[4].trigger()
        windows = self.controller.onu_query.windows
        self.wait_for(lambda: identifier in windows)
        dialog = windows[identifier]
        execution = self.controller.adapter._executions[identifier]
        execution.capabilities.onu.registration_factory = harness.factory
        dialog.profile_toggle.setChecked(True)
        dialog.family.setCurrentText('C600')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.buttons['unregistered'], Qt.MouseButton.LeftButton)
            self.wait_for(lambda: len(dialog.provision.targets) == 2 and not dialog.active)
        self.assertTrue(dialog.profile.isHidden())
        dialog.profile_toggle.click()
        dialog.tabs.setCurrentWidget(dialog.provision)
        table = dialog.provision.table
        table.horizontalHeader().sectionClicked.emit(1)
        table.horizontalHeader().sectionClicked.emit(1)
        self.assertEqual(table.verticalHeader().logicalIndex(0), 1)
        for visual, value in enumerate((4, 3)):
            logical = table.verticalHeader().logicalIndex(visual)
            selected = table.cellWidget(logical, 0)
            number = table.cellWidget(logical, 3)
            self.app.processEvents()
            self.assertEqual(table.indexAt(number.geometry().center()).row(), logical)
            selected.setChecked(True)
            number.setValue(value)
        mappings = dialog.provision.fields['services']
        original = mappings.toPlainText()
        mappings.setPlainText('1,170\n6,3300,3300')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as question:
            dialog.provision.preview_button.click()
            self.wait_for(lambda: not dialog.busy and '必须包含网络侧 VLAN 600' in dialog.feedback.text())
            question.assert_not_called()
        self.assertIn('生成命令预览失败', dialog.feedback.text())
        self.assertNotIn('第 1 行', dialog.feedback.text())
        self.assertFalse(harness.probes)
        self.assertFalse(dialog.register_button.isEnabled())
        mappings.setPlainText(original)
        # A lookup can be stopped before any registration preview is available.
        harness.hold_lookup = True
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.provision.preview_button.click()
            self.wait_for(lambda: harness.lookup_entered.is_set() and dialog.stop_button.isEnabled())
            self.assertTrue(dialog.profile.isVisible())
            self.assertFalse(dialog.register_button.isEnabled())
            dialog.stop_button.click()
            self.wait_for(lambda: not dialog.active and not dialog.busy and '停止' in dialog.feedback.text())
        self.assertFalse(dialog.register_button.isEnabled())
        self.assertFalse(dialog.plan_text.toPlainText())
        harness.hold_lookup = False
        for _, _, number in dialog.provision.targets:
            number.setValue(0)
        dialog.provision.fields['onu_id'].setValue(10)
        for occupied in (10, 12):
            harness.occupied['gpon_olt-1/1/5', occupied] = f'gpon_onu-1/1/5:{occupied} CXYG-04 sn SN:GPONE42D6A58 offline'
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.provision.preview_button.click()
            self.wait_for(lambda: dialog.register_button.isEnabled() and not dialog.busy)
        self.assertIn('FIXT00000001 · gpon_olt-1/1/5 · ONU ID 11', dialog.plan_text.toPlainText())
        self.assertIn('FIXT00000002 · gpon_olt-1/1/5 · ONU ID 13', dialog.plan_text.toPlainText())
        dialog.tabs.setCurrentWidget(dialog.provision)
        for value, (_, _, number) in enumerate(dialog.provision.targets, 3):
            number.setValue(value)
        self.assertFalse(dialog.register_button.isEnabled())
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-business-targets.png')))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.provision.preview_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and dialog.register_button.isEnabled())
        self.assertTrue(dialog.plan_text.isReadOnly())
        expected = dialog.plan_text.toPlainText()
        self.assertIn('FIXT00000001 · gpon_olt-1/1/5 · ONU ID 3', expected)
        self.assertIn('FIXT00000002 · gpon_olt-1/1/5 · ONU ID 4', expected)
        self.assertNotIn('fixture-c600-private', expected)
        self.assertEqual(dialog.tabs.tabText(dialog.tabs.currentIndex()), '确认执行')
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-readonly-preview.png')))
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as answer:
            QTest.mouseClick(dialog.register_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and answer.called)
        self.assertFalse(harness.registrations)
        dialog.tabs.setCurrentWidget(dialog.provision)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.provision.preview_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and dialog.register_button.isEnabled())
        dialog.tabs.setCurrentWidget(dialog.provision)
        dialog.provision.targets[1][2].setValue(8)
        self.assertFalse(dialog.register_button.isEnabled())
        dialog.provision.targets[1][2].setValue(4)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.provision.preview_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and dialog.register_button.isEnabled())
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.register_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and not dialog.active and bool(harness.registrations))
        self.assertIn('模拟注册与回读完成', dialog.feedback.text())
        self.assertTrue(dialog.profile.isVisible())
        self.assertEqual([item.onu_id for item in harness.registrations[0][1]], [3, 4])
        self.assertFalse(dialog.register_button.isEnabled())
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Discard):
            dialog.close()
            self.wait_for(lambda: identifier not in windows)

    def test_qt_c300_cleanup_lookup_and_confirmation_reuse_original_retry(self):
        from PySide6.QtWidgets import QMessageBox
        from test_qt_onu_query import CleanupHarness, configure_registration
        _, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        configure_registration(workspace, workspace.projects.opened[identifier])
        harness = CleanupHarness()
        self.window.detail.tool_actions[4].trigger()
        windows = self.controller.onu_query.windows
        self.wait_for(lambda: identifier in windows)
        dialog = windows[identifier]
        self.controller.adapter._executions[identifier].capabilities.onu.registration_factory = harness.factory
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')

        def confirm(parent, title, summary, choices, default):
            self.assertIs(parent, dialog)
            if title == '确认注册 ONU':
                self.assertEqual(default, no)
                self.assertIn('仅删除以下候选', summary)
                self.assertIn('GPON12345678', summary)
                self.assertIn('ONU ID 3', summary)
            return yes

        with patch.object(QMessageBox, 'question', side_effect=confirm), patch.object(QMessageBox, 'exec', return_value=no):
            dialog.buttons['unregistered'].click()
            self.wait_for(lambda: len(dialog.provision.targets) == 1 and not dialog.active and not dialog.busy)
            page = dialog.provision
            dialog.tabs.setCurrentWidget(page)
            page.fields['onu_type'].setCurrentText('SD-41')
            page.targets[0][1].setChecked(True)
            page.targets[0][2].setValue(3)
            self.assertFalse(page.allow_cleanup.isChecked())
            self.assertFalse(page.cleanup_row.isVisible())
            page.allow_cleanup.setChecked(True)
            self.assertTrue(page.cleanup_row.isVisible())
            self.assertFalse(page.preview_button.isEnabled())
            dialog.profile_toggle.setChecked(True)
            page.cleanup_lookup.click()
            self.wait_for(lambda: page.cleanup_candidates.count() == 2 and not dialog.active and not dialog.busy)
            self.assertTrue(dialog.profile.isHidden())
            self.assertFalse(page.preview_button.isEnabled())
            page.cleanup_candidates.setCurrentIndex(1)
            self.assertTrue(page.preview_button.isEnabled())
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-c300-cleanup-selection.png')))
            page.preview_button.click()
            self.wait_for(lambda: dialog.register_button.isEnabled() and not dialog.busy)
            self.assertIn('gpon-onu_1/2/1:8', dialog.plan_text.toPlainText())
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-c300-cleanup-preview.png')))
            dialog.register_button.click()
            self.wait_for(lambda: '暂不保存' in dialog.feedback.text() and not dialog.active and not dialog.busy)
        self.assertEqual(harness.session.commands.count('no onu 8'), 1)
        self.assertNotIn('write', harness.session.commands)
        dialog.close()
        self.wait_for(lambda: identifier not in windows)

    def test_qt_independent_onu_confirms_without_project_and_with_another_project(self):
        from PySide6.QtWidgets import QMessageBox
        from test_qt_onu_query import SaveHarness
        tools = self.controller.independent
        identifier = 'independent-onu'
        tools.open(identifier)
        self.wait_for(lambda: identifier in tools.editors)
        editor = tools.editors[identifier]
        editor.data['settings'].update(
            c300_olt_ip='192.0.2.153', c300_source_ip='192.0.2.30',
            c300_username='fixture-c300', c300_password='fixture-c300-private',
            c600_olt_ip='192.0.2.156', c600_source_ip='192.0.2.60',
            c600_username='fixture-c600', c600_password='fixture-c600-private')
        editor.apply(False)
        self.wait_for(lambda: tools.window(identifier) is not None)
        dialog = tools.window(identifier)
        harness = SaveHarness()
        self.controller.adapter._executions[identifier].capabilities.onu.registration_factory = harness.factory
        self.assertFalse(self.window.selected_project)
        dialog.profile_toggle.setChecked(True)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as ask:
            dialog.buttons['unregistered'].click()
            self.wait_for(lambda: not dialog.busy)
            ask.assert_called_once()
            self.assertIn('192.0.2.153', ask.call_args.args[2])
            self.assertIn('已取消', dialog.feedback.text())
            self.assertFalse(harness.calls)
            self.assertTrue(dialog.profile.isVisible())
        self._check_onu_registration_save(dialog, harness, independent=True)
        self.assertNotIn(identifier, self.controller.onu_query.windows)

    def test_qt_onu_confirmation_rechecks_window_and_project(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from PySide6.QtWidgets import QMessageBox
        from src.ui.qt.onu_query_controller import OnuQueryController
        workspace = Mock(closing=False)
        controller = OnuQueryController(workspace)
        key = 'independent-onu'
        old, new = Mock(token='old'), Mock(token='new')
        controller.windows[key] = old
        payload = dict(summary='fixture', confirmation='confirmed')
        result = SimpleNamespace(identifier=1, error=None, payload=payload)
        workspace.submit.return_value = 1

        def preview(identifier, action='preview'):
            controller.submit(identifier, action, dict(token=controller.windows[identifier].token))
            workspace.submit.reset_mock()

        def reopen(*args):
            controller.windows[key] = new
            return QMessageBox.StandardButton.Yes

        for error, job in (('请求未提交', 'previous'), (None, '')):
            preview(key, 'execute')
            controller.handle_result(SimpleNamespace(identifier=1, error=error,
                payload=dict(action='unregistered', job=job)))
        old.profile_toggle.setChecked.assert_not_called()
        preview(key, 'execute')
        controller.windows[key] = new
        controller.handle_result(SimpleNamespace(identifier=1, error=None,
            payload=dict(action='unregistered', job='old-query')))
        new.profile_toggle.setChecked.assert_not_called()
        controller.windows[key] = old

        with patch.object(QMessageBox, 'question', side_effect=reopen) as ask:
            preview(key)
            controller.handle_result(result)
            ask.assert_called_once()
            workspace.submit.assert_not_called()
            preview(key, 'prepare_cleanup')
            controller.windows[key] = old
            controller.handle_result(result)
            controller.submit(key, 'confirm_registration', dict(token='new'))
            ask.assert_called_once()
            workspace.submit.assert_not_called()

        with patch('src.ui.qt.onu_query_controller.confirm_onu_delete', return_value=True) as confirm:
            preview(key, 'prepare_delete')
            controller.handle_result(result)
            confirm.assert_called_once_with(old, payload)
            workspace.submit.assert_called_once_with('onu_delete', key, dict(token='old', confirmation='confirmed'))

        def switch_project(*args):
            workspace.window.selected_project = 'other'
            return QMessageBox.StandardButton.Yes

        controller.windows['project'] = old
        workspace.window.selected_project = 'project'
        with patch.object(QMessageBox, 'question', side_effect=switch_project) as ask:
            for _ in range(2):
                preview('project')
                controller.handle_result(result)
                workspace.submit.assert_called_once_with('onu_cancel', 'project', dict(token='old'))
            ask.assert_called_once()

    def test_qt_onu_save_keeps_c300_prompt_and_c600_explicit_option(self):
        from test_qt_onu_query import SaveHarness, configure_registration
        _, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        configure_registration(workspace, workspace.projects.opened[identifier])
        harness = SaveHarness()
        self.window.detail.tool_actions[4].trigger()
        windows = self.controller.onu_query.windows
        self.wait_for(lambda: identifier in windows)
        dialog = windows[identifier]
        self.controller.adapter._executions[identifier].capabilities.onu.registration_factory = harness.factory
        self._check_onu_registration_save(dialog, harness)
        self.assertNotIn(identifier, windows)

    def _check_onu_registration_save(self, dialog, harness, *, independent=False):
        from PySide6.QtWidgets import QMessageBox
        self.addCleanup(harness.finished.set)
        self.addCleanup(harness.save_finished.set)
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        directory = None if independent else os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')

        def decline(top):
            self.assertEqual(top.windowTitle(), '保存 OLT 最新配置')
            self.assertEqual(top.defaultButton(), top.button(no))
            self.assertIn('整台 OLT', top.text())
            if directory:
                top.show()
                self.app.processEvents()
                self.assertTrue(top.grab().save(str(Path(directory) / 'onu-c300-save-confirm.png')))
                top.close()
            return no

        with patch.object(QMessageBox, 'exec', new=decline), patch.object(QMessageBox, 'question', return_value=yes):
            for family, count in (('C300', 1), ('C600', 2)):
                if independent and family == 'C600':
                    self.assertFalse(self.window.projects)
                    _, project = self._configured_execution()
                    self.assertEqual(self.window.selected_project, project)
                dialog.profile_toggle.setChecked(True)
                self.assertTrue(dialog.family.isVisible())
                dialog.family.setCurrentText(family)
                dialog.tabs.setCurrentIndex(0)
                dialog.buttons['unregistered'].click()
                self.wait_for(lambda: len(dialog.provision.targets) == count and not dialog.active and not dialog.busy)
                self.assertTrue(dialog.profile.isHidden())
                dialog.tabs.setCurrentWidget(dialog.provision)
                option = dialog.provision.write_after_success
                self.assertEqual(option.isVisible(), family == 'C600')
                self.assertFalse(option.isChecked())
                dialog.provision.targets[0][1].setChecked(True)
                if family == 'C600':
                    option.setChecked(True)
                    if directory:
                        self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-c600-save-option.png')))
                dialog.provision.preview_button.click()
                self.wait_for(lambda: dialog.register_button.isEnabled() and not dialog.busy)
                self.assertIn('另行确认' if family == 'C300' else '独立会话执行 write', dialog.plan_text.toPlainText())
                dialog.register_button.click()
                expected = '暂不保存' if family == 'C300' else '已写入启动配置'
                self.wait_for(lambda: expected in dialog.feedback.text() and not dialog.active and not dialog.busy)
                self.assertEqual(len(harness.save_calls), int(family == 'C600'))
                self.assertEqual(len(harness.registrations), count)
                if independent and family == 'C600':
                    self.assertEqual(self.window.selected_project, project)
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-c600-save-result.png')))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Discard):
            dialog.close()
            self.wait_for(lambda: dialog not in self.controller.onu_query.windows.values())

    def test_qt_onu_registered_delete_follows_confirmed_batch_and_shows_each_result(self):
        from PySide6.QtCore import QItemSelectionModel
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QMessageBox, QPlainTextEdit
        from test_qt_onu_query import DeleteHarness, configure_onu
        _, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        configure_onu(workspace, workspace.projects.opened[identifier])
        harness = DeleteHarness()
        self.window.detail.tool_actions[4].trigger()
        windows = self.controller.onu_query.windows
        self.wait_for(lambda: identifier in windows)
        dialog = windows[identifier]
        execution = self.controller.adapter._executions[identifier]
        execution.capabilities.onu.registration_factory = harness.factory
        dialog.tabs.setCurrentIndex(1)
        table = dialog.tables['registered']
        dialog.profile_toggle.setChecked(True)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            dialog.buttons['registered'].click()
            self.wait_for(lambda: table.rowCount() == 2 and not dialog.busy and not dialog.active)
        self.assertTrue(dialog.profile.isHidden())
        dialog.profile_toggle.click()
        selected = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        table.horizontalHeader().sectionClicked.emit(0)
        table.horizontalHeader().sectionClicked.emit(0)
        self.assertEqual(table.verticalHeader().logicalIndex(0), 1)
        for visual in (0, 1):
            row = table.verticalHeader().logicalIndex(visual)
            table.selectionModel().select(table.model().index(row, 0), selected)
        self.assertTrue(dialog.delete_button.isEnabled())
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')

        def confirm(confirmation, decision):
            self.assertIn('确认删除', confirmation.windowTitle())
            listing = confirmation.findChild(QPlainTextEdit)
            self.assertTrue(listing.isReadOnly())
            self.assertIn('FIXT00000003', listing.toPlainText())
            self.assertIn('FIXT00000004', listing.toPlainText())
            box = confirmation.findChild(QDialogButtonBox)
            self.assertTrue(box.button(QDialogButtonBox.StandardButton.Cancel).isDefault())
            if directory and decision == QDialog.DialogCode.Accepted:
                confirmation.show()
                self.app.processEvents()
                self.assertTrue(confirmation.grab().save(str(Path(directory) / 'onu-delete-confirm.png')))
                confirmation.close()
            return decision

        with patch.object(QDialog, 'exec', new=lambda top: confirm(top, QDialog.DialogCode.Rejected)):
            dialog.delete_button.click()
            self.wait_for(lambda: '已取消' in dialog.feedback.text() and not dialog.busy)
        self.assertFalse(harness.deleted)
        with patch.object(QDialog, 'exec', new=lambda top: confirm(top, QDialog.DialogCode.Accepted)):
            dialog.delete_button.click()
            self.wait_for(lambda: '成功 2 台' in dialog.feedback.text() and not dialog.busy and not dialog.active)
        self.assertTrue(dialog.profile.isVisible())
        self.assertEqual([item.onu_id for item in harness.deleted], [3, 4])
        self.assertEqual(table.item(0, 2).text(), '成功')
        self.assertEqual(table.item(1, 2).text(), '成功')
        self.assertFalse(dialog.delete_button.isEnabled())
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'onu-delete-results.png')))
        dialog.close()
        self.wait_for(lambda: identifier not in windows)

    def _open_dut_fixture(self):
        from qt_dut_fakes import DutHarness
        from qt_execution_fakes import configure_project
        self.dut_harness = DutHarness()
        self.controller.submit('create', self.root / 'dut-project', '模拟 DUT 配置验证项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        identifier = self.window.projects[0].project_id
        workspace = self.controller.adapter._service
        identities = configure_project(workspace, workspace.projects.opened[identifier])
        for name, effect in (
            ('src.core.network_adapter.read_adapter_identities', lambda: identities),
            ('src.services.qt_dut_configuration.run_dut_telnet_enable_batch', self.dut_harness.enable_batch),
            ('src.services.qt_dut_configuration.run_dut_status_query_batch', self.dut_harness.query_batch),
            ('serial.Serial', AssertionError('physical serial forbidden')),
            ('socket.create_connection', AssertionError('physical network forbidden')),
        ):
            handle = patch(name, side_effect=effect)
            handle.start()
            self.addCleanup(handle.stop)
        self.addCleanup(self.dut_harness.release.set)
        self.controller.submit('refresh')
        self.wait_for(lambda: '已选 2' in self.window.projects[0].channel_text)
        self.window.select_project(identifier)
        self.controller._sync_actions()
        self.window.detail.tool_actions[6].trigger()
        self.wait_for(lambda: identifier in self.controller.dut_windows)
        dialog = self.controller.dut_windows[identifier]
        dialog.username.setText('fixture-user')
        dialog.password.setText('fixture-private-password')
        return identifier, dialog

    def _open_management_fixture(self):
        from qt_voice_tr069_fakes import ManagementHarness
        identifier, dialog = self._open_dut_fixture()
        self.management = ManagementHarness()
        for name, handler in (('run_dut_status_query_batch', self.management.query_batch),
                              ('run_dut_advanced_config_batch', self.management.configure_batch)):
            handle = patch('src.services.qt_dut_configuration.' + name, side_effect=handler)
            handle.start()
            self.addCleanup(handle.stop)
        self.addCleanup(self.management.release_inform.set)
        return identifier, dialog

    def _dut_status_geometry(self, dialog):
        from PySide6.QtCore import QRect

        def bounds(widget):
            self.assertTrue(widget.isVisible())
            area = QRect(widget.mapTo(dialog, QPoint(0, 0)), widget.size())
            self.assertTrue(dialog.rect().contains(area), (dialog.feature, widget, area))
            return area

        page = bounds(dialog.page_scroll)
        handle = bounds(dialog.status_splitter.handle(1))
        status = bounds(dialog.status)
        feedback = bounds(dialog.feedback)
        self.assertIs(dialog.childAt(handle.center()), dialog.status_splitter.handle(1))
        self.assertTrue(dialog.status.isReadOnly())
        self.assertLess(page.bottom(), handle.top())
        self.assertLess(handle.bottom(), status.top())
        self.assertLess(status.bottom(), feedback.top())
        for button in (dialog.query_button, dialog.enable_button, dialog.stop_button, dialog.close_button):
            self.assertLess(feedback.bottom(), bounds(button).top())
        return handle, status

    def _assert_dut_status_pinned(self, dialog):
        page = dialog.page_scroll.verticalScrollBar()
        targets = dialog.scroll.verticalScrollBar()
        page.setValue(0)
        targets.setValue(0)
        self.wait_for(lambda: not dialog._status_layout_timer.isActive())
        initial = self._dut_status_geometry(dialog)
        for bar in (page, targets):
            self.assertGreater(bar.maximum(), 0, dialog.feature)
            bar.setValue(bar.maximum())
            self.app.processEvents()
            self.assertEqual(bar.value(), bar.maximum())
            self.assertEqual(self._dut_status_geometry(dialog), initial)
        if dialog.feature in ('voice', 'tr069'):
            # These query fixtures return multiple lines for each of two DUTs.
            details = dialog.status.verticalScrollBar()
            self.assertGreater(details.maximum(), 0)
            details.setValue(details.maximum())
            self.app.processEvents()
            self.assertEqual(details.value(), details.maximum())
            self.assertEqual((page.value(), targets.value()), (page.maximum(), targets.maximum()))
            self.assertEqual(self._dut_status_geometry(dialog), initial)

    def _capture_management_layout(self, dialog, panel):
        self.assertTrue(dialog.form_card.isHidden(), dialog.feature)
        dialog.profile_toggle.setChecked(True)
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for scenario, width, height, columns in (('wide', 1000, 740, 2), ('small', 560, 460, 1)):
            dialog.resize(width, height)
            self.wait_for(lambda: panel.form.columns == columns and panel.height() >= panel.minimumSizeHint().height())
            dialog.page_scroll.verticalScrollBar().setValue(0)
            self.app.processEvents()
            self.assertEqual((dialog.width(), dialog.height()), (width, height))
            self.assertEqual(dialog.page_scroll.horizontalScrollBar().maximum(), 0)
            boxes = []
            for row in panel.form.rows:
                box = row['group'].geometry()
                self.assertTrue(row['group'].rect().contains(row['field'].geometry()))
                self.assertFalse(any(box.intersects(other) for other in boxes))
                boxes.append(box)
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory)/f'dut-{panel.feature}-{scenario}.png')))
            if scenario == 'small':
                self._assert_dut_status_pinned(dialog)
                if directory:
                    self.assertTrue(dialog.grab().save(str(Path(directory)/f'dut-{panel.feature}-small-status.png')))

    def test_qt_dut_management_clear_keeps_line_slots_and_supported_fields(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_management_fixture()
        voice = dialog.voice_tr069_panels['voice']
        tr069 = dialog.voice_tr069_panels['tr069']
        voice.inputs['line_index'].setText('2')
        for key, panel in (('voice', voice), ('tr069', tr069)):
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index(key))
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
                QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: panel.query_id and not dialog.active and not dialog.busy)
            ticket = panel.query_id
            if key == 'voice':
                QTest.keyClick(voice.codecs[1], Qt.Key.Key_Delete)
                self.assertEqual(voice.settings()['codecs'], ['G.729', '', 'G.729', 'G.729', 'G.729'])
            else:
                self.assertFalse(tr069.inputs['certificate_enabled'].isEnabled())
            menu = panel.create_page_menu()
            self.assertEqual([action.text() for action in menu.actions()], ['清空本页配置'])
            menu.actions()[0].trigger()
            menu.deleteLater()
            self.assertEqual(panel.query_id, ticket)
            if key == 'voice':
                self.assertEqual(voice.settings(), {'line_index':'2'})
                voice.codecs[3].setCurrentText('G.729')
            else:
                self.assertEqual(tr069.settings(), {'manual_inform':False})
                self.assertFalse(tr069.inputs['certificate_enabled'].isEnabled())
                tr069.inputs['acs_url'].setText('https://acs.example.test/new')
                self.assertEqual(tr069.settings(), {'manual_inform':False, 'acs_url':'https://acs.example.test/new'})
        self.assertEqual(voice.settings(), {'line_index':'2', 'codecs':['', '', '', 'G.729', '']})
        self.assertFalse(any(c[0] in ('call', 'set') for client in self.management.clients for c in client.calls))
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_voice_preserves_queried_line_and_original_ordered_codec_write(self):
        from PySide6.QtWidgets import QMessageBox, QLineEdit
        identifier, dialog = self._open_management_fixture()
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('voice'))
        panel = dialog.voice_tr069_panels['voice']
        panel.inputs['line_index'].setText('2')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: bool(panel.query_id) and not dialog.active and not dialog.busy)
        self.assertEqual(panel.line_index, '2')
        self.assertEqual(panel.inputs['sip_mode'].currentText(), 'IMSSIP')
        self.assertEqual([panel.inputs['sip_mode'].itemText(i) for i in range(panel.inputs['sip_mode'].count())],
                         ['', 'IMSSIP'])
        self.assertEqual([field.currentText() for field in panel.codecs], ['G.729'] * 5)
        self.assertEqual(panel.inputs['auth_password'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(panel.inputs['auth_password']))
        self.assertNotIn('fixture-quoted-voice', dialog.status.toPlainText())
        self.assertNotIn('fixture-quoted-voice', self.window.logs.text.toPlainText())
        self._capture_management_layout(dialog, panel)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: question.called and not dialog.busy)
        self.assertFalse(any(c[0]=='set' for client in self.management.clients for c in client.calls))
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: len(self.management.clients)==4 and not dialog.active and not dialog.busy)
        self.assertTrue(dialog.form_card.isHidden())
        for client in self.management.clients[2:]:
            call = next(c for c in client.calls if c[0]=='call')
            self.assertEqual([c['value'] for c in call[4]['paths']], ['G.729'] * 5)
            self.assertTrue(any(c[0]=='set' and c[2].endswith('SIP.Client.2.') for c in client.calls))
        self.assertFalse(panel.query_id)
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_tr069_capability_fields_keep_manual_action_separate_from_query(self):
        from PySide6.QtWidgets import QMessageBox, QLineEdit
        identifier, dialog = self._open_management_fixture()
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('tr069'))
        panel = dialog.voice_tr069_panels['tr069']
        manual = panel.inputs['manual_inform']
        manual.setChecked(True)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: bool(panel.query_id) and not dialog.active and not dialog.busy)
        self.assertFalse(manual.isEnabled())
        self.assertFalse(manual.isChecked())
        self.assertFalse(panel.inputs['certificate_enabled'].isEnabled())
        self.assertIn('周期 Inform：未报告', dialog.status.toPlainText())
        self.assertIn('间隔未报告', dialog.status.toPlainText())
        self.assertEqual(panel.inputs['acs_password'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(panel.inputs['acs_password']))
        self.assertIsNotNone(password_eye(panel.inputs['connection_request_password']))
        self.assertNotIn('fixture-acs-query-private', self.window.logs.text.toPlainText())
        self._capture_management_layout(dialog, panel)
        dialog.targets[1]['selected'].setChecked(False)
        self.assertFalse(panel.query_id)
        self.assertTrue(manual.isEnabled())
        self.management.reported_fields['X_SDMC_ManualInformStage'] = '3_finish_inform'
        manual.setChecked(True)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: bool(panel.query_id) and not dialog.active and not dialog.busy)
        self.assertTrue(manual.isEnabled())
        self.assertTrue(manual.isChecked())
        self.assertFalse(any(c[0]=='call' for client in self.management.clients for c in client.calls))
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('voice'))
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('tr069'))
        self.assertTrue(manual.isChecked())
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def _open_wifi_fixture(self):
        from qt_wifi_fakes import WifiHarness
        identifier, dialog = self._open_dut_fixture()
        self.wifi_harness = WifiHarness()
        for target, handler in (
            ('src.services.qt_dut_configuration.run_dut_status_query_batch', self.wifi_harness.query_batch),
            ('src.services.qt_dut_configuration.run_dut_advanced_config_batch', self.wifi_harness.configure_batch)):
            handle = patch(target, side_effect=handler)
            handle.start(); self.addCleanup(handle.stop)
        self.addCleanup(self.wifi_harness.release.set)
        self.addCleanup(self.wifi_harness.release_settle.set)
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_2g'))
        self.app.processEvents()
        return identifier, dialog

    def _assert_wifi_layout(self, dialog, panel):
        from PySide6.QtWidgets import QComboBox
        self.assertTrue(dialog.form_card.isHidden(), dialog.feature)
        dialog.profile_toggle.setChecked(True)
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for title, width, height in (('wide', 1000, 740), ('small', 560, 460)):
            dialog.resize(width, height)
            expected_columns = 2 if title == 'wide' else 1
            # Resizing the scroll viewport and then reflowing its child
            # posts another layout request. Capture after both settle.
            self.wait_for(lambda: panel.form.columns == expected_columns
                and panel.height() >= panel.minimumSizeHint().height())
            dialog.page_scroll.verticalScrollBar().setValue(0)
            self.app.processEvents()
            self.assertEqual((dialog.width(), dialog.height()), (width, height))
            self.assertEqual(dialog.page_scroll.horizontalScrollBar().maximum(), 0)
            boxes = []
            for row in panel.form.rows:
                if row['visible']:
                    self.assertTrue(row['group'].rect().contains(row['field'].geometry()), 'WiFi row clips a field')
                    geometry = row['group'].geometry()
                    self.assertFalse(any(geometry.intersects(box) for box in boxes), 'WiFi rows overlap')
                    boxes.append(geometry)
                    field = row['field']
                    if isinstance(field, QComboBox) and field.lineEdit() is not None:
                        self.assertTrue(field.rect().contains(field.lineEdit().geometry()), 'WiFi selector clips its text editor')
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory)/('dut-'+panel.feature+'-'+title+'.png'))))
            if title == 'small':
                self._assert_dut_status_pinned(dialog)
                if directory:
                    self.assertTrue(dialog.grab().save(str(Path(directory)/('dut-'+panel.feature+'-small-status.png'))))

    def test_qt_dut_blank_forms_and_selective_write(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_wifi_fixture()
        for key, panel in {**dialog.wifi_panels, **dialog.voice_tr069_panels}.items():
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index(key))
            if key in dialog.wifi_panels:
                expected = dict(band=panel.band, ssid_index='1')
                self.assertFalse(panel.inputs['ssid_increment'].isChecked())
                self.assertEqual(panel.inputs['enabled'].currentText(), '')
            elif key == 'voice':
                expected = dict(line_index='1')
                self.assertTrue(all(widget.currentText() == '' for widget in panel.codecs))
            else:
                expected = dict(manual_inform=False)
            self.assertEqual(panel.settings(), expected)
            if key != 'wifi_6g':
                with patch.object(QMessageBox, 'question') as question:
                    QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
                    question.assert_not_called()
                self.assertIn('请至少填写一项', dialog.feedback.text())
            else:
                self.assertFalse(dialog.enable_button.isEnabled())
        self.assertFalse(self.wifi_harness.calls)
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_2g'))
        panel = dialog.wifi_panels['wifi_2g']
        other = dialog.wifi_panels['wifi_5g']
        panel.inputs['ssid_index'].setCurrentText('2')
        panel.inputs['dual_band_enabled'].setCurrentText('开启')
        self.assertIsNone(other.inputs['dual_band_enabled'].currentData())
        panel.inputs['ssid_index'].setCurrentText('1')
        self.assertIsNone(panel.inputs['dual_band_enabled'].currentData())
        QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
        dialog.apply_snapshot(dialog._last_snapshot)
        self.assertIn('请至少填写一项', dialog.feedback.text())
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: panel.query_id and not dialog.active and not dialog.busy)
        ticket = panel.query_id
        status = dialog.status.toPlainText()
        self.assertIn('Old_2G', status)
        self.assertEqual(dialog.wifi_panels['wifi_5g'].inputs['dual_band_enabled'].currentText(), '')
        self.assertEqual(panel.text('operating_mode'), 'b,g,n,ax')
        QTest.keyClick(panel.inputs['operating_mode'], Qt.Key.Key_Delete)
        self.assertEqual(panel.text('channel_bandwidth'), '20/40MHz')
        self.assertNotIn('operating_mode', panel.settings())
        panel.inputs['password'].clear()
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_5g'))
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_2g'))
        self.assertEqual(panel.text('operating_mode'), '')
        self.assertEqual(panel.text('password'), '')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: question.called and not dialog.busy)
            self.assertNotIn('协议=', question.call_args.args[2])
        self.assertEqual(panel.text('operating_mode'), '')
        menu = panel.create_page_menu(panel.inputs['ssid'])
        self.assertGreater(len(menu.actions()), 1)
        next(action for action in menu.actions() if action.text() == '清空本页配置').trigger()
        menu.deleteLater()
        self.controller._dut_submit(identifier, 'poll', dict(token=dialog.token))
        self.wait_for(lambda: not self.controller._dut_requests)
        self.assertEqual(panel.query_id, ticket)
        self.assertEqual(dialog.status.toPlainText(), status)
        self.assertEqual(panel.settings(), dict(band='2.4G', ssid_index='1'))
        self.assertEqual(panel.inputs['channel'].findText('13'), -1)
        panel.inputs['enabled'].setCurrentText('关闭')
        self.assertIs(panel.settings()['enabled'], False)
        QTest.keyClick(panel.inputs['enabled'], Qt.Key.Key_Delete)
        panel.inputs['channel'].setCurrentText('6')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: self.wifi_harness.events and not dialog.active and not dialog.busy)
        self.assertIn('信道=6', question.call_args.args[2])
        self.assertEqual(dialog._last_snapshot['state'], 'succeeded')
        for state in self.wifi_harness.states.values():
            self.assertEqual([c[4]['paths'] for c in state.calls if c[0] == 'call'],
                             [[dict(addr='Device.WiFi.Radio.31.', obj_path={'X_SDMC_ChannelEnabled':'6'})]])
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_wifi_actual_caps_dual_sync_password_and_responsive_forms(self):
        from PySide6.QtWidgets import QMessageBox, QLineEdit
        identifier, dialog = self._open_wifi_fixture()
        for feature, password, channel, unsupported in (('wifi_2g', 'password2g', '6', '13'),
                                                        ('wifi_5g', 'password5g', '36', '165')):
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index(feature))
            panel = dialog.wifi_panels[feature]
            self.assertTrue(panel.isVisible())
            with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes), \
                    patch('PySide6.QtWidgets.QMessageBox.warning') as blocked:
                QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: blocked.called or bool(panel.query_id) and not dialog.active and not dialog.busy)
                self.assertFalse(blocked.called, str(blocked.call_args))
            self.assertEqual(panel.text('password'), password)
            self.assertEqual(panel.inputs['password'].echoMode(), QLineEdit.EchoMode.Password)
            self.assertIsNotNone(password_eye(panel.inputs['password']))
            self.assertNotIn(panel.text('password'), self.window.logs.text.toPlainText())
            self.assertNotIn(panel.text('password'), dialog.status.toPlainText())
            channels = [panel.inputs['channel'].itemText(i) for i in range(panel.inputs['channel'].count())]
            self.assertIn(channel, channels)
            self.assertNotIn(unsupported, channels)
            panel.inputs['dual_band_enabled'].setCurrentText('开启')
            for band in ('wifi_2g', 'wifi_5g'):
                self.assertIs(dialog.wifi_panels[band].inputs['dual_band_enabled'].currentData(), True)
            self._assert_wifi_layout(dialog, panel)
            panel.inputs['security_mode'].setCurrentText('None')
            self.assertFalse(panel.inputs['password'].isVisible())
            self.assertEqual(panel.text('password'), password)
            panel.inputs['security_mode'].setCurrentText('WPA2-Personal')
            panel.inputs['ssid_index'].setCurrentText('2')
            self.assertFalse(panel.query_id)
            self.controller._dut_submit(identifier, 'poll', dict(token=dialog.token))
            self.wait_for(lambda: not self.controller._dut_requests)
            self.assertFalse(panel.query_id)
            # Restore the same SSID on both pages before the next sync assertion.
            # Different-index isolation is covered by test_qt_dut_blank_forms_and_selective_write.
            panel.inputs['ssid_index'].setCurrentText('1')
            self.assertFalse(panel.query_id)
            dialog.resize(1000, 740)
        self.assertFalse([e for e in self.wifi_harness.events if e[0] in ('apply', 'configure')])
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_wifi_common_choices_for_different_targets(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_wifi_fixture()
        first, second = (self.wifi_harness.state(name) for name in ('通道 1', '通道 7'))
        second.ssids['Device.WiFi.SSID.11.']['SSID'] = 'Other_2G'
        transition = 'WPA3-Personal-Transition'
        for state, current in ((first, 'WPA3-Personal'), (second, transition)):
            state.aps['Device.WiFi.AccessPoint.21.']['Security'].update(
                ModeEnabled=current, ModesSupported='WPA3-Personal,' + transition)
            state.radios['Device.WiFi.Radio.31.'].update(
                OperatingStandards='b,g,n,ax,be', TransmitPowerSupported='20,40,60,100',
                X_SDMC_ModeBWMap={'list': [
                    {'standard': 'b,g,n', 'bw': '20MHz'},
                    {'standard': 'b,g,n,ax,be', 'bw': '40MHz,20/40MHz'},
                ]})
            state.radios['Device.WiFi.Radio.32.']['X_SDMC_TransmitPowerSupported'] = '80,100'

        def query(feature):
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index(feature))
            previous = dialog._last_snapshot['job_id']
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
                QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: dialog._last_snapshot['job_id'] != previous
                              and not dialog.active and not dialog.busy)
            self.assertEqual(dialog._last_snapshot['state'], 'succeeded')
            return dialog.wifi_panels[feature]

        def choices(panel, key):
            combo = panel.inputs[key]
            self.assertEqual(combo.itemText(0), '')
            return {combo.itemText(i) for i in range(1, combo.count())}

        dialog.wifi_panels['wifi_2g'].inputs['ssid'].setText('Batch_01')
        panel = query('wifi_2g')
        fields = panel.inputs
        self.assertEqual(panel.text('ssid'), '')
        self.assertEqual(panel.text('channel'), 'auto')
        status = dialog.status.toPlainText()
        self.assertIn('Old_2G', status)
        self.assertIn('Other_2G', status)
        self.assertRegex(status, r'WPA3-Personal(?!-Transition)')
        self.assertIn(transition, status)
        self.assertNotIn('password2g', status)
        self.assertEqual(choices(panel, 'operating_mode'), {'b,g,n', 'b,g,n,ax,be'})
        self.assertEqual(choices(panel, 'security_mode'), {'WPA3-Personal', transition})
        self.assertEqual(panel.text('operating_mode'), 'b,g,n,ax,be')
        self.assertEqual(panel.text('security_mode'), '')
        fields['operating_mode'].setCurrentText('b,g,n,ax,be')
        self.assertEqual(choices(panel, 'channel_bandwidth'), {'40MHz', '20/40MHz'})
        fields['channel_bandwidth'].setCurrentText('40MHz')
        query('wifi_2g')
        self.assertEqual(panel.text('operating_mode'), 'b,g,n,ax,be')
        self.assertEqual(panel.text('channel_bandwidth'), '20/40MHz')
        fields['operating_mode'].setCurrentText('b,g,n')
        self.assertEqual(choices(panel, 'channel_bandwidth'), {'20MHz'})
        self.assertEqual(panel.text('channel_bandwidth'), '')
        fields['channel_bandwidth'].setCurrentText('20MHz')
        fields['security_mode'].setCurrentText(transition)
        self.assertEqual(choices(panel, 'transmit_power'), {'20', '40', '60', '100'})
        fields['dual_band_enabled'].setCurrentText('开启')
        self.assertEqual(choices(panel, 'security_mode'), {transition})
        self.assertEqual(choices(panel, 'transmit_power'), {'100'})
        self.assertEqual(choices(panel, 'peer_operating_mode'), {'a,n,ac,ax'})
        fields['dual_band_enabled'].setCurrentText('关闭')
        self.assertEqual(panel.text('security_mode'), transition)
        self.assertTrue(dialog.enable_button.isEnabled())

        other = query('wifi_5g')
        self.assertEqual(choices(other, 'operating_mode'), {'a,n,ac,ax'})
        self.assertEqual(choices(other, 'security_mode'), {'None', 'WPA2-Personal', transition})
        second.aps['Device.WiFi.AccessPoint.21.']['Security'].update(
            ModeEnabled='WPA2-Personal', ModesSupported='WPA2-Personal')
        query('wifi_2g')
        self.assertFalse(choices(panel, 'security_mode'))
        self.assertFalse(fields['security_mode'].isEnabled())
        self.assertTrue(dialog.enable_button.isEnabled())  # unrelated fields still editable
        fields['ssid_index'].setCurrentText('2')
        fields['ssid_index'].setCurrentText('1')
        self.assertFalse(panel.query_id)
        self.assertEqual(panel.settings(), dict(band='2.4G', ssid_index='1'))
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertTrue(dialog.query_button.isEnabled())
        dialog.targets[7]['selected'].setChecked(False)
        self.assertFalse(panel.query_id)
        self.assertFalse(other.query_id)
        self.assertNotIn('b,g,n,ax,be', choices(panel, 'operating_mode'))
        query('wifi_2g')
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertEqual(panel.text('ssid'), 'Old_2G')
        self.assertEqual(panel.text('operating_mode'), 'b,g,n,ax,be')
        first.aps['Device.WiFi.AccessPoint.22.']['Security']['ModesSupported'] = 'WPA2-Personal'
        query('wifi_2g')
        fields['dual_band_enabled'].setCurrentText('开启')
        self.assertFalse(choices(panel, 'security_mode'))
        self.assertFalse(fields['security_mode'].isEnabled())
        fields['dual_band_enabled'].setCurrentText('关闭')
        self.assertEqual(choices(panel, 'security_mode'), {'WPA3-Personal', transition})
        self.assertTrue(dialog.enable_button.isEnabled())
        dialog.username.setText('changed-fixture-user')
        self.assertFalse(panel.query_id)
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertEqual(panel.settings(), dict(band='2.4G', ssid_index='1'))
        self.assertIn('WPA2-Personal', choices(panel, 'security_mode'))
        self.assertFalse(self.wifi_harness.events)
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def _check_wifi_slots_popup(self, dialog, selector, filename):
        dialog.activateWindow()
        selector.setFocus()
        self.app.processEvents()
        self.assertTrue(selector.isEnabled() and selector.isVisible())
        selector.showPopup()
        try:
            self.assertTrue(QTest.qWaitForWindowExposed(selector.view().window(), 2000))
            self.assertTrue(selector.view().isVisible())
            directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if directory:
                self.assertTrue(selector.view().grab().save(str(Path(directory) / filename)))
        finally:
            selector.hidePopup()

    def test_qt_wifi_dual_radio_conflicts_slots_and_cross_tab_invalidation(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_wifi_fixture()
        dialog.resize(1000, 740)
        dialog.targets[7]['selected'].setChecked(False)
        device = self.wifi_harness.dual_fixture('通道 1')
        device.radios['Device.WiFi.Radio.31.']['TransmitPowerSupported'] = '20,40,60,75,80,100'
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')

        def query(feature):
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index(feature))
            panel = dialog.wifi_panels[feature]
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
                QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: panel.query_id and not dialog.active and not dialog.busy)
            self.assertEqual(dialog._last_snapshot['state'], 'succeeded')
            self.assertEqual(panel.text('channel'), 'auto')
            return panel

        def capture(panel, name):
            self.wait_for(lambda: panel.form.columns == 2 and panel.height() >= panel.minimumSizeHint().height())
            dialog.page_scroll.ensureWidgetVisible(panel.feedback)
            self.app.processEvents()
            self.assertEqual(dialog.page_scroll.horizontalScrollBar().maximum(), 0)
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / f'dut-dual-{name}.png')))

        def conflict(panel, prefix, name):
            channel = panel.inputs[prefix + 'channel']
            width = panel.inputs[prefix + 'channel_bandwidth']
            self.assertEqual(width.currentText(), '160MHz')
            self.assertEqual(channel.findText('149'), -1)
            width.setCurrentText('80MHz')
            self.assertEqual(channel.findText('165'), -1)
            channel.setCurrentText('149')
            self.assertTrue(dialog.enable_button.isEnabled())
            width.setCurrentText('160MHz')
            self.assertEqual(channel.currentText(), '149')
            self.assertEqual(width.currentText(), '160MHz')
            for value in ('5G', '149', '160MHz', '冲突'):
                self.assertIn(value, panel.feedback.text())
            self.assertFalse(dialog.enable_button.isEnabled())
            self.assertTrue(dialog.query_button.isEnabled() and width.isEnabled() and channel.isEnabled())
            capture(panel, name)
            return channel, width

        five = query('wifi_5g')
        for value in ('信道 auto（实际 36）', '带宽 160MHz（实际 160MHz）', '信道利用率 34%', 'AP Up', 'AES'):
            self.assertIn(value, dialog.status.toPlainText())
        selector = five.inputs['ssid_index']
        self.assertEqual([selector.itemText(i) for i in range(selector.count())], ['1', '2', '3'])
        guest = selector.itemData(1, Qt.ItemDataRole.ToolTipRole)
        self.assertIn('访客', guest)
        self.assertIn('关闭', guest)
        self.assertIn('Club WiFi', selector.itemData(2, Qt.ItemDataRole.ToolTipRole))
        capture(five, '5g-current')
        self._check_wifi_slots_popup(dialog, selector, 'dut-dual-slots.png')
        selector.setCurrentText('3')
        query('wifi_5g')
        five.inputs['dual_band_enabled'].setCurrentText('开启')
        self.assertEqual(selector.currentText(), '3')
        self.assertIn('共同索引', five.feedback.text())
        self.assertFalse(dialog.enable_button.isEnabled())
        five.inputs['dual_band_enabled'].setCurrentText('关闭')
        selector.setCurrentText('1')
        self.assertFalse(five.query_id)
        five.inputs['dual_band_enabled'].setCurrentText('开启')
        self.assertTrue(dialog.enable_button.isEnabled())
        # OWE on just one AP must not expose or re-send a cached key on dual selection.
        security = device.aps['Device.WiFi.AccessPoint.21.']['Security']
        security['ModesSupported'] = 'WPA2-Personal'
        query('wifi_5g')
        five.inputs['security_mode'].setCurrentText('OWE')
        self.assertTrue(five.text('password'))
        five.inputs['dual_band_enabled'].setCurrentText('开启')
        self.assertNotIn('password', five.settings())
        self.assertFalse(five.text('password'))
        security['ModesSupported'] = 'WPA2-Personal,OWE'
        query('wifi_5g')
        channel, width = conflict(five, '', '5g-conflict')
        channel.setCurrentText('36')
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertEqual(channel.findText('149'), -1)
        five.inputs['dual_band_enabled'].setCurrentText('开启')
        self.assertEqual([selector.itemText(i) for i in range(selector.count())], ['1', '2'])
        five.inputs['dual_band_enabled'].setCurrentText('关闭')
        self.assertEqual(selector.count(), 3)
        five.inputs['security_mode'].setCurrentText('OWE')
        self.assertFalse(five.inputs['password'].isVisible())
        self.assertNotIn('password', five.settings())
        five.inputs['security_mode'].setCurrentText('WPA2-Personal')
        self.assertEqual(five.text('password'), 'password5g')
        five.inputs['ssid'].setText('Draft_05_09')
        five.inputs['ssid_increment'].setChecked(True)
        five.inputs['ssid_increment_segment'].setCurrentIndex(1)
        self.assertEqual(five.inputs['ssid_increment_segment'].currentData(), 2)
        five.inputs['transmit_power'].setCurrentText('75')

        two = query('wifi_2g')
        self.assertEqual(two.text('channel_bandwidth'), '20/40MHz')
        for value in ('信道 auto（实际 8）', '带宽 20/40MHz（实际 20MHz）', '信道利用率 76%'):
            self.assertIn(value, dialog.status.toPlainText())
        dual = two.inputs['dual_band_enabled']
        dual.setCurrentText('开启')
        channel, width = conflict(two, 'peer_', 'peer-conflict')
        width.setCurrentText('80MHz')
        self.assertEqual(channel.currentText(), '149')
        self.assertTrue(dialog.enable_button.isEnabled())
        width.setCurrentText('160MHz')
        self.assertFalse(dialog.enable_button.isEnabled())
        dual.setCurrentText('关闭')
        self.assertFalse(channel.isVisible())
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertNotIn('peer_radio', two.settings())
        two.clear_page()
        self.assertTrue(dialog.enable_button.isEnabled())
        dual.setCurrentText('开启')
        two.inputs['security_mode'].setCurrentText('OWE')
        self.assertFalse(two.inputs['password'].isVisible())
        self.assertTrue(two.query_id and five.query_id)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: self.wifi_harness.events and not dialog.active and not dialog.busy)
        self.assertIn('OWE', question.call_args.args[2])
        self.assertEqual(dialog._last_snapshot['state'], 'succeeded')
        writes = [c[4]['paths'] for c in device.calls if c[0] == 'call']
        self.assertEqual(len(writes), 1)
        self.assertEqual({item['addr']: item['obj_path'] for item in writes[0]}, {
            'Device.WiFi.': {'X_SDMC_DualBandEnable': '1,0'},
            'Device.WiFi.AccessPoint.21.Security.': {'ModeEnabled': 'OWE'},
            'Device.WiFi.AccessPoint.22.Security.': {'ModeEnabled': 'OWE'},
        })
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_5g'))
        self.assertFalse(two.query_id)
        self.assertFalse(five.query_id)
        self.assertEqual(five.text('ssid'), 'Draft_05_09')
        self.assertEqual(five.inputs['ssid_increment_segment'].currentData(), 2)
        self.assertEqual(five.text('transmit_power'), '75')
        self.assertIn('75', five.feedback.text())
        self.assertFalse(dialog.enable_button.isEnabled())
        five.inputs['transmit_power'].setCurrentIndex(0)
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertEqual(five.text('password'), '')
        self.assertNotIn('Old_5G', dialog.status.toPlainText())
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_wifi_direct_write_rechecks_each_radio_and_keeps_other_draft(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_wifi_fixture()
        blocked = self.wifi_harness.dual_fixture('通道 1')
        allowed = self.wifi_harness.dual_fixture('通道 7')
        allowed.radios['Device.WiFi.Radio.32.']['X_SDMC_ChanBWMap']['160MHz'].append(149)
        two = dialog.wifi_panels['wifi_2g']
        two.inputs['ssid'].setText('Independent_2G')
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_5g'))
        five = dialog.wifi_panels['wifi_5g']
        five.inputs['channel'].setCurrentText('149')
        five.inputs['channel_bandwidth'].setCurrentText('160MHz')
        self.assertFalse(five.query_id)
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertFalse(blocked.calls or allowed.calls)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: self.wifi_harness.events and not dialog.active and not dialog.busy)
        rows = {row['number']: row for row in dialog._last_snapshot['rows']}
        self.assertFalse(rows[1]['ok'])
        self.assertTrue(rows[7]['ok'])
        self.assertIn('149', rows[1]['message'])
        self.assertIn('160MHz', rows[1]['message'])
        self.assertFalse(any(c[0] == 'call' for c in blocked.calls))
        self.assertEqual([c[4]['paths'] for c in allowed.calls if c[0] == 'call'], [[{
            'addr': 'Device.WiFi.Radio.32.',
            'obj_path': {'X_SDMC_ChannelEnabled': '149', 'OperatingChannelBandwidth': '160MHz'},
        }]])
        self.assertEqual(two.settings(), dict(band='2.4G', ssid_index='1', ssid='Independent_2G'))
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def _query_wifi_6g(self, dialog):
        from PySide6.QtWidgets import QMessageBox
        self.assertTrue(dialog.query_button.isEnabled())
        previous = dialog._last_snapshot['job_id']
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as question:
            QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: dialog._last_snapshot['job_id'] != previous and not dialog.active and not dialog.busy)
        self.assertIn('6G WiFi', question.call_args.args[2])
        self.assertFalse(self.wifi_harness.events)

    def test_qt_wifi_6g_query_then_increment_isolated_from_dual_band(self):
        from PySide6.QtWidgets import QLineEdit, QMessageBox
        identifier, dialog = self._open_wifi_fixture()
        self.assertEqual([dialog.tabs.tabText(i) for i in range(dialog.tabs.count())],
                         ['Telnet', 'WAN', '2.4G WiFi', '5G WiFi', '6G WiFi', '语音', 'TR069'])
        dual = [dialog.wifi_panels[key].inputs['dual_band_enabled'] for key in ('wifi_2g', 'wifi_5g')]
        dual[0].setCurrentText('开启')
        tab = DUT_STATUS_FEATURES.index('wifi_6g')
        QTest.mouseClick(dialog.tabs, Qt.MouseButton.LeftButton, pos=dialog.tabs.tabRect(tab).center())
        panel = dialog.wifi_panels['wifi_6g']
        fields = panel.inputs
        self.assertTrue(panel.isVisible())
        self.assertNotIn('dual_band_enabled', fields)
        self.assertFalse(any(key.startswith('peer_') for key in fields))
        self.assertFalse(dialog.enable_button.isEnabled())
        self.assertFalse(self.wifi_harness.calls)
        self._query_wifi_6g(dialog)
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertTrue(all(box.currentData() is True for box in dual))
        self.assertEqual(panel.text('ssid'), 'Old_6G')
        self.assertEqual(panel.text('password'), 'password6g')
        self.assertEqual(fields['password'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(fields['password']))
        self.assertEqual(dialog.status.toPlainText().count('Old_6G'), 2)
        self.assertNotIn('password6g', dialog.status.toPlainText())
        self.assertNotIn('password6g', self.window.logs.text.toPlainText())
        self._assert_wifi_layout(dialog, panel)
        dialog.resize(1000, 740)

        def choices(key):
            self.assertEqual(fields[key].itemText(0), '')
            return {fields[key].itemText(i) for i in range(1, fields[key].count())}

        self.assertEqual(choices('channel'), {'auto', '5', '21', '37', '53'})
        self.assertEqual(choices('transmit_power'), {'25', '50', '75', '100'})
        self.assertEqual(choices('security_mode'), {'WPA3-Personal', 'OWE'})
        fields['security_mode'].setCurrentText('OWE')
        self.assertFalse(fields['password'].isVisible())
        fields['security_mode'].setCurrentText('WPA3-Personal')
        self.assertTrue(fields['password'].isVisible())
        self.assertEqual(panel.text('operating_mode'), 'ax')
        self.assertNotIn('320MHz', choices('channel_bandwidth'))
        fields['operating_mode'].setCurrentText('ax,be')
        self.assertEqual(choices('channel_bandwidth'), {'80MHz', '160MHz', '320MHz'})
        fields['channel_bandwidth'].setCurrentText('320MHz')
        fields['channel'].setCurrentText('37')
        fields['ssid'].setText('SDMC_Agtest01_6G')
        fields['ssid_increment'].setChecked(True)
        self.assertFalse(fields['ssid_increment_segment'].isVisible())
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_5g'))
        dual[1].setCurrentText('关闭')
        dialog.tabs.setCurrentIndex(tab)
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertEqual(panel.text('ssid'), 'SDMC_Agtest01_6G')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: self.wifi_harness.shared and not dialog.active and not dialog.busy)
        summary = question.call_args.args[2]
        self.assertTrue(dialog.form_card.isHidden())
        self.assertRegex(summary, r'DUT01.*SDMC_Agtest01_6G')
        self.assertRegex(summary, r'DUT07.*SDMC_Agtest02_6G')
        self.assertNotIn('password6g', summary)
        self.assertEqual(self.wifi_harness.shared, [True])
        for channel, suffix in (('通道 1', '01'), ('通道 7', '02')):
            expected = f'SDMC_Agtest{suffix}_6G'
            self.assertIn(('verify', channel, expected), self.wifi_harness.events)
            state = self.wifi_harness.state(channel)
            self.assertEqual(state.ssids['Device.WiFi.SSID.13.']['SSID'], expected)
            self.assertEqual(state.radios['Device.WiFi.Radio.33.']['OperatingChannelBandwidth'], '320MHz')
            self.assertEqual(state.dual, '0,0')
        self.assertEqual(dialog._last_snapshot['state'], 'succeeded')
        self.assertFalse(dialog.enable_button.isEnabled())
        self.assertFalse(panel.query_id)
        self.assertNotIn('password6g', self.window.logs.text.toPlainText())
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    @staticmethod
    def _set_wifi_6g_slots(state, count):
        # Device mapping order is independent of both AP and SSID instance numbers.
        ap = state.aps['Device.WiFi.AccessPoint.23.']
        ssid = state.ssids['Device.WiFi.SSID.13.']
        ap.update(Status='Up', Security=dict(ap['Security'], EncryptionMode='AES'))
        ssid.update(X_SDMC_MODE='fronthaul', X_SDMC_isClubWifi='0')
        for suffix in range(4, 7):
            path = f'Device.WiFi.SSID.{10 + suffix}.'
            state.ssids[path] = dict(ssid, X_SDMC_Instance=10 + suffix, SSID=f'Wifi{suffix}',
                                      Enable=False, X_SDMC_MODE='guest' if suffix == 4 else 'fronthaul',
                                      X_SDMC_isClubWifi='1' if suffix == 6 else '0')
            state.aps[f'Device.WiFi.AccessPoint.{20 + suffix}.'] = dict(
                ap, X_SDMC_Instance=20 + suffix, SSIDReference=path, Status='Down')
        state.mapping_6g = '@'.join(('3,3,3', '3,5,5', '3,6,6', '3,4,4')[:count])

    def _assert_wifi_6g_radio_choices(self, dialog, panel):
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        dialog.resize(1000, 740)
        self.app.processEvents()
        fields = panel.inputs
        selector = fields['ssid_index']
        channel = fields['channel']
        width = fields['channel_bandwidth']
        self.assertEqual([selector.itemText(i) for i in range(selector.count())], ['1', '2', '3', '4'])
        self.assertIn('Club WiFi', selector.itemData(2, Qt.ItemDataRole.ToolTipRole))
        guest = selector.itemData(3, Qt.ItemDataRole.ToolTipRole)
        self.assertIn('访客', guest)
        self.assertIn('关闭', guest)
        self.assertEqual(channel.currentText(), 'auto')
        self.assertEqual(width.currentText(), '320MHz-1')
        status = dialog.status.toPlainText()
        self.assertIn('auto', status)
        self.assertRegex(status, r'实际[^0-9\n]*5\b')
        self.assertRegex(status, r'利用率\s*0%')
        self.assertIn('AES', status)
        self.assertIn('普通网络', status)
        self.assertIn('AP Up', status)
        self.assertIn('实际 320MHz-1', status)
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'dut-6g-current.png')))
        self._check_wifi_slots_popup(dialog, selector, 'dut-6g-slots.png')
        first = {'', 'auto', *map(str, range(1, 62, 4))}
        second = {'', 'auto', *map(str, range(33, 94, 4))}

        def channels():
            return {channel.itemText(i) for i in range(channel.count())}

        self.assertEqual(channels(), first)
        channel.setCurrentText('5')
        width.setCurrentText('320MHz-2')
        self.assertEqual(width.currentText(), '320MHz-2')
        self.assertEqual(channel.currentText(), '5')
        self.assertTrue(panel.feedback.isVisible())
        self.assertIn('信道', panel.feedback.text())
        self.assertIn('320MHz-2', panel.feedback.text())
        self.assertFalse(dialog.enable_button.isEnabled())
        self.assertTrue(dialog.query_button.isEnabled())
        self.assertTrue(channel.isEnabled() and width.isEnabled())
        if directory:
            self.app.processEvents()
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'dut-6g-conflict.png')))
        channel.setCurrentText('33')
        self.assertEqual(channels(), second)
        self.assertEqual(channel.currentText(), '33')
        self.assertTrue(dialog.enable_button.isEnabled())
        width.setCurrentText('320MHz-1')
        self.assertEqual(channel.currentText(), '33')
        self.assertEqual(channels(), first)
        channel.setCurrentText('5')
        width.setCurrentText('320MHz-2')
        self.assertFalse(dialog.enable_button.isEnabled())
        width.setCurrentText('320MHz-1')
        self.assertEqual(channel.currentText(), '5')
        self.assertTrue(dialog.enable_button.isEnabled())
        width.setCurrentText('320MHz-2')
        self.assertFalse(dialog.enable_button.isEnabled())
        channel.setCurrentText('auto')
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertEqual(panel.settings()['channel'], 'auto')
        self.assertEqual(channels(), second)
        width.setCurrentText('320MHz-1')
        channel.setCurrentText('5')
        width.setCurrentText('320MHz-2')
        self.assertFalse(dialog.enable_button.isEnabled())
        panel.clear_page()
        self.assertEqual(panel.settings(), dict(band='6G', ssid_index='1'))
        self.assertEqual(channels(), first)  # empty bandwidth retains the device's 320MHz-1
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertEqual(dialog.status.toPlainText(), status)
        self.assertEqual(selector.count(), 4)

    def test_qt_wifi_6g_partial_query_and_changed_targets_require_new_query(self):
        identifier, dialog = self._open_wifi_fixture()
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_6g'))
        panel = dialog.wifi_panels['wifi_6g']
        second = self.wifi_harness.state('通道 7')
        second.mapping_6g = ''
        self._query_wifi_6g(dialog)
        self.assertIn('DUT07', dialog.status.toPlainText())
        self.assertIn('失败', dialog.status.toPlainText())
        self.assertFalse(dialog.enable_button.isEnabled())
        self.assertNotEqual(panel.text('ssid'), 'Old_6G')

        self.wifi_harness.mapping_count = 1
        first = self.wifi_harness.state('通道 1')
        self._set_wifi_6g_slots(first, 4)
        self._set_wifi_6g_slots(second, 2)
        second.ssids['Device.WiFi.SSID.13.']['SSID'] = 'Other_6G'
        second.radios['Device.WiFi.Radio.33.']['X_SDMC_ChannelsSupported'] = '21,53'
        self._query_wifi_6g(dialog)
        self.assertIn('Old_6G', dialog.status.toPlainText())
        self.assertIn('Other_6G', dialog.status.toPlainText())
        self.assertNotIn(panel.text('ssid'), ('Old_6G', 'Other_6G'))
        selector = panel.inputs['ssid_index']
        self.assertEqual([selector.itemText(i) for i in range(selector.count())], ['1', '2'])
        channels = panel.inputs['channel']
        self.assertEqual({channels.itemText(i) for i in range(channels.count())}, {'', 'auto', '21', '53'})
        self.assertEqual(panel.text('ssid'), '')
        self.assertEqual(panel.text('operating_mode'), 'ax')
        self.assertTrue(dialog.enable_button.isEnabled())
        ticket = panel.query_id
        panel.clear_page()
        self.assertEqual(panel.query_id, ticket)
        self.assertEqual(panel.settings(), dict(band='6G', ssid_index='1'))
        self.assertGreater(channels.findText('21'), 0)
        channels.setCurrentText('21')
        self.assertEqual(panel.settings(), dict(band='6G', ssid_index='1', channel='21'))
        dialog.targets[7]['selected'].setChecked(False)
        self.assertFalse(dialog.enable_button.isEnabled())
        self.assertEqual(selector.count(), 8)
        first.radios['Device.WiFi.Radio.33.'].update(
            OperatingStandards='ax,be', OperatingChannelBandwidth='320MHz-1',
            CurrentOperatingChannelBandwidth='320MHz-1', X_SDMC_ChannelsInfo={'Utilization': 0},
            X_SDMC_ChannelsSupported=','.join(['auto', *map(str, range(1, 94, 4))]),
            X_SDMC_ModeBWMap={'list': [{'standard': 'ax,be', 'bw': '320MHz-1,320MHz-2'}]},
            X_SDMC_ChanBWMap=json.dumps({'320MHz-1': ['auto', *range(1, 62, 4)],
                                        '320MHz-2': ['auto', *range(33, 94, 4)]}))
        self._query_wifi_6g(dialog)
        self.assertTrue(dialog.enable_button.isEnabled())
        self._assert_wifi_6g_radio_choices(dialog, panel)
        selector.setCurrentText('2')
        self.assertEqual(panel.text('ssid_index'), '2')
        self.assertEqual(selector.count(), 4)
        self.assertFalse(dialog.enable_button.isEnabled())
        self.assertFalse(panel.query_id)
        self._query_wifi_6g(dialog)
        self.assertTrue(dialog.enable_button.isEnabled())
        self.assertEqual(panel.text('ssid'), 'Wifi5')
        dialog.password.setText('updated-login')
        self.assertFalse(dialog.enable_button.isEnabled())
        self.assertEqual(selector.count(), 8)
        self.controller._dut_submit(identifier, 'poll', dict(token=dialog.token))
        self.wait_for(lambda: not self.controller._dut_requests)
        self.assertFalse(dialog.enable_button.isEnabled())
        self.assertFalse(panel.query_id)
        self.assertFalse(self.wifi_harness.events)
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_wifi_ssid_increment_segment_selection_and_readback(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_wifi_fixture()
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_5g'))
        panel = dialog.wifi_panels['wifi_5g']
        name = panel.inputs['ssid']
        increment = panel.inputs['ssid_increment']
        segment = panel.inputs['ssid_increment_segment']
        name.setText('SDMC_Agtest01_5G')
        panel.inputs['password'].setText('fixture-ssid-secret')
        increment.setChecked(True)
        self.assertFalse(segment.isVisible())
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: question.called and not dialog.busy)
            self.assertRegex(question.call_args.args[2], r'DUT07.*SDMC_Agtest02_5G')

        name.setText('AP01_V2_Test_5G')
        self.assertTrue(segment.isVisible())
        self.assertEqual(segment.currentIndex(), -1)
        self.assertEqual([segment.itemData(i) for i in range(segment.count())], [1, 2])
        self.assertIn('AP02_V2_Test_5G', segment.itemText(0))
        self.assertIn('AP01_V3_Test_5G', segment.itemText(1))
        for width, height, columns in ((560, 460, 1), (1000, 740, 2)):
            dialog.resize(width, height)
            self.wait_for(lambda: panel.form.columns == columns and panel.height() >= panel.minimumSizeHint().height())
            self.app.processEvents()
            self.assertEqual(dialog.page_scroll.horizontalScrollBar().maximum(), 0)
            boxes = []
            for row in panel.form.rows:
                if row['visible']:
                    self.assertTrue(row['group'].rect().contains(row['field'].geometry()))
                    box = row['group'].geometry()
                    self.assertFalse(any(box.intersects(other) for other in boxes))
                    boxes.append(box)

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy)
            question.assert_not_called()
            self.assertIn('递增位置', dialog.feedback.text())
            segment.setCurrentIndex(1)
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_2g'))
            other = dialog.wifi_panels['wifi_2g'].inputs
            other['ssid'].setText('AP01_V2_Test_2.4G')
            self.assertFalse(other['ssid_increment'].isChecked())
            self.assertFalse(other['ssid_increment_segment'].isVisible())
            other['ssid_increment'].setChecked(True)
            self.assertEqual(other['ssid_increment_segment'].count(), 2)
            other['ssid_increment_segment'].setCurrentIndex(0)
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_5g'))
            self.assertEqual(segment.currentData(), 2)
            directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if directory:
                self.wait_for(lambda: panel.form.columns == 2 and panel.height() >= panel.minimumSizeHint().height())
                dialog.page_scroll.ensureWidgetVisible(segment)
                self.app.processEvents()
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'dut-wifi-ssid-segment.png')))
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: question.called and not dialog.busy)
            summary = question.call_args.args[2]
            self.assertRegex(summary, r'DUT01.*vlan101.*AP01_V2_Test_5G')
            self.assertRegex(summary, r'DUT07.*vlan107.*AP01_V3_Test_5G')
            self.assertNotIn('AP02_V2_Test_5G', summary)
            self.assertNotIn(panel.text('password'), summary)
        self.assertFalse(self.wifi_harness.calls)

        name.setText('AP01_V3_Test_5G')
        self.assertEqual(segment.currentIndex(), -1)
        segment.setCurrentIndex(1)
        increment.setChecked(False)
        self.assertFalse(segment.isVisible())
        increment.setChecked(True)
        self.assertEqual(segment.currentIndex(), -1)
        segment.setCurrentIndex(0)
        for channel in ('通道 1', '通道 7'):
            self.wifi_harness.state(channel).ssids['Device.WiFi.SSID.12.']['SSID'] = 'Radio08_V4_5G'
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: bool(panel.query_id) and not dialog.active and not dialog.busy)
        self.assertEqual(name.text(), 'Radio08_V4_5G')
        self.assertTrue(segment.isVisible())
        self.assertEqual(segment.currentIndex(), -1)
        self.assertIn('Radio09_V4_5G', segment.itemText(0))
        self.assertIn('Radio08_V5_5G', segment.itemText(1))
        self.assertFalse(self.wifi_harness.events)
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_wifi_confirm_increment_switch_and_stop_preserve_unverified_state(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_wifi_fixture()
        panel = dialog.wifi_panels['wifi_2g']
        panel.inputs['ssid'].setText('Gui_009')
        panel.inputs['password'].setText('fixture-ssid-secret')
        panel.inputs['ssid_increment'].setChecked(True)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: question.called and not dialog.busy)
            self.assertFalse(self.wifi_harness.calls)
            self.assertNotIn(panel.text('password'), str(question.call_args))
        self.assertTrue(dialog.form_card.isVisible())
        self.wifi_harness.release_settle.clear()
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(self.wifi_harness.settle_entered.is_set)
            self.wait_for(lambda: dialog.active and not dialog.busy)
        self.assertTrue(dialog.form_card.isHidden())
        self.assertEqual(self.wifi_harness.shared, [True])
        self.assertEqual(self.wifi_harness.state('通道 1').ssids['Device.WiFi.SSID.11.']['SSID'], 'Gui_009')
        self.assertEqual(self.wifi_harness.state('通道 7').ssids['Device.WiFi.SSID.11.']['SSID'], 'Gui_010')
        self.window.show_dashboard()
        self.assertFalse(self.wifi_harness.stop_seen.is_set())
        QTest.mouseClick(dialog.stop_button, Qt.MouseButton.LeftButton)
        self.wait_for(self.wifi_harness.stop_seen.is_set)
        self.assertFalse(self.controller.adapter._executions[identifier].idle)
        self.wifi_harness.release_settle.set()
        self.wait_for(lambda: not dialog.active and not dialog.busy)
        self.assertFalse(any(e[0]=='verify' for e in self.wifi_harness.events))
        self.assertIn('已停止', dialog.feedback.text())
        execution = self.controller.adapter._executions[identifier]
        self.assertFalse(any(row.get('ok') for row in execution.dut.rows.values()))
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def _open_wan_fixture(self):
        from qt_dut_fakes import WanHarness
        identifier, dialog = self._open_dut_fixture()
        self.wan_harness = WanHarness()
        for target, side_effect in (
            ('src.services.qt_dut_configuration.run_dut_wan_query_batch', self.wan_harness.wan_query_batch),
            ('src.services.qt_dut_configuration.run_dut_advanced_config_batch', self.wan_harness.wan_configure_batch)):
            handle = patch(target, side_effect=side_effect)
            handle.start(); self.addCleanup(handle.stop)
        self.addCleanup(self.wan_harness.release.set)
        QTest.mouseClick(dialog.tabs, Qt.MouseButton.LeftButton, pos=dialog.tabs.tabRect(1).center())
        self.app.processEvents()
        self.assertTrue(dialog.wan.isVisible())
        return identifier, dialog

    def test_qt_wan_query_shared_details_rules_and_actual_modify_payload(self):
        from PySide6.QtWidgets import QMessageBox, QLineEdit
        from src.models.dut_config_models import DutWanSettings
        from dataclasses import fields
        identifier, dialog = self._open_wan_fixture()
        panel = dialog.wan
        self.assertEqual(set(panel.settings()), {f.name for f in fields(DutWanSettings)})
        self.assertEqual(panel.settings()['vlan_id'],'200')
        panel.inputs['access_type'].setCurrentText('PPPoE')
        self.assertEqual(panel.text('mtu'),'1492')
        panel.inputs['ip_protocol'].setCurrentText('IPv4+IPv6（双栈）')
        panel.inputs['access_type'].setCurrentText('IPoE')
        panel.inputs['ipv4_type'].setCurrentText('静态')
        self.assertEqual(panel.text('ipv6_type'),'静态')
        panel.inputs['mode'].setCurrentText('桥接')
        self.assertFalse(panel.inputs['ip_protocol'].isVisible())
        self.assertTrue(panel.lan[0].isChecked())
        panel.inputs['service_type'].setCurrentText('IPTV')
        self.assertTrue(panel.inputs['multicast_vlan_id'].isVisible())
        panel.inputs['operation'].setCurrentText('修改')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: bool(panel.query_id) and not dialog.active and not dialog.busy)
        self.assertEqual(panel.text('connection_index'),'1_INTERNET')
        self.assertEqual(panel.text('mtu'),'1492')
        self.assertEqual(panel.port_bind(),'265')
        self.assertEqual(panel.inputs['pppoe_password'].text(),'fixture-ppp-private')
        self.assertEqual(panel.inputs['pppoe_password'].echoMode(),QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(panel.inputs['pppoe_password']))
        panel.lan[0].setChecked(False)
        self.assertEqual(panel.port_bind(),'264')
        self.assertTrue(dialog.form_card.isHidden())
        query_id = panel.query_id
        dialog.profile_toggle.setChecked(True)
        self.assertEqual(panel.query_id, query_id)
        directory=os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for title,width,height in (('wide',1000,740),('small',560,460)):
            dialog.resize(width, height)
            # Wait for the long WAN form to finish reflowing before measuring its scroll range.
            columns = 2 if title == 'wide' else 1
            self.wait_for(lambda: panel.form.columns == columns and panel.height() >= panel.minimumSizeHint().height())
            dialog.page_scroll.verticalScrollBar().setValue(0)
            self.app.processEvents()
            self.assertEqual((dialog.width(),dialog.height()),(width,height))
            self.assertEqual(panel.form.columns, columns)
            self.assertEqual(dialog.page_scroll.horizontalScrollBar().maximum(),0)
            for row in panel.form.rows:
                if row['visible']:
                    self.assertTrue(row['group'].rect().contains(row['field'].geometry()),
                        'WAN row clips field: ' + str(panel.form.rows.index(row)))
            if directory: self.assertTrue(dialog.grab().save(str(Path(directory)/('dut-wan-'+title+'.png'))))
            if title=='small':
                self._assert_dut_status_pinned(dialog)
                if directory: self.assertTrue(dialog.grab().save(str(Path(directory)/'dut-wan-small-status.png')))
        dialog.resize(1000,740)
        self.app.processEvents()
        from src.services.dut_advanced_config_service import validate_wan_settings
        self.assertEqual(validate_wan_settings(DutWanSettings(**panel.settings())), ())
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as question:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: question.called and not dialog.busy)
            self.assertFalse(self.wan_harness.operations)
            self.assertNotIn('fixture-ppp-private',str(question.call_args))
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: len(self.wan_harness.operations)==2 and not dialog.active and not dialog.busy)
        self.assertTrue(dialog.form_card.isHidden())
        self.assertTrue(all(p['PortBind']==264 and p['Method']=='modify' for _,p in self.wan_harness.operations))
        self.assertNotIn('fixture-ppp-private',self.window.logs.text.toPlainText())
        self.assertFalse(panel.query_id)
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_wan_different_details_invalidation_switch_and_safe_stop(self):
        from PySide6.QtWidgets import QMessageBox
        identifier,dialog=self._open_wan_fixture()
        panel=dialog.wan; self.wan_harness.different=True
        panel.inputs['vlan_id'].setText('777')
        panel.inputs['operation'].setCurrentText('删除')
        with patch('PySide6.QtWidgets.QMessageBox.question',return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.query_button,Qt.MouseButton.LeftButton)
            self.wait_for(lambda: bool(panel.query_id) and not dialog.active and not dialog.busy)
        self.assertEqual(panel.text('vlan_id'),'777')
        self.assertIn('不一致',panel.feedback.text())
        dialog.tabs.setCurrentIndex(0); dialog.tabs.setCurrentIndex(1)
        self.assertEqual(panel.text('connection_index'),'1_INTERNET')
        dialog.targets[1]['selected'].setChecked(False)
        self.assertFalse(panel.query_id)
        self.controller._dut_submit(identifier,'poll',dict(token=dialog.token))
        self.wait_for(lambda: not self.controller._dut_requests)
        self.assertFalse(panel.query_id)
        panel.inputs['operation'].setCurrentText('新增')
        panel.inputs['mode'].setCurrentText('桥接')
        self.wan_harness.release.clear(); self.wan_harness.started.clear()
        with patch('PySide6.QtWidgets.QMessageBox.question',return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.enable_button,Qt.MouseButton.LeftButton)
            self.wait_for(self.wan_harness.started.is_set)
            self.wait_for(lambda: dialog.active and not dialog.busy)
        self.window.show_dashboard()
        self.assertFalse(self.wan_harness.stop_seen.is_set())
        QTest.mouseClick(dialog.stop_button,Qt.MouseButton.LeftButton)
        self.wait_for(self.wan_harness.stop_seen.is_set)
        self.assertFalse(self.controller.adapter._executions[identifier].idle)
        self.wan_harness.release.set()
        self.wait_for(lambda: not dialog.active and not dialog.busy)
        self.assertFalse(self.wan_harness.operations)
        dialog.close(); self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_dut_connection_fold_shares_tabs_and_remembers_actual_close(self):
        from src.ui.qt.column_widths import ColumnWidthPreferences

        filename = self.root / 'dut-connection.ini'
        store = ColumnWidthPreferences(self.app, filename)
        with patch.object(self.app, 'dutpilot_layout', store, create=True):
            identifier, dialog = self._open_dut_fixture()
            toggle = dialog.profile_toggle
            self.assertTrue(toggle.isChecked())
            self.assertTrue(dialog.form_card.isVisible())
            dialog.targets[1]['selected'].setChecked(False)
            dialog.parallel.setValue(3)
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wan'))
            self.wait_for(lambda: dialog.wan.form.columns == 2 and not dialog._status_layout_timer.isActive())
            before = self._dut_status_geometry(dialog)
            top = dialog.wan.y()
            directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'dut-connection-expanded.png')))
            QTest.mouseClick(toggle, Qt.LeftButton, pos=QPoint(toggle.width() - 4, toggle.height() // 2))
            self.wait_for(lambda: dialog.wan.y() < top)
            self.assertEqual(self._dut_status_geometry(dialog), before)
            self.assertFalse(toggle.isChecked())
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'dut-connection-collapsed.png')))
            for index, feature in enumerate(DUT_STATUS_FEATURES):
                dialog.tabs.setCurrentIndex(index)
                self.app.processEvents()
                self.assertEqual(dialog.feature, feature)
                self.assertTrue(toggle.isVisible())
                for field in (dialog.form_card, dialog.username, dialog.password, dialog.parallel):
                    self.assertFalse(field.isVisible(), feature)
                self.assertFalse(dialog.targets[1]['selected'].isChecked())
                self.assertTrue(dialog.targets[7]['selected'].isChecked())
            QTest.keyClick(toggle, Qt.Key_Space)
            self.assertTrue(dialog.form_card.isVisible())
            self.assertEqual((dialog.username.text(), dialog.password.text(), dialog.parallel.value()),
                             ('fixture-user', 'fixture-private-password', 3))
            self.assertFalse(self.dut_harness.calls)
            toggle.click()
            self.assertTrue(store.dut_connection_expanded())
            # The first close event must wait for the detach receipt.
            self.assertFalse(dialog.close())
            self.assertTrue(store.dut_connection_expanded())
            self.wait_for(lambda: identifier not in self.controller.dut_windows)
            self.assertFalse(store.dut_connection_expanded())
            store.flush()

        self.controller.submit('create', self.root / 'other-dut', '另一项目的连接配置')
        self.wait_for(lambda: len(self.window.projects) == 2)
        other = next(project.project_id for project in self.window.projects if project.project_id != identifier)
        self.window.select_project(other)
        reloaded = ColumnWidthPreferences(self.app, filename)
        with patch.object(self.app, 'dutpilot_layout', reloaded, create=True):
            self.controller.open_dut()
            self.wait_for(lambda: other in self.controller.dut_windows)
            reopened = self.controller.dut_windows[other]
            self.assertFalse(reopened.profile_toggle.isChecked())
            self.assertTrue(reopened.form_card.isHidden())
            self.assertTrue(reloaded.onu_connection_expanded())
            reopened.profile_toggle.click()
            self.assertTrue(reopened.form_card.isVisible())
            reopened.close()
            self.wait_for(lambda: other not in self.controller.dut_windows)
            reloaded.flush()
        self.assertTrue(ColumnWidthPreferences(self.app, filename).dut_connection_expanded())

    def test_qt_dut_connection_folds_only_on_accepted_job_and_reveals_review(self):
        from PySide6.QtWidgets import QMessageBox
        from src.services.qt_workspace_adapter import ProjectCommandResult

        identifier, dialog = self._open_dut_fixture()
        dialog.profile_toggle.setChecked(True)
        review = self.controller.blocker_review
        for name in ('username', 'password'):
            field = getattr(dialog, name)
            original = field.text()
            field.clear()
            dialog.profile_toggle.click()
            with patch.object(review, 'warning') as warning:
                dialog.query_button.click()
                self.wait_for(lambda: warning.called and not dialog.busy)
            result = warning.call_args.args[0]
            self.assertEqual(result.review.field, name)
            review.action(result, identifier)()
            self.assertTrue(dialog.form_card.isVisible())
            self.assertIs(dialog.focusWidget(), field)
            field.setText(original)

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
            dialog.enable_button.click()
            self.wait_for(lambda: confirm.called and not dialog.busy)
        self.assertTrue(dialog.form_card.isVisible())
        with patch.object(review, 'warning') as warning:
            self.controller._dut_submit(identifier, 'execute', dict(token=dialog.token, confirmation='0' * 32))
            self.wait_for(lambda: warning.called)
        self.assertTrue(dialog.form_card.isVisible())
        empty = ProjectCommandResult(0, 'dut_execute', identifier, payload=dict(dialog._last_snapshot, job_id=''))
        self.controller._dut_result(empty, identifier, 'execute')
        self.assertTrue(dialog.form_card.isVisible())
        self.assertFalse(self.dut_harness.calls)

        dialog.targets[1]['selected'].setChecked(False)
        self.dut_harness.release.clear()
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.query_button.click()
            self.wait_for(lambda: dialog.active and not dialog.busy and self.dut_harness.started.is_set())
        self.assertTrue(dialog.form_card.isHidden())
        self.assertTrue(dialog.stop_button.isEnabled())
        dialog.profile_toggle.click()
        self.assertTrue(dialog.form_card.isVisible())
        self.assertFalse(dialog.username.isEnabled())
        self.controller._dut_submit(identifier, 'poll', dict(token=dialog.token))
        self.wait_for(lambda: not self.controller._dut_requests)
        self.assertTrue(dialog.form_card.isVisible())
        self.dut_harness.release.set()
        self.wait_for(lambda: not dialog.active and 'TCP 23=可达' in dialog.status.toPlainText())
        self.assertTrue(dialog.form_card.isVisible())
        self.assertTrue(dialog.username.isEnabled())
        status = dialog.status.toPlainText()
        dialog.profile_toggle.click()
        self.assertEqual(dialog.status.toPlainText(), status)
        self.assertFalse(dialog.targets[1]['selected'].isChecked())
        self.assertEqual([request.channel for request in self.dut_harness.calls], ['通道 7'])
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_dut_confirmation_query_and_responsive_layout(self):
        from PySide6.QtWidgets import QMessageBox, QLineEdit
        identifier, dialog = self._open_dut_fixture()
        self.assertFalse(self.dut_harness.calls)
        self.assertEqual(dialog.password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(dialog.password))
        QTest.mouseClick(password_eye(dialog.password), Qt.MouseButton.LeftButton)
        self.assertEqual(dialog.password.echoMode(), QLineEdit.EchoMode.Normal)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as confirm:
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: confirm.called and not dialog.busy)
            self.assertFalse(self.dut_harness.calls)
            self.assertNotIn('fixture-private-password', str(confirm.call_args))
        dialog.targets[1]['selected'].setChecked(False)
        dialog.parallel.setValue(2)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.query_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and dialog.active or self.dut_harness.started.is_set())
            self.wait_for(lambda: 'TCP 23=可达' in dialog.status.toPlainText())
            self.wait_for(lambda: not dialog.active)
        self.assertEqual([r.channel for r in self.dut_harness.calls], ['通道 7'])
        self.assertEqual(self.dut_harness.workers, [2])
        self.assertNotIn('fixture-private-password', self.window.logs.text.toPlainText())
        self.assertTrue(dialog.form_card.isHidden())
        dialog.profile_toggle.setChecked(True)
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for title, width, height in (('wide', 1000, 740), ('small', 560, 460)):
            dialog.resize(width, height)
            self.app.processEvents()
            self.assertEqual(dialog.width(), width)
            self.assertEqual(dialog.height(), height)
            self.assertEqual(dialog.page_scroll.horizontalScrollBar().maximum(), 0)
            self.assertEqual(dialog.scroll.horizontalScrollBar().maximum(), 0)
            self.assertTrue(dialog.close_button.isVisible())
            self.assertLessEqual(dialog.close_button.mapTo(dialog, QPoint(0, dialog.close_button.height())).y(), dialog.height())
            self.assertLessEqual(dialog.enable_button.mapTo(dialog, QPoint(dialog.enable_button.width(), 0)).x(), dialog.width())
            if title == 'wide':
                self.assertTrue(dialog.scroll.viewport().rect().contains(
                    dialog.targets[7]['card'].mapTo(dialog.scroll.viewport(),
                        QPoint(0, dialog.targets[7]['card'].height() - 1))))
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / ('dut-telnet-' + title + '.png'))))
            if title == 'small':
                self._assert_dut_status_pinned(dialog)
                if directory:
                    self.assertTrue(dialog.grab().save(str(Path(directory) / 'dut-telnet-small-status.png')))
        dialog.targets[1]['selected'].setChecked(True)
        self.assertFalse(dialog.status.toPlainText())
        self.controller._dut_submit(identifier, 'poll', dict(token=dialog.token))
        self.wait_for(lambda: not self.controller._dut_requests)
        self.assertFalse(dialog.status.toPlainText())
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def test_qt_dut_close_switch_reopen_and_stop_wait_for_original_job(self):
        from PySide6.QtWidgets import QMessageBox
        from src.ui.qt.column_widths import ColumnWidthPreferences
        layout = patch.object(self.app, 'dutpilot_layout', ColumnWidthPreferences(self.app), create=True)
        layout.start()
        self.addCleanup(layout.stop)
        identifier, dialog = self._open_dut_fixture()
        self.dut_harness.release.clear()
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.enable_button, Qt.MouseButton.LeftButton)
            self.wait_for(self.dut_harness.started.is_set)
            self.wait_for(lambda: dialog.active and not dialog.busy)
        job = self.controller.adapter._executions[identifier].dut.latest
        self.assertTrue(dialog.form_card.isHidden())
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.dut_windows)
        self.assertFalse(self.dut_harness.stop_seen.is_set())
        self.controller.submit('create', self.root / 'second-project', '切换页面验证')
        self.wait_for(lambda: len(self.window.projects) == 2)
        self.assertFalse(self.dut_harness.stop_seen.is_set())
        self.window.select_project(identifier)
        self.controller.open_dut()
        self.wait_for(lambda: identifier in self.controller.dut_windows)
        dialog = self.controller.dut_windows[identifier]
        self.assertTrue(dialog.active)
        self.assertTrue(dialog.form_card.isHidden())
        dialog.profile_toggle.click()
        self.assertTrue(dialog.form_card.isVisible())
        self.assertEqual(self.controller.adapter._executions[identifier].dut.latest, job)
        QTest.mouseClick(dialog.stop_button, Qt.MouseButton.LeftButton)
        self.wait_for(self.dut_harness.stop_seen.is_set)
        self.assertFalse(self.controller.adapter._executions[identifier].idle)
        self.assertTrue(self.controller.adapter._service.resources.owners)
        heartbeat = []
        QTimer.singleShot(0, lambda: heartbeat.append(True))
        self.wait_for(lambda: bool(heartbeat))
        self.dut_harness.release.set()
        self.wait_for(lambda: not dialog.active and '已停止' in dialog.feedback.text())
        self.assertEqual(len(self.dut_harness.calls), 1)
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.dut_windows)

    def _open_serial_fixture(self, ports=('COM216', 'COM222'), *, open_all=True):
        from qt_serial_fakes import SerialHarness
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        self.serial_harness = SerialHarness().start()
        self.addCleanup(self.serial_harness.stop)
        self.controller.submit('create', self.root / 'serial-project', '模拟串口验证项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.projects[0]
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[project.project_id]
        slots = (1, 7) if len(ports) == 2 else range(1, len(ports) + 1)
        ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save([
            ChannelConfig(f'channel_{slot}', vlan_name=f'VLAN{115 + slot}', serial_port=port)
            for slot, port in zip(slots, ports)], '')
        workspace.projects.save(context)
        self.controller.submit('refresh')
        self.wait_for(lambda: f'已选 {len(ports)}' in self.window.projects[0].channel_text)
        self.window.detail.tool_actions[5].trigger()
        self.wait_for(lambda: project.project_id in self.controller.serial_windows)
        dialog = self.controller.serial_windows[project.project_id]
        self.assertFalse(self.serial_harness.sessions)
        if open_all:
            QTest.mouseClick(dialog.open_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and len(self.serial_harness.sessions) == len(ports))
        return project.project_id, dialog

    def _capture_serial(self, dialog, filename):
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / filename)))

    def test_qt_serial_selected_tab_enter_opens_and_sends(self):
        from src.models.serial_models import SerialSettings
        identifier, dialog = self._open_serial_fixture(open_all=False)
        first, second = dialog.views['vlan116'], dialog.views['vlan122']
        bar = dialog.tabs.tabBar()

        def select(view):
            index = dialog.tabs.indexOf(view['page'])
            QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(index).center())
            self.wait_for(lambda: dialog.tabs.currentWidget() is view['page'] and
                          dialog.focusWidget() is view['input'])

        select(second)
        QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy and 'COM222' in self.serial_harness.drivers)
        second_driver = self.serial_harness.drivers['COM222']
        self.assertEqual(second_driver.writes, [b'\r'])
        self.assertNotIn('COM216', self.serial_harness.drivers)

        select(first)
        QTest.keyClicks(dialog.focusWidget(), 'echo fixture')
        QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)
        self.wait_for(lambda: not dialog.busy and 'COM216' in self.serial_harness.drivers)
        first_driver = self.serial_harness.drivers['COM216']
        self.assertEqual(first_driver.writes, [b'echo fixture\r'])
        self.assertEqual(first['input'].text(), '')
        self.assertEqual(second_driver.writes, [b'\r'])

        # Reclick an already selected tab after reading its log.
        first['output'].setFocus()
        select(first)
        QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy and len(first_driver.writes) == 2)
        self.assertEqual(first_driver.writes[-1], b'\r')

        # Keyboard navigation may leave the tab bar itself focused.
        bar.setFocus()
        self.assertIs(dialog.focusWidget(), bar)
        QTest.keyClick(bar, Qt.Key.Key_Right)
        self.assertEqual(dialog.active, 'vlan122')
        QTest.keyClick(bar, Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)
        self.wait_for(lambda: not dialog.busy and len(second_driver.writes) == 2)
        self.assertEqual(second_driver.writes, [b'\r', b'\r'])
        self.assertEqual(first_driver.writes, [b'echo fixture\r', b'\r'])

        second['output'].setFocus()
        second_driver.input.put(b'focus retention fixture\n')
        self.wait_for(lambda: 'focus retention fixture' in second['output'].toPlainText())
        self.assertIs(dialog.focusWidget(), second['output'])

        manager = self.controller.adapter._executions[identifier].manager
        manager.acquire_existing_control('fixture-serial-enter-lock', SerialSettings('COM222'))
        try:
            self.wait_for(lambda: not second['input'].isEnabled())
            QTest.mouseClick(bar, Qt.MouseButton.LeftButton,
                             pos=bar.tabRect(dialog.tabs.currentIndex()).center())
            QTest.keyClick(bar, Qt.Key.Key_Return)
            self.app.processEvents()
            self.assertFalse(dialog.busy)
            self.assertEqual(second_driver.writes, [b'\r', b'\r'])
        finally:
            manager.release('fixture-serial-enter-lock', 'COM222')
        self.wait_for(lambda: second['input'].isEnabled())
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.serial_windows)

    def test_qt_serial_receive_area_edits_independently_during_output(self):
        from PySide6.QtGui import QInputMethodEvent
        _, dialog = self._open_serial_fixture()
        first, second = dialog.views['vlan116'], dialog.views['vlan122']
        output, bottom = first['output'], first['input']
        driver = self.serial_harness.drivers['COM216']
        driver.input.put(b'\r\nconsole ready\r\nsdmc>')
        self.wait_for(lambda: output.toPlainText().endswith('sdmc>'))
        QTest.mouseClick(output.viewport(), Qt.MouseButton.LeftButton)
        self.assertIs(dialog.focusWidget(), output)
        QTest.keyClick(output, Qt.Key.Key_Backspace)
        QTest.keyClicks(output, 'help')
        self.assertEqual(output.textCursor().block().text(), 'sdmc>help')
        prompt = output.document().find('sdmc>')
        self.assertEqual(output.cursorRect().top(), output.cursorRect(prompt).top())
        self.assertGreater(output.cursorRect().left(), output.cursorRect(prompt).left())
        self.assertEqual(bottom.text(), '')
        self._capture_serial(dialog, 'serial-body-input.png')
        self.assertEqual(driver.writes, [])
        self.assertNotIn('help', self.serial_harness.sessions['COM216'].log_path.read_text(encoding='utf-8'))
        bottom.setText('uptim')
        QTest.keyClick(output, Qt.Key.Key_Return)
        self.assertTrue(first['body'].isReadOnly())
        self.assertFalse(bottom.isReadOnly())
        QTest.keyClicks(bottom, 'e')
        QTest.keyClick(bottom, Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy and output.toPlainText().endswith('sdmc>help\n'))
        self.assertEqual(driver.writes, [b'help\r'])
        QTest.keyClicks(output, 'echo ac')
        self.assertEqual(output.textCursor().block().text(), 'echo ac')
        QTest.keyClick(output, Qt.Key.Key_Left)
        driver.input.put(b'log line\n' * 220 + b'prompt>')
        self.wait_for(lambda: output.toPlainText().endswith('prompt>echo ac'))
        self.assertIs(dialog.focusWidget(), output)
        QTest.keyClicks(output, 'b')
        self.assertEqual(bottom.text(), 'uptime')
        self.assertTrue(output.toPlainText().endswith('echo abc'))
        marker = output.document().find('prompt>')
        marker.setPosition(marker.selectionStart() + 2)
        point = output.cursorRect(marker).center()
        QTest.mouseDClick(output.viewport(), Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseRelease(output.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(output.createMimeDataFromSelection().text(), 'prompt')
        self.assertEqual(bottom.text(), 'uptime')
        self.assertTrue(output.toPlainText().endswith('echo abc'))

        dialog.tabs.setCurrentWidget(second['page'])
        QTest.mouseClick(second['output'].viewport(), Qt.MouseButton.LeftButton)
        QTest.keyClicks(dialog.focusWidget(), 'other draft')
        dialog.tabs.setCurrentWidget(first['page'])
        bottom.setFocus()
        self.assertTrue(output.toPlainText().endswith('echo abc'))
        QTest.keyClick(bottom, Qt.Key.Key_End)
        QTest.keyClicks(bottom, '!')
        QTest.mouseClick(output.viewport(), Qt.MouseButton.LeftButton)
        self.assertTrue(output.toPlainText().endswith('prompt>echo abc'))
        for invalid in ('one\r\ntwo', 'x' * 4096 + '\nnext'):
            commit = QInputMethodEvent()
            commit.setCommitString(invalid)
            self.app.sendEvent(output, commit)
            self.assertEqual(bottom.text(), 'uptime!')
            self.assertTrue(output.toPlainText().endswith('echo abc'))
        self.assertIn('一行命令', dialog.feedback.text())
        QTest.keyClick(output, Qt.Key.Key_Return)
        QTest.keyClick(output, Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy)
        self.assertEqual(driver.writes, [b'help\r', b'echo abc\r'])
        self.assertEqual(bottom.text(), 'uptime!')
        QTest.keyClick(output, Qt.Key.Key_Up)
        self.assertEqual(first['body'].text(), 'echo abc')
        bottom.setFocus()
        QTest.keyClick(bottom, Qt.Key.Key_Up)
        self.assertEqual(bottom.text(), 'uptime!')
        QTest.keyClick(bottom, Qt.Key.Key_Return)
        self.assertTrue(bottom.isReadOnly())
        self.assertFalse(first['body'].isReadOnly())
        self.wait_for(lambda: not dialog.busy)
        self.assertEqual(bottom.text(), '')
        self.assertEqual(first['body'].text(), 'echo abc')
        QTest.keyClick(bottom, Qt.Key.Key_Up)
        self.assertEqual(bottom.text(), 'uptime!')
        QTest.mouseClick(output.viewport(), Qt.MouseButton.LeftButton)
        QTest.keyClick(output, Qt.Key.Key_Down)
        self.assertEqual(first['body'].text(), '')
        QTest.keyClick(output, Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy)
        self.assertEqual(driver.writes, [b'help\r', b'echo abc\r', b'uptime!\r', b'\r'])
        self.assertEqual(bottom.text(), 'uptime!')
        self.assertEqual(second['input'].text(), '')
        self.assertTrue(second['output'].toPlainText().endswith('other draft'))
        self.assertEqual(self.serial_harness.drivers['COM222'].writes, [])
        rebound = dict(target='vlan122', port='COM230', state='已停止', path='',
                       writable=True, dropped=0, text='')
        dialog.apply_snapshot(dict(token=dialog.token, log_dir=dialog.path.text(),
                                   tabs=[rebound], closing=False, dropped_events=0))
        self.assertEqual(second['input'].text(), '')
        self.assertNotIn('other draft', second['output'].toPlainText())
        QTest.keyClick(second['input'], Qt.Key.Key_Up)
        self.assertEqual(second['input'].text(), '')

    def test_qt_serial_body_wrap_input_method_and_scrollback_trim(self):
        from PySide6.QtGui import QInputMethodEvent
        _, dialog = self._open_serial_fixture()
        view = dialog.views['vlan116']
        output = view['output']
        view['input'].setText('bottom draft')
        QTest.mouseClick(output.viewport(), Qt.MouseButton.LeftButton)
        QTest.keyClicks(output, 'a' * 190)
        self.assertGreater(output.textCursor().block().layout().lineCount(), 1)
        QTest.keyClick(output, Qt.Key.Key_Left)
        self.app.sendEvent(output, QInputMethodEvent('ni', []))
        self.assertTrue(output.toPlainText().endswith('ania'))
        commit = QInputMethodEvent()
        commit.setCommitString('你')
        self.app.sendEvent(output, commit)
        self.assertTrue(output.toPlainText().endswith('a你a'))
        dialog.append_output(output, 'row\n' * 5100)
        self.assertEqual(output.document().blockCount(), 5000)
        QTest.keyClicks(output, 'b')
        self.assertTrue(output.toPlainText().endswith('a你ba'))
        output.clear()
        self.assertEqual(output.toPlainText(), 'a' * 189 + '你ba')
        self.assertEqual(view['input'].text(), 'bottom draft')
        self.assertEqual(self.serial_harness.drivers['COM216'].writes, [])

    def test_qt_serial_receive_area_preserves_draft_on_cancel_failure_and_lock(self):
        from PySide6.QtWidgets import QMessageBox
        from src.models.serial_models import SerialSettings
        project, dialog = self._open_serial_fixture()
        output = dialog.views['vlan116']['output']
        driver = self.serial_harness.drivers['COM216']
        QTest.mouseClick(output.viewport(), Qt.MouseButton.LeftButton)
        bottom = dialog.views['vlan116']['input']
        bottom.setText('independent')
        QTest.keyClicks(output, 'reboot')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
            QTest.keyClick(output, Qt.Key.Key_Return)
            self.wait_for(lambda: not dialog.busy)
            confirm.assert_called_once()
        self.assertEqual(output.command.text(), 'reboot')
        QTest.keyClick(output, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClicks(output, 'echo held')
        with patch.object(driver, 'write', side_effect=OSError('模拟写入失败')), \
                patch.object(self.controller.blocker_review, 'warning'):
            QTest.keyClick(output, Qt.Key.Key_Return)
            self.wait_for(lambda: not dialog.busy)
        self.assertEqual(output.command.text(), 'echo held')
        manager = self.controller.adapter._executions[project].manager
        manager.acquire_existing_control('fixture-direct-lock', SerialSettings('COM216'))
        try:
            self.wait_for(lambda: not bottom.isEnabled())
            driver.input.put(b'locked log\n')
            self.wait_for(lambda: 'locked log' in output.toPlainText())
            QTest.mouseClick(output.viewport(), Qt.MouseButton.LeftButton)
            QTest.keyClicks(output, 'x')
            QTest.keyClick(output, Qt.Key.Key_Return)
            QTest.keyClick(output, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
            self.assertIn('locked log', output.createMimeDataFromSelection().text())
            self.assertEqual(output.command.text(), 'echo held')
            self.assertEqual(bottom.text(), 'independent')
            self.assertEqual(driver.writes, [])
        finally:
            manager.release('fixture-direct-lock', 'COM216')

    def test_qt_serial_command_history_navigation_and_send_receipts(self):
        from PySide6.QtWidgets import QMessageBox
        _, dialog = self._open_serial_fixture()
        view = dialog.views['vlan116']
        field = view['input']
        driver = self.serial_harness.drivers['COM216']

        def submit(text):
            field.setText(text)
            QTest.keyClick(field, Qt.Key.Key_Return)
            self.assertTrue(field.isReadOnly())
            QTest.keyClick(field, Qt.Key.Key_Up)
            self.assertEqual(field.text(), text)
            self.wait_for(lambda: not dialog.busy)

        def recall(key, expected):
            QTest.keyClick(field, key)
            self.assertEqual(field.text(), expected)

        up, down = Qt.Key.Key_Up, Qt.Key.Key_Down
        submit(' echo one ')
        submit('two')
        submit('two')
        submit('')
        field.setText('unsubmitted')
        QTest.mouseClick(view['enter'], Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            submit('reboot')
        with patch.object(driver, 'write', side_effect=OSError('模拟发送失败')), \
                patch.object(self.controller.blocker_review, 'warning'):
            submit('failed')
            self.assertEqual(field.text(), 'failed')
        field.setText('draft')
        recall(down, 'draft')
        QTest.keyClick(field, up, Qt.KeyboardModifier.KeypadModifier)
        self.assertEqual(field.text(), 'two')
        QTest.keyClick(field, down, Qt.KeyboardModifier.KeypadModifier)
        self.assertEqual(field.text(), 'draft')
        recall(up, 'two')
        recall(up, ' echo one ')
        recall(up, ' echo one ')
        recall(down, 'two')
        recall(down, 'draft')
        recall(down, 'draft')
        recall(up, 'two')
        self.assertEqual(driver.writes, [b' echo one \r', b'two\r', b'two\r', b'\r', b'\r'])
        QTest.keyClicks(field, '-edited')
        QTest.keyClick(field, Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy)
        self.assertEqual(driver.writes[-1], b'two-edited\r')
        recall(up, 'two-edited')
        recall(down, '')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            submit('reboot')
        recall(up, 'reboot')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
            QTest.keyClick(field, Qt.Key.Key_Return)
            self.wait_for(lambda: not dialog.busy)
            confirm.assert_called_once()
        self.assertEqual(driver.writes.count(b'reboot\r'), 1)
        # Pump real send receipts promptly during the bounded-history check.
        self.controller.timer.setInterval(10)
        for number in range(99):
            submit('echo ' + str(number))
        recall(up, 'echo 98')
        for number in reversed(range(98)):
            recall(up, 'echo ' + str(number))
        recall(up, 'reboot')
        recall(up, 'reboot')

    def test_qt_serial_command_history_project_port_and_workspace_lifetime(self):
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from PySide6.QtWidgets import QMessageBox
        project, dialog = self._open_serial_fixture()
        field = dialog.views['vlan116']['input']
        field.setText('first project')
        QTest.keyClick(field, Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy)

        def check_history(view, expected):
            command = view['input']
            QTest.keyClick(command, Qt.Key.Key_Up)
            self.assertEqual(command.text(), expected)

        check_history(dialog.views['vlan122'], '')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.close_tab(dialog.tabs.indexOf(dialog.views['vlan116']['page']))
            self.wait_for(lambda: 'vlan116' not in dialog.views)
        self.controller.open_serial()
        self.wait_for(lambda: 'vlan116' in dialog.views)
        check_history(dialog.views['vlan116'], 'first project')
        dialog.close()
        self.wait_for(lambda: project not in self.controller.serial_windows)

        def open_window(identifier):
            self.window.select_project(identifier)
            self.controller.open_serial()
            self.wait_for(lambda: identifier in self.controller.serial_windows)
            return self.controller.serial_windows[identifier]

        self.controller.submit('create', self.root / 'second-serial', '第二个串口项目')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != project)
        other = self.window.selected_project
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[other]
        ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_1', vlan_name='VLAN116', serial_port='COM216')], '')
        workspace.projects.save(context)
        check_history(open_window(other).views['vlan116'], '')
        check_history(open_window(project).views['vlan116'], 'first project')

        self.window.close()
        self.wait_for(lambda: self.controller.adapter.closed.is_set() and not self.window.isVisible())
        self.window = MainWindow(demo=False)
        self.controller = WorkspaceController(self.window, Path(__file__).resolve().parents[1],
                                              directory=self.root / 'workspace')
        self.window.show()
        self.wait_for(lambda: self.controller.ready)
        check_history(open_window(project).views['vlan116'], '')

    def test_qt_serial_interactive_latency(self):
        _, dialog = self._open_serial_fixture()
        view = dialog.views['vlan116']
        field, output = view['input'], view['output']
        driver = self.serial_harness.drivers['COM216']
        samples = {key: [] for key in ('key_to_write', 'flush_to_input', 'rx_to_text')}
        clock = time.perf_counter
        marks = {}
        original_write = driver.write

        def write(data):
            marks['write'] = clock()
            return original_write(data)

        def until(predicate):
            deadline = clock() + 4
            while clock() < deadline:
                self.app.processEvents()
                if predicate():
                    return clock()
                time.sleep(.001)
            self.fail('串口延迟探针未收到回执或回显')

        with patch.object(driver, 'write', write), patch.object(driver, 'flush',
                side_effect=lambda: marks.update(flush=clock())):
            for index in range(24):
                field.setText('echo fixture-' + str(index))
                start = clock()
                QTest.keyClick(field, Qt.Key.Key_Return)
                recovered = until(lambda: not dialog.busy)
                self.assertEqual(field.text(), '')
                samples['key_to_write'].append((marks['write'] - start) * 1000)
                samples['flush_to_input'].append((recovered - marks['flush']) * 1000)
                marker = f'<prompt-{index}>'
                start = clock()
                driver.input.put(marker.encode())
                shown = until(lambda: marker in output.toPlainText())
                samples['rx_to_text'].append((shown - start) * 1000)
        p95 = {key: round(sorted(values)[22], 1) for key, values in samples.items()}
        print('SERIAL_P95_MS', p95, flush=True)
        self.assertLessEqual(p95['flush_to_input'], 50)
        self.assertLessEqual(p95['rx_to_text'], 50)

    def test_qt_serial_displays_prompt_during_slow_write(self):
        _, dialog = self._open_serial_fixture()
        view = dialog.views['vlan116']
        field = view['input']
        driver = self.serial_harness.drivers['COM216']
        started, release = threading.Event(), threading.Event()

        def slow_flush():
            started.set()
            if not release.wait(5):
                raise TimeoutError('模拟写入未释放')

        with patch.object(driver, 'flush', side_effect=slow_flush):
            field.setText('echo slow')
            QTest.keyClick(field, Qt.Key.Key_Return)
            self.assertIn('正在发送', dialog.feedback.text())
            try:
                self.wait_for(started.is_set)
                driver.input.put(b'early-prompt>')
                self.wait_for(lambda: 'early-prompt>' in view['output'].toPlainText())
                self.assertTrue(field.isReadOnly())
                self.assertEqual(field.text(), 'echo slow')
                QTest.keyClick(field, Qt.Key.Key_Return)
                self.assertEqual(driver.writes, [b'echo slow\r'])
            finally:
                release.set()
            self.wait_for(lambda: not dialog.busy)
        self.assertFalse(field.isReadOnly())
        self.assertEqual(field.text(), '')
        self.assertEqual(driver.writes, [b'echo slow\r'])

    def _serial_load(self, count):
        ports = [f'COM{500 + n}' for n in range(count)]
        _, dialog = self._open_serial_fixture(ports)
        view = dialog.views['vlan116']
        drivers = self.serial_harness.drivers
        # Each reader receives 4096 numbered lines, in 128 driver packets.
        def packet(port, block):
            return ''.join(f'{port}-{n:04d}\n' for n in range(block * 32, block * 32 + 32))

        def produce():
            for block in range(128):
                for port in ports:
                    drivers[port].input.put(packet(port, block).encode())
                time.sleep(.005)

        producer = threading.Thread(target=produce)
        producer.start()
        try:
            self.wait_for(lambda: ports[0] in view['output'].toPlainText())
            view['input'].setText('echo active')
            QTest.keyClick(view['input'], Qt.Key.Key_Return)
            self.wait_for(lambda: not dialog.busy)
            self.assertTrue(producer.is_alive(), '发送应在多路持续打印时完成')
            self.assertEqual(drivers[ports[0]].writes, [b'echo active\r'])
            self.wait_for(lambda: not producer.is_alive())
        finally:
            producer.join(3)
        self.wait_for(lambda: f'{ports[0]}-4095' in view['output'].toPlainText())
        last = dialog.views[f'vlan{115 + count}']
        dialog.tabs.setCurrentWidget(last['page'])
        self.wait_for(lambda: f'{ports[-1]}-4095' in last['output'].toPlainText())
        for port in ports:
            path = self.serial_harness.sessions[port].log_path
            self.wait_for(lambda: f'{port}-4095' in path.read_text(encoding='utf-8'))
            lines = [line.split(' RX ', 1)[1] for line in path.read_text(encoding='utf-8').splitlines()
                     if ' RX ' in line]
            self.assertEqual(lines, [f'{port}-{n:04d}' for n in range(4096)])

    def test_qt_serial_eight_busy_ports(self):
        self._serial_load(8)

    def test_qt_serial_sixteen_busy_ports(self):
        self._serial_load(16)

    def test_qt_serial_manual_send_confirmation_and_responsive_layout(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_serial_fixture()
        view = dialog.views['vlan116']
        driver = self.serial_harness.drivers['COM216']
        driver.input.put(('模拟设备 RX（未连接硬件）\n' + '\n'.join('boot log ' + str(n) for n in range(450)) + '\n').encode())
        self.wait_for(lambda: 'boot log 449' in view['output'].toPlainText())
        view['input'].setText('echo fixture')
        QTest.keyClick(view['input'], Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy and driver.writes == [b'echo fixture\r'])
        self.assertEqual(view['input'].text(), '')
        view['input'].setText('reboot')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No):
            QTest.keyClick(view['input'], Qt.Key.Key_Return)
            self.wait_for(lambda: not dialog.busy and '取消' in dialog.feedback.text())
        self.assertEqual(driver.writes, [b'echo fixture\r'])
        self.assertEqual(view['input'].text(), 'reboot')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.keyClick(view['input'], Qt.Key.Key_Return)
            self.wait_for(lambda: not dialog.busy and len(driver.writes) == 2)
        self.assertEqual(driver.writes[-1], b'reboot\r')
        view['input'].setText('must-not-be-sent-by-enter-button')
        QTest.mouseClick(view['enter'], Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy and len(driver.writes) == 3)
        self.assertEqual(driver.writes[-1], b'\r')
        for size, name in (((1040, 660), 'serial-terminal-wide.png'), ((560, 380), 'serial-terminal-small.png')):
            dialog.resize(*size)
            self.app.processEvents()
            self.assertTrue(dialog.open_button.isVisible())
            self.assertTrue(view['input'].isVisible())
            self.assertLessEqual(view['input'].geometry().right(), view['page'].width())
            self.assertEqual(view['output'].horizontalScrollBar().maximum(), 0)
            self._capture_serial(dialog, name)
        with patch('PySide6.QtWidgets.QFileDialog.getExistingDirectory', return_value=str(self.root / 'new-serial-logs')):
            QTest.mouseClick(dialog.directory_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and identifier in dialog.path.text())
        original = self.serial_harness.sessions['COM216'].log_path
        self.assertNotIn('new-serial-logs', str(original))
        QTest.mouseClick(dialog.stop_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy and all('已停止' in v['status'].text() for v in dialog.views.values()))
        text = original.read_text(encoding='utf-8')
        view['output'].clear()
        self.assertEqual(original.read_text(encoding='utf-8'), text)
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.serial_windows)

    def test_qt_serial_passive_snapshot_after_display_clear(self):
        from PySide6.QtWidgets import QLabel, QPlainTextEdit
        from src.models.serial_models import SerialSettings
        identifier, dialog = self._open_serial_fixture()
        driver = self.serial_harness.drivers['COM216']
        manager = self.controller.adapter._executions[identifier].manager
        manager.acquire_existing_control('fixture-active-job', SerialSettings('COM216'))
        output = dialog.views['vlan116']['output']
        driver.input.put(b'passive snapshot fixture\n')
        self.wait_for(lambda: 'passive snapshot fixture' in output.toPlainText())
        menu = dialog.create_output_menu('vlan116')
        actions = {action.text(): action for action in menu.actions()}
        actions['清屏（仅清显示）'].trigger()
        self.assertEqual(output.toPlainText(), '')
        actions['查看串口诊断快照…'].trigger()
        menu.deleteLater()
        self.wait_for(lambda: dialog.diagnostic_window is not None and not dialog.busy)
        snapshot = dialog.diagnostic_window
        received = snapshot.findChild(QPlainTextEdit)
        self.assertTrue(snapshot.isVisible() and received.isReadOnly())
        self.assertEqual(snapshot.windowTitle(), '串口诊断快照 · 模拟串口验证项目 · vlan116 / COM216')
        self.assertIn('fixture-active-job', snapshot.findChild(QLabel).text())
        self.assertIn('passive snapshot fixture', received.toPlainText())
        driver.input.put(b'later fixture output\n')
        self.wait_for(lambda: 'later fixture output' in output.toPlainText())
        self.assertNotIn('later fixture output', received.toPlainText())
        self.assertFalse(driver.writes)
        self.assertEqual(manager.diagnostic_state('COM216')['control_owner'], 'fixture-active-job')
        self._capture_serial(snapshot, 'serial-diagnostic-snapshot.png')
        manager.release('fixture-active-job', 'COM216')
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.serial_windows)
        self.assertIsNone(dialog.diagnostic_window)

    def test_qt_serial_close_worker_refusal_keeps_live_output_until_retry(self):
        from PySide6.QtWidgets import QMessageBox
        from src.models.serial_models import SerialSettings
        identifier, dialog = self._open_serial_fixture(('COM7960', 'COM7961'))
        manager = self.controller.adapter._executions[identifier].manager
        view = dialog.views['vlan116']
        index = dialog.tabs.indexOf(view['page'])
        dialog.tabs.setCurrentIndex(index)
        driver = self.serial_harness.drivers['COM7960']
        start = threading.Thread.start

        def fail_close(worker):
            if worker.name == 'serial-close-COM7960':
                raise RuntimeError('模拟收尾线程未启动')
            start(worker)

        with patch.object(threading.Thread, 'start', fail_close), \
                patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QMessageBox, 'warning') as warning:
            dialog.close_tab(index)
            self.wait_for(lambda: warning.called and not dialog.busy)
        self.assertIn('COM7960 停止请求未受理，原监控继续', dialog.feedback.text())
        self.assertIs(manager.existing_session(SerialSettings('COM7960')), self.serial_harness.sessions['COM7960'])
        driver.input.put(b'RX after refused close\r\n')
        self.wait_for(lambda: 'RX after refused close' in view['output'].toPlainText())
        self._capture_serial(dialog, 'serial-close-retry.png')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.close_tab(index)
            self.wait_for(lambda: 'vlan116' not in dialog.views)
        self.assertTrue(driver.closed)
        self.assertFalse(self.serial_harness.drivers['COM7961'].closed)
        self.assertFalse(driver.writes)
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.serial_windows)

    def test_qt_serial_shared_owner_close_confirmation_and_control_lock(self):
        from PySide6.QtWidgets import QMessageBox
        from src.models.serial_models import SerialSettings
        identifier, dialog = self._open_serial_fixture()
        execution = self.controller.adapter._executions[identifier]
        manager = execution.manager
        manager.acquire_monitor('fixture-other-owner', SerialSettings('COM216'))
        view = dialog.views['vlan116']
        index = dialog.tabs.indexOf(view['page'])
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No):
            dialog.close_tab(index)
            self.wait_for(lambda: not dialog.busy)
        self.assertIn('vlan116', dialog.views)
        manager.acquire_control('fixture-upgrade', SerialSettings('COM216'))
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes), \
             patch('src.ui.qt.blocker_review.show_warning') as warning:
            dialog.close_tab(index)
            self.wait_for(lambda: warning.called and not dialog.busy)
        self.assertIn('vlan116', dialog.views)
        manager.release('fixture-upgrade', 'COM216')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            dialog.close_tab(index)
            self.wait_for(lambda: 'vlan116' not in dialog.views)
        self.assertFalse(self.serial_harness.drivers['COM216'].closed)
        self.assertTrue(dialog.isVisible())
        self.controller.open_serial()
        self.wait_for(lambda: 'vlan116' in dialog.views and not dialog.busy)
        self.assertIn('未打开', dialog.views['vlan116']['status'].text())
        self.assertEqual(len(self.serial_harness.sessions), 2)
        dialog.open_button.click()
        self.wait_for(lambda: not dialog.busy and '监控中' in dialog.views['vlan116']['status'].text())
        # COM222 is now first: let its real close ticket complete, then refuse
        # the terminal's release on the reshown, shared COM216 tab.
        release = manager.release

        def release_monitor(owner, port, **options):
            if port == 'COM216':
                raise OSError('fixture release refused')
            return release(owner, port, **options)

        with patch.object(manager, 'release', side_effect=release_monitor), \
                patch('src.ui.qt.blocker_review.show_warning') as warning:
            dialog.close()
            self.wait_for(lambda: warning.called and not dialog.busy)
        self.wait_for(lambda: 'vlan122' not in dialog.views and not dialog.detaching and dialog.stop_button.isEnabled())
        self.assertTrue(dialog.isVisible())
        self.assertIn('监控中', dialog.views['vlan116']['status'].text())
        self.assertTrue(self.serial_harness.drivers['COM222'].closed)
        dialog.close()
        self.wait_for(lambda: identifier not in self.controller.serial_windows)
        self.assertFalse(self.serial_harness.drivers['COM216'].closed)
        manager.release('fixture-other-owner', 'COM216')

    def test_qt_serial_window_minimize_and_pin_preserve_live_session(self):
        from ctypes import WinDLL, wintypes
        from PySide6.QtWidgets import QLabel
        from src.ui.qt.window_placement import current_placement

        self._install_caption_icon_fixture()

        user32 = WinDLL('user32')
        user32.GetWindowLongW.argtypes = (wintypes.HWND, wintypes.INT)
        user32.GetWindowLongW.restype = wintypes.LONG
        user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
        user32.GetWindow.restype = wintypes.HWND
        user32.IsIconic.argtypes = (wintypes.HWND,)
        user32.IsIconic.restype = wintypes.BOOL
        user32.SendMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.SendMessageW.restype = wintypes.LPARAM

        identifier, dialog = self._open_serial_fixture()
        for action in (dialog.open_button, dialog.stop_button, dialog.directory_button):
            self.assertTrue(action.isVisibleTo(dialog))
            self.assertIs(action.parentWidget(), dialog.header)
        self.assertLess(dialog.header.geometry().bottom(), dialog.path.geometry().top())
        self.assertEqual(dialog.tabs.geometry().top() - dialog.path.geometry().bottom() - 1, 6)
        session = self.serial_harness.sessions['COM222']
        driver = self.serial_harness.drivers['COM222']
        view = dialog.views['vlan122']
        dialog.tabs.setCurrentWidget(view['page'])
        output = view['output']
        driver.input.put(('\n'.join(f'pin fixture {n}' for n in range(240)) + '\n').encode())
        self.wait_for(lambda: 'pin fixture 239' in output.toPlainText())
        output.verticalScrollBar().setValue(output.verticalScrollBar().maximum() // 2)
        self._capture_serial(dialog, 'serial-terminal-layout.png')
        line = output.firstVisibleBlock().text()
        geometry = dialog.geometry()
        placement = current_placement(dialog)

        def extended_style():
            return user32.GetWindowLongW(int(dialog.winId()), -20)  # GWL_EXSTYLE

        hwnd = int(dialog.winId())
        self.assertTrue(user32.GetWindowLongW(hwnd, -16) & 0x20000)  # WS_MINIMIZEBOX
        self.assertFalse(user32.GetWindow(hwnd, 4))  # GW_OWNER
        self.assertFalse(extended_style() & 0x88)  # WS_EX_TOOLWINDOW | WS_EX_TOPMOST

        menu = dialog.create_output_menu('vlan122')
        self.assertNotIn(dialog.pin_action, menu.actions())
        menu.deleteLater()
        action = dialog.pin_action
        self.assertTrue(action.isCheckable())
        self.assertFalse(action.isChecked())
        self.assertTrue(dialog.pin_button.isVisible())
        self._assert_pinnable_caption(dialog, user32)
        self._assert_pin_switch_no_flash(dialog, user32)
        dialog.pin_button.click()
        self.wait_for(lambda: extended_style() & 0x8)  # WS_EX_TOPMOST
        self.assertEqual(dialog.geometry(), geometry)
        self.assertEqual(dialog.active, 'vlan122')
        self.assertEqual(output.firstVisibleBlock().text(), line)
        self._assert_caption_frame(dialog)
        self._capture_serial(dialog._caption, 'serial-terminal-caption.png')

        dialog.caption_minimize.click()
        self.wait_for(lambda: dialog.isMinimized() and user32.IsIconic(int(dialog.winId())))
        self.assertEqual(current_placement(dialog), placement)
        self.assertFalse(self.window.isMinimized())
        driver.input.put(b'recorded while minimized\n')
        self.wait_for(lambda: 'recorded while minimized' in session.log_path.read_text(encoding='utf-8'))
        self.assertIs(self.serial_harness.sessions['COM222'], session)
        self.assertFalse(driver.closed)

        self.controller.submit('create', self.root / 'other-serial', '另一个串口项目')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != identifier)
        other = self.window.selected_project
        self.controller.open_serial()
        self.wait_for(lambda: other in self.controller.serial_windows)
        self.assertFalse(self.controller.serial_windows[other].pin_action.isChecked())
        self.assertTrue(dialog.isMinimized())

        user32.SendMessageW(int(dialog.winId()), 0x112, 0xF120, 0)  # WM_SYSCOMMAND / SC_RESTORE
        self.wait_for(lambda: not dialog.isMinimized() and not user32.IsIconic(int(dialog.winId())))
        self.assertTrue(extended_style() & 0x8)
        self._assert_caption_frame(dialog)
        dialog.showMinimized()
        self.window.select_project(identifier)
        self.controller.open_serial()
        self.wait_for(lambda: not dialog.isMinimized() and 'recorded while minimized' in output.toPlainText())
        self.assertIs(self.controller.serial_windows[identifier], dialog)
        self.assertTrue(action.isChecked())
        self.assertTrue(extended_style() & 0x8)
        self.assertEqual(dialog.geometry(), geometry)
        self.assertEqual(output.firstVisibleBlock().text(), line)

        title = next(widget for widget in dialog.findChildren(QLabel) if widget.text() == dialog.windowTitle())
        self.assertNotEqual(title.contextMenuPolicy(), Qt.ContextMenuPolicy.CustomContextMenu)
        dialog.pin_button.click()
        self.wait_for(lambda: not extended_style() & 0x8)
        self.assertEqual(dialog.geometry(), geometry)
        self.assertEqual(dialog.active, 'vlan122')
        self.assertEqual(output.firstVisibleBlock().text(), line)
        self._assert_caption_frame(dialog)
        messages = {'[串口日志] 已置顶', '[串口日志] 已取消置顶', '[串口日志] 已最小化', '[串口日志] 已恢复窗口'}
        self.wait_for(lambda: messages <= {entry.message for entry in self.window.logs.entries
                                           if entry.project_id == identifier})

        dialog.showMinimized()
        self.wait_for(dialog.isMinimized)
        self.window.close()
        self.wait_for(lambda: self.controller.adapter.closed.is_set() and not self.window.isVisible())
        self.assertFalse(self.controller.serial_windows)
        self.assertTrue(driver.closed)

    def test_qt_serial_tab_menu_opens_clicked_target_log_directory(self):
        identifier, dialog = self._open_serial_fixture(open_all=False)
        first, second = dialog.views['vlan116'], dialog.views['vlan122']
        bar = dialog.tabs.tabBar()
        dialog.tabs.setCurrentWidget(first['page'])
        original = Path(dialog.path.text())
        requests = []
        dialog.command_requested.connect(lambda action, values: requests.append((action, values)))

        def click_folder(view):
            center = bar.tabRect(dialog.tabs.indexOf(view['page'])).center()
            QTest.mouseClick(dialog.windowHandle(), Qt.RightButton, pos=bar.mapTo(dialog, center))
            self.app.processEvents()
            menu = self.app.activePopupWidget()
            self.assertIsNotNone(menu)
            self.assertIs(menu.parentWidget(), bar)
            self.assertEqual(dialog.active, 'vlan116')
            self.assertEqual([a.text() for a in menu.actions()], ['打开日志保存路径'])
            QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(menu.actions()[0]).center())
            self.wait_for(lambda: not dialog.busy)
            self.assertIsNone(self.app.activePopupWidget())
            self.assertEqual(dialog.active, 'vlan116')
            target = next(key for key, item in dialog.views.items() if item is view)
            self.assertEqual(requests[-1], ('folder', dict(token=dialog.token, target=target, port=view['port'])))

        with patch('src.services.qt_serial_terminal.os.startfile') as open_folder:
            click_folder(second)
            open_folder.assert_called_once_with(str(original))
            self.assertFalse(self.serial_harness.sessions)
            QTest.mouseClick(dialog.open_button, Qt.LeftButton)
            self.wait_for(lambda: not dialog.busy and len(self.serial_harness.sessions) == 2)
            dialog.request('directory', dict(path=str(self.root / 'new serial logs')))
            self.wait_for(lambda: not dialog.busy and Path(dialog.path.text()) != original)
            driver = self.serial_harness.drivers['COM216']
            driver.input.put(b'live folder menu fixture\n')
            self.wait_for(lambda: 'live folder menu fixture' in first['output'].toPlainText())
            open_folder.reset_mock()
            click_folder(second)
            open_folder.assert_called_once_with(str(original))
            self.assertFalse(driver.closed)
            self.assertFalse(driver.writes)
            self.assertEqual(len(self.serial_harness.sessions), 2)
            self.assertIn('live folder menu fixture', first['output'].toPlainText())

    def test_qt_serial_scrollbar_menu_uses_chinese_and_scrolls(self):
        _, dialog = self._open_serial_fixture()
        view = dialog.views['vlan116']
        dialog.tabs.setCurrentWidget(view['page'])
        output = view['output']
        driver = self.serial_harness.drivers['COM216']
        driver.input.put(('\n'.join(f'fixture line {n}' for n in range(600)) + '\n').encode())
        self.wait_for(lambda: 'fixture line 599' in output.toPlainText())
        bar = output.verticalScrollBar()
        self.wait_for(bar.isVisible)
        low, high = bar.minimum(), bar.maximum()
        middle = (low + high) // 2
        self.assertGreater(high - low, 2 * bar.pageStep())

        def open_menu(scrollbar, position):
            QTest.mouseClick(dialog.windowHandle(), Qt.RightButton, pos=scrollbar.mapTo(dialog, position))
            self.app.processEvents()
            menu = self.app.activePopupWidget()
            self.assertIsNotNone(menu)
            self.assertIs(menu.parentWidget(), scrollbar)
            return menu

        def click_action(menu, title):
            action = next(action for action in menu.actions() if action.text() == title)
            QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
            self.assertIsNone(self.app.activePopupWidget())

        center = bar.rect().center()
        bar.setValue(middle)
        menu = open_menu(bar, center)
        self.assertEqual([None if action.isSeparator() else action.text() for action in menu.actions()], [
            '滚动到此处', None, '滚动到顶部', '滚动到底部', None,
            '向上翻页', '向下翻页', None, '向上滚动一行', '向下滚动一行',
        ])
        QTest.keyClick(menu, Qt.Key_Escape)
        self.assertIsNone(self.app.activePopupWidget())
        self.assertEqual(bar.value(), middle)

        for title, expected in (
            ('滚动到顶部', low), ('滚动到底部', high),
            ('向上翻页', middle - bar.pageStep()), ('向下翻页', middle + bar.pageStep()),
            ('向上滚动一行', middle - bar.singleStep()), ('向下滚动一行', middle + bar.singleStep()),
        ):
            with self.subTest(action=title):
                bar.setValue(middle)
                click_action(open_menu(bar, center), title)
                self.assertEqual(bar.value(), expected)

        bar.setValue(low)
        click_action(open_menu(bar, center), '滚动到此处')
        self.assertGreater(bar.value(), low + (high - low) // 3)
        self.assertLess(bar.value(), high - (high - low) // 3)

    def test_qt_serial_scroll_project_switch_and_exit_wait_for_reader(self):
        identifier, dialog = self._open_serial_fixture()
        view = dialog.views['vlan116']
        session = self.serial_harness.sessions['COM216']
        driver = self.serial_harness.drivers['COM216']
        driver.input.put(('\n'.join('fixture line ' + str(n) for n in range(600)) + '\n').encode())
        self.wait_for(lambda: 'fixture line 599' in view['output'].toPlainText())
        bar = view['output'].verticalScrollBar()
        bar.setValue(bar.maximum() // 2)
        position = bar.value()
        driver.input.put(b'reading-tail\n')
        self.wait_for(lambda: 'reading-tail' in view['output'].toPlainText())
        self.assertEqual(bar.value(), position)
        anchor = view['output'].firstVisibleBlock().text()
        view['output'].document().setMaximumBlockCount(650)
        dialog.append_output(view['output'], '\n'.join('trim fixture ' + str(n) for n in range(100)) + '\n')
        self.assertEqual(view['output'].firstVisibleBlock().text(), anchor)
        view['output'].document().setMaximumBlockCount(5000)
        bar.setValue(bar.maximum())
        driver.input.put(b'follow-tail\n')
        self.wait_for(lambda: 'follow-tail' in view['output'].toPlainText())
        self.assertEqual(bar.value(), bar.maximum())
        self.controller.submit('create', self.root / 'other-project', '切页目标项目')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != identifier)
        self.window.show_dashboard()
        self.assertIs(self.controller.serial_windows[identifier], dialog)
        self.assertFalse(driver.closed)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def blocked(event):
            if event.direction == 'RX':
                entered.set()
                release.wait(3)
        session.subscribe(blocked)
        driver.input.put(b'final-half-line')
        self.assertTrue(entered.wait(2))
        self.window.close()
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        self.app.processEvents()
        self.assertTrue(ticks)
        self.assertTrue(self.window.isVisible())
        self.assertFalse(self.controller.adapter.closed.is_set())
        release.set()
        self.wait_for(lambda: self.controller.adapter.closed.is_set())
        self.wait_for(lambda: not self.window.isVisible())
        self.assertTrue(driver.closed)
        self.assertIn('RX final-half-line', session.log_path.read_text(encoding='utf-8'))

    def test_qt_postrun_resume_shows_waiting_and_cancels_remaining_channels(self):
        from PySide6.QtWidgets import QMessageBox
        from qt_execution_fakes import ControlledResumePipeline

        _, identifier = self._configured_execution(numbers=(1, 7, 9, 11))
        harness = ControlledResumePipeline()
        harness.recovery_gates = {n: threading.Event() for n in (7, 9, 11)}
        self.addCleanup(harness.release_recovery.set)
        self.addCleanup(harness.finish.set)
        self.window.select_project(identifier)
        detail = self.window.detail
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        yes = QMessageBox.StandardButton.Yes

        def submit(number):
            detail.channel_context_menu(number, detail.channels.mapToGlobal(QPoint(6, 6)))
            self.wait_for(detail.recovery_menu.isVisible)
            self.assertTrue(detail.recovery_action.isEnabled())
            detail.recovery_menu.hide()
            detail.recovery_action.trigger()

        with patch('src.services.capability_device_services.PipelineOrchestrator', harness.factory), \
                patch('src.services.legacy_power_test_service.run_legacy_power_test', harness.run_after_exit), \
                patch('src.ui.qt.workspace_controller.review_execution', return_value=yes), \
                patch('PySide6.QtWidgets.QMessageBox.question', return_value=yes) as prompt:
            self.controller.start_test()
            self.wait_for(harness.started.is_set)
            harness.finish.set()
            self.wait_for(lambda: detail.project.state == 'failed' and detail.project.channels[6].can_resume)
            submit(7)
            self.wait_for(lambda: harness.recovering.is_set() and 'DUT07 · 续跑中' in detail.stage.text())
            submit(11)
            self.wait_for(lambda: detail.project.resume_waiting == (11,))
            self.assertIn('加入等待队列', prompt.call_args.args[2])
            submit(9)
            self.wait_for(lambda: detail.project.resume_waiting == (11, 9))
            self.assertFalse(detail.project.channels[10].can_resume)
            self.assertEqual(len(harness.recovery_calls), 1)
            self.assertIn('排队 DUT11、DUT09', detail.stage.text())
            if output:
                self.assertTrue(self.window.grab().save(str(Path(output) / 'resume-queue-waiting.png')))
            harness.recovery_gates[7].set()
            self.wait_for(lambda: len(harness.recovery_calls) == 2 and 'DUT11 · 续跑中' in detail.stage.text())
            self.assertEqual(detail.project.resume_waiting, (9,))
            QTest.mouseClick(detail.stop_button, Qt.MouseButton.LeftButton)
            self.wait_for(harness.observed_stop.is_set)
            self.assertIn('取消等待续跑的通道：DUT09', prompt.call_args.args[2])
            harness.recovery_gates[11].set()
            self.wait_for(lambda: '续跑已停止' in detail.stage.text() and not detail.project.active_task_count)
            self.assertEqual(detail.project.resume_waiting, ())
            self.assertEqual(detail.project.state, 'failed')
            self.assertEqual([request.channels[0].number for request, _ in harness.recovery_calls], [7, 11])
            if output:
                self.assertTrue(self.window.grab().save(str(Path(output) / 'resume-queue-stopped.png')))

    def test_qt_channel_log_menu_preserves_project_and_current_wifi_attempt(self):
        from PySide6.QtWidgets import QMessageBox
        from qt_execution_fakes import ControlledResumePipeline

        _, identifier = self._configured_execution()
        harness = ControlledResumePipeline()
        self.addCleanup(harness.finish.set)
        self.addCleanup(harness.release_recovery.set)
        detail = self.window.detail
        self.window.select_project(identifier)
        with patch('src.services.capability_device_services.PipelineOrchestrator', harness.factory), \
                patch('src.services.qt_power_logs.os.startfile') as shell_open:
            with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes):
                self.controller.start_test()
                self.wait_for(harness.started.is_set)
            session = harness.session
            directory = session.request.tool_root / 'test_results/device_7'
            directory.mkdir(parents=True)
            power = directory / 'device_7_command_results_20261120220000.log'
            wifi = directory / 'device_7_wifi_20261120220000.log'
            power.write_text('合成开关机结果', encoding='utf-8')
            wifi.write_text('原尝试 WiFi 记录', encoding='utf-8')
            session.observe(dict(type='wifi_log_created', run_id=session.run_id, channel=7, attempt=0, path=str(wifi)))

            tile = detail.channels.tiles[1]
            tile.customContextMenuRequested.emit(tile.rect().center())
            self.wait_for(detail.recovery_menu.isVisible)
            self.assertEqual(detail.recovery_action.data(), (identifier, 7))
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(detail.recovery_menu.grab().save(str(Path(output) / 'power-log-channel-menu.png')))
            detail.recovery_menu.hide()
            detail.power_log_actions['power'].trigger()
            self.wait_for(lambda: shell_open.call_count == 1)
            shell_open.assert_called_once_with(str(power))

            detail.set_channel_mode(1)
            table = detail.channel_table
            index = detail.channel_model.index(1, 0)
            table.scrollTo(index)
            self.app.processEvents()
            table.customContextMenuRequested.emit(table.visualRect(index).center())
            self.wait_for(detail.recovery_menu.isVisible)
            detail.recovery_menu.hide()
            self.assertEqual(detail.recovery_action.data(), (identifier, 7))
            detail.power_log_actions['wifi'].trigger()
            self.wait_for(lambda: shell_open.call_count == 2)
            self.assertEqual(shell_open.call_args.args, (str(wifi),))

            with session.lock:
                session.attempts[7] = 1
            detail.power_log_actions['wifi'].trigger()
            self.wait_for(lambda: '本次执行尝试尚未生成 WiFi 日志' in self.window.statusBar().currentMessage())
            self.assertEqual(shell_open.call_count, 2)
            self.controller.submit('create', self.root / 'log-other', '不同日志项目')
            self.wait_for(lambda: len(self.window.projects) == 2)
            other = next(p.project_id for p in self.window.projects if p.project_id != identifier)
            self.window.select_project(other)
            new_wifi = directory / 'device_7_wifi_20261120220100_resume1.log'
            new_wifi.write_text('当前尝试 WiFi 记录', encoding='utf-8')
            session.observe(dict(type='wifi_log_created', run_id=session.run_id, channel=7, attempt=1, path=str(new_wifi)))
            detail.power_log_actions['wifi'].trigger()
            self.wait_for(lambda: shell_open.call_count == 3)
            self.assertEqual(shell_open.call_args.args, (str(new_wifi),))
            self.assertEqual(self.window.selected_project, other)
            self.assertEqual(wifi.read_text(encoding='utf-8'), '原尝试 WiFi 记录')
            self.assertFalse(harness.finish.is_set())
            harness.finish.set()
            self.wait_for(lambda: not self.controller.adapter._service.resources.owners)

    def test_qt_channel_history_follows_original_batch_and_after_run_resume(self):
        from PySide6.QtWidgets import QMessageBox
        from qt_execution_fakes import ControlledResumePipeline

        _, identifier = self._configured_execution()
        harness = ControlledResumePipeline()
        self.addCleanup(harness.finish.set)
        self.addCleanup(harness.release_recovery.set)
        detail = self.window.detail
        history = self.controller.channel_history
        self.window.select_project(identifier)
        yes = QMessageBox.StandardButton.Yes
        with patch('src.services.capability_device_services.PipelineOrchestrator', harness.factory), \
                patch('src.services.legacy_power_test_service.run_legacy_power_test', harness.run_after_exit):
            with patch('src.ui.qt.workspace_controller.review_execution', return_value=yes):
                self.controller.start_test()
                self.wait_for(harness.started.is_set)
            self.wait_for(lambda: detail.project.power_history_job and detail.project.channels[6].detail == '模拟状态')
            parent = detail.project.power_history_job
            tile = detail.channels.tiles[1]
            tile.customContextMenuRequested.emit(tile.rect().center())
            self.wait_for(detail.recovery_menu.isVisible)
            self.assertEqual(detail.channel_history_action.data(), (identifier, parent, 7))
            detail.recovery_menu.hide()
            detail.channel_history_action.trigger()
            self.wait_for(lambda: history.dialog is not None and '暂无' in history.dialog.feedback.text())
            dialog = history.dialog
            self.assertFalse(dialog.isModal())
            self.assertTrue(dialog.body.isReadOnly())
            record = harness.session.callbacks['on_channel_history']
            record(1, 2, 'failed', '其它通道的原因')
            record(7, 3, 'retry', '5 GHz 扫描超时 <原始原因>')
            record(7, 3, 'failed', '5 GHz 无法连接')
            self.wait_for(lambda: '5 GHz 无法连接' in dialog.body.toPlainText())
            self.assertEqual(dialog.body.toPlainText().splitlines(),
                ['第 3 轮｜重试：5 GHz 扫描超时 <原始原因>', '第 3 轮｜失败：5 GHz 无法连接'])

            self.controller.submit('create', self.root / 'history-other', '其它历史项目')
            self.wait_for(lambda: len(self.window.projects) == 2)
            other = next(p.project_id for p in self.window.projects if p.project_id != identifier)
            self.window.select_project(other)
            self.assertIs(history.dialog, dialog)
            harness.finish.set()
            self.window.select_project(identifier)
            self.wait_for(lambda: detail.project.state == 'failed' and detail.project.channels[6].can_resume)
            with patch.object(QMessageBox, 'question', return_value=yes):
                self.controller.resume_channel(identifier, 7)
                self.wait_for(harness.recovering.is_set)
            record(7, 4, 'resume', '从失败轮次继续')
            record(7, 4, 'success', '续跑原业务回调已记录结果')
            harness.release_recovery.set()
            self.wait_for(lambda: '重试后成功' in dialog.body.toPlainText() and not detail.project.active_task_count)
            self.assertEqual(dialog.target, (identifier, parent, 7))
            self.assertIn('第 4 轮｜续跑', dialog.body.toPlainText())
            self.assertNotIn('其它通道', dialog.body.toPlainText())
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / 'channel-retry-history.png')))

        new_run = ControlledResumePipeline()
        self.addCleanup(new_run.finish.set)
        devices = self.controller.adapter._executions[identifier].capabilities.devices
        self.wait_for(lambda: detail.project.can_start)
        with patch.object(devices, 'pipeline_factory', new_run.factory), \
                patch('src.ui.qt.workspace_controller.review_execution', return_value=yes):
            self.controller.start_test()
            self.wait_for(lambda: new_run.started.is_set() and history.dialog is None)
            self.assertNotEqual(detail.project.power_history_job, parent)
            self.controller.channel_history.open(identifier, parent, 7)
            self.assertIsNone(history.dialog)
            new_run.finish.set()
            self.wait_for(lambda: not detail.project.active_task_count)

    def test_qt_resume_matrix_list_confirmation_and_after_run_progress(self):
        from PySide6.QtWidgets import QMessageBox
        from qt_execution_fakes import ControlledResumePipeline
        _, identifier = self._configured_execution()
        harness = ControlledResumePipeline()
        self.addCleanup(harness.release_recovery.set)
        self.addCleanup(harness.finish.set)
        detail = self.window.detail
        self.window.select_project(identifier)
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')

        def ready():
            return any(row.number == 7 and row.can_resume for row in self.window.projects[0].channels)

        with patch('src.services.capability_device_services.PipelineOrchestrator', harness.factory), \
                patch('src.services.legacy_power_test_service.run_legacy_power_test', harness.run_after_exit):
            with patch('src.ui.qt.workspace_controller.review_execution', return_value=yes):
                self.controller.start_test()
                self.wait_for(harness.started.is_set)
            self.wait_for(ready)
            self.assertFalse(detail.project.channels[0].can_resume)
            tile = detail.channels.tiles[1]
            tile.customContextMenuRequested.emit(tile.rect().center())
            self.wait_for(detail.recovery_menu.isVisible)
            self.assertTrue(detail.recovery_action.isEnabled())
            if output:
                self.assertTrue(detail.recovery_menu.grab().save(str(Path(output) / 'resume-channel-menu.png')))
            detail.recovery_menu.hide()
            with patch('PySide6.QtWidgets.QMessageBox.question', return_value=no) as prompt:
                detail.recovery_action.trigger()
                self.wait_for(lambda: prompt.called)
            self.assertEqual(prompt.call_args.args[1], '确认通道续跑')
            self.assertEqual(prompt.call_args.args[-1], no)
            self.assertIn('第 4/100 轮', prompt.call_args.args[2])
            self.assertTrue(harness.commands.empty())
            harness.finish.set()
            self.wait_for(lambda: self.window.projects[0].state == 'failed' and ready())
            detail.set_channel_mode(1)
            table = detail.channel_table
            index = detail.channel_model.index(1, 0)
            table.scrollTo(index)
            self.app.processEvents()
            table.customContextMenuRequested.emit(table.visualRect(index).center())
            self.wait_for(detail.recovery_menu.isVisible)
            self.assertEqual(detail.recovery_action.data(), (identifier, 7))
            detail.recovery_menu.hide()
            with patch('PySide6.QtWidgets.QMessageBox.question', return_value=yes):
                detail.recovery_action.trigger()
                self.wait_for(lambda: harness.recovering.is_set() and '续跑中' in detail.stage.text())
            self.assertTrue(detail.stop_button.isEnabled())
            self.assertEqual(detail.project.state, 'failed')
            harness.release_recovery.set()
            self.wait_for(lambda: '续跑完成' in detail.stage.text() and not detail.project.active_task_count)
        self.assertFalse(detail.stop_button.isEnabled())
        self.assertEqual(detail.project.state, 'failed')
        self.assertIn('执行失败', detail.stage.text())
        self.assertEqual(detail.project.progress, 100)
        self.app.processEvents()
        self.assertGreaterEqual(detail.percent.contentsRect().width(),
            detail.percent.fontMetrics().horizontalAdvance('100%'))
        self.assertEqual(detail.project.channels[6].cycle, 100)
        self.assertEqual(detail.project.channels[0].cycle, 100)
        self.assertEqual([entry.number for entry in harness.recovery_calls[0][0].channels], [7])
        if output:
            self.assertTrue(self.window.grab().save(str(Path(output) / 'resume-channel-finished.png')))

    def test_qt_pipeline_choices_prestart_original_serial_terminal_before_environment(self):
        from PySide6.QtWidgets import QCheckBox, QMessageBox
        from qt_serial_fakes import SerialHarness
        from src.models.capabilities import CapabilityError
        from src.services.pipeline_orchestrator import PipelineOrchestrator
        _, identifier = self._configured_execution()
        serial = SerialHarness().start()
        self.addCleanup(serial.stop)
        self.window.detail.pipeline_button.click()
        self.wait_for(lambda: identifier in self.controller.pipeline_windows
                      and bool(self.controller.pipeline_windows[identifier].ready))
        dialog = self.controller.pipeline_windows[identifier]
        execution = self.controller.adapter._executions[identifier]
        execution.capabilities.devices.pipeline_factory = PipelineOrchestrator
        self.assertEqual(tuple(dialog.checks), ('env_check', 'serial_terminal', 'legacy_power_test'))
        self.assertEqual([check.text() for check in dialog.findChildren(QCheckBox)], [
            '1. 环境线路检查', '2. 串口日志', '3. 执行开关机测试',
        ])
        self.assertEqual(dialog.selection(), ())
        self.assertFalse(dialog.start_button.isEnabled())
        for code in ('env_check', 'serial_terminal'):
            dialog.checks[code].setChecked(True)
        self.wait_for(dialog.start_button.isEnabled)
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'pipeline-options.png')))
        no, yes = QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=no) as refuse:
            dialog.start_button.click()
            self.wait_for(lambda: refuse.called and execution.pending is None)
        self.assertFalse(serial.sessions)
        summary = refuse.call_args.args[2].summary
        self.assertIn('串口日志 → 环境线路检查', summary)
        self.assertIn('子任务', summary)
        self.assertNotIn('管道', summary)

        # Verification can fail after the operator has already confirmed.
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=yes), \
                patch.object(QMessageBox, 'warning') as warn, \
                patch.object(execution, '_verify_nics', side_effect=CapabilityError(
                    'configuration_changed', '确认后网卡配置已变化，未执行')):
            self.wait_for(dialog.start_button.isEnabled)
            dialog.start_button.click()
            self.wait_for(lambda: warn.called and execution.pending is None)
        self.assertIn('确认后网卡配置已变化', warn.call_args.args[2])
        self.assertTrue(dialog.isVisible())
        self.assertFalse(serial.sessions)
        self.assertFalse(execution.jobs)
        entered = []

        def environment(_):
            self.assertEqual(set(serial.sessions), {'COM1', 'COM7'})
            entered.append(True)

        with patch('src.ui.qt.workspace_controller.review_execution', return_value=yes), \
                patch.object(PipelineOrchestrator, '_run_env_check', environment):
            self.wait_for(dialog.start_button.isEnabled)
            dialog.start_button.click()
            self.wait_for(lambda: entered and identifier in self.controller.serial_windows
                          and '环境线路检查完成' in dialog.feedback.text() and not dialog.isVisible())
        # The job publishes its terminal result before releasing resources and exiting.
        self.wait_for(lambda: execution.idle)
        self.assertTrue(execution.terminal.tabs['vlan107']['path'])
        self.assertFalse(dialog.isVisible())
        self.controller.open_pipeline()
        self.wait_for(lambda: dialog.isVisible() and dialog.start_button.isEnabled())
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'pipeline-completed.png')))

    def test_qt_disjoint_project_power_starts_and_stop_is_project_scoped(self):
        from PySide6.QtWidgets import QMessageBox
        from src.ui.qt.project_stages import MONITOR, PREPARE
        from line_check_assistant.config_store import ChannelConfigStore
        from qt_execution_fakes import ControlledPipeline, configure_project

        first_engine, first = self._configured_execution(numbers=(1,))
        workspace = self.controller.adapter._service
        self.controller.submit('create', self.root / 'second-power', '第二电源项目')
        self.wait_for(lambda: len(self.window.projects) == 2)
        second = next(p.project_id for p in self.window.projects if p.project_id != first)
        context = workspace.projects.opened[second]
        nics = configure_project(workspace, context, numbers=(8,))
        store = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
        store.save(store.load(), 'COM803')
        workspace.projects.save(context)
        self.controller.submit('refresh')
        self.window.select_project(first)
        second_engine = ControlledPipeline()
        try:
            with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes), \
                  patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
                self.wait_for(self.window.detail.start_button.isEnabled)
                self.window.detail.start_button.click()
                self.wait_for(first_engine.started.is_set)
                self.window.select_project(second)
                self.wait_for(lambda: self.window.detail.project.parallel_power_available)
                self.assertTrue(self.window.detail.start_button.isEnabled())
                self.assertTrue(self.window.detail.environment_button.isEnabled())
                workspace.resources.acquire('fixture-conflict', first, '模拟设备验证项目', ('source-ip:192.0.2.8',))
                try:
                    button = self.window.detail.environment_button
                    self.wait_for(lambda: not button.isEnabled() and '192.0.2.8' in button.toolTip())
                    self.assertIn('模拟设备验证项目', button.toolTip())
                    self.assertTrue(self.window.detail.start_button.isEnabled())
                finally:
                    workspace.resources.release('fixture-conflict')
                self.wait_for(button.isEnabled)
                line = ControlledPipeline()
                line.finish.set()
                with patch('src.core.network_adapter.read_adapter_identities', return_value=nics), \
                        patch('src.services.line_check_resources.adapters_ipv4', return_value=[]), \
                        patch('src.services.capability_device_services.PipelineOrchestrator', line.factory):
                    button.click()
                    self.wait_for(line.started.is_set)
                    self.assertEqual(line.calls[0][1], {'env_check'})
                    self.wait_for(lambda: self.window.detail.project.task_operation == 'network.line_check'
                                  and self.window.detail.project.state == 'completed'
                                  and self.window.detail.start_button.isEnabled())
                    self.assertFalse(first_engine.stop_observed.is_set())
                devices = self.controller.adapter._executions[second].capabilities.devices
                with patch('src.core.network_adapter.read_adapter_identities', return_value=nics), \
                        patch.object(devices, 'pipeline_factory', second_engine.factory):
                    self.window.detail.start_button.click()
                    self.wait_for(second_engine.started.is_set)
                self.wait_for(lambda: all(p.state == 'running' for p in self.window.projects))
                self.wait_for(lambda: self.window.detail.phase_tabs.currentIndex() == MONITOR)
                self.assertEqual(self.window.detail.project.task_operation, 'aging.start')
                self.window.show_dashboard()
                directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
                if directory:
                    self.app.processEvents()
                    self.assertTrue(self.window.grab().save(str(Path(directory) / 'parallel-power-projects.png')))
                self.window.select_project(first)
                self.window.detail.stop_button.click()
                self.wait_for(first_engine.stop_observed.is_set)
                first_engine.release_stop.set()
                self.wait_for(lambda: self.window.detail.project.state == 'stopped')
                self.window.select_project(second)
                self.assertEqual(self.window.detail.project.state, 'running')
                self.assertFalse(second_engine.stop_observed.is_set())
                self.window.detail.phase_tabs.setCurrentIndex(PREPARE)
                second_engine.finish.set()
                self.wait_for(lambda: self.window.detail.project.state == 'completed')
                self.wait_for(self.window.detail.view_result.isVisible)
                self.assertEqual(self.window.detail.phase_tabs.currentIndex(), PREPARE)
                self.assertIn('开关机挂测已结束', self.window.detail.view_result.text())
        finally:
            first_engine.finish.set()
            first_engine.release_stop.set()
            second_engine.finish.set()
            second_engine.release_stop.set()

    def test_qt_start_switch_stop_and_exit_wait_for_original_job(self):
        from datetime import datetime
        from PySide6.QtWidgets import QMessageBox
        engine, identifier = self._configured_execution()
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes), \
              patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(self.window.detail.start_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: engine.started.is_set())
            self.wait_for(lambda: self.window.projects[0].progress == 68)
            detail = self.window.detail
            self.wait_for(lambda: 'fixture stage' in detail.channels.tiles[0].toolTip())
            self.assertIn('已完成 68 轮', detail.channels.tiles[0].text())
            self.assertIn('最近上报：fixture stage', detail.channel_model.index(0, 1).data())
            detail.channels.tiles[0].click()
            from PySide6.QtWidgets import QLabel
            snapshot = detail.dialogs[-1]
            fields = [widget.text() for widget in snapshot.findChildren(QLabel)]
            self.assertIn('最近上报阶段', fields)
            self.assertEqual(fields.count('fixture stage'), 1)
            self.assertIn('目标轮次', fields)
            self.assertIn('100', fields)
            directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if directory:
                self.assertTrue(snapshot.grab().save(str(Path(directory) / 'channel-reported-stage.png')))
            snapshot.close()
            self.window.set_mode_message('模拟设备验证 · 原任务服务（不连接硬件）')
            self.assertTrue(self.window.detail.stop_button.isEnabled())
            self.assertFalse(self.window.detail.start_button.isEnabled())
            self.assertEqual(self.window.projects[0].active_task_count, 1)
            job = self.window.projects[0].run_id
            ledger = self.controller.adapter._service.status
            with ledger.lock:
                started = datetime.fromtimestamp(ledger.records[job]['started_at'])
            expected_start = '开始于 ' + started.strftime('%Y-%m-%d %H:%M:%S')
            self.assertIn(expected_start, self.window.detail.metadata.text())
            self.window.show_dashboard()
            self.app.processEvents()
            self.window.select_project(identifier)
            self.assertEqual(self.window.projects[0].run_id, job)
            self.assertIn(expected_start, self.window.detail.metadata.text())
            self.assertEqual(len(engine.calls), 1)
            self.assertFalse(engine.stop_observed.is_set())
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.window.resize(1366, 768)
                self.app.processEvents()
                self.assertTrue(self.window.grab().save(str(Path(output) / 'power-test-running.png')))
            QTest.mouseClick(self.window.detail.stop_button, Qt.MouseButton.LeftButton)
            self.assertFalse(detail.stop_button.isEnabled())
            self.assertEqual(detail.stop_button.text(), '正在提交…')
            self.wait_for(lambda: engine.stop_observed.is_set())
            self.wait_for(lambda: self.window.projects[0].state == 'stopping')
            self.assertEqual(detail.stop_button.text(), '安全收尾中')
            self.assertFalse(detail.stop_button.isEnabled())
            with patch.object(self.controller, 'submit') as submit:
                self.controller.stop_test()
                submit.assert_not_called()
            self.assertTrue(self.controller.adapter._service.resources.owners)
            if output:
                self.assertTrue(self.window.grab().save(str(Path(output) / 'power-test-stopping.png')))
            ticks = []
            QTimer.singleShot(0, lambda: ticks.append(True))
            self.window.close()
            self.app.processEvents()
            self.assertTrue(ticks)
            self.assertTrue(self.window.isVisible())
            self.assertFalse(self.controller.adapter.closed.is_set())
            engine.release_stop.set()
            self.wait_for(lambda: self.controller.adapter.closed.is_set())
            self.wait_for(lambda: not self.window.isVisible())
            self.assertFalse(self.controller.adapter.thread.is_alive())

    def test_qt_operator_stop_waits_for_original_process_receipt(self):
        from threading import Event
        from PySide6.QtWidgets import QMessageBox
        from qt_execution_fakes import mock_power_interfaces
        from src.services import legacy_power_test_service as legacy
        from src.services.pipeline_orchestrator import PipelineOrchestrator
        from test_legacy_power_test_service import _CompletedProcess, _FakeProcessContext
        _, project = self._configured_execution(numbers=(1,))
        saved_project = self.controller.adapter._service.projects.opened[project]
        started, stopping, allow_exit = Event(), Event(), Event()

        class SimulatedPowerProcess(_CompletedProcess):
            def start(self):
                started.set()

            def is_alive(self):
                if self._alive and self.args[2].is_set():
                    stopping.set()
                    if allow_exit.is_set():
                        self.args[1].put(dict(type='result', run_id=self.args[4], ok=False,
                                              detail='用户已停止执行开关机测试'))
                        self._alive = False
                return self._alive

        context = _FakeProcessContext()
        with mock_power_interfaces(saved_project), \
                patch('src.services.capability_device_services.PipelineOrchestrator', PipelineOrchestrator), \
                patch.object(legacy, 'multiprocessing') as spawn, \
                patch.object(context, 'Process', side_effect=SimulatedPowerProcess) as process, \
                patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            spawn.get_context.return_value = context
            self.window.detail.start_button.click()
            try:
                self.wait_for(lambda: started.is_set() and self.window.detail.stop_button.isEnabled())
                self.window.detail.stop_button.click()
                self.wait_for(stopping.is_set)
                execution = self.controller.adapter._executions[project]
                self.assertFalse(execution.idle)
                self.assertTrue(execution.workspace.resources.owners)
            finally:
                allow_exit.set()
            self.wait_for(lambda: self.window.projects[0].state == 'stopped')
            self.assertTrue(execution.idle)
            self.assertFalse(execution.workspace.resources.owners)
            row = execution.jobs[execution.latest]['status']
            self.assertEqual((row['state'], row['result']['ok']), ('stopped', False))
            self.assertIn('用户已停止执行开关机测试', row['result']['error'])
            self.assertIs(process.call_args.kwargs['target'], legacy._legacy_start_all_worker)
            # Let Qt lay out the new receipt widgets before checking and capturing them.
            self.app.processEvents()
            detail = self.window.detail
            self.assertTrue(detail.activity.text().startswith('结束于 '))
            self.assertFalse(detail.technical_button.isHidden())
            self.assertFalse(detail.technical_button.isChecked())
            detail.technical_button.click()
            self.app.processEvents()
            from PySide6.QtWidgets import QLabel
            self.assertTrue(any(execution.latest in field.text() and not field.isHidden()
                                for field in detail.configuration.findChildren(QLabel)))
            detail.technical_button.click()
            self.app.processEvents()
            self._capture_serial(self.window, 'power-stopped-receipt.png')

    def test_qt_workspace_power_request_uses_original_confirmation(self):
        from qt_execution_fakes import workspace_action_reply
        from PySide6.QtWidgets import QMessageBox
        from src.models.ai_diagnostics import ProviderProfile

        engine, identifier = self._configured_execution()
        models = self.controller.adapter._service.models
        profile = models.save_profile(ProviderProfile(model='workspace-fixture'), 'fixture-key')
        self.controller.adapter._models().store(None).set_setting('selected_profile', profile.id)
        self.window.show_all_projects()
        self.window.ai_chat_action.trigger()
        chat = self.controller.ai_chat
        self.wait_for(lambda: '' in chat.windows and chat.windows[''].view is not None and not chat.windows[''].busy)
        dialog = chat.windows['']
        dialog.new_button.click()
        self.wait_for(lambda: dialog.view.selected and not dialog.busy)
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=workspace_action_reply('power_preview')) as model, \
                patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.No) as confirm:
            dialog.composer.setPlainText('样机连接好线路了，你可以帮我执行开关机挂测吗？')
            dialog.send_button.click()
            self.wait_for(lambda: confirm.called)
            self.assertIn('DUT01', confirm.call_args.args[2].summary)
            self.assertIn('DUT07', confirm.call_args.args[2].summary)
            self.assertIn('测试轮次=100', confirm.call_args.args[2].summary)
            self.assertEqual(model.call_count, 1)
        self.assertFalse(engine.calls)
        self.assertEqual(self.window.selected_project, identifier)
        panel = chat.windows[identifier]
        self.assertIs(chat.host.stack.currentWidget(), panel)
        with patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=workspace_action_reply('power_preview')) as model, \
                patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes) as confirm:
            panel.composer.setPlainText('开始开关机挂测')
            panel.send_button.click()
            self.wait_for(engine.started.is_set)
            self.assertEqual(confirm.call_count, 1)
            self.assertEqual(len(engine.calls), 1)
            self.assertEqual(model.call_count, 1)
        engine.finish.set()
        self.wait_for(lambda: self.controller.adapter._executions[identifier].idle)

    def test_qt_execution_review_keeps_full_targets_and_safe_default(self):
        from PySide6.QtWidgets import QAbstractItemView, QDialog, QMessageBox
        from src.ui.qt.execution_review import ExecutionReview
        engine, project = self._configured_execution(numbers=tuple(range(1, 9)))
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.No) as ask:
            self.controller.start_test()
            self.wait_for(lambda: ask.called)
        parent, title, prepared = ask.call_args.args
        self.assertEqual(prepared.project_id, project)
        dialog = ExecutionReview(parent, title, prepared)
        dialog.show()
        self.app.processEvents()
        self.assertIn('测试轮次=100', dialog.overview.toPlainText())
        self.assertIn('可能改变设备供电或网卡配置', dialog.risk.text())
        self.assertTrue(dialog.back.isDefault())
        self.assertTrue(dialog.overview.isReadOnly())
        self.assertEqual(dialog.table.editTriggers(), QAbstractItemView.EditTrigger.NoEditTriggers)
        self.assertEqual(dialog.table.rowCount(), 8)
        for number in range(1, 9):
            cells = [dialog.table.item(number - 1, column).text() for column in range(dialog.table.columnCount())]
            self.assertEqual(cells, [f'DUT{number:02d}', f'VLAN{100+number}', f'192.0.2.{number}',
                                     '192.0.2.200', f'COM{number}', f'COM102/CH{number}'])
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'execution-review-targets.png')))
        dialog.resize(565, 420)
        self.app.processEvents()
        for control in (dialog.back, dialog.confirm, dialog.risk):
            self.assertTrue(control.isVisible())
            self.assertTrue(dialog.rect().contains(control.geometry()))
        QTest.keyClick(dialog, Qt.Key.Key_Return)
        self.assertFalse(dialog.isVisible())
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        self.assertFalse(engine.calls)

    def test_qt_declined_confirmation_never_starts_a_job(self):
        from PySide6.QtWidgets import QMessageBox
        engine, identifier = self._configured_execution()
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.No) as question:
            self.controller.start_test()
            self.wait_for(lambda: question.called)
        self.assertFalse(engine.calls)
        execution = self.controller.adapter._executions[identifier]
        self.assertIsNone(execution.capabilities)
        self.assertEqual(self.window.projects[0].active_task_count, 0)

    def test_qt_configuration_changed_during_confirmation_blocks_dispatch(self):
        from PySide6.QtWidgets import QMessageBox
        engine, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[identifier]
        def change_configuration(*args, **kwargs):
            config = context.config_dir / 'test_project_config.ini'
            config.write_bytes(config.read_bytes() + b'\n# changed before local approval\n')
            return QMessageBox.StandardButton.Yes
        with patch('src.ui.qt.workspace_controller.review_execution', side_effect=change_configuration), \
             patch('src.ui.qt.blocker_review.show_warning') as warning:
            self.controller.start_test()
            self.wait_for(lambda: warning.called)
        self.assertFalse(engine.calls)
        self.assertIn('配置', warning.call_args.args[2])
        self.assertIsNone(self.controller.adapter._executions[identifier].capabilities)
        self.assertEqual(self.window.projects[0].active_task_count, 0)

    def test_qt_blocker_review_opens_original_project_and_marks_missing_dut_channels(self):
        from PySide6.QtWidgets import QMessageBox
        from src.services.project_profile_store import write_project_profile

        engine, identifier = self._configured_execution((1, 2, 7))
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[identifier]
        write_project_profile(context.config_dir, dict(test_type='power_cycle', duts=[],
                                                      type_config=dict(target_cycles=100)))
        workspace.projects.save(context)
        self.controller.submit('create', self.root / 'other-review-project', '另一项目')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != identifier)
        other = self.window.selected_project

        def latest_warning():
            return next((box for box in self.window.findChildren(QMessageBox) if box.isVisible()), None)

        for navigate in (False, True):
            self.window.select_project(identifier)
            self.controller.start_test()
            self.window.select_project(other)
            self.wait_for(latest_warning)
            warning = latest_warning()
            self.assertEqual(warning.windowTitle(), '项目操作未完成')
            self.assertIn('DUT01、DUT02、DUT07 未映射到已保存的 DUT', warning.text())
            button = (next(b for b in warning.buttons() if b.text() == '前往确认') if navigate
                      else warning.button(QMessageBox.StandardButton.Ok))
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            if not navigate:
                self.assertEqual(self.window.selected_project, other)
                self.assertNotIn(identifier, self.controller.configuration_editors)
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        dialog = self.controller.configuration_editors[identifier]
        self.assertEqual(self.window.selected_project, identifier)
        self.assertEqual(dialog.editor_kind, 'channels')
        self.assertEqual([row.number for row in dialog.rows if row.enabled.accessibleDescription()], [1, 2, 7])
        dialog._update_power_claims()
        self.assertEqual([row.dut_label.property('dutState') for row in dialog.rows], ['review'] * 3)
        self.assertIs(dialog.focusWidget(), dialog.rows[0].enabled)
        self.assertFalse(dialog.dirty)
        self.assertFalse(engine.calls)
        self.assertEqual(self.controller._current().active_task_count, 0)

    def test_qt_blocker_review_waits_for_existing_editor_and_focuses_runtime_field(self):
        from PySide6.QtWidgets import QMessageBox
        from src.models.project_review import ReviewTarget
        from src.services.qt_workspace_adapter import ProjectCommandResult

        engine, identifier = self._configured_execution()
        self.controller.open_channels()
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        channels = self.controller.configuration_editors[identifier]
        channels.device_ip.setText('192.0.2.201')
        self.assertTrue(channels.dirty)
        result = ProjectCommandResult(0, 'prepare_execution', identifier, '测试循环次数无效',
                                      review=ReviewTarget('configuration', 'number_of_tests'))
        self.controller.blocker_review.warning(result, '项目操作未完成')
        self.wait_for(lambda: any(box.isVisible() for box in self.window.findChildren(QMessageBox)))
        warning = next(box for box in self.window.findChildren(QMessageBox) if box.isVisible())
        QTest.mouseClick(next(b for b in warning.buttons() if b.text() == '前往确认'), Qt.MouseButton.LeftButton)
        self.assertIs(self.controller.configuration_editors[identifier], channels)
        self.assertEqual(channels.device_ip.text(), '192.0.2.201')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
            self.assertFalse(channels.close())
        self.assertTrue(channels.dirty)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(channels.close())
        self.wait_for(lambda: identifier in self.controller.configuration_editors
                      and self.controller.configuration_editors[identifier] is not channels)
        editor = self.controller.configuration_editors[identifier]
        self.assertEqual(editor.tabs.tabText(editor.tabs.currentIndex()), '开关机运行参数')
        self.assertIs(editor.focusWidget(), editor.fields['runtime']['number_of_tests'])
        self.assertFalse(engine.calls)

    def test_qt_blocker_review_locates_module_controls_without_dispatch(self):
        from src.models.project_review import ReviewTarget
        from src.services.qt_workspace_adapter import ProjectCommandResult

        engine, identifier = self._configured_execution()
        controller = self.controller
        cases = (
            (controller.open_upgrade, controller.upgrade_windows, ReviewTarget('upgrade', 'firmware'),
             lambda dialog: dialog.firmware),
            (controller.open_dut, controller.dut_windows, ReviewTarget('dut', 'wan'),
             lambda dialog: dialog.query_button),
            (controller.open_serial, controller.serial_windows, ReviewTarget('serial', 'output', reference='vlan107'),
             lambda dialog: dialog.views['vlan107']['output']),
            (controller.parameter_writer.open, controller.parameter_writer.windows, ReviewTarget('parameter', 'path'),
             lambda dialog: dialog.path),
            (controller.onu_query.open, controller.onu_query.windows, ReviewTarget('onu', 'pon'),
             lambda dialog: dialog.scope['pon']),
            (controller.model_settings.open_for_current, controller.model_settings.windows, ReviewTarget('model', 'model'),
             lambda dialog: dialog.model),
        )
        from src.ui.qt.blocker_review import ReviewFeedback
        for open_dialog, windows, target, control in cases:
            with self.subTest(module=target.page):
                open_dialog()
                key = '' if target.page == 'model' else identifier
                self.wait_for(lambda: key in windows)
                dialog = windows[key]
                self.wait_for(lambda: not dialog.busy)
                feedback = ReviewFeedback()
                self.window.statusBar().addWidget(feedback)
                result = ProjectCommandResult(0, 'fixture', identifier, '请核对模块目标', review=target)
                feedback.show_review(result.error, controller.blocker_review.action(result))
                with patch.object(controller.adapter, 'submit', wraps=controller.adapter.submit) as dispatch:
                    QTest.mouseClick(feedback.review_button, Qt.MouseButton.LeftButton)
                    dispatch.assert_not_called()
                self.assertIs(dialog.focusWidget(), control(dialog))
                if target.page == 'dut':
                    self.assertEqual(dialog.feature, 'wan')
                elif target.page == 'serial':
                    self.assertEqual(dialog.active, 'vlan107')
                self.window.statusBar().removeWidget(feedback)
                feedback.deleteLater()
        self.assertFalse(engine.calls)
        self.assertEqual(controller._current().active_task_count, 0)

    def test_qt_blocker_review_keeps_current_project_when_original_is_gone(self):
        from PySide6.QtWidgets import QMessageBox
        from src.models.project_review import ReviewTarget
        from src.services.qt_workspace_adapter import ProjectCommandResult

        _, identifier = self._configured_execution()
        result = ProjectCommandResult(0, 'prepare_execution', 'closed-project', '需要核对通道',
                                      review=ReviewTarget('channels', 'dut', (7,)))
        self.controller.blocker_review.warning(result, '项目操作未完成')
        self.wait_for(lambda: any(box.isVisible() for box in self.window.findChildren(QMessageBox)))
        warning = next(box for box in self.window.findChildren(QMessageBox) if box.isVisible())
        QTest.mouseClick(next(b for b in warning.buttons() if b.text() == '前往确认'), Qt.MouseButton.LeftButton)
        self.assertEqual(self.window.selected_project, identifier)
        self.assertFalse(self.controller.configuration_editors)
        self.assertIn('无法定位', self.window.statusBar().currentMessage())

    def _open_configuration(self):
        self.controller.submit('create', self.root / 'configuration', '测试配置验证')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.projects[0]
        self.assertTrue(self.window.detail.edit_button.isEnabled())
        QTest.mouseClick(self.window.detail.edit_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: project.project_id in self.controller.configuration_editors)
        return project.project_id, self.controller.configuration_editors[project.project_id]

    def test_qt_configuration_buttons_never_show_as_temporary_windows(self):
        from PySide6.QtCore import QEvent, QObject
        from PySide6.QtWidgets import QDialog, QPushButton, QVBoxLayout
        from src.ui.qt.configuration_dialog import ConfigurationDialog

        flashes = []

        class ShowProbe(QObject):
            def eventFilter(self, widget, event):
                if (event.type() == QEvent.Type.Show and isinstance(widget, QPushButton)
                        and widget.isWindow()):
                    flashes.append(widget.text())
                return False

        probe = ShowProbe()
        self.app.installEventFilter(probe)
        try:
            identifier, dialog = self._open_configuration()
            for attempt in range(2):
                for index, button in ((1, dialog.pretest_button), (5, dialog.push_trial_button)):
                    dialog.tabs.setCurrentIndex(index)
                    self.app.processEvents()
                    self.assertTrue(button.isVisible())
                    self.assertFalse(button.isWindow())
                    self.assertIs(button.window(), dialog)
                if attempt == 0:
                    dialog.close()
                    self.wait_for(lambda: identifier not in self.controller.configuration_editors
                                  and self.window.detail.edit_button.isEnabled())
                    QTest.mouseClick(self.window.detail.edit_button, Qt.MouseButton.LeftButton)
                    self.wait_for(lambda: identifier in self.controller.configuration_editors)
                    dialog = self.controller.configuration_editors[identifier]

            host = QDialog(self.window)
            layout = QVBoxLayout(host)
            embedded = ConfigurationDialog(dialog.draft, host, embedded=True)
            layout.addWidget(embedded)
            host.show()
            for index, button in ((1, embedded.pretest_button), (5, embedded.push_trial_button)):
                embedded.tabs.setCurrentIndex(index)
                self.app.processEvents()
                self.assertTrue(button.isHidden())
                self.assertFalse(button.isWindow())
                self.assertIs(button.window(), host)
            host.close()
            host.deleteLater()
            self.assertEqual(flashes, [], 'Configuration buttons were shown as native top-level windows')
        finally:
            self.app.removeEventFilter(probe)

    def test_qt_property_capture_preview_confirmation_and_stop_controls(self):
        from src.models.property_consistency import template_item
        from src.services.property_consistency_history import timestamp
        from PySide6.QtWidgets import QTabWidget
        project, dialog = self._open_configuration()
        page = dialog.property_page
        dialog.tabs.setCurrentIndex(dialog.tabs.count() - 1)
        page.findChild(QTabWidget).setCurrentIndex(1)
        page.value['items'] = [dict(template_item('lan_mac'), enabled=True, baseline_source='pretest_capture')]
        page._show_items()
        self.assertEqual(page.items.item(0, 3).text(), '挂测前手动采集值')
        self.assertFalse(page.confirm_capture_button.isVisible())
        active = dict(job_id='fake-capture', state='running', active=True, confirmed=False, rows=[], error='')
        dialog.show_property_capture(active)
        self.assertTrue(dialog.property_stop_button.isVisible())
        self.assertFalse(dialog.save_button.isEnabled())
        self.assertFalse(dialog.close())
        complete = dict(active, state='succeeded', active=False, rows=[dict(dut='DUT01', label='LAN MAC',
            state='BASELINE_CAPTURED', actual='02:01:02:03:04:05', reason='', finished_at=timestamp(time.time()))])
        dialog.show_property_capture(complete)
        self.assertFalse(dialog.property_stop_button.isVisible())
        self.assertTrue(dialog.save_button.isEnabled())
        self.assertTrue(page.confirm_capture_button.isVisible())
        self.assertEqual(page.history.item(0, 2).text(), '采集成功')
        self.assertEqual(page.history.item(0, 4).text(), '02:01:02:03:04:05')
        self.assertEqual(page.history.item(0, 4).toolTip(), '02:01:02:03:04:05')
        page.select_capture('fake-capture', ['lan_mac'])
        self.assertEqual(page.values()['items'][0]['history_run'], 'fake-capture')
        self.assertTrue(dialog.dirty)
        self.assertFalse(page.confirm_capture_button.isVisible())

    def _check_property_telnet_login(self, dialog, directory):
        from PySide6.QtWidgets import QMessageBox
        from src.services.property_consistency_config import load_property_settings

        page = dialog.property_page
        telnet = dialog.fields['telnet']
        self.assertEqual(page.login_method.currentText(), 'UBUS')
        self.assertFalse(dialog.dirty)
        page.login_method.setCurrentText('Telnet')
        self.assertTrue(dialog.dirty)
        self.assertEqual(page.values()['login_method'], 'telnet')
        for field in (page.ubus_username, page.ubus_password):
            self.assertTrue(field.isHidden())
            self.assertTrue(page.credential_form.labelForField(field).isHidden())
        telnet['only_power_off_on'].setCurrentIndex(1)
        telnet['telnet_no_user_password_flag'].setCurrentIndex(0)
        self.assertTrue(telnet['user'].isEnabled())
        page.enabled.setChecked(False)
        self.assertFalse(telnet['user'].isEnabled())
        page.enabled.setChecked(True)
        telnet['telnet_no_user_password_flag'].setCurrentIndex(1)
        self.assertFalse(telnet['password'].isEnabled())
        telnet['telnet_no_user_password_flag'].setCurrentIndex(0)
        self.assertTrue(telnet['password'].isEnabled())
        telnet['user'].setText('fixture-telnet-user')
        telnet['password'].setText('fixture-telnet-secret')
        telnet['login_success_flag'].setText('>')
        telnet['login_after_input_str'].setText('unapproved')
        with self.assertRaises(ValueError):
            dialog.capture()
        telnet['login_after_input_str'].setText('sh')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.request_save()
            self.wait_for(lambda: not dialog.busy and not dialog.dirty)
        self.assertEqual(load_property_settings(directory)['login_method'], 'telnet')
        dialog.request_reload()
        self.wait_for(lambda: not dialog.busy)
        page = dialog.property_page
        self.assertEqual(page.login_method.currentText(), 'Telnet')
        self.assertTrue(dialog.fields['telnet']['password'].isEnabled())
        self.assertTrue(page.ubus_password.isHidden())
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
            dialog.request_property_capture()
        prompt = confirm.call_args.args[2]
        self.assertIn('Telnet', prompt)
        self.assertIn('sh', prompt)
        self.assertNotIn('fixture-', prompt)
        self.assertFalse(dialog.busy)
        page.login_method.setCurrentText('UBUS')
        self.assertFalse(dialog.fields['telnet']['user'].isEnabled())
        for field in (page.ubus_username, page.ubus_password):
            self.assertTrue(field.isVisible())
            self.assertTrue(page.credential_form.labelForField(field).isVisible())
        self.assertEqual(page.ubus_username.text(), 'fixture-property-user')
        self.assertEqual(page.ubus_password.text(), 'fixture-property-secret')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            dialog.request_reload()
            self.wait_for(lambda: not dialog.busy and not dialog.dirty)

    def test_qt_property_configuration_and_plaintext_history_are_project_scoped(self):
        from PySide6.QtWidgets import QLineEdit, QMessageBox
        from src.models.property_consistency import FILE_NAME
        from src.services.property_consistency_config import load_property_settings
        from src.services.property_consistency_history import PropertyHistory
        from src.services.project_profile_store import write_project_profile
        from src.services.project_store import atomic_json

        project, dialog = self._open_configuration()
        context = self.controller.adapter._service.projects.opened[project]
        page = dialog.property_page
        dialog.tabs.setCurrentIndex(dialog.tabs.count() - 1)
        self.assertTrue(page.aging_settings.isHidden())  # No confirmed aging profile.
        write_project_profile(context.config_dir, dict(test_type='power_cycle', duts=[],
                                                      type_config=dict(target_cycles=100)))
        dialog.request_reload()
        self.wait_for(lambda: not dialog.busy and dialog.draft.project_test_type == 'power_cycle')
        page = dialog.property_page
        self.assertTrue(page.aging_settings.isHidden())
        self.assertFalse(page.interval.isVisible())
        self.assertFalse(page.timeout.isVisible())
        self.assertFalse(page.aging_settings.layout().labelForField(page.interval).isVisible())
        self.assertFalse(page.aging_settings.layout().labelForField(page.timeout).isVisible())
        self.assertFalse(page.enabled.isChecked())
        self.assertEqual(page.ubus_username.text(), '')
        self.assertEqual(page.ubus_password.text(), '')
        self.assertEqual(page.ubus_password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(page.ubus_password))
        dirty = dialog.dirty
        QTest.mouseClick(password_eye(page.ubus_password), Qt.MouseButton.LeftButton)
        self.assertEqual(page.ubus_password.echoMode(), QLineEdit.EchoMode.Normal)
        QTest.mouseClick(password_eye(page.ubus_password), Qt.MouseButton.LeftButton)
        self.assertEqual(page.ubus_password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertEqual(dialog.dirty, dirty)
        self.assertEqual(page.items.item(0, 0).text(), '未启用')
        self.assertFalse(page.items.item(0, 0).data(Qt.ItemDataRole.UserRole))
        self.assertFalse((context.config_dir / FILE_NAME).exists())
        page.enabled.setChecked(True)
        dialog.request_save()
        self.assertIn('至少启用', dialog.feedback.text())
        page.edit_item(0)
        item_editor = page.editor
        self.assertEqual(item_editor.expected_text.echoMode(), QLineEdit.EchoMode.Normal)
        item_editor.enabled.setChecked(True)
        item_editor._save()
        self.wait_for(lambda: page.editor is None)
        self.assertEqual(page.items.item(0, 0).text(), '已启用')
        self.assertTrue(page.items.item(0, 0).data(Qt.ItemDataRole.UserRole))
        self.assertEqual(page.items.item(0, 0).textAlignment(), Qt.AlignmentFlag.AlignCenter)
        dialog.request_save()
        self.assertIn('UBUS', dialog.feedback.text())
        page.ubus_username.setText('fixture-property-user')
        page.ubus_password.setText('fixture-property-secret')
        self.assertTrue(dialog.dirty)
        self.assertFalse((context.config_dir / FILE_NAME).exists())
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No):
            dialog.request_save()
        self.assertFalse((context.config_dir / FILE_NAME).exists())
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            dialog.request_save()
            self.wait_for(lambda: not dialog.busy and not dialog.dirty)
        self.assertTrue(load_property_settings(context.config_dir)['enabled'])
        self.assertTrue(dialog.property_page.enabled.isChecked())
        self.assertEqual(dialog.property_page.ubus_username.text(), 'fixture-property-user')
        self.assertEqual(dialog.property_page.ubus_password.text(), 'fixture-property-secret')
        self.assertTrue(dialog.property_page.values()['items'][0]['enabled'])
        saved = load_property_settings(context.config_dir)
        saved.update(aging_interval_seconds=420, timeout_seconds=12)
        atomic_json(context.config_dir / FILE_NAME, saved)
        dialog.request_reload()
        self.wait_for(lambda: not dialog.busy and dialog.property_page.values()['timeout_seconds'] == 12)
        page = dialog.property_page
        self.assertTrue(page.aging_settings.isHidden())
        self.assertEqual(page.values()['aging_interval_seconds'], 420)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            page.enabled.setChecked(False)
            dialog.request_save()
            self.wait_for(lambda: not dialog.busy and not dialog.dirty)
            self.assertEqual(load_property_settings(context.config_dir)['timeout_seconds'], 12)
            self.assertEqual(load_property_settings(context.config_dir)['aging_interval_seconds'], 420)
            dialog.property_page.enabled.setChecked(True)
            dialog.request_save()
            self.wait_for(lambda: not dialog.busy and not dialog.dirty)
        dialog.tabs.setCurrentIndex(dialog.tabs.count() - 1)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'property-settings.png')))

        self._check_property_telnet_login(dialog, context.config_dir)
        store = PropertyHistory(project, context.history)
        target = dict(dut_id='synthetic-dut', label='DUT01', channel=1)
        item = load_property_settings(context.config_dir)['items'][0]
        from time import time
        for cycle, mac in ((1, '02:01:02:03:04:05'), (2, '02:01:02:03:04:07')):
            store.record('fake-power-run', target, item, str(cycle), cycle, 'native-test-scope',
                         time(), float(cycle), .01, raw=mac, attempted=True)
        page = dialog.property_page
        page.history_requested.emit({})
        self.wait_for(lambda: page.history.rowCount() == 2)
        from PySide6.QtWidgets import QTabWidget
        page.findChild(QTabWidget).setCurrentIndex(1)
        self.assertEqual(page.history.item(0, 2).text(), '不一致')
        self.assertEqual(page.history.item(0, 3).text(), '02:01:02:03:04:05')
        self.assertEqual(page.history.item(0, 4).text(), '02:01:02:03:04:07')
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'property-history.png')))

        self.controller.submit('create', self.root / 'other-property-project', '属性项目 B')
        self.wait_for(lambda: len(self.window.projects) == 2)
        other = next(row.project_id for row in self.window.projects if row.project_id != project)
        other_context = self.controller.adapter._service.projects.opened[other]
        write_project_profile(other_context.config_dir, dict(test_type='service_aging', duts=[],
                                                           type_config=dict(target_hours=168)))
        self.window.select_project(other)
        self.wait_for(lambda: self.window.detail.edit_button.isEnabled())
        QTest.mouseClick(self.window.detail.edit_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: other in self.controller.configuration_editors)
        other_dialog = self.controller.configuration_editors[other]
        other_dialog.tabs.setCurrentIndex(other_dialog.tabs.count() - 1)
        other_page = other_dialog.property_page
        self.assertEqual(other_dialog.draft.project_test_type, 'service_aging')
        self.assertEqual(other_page.login_method.currentData(), 'ubus')
        other_page.login_method.setCurrentText('Telnet')
        self.assertTrue(other_page.ubus_username.isHidden())
        self.assertTrue(other_page.aging_settings.isVisible())
        self.assertTrue(other_page.interval.isVisible())
        self.assertTrue(other_page.timeout.isVisible())
        self.assertEqual(other_page.interval.value(), 300)
        self.assertEqual(other_page.timeout.value(), 8)
        other_page.interval.setValue(600)
        other_page.timeout.setValue(15)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            other_dialog.request_save()
            self.wait_for(lambda: not other_dialog.busy and not other_dialog.dirty)
        other_dialog.request_reload()
        self.wait_for(lambda: not other_dialog.busy)
        other_page = other_dialog.property_page
        self.assertEqual(other_page.login_method.currentData(), 'telnet')
        self.assertTrue(other_page.ubus_password.isHidden())
        self.assertTrue(other_page.aging_settings.isVisible())
        self.assertEqual(other_page.interval.value(), 600)
        self.assertEqual(other_page.timeout.value(), 15)
        self.assertFalse(other_page.enabled.isChecked())
        self.assertEqual(other_page.ubus_username.text(), '')
        self.assertEqual(other_page.ubus_password.text(), '')
        self.assertEqual(other_page.history.rowCount(), 0)
        self.assertTrue(page.enabled.isChecked())

    def test_qt_configuration_recovers_raw_editor_input_and_confirmed_discard(self):
        from PySide6.QtWidgets import QDialog, QLineEdit, QMessageBox
        from src.models.property_consistency import FILE_NAME, defaults
        from src.services.project_profile_store import write_project_profile
        from src.services.project_store import atomic_json

        identifier, dialog = self._open_configuration()
        context = self.controller.adapter._service.projects.opened[identifier]
        write_project_profile(context.config_dir, dict(test_type='power_cycle', duts=[],
                                                      type_config=dict(target_cycles=100)))
        atomic_json(context.config_dir / FILE_NAME,
                    dict(defaults(), aging_interval_seconds=450, timeout_seconds=13))
        dialog.request_reload()
        self.wait_for(lambda: not dialog.busy and dialog.draft.project_test_type == 'power_cycle')
        self.assertTrue(dialog.property_page.aging_settings.isHidden())
        config = context.config_dir / 'test_project_config.ini'
        original = config.read_bytes()
        recovery = context.root / 'ui/qt_editor_recovery.json'
        dialog.fields['telnet']['port'].setText('-')
        dialog.fields['telnet']['password'].setText('private-recovery-fixture')
        dialog.property_page.ubus_username.setText('fixture-property-user')
        dialog.property_page.ubus_password.setText('private-property-recovery-fixture')
        dialog.property_page.login_method.setCurrentText('Telnet')
        dialog.interval.setText('incomplete')
        row = dialog.add_command()
        row['command'].setText('  unfinished fixture  ')
        row['retry'].clear()
        dialog.add_segment(row, dict(text='', negate=True))
        self.wait_for(lambda: '恢复草稿已保存' in dialog.feedback.text())
        self.assertNotIn(b'private-recovery-fixture', recovery.read_bytes())
        self.assertNotIn(b'private-property-recovery-fixture', recovery.read_bytes())
        # Emulate losing the editor without accepting its normal discard prompt.
        dialog.done(QDialog.DialogCode.Rejected)
        self.wait_for(lambda: identifier not in self.controller.configuration_editors and self.window.detail.edit_button.isEnabled())
        self.assertTrue(recovery.exists())
        answers = QMessageBox.StandardButton
        draft_actions = []
        def keep_draft(box):
            draft_actions.extend(box.button(key).text() for key in (answers.Yes, answers.No, answers.Cancel))
            draft_actions.extend([box.defaultButton().text(), box.escapeButton().text()])
            return answers.Cancel

        with patch.object(QMessageBox, 'exec', autospec=True, side_effect=keep_draft) as question:
            self.controller.open_configuration()
            self.wait_for(lambda: question.called and identifier not in self.controller.configuration_editors)
        self.assertEqual(draft_actions, ['恢复草稿', '放弃草稿', '保留草稿并关闭', '保留草稿并关闭', '保留草稿并关闭'])
        self.assertTrue(recovery.exists())
        self.wait_for(self.window.detail.edit_button.isEnabled)
        with patch.object(QMessageBox, 'exec', return_value=answers.Yes):
            self.controller.open_configuration()
            self.wait_for(lambda: identifier in self.controller.configuration_editors)
        restored = self.controller.configuration_editors[identifier]
        self.assertTrue(restored.dirty)
        self.assertTrue(restored.property_page.aging_settings.isHidden())
        self.assertEqual(restored.property_page.values()['aging_interval_seconds'], 450)
        self.assertEqual(restored.property_page.values()['timeout_seconds'], 13)
        self.assertEqual(restored.property_page.login_method.currentData(), 'telnet')
        self.assertTrue(restored.property_page.ubus_username.isHidden())
        self.assertTrue(restored.property_page.ubus_password.isHidden())
        self.assertEqual(restored.property_page.ubus_username.text(), 'fixture-property-user')
        self.assertEqual(restored.property_page.ubus_password.text(), 'private-property-recovery-fixture')
        self.assertEqual(restored.property_page.ubus_password.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(restored.property_page.ubus_password))
        self.assertEqual(restored.fields['telnet']['port'].text(), '-')
        self.assertEqual(restored.fields['telnet']['password'].text(), 'private-recovery-fixture')
        self.assertEqual(restored.fields['telnet']['password'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(restored.fields['telnet']['password']))
        self.assertEqual(restored.interval.text(), 'incomplete')
        self.assertEqual(restored.commands[-1]['command'].text(), '  unfinished fixture  ')
        self.assertEqual(restored.commands[-1]['retry'].text(), '')
        self.assertTrue(restored.commands[-1]['segments'][-1]['negate'].isChecked())
        self.assertEqual(config.read_bytes(), original)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            restored.tabs.setCurrentIndex(1)
            self.scope.app.processEvents()
            Path(output).mkdir(parents=True, exist_ok=True)
            self.assertTrue(restored.grab().save(str(Path(output) / 'configuration-recovered-draft.png')))
        with patch.object(QMessageBox, 'question', return_value=answers.Yes):
            restored.close()
            self.wait_for(lambda: not recovery.exists())
        self.assertEqual(config.read_bytes(), original)

    def test_qt_configuration_tabs_save_and_reopen_original_values(self):
        from PySide6.QtWidgets import QCheckBox, QLineEdit, QMessageBox
        from line_check_assistant.test_item_config_store import TestItemConfigStore
        identifier, dialog = self._open_configuration()
        self.assertEqual([dialog.tabs.tabText(i) for i in range(dialog.tabs.count())],
            ['Telnet', '测试项', 'WiFi', '项目信息', '开关机运行参数', '消息推送', '属性一致性检测'])
        dialog.fields['telnet']['password'].setText('qt-private-fixture')
        self.assertEqual(dialog.fields['telnet']['password'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(dialog.fields['telnet']['password']))
        visibility = password_eye(dialog.fields['telnet']['password'])
        QTest.mouseClick(visibility, Qt.MouseButton.LeftButton, pos=QPoint(7, visibility.height() // 2))
        self.assertEqual(dialog.fields['telnet']['password'].echoMode(), QLineEdit.EchoMode.Normal)
        QTest.mouseClick(visibility, Qt.MouseButton.LeftButton, pos=QPoint(7, visibility.height() // 2))
        self.assertEqual(dialog.fields['telnet']['password'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(dialog.fields['telnet']['password']))
        no_password = dialog.fields['telnet']['telnet_no_user_password_flag']
        no_password.setCurrentIndex(no_password.findData(1))
        self.assertFalse(dialog.fields['telnet']['password'].isEnabled())
        self.assertEqual(dialog.fields['telnet']['password'].text(), 'qt-private-fixture')
        dialog.interval.setText('0')
        for row in tuple(dialog.commands):
            dialog.remove_command(row)
        row = dialog.add_command(dict(command='echo fixture', retry_times=3, expected_segments=[dict(text='first', negate=False)]))
        dialog.add_segment(row, dict(text='second', negate=True))
        dialog.fields['runtime']['number_of_tests'].setText('43')
        context = self.controller.adapter._service.projects.opened[identifier]
        old_revision = context.identity.revision
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            QTest.mouseClick(dialog.save_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.busy and not dialog.dirty and context.identity.revision != old_revision)
        loaded = TestItemConfigStore(context.config_dir / 'test_project_config.ini').load()
        self.assertEqual(loaded.telnet.password, 'qt-private-fixture')
        self.assertEqual(loaded.order.command_fail_retry_interval_time, 0)
        self.assertEqual(loaded.order.items[0].expected_segments[1].negate, True)
        self.assertFalse(self.window.detail.start_button.isEnabled())
        dialog.close()
        self.wait_for(lambda: not self.controller.adapter._executions[identifier].editor_open)
        self.controller.open_configuration()
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        dialog = self.controller.configuration_editors[identifier]
        self.assertEqual(dialog.fields['telnet']['password'].text(), 'qt-private-fixture')
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        with patch('src.core.wifi_interfaces.list_wifi_interface_names', return_value=['Fixture Wi-Fi', 'Fixture Wi-Fi 2']):
            dialog.request_wifi_interfaces()
            self.wait_for(lambda: not dialog.busy)
        card_field = dialog.fields['connect_wifi']['wireless_card_name']
        self.assertEqual(card_field.currentData(), 'Fixture Wi-Fi')
        self.assertTrue(dialog.dirty)
        for index, name in enumerate(('telnet', 'commands', 'wifi', 'project', 'runtime', 'push')):
            dialog.tabs.setCurrentIndex(index)
            self.app.processEvents()
            scroll = dialog.tabs.widget(index)
            self.assertEqual(scroll.horizontalScrollBar().maximum(), 0, name)
            self.assertTrue(dialog.rect().contains(dialog.save_button.mapTo(dialog, QPoint(0, 0))))
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / ('configuration-' + name + '.png'))))
        dialog.resize(620, 460)
        dialog.tabs.setCurrentIndex(0)
        self.app.processEvents()
        self.assertEqual(dialog.tabs.widget(0).horizontalScrollBar().maximum(), 0)
        self.assertLessEqual(dialog.fields['telnet']['password'].width(), 460)
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'configuration-small.png')))

    def _drive_pretest_review(self, editor, interact):
        """Operate the real nested dialog and surface assertion errors outside its event loop."""
        from src.ui.qt.pretest_review import PretestReview
        errors = []
        timer = QTimer()

        def drive():
            review = self.app.activeModalWidget()
            if not isinstance(review, PretestReview):
                return
            timer.stop()
            try:
                self.assertIs(review.parentWidget(), editor)
                interact(review)
                self.assertFalse(review.isVisible())
            except Exception as error:
                errors.append(error)
                review.reject()

        timer.timeout.connect(drive)
        timer.start(10)
        try:
            QTest.mouseClick(editor.pretest_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not timer.isActive())
        finally:
            timer.stop()
        if errors:
            raise errors[0]
        self.wait_for(lambda: not editor.busy)

    def test_qt_pretest_review_limits_targets_and_resets_each_time(self):
        from PySide6.QtWidgets import QCheckBox, QDialog, QStyle, QStyleOptionButton
        from src.models.test_item_pretest_models import PretestResult
        from src.ui.qt.pretest_review import PretestReview

        numbers = tuple(range(1, 17))
        engine, identifier = self._configured_execution(numbers)
        self.controller.open_configuration()
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        editor = self.controller.configuration_editors[identifier]
        config = self.controller.adapter._service.projects.opened[identifier].config_dir / 'network_card_ip.ini'
        original = config.read_bytes()
        editor.tabs.setCurrentIndex(1)
        editor.set_default_commands([dict(command='echo selected', retry_times=5, expected_segments=[])])

        def choose_seven(review):
            self.assertEqual(tuple(review.checks), numbers)
            self.assertEqual(review.selected_channels(), ())
            self.assertFalse(review.confirm.isEnabled())
            self.assertTrue(review.cancel.isDefault())
            self.assertEqual(review.count.text(), '已选 0 / 16 台')
            QTest.mouseClick(review.select_all, Qt.MouseButton.LeftButton)
            self.assertEqual(review.selected_channels(), numbers)
            self.assertTrue(review.confirm.isEnabled())
            self.assertEqual(review.count.text(), '已选 16 / 16 台')
            QTest.mouseClick(review.clear_all, Qt.MouseButton.LeftButton)
            self.assertEqual(review.selected_channels(), ())
            self.assertEqual(review.count.text(), '已选 0 / 16 台')
            self.assertFalse(review.confirm.isEnabled())
            review.resize(565, 420)
            self.app.processEvents()
            self.assertGreater(review.scroll.verticalScrollBar().maximum(), 0)
            check = review.checks[7]
            self.assertIsInstance(check, QCheckBox)
            self.assertIn('DUT07', check.text())
            review.scroll.ensureWidgetVisible(check)
            self.app.processEvents()
            option = QStyleOptionButton()
            check.initStyleOption(option)
            contents = check.style().subElementRect(QStyle.SubElement.SE_CheckBoxContents, option, check)
            point = QPoint(contents.left() + check.fontMetrics().horizontalAdvance('DU'), contents.center().y())
            viewport = review.scroll.viewport()
            self.assertTrue(viewport.rect().contains(check.mapTo(viewport, point)))
            QTest.mouseClick(check, Qt.MouseButton.LeftButton, pos=point)
            self.assertEqual(review.selected_channels(), (7,))
            self.assertTrue(review.confirm.isEnabled())
            self.assertEqual(review.count.text(), '已选 1 / 16 台')
            self.assertIn('1 台', review.confirm.text())
            self.assertTrue(review.rect().contains(review.confirm.mapTo(review, review.confirm.rect().bottomRight())))
            self.assertEqual(review.scroll.horizontalScrollBar().maximum(), 0)
            QTest.mouseClick(review.confirm, Qt.MouseButton.LeftButton)

        def close_reopened(review):
            self.assertEqual(tuple(review.checks), numbers)
            self.assertEqual(review.selected_channels(), ())
            self.assertFalse(review.confirm.isEnabled())
            QTest.mouseClick(review.select_all, Qt.MouseButton.LeftButton)
            self.assertTrue(review.close())

        with patch('src.services.qt_pretest.run_pretest', return_value=PretestResult(1, 1, passed=1)) as runner:
            self._drive_pretest_review(editor, choose_seven)
            self.wait_for(lambda: editor._pretest_view[1:3] == ('succeeded', False))
            self.assertEqual([c.section for c in runner.call_args.args[0].channels], ['channel_7'])
            self._drive_pretest_review(editor, close_reopened)
            runner.assert_called_once()
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse(engine.calls)

        targets = tuple(dict(number=i, adapter=f'VLAN{100+i}', source=f'192.0.2.{100+i}',
                             destination='192.0.2.200:23') for i in range(1, 9))
        preview = dict(confirmation='a' * 32, project_name='模拟设备验证项目', command_count=1,
            post_login='登录后指令：跳过（登录成功提示符不是 >）。',
            risk='将准备网卡并登录所选样机，命令可能改变设备状态。当前草稿不会自动保存。')
        eight = PretestReview(editor, dict(preview, targets=targets))
        eight.show()
        self.app.processEvents()
        self.assertEqual(eight.selected_channels(), ())
        QTest.mouseClick(eight.checks[3], Qt.MouseButton.LeftButton)
        self.assertEqual(eight.selected_channels(), (3,))
        self.assertEqual(eight.scroll.horizontalScrollBar().maximum(), 0)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            QTest.qWait(250)  # Allow Windows to finish drawing the native check mark.
            self.assertTrue(eight.grab().save(str(Path(output) / 'pretest-selection.png')))
        eight.reject()
        single = PretestReview(editor, dict(preview, targets=(targets[6],)))
        single.show()
        self.app.processEvents()
        self.assertEqual(single.selected_channels(), (7,))
        self.assertTrue(single.confirm.isEnabled())
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Escape):
            single.show()
            QTest.keyClick(single, key)
            self.assertFalse(single.isVisible())
            self.assertEqual(single.result(), QDialog.DialogCode.Rejected)

    def test_qt_pretest_freezes_editor_draft_and_closing_requests_safe_stop(self):
        from PySide6.QtWidgets import QLabel
        from src.models.test_item_pretest_models import PretestResult
        engine, identifier = self._configured_execution()
        self.controller.open_configuration()
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        dialog = self.controller.configuration_editors[identifier]
        context = self.controller.adapter._service.projects.opened[identifier]
        source = context.config_dir / 'test_project_config.ini'
        original = source.read_bytes()
        dialog.tabs.setCurrentIndex(1)
        dialog.set_default_commands([dict(command='echo fixture', retry_times=7, expected_segments=[])])
        dialog.interval.setText('无效输入')
        dialog.fields['telnet']['password'].setText('pretest-private-fixture')
        dialog.fields['telnet']['login_success_flag'].setText('>')
        dialog.fields['telnet']['login_after_input_str'].setText('fixture shell')
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.app.processEvents()
            self.assertTrue(dialog.grab().save(str(Path(output) / 'pretest-ready.png')))

        def cancel(review):
            self.assertIn('fixture shell', review.post_login.text())
            self.assertEqual(tuple(review.checks), (1, 7))
            summary = '\n'.join(widget.text() for widget in [*review.findChildren(QLabel), *review.checks.values()])
            for value in ('DUT01', 'DUT07', 'VLAN101', 'VLAN107', '192.0.2.1', '192.0.2.7', '192.0.2.200:23'):
                self.assertIn(value, summary)
            self.assertNotIn('pretest-private-fixture', summary)
            QTest.mouseClick(review.select_all, Qt.MouseButton.LeftButton)
            QTest.mouseClick(review.cancel, Qt.MouseButton.LeftButton)

        def confirm(review):
            self.assertEqual(review.selected_channels(), ())
            QTest.mouseClick(review.select_all, Qt.MouseButton.LeftButton)
            QTest.mouseClick(review.confirm, Qt.MouseButton.LeftButton)

        with patch('src.services.qt_pretest.run_pretest') as cancelled:
            self._drive_pretest_review(dialog, cancel)
            cancelled.assert_not_called()
        self.assertFalse(dialog._pretest_view[0])

        entered, stopping, release = (threading.Event() for _ in range(3))
        self.addCleanup(release.set)
        requests = []

        def run(request, stop, log):
            requests.append(request)
            entered.set()
            if not stop.wait(6):
                raise AssertionError('pretest never received cooperative stop')
            stopping.set()
            if not release.wait(6):
                raise AssertionError('pretest fixture was not released')
            return PretestResult(total=2, executed=1, unchecked=1, cancelled=True)

        with patch('src.services.qt_pretest.run_pretest', side_effect=run):
            self._drive_pretest_review(dialog, confirm)
            self.wait_for(lambda: entered.is_set() and dialog.pretest_stop_button.isEnabled())
            self.assertEqual([c.section for c in requests[0].channels], ['channel_1', 'channel_7'])
            self.assertEqual(requests[0].order.items[0].retry_times, 1)
            self.assertEqual(requests[0].order.items[0].command, 'echo fixture')
            self.assertFalse(dialog.tabs.isEnabled())
            self.assertFalse(dialog.close())
            self.wait_for(stopping.is_set)
            self.assertTrue(dialog.isVisible())
            release.set()
            self.wait_for(lambda: dialog._pretest_view[1:3] == ('stopped', False))
            self.assertIn('未执行 1', dialog._pretest_view[3])
            self.assertTrue(dialog.tabs.isEnabled())
            self.assertTrue(dialog.dirty)
            self.assertEqual(source.read_bytes(), original)
            self.assertFalse(engine.calls)
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / 'pretest-stopped.png')))

    def test_qt_push_trial_uses_confirmed_draft_and_reports_platform_acceptance(self):
        from PySide6.QtWidgets import QLineEdit, QMessageBox
        from qt_execution_fakes import save_push_project_name
        from webhook_fakes import FEISHU
        _, identifier = self._configured_execution()
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[identifier]
        save_push_project_name(workspace, context)
        self.controller.open_configuration()
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        dialog = self.controller.configuration_editors[identifier]
        paths = [context.config_dir / name for name in ('test_project_config.ini', 'config.ini')]
        original = [path.read_bytes() for path in paths]
        push = dialog.fields['push']
        push['webhook'].setText(FEISHU)
        push['secret'].setText('push-private-fixture')
        push['dingtalk_flag'].setChecked(False)
        push['at_all'].setChecked(True)
        dialog.fields['project_info']['project_name'].setText('未保存的另一项目名')
        dialog.tabs.setCurrentIndex(5)
        self.app.processEvents()
        self.assertEqual(push['webhook'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(push['webhook']))
        self.assertEqual(push['secret'].echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(password_eye(push['secret']))
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'push-trial-ready.png')))

        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def transport(webhook, secret, text, at_all):
            entered.set()
            if not release.wait(6):
                raise AssertionError('simulated transport was not released')

        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        with patch('src.services.message_push_config_service.send_feishu_text', side_effect=transport) as send, \
                patch('src.services.message_push_config_service.send_text', side_effect=AssertionError('wrong platform')):
            with patch('PySide6.QtWidgets.QMessageBox.question', return_value=no) as question:
                QTest.mouseClick(dialog.push_trial_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: question.called and not dialog.busy)
            send.assert_not_called()
            summary = question.call_args.args[2]
            self.assertEqual(question.call_args.args[-1], no)
            self.assertIn('飞书', summary)
            self.assertIn('已保存试发项目', summary)
            self.assertIn('@所有人：开启', summary)
            self.assertNotIn('未保存的另一项目名', summary)
            self.assertNotIn('push-private-fixture', summary)
            self.assertNotIn('demo-token', summary)

            with patch('PySide6.QtWidgets.QMessageBox.question', return_value=yes):
                QTest.mouseClick(dialog.push_trial_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: entered.is_set() and dialog._push_trial_active)
            self.assertFalse(dialog.push_trial_button.isEnabled())
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
            self.assertTrue(dialog.isVisible())
            self.assertFalse(dialog.close())
            responded = threading.Event()
            QTimer.singleShot(0, responded.set)
            self.wait_for(responded.is_set)
            self.assertEqual(self.window.projects[0].active_task_count, 0)
            release.set()
            self.wait_for(lambda: '飞书已接受' in dialog.feedback.text() and dialog.push_trial_button.isEnabled())
            send.assert_called_once()
            self.assertIn('项目：已保存试发项目', send.call_args.args[2])
            self.assertTrue(send.call_args.kwargs['at_all'])
        self.assertEqual([path.read_bytes() for path in paths], original)
        self.assertTrue(dialog.dirty)
        dialog.resize(620, 460)
        self.app.processEvents()
        page = dialog.tabs.currentWidget()
        self.assertEqual(page.horizontalScrollBar().maximum(), 0)
        page.ensureWidgetVisible(dialog.push_trial_button)
        self.app.processEvents()
        self.assertTrue(page.viewport().rect().contains(dialog.push_trial_button.mapTo(
            page.viewport(), dialog.push_trial_button.rect().center())))
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'push-trial-accepted-small.png')))

    def test_qt_version_query_binds_one_channel_and_fills_only_read_only_fields(self):
        from PySide6.QtWidgets import QMessageBox
        from src.services.device_project_info_service import DeviceProjectInfo
        _, identifier = self._configured_execution()
        self.controller.open_configuration()
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        dialog = self.controller.configuration_editors[identifier]
        context = self.controller.adapter._service.projects.opened[identifier]
        source = context.config_dir / 'test_project_config.ini'
        original = source.read_bytes()
        dialog.tabs.setCurrentIndex(3)
        self.wait_for(lambda: dialog.version_channel.count() == 3)
        self.assertFalse(dialog.version_button.isEnabled())
        self.assertEqual([dialog.version_channel.itemData(i) for i in range(1, 3)], [1, 7])
        dialog.version_channel.setCurrentIndex(dialog.version_channel.findData(7))
        dialog.fields['project_info']['software_version'].setText('基准版本 01')
        dialog.fields['telnet']['login_success_flag'].setText('>')
        dialog.fields['telnet']['login_after_input_str'].setText('fixture shell')
        dialog.fields['telnet']['password'].setText('version-private-fixture')
        dialog.interval.setText('无效输入')
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        self.app.processEvents()
        viewport = dialog.tabs.currentWidget().viewport()
        self.assertTrue(viewport.rect().contains(dialog.version_button.mapTo(viewport, dialog.version_button.rect().center())))
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'version-query-ready.png')))

        no = QMessageBox.StandardButton.No
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=no) as question:
            QTest.mouseClick(dialog.version_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: question.called and not dialog.busy)
        self.assertEqual(question.call_args.args[-1], no)
        summary = question.call_args.args[2]
        self.assertIn('DUT07', summary)
        self.assertIn('fixture shell', summary)
        self.assertNotIn('version-private-fixture', summary)
        self.assertFalse(self.controller.adapter._executions[identifier].jobs)

        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        dialog.fields['telnet']['login_success_flag'].setText('#')
        requests = []

        def query(request, emit):
            requests.append(request)
            entered.set()
            if not release.wait(6):
                raise AssertionError('version query fixture was not released')
            return DeviceProjectInfo('实读版本 07', '内部版本 07', 'Mon Jun 8 10:16:25 UTC 2026')

        with patch('src.services.qt_version_query.query_device_project_info', side_effect=query), \
             patch('PySide6.QtWidgets.QMessageBox.question', return_value=no) as question:
            QTest.mouseClick(dialog.version_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: entered.is_set() and not dialog.tabs.isEnabled())
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
            self.assertTrue(dialog.isVisible())
            self.assertFalse(dialog.close())
            self.assertFalse(self.window.detail.stop_button.isEnabled())
            release.set()
            self.wait_for(lambda: dialog.tabs.isEnabled() and bool(dialog.version_fields[0].text()))
            question.assert_not_called()
        self.assertEqual(requests[0].bind_ip, '192.0.2.7')
        self.assertEqual(requests[0].telnet.password, 'version-private-fixture')
        self.assertEqual([field.text() for field in dialog.version_fields],
            ['实读版本 07', '内部版本 07', 'Mon Jun 8 10:16:25 UTC 2026'])
        self.assertTrue(all(field.isReadOnly() for field in dialog.version_fields))
        self.assertIn('DUT07', dialog.version_target.text())
        self.assertEqual(dialog.fields['project_info']['software_version'].text(), '基准版本 01')
        self.assertEqual(source.read_bytes(), original)
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'version-query-result.png')))
        dialog.resize(620, 460)
        self.app.processEvents()
        page = dialog.tabs.currentWidget()
        self.assertEqual(page.horizontalScrollBar().maximum(), 0)
        page.ensureWidgetVisible(dialog.version_button)
        self.app.processEvents()
        self.assertTrue(page.viewport().rect().contains(dialog.version_button.mapTo(page.viewport(), dialog.version_button.rect().center())))
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'version-query-small.png')))

    def test_qt_configuration_cancel_and_reload_keep_original_files(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_configuration()
        context = self.controller.adapter._service.projects.opened[identifier]
        path = context.config_dir / 'config.ini'
        original = path.read_bytes()
        dialog.fields['push']['secret'].setText('unsaved-private-fixture')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No):
            self.assertFalse(dialog.close())
            dialog.request_reload()
        self.assertTrue(dialog.dirty)
        self.assertFalse(dialog.busy)
        self.assertEqual(path.read_bytes(), original)
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            dialog.request_reload()
            self.wait_for(lambda: not dialog.busy and not dialog.dirty)
        self.assertEqual(path.read_bytes(), original)
        self.assertNotEqual(dialog.fields['push']['secret'].text(), 'unsaved-private-fixture')

    def test_qt_configuration_save_remains_bound_when_switching_projects(self):
        from PySide6.QtWidgets import QMessageBox
        from line_check_assistant.test_item_config_store import TestItemConfigStore
        identifier, dialog = self._open_configuration()
        self.controller.submit('create', self.root / 'other-config', '另一个配置项目')
        self.wait_for(lambda: len(self.window.projects) == 2)
        other = self.window.selected_project
        self.assertNotEqual(other, identifier)
        dialog.fields['project_info']['software_version'].setText('only-first-project')
        with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            dialog.request_save()
            self.wait_for(lambda: not dialog.busy and not dialog.dirty)
        contexts = self.controller.adapter._service.projects.opened
        first = TestItemConfigStore(contexts[identifier].config_dir / 'test_project_config.ini').load()
        second = TestItemConfigStore(contexts[other].config_dir / 'test_project_config.ini').load()
        self.assertEqual(first.project_info.software_version, 'only-first-project')
        self.assertNotEqual(second.project_info.software_version, 'only-first-project')
        self.assertEqual(self.window.selected_project, other)

    def test_qt_configuration_save_busy_close_keeps_event_loop_responsive(self):
        from PySide6.QtWidgets import QMessageBox
        identifier, dialog = self._open_configuration()
        service = self.controller.adapter._executions[identifier].configuration
        original = service._replace
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def delayed(path, value):
            entered.set()
            release.wait(5)
            original(path, value)
        try:
            with patch.object(service, '_replace', side_effect=delayed), \
                 patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
                dialog.fields['runtime']['number_of_tests'].setText('49')
                dialog.request_save()
                self.wait_for(entered.is_set)
                self.assertTrue(dialog.busy)
                self.assertFalse(dialog.close())
                self.window.close()
                self.assertFalse(self.controller.closing)
                self.assertFalse(self.controller.dispose_closed_window())
                self.assertIs(self.controller.log_history.workspace, self.controller)
                ticks = []
                QTimer.singleShot(0, lambda: ticks.append(True))
                self.app.processEvents()
                self.assertTrue(ticks)
                release.set()
                self.wait_for(lambda: not dialog.busy and not dialog.dirty)
        finally:
            release.set()

    def _open_channel_editor(self):
        existing = {project.project_id for project in self.window.projects}
        self.controller.submit('create', self.root / 'channel-config', '通道绑定验证项目')
        self.wait_for(lambda: self.window.selected_project and self.window.selected_project not in existing)
        identifier = self.window.selected_project
        QTest.mouseClick(self.window.detail.channel_edit_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        return identifier, self.controller.configuration_editors[identifier]

    def test_qt_channel_editor_preview_cancel_save_and_small_layout(self):
        from PySide6.QtWidgets import QLabel, QMessageBox, QPushButton, QTableWidget
        from line_check_assistant.config_store import ChannelConfigStore
        from src.models.network_adapter import AdapterIdentity
        identifier, dialog = self._open_channel_editor()
        self.wait_for(lambda: not dialog.resources_refreshing)
        detail = self.window.detail
        matrix = detail.channels

        def visible_numbers():
            return tuple(channel.number for channel in matrix.channels)

        original_selection = visible_numbers()
        original_cards = tuple(tile.text() for tile in matrix.tiles)
        self.assertEqual(dialog.rows, [])
        self.assertEqual(dialog.selection_count.text(), '已选 0 / 16')
        self.assertTrue(dialog.add_button.isVisible())
        self.assertFalse(dialog.all_button.isEnabled())
        QTest.mouseClick(dialog.add_button, Qt.MouseButton.LeftButton)
        self.assertIs(dialog.focusWidget(), dialog.rows[0].vlan)
        first = dialog.rows[0]
        self.assertEqual(first.dut_label.text(), 'DUT01')
        for width in (900, 520):
            dialog.resize(width, 600)
            self.app.processEvents()
            for box in (first.port, first.power_port):
                previous = box.currentText()
                box.setEditText('COM1024')
                assert_full_editor_text(self, box.lineEdit())
                box.setEditText(previous)
        self.assertEqual(first.enabled.accessibleName(), 'DUT01')
        self.assertTrue(first.enabled.isChecked())
        self.assertEqual(first.dut_label.property('dutState'), 'selected')
        QTest.mouseClick(first.dut_label, Qt.MouseButton.LeftButton)
        self.assertFalse(first.enabled.isChecked())
        self.assertIs(dialog.focusWidget(), first.enabled)
        self.assertEqual(first.dut_label.property('dutState'), 'unselected')
        QTest.keyClick(first.enabled, Qt.Key.Key_Space)
        self.assertTrue(first.enabled.isChecked())
        self.assertEqual(first.dut_label.property('dutState'), 'selected')
        QTest.mousePress(first.dut_label, Qt.MouseButton.LeftButton)
        QTest.mouseRelease(first.dut_label, Qt.MouseButton.LeftButton, pos=QPoint(-5, -5))
        self.assertTrue(first.enabled.isChecked())
        self.assertTrue(dialog.dirty)
        for _ in range(6):
            dialog.add_button.click()
        self.assertEqual([row.number for row in dialog.rows], list(range(1, 8)))
        dialog.select_all(False)
        self.assertEqual(len(dialog.rows), 7)
        dialog.device_ip.setText('192.168.1.1')
        for index, vlan, port in ((0, 'VLAN116', 'COM16'), (1, 'VLAN115', 'COM15'), (6, 'VLAN122', 'COM22')):
            row = dialog.rows[index]
            row.enabled.setChecked(True)
            row.vlan.setCurrentText(vlan)
            row.port.setCurrentText(port)
            row.power_port.setCurrentText('COM101' if index == 0 else 'COM102')
            row.power_channel.setCurrentIndex(row.power_channel.findData(str(index + 1)))
        dialog.rows[2].vlan.setCurrentText('VLAN140')
        dialog.rows[2].port.setCurrentText('COM40')
        context = self.controller.adapter._service.projects.opened[identifier]
        path = context.config_dir / 'network_card_ip.ini'
        before = path.read_bytes()
        with patch('src.core.network_adapter.read_adapter_identities', return_value=(AdapterIdentity('VLAN116', 'fixture-guid'),)), \
             patch('src.core.serial_inventory.list_serial_port_names', return_value=['COM16', 'COM102']):
            dialog.request_resources()
            self.wait_for(lambda: not dialog.resources_refreshing)
        self.assertEqual(dialog.rows[2].port.currentText(), 'COM40')
        self.assertEqual(dialog.rows[0].power_port.currentText(), 'COM101')
        self.assertEqual(dialog.rows[1].power_port.currentText(), 'COM102')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as prompt:
            QTest.keyClick(dialog, Qt.Key_Escape)
            self.assertTrue(dialog.isVisible())
            self.assertTrue(dialog.dirty)
            prompt.assert_called_once()
        QTest.mouseClick(dialog.save_button, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: dialog.save_review is not None)
        preview_table = dialog.save_review.findChild(QTableWidget)
        self.assertEqual([preview_table.item(row, 0).text() for row in range(3)], ['DUT01', 'DUT02', 'DUT07'])
        self.assertEqual(preview_table.item(2, 4).text(), 'COM102 / CH7')
        summary = ' '.join(item.text() for item in dialog.save_review.findChildren(QLabel) if item.isVisible())
        for expected in ('DUT01、DUT02、DUT07', 'COM101、COM102', '本次变更'):
            self.assertIn(expected, summary)
        back = next(b for b in dialog.save_review.findChildren(QPushButton) if b.text() == '返回修改')
        self.assertTrue(back.isDefault())
        QTest.mouseClick(back, Qt.LeftButton)
        self.wait_for(lambda: not dialog.busy)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(dialog.dirty)
        self.assertEqual(visible_numbers(), original_selection)
        self.assertEqual(tuple(tile.text() for tile in matrix.tiles), original_cards)
        revision = context.identity.revision
        self._confirm_channel_save(dialog)
        self.wait_for(lambda: not dialog.busy and not dialog.dirty and context.identity.revision != revision)
        self.assertEqual([c.section for c in ChannelConfigStore(path).load()], ['channel_1', 'channel_2', 'channel_7'])
        self.assertEqual([(b.port, b.physical_channel) for b in ChannelConfigStore(path).load_power_bindings()],
                         [('COM101', 1), ('COM102', 2), ('COM102', 7)])
        self.wait_for(lambda: visible_numbers() == (1, 2, 7))
        self.assertEqual([tile.text().splitlines()[-1] for tile in matrix.tiles],
                         ['VLAN116 / COM16', 'VLAN115 / COM15', 'VLAN122 / COM22'])
        self.assertEqual(detail.channel_model.channels, matrix.channels)
        self.assertEqual(dialog.rows[2].port.currentText(), 'COM40')
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        for width, height in ((1100, 740), (620, 500)):
            dialog.resize(width, height)
            self.app.processEvents()
            if width == 1100:
                for aging in (False, True):
                    dialog.set_service_aging(aging)
                    for policy in (Qt.ScrollBarAlwaysOff, Qt.ScrollBarAlwaysOn):
                        dialog.scroll.setVerticalScrollBarPolicy(policy)
                        QTest.qWait(25)
                        for row in (dialog.rows[0], dialog.rows[-1]):
                            fields = (row.dut_heading, row.vlan, row.port, row.source, row.power_port, row.power_channel)
                            for caption, field in zip(dialog.header_labels, fields):
                                self.assertEqual(caption.isVisible(), field.isVisible())
                                if field.isVisible():
                                    delta = caption.mapTo(dialog, QPoint()).x() - field.mapTo(dialog, QPoint()).x()
                                    self.assertLessEqual(abs(delta), 1, (row.number, caption.text(), delta))
                dialog.set_service_aging(False)
                dialog.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
                self.app.processEvents()
            self.assertEqual(dialog.scroll.horizontalScrollBar().maximum(), 0)
            self.assertTrue(dialog.rect().contains(dialog.save_button.mapTo(dialog, QPoint(0, 0))))
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / f'channel-editor-{width}.png')))
        dialog.select_all(True)
        self.assertTrue(all(r.enabled.isChecked() for r in dialog.rows))
        dialog.select_all(False)
        self.assertEqual(dialog.rows[2].port.currentText(), 'COM40')
        self.assertEqual(len(ChannelConfigStore(path).load()), 3)
        dialog.rows[0].enabled.setChecked(True)
        dialog.rows[6].enabled.setChecked(True)
        self._confirm_channel_save(dialog)
        self.wait_for(lambda: not dialog.busy and not dialog.dirty and visible_numbers() == (1, 7))
        self.assertEqual([tile.text().splitlines()[-1] for tile in matrix.tiles], ['VLAN116 / COM16', 'VLAN122 / COM22'])
        self.assertEqual(detail.channel_model.channels, matrix.channels)
        self.assertEqual(len(ChannelConfigStore(path).load()), 2)
        self.assertTrue(dialog.close())
        self.wait_for(lambda: identifier not in self.controller.configuration_editors
                      and not self.controller.adapter._executions[identifier].editor_open)
        self.controller.open_channels()
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        reopened = self.controller.configuration_editors[identifier]
        self.assertEqual([row.number for row in reopened.rows], [1, 7])
        self.assertEqual(reopened.selection_count.text(), '已选 2 / 16')
        reopened.add_button.click()
        self.assertEqual([row.number for row in reopened.rows], [1, 2, 7])
        for _ in range(13):
            reopened.add_button.click()
        self.assertEqual([row.dut_label.text() for row in reopened.rows],
                         [f'DUT{n:02d}' for n in range(1, 17)])
        from src.ui.qt.theme import V13_PALETTE
        representatives = [reopened.rows[i] for i in (0, 8, 15)]
        for width in (620, 1100):
            reopened.resize(width, 500)
            QTest.qWait(30)
            self.assertEqual(reopened.scroll.horizontalScrollBar().maximum(), 0)
            self.assertEqual(len({row.dut_label.width() for row in representatives}), 1)
            if reopened.column_header.isVisible():
                self.assertEqual(reopened.header_labels[0].text(), 'DUT')
            for row in representatives:
                reopened.scroll.ensureWidgetVisible(row.dut_label)
                self.assertEqual(row.dut_label.font().pixelSize(), 15)
                self.assertTrue(row.dut_label.font().bold())
                self.assertTrue(row.rect().contains(row.dut_heading.geometry()))
                if not reopened.column_header.isVisible():
                    self.assertLess(row.dut_label.mapTo(row, row.dut_label.rect().bottomRight()).x(),
                                    row.vlan.mapTo(row, QPoint()).x())
                    self.assertLess(row.vlan.mapTo(row, row.vlan.rect().bottomRight()).y(),
                                    row.source.mapTo(row, QPoint()).y(),
                                    (width, row.number, row.size()))
                self.app.processEvents()
                viewport = reopened.scroll.viewport()
                point = row.dut_label.mapTo(viewport, QPoint(4, row.dut_label.height() // 2))
                self.assertTrue(viewport.rect().contains(point), (width, row.number, point))
                view = viewport.grab()
                pixels = view.toImage()
                color = pixels.pixelColor(round(point.x() * view.devicePixelRatio()),
                                          round(point.y() * view.devicePixelRatio()))
                self.assertEqual(color.name(), V13_PALETTE.selected_background.lower(),
                                 (width, row.number, point, color.getRgb(), row.dut_label.property('dutState')))
        self.assertTrue(reopened.add_button.isHidden())
        self.assertEqual(reopened.selection_count.text(), '已选 16 / 16')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            reopened.reload_button.click()
            self.wait_for(lambda: not reopened.busy and not reopened.dirty)
        self.assertEqual([row.number for row in reopened.rows], [1, 7])


    def test_qt_interruption_review_updates_attention_and_keeps_original_history(self):
        from contextlib import closing
        import sqlite3
        from types import SimpleNamespace
        from PySide6.QtWidgets import QDialogButtonBox, QLineEdit
        from src.models.workbench_presentation import matches_project_filter
        from src.services.capability_jobs import CapabilityJobs
        from test_qt_log_history import QtLogHistoryTests

        root = self.root / 'interrupted-project'
        self.controller.submit('create', root, '开关机核对')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project_id = self.window.selected_project
        service = self.controller.adapter._service
        context = service.projects.opened[project_id]
        job = 'interrupted-power'
        fixture = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        try:
            QtLogHistoryTests.insert_job(fixture, job, 1795040380)
            fixture.event(job, 'pipeline', '已向 CH01 和 CH02 下发上电指令')
            with fixture.db:
                fixture.db.execute("""UPDATE jobs SET capability='pipeline.start',state='unknown',
                                   stage='process_interrupted',payload=? WHERE id=?""",
                                   (json.dumps({'arguments': {'tasks': ['legacy_power_test'], 'channel_ids': [1, 2]}}), job))
        finally:
            fixture.close()
        run = service.projects.snapshot(context)
        service.status.begin(context, job, run, 'pipeline.start')
        service.status.update(job, 'unknown')
        original = (run / 'run.json').read_bytes()
        database = fixture.directory / 'capability_jobs.sqlite3'
        original_jobs = database.read_bytes()
        with closing(sqlite3.connect(database)) as writer:
            writer.execute('BEGIN EXCLUSIVE')
            self.controller.submit('refresh')
            self.wait_for(lambda: self.window.detail.project and any(
                row.receipt_read_error for row in self.window.detail.project.attention_records or ()))
            self.window.detail.focus_attention()
            dialog = self.window.detail._metric_dialog
            self.assertTrue(dialog.review_button.isVisible())
            self.assertFalse(dialog.review_button.isEnabled())
            self.assertIn('正在重新读取', dialog.receipt_status.text())
            self.wait_for(dialog.reread_button.isVisible)
            self.assertIn('被占用', dialog.receipt_status.text())
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                self.assertTrue(dialog.grab().save(str(Path(output) / 'receipt-read-unavailable.png')))
            with patch.object(self.controller, 'submit', wraps=self.controller.submit) as submit:
                dialog.reread_button.click()
                submit.assert_called_once_with('refresh')
            self.assertFalse(dialog.review_button.isEnabled())
            self.wait_for(dialog.reread_button.isVisible)
        self.wait_for(dialog.review_button.isEnabled)
        self.assertIs(dialog, self.window.detail._metric_dialog)
        self.assertTrue(dialog.receipt_status.isHidden())
        self.assertTrue(dialog.reread_button.isHidden())
        recovered_batch = self.window.detail.project
        self.assertTrue(matches_project_filter(self.window.detail.project, 'unknown'))
        self.assertTrue(dialog.review_button.isVisible())
        self.assertIn('全流程测试结果未知', dialog.record_text.toPlainText())
        self.assertIn('已向 CH01 和 CH02 下发上电指令', dialog.record_text.toPlainText())
        dialog.review_button.click()
        dialog.confirmation.reject()
        self.assertEqual(dialog.table.rowCount(), 1)
        self.assertFalse((context.history / 'attention_reviews').exists())
        with patch('src.services.interrupted_task_review.atomic_json', side_effect=PermissionError), \
             patch('src.services.power_worker_lifetime.power_worker_notice', return_value=''):
            dialog.review_button.click()
            dialog.confirmation.accept()
            self.wait_for(lambda: '保存核对记录' in dialog.feedback.text() and dialog.request_id is None)
        self.assertEqual(dialog.table.rowCount(), 1)
        dialog.review_button.click()
        prompt = dialog.confirmation
        prompt.findChild(QLineEdit).setText('现场确认任务已经结束')
        with patch('src.services.power_worker_lifetime.power_worker_notice', return_value=''):
            prompt.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()
            self.wait_for(lambda: dialog.table.rowCount() == 0 and dialog.request_id is None)
        self.assertIn('当前异常 0', dialog.summary.text())
        self.assertTrue(dialog.empty.isVisible())
        self.assertIn('已现场核对', dialog.empty.text())
        dialog.close()
        old_adapter = self.controller.adapter
        self.window.close()
        self.wait_for(lambda: old_adapter.closed.is_set() and not self.window.isVisible())
        self.window = MainWindow(demo=False)
        self.controller = WorkspaceController(self.window, Path(__file__).resolve().parents[1],
                                              directory=self.root / 'workspace')
        self.window.show()
        self.wait_for(lambda: self.controller.ready and self.window.selected_project == project_id)
        project = self.window.projects[0]
        self.assertEqual((project.attention_text, project.overview_state), ('0', 'reviewed_unknown'))
        for key in ('unknown', 'attention'):
            self.assertFalse(matches_project_filter(project, key))
        self.controller.history_action.trigger()
        history = self.controller.log_history
        self.wait_for(lambda: project_id in history.windows and history.windows[project_id].jobs.currentData() == job)
        panel = history.windows[project_id]
        self.assertIn('结果未知', panel.jobs.currentText())
        self.assertIn('现场确认任务已经结束', panel.review_info.text())
        self.assertRegex(panel.review_info.text(), r'\d{4}-\d\d-\d\d')
        self.assertEqual(original, (run / 'run.json').read_bytes())
        self.assertEqual(original_jobs, database.read_bytes())
        panel.close()
        restarted = self.controller.adapter._service
        new_context = restarted.projects.opened[project_id]
        next_run = restarted.projects.snapshot(new_context)
        restarted.status.begin(new_context, 'second-interrupted-job', next_run, 'pipeline.start')
        restarted.status.update('second-interrupted-job', 'unknown')
        self.controller.submit('refresh')
        self.wait_for(lambda: self.window.detail.project.run_id == next_run.name)
        self.window.detail.focus_attention()
        next_dialog = self.window.detail._metric_dialog
        self.assertTrue(next_dialog.review_button.isVisible())
        self.assertFalse(next_dialog.review_button.isEnabled())
        next_dialog.refresh_review(recovered_batch)
        self.assertFalse(next_dialog.review_button.isEnabled())
        self.assertIn(next_run.name, next_dialog.summary.text())
        with patch.object(self.controller, 'submit', wraps=self.controller.submit) as submit:
            self.window.detail.receipt_reread_requested.emit(project_id, recovered_batch.run_id)
            submit.assert_not_called()

    def test_qt_history_shows_interrupted_job_without_a_review_action(self):
        from types import SimpleNamespace
        from src.services.capability_jobs import CapabilityJobs
        from test_qt_log_history import QtLogHistoryTests

        self.controller.submit('create', self.root / 'job-history', '中断任务历史')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project_id = self.window.selected_project
        context = self.controller.adapter._service.projects.opened[project_id]
        identifier = 'interrupted-job-fixture'
        fixture = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        try:
            QtLogHistoryTests.insert_job(fixture, identifier, 1795040380)
            with fixture.db:
                fixture.db.execute('UPDATE jobs SET state=? WHERE id=?', ('running', identifier))
        finally:
            fixture.close()
        database = fixture.directory / 'capability_jobs.sqlite3'
        original = database.read_bytes()
        self.controller.history_action.trigger()
        history = self.controller.log_history
        self.wait_for(lambda: project_id in history.windows and '结果未知' in history.windows[project_id].jobs.currentText())
        dialog = history.windows[project_id]
        self.assertEqual(dialog.jobs.currentData(), identifier)
        self.assertNotIn(project_id, self.controller.adapter._executions)
        self.assertFalse(dialog.stop_action.isEnabled())
        self.assertNotIn('现场核实结果…', [action.text() for action in dialog.job_menu.actions()])
        self.assertEqual(database.read_bytes(), original)

    def test_qt_saved_material_error_and_cancel_leave_active_fake_power_job_unchanged(self):
        from contextlib import ExitStack
        from types import SimpleNamespace
        from PySide6.QtWidgets import QMessageBox
        from src.services.capability_jobs import CapabilityJobs
        from src.services.qt_archived_logs import _read_page
        from src.services.qt_power_logs import summarize_history_materials
        from test_qt_log_history import MaterialReadOverlapProbe, QtLogHistoryTests
        import serial

        engine, project = self._configured_execution(numbers=(1, 7))
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[project]
        historical = 'fixture-history-before-active-power'
        jobs = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        try:
            QtLogHistoryTests.insert_job(jobs, historical, 1795040100)
            with jobs.db:
                jobs.db.execute('UPDATE jobs SET payload=? WHERE id=?',
                                (json.dumps({'arguments': {'channel_ids': [1, 7]}}), historical))
        finally:
            jobs.close()
        old_run = workspace.projects.snapshot(context)
        workspace.status.begin(context, historical, old_run, 'aging.start')
        workspace.status.update(historical, 'succeeded')
        paths = {}
        for channel in (1, 7):
            directory = old_run / f'Auto_power_on_off_tool/test_results/device_{channel}'
            directory.mkdir(parents=True)
            path = directory / f'device_{channel}_wifi_20261120221001.log'
            path.write_text(f'2026-11-20 22:10:01.123456 [INFO] [WiFi] 通道{channel} 第1轮 fixture\n', encoding='utf-8')
            paths[channel] = path
        old_bytes = {p: p.read_bytes() for p in (*paths.values(), old_run / 'run.json')}
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        with ExitStack() as stack:
            deny = []
            for endpoint in ('requests.sessions.Session.request', 'socket.create_connection',
                             'socket.socket.connect', 'socket.socket.connect_ex', 'socket.socket.send',
                             'socket.socket.sendall', 'socket.socket.sendto', 'socket.getaddrinfo',
                             'socket.socket.bind', 'socket.socket.listen'):
                deny.append(stack.enter_context(patch(endpoint, side_effect=AssertionError('live I/O forbidden'))))
            stack.enter_context(patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes))
            stack.enter_context(patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes))
            self.wait_for(self.window.detail.start_button.isEnabled)
            QTest.mouseClick(self.window.detail.start_button, Qt.MouseButton.LeftButton)
            try:
                self.wait_for(engine.started.is_set)
                self.wait_for(lambda: self.window.projects[0].state == 'running' and self.window.projects[0].progress == 68)
                active = self.window.projects[0].run_id
                self.assertNotEqual(active, historical)
                active_store = self.controller.adapter._executions[project].capabilities.jobs
                self.assertEqual(len(engine.calls), 1)
                active_context, _ = engine.calls[0]

                def job_snapshot():
                    with active_store.lock:
                        row = active_store._row(active)
                        events = tuple(active_store.db.execute('SELECT stage,message FROM job_events WHERE job_id=? ORDER BY id', (active,)))
                    return row['state'], row['result'], events

                before = job_snapshot()
                leases = dict(workspace.resources.owners)
                self.assertEqual(before[:2], ('running', None))
                self.assertTrue(any('fixture stage' in message for _, message in before[2]))
                self.assertTrue(leases)

                def unchanged():
                    self.assertEqual(job_snapshot(), before)
                    self.assertEqual(dict(workspace.resources.owners), leases)
                    self.assertEqual((self.window.projects[0].run_id, self.window.projects[0].state,
                                      self.window.projects[0].progress), (active, 'running', 68))
                    self.assertFalse(active_context.stop_event.is_set())
                    self.assertFalse(engine.stop_observed.is_set())
                    self.assertEqual(len(engine.calls), 1)

                self.controller.history_action.trigger()
                history = self.controller.log_history
                self.wait_for(lambda: project in history.windows and history.windows[project].jobs.findData(historical) >= 0)
                dialog = history.windows[project]
                dialog.jobs.setCurrentIndex(dialog.jobs.findData(historical))
                self.wait_for(dialog.result_files_action.isEnabled)
                dialog.result_files_action.trigger()
                self.wait_for(lambda: dialog.result_files_dialog is not None)
                files = dialog.result_files_dialog
                first, other = (next(files.files.item(i) for i in range(files.files.count())
                                     if files.files.item(i).data(Qt.ItemDataRole.UserRole) == paths[n]) for n in (1, 7))
                QTest.mouseClick(files.files.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                                 files.files.visualItemRect(first).center())
                QTest.mouseClick(files.files.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier,
                                 files.files.visualItemRect(other).center())
                self.assertEqual([row.channel for row in files.summary_target().channels], [1, 7])

                overlap = MaterialReadOverlapProbe(tuple(paths.values()), tuple(paths.values()))
                with overlap.patch_open():
                    files.summary_action.trigger()
                    self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
                self.assertIn('已完成核对 2 个', files.summary.toPlainText())
                self.assertEqual(overlap.evidence(), dict(peak=2, workers=2, active=0, opened=2, closed=2, all_closed=True))
                unchanged()

                def unreadable(path, *args):
                    if path == paths[7]:
                        raise PermissionError('fixture history read failure')
                    return _read_page(path, *args)

                with patch('src.services.qt_archived_logs._read_page', side_effect=unreadable):
                    files.summary_action.trigger()
                    self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
                self.assertIn('DUT07 · 已完成核对 · 无可读资料', files.summary.toPlainText())
                self.assertIn('无法读取 1 份', files.summary.toPlainText())
                self.assertIn(paths[1].name + '@0:1', files.summary.toPlainText())
                unchanged()

                first_done = threading.Event()

                def delayed(ctx, record, target, stop):
                    if target.channel == 1:
                        result = summarize_history_materials(ctx, record, target, stop)
                        first_done.set()
                        return result
                    if target.channel == 7:
                        if not first_done.wait(10):
                            raise AssertionError('first channel did not complete')
                        entered.set()
                        if not release.wait(15):
                            raise AssertionError('fixture history reader not released')
                    return summarize_history_materials(ctx, record, target, stop)

                with patch('src.services.qt_power_logs.summarize_history_materials', side_effect=delayed):
                    files.summary_action.trigger()
                    self.wait_for(entered.is_set)
                    unchanged()
                    files.summary_cancel.click()
                    self.assertTrue(files.summary_pending)
                    release.set()
                    self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
                self.assertIn('已完成核对 1 个', files.summary.toPlainText())
                self.assertIn('DUT07 · 已取消', files.summary.toPlainText())
                self.assertIn(paths[1].name + '@0:1', files.summary.toPlainText())
                unchanged()
                files.close()
                dialog.close()
                self.wait_for(lambda: not self.controller.adapter._history_reads and not history.summary_requests)
                unchanged()

                engine.finish.set()
                self.wait_for(lambda: self.window.projects[0].state == 'completed'
                              and active_store.idle and not workspace.resources.owners)
                state, result, events = job_snapshot()
                self.assertEqual(state, 'succeeded')
                self.assertTrue(result['ok'])
                self.assertEqual(result['state'], 'succeeded')
                self.assertEqual([item['ok'] for item in result['items']], [True])
                self.assertEqual(events[:len(before[2])], before[2])
                self.assertTrue(any('fixture result' in message for _, message in events))
                self.assertFalse(engine.stop_observed.is_set())
                self.assertFalse(workspace.resources.owners)
                self.assertEqual(old_bytes, {p: p.read_bytes() for p in old_bytes})
                serial.Serial.assert_not_called()
                for guard in deny:
                    guard.assert_not_called()
                print('ACTIVE_FAKE_HISTORY_EVIDENCE: ' + json.dumps(dict(
                    running_state=before[0], running_progress=68, running_result=before[1],
                    original_events=len(before[2]), final_events=len(events),
                    original_event_prefix_preserved=events[:len(before[2])] == before[2],
                    final_state=state, final_ok=result['ok'], final_items_ok=[item['ok'] for item in result['items']],
                    final_output_marker=any('fixture result' in message for _, message in events),
                    stop_observed=engine.stop_observed.is_set(), resources_released=not workspace.resources.owners,
                    original_history_unchanged=old_bytes == {p: p.read_bytes() for p in old_bytes},
                    physical_serial_calls=serial.Serial.call_count, blocked_network_calls=sum(guard.call_count for guard in deny),
                    parallel_reads=overlap.evidence())))
            finally:
                release.set()
                engine.finish.set()
                engine.release_stop.set()

    def test_qt_multi_channel_saved_material_summary_preserves_independent_and_cancelled_results(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from src.services.capability_jobs import CapabilityJobs
        from src.services.qt_archived_logs import _read_page
        from src.services.qt_power_logs import summarize_history_materials, summarize_history_materials_batch
        from src.services.qt_workspace_adapter import ProjectCommandResult
        from test_qt_log_history import MaterialReadOverlapProbe, QtLogHistoryTests

        self.controller.submit('create', self.root / '多通道汇总', '留存项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.selected_project
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[project]
        jobs = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        old, newer = 'fixture-summary-batch-a', 'fixture-summary-batch-b'
        runs, paths = {}, {}
        try:
            for order, job in enumerate((old, newer), 1):
                QtLogHistoryTests.insert_job(jobs, job, 1795040100 + order)
                with jobs.db:
                    jobs.db.execute('UPDATE jobs SET payload=? WHERE id=?',
                                    (json.dumps({'arguments': {'channel_ids': [7, 8, 9]}}), job))
                run = workspace.projects.snapshot(context)
                workspace.status.begin(context, job, run, 'aging.start')
                workspace.status.update(job, 'succeeded')
                runs[job] = run
                paths[job] = {}
                for channel in (7, 8, 9):
                    directory = run / f'Auto_power_on_off_tool/test_results/device_{channel}'
                    directory.mkdir(parents=True)
                    wifi = directory / f'device_{channel}_wifi_2026112022100{order}.log'
                    wifi.write_text(f'2026-11-20 22:10:0{order}.123456 [WARN] [WiFi] 通道{channel} 第{order}轮 fixture-private\n',
                                    encoding='utf-8')
                    paths[job][channel] = [wifi]
                    if channel != 8:
                        power = directory / f'device_{channel}_command_results_2026112022100{order}.log'
                        power.write_text(f'通道 {channel} ping 通\n', encoding='utf-8')
                        paths[job][channel].append(power)
        finally:
            jobs.close()
        originals = {p: p.read_bytes() for items in paths.values() for group in items.values() for p in group}
        originals.update({run / 'run.json': (run / 'run.json').read_bytes() for run in runs.values()})
        database = jobs.directory / 'capability_jobs.sqlite3'
        originals[database] = database.read_bytes()
        self.controller.submit('create', self.root / '另一个项目', '另一项目')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != project)
        other = self.window.selected_project
        self.window.select_project(project)
        self.controller.history_action.trigger()
        history = self.controller.log_history
        self.wait_for(lambda: project in history.windows and history.windows[project].result_files_action.isEnabled())
        dialog = history.windows[project]

        def open_files(job):
            dialog.jobs.setCurrentIndex(dialog.jobs.findData(job))
            self.wait_for(dialog.result_files_action.isEnabled)
            dialog.result_files_action.trigger()
            self.wait_for(lambda: dialog.result_files_dialog is not None)
            return dialog.result_files_dialog

        def select_channels(files, job, channels):
            for index, channel in enumerate(channels):
                path = paths[job][channel][0]
                item = next(files.files.item(i) for i in range(files.files.count())
                            if files.files.item(i).data(Qt.ItemDataRole.UserRole) == path)
                files.files.scrollToItem(item)
                QTest.mouseClick(files.files.viewport(), Qt.MouseButton.LeftButton,
                                 Qt.KeyboardModifier.ControlModifier if index else Qt.KeyboardModifier.NoModifier,
                                 files.files.visualItemRect(item).center())
            self.assertEqual([row.channel for row in files.summary_target().channels], list(channels))
            self.assertFalse(files.open_button.isEnabled())
            files.files.customContextMenuRequested.emit(files.files.visualItemRect(item).center())
            self.wait_for(files.file_menu.isVisible)
            self.assertEqual(len(files.files.selectedItems()), len(channels))
            files.file_menu.hide()

        files = open_files(old)
        select_channels(files, old, (7, 8, 9))
        overlap = MaterialReadOverlapProbe(tuple(path for group in paths[old].values() for path in group),
                                           (paths[old][7][1], paths[old][8][0]))

        def unreadable(path, *args):
            if path == paths[old][9][0]:
                raise PermissionError('fixture')
            return _read_page(path, *args)

        with overlap.patch_open(), patch('src.services.qt_archived_logs._read_page', side_effect=unreadable):
            files.summary_action.trigger()
            self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
        text = files.summary.toPlainText()
        for expected in (project, runs[old].name, '选定 3 个通道', '已完成核对 3 个',
                         '其中资料缺失或读取失败 2 个', 'DUT07 · 已完成核对', 'DUT08 · 已完成核对',
                         'DUT09 · 已完成核对', paths[old][7][0].name + '@0:1',
                         paths[old][8][0].name + '@0:1', paths[old][9][1].name + '@0:1',
                         '读取 1 份，缺失 0 份，无法读取 1 份'):
            self.assertIn(expected, text)
        self.assertNotIn(paths[old][9][0].name + '@', text)
        self.assertNotIn(runs[newer].name, text)
        self.assertNotIn('fixture-private', text)
        self.assertEqual(overlap.evidence(), dict(peak=2, workers=2, active=0, opened=4, closed=4, all_closed=True))
        self.assertLess(text.index('DUT07 · 已完成核对'), text.index('DUT08 · 已完成核对'))
        self.assertLess(text.index('DUT08 · 已完成核对'), text.index('DUT09 · 已完成核对'))
        print('MATERIAL_PARALLEL_QT_EVIDENCE: ' + json.dumps(overlap.evidence()))

        started, release = threading.Event(), threading.Event()
        first_done = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def delayed_channel(ctx, record, row, stop):
            calls.append(row.channel)
            if row.channel == 7:
                result = summarize_history_materials(ctx, record, row, stop)
                first_done.set()
                return result
            if row.channel == 8:
                if not first_done.wait(10):
                    raise AssertionError('first channel did not complete')
                started.set()
                if not release.wait(15):
                    raise AssertionError('fixture release missing')
            return summarize_history_materials(ctx, record, row, stop)

        with patch('src.services.qt_power_logs.summarize_history_materials', side_effect=delayed_channel):
            files.summary_action.trigger()
            self.wait_for(started.is_set)
            files.summary_cancel.click()
            self.assertTrue(files.summary_pending)
            self.assertFalse(files.summary_cancel.isEnabled())
            release.set()
            self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
        self.assertCountEqual(calls, [7, 8])
        text = files.summary.toPlainText()
        self.assertIn('已完成核对 1 个', text)
        self.assertIn('已取消 2 个', text)
        self.assertIn(paths[old][7][0].name + '@0:1', text)
        self.assertIn('DUT08 · 已取消', text)
        self.assertIn('DUT09 · 已取消', text)
        self.assertNotIn(paths[old][8][0].name + '@', text)

        late, late_stops = [], []
        started.clear()
        release.clear()

        def delayed_batch(ctx, record, target, stop):
            late_stops.append(stop)
            started.set()
            if not release.wait(15):
                raise AssertionError('fixture release missing')
            result = summarize_history_materials_batch(ctx, record, target, threading.Event())
            first = result.entries[0]
            stale = replace(result, entries=(replace(first, summary=replace(first.summary, text='LATE OLD REPORT')),
                                             *result.entries[1:]))
            late.append(stale)
            return stale

        with patch('src.services.qt_power_logs.summarize_history_materials_batch', side_effect=delayed_batch):
            files.summary_action.trigger()
            self.wait_for(started.is_set)
            old_request = next(iter(history.summary_requests))
            self.window.select_project(other)
            self.window.select_project(project)
            self.assertFalse(files.summary_pending)
            self.assertFalse(files.summary.isVisible())
            release.set()
            self.wait_for(lambda: not self.controller.adapter._history_reads)
            self.assertFalse(files.summary.isVisible())

        started.clear()
        release.clear()
        with patch('src.services.qt_power_logs.summarize_history_materials_batch', side_effect=delayed_batch):
            files.summary_action.trigger()
            self.wait_for(started.is_set)
            files.close()
            self.assertTrue(late_stops[-1].is_set())
            self.assertFalse(history.summary_requests)
            release.set()
            self.wait_for(lambda: not self.controller.adapter._history_reads)
        files = open_files(old)
        select_channels(files, old, (7, 8, 9))

        started.clear()
        release.clear()
        with patch('src.services.qt_power_logs.summarize_history_materials_batch', side_effect=delayed_batch):
            files.summary_action.trigger()
            self.wait_for(started.is_set)
            dialog.jobs.setCurrentIndex(dialog.jobs.findData(newer))
            dialog.jobs.setCurrentIndex(dialog.jobs.findData(old))
            self.assertFalse(files.summary_pending)
            self.assertIn('作废', files.feedback.text())
            files.close()
            release.set()
            self.wait_for(lambda: not self.controller.adapter._history_reads and not dialog.busy)
        files = open_files(newer)
        select_channels(files, newer, (7, 8))
        files.summary_action.trigger()
        self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
        actual = files.summary.toPlainText()
        self.assertIn(runs[newer].name, actual)
        self.assertIn('选定 2 个通道', actual)
        self.assertNotIn(runs[old].name, actual)
        self.assertTrue(history.handle_result(ProjectCommandResult(old_request, 'history_material_batch_summary', project, '', late[0])))
        self.assertEqual(actual, files.summary.toPlainText())
        self.assertNotIn('LATE OLD REPORT', actual)
        self.assertNotIn(project, self.controller.adapter._executions)
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})

    def test_qt_saved_material_report_reopens_exact_history_without_source_read(self):
        from types import SimpleNamespace
        from src.services.capability_jobs import CapabilityJobs
        from src.models.qt_log_history import SavedMaterialReports
        from test_qt_log_history import QtLogHistoryTests

        root = self.root / 'persisted-material'
        self.controller.submit('create', root, '合成留存报告')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.selected_project
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[project]
        job, separate = 'fixture-report-save', 'fixture-empty-batch'
        jobs = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        try:
            for identifier, order in ((job, 1795040200), (separate, 1795040100)):
                QtLogHistoryTests.insert_job(jobs, identifier, order)
                with jobs.db:
                    jobs.db.execute('UPDATE jobs SET payload=? WHERE id=?',
                                    (json.dumps({'arguments': {'channel_ids': [7]}}), identifier))
        finally:
            jobs.close()
        run = workspace.projects.snapshot(context)
        workspace.status.begin(context, job, run, 'aging.start')
        workspace.status.update(job, 'succeeded')
        other_run = workspace.projects.snapshot(context)
        workspace.status.begin(context, separate, other_run, 'aging.start')
        workspace.status.update(separate, 'succeeded')
        folder = run / 'Auto_power_on_off_tool/test_results/device_7'
        folder.mkdir(parents=True)
        power = folder / 'device_7_command_results_20261120221001.log'
        power.write_text('通道 7 ping 通\nfixture-private-body\n', encoding='utf-8')
        original = power.read_bytes()
        self.controller.history_action.trigger()
        history = self.controller.log_history
        self.wait_for(lambda: project in history.windows and history.windows[project].result_files_action.isEnabled())
        dialog = history.windows[project]
        dialog.jobs.setCurrentIndex(dialog.jobs.findData(job))
        self.wait_for(lambda: dialog.result_files_action.isEnabled())
        self.assertEqual(dialog.jobs.currentData(), job)
        dialog.result_files_action.trigger()
        self.wait_for(lambda: dialog.result_files_dialog is not None)
        files = dialog.result_files_dialog
        self.assertFalse(files.save_report_action.isEnabled())
        files.summary_action.trigger()
        self.wait_for(lambda: files.summary.isVisible() and files.save_report_action.isEnabled())
        self.assertIn('缺失 1 份', files.summary.toPlainText())
        self.assertNotIn('fixture-private-body', files.summary.toPlainText())
        with patch('src.services.qt_power_logs.atomic_json', side_effect=OSError('fixture')):
            files.save_report_action.trigger()
            self.wait_for(lambda: not files.save_pending and '未保存' in files.feedback.text())
        self.assertTrue(files.save_report_action.isEnabled())
        with patch('src.services.qt_archived_logs._read_page', side_effect=AssertionError('source reread')):
            files.save_report_action.trigger()
            self.wait_for(lambda: '已保存历史报告' in files.feedback.text())
        self.assertFalse(files.save_report_action.isEnabled())
        files.close()
        self.wait_for(lambda: dialog.result_files_dialog is None)
        dialog.saved_reports_action.trigger()
        self.wait_for(lambda: dialog.saved_reports_dialog is not None)
        view = dialog.saved_reports_dialog
        self.assertEqual(view.reports.count(), 1)
        text = view.body.toPlainText()
        for value in (project, job, run.name, 'DUT07', power.name + '@0:1', '缺失 1 份', '不代表实时状态', '未重新读取资料'):
            self.assertIn(value, text)
        self.assertNotIn('fixture-private-body', text)
        view.close()
        dialog.jobs.setCurrentIndex(dialog.jobs.findData(separate))
        self.wait_for(lambda: dialog.saved_reports_action.isEnabled())
        dialog.saved_reports_action.trigger()
        self.wait_for(lambda: dialog.saved_reports_dialog is not None)
        self.assertEqual(dialog.saved_reports_dialog.reports.count(), 0)
        dialog.saved_reports_dialog.close()
        dialog.close()
        self.wait_for(lambda: project not in history.windows)
        self.controller.submit('close', project, 'discard')
        self.wait_for(lambda: not self.window.projects)
        self.controller.submit('open', root)
        self.wait_for(lambda: self.window.selected_project == project)
        self.controller.history_action.trigger()
        self.wait_for(lambda: project in history.windows and history.windows[project].saved_reports_action.isEnabled())
        dialog = history.windows[project]
        dialog.jobs.setCurrentIndex(dialog.jobs.findData(job))
        self.wait_for(lambda: dialog.saved_reports_action.isEnabled())
        self.assertEqual(dialog.jobs.currentData(), job)
        with patch('src.services.qt_archived_logs._read_page', side_effect=AssertionError('source reread')):
            dialog.saved_reports_action.trigger()
            self.wait_for(lambda: dialog.saved_reports_dialog is not None)
        self.assertEqual(dialog.saved_reports_dialog.body.toPlainText(), text)
        restored_view = dialog.saved_reports_dialog
        saved_page = SavedMaterialReports(restored_view.run_id,
            (restored_view.reports.item(0).data(Qt.ItemDataRole.UserRole),))
        dialog.saved_reports_dialog.close()

        self.controller.submit('create', self.root / 'other-persisted', '另一合成项目')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != project)
        other = self.window.selected_project
        self.window.select_project(project)
        self.wait_for(lambda: self.window.selected_project == project and dialog.saved_reports_action.isEnabled())
        self.assertEqual(dialog.jobs.currentData(), job)
        entered, release = threading.Event(), threading.Event()
        observed = []
        self.addCleanup(release.set)
        def delayed(ctx, record, identifier, stop):
            observed.append((ctx.identity.project_id, record.get('run_id'), identifier, stop))
            entered.set()
            release.wait(5)
            return saved_page
        with patch('src.services.qt_power_logs.read_material_reports', side_effect=delayed):
            dialog.saved_reports_action.trigger()
            self.assertTrue(history.report_requests)
            self.wait_for(entered.is_set)
            self.assertEqual(observed[0][:3], (project, run.name, job))
            self.window.select_project(other)
            release.set()
            self.wait_for(lambda: not self.controller.adapter._history_reads and not history.report_requests)
        self.assertTrue(observed[0][3].is_set())
        self.assertIsNone(dialog.saved_reports_dialog)
        self.assertEqual(power.read_bytes(), original)
        self.assertFalse(self.controller.adapter._executions)

    def test_qt_saved_material_summary_uses_selected_history_and_discards_late_reads(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from src.services.capability_jobs import CapabilityJobs
        from src.services.qt_power_logs import summarize_history_materials
        from test_qt_log_history import QtLogHistoryTests

        self.controller.submit('create', self.root / '汇总项目', '留存项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.selected_project
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[project]
        jobs = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        job = 'fixture-saved-summary'
        try:
            QtLogHistoryTests.insert_job(jobs, job, 1795040100)
            with jobs.db:
                jobs.db.execute('UPDATE jobs SET payload=? WHERE id=?',
                                (json.dumps({'arguments': {'channel_ids': [7, 8]}}), job))
        finally:
            jobs.close()
        run = workspace.projects.snapshot(context)
        workspace.status.begin(context, job, run, 'aging.start')
        workspace.status.update(job, 'succeeded')
        directory = run / 'Auto_power_on_off_tool/test_results/device_7'
        directory.mkdir(parents=True)
        power = directory / 'device_7_command_results_20261120221001.log'
        wifi = directory / 'device_7_wifi_20261120221001.log'
        power.write_text('通道 7 ping 通\nfixture-private-body\n', encoding='utf-8')
        wifi.write_text('2026-11-20 22:10:01.123456 [WARN] [WiFi] 通道7 第3轮 fixture-private-body\n', encoding='utf-8')
        other_file = directory.with_name('device_8') / 'device_8_wifi_20261120.log'
        other_file.parent.mkdir()
        other_file.write_text('other-channel-fixture\n', encoding='utf-8')
        before = {p: p.read_bytes() for p in (power, wifi, other_file, run / 'run.json', jobs.directory / 'capability_jobs.sqlite3')}
        self.controller.submit('create', self.root / '另一项目', '另一留存项目')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != project)
        other = self.window.selected_project
        self.window.select_project(project)
        self.controller.history_action.trigger()
        history = self.controller.log_history
        self.wait_for(lambda: project in history.windows and history.windows[project].result_files_action.isEnabled())
        dialog = history.windows[project]
        self.assertEqual(dialog.jobs.currentData(), job)
        dialog.result_files_action.trigger()
        self.wait_for(lambda: dialog.result_files_dialog is not None)
        files = dialog.result_files_dialog
        row = next(i for i in range(files.files.count()) if files.files.item(i).data(Qt.ItemDataRole.UserRole) == power)
        files.files.setCurrentRow(row)
        files.files.customContextMenuRequested.emit(files.files.visualItemRect(files.files.currentItem()).center())
        self.wait_for(files.file_menu.isVisible)
        files.file_menu.hide()
        files.summary_action.trigger()
        self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
        text = files.summary.toPlainText()
        for expected in (project, run.name, job, 'DUT07', power.name + '@0:1', wifi.name + '@0:1',
                         '第3轮，记录等级 WARN', '读取 2 份', '故障原因及当前设备状态未知'):
            self.assertIn(expected, text)
        for marker in ('fixture-private-body', 'other-channel-fixture', other_file.name):
            self.assertNotIn(marker, text)
        self.assertTrue(files.summary.isReadOnly())
        self.assertTrue(files.open_button.isEnabled())

        other_row = next(i for i in range(files.files.count()) if files.files.item(i).data(Qt.ItemDataRole.UserRole) == other_file)
        files.files.setCurrentRow(other_row)
        self.assertFalse(files.summary.isVisible())
        files.summary_action.trigger()
        self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
        self.assertIn('DUT08', files.summary.toPlainText())
        self.assertIn('读取 1 份，缺失 1 份', files.summary.toPlainText())
        self.assertNotIn(power.name, files.summary.toPlainText())
        files.files.setCurrentRow(row)

        from src.services.qt_archived_logs import _read_page

        def unreadable(path, *args):
            if path == power:
                raise PermissionError('fixture')
            return _read_page(path, *args)

        with patch('src.services.qt_archived_logs._read_page', side_effect=unreadable):
            files.summary_action.trigger()
            self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
            self.assertIn('读取 1 份，缺失 0 份，无法读取 1 份', files.summary.toPlainText())
            self.assertIn(wifi.name + '@0:1', files.summary.toPlainText())

        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []

        def delayed(ctx, record, target, stop):
            calls.append(stop)
            if len(calls) == 1:
                started.set()
                if not release.wait(5):
                    raise AssertionError('fixture release missing')
                stale = summarize_history_materials(ctx, record, target, threading.Event())
                return replace(stale, text='LATE OLD REPORT')
            return summarize_history_materials(ctx, record, target, stop)

        with patch('src.services.qt_power_logs.summarize_history_materials', side_effect=delayed):
            files.summary_action.trigger()
            self.wait_for(started.is_set)
            self.assertTrue(files.summary_cancel.isVisible())
            files.summary_cancel.click()
            self.assertTrue(calls[0].is_set())
            self.assertFalse(files.summary_pending)
            files.summary_action.trigger()
            release.set()
            self.wait_for(lambda: files.summary.isVisible() and not files.summary_pending)
            self.assertEqual(len(calls), 2)
            self.assertNotIn('LATE OLD REPORT', files.summary.toPlainText())

        started.clear()
        release.clear()
        calls.clear()
        with patch('src.services.qt_power_logs.summarize_history_materials', side_effect=delayed):
            files.summary_action.trigger()
            self.wait_for(started.is_set)
            self.window.select_project(other)
            self.window.select_project(project)
            self.assertTrue(calls[0].is_set())
            self.assertFalse(files.summary_pending)
            self.assertFalse(files.summary.isVisible())
            self.assertIn('作废', files.feedback.text())
            release.set()
            self.wait_for(lambda: not self.controller.adapter._history_reads)
            self.assertFalse(files.summary.isVisible())

        started.clear()
        release.clear()
        calls.clear()
        with patch('src.services.qt_power_logs.summarize_history_materials', side_effect=delayed):
            files.summary_action.trigger()
            self.wait_for(started.is_set)
            files.close()
            self.assertTrue(calls[0].is_set())
            self.assertIsNone(dialog.result_files_dialog)
            release.set()
            self.wait_for(lambda: not self.controller.adapter._history_reads)
            self.assertFalse(history.summary_requests)
        self.assertNotIn(project, self.controller.adapter._executions)
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_qt_history_result_files_open_selected_snapshot_after_workspace_restart(self):
        from types import SimpleNamespace
        from src.services.capability_jobs import CapabilityJobs
        from test_qt_log_history import QtLogHistoryTests

        root = self.root / '批次历史'
        self.controller.submit('create', root, '批次结果项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.selected_project
        workspace = self.controller.adapter._service
        context = workspace.projects.opened[project]
        jobs = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        older, newer = 'old-batch-7', 'new-batch-1'
        paths = {}
        try:
            for order, (job, number) in enumerate(((older, 7), (newer, 1)), 1):
                QtLogHistoryTests.insert_job(jobs, job, 1795040100 + order)
                with jobs.db:
                    jobs.db.execute('UPDATE jobs SET payload=? WHERE id=?',
                        (json.dumps({'arguments': {'channel_ids': [number]}}), job))
                run = workspace.projects.snapshot(context)
                workspace.status.begin(context, job, run, 'aging.start')
                workspace.status.update(job, 'succeeded')
                target = run / f'Auto_power_on_off_tool/test_results/device_{number}'
                target.mkdir(parents=True)
                files = (target / f'device_{number}_command_results_2026112022100{order}.log',
                         target / f'device_{number}_wifi_2026112022100{order}.log')
                for path in files:
                    path.write_text('合成批次结果 ' + job, encoding='utf-8')
                paths[job] = files
        finally:
            jobs.close()
        database = jobs.directory / 'capability_jobs.sqlite3'
        original = database.read_bytes()

        other_root = self.root / '另一个打开的项目'
        self.controller.submit('create', other_root, '另一个打开的项目')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != project)
        other = self.window.selected_project
        self.window.select_project(project)
        old_adapter = self.controller.adapter
        self.window.close()
        self.wait_for(lambda: old_adapter.closed.is_set() and not self.window.isVisible())
        self.window = MainWindow(demo=False)
        self.controller = WorkspaceController(self.window, Path(__file__).resolve().parents[1],
                                              directory=self.root / 'workspace')
        self.window.resize(1366, 768)
        self.window.show()
        self.wait_for(lambda: self.controller.ready)
        self.assertEqual(self.window.selected_project, project)
        self.assertEqual([p.project_id for p in self.window.projects], [project, other])
        self.assertNotIn(project, self.controller.adapter._executions)
        # The explicit launch-path handler invokes open_project after the ready receipt.
        self.controller.open_project(str(other_root / 'project.linecheck.json'))
        self.wait_for(lambda: self.window.selected_project == other)
        self.assertEqual([p.project_id for p in self.window.projects], [project, other])
        self.window.select_project(project)
        self.controller.history_action.trigger()
        history = self.controller.log_history
        self.wait_for(lambda: project in history.windows and history.windows[project].result_files_action.isEnabled())
        dialog = history.windows[project]
        self.assertEqual(dialog.jobs.currentData(), newer)
        dialog.jobs.setCurrentIndex(dialog.jobs.findData(older))
        self.wait_for(dialog.result_files_action.isEnabled)
        self.assertFalse(dialog.stop_action.isEnabled())
        dialog.jobs.customContextMenuRequested.emit(dialog.jobs.rect().center())
        self.wait_for(dialog.job_menu.isVisible)
        dialog.job_menu.hide()
        dialog.result_files_action.trigger()
        self.wait_for(lambda: dialog.result_files_dialog is not None)
        files = dialog.result_files_dialog
        listed = [files.files.item(i).data(Qt.ItemDataRole.UserRole) for i in range(files.files.count())]
        self.assertEqual(set(listed), set(paths[older]))
        self.assertTrue(all(files.files.item(i).text().startswith('DUT07 · ') for i in range(files.files.count())))
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(files.grab().save(str(Path(output) / 'history-batch-result-files.png')))

        with patch('src.services.qt_power_logs.os.startfile') as shell_open:
            files.files.setCurrentRow(listed.index(paths[older][1]))
            QTest.mouseClick(files.open_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: '已打开 DUT07' in files.feedback.text())
            shell_open.assert_called_once_with(str(paths[older][1]))
        self.assertEqual(database.read_bytes(), original)
        self.assertEqual(paths[older][0].read_text(encoding='utf-8'), '合成批次结果 ' + older)
        self.assertNotIn(project, self.controller.adapter._executions)
        files.close()
        self.wait_for(lambda: dialog.result_files_dialog is None)
        self.assertTrue(dialog.result_files_action.isEnabled())

    def test_qt_legacy_run_history_reopens_without_a_job_database(self):
        root = self.root / '原工作台项目'
        self.controller.submit('create', root, '旧 GUI 运行历史')
        self.wait_for(lambda: len(self.window.projects) == 1)
        identifier = self.window.selected_project
        context = self.controller.adapter._service.projects.opened[identifier]
        revision = context.identity.revision
        self.controller.close_project()
        self.wait_for(lambda: not self.window.projects)

        # Only the legacy GUI ledger exists in this project. The second row
        # represents an unknown result already reviewed by the local operator.
        original = {}
        for number, state in ((1, 'succeeded'), (2, 'unknown')):
            run_id = f'{number:032x}'
            owner = f'gui:{identifier}:{number + 2:032x}'
            manifest = root / 'runs' / run_id / 'run.json'
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps(dict(project_id=identifier, run_id=run_id, owner=owner, revision=revision,
                operation='_on_start', state=state, created_at=1700000000 + number, started_at=1700000100,
                updated_at=1700000300, finished_at=1700000300, reconciled=state == 'unknown')), encoding='utf-8')
            original[manifest] = manifest.read_bytes()
        database = context.history / 'ai/business/capability_jobs.sqlite3'
        self.assertFalse(database.exists())
        self.controller.submit('open', root)
        self.wait_for(lambda: len(self.window.projects) == 1 and self.window.selected_project == identifier)
        self.controller.history_action.trigger()
        history = self.controller.log_history
        self.wait_for(lambda: identifier in history.windows and not history.windows[identifier].busy)
        dialog = history.windows[identifier]
        self.assertEqual(dialog.jobs.count(), 0)
        from src.services.qt_log_history import read_legacy_runs
        entered = threading.Event()
        release = threading.Event()
        delivered = threading.Event()
        handle = history.handle_result

        def delayed_read(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise TimeoutError('history test did not release the read')
            return read_legacy_runs(*args, **kwargs)

        def observe_delivery(result):
            handled = handle(result)
            if result.operation == 'history_legacy_runs':
                delivered.set()
            return handled

        with patch('src.services.qt_log_history.read_legacy_runs', side_effect=delayed_read), \
             patch.object(history, 'handle_result', side_effect=observe_delivery), \
             patch.object(dialog, 'show_legacy', wraps=dialog.show_legacy) as show_legacy:
            try:
                dialog.source.setCurrentIndex(dialog.source.findData('legacy'))
                self.wait_for(entered.is_set)
                self.assertTrue(dialog.source.isEnabled())
                dialog.source.setCurrentIndex(dialog.source.findData('jobs'))
            finally:
                release.set()
            self.wait_for(lambda: delivered.is_set() and not dialog.busy)
            show_legacy.assert_not_called()
            self.assertTrue(dialog.jobs.isVisible())
            self.assertEqual(dialog.jobs.count(), 0)
            self.assertEqual(dialog.legacy_table.rowCount(), 0)
        dialog.source.setCurrentIndex(dialog.source.findData('legacy'))
        self.wait_for(lambda: dialog.legacy_table.isVisible() and dialog.legacy_table.rowCount() == 2 and not dialog.busy)
        self.assertEqual([dialog.legacy_table.item(row, 0).text() for row in range(2)],
                         [f'{2:032x}', f'{1:032x}'])
        self.assertIn('已核实', dialog.legacy_table.item(0, 2).text())
        self.assertIn('成功', dialog.legacy_table.item(1, 2).text())
        self.assertFalse(dialog.older_legacy.isEnabled())
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            self.assertTrue(dialog.grab().save(str(Path(output) / 'legacy-run-history.png')))
        dialog.source.setCurrentIndex(dialog.source.findData('jobs'))
        self.wait_for(lambda: dialog.jobs.isVisible() and not dialog.busy)
        self.assertEqual(dialog.jobs.count(), 0)
        self.assertFalse(database.exists())
        self.assertEqual({path: path.read_bytes() for path in original}, original)

    def test_qt_reopens_original_task_history_and_pages_with_project_isolation(self):
        from types import SimpleNamespace
        from src.services.capability_jobs import CapabilityJobs
        from src.services.qt_log_history import EVENTS_PER_PAGE
        from test_qt_log_history import QtLogHistoryTests

        root = self.root / '持久历史测试'
        self.controller.submit('create', root, '历史验证项目 A')
        self.wait_for(lambda: len(self.window.projects) == 1)
        identifier = self.window.selected_project
        context = self.controller.adapter._service.projects.opened[identifier]
        jobs = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        try:
            first_job = '789abcde' * 4
            last_job = '1234abcd' * 4
            QtLogHistoryTests.insert_job(jobs, first_job, 1795040100)
            QtLogHistoryTests.insert_job(jobs, last_job, 1795040380)
            with jobs.db:
                jobs.db.execute('UPDATE jobs SET state=? WHERE id=?', ('running', first_job))
            for index in range(EVENTS_PER_PAGE + 3):
                jobs.event(last_job, 'history', f'{{"channel":7,"message":"persisted-{index:03d}"}}')
            jobs.event(first_job, 'failed', 'older-job-file')
        finally:
            jobs.close()
        source = jobs.directory / 'capability_jobs.sqlite3'
        original = source.read_bytes()
        self.controller.close_project()
        self.wait_for(lambda: not self.window.projects)
        self.controller.submit('open', root)
        self.wait_for(lambda: self.window.selected_project == identifier and len(self.window.projects) == 1)
        self.assertNotIn(identifier, self.controller.adapter._executions)
        self.assertTrue(self.controller.history_action.isEnabled())
        self.controller.history_action.trigger()
        history = self.controller.log_history
        self.wait_for(lambda: identifier in history.windows and history.windows[identifier].older_logs.isEnabled())
        dialog = history.windows[identifier]
        self.assertEqual(dialog.jobs.currentData(), last_job)
        self.assertIn('persisted-062', dialog.logs.text.toPlainText())
        self.assertNotIn('persisted-000', dialog.logs.text.toPlainText())
        dialog.logs.search.setText('PERSISTED-000')
        self.assertEqual(dialog.logs.text.toPlainText(), '')
        self.assertFalse(dialog.older_logs.isEnabled())
        QTest.mouseClick(dialog.newest_logs, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy and 'persisted-000' in dialog.logs.text.toPlainText())
        self.assertEqual(len(dialog.logs.entries), 1)
        self.assertFalse(dialog.older_logs.isEnabled())
        dialog.logs.search.clear()
        QTest.keyClick(dialog.logs.search, Qt.Key.Key_Return)
        self.wait_for(lambda: not dialog.busy and dialog.older_logs.isEnabled())
        QTest.mouseClick(dialog.older_logs, Qt.MouseButton.LeftButton)
        self.wait_for(lambda: not dialog.busy and 'persisted-000' in dialog.logs.text.toPlainText())
        self.assertFalse(dialog.older_logs.isEnabled())
        self.assertNotIn('persisted-062', dialog.logs.text.toPlainText())
        dialog.logs.scope.setCurrentIndex(dialog.logs.scope.findData(7))
        self.assertIn('历史验证项目 A', dialog.windowTitle())
        self.assertEqual(len(dialog.logs.entries), 3)
        dialog.resize(680, 460)
        self.app.processEvents()
        self.assertTrue(dialog.rect().contains(dialog.close_button.mapTo(dialog, dialog.close_button.rect().bottomRight())))
        self.assertTrue(dialog.logs.rect().contains(dialog.logs.export_button.mapTo(dialog.logs, dialog.logs.export_button.rect().bottomRight())))
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            self.assertTrue(dialog.grab().save(str(Path(directory) / 'task-history-older-page.png')))

        self.controller.submit('create', self.root / 'history-project-b', '历史验证项目 B')
        self.wait_for(lambda: len(self.window.projects) == 2 and self.window.selected_project != identifier)
        other = self.window.selected_project
        self.controller.history_action.trigger()
        self.wait_for(lambda: other in history.windows and not history.windows[other].busy)
        self.assertEqual(history.windows[other].jobs.count(), 0)
        self.assertEqual(dialog.jobs.currentData(), last_job)
        self.assertFalse((self.root / 'history-project-b/history/ai/business/capability_jobs.sqlite3').exists())
        output = self.root / '历史筛选页.txt'
        with patch('PySide6.QtWidgets.QFileDialog.getSaveFileName', return_value=(str(output), '')):
            QTest.mouseClick(dialog.logs.export_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: output.is_file() and not self.controller._log_export_pending)
        exported = output.read_text(encoding='utf-8-sig')
        self.assertIn(f'[项目={identifier} 任务={last_job} 样机=DUT07]', exported)
        self.assertIn('persisted-000', exported)
        self.assertNotIn('persisted-062', exported)
        self.assertNotIn('older-job-file', exported)
        self.assertEqual(source.read_bytes(), original)
        old_index = dialog.jobs.findData(first_job)
        self.assertIn('结果未知', dialog.jobs.itemText(old_index))
        dialog.jobs.setCurrentIndex(old_index)
        dialog.logs.scope.setCurrentIndex(dialog.logs.scope.findData('project'))
        self.wait_for(lambda: not dialog.busy and 'older-job-file' in dialog.logs.text.toPlainText())
        self.assertFalse(self.controller.adapter._service.resources.owners)
        self.assertNotIn(identifier, self.controller.adapter._executions)

        # Block A's selected event page and re-open B through the workspace
        # command queue. Both projects contain the same latest Job identifier.
        from src.services.qt_log_history import read_log_history
        other_context = self.controller.adapter._service.projects.opened[other]
        other_jobs = CapabilityJobs(other_context.history / 'ai/business', SimpleNamespace())
        try:
            QtLogHistoryTests.insert_job(other_jobs, last_job, 1795040380)
            other_jobs.event(last_job, 'history', 'only-in-project-b')
        finally:
            other_jobs.close()
        self.window.select_project(identifier)
        entered, release = threading.Event(), threading.Event()

        def delayed_read(context, *args, **kwargs):
            if context.identity.project_id == identifier and not entered.is_set():
                entered.set()
                if not release.wait(15):
                    raise TimeoutError('原窗口的事件页读取未释放')
            return read_log_history(context, *args, **kwargs)

        with patch('src.services.qt_log_history.read_log_history', side_effect=delayed_read):
            with patch.object(dialog, 'show_logs') as display_closed:
                try:
                    dialog.newest_logs.click()
                    self.wait_for(entered.is_set)
                    self.controller.open_project(str(other_context.root))
                    self.wait_for(lambda: self.window.selected_project == other)
                    other_dialog = history.windows[other]
                    other_dialog.newest_jobs.click()
                    self.assertTrue(other_dialog.busy)
                    dialog.close_button.click()
                    self.assertNotIn(identifier, history.windows)
                    self.window.select_project(identifier)
                    self.controller.history_action.trigger()
                    reopened = history.windows[identifier]
                    self.assertIsNot(reopened, dialog)
                finally:
                    release.set()
                self.wait_for(lambda: not history.requests and not reopened.busy and not other_dialog.busy)
                display_closed.assert_not_called()
        for view, project_id in ((reopened, identifier), (other_dialog, other)):
            self.assertEqual(view.jobs.currentData(), last_job)
            self.assertEqual({(row.project_id, row.run_id) for row in view.logs.entries}, {(project_id, last_job)})
        self.assertIn('persisted-062', reopened.logs.text.toPlainText())
        self.assertNotIn('only-in-project-b', reopened.logs.text.toPlainText())
        self.assertIn('only-in-project-b', other_dialog.logs.text.toPlainText())
        self.assertNotIn('persisted-', other_dialog.logs.text.toPlainText())

    def test_qt_log_scopes_and_export_keep_the_exact_job_channel_and_frozen_selection(self):
        from PySide6.QtWidgets import QMessageBox

        engine, identifier = self._configured_execution()
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes):
            self.controller.start_test()
            self.wait_for(engine.started.is_set)
        panel = self.window.logs
        self.wait_for(lambda: panel.scope.findData('run') >= 0 and
                      any(row.channel == 7 and row.run_id for row in panel.entries) and
                      self.window.detail.project.progress == 68)
        job = panel.run_id
        self.assertTrue(any(row.channel == 1 and row.run_id == job for row in panel.entries))
        panel.append_batch((
            LogView('10:02:03', 'WARN', identifier, '模拟旧批次', '历史旧批次的通道', 'earlier-job-id', 1),
            LogView('10:02:03', 'INFO', 'other-project', '其它项目', '同通道编号的其它项目', job, 1),
        ))
        panel.scope.setCurrentIndex(panel.scope.findData('run'))
        self.assertIn('"channel": 7', panel.text.toPlainText())
        self.assertNotIn('历史旧批次', panel.text.toPlainText())
        panel.scope.setCurrentIndex(panel.scope.findData(1))
        self.assertEqual(panel.scope.currentText(), 'DUT01')
        panel.level.setCurrentText('INFO')
        panel.search.setText('fixture stage')
        visible = panel.text.toPlainText()
        self.assertIn('"channel": 1', visible)
        self.assertNotIn('"channel": 7', visible)
        self.assertNotIn('其它项目', visible)
        self.assertFalse(panel.expanded)
        self.assertTrue(panel.scope.isHidden() and panel.export_button.isHidden())
        self.assertIn('fixture stage', panel.preview.text())
        panel.fold_button.click()
        self.assertTrue(panel.expanded)
        self.assertEqual(panel.scope.currentData(), 1)
        self.assertEqual(panel.search.text(), 'fixture stage')
        for width in (800, 1000):
            self.window.resize(width, 650)
            self.app.processEvents()
            for control in (panel.scope, panel.export_button):
                self.assertTrue(control.isVisible())
                self.assertTrue(panel.rect().contains(control.mapTo(panel, control.rect().bottomRight())))
        directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if directory:
            self.assertTrue(self.window.grab().save(str(Path(directory) / 'project-log-channel-scope.png')))
        output = self.root / '已选日志.txt'

        def choose_path(*args, **kwargs):
            self.window.show_dashboard()
            panel.search.clear()
            return str(output), '文本日志 (*.txt)'

        with patch('PySide6.QtWidgets.QFileDialog.getSaveFileName', side_effect=choose_path):
            QTest.mouseClick(panel.export_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: output.is_file() and not self.controller._log_export_pending)
        exported = output.read_text(encoding='utf-8-sig')
        self.assertIn(f'[项目={identifier} 任务={job} 样机=DUT01]', exported)
        self.assertIn('fixture stage', exported)
        self.assertNotIn('earlier-job-id', exported)
        self.assertNotIn('other-project', exported)
        self.assertNotIn('样机=DUT07', exported)
        panel.clear_display()
        self.assertFalse(panel.export_button.isEnabled())
        self.assertEqual(output.read_text(encoding='utf-8-sig'), exported)
        engine.finish.set()
        self.wait_for(lambda: not self.controller.adapter._service.resources.owners)

    def test_qt_toolbar_refresh_updates_another_projects_editor_without_delaying_stop(self):
        from PySide6.QtWidgets import QLabel, QMessageBox, QToolBar
        from src.models.network_adapter import AdapterIdentity

        engine, running = self._configured_execution()
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes):
            self.controller.start_test()
            self.wait_for(engine.started.is_set)
        self.wait_for(lambda: self.window.detail.stop_button.isEnabled())
        _, editor = self._open_channel_editor()
        self.wait_for(lambda: not editor.resources_refreshing)
        editor.add_button.click()
        editor.rows[0].power_port.setCurrentText('COM101')
        editor.rows[0].port.setCurrentText('COM777')
        detail = self.window.detail
        old_tiles = tuple(detail.channels.tiles)
        old_summary = [detail.config_layout.itemAt(index).widget() for index in range(detail.config_layout.count())]
        self.window.select_project(running)
        self.assertTrue(any(old_summary))
        self.assertEqual([channel.number for channel in detail.channels.channels], [1, 7])
        self.assertTrue(all(not widget.isVisible() for widget in (*old_tiles, *filter(None, old_summary))))
        action = self.window.resource_refresh_action
        header = self.window.findChild(QToolBar, 'GlobalHeader')
        refresh_button = header.widgetForAction(action)
        self.assertEqual(action.text(), '刷新串口/网卡')
        self.assertTrue(action.isEnabled())
        self.assertTrue(refresh_button.isVisible())
        entered, release = threading.Event(), threading.Event()

        def read_serial():
            entered.set()
            self.assertTrue(release.wait(5))
            raise OSError('fixture unavailable serial inventory')

        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        resources = self.controller.adapter._service.resources
        aliases = dict(resources.aliases)
        with patch('src.core.serial_inventory.list_serial_port_names', side_effect=read_serial) as scan, \
             patch('src.core.network_adapter.read_adapter_identities', return_value=(
                 AdapterIdentity('VLAN103', 'inventory-only-guid'),)):
            QTest.mouseClick(refresh_button, Qt.MouseButton.LeftButton)
            try:
                self.wait_for(entered.is_set)
                self.assertFalse(action.isEnabled())
                self.assertFalse(editor.resources_button.isEnabled())
                self.assertTrue(editor.rows[0].port.isEnabled())
                self.wait_for(lambda: all(tile.width() >= tile.sizeHint().width()
                    and tile.height() >= tile.sizeHint().height() for tile in detail.channels.tiles)
                    and all(text.height() >= text.fontMetrics().height()
                        for text in detail.configuration.findChildren(QLabel) if text.isVisible() and text.text()))
                if output:
                    self.assertTrue(self.window.grab().save(str(Path(output) / 'host-inventory-pending.png')))
                with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
                    QTest.mouseClick(self.window.detail.stop_button, Qt.MouseButton.LeftButton)
                    self.wait_for(engine.stop_observed.is_set)
                self.wait_for(lambda: next(p for p in self.window.projects if p.project_id == running).state == 'stopping')
                self.assertIn('正在读取本机', self.window.statusBar().currentMessage())
                self.assertFalse(release.is_set())
                self.assertTrue(resources.owners)
            finally:
                release.set()
            self.wait_for(lambda: action.isEnabled() and not editor.resources_refreshing)
            scan.assert_called_once()
        self.assertEqual(resources.aliases, aliases)
        self.assertEqual(editor.rows[0].vlan.findText('VLAN103'), 0)
        self.assertEqual(editor.rows[0].port.currentText(), 'COM777')
        self.assertTrue(editor.dirty)
        self.assertIn('串口枚举失败', editor.feedback.text())
        self.assertIn('串口枚举失败', self.window.statusBar().currentMessage())
        self.assertIn('网卡 1 个', self.window.statusBar().currentMessage())
        if output:
            self.assertTrue(editor.grab().save(str(Path(output) / 'host-inventory-editor-updated.png')))
        engine.release_stop.set()
        self.wait_for(lambda: not resources.owners)

    def test_qt_channel_resources_filter_and_refresh_without_editing_the_draft(self):
        from src.models.network_adapter import AdapterIdentity

        def choices(combo):
            return [combo.itemText(i) for i in range(combo.count())]

        adapters = tuple(AdapterIdentity(alias, f'fixture-{i}') for i, alias in enumerate(
            ('VLAN122', 'VLAN116', 'Wi-Fi', 'VLAN109', 'vlan116', 'VLAN101')))
        with patch('src.core.network_adapter.read_adapter_identities', return_value=adapters), \
             patch('src.core.serial_inventory.list_serial_port_names', return_value=['COM2', 'COM102', 'COM1200']):
            identifier, dialog = self._open_channel_editor()
            self.wait_for(lambda: not dialog.resources_refreshing)
            self.assertFalse(dialog.show_all_resources.isChecked())
            self.assertFalse(dialog.dirty)
            dialog.add_button.click()
            dialog.add_button.click()
            dialog.select_all(False)
            row = dialog.rows[0]
            self.assertEqual(choices(row.power_port), ['', *(f'COM{i}' for i in range(101, 107))])
            dialog.device_ip.setText('192.168.1.1')
            row.power_port.setCurrentIndex(row.power_port.findText('COM102'))
            row.power_channel.setCurrentIndex(row.power_channel.findData('1'))
            from src.models.qt_device_inventory import ResourceLeaseEntry
            dialog.set_power_claims((ResourceLeaseEntry('power-channel:com102:1', 'other-project',
                                                        '占用项目', 'fixture', 'registered'),))
            self.assertFalse(row.enabled.isEnabled())
            self.assertEqual(row.dut_label.property('dutState'), 'blocked')
            self.assertIn('占用项目', row.enabled.toolTip())
            self.assertEqual(row.dut_label.toolTip(), row.enabled.toolTip())
            QTest.mouseClick(row.dut_label, Qt.MouseButton.LeftButton)
            self.assertFalse(row.enabled.isChecked())
            dialog.select_all(True)
            self.assertFalse(row.enabled.isChecked())
            self.assertTrue(dialog.rows[1].enabled.isChecked())
            dialog.select_all(False)
            dialog.set_power_claims(())
            self.assertTrue(row.enabled.isEnabled())
            row.vlan.setCurrentText('VLAN122')
            row.port.setCurrentText('COM1200')
            row.enabled.setChecked(True)
            self.assertEqual(choices(row.vlan), ['VLAN109', 'VLAN116'])
            self.assertEqual(choices(row.port), [f'COM{i}' for i in range(9, 17)])

            directory = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            dialog.resize(620, 500)
            self.wait_for(lambda: all(group.height() >= group.sizeHint().height() and
                row.rect().contains(group.geometry().bottomRight()) for group in row.groups))
            self.assertEqual(dialog.scroll.horizontalScrollBar().maximum(), 0)
            checkbox = dialog.show_all_resources
            self.assertTrue(dialog.rect().contains(checkbox.mapTo(dialog, checkbox.rect().bottomRight())))
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'channel-resources-grouped.png')))

            QTest.mouseClick(dialog.show_all_resources, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: not dialog.resources_refreshing)
            self.assertTrue(dialog.show_all_resources.isChecked())
            self.assertEqual(choices(row.power_port), ['', 'COM2', 'COM102', 'COM1200'])
            self.assertEqual(choices(row.vlan), ['VLAN101', 'VLAN109', 'VLAN116', 'VLAN122', 'Wi-Fi'])
            self.assertEqual(choices(row.port), ['COM2', 'COM102', 'COM1200'])
            self.assertTrue(all(choices(r.port) == choices(row.port) for r in dialog.rows))
            if directory:
                self.assertTrue(dialog.grab().save(str(Path(directory) / 'channel-resources-all.png')))

        context = self.controller.adapter._service.projects.opened[identifier]
        path = context.config_dir / 'network_card_ip.ini'
        before, revision = path.read_bytes(), context.identity.revision
        entered, release = threading.Event(), threading.Event()

        def enumerate_ports():
            entered.set()
            self.assertTrue(release.wait(5))
            raise OSError('fixture serial failure')

        with patch('src.core.serial_inventory.list_serial_port_names', side_effect=enumerate_ports), \
             patch('src.core.network_adapter.read_adapter_identities', return_value=()):
            QTest.mouseClick(dialog.resources_button, Qt.MouseButton.LeftButton)
            try:
                self.wait_for(entered.is_set)
                self.assertTrue(dialog.resources_refreshing)
                self.assertFalse(dialog.busy)
                row.port.setCurrentText('COM1600')
                self.assertTrue(row.port.isEnabled())
            finally:
                release.set()
            self.wait_for(lambda: not dialog.resources_refreshing)
        self.assertEqual(choices(row.port), ['COM2', 'COM102', 'COM1200'])
        self.assertEqual(choices(row.vlan), [])
        self.assertIn('串口枚举失败', dialog.feedback.text())
        self.assertTrue(dialog.dirty)
        self.assertTrue(row.enabled.isChecked())
        self.assertEqual(row.vlan.currentText(), 'VLAN122')
        self.assertEqual(row.port.currentText(), 'COM1600')
        QTest.mouseClick(dialog.show_all_resources, Qt.MouseButton.LeftButton)
        row.power_port.setCurrentText('COM2')
        self.assertEqual(choices(row.port), [f'COM{i}' for i in range(9, 17)])
        row.power_port.setCurrentText('COM1200')
        self.assertEqual(len(choices(row.port)), 48)
        self.assertEqual(row.power_port.currentText(), 'COM1200')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(context.identity.revision, revision)

    def _confirm_channel_save(self, dialog):
        from PySide6.QtWidgets import QPushButton
        dialog.request_save()
        self.wait_for(lambda: dialog.save_review is not None)
        save = next(b for b in dialog.save_review.findChildren(QPushButton) if b.text() == '确认保存')
        self.assertFalse(save.isDefault())
        QTest.mouseClick(save, Qt.LeftButton)

    def test_qt_channel_editor_stays_bound_across_project_switch_and_close(self):
        from line_check_assistant.config_store import ChannelConfigStore
        identifier, dialog = self._open_channel_editor()
        dialog.add_button.click()
        dialog.device_ip.setText('192.168.3.1')
        dialog.rows[0].enabled.setChecked(True)
        dialog.rows[0].vlan.setCurrentText('VLAN118')
        dialog.rows[0].port.setCurrentText('COM18')
        self.controller.submit('create', self.root / 'second-channel-config', '另一个通道项目')
        self.wait_for(lambda: len(self.window.projects) == 2)
        other = self.window.selected_project
        contexts = self.controller.adapter._service.projects.opened
        other_path = contexts[other].config_dir / 'network_card_ip.ini'
        original_other = other_path.read_bytes()
        self._confirm_channel_save(dialog)
        self.wait_for(lambda: not dialog.busy and not dialog.dirty)
        self.assertEqual(other_path.read_bytes(), original_other)
        first = ChannelConfigStore(contexts[identifier].config_dir / 'network_card_ip.ini').load()
        self.assertEqual(first[0].network_card_ip, '192.168.3.118')
        self.assertEqual(self.window.selected_project, other)
        self.assertTrue(dialog.close())
        self.wait_for(lambda: not self.controller.adapter._executions[identifier].editor_open)
        matrix = self.window.detail.channels
        other_labels = [tile.text() for tile in matrix.tiles]
        self.window.select_project(identifier)
        self.assertEqual([c.number for c in matrix.channels if c.selected], [1])
        self.assertIn('已选', matrix.tiles[0].text())
        self.window.select_project(other)
        self.assertEqual([tile.text() for tile in matrix.tiles], other_labels)

    def test_qt_dut_status_height_restores_adjusts_and_saves_each_tab(self):
        from src.ui.qt.column_widths import ColumnWidthPreferences
        from src.models.qt_window_placement import dut_status_rows

        preferences = self.root / 'dut-ratios.ini'
        store = ColumnWidthPreferences(self.app, preferences)
        layout = patch.object(self.app, 'dutpilot_layout', store, create=True)
        layout.start()
        self.addCleanup(layout.stop)
        self.controller.submit('create', self.root / 'dut-status-height', 'DUT 状态高度验证')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.selected_project
        state = self.root / 'dut-status-height/ui/dut.json'
        state.parent.mkdir(exist_ok=True)
        heights = {'telnet': 3, 'wan': 4, 'wifi_2g': 5, 'wifi_5g': 6, 'voice': 7, 'tr069': 16}
        state.write_text(json.dumps({'current_status_heights': dict(heights, unknown='keep'), 'other': True}), encoding='utf-8')

        # Read the real JSON on the workspace worker after each atomic replace.
        # Polling the destination concurrently can deny the replace on Windows.
        from src.services.qt_window_state import save_window_placement
        saved_state = json.loads(state.read_text(encoding='utf-8'))

        def observe_save(context, window, **preferences):
            nonlocal saved_state
            save_window_placement(context, window, **preferences)
            if window == 'dut' and context.identity.project_id == project:
                saved_state = json.loads(state.read_text(encoding='utf-8'))

        observer = patch('src.services.qt_workspace_adapter.save_window_placement', new=observe_save)
        observer.start()
        self.addCleanup(observer.stop)

        def settle(dialog):
            self.wait_for(lambda: not dialog._status_layout_timer.isActive()
                          and dialog.status_splitter.sizes()[1] ==
                          dialog._status_pixels(dialog.status_heights[dialog.feature]))
            self._dut_status_geometry(dialog)

        def drag_rows(dialog, delta):
            expected = dialog.status_heights[dialog.feature] + delta
            handle = dialog.status_splitter.handle(1)
            start = handle.rect().center()
            target = start + QPoint(0, -delta * dialog.status.fontMetrics().lineSpacing())
            QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(handle, target, delay=20)
            dragged = dialog.status_splitter.sizes()
            QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=target)
            self.wait_for(lambda: saved_state['current_status_heights'].get(dialog.feature) == expected)
            settle(dialog)
            ratio, = store.ratios(dialog._status_ratio_key(), 1)
            self.assertAlmostEqual(ratio, dragged[1] / sum(dragged))
            return ratio

        self.controller.open_dut()
        self.wait_for(lambda: project in self.controller.dut_windows)
        dialog = self.controller.dut_windows[project]
        settle(dialog)
        self.assertEqual(dialog.feature, 'telnet')
        self.assertEqual(dialog.status_heights, heights)
        self.assertEqual(dialog.status_splitter.sizes()[1], dialog._status_pixels(3))
        requested_ratio = drag_rows(dialog, 2)
        self.assertNotIn('window_size', saved_state)
        # Open a project saved before 6G was available. Only its new page takes the default.
        heights['wifi_6g'] = 4
        for feature in ('wan', 'wifi_2g', 'wifi_5g', 'wifi_6g', 'voice'):
            dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index(feature))
            settle(dialog)
            self.assertEqual(dialog.feature, feature)
            self.assertLessEqual(dialog.status_heights[feature], heights[feature])
            if feature == 'wan':
                wan_ratio = drag_rows(dialog, -1)
                self.assertLess(wan_ratio, requested_ratio)
            if feature == 'wifi_6g':
                self.assertEqual(dialog.status_heights[feature], 4)
                wifi_6g_ratio = drag_rows(dialog, 1)
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('telnet'))
        settle(dialog)
        self.assertEqual(dialog.status_heights['telnet'], 5)
        dialog.resize(560, 460)
        dialog.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('tr069'))
        settle(dialog)
        self.assertLess(dialog.status_heights['tr069'], 16)
        self.wait_for(lambda: saved_state['current_status_heights']['tr069'] == dialog.status_heights['tr069'])
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
        if output:
            QTest.qWait(50)
            self.assertTrue(dialog.grab().save(str(Path(output) / 'dut-status-height-small.png')))
        saved_rows = dict(dialog.status_heights)
        dialog.close()
        self.wait_for(lambda: project not in self.controller.dut_windows)
        self.controller.open_dut()
        self.wait_for(lambda: project in self.controller.dut_windows)
        restored = self.controller.dut_windows[project]
        settle(restored)
        self.assertEqual({k: v for k, v in restored.status_heights.items() if k != 'telnet'},
                         {k: v for k, v in saved_rows.items() if k != 'telnet'})
        for width, height in ((560, 460), (1000, 740)):
            restored.resize(width, height)
            QTest.qWait(30)
            settle(restored)
            pixels = sum(restored.status_splitter.sizes()) * requested_ratio
            expected_rows = dut_status_rows(round((pixels - restored._status_padding()) /
                                                  restored.status.fontMetrics().lineSpacing()))
            self.assertEqual(restored.status_heights['telnet'], expected_rows)
        store.flush()
        disk = ColumnWidthPreferences(self.app, preferences)
        self.assertEqual(disk.ratios(restored._status_ratio_key(), 1), (requested_ratio,))
        restored.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wifi_6g'))
        settle(restored)
        self.assertEqual(disk.ratios(restored._status_ratio_key(), 1), (wifi_6g_ratio,))
        self.assertEqual(restored.status_heights['wifi_6g'], 5)
        restored.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index('wan'))
        settle(restored)
        self.assertEqual(disk.ratios(restored._status_ratio_key(), 1), (wan_ratio,))
        self.assertEqual(restored.status_heights['wan'], 3)
        self.assertEqual(saved_state['window_size'], {'width': 560, 'height': 460})
        self.assertEqual(saved_state['current_status_heights']['unknown'], 'keep')
        self.assertTrue(saved_state['other'])

        # A tall manual preference must survive a window too short to display it.
        restored.resize(1000, 610)
        settle(restored)
        tall_ratio = drag_rows(restored, 15 - restored.status_heights['wan'])
        restored.resize(530, 430)
        settle(restored)
        self.assertEqual((restored.width(), restored.height()), (530, 430))
        self.assertLess(restored.status.height(), sum(restored.status_splitter.sizes()) * tall_ratio)
        self.assertEqual(store.ratios(restored._status_ratio_key(), 1), (tall_ratio,))
        restored.resize(1000, 610)
        settle(restored)
        self.assertEqual(restored.status_heights['wan'], 15)

    def test_qt_module_windows_restore_legacy_sizes_and_save_through_project_lifecycle(self):
        from PySide6.QtWidgets import QMessageBox
        from src.ui.window_size_state import save_module_window_size

        engine, project = self._configured_execution()
        directory = self.root / 'power-test'
        state = directory / 'ui/module_windows.json'
        self.controller.close_project()
        self.wait_for(lambda: not self.window.projects)
        sizes = {'test_item_config': (875, 610), 'power_test_channel_history': (782, 422),
                 'pipeline': (862, 515), 'sample_upgrade': (910, 630),
                 'sample_parameter_writer': (922, 635), 'onu_registration': (945, 600)}
        for module, (width, height) in sizes.items():
            self.assertTrue(save_module_window_size(state, module, width, height, default_width=width,
                default_height=height, min_width=1, min_height=1))
        self.controller.submit('open', directory)
        self.wait_for(lambda: self.window.selected_project == project)
        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')

        def check_and_resize(dialog, module, capture=False):
            self.assertEqual((dialog.width(), dialog.height()), sizes[module], module)
            if output and capture:
                self.assertTrue(dialog.grab().save(str(Path(output) / f'module-size-{module}.png')))
            width, height = sizes[module]
            dialog.resize(width + 23, height + 12)
            return dict(width=dialog.width(), height=dialog.height())

        self.controller.open_configuration()
        self.wait_for(lambda: project in self.controller.configuration_editors)
        configuration = self.controller.configuration_editors[project]
        expected = {'test_item_config': check_and_resize(configuration, 'test_item_config', capture=True)}
        configuration.close()
        self.wait_for(lambda: project not in self.controller.configuration_editors and self.window.projects[0].can_start)
        self.controller.open_configuration()
        self.wait_for(lambda: project in self.controller.configuration_editors)
        configuration = self.controller.configuration_editors[project]
        self.assertEqual((configuration.width(), configuration.height()), tuple(expected['test_item_config'].values()))
        configuration.close()
        self.wait_for(lambda: project not in self.controller.configuration_editors and self.window.projects[0].can_start)

        with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes):
            self.controller.start_test()
            self.wait_for(lambda: engine.started.is_set() and self.window.projects[0].power_history_job)
        batch = self.window.projects[0].power_history_job
        history = self.controller.channel_history
        history.open(project, batch, 7)
        self.wait_for(lambda: history.dialog is not None and '暂无' in history.dialog.feedback.text())
        expected['power_test_channel_history'] = check_and_resize(history.dialog, 'power_test_channel_history', capture=True)
        history.dialog.close()
        engine.finish.set()
        self.wait_for(lambda: not self.window.projects[0].active_task_count and self.window.projects[0].can_start)

        tools = (
            ('pipeline', self.controller.open_pipeline, self.controller.pipeline_windows),
            ('sample_upgrade', self.controller.open_upgrade, self.controller.upgrade_windows),
            ('sample_parameter_writer', self.controller.parameter_writer.open, self.controller.parameter_writer.windows),
            ('onu_registration', self.controller.onu_query.open, self.controller.onu_query.windows),
        )
        for module, open_window, windows in tools:
            open_window()
            self.wait_for(lambda: project in windows)
            expected[module] = check_and_resize(windows[project], module, capture=module == 'pipeline')
        self.controller.close_project()
        self.wait_for(lambda: not self.window.projects and all(project not in windows for _, _, windows in tools))
        self.assertEqual(json.loads(state.read_text(encoding='utf-8'))['window_sizes'], expected)

        self.controller.submit('create', self.root / 'module-size-b', '另一项目')
        self.wait_for(lambda: len(self.window.projects) == 1 and self.window.selected_project != project)
        other = self.window.selected_project
        self.controller.open_pipeline()
        self.wait_for(lambda: other in self.controller.pipeline_windows)
        pipeline = self.controller.pipeline_windows[other]
        self.assertEqual((pipeline.width(), pipeline.height()), (570, 355))
        pipeline.resize(710, 430)
        self.window.close()
        self.wait_for(lambda: self.controller.adapter.closed.is_set() and not self.window.isVisible())
        saved = self.root / 'module-size-b/ui/module_windows.json'
        self.assertEqual(json.loads(saved.read_text(encoding='utf-8'))['window_sizes'],
            {'pipeline': {'width': 710, 'height': 430}})
        self.assertEqual(json.loads(state.read_text(encoding='utf-8'))['window_sizes'], expected)

    def test_qt_tool_windows_restore_project_geometry_and_save_on_parent_close(self):
        from PySide6.QtWidgets import QMessageBox
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore

        self.controller.submit('create', self.root / 'geometry-a', '布局验证项目 A')
        self.wait_for(lambda: len(self.window.projects) == 1)
        first = self.window.selected_project
        context = self.controller.adapter._service.projects.opened[first]
        ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_7', vlan_name='VLAN117', adapter_alias='VLAN117', serial_port='COM17',
                          network_card_ip='192.0.2.117', device_manage_ip='192.0.2.1')])
        revision = context.identity.revision
        self.assertIsNotNone(self.controller.submit('save', first))
        self.wait_for(lambda: context.identity.revision != revision)
        self.controller.submit('create', self.root / 'geometry-b', '布局验证项目 B')
        self.wait_for(lambda: len(self.window.projects) == 2)
        other = self.window.selected_project
        state_a = self.root / 'geometry-a/ui'
        state_b = self.root / 'geometry-b/ui'
        state_a.mkdir(exist_ok=True)
        state_b.mkdir(exist_ok=True)
        old_serial = {'geometry': '1050x680+80+90', 'log_dir': str(self.root)}
        heights = {'telnet': 9, 'wan': 12}
        (state_a / 'serial.json').write_text(json.dumps(old_serial), encoding='utf-8')
        (state_a / 'dut.json').write_text(json.dumps({'window_size': {'width': 940, 'height': 590},
                                                     'current_status_heights': heights}), encoding='utf-8')
        (state_b / 'serial.json').write_text(json.dumps({'qt_geometry': {'width': 790, 'height': 490,
                                                                        'x': 800000, 'y': 800000}}), encoding='utf-8')
        self.window.select_project(first)
        with patch('serial.Serial', side_effect=AssertionError('layout must not open a port')), \
                patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            self.controller.open_serial()
            self.controller.open_dut()
            self.wait_for(lambda: first in self.controller.serial_windows and first in self.controller.dut_windows)
            serial = self.controller.serial_windows[first]
            dut = self.controller.dut_windows[first]
            bounds = serial.screen().availableGeometry()
            full_screen = serial.screen().geometry()
            if bounds.width() > 1080:
                self.assertEqual(serial.width(), 1050)
            if bounds.width() > 970:
                self.assertEqual(dut.width(), 940)
            if full_screen.left() + 80 + serial.frameGeometry().width() <= bounds.right() + 1:
                self.assertEqual(serial.x(), full_screen.left() + 80)
            if full_screen.top() + 90 + serial.frameGeometry().height() <= bounds.bottom() + 1:
                self.assertEqual(serial.y(), full_screen.top() + 90)
            self.assertLessEqual(serial.width(), bounds.width())
            self.assertLessEqual(serial.height(), bounds.height())
            self.assertEqual(serial.path.text(), str(self.root))
            self.assertEqual(serial.tabs.tabText(0), 'vlan117 / COM17')

            serial.resize(762, 502)
            serial.move(bounds.left() + 66, bounds.top() + 78)
            before = (serial.width(), serial.height(), serial.x(), serial.y())
            serial.close()
            self.wait_for(lambda: first not in self.controller.serial_windows)
            self.controller.open_serial()
            self.wait_for(lambda: first in self.controller.serial_windows)
            serial = self.controller.serial_windows[first]
            self.assertEqual((serial.width(), serial.height(), serial.x(), serial.y()), before)
            self.assertEqual({key: json.loads((state_a / 'serial.json').read_text(encoding='utf-8'))[key]
                              for key in old_serial}, old_serial)

            dut.resize(824, 503)
            self.wait_for(lambda: not dut._status_layout_timer.isActive()
                          and dut.status_splitter.sizes()[1] ==
                          dut._status_pixels(dut.status_heights['telnet']))
            effective_height = dut.status_heights['telnet']
            self.assertGreaterEqual(effective_height, 2)
            self.assertLessEqual(effective_height, heights['telnet'])
            output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
            if output:
                QTest.qWait(60)
                self.assertTrue(serial.grab().save(str(Path(output) / 'serial-project-placement.png')))
                self.assertTrue(dut.grab().save(str(Path(output) / 'dut-project-placement.png')))
            self.controller.close_project()
            self.wait_for(lambda: first not in self.controller.serial_windows and first not in self.controller.dut_windows)
            saved_dut = json.loads((state_a / 'dut.json').read_text(encoding='utf-8'))
            self.assertEqual(saved_dut, {
                'window_size': {'width': 824, 'height': 503},
                'current_status_heights': dict(heights, telnet=effective_height),
            })
            self.window.select_project(other)
            self.controller.open_serial()
            self.wait_for(lambda: other in self.controller.serial_windows)
            serial = self.controller.serial_windows[other]
            self.assertTrue(serial.screen().availableGeometry().contains(serial.frameGeometry()))
            self.assertEqual((serial.width(), serial.height()), (790, 490))
            serial.resize(815, 505)
            exit_size = (serial.width(), serial.height(), serial.x(), serial.y())
            self.window.close()
            self.wait_for(lambda: self.controller.adapter.closed.is_set() and not self.window.isVisible())
        position = json.loads((state_b / 'serial.json').read_text(encoding='utf-8'))['qt_geometry']
        self.assertEqual(tuple(position[key] for key in ('width', 'height', 'x', 'y')), exit_size)

    def test_qt_channel_candidate_rename_confirms_and_keeps_unsaved_fields(self):
        from dataclasses import replace
        from PySide6.QtWidgets import QMessageBox
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.network_adapter import AdapterIdentity
        from src.services.qt_host_inventory import HostInventoryReading

        old, new, guid = '模拟测试接口', 'VLAN137', 'qt-native-rename-fixture-guid'
        extra, extra_new = '另一模拟接口', 'VLAN138'
        self.controller.submit('create', self.root / 'native-rename', '网卡改名验证项目')
        self.wait_for(lambda: len(self.window.projects) == 1)
        project = self.window.projects[0]
        self.controller.submit('create', self.root / 'native-rename-other', '共享网卡项目')
        self.wait_for(lambda: len(self.window.projects) == 2)
        other = self.window.selected_project
        workspace = self.controller.adapter._service
        path = workspace.projects.opened[project.project_id].config_dir / 'network_card_ip.ini'
        store = ChannelConfigStore(path)
        store.save([ChannelConfig('channel_1', vlan_name='VLAN131', device_manage_ip='192.168.7.1')])
        other_store = ChannelConfigStore(workspace.projects.opened[other].config_dir / 'network_card_ip.ini')
        other_store.save([ChannelConfig('channel_7', vlan_name=old, adapter_alias=old,
            serial_port='COM47', device_manage_ip='192.168.9.1')])
        self.window.select_project(project.project_id)
        adapters = [AdapterIdentity(old, guid, 'Up'), AdapterIdentity(extra, 'qt-auxiliary-rename-guid', 'Up')]
        inventory = HostInventoryReading(('COM31',), tuple(adapters))
        with patch('src.services.qt_workspace_adapter.read_host_inventory', return_value=inventory):
            self.controller.open_channels()
            self.wait_for(lambda: project.project_id in self.controller.configuration_editors)
            dialog = self.controller.configuration_editors[project.project_id]
            self.wait_for(lambda: not dialog.resources_refreshing and old in dialog.adapters)
        self.assertEqual(dialog.rows[0].vlan.currentText(), 'VLAN131')
        dialog.add_button.click()
        dialog.rows[1].port.setEditText('COM48')
        dialog.device_ip.setText('192.168.8.1')
        rename = self.controller.adapter._adapter_rename.rename_service
        def change(source, destination):
            adapters[:] = [replace(adapter, alias=destination) if adapter.alias == source else adapter
                           for adapter in adapters]
        def choose(row=0, name=old):
            combo = dialog.rows[row].vlan
            self.assertNotEqual(combo.findText(name), -1)
            combo.showPopup()
            index = combo.model().index(combo.findText(name), 0)
            combo.view().setCurrentIndex(index)
            QTest.keyClick(combo.view(), Qt.Key.Key_Return)
        with patch.object(rename, 'availability', return_value=''), \
                patch.object(rename, 'reader', side_effect=lambda: tuple(adapters)), \
                patch.object(rename, 'renamer', side_effect=change) as dispatch, \
                patch('PySide6.QtWidgets.QInputDialog.getText', return_value=(new, True)) as ask_name:
            with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.No) as question:
                with patch('PySide6.QtWidgets.QInputDialog.getText', return_value=(' ', True)):
                    choose()
                    self.assertEqual(dialog.feedback.text(), '请输入新网卡名称')
                    self.assertTrue(dialog.feedback.status_icon.isVisible())
                choose()
                ask_name.assert_called_once()
                self.wait_for(lambda: '已取消改名' in dialog.feedback.text())
                self.assertEqual(dialog.feedback.state, 'stopped')
                self.assertIn(guid, question.call_args.args[2])
                self.assertIn('共享网卡项目 · channel_7', question.call_args.args[2])
                self.assertEqual(question.call_args.args[-1], QMessageBox.StandardButton.No)
            dispatch.assert_not_called()
            self.assertEqual(dialog.rows[0].vlan.currentText(), 'VLAN131')
            self.assertEqual(store.load()[0].vlan_name, 'VLAN131')
            self.assertEqual(other_store.load()[0].vlan_name, old)
            with patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
                choose()
                self.wait_for(lambda: not dialog.busy and '回读确认成功' in dialog.feedback.text())
                self.assertEqual(dialog.rows[0].vlan.currentText(), new)
                self.assertEqual(dialog.device_ip.text(), '192.168.8.1')
                self.assertTrue(dialog.dirty)
                self.assertEqual(dialog.rows[0].port.currentText(), 'COM31')
                self.assertEqual([row.number for row in dialog.rows], [1, 2])
                self.assertEqual(dialog.rows[1].port.currentText(), 'COM48')
                self.assertEqual(len(store.load()), 1)
                saved = store.load()[0]
                self.assertEqual((saved.vlan_name, saved.device_manage_ip, saved.network_card_ip), (new, '192.168.7.1', '192.168.7.137'))
                shared = other_store.load()[0]
                self.assertEqual((shared.vlan_name, shared.adapter_alias, shared.serial_port, shared.network_card_ip),
                                 (new, new, 'COM47', '192.168.9.137'))
                output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
                if output:
                    QTest.qWait(60)
                    self.assertTrue(dialog.grab().save(str(Path(output) / 'channel-adapter-renamed.png')))
                dispatch.assert_called_once_with(old, new)
                ask_name.return_value = (extra_new, True)
                choose(row=1, name=extra)
                self.wait_for(lambda: not dialog.busy and dialog.rows[1].vlan.currentText() == extra_new)
                self.assertEqual(dialog.rows[1].port.currentText(), 'COM48')
                self.assertEqual(dialog.rows[1].source.text(), '192.168.8.138')
                self.assertTrue(dialog.rows[1].enabled.isChecked())
                self.assertTrue(dialog.dirty)
                self.assertEqual([c.section for c in store.load()], ['channel_1'])
                dialog.close()
            self.assertEqual([call.args for call in dispatch.call_args_list], [(old, new), (extra, extra_new)])

    def test_qt_saved_channel_selection_drives_original_job_targets(self):
        from PySide6.QtWidgets import QMessageBox
        from line_check_assistant.config_store import ChannelConfigStore
        engine, identifier = self._configured_execution()
        self.controller.open_channels()
        self.wait_for(lambda: identifier in self.controller.configuration_editors)
        dialog = self.controller.configuration_editors[identifier]
        dialog.select_all(False)
        dialog.rows[0].enabled.setChecked(True)
        with patch('src.ui.qt.workspace_controller.review_execution', return_value=QMessageBox.StandardButton.Yes), \
              patch('PySide6.QtWidgets.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            self._confirm_channel_save(dialog)
            self.wait_for(lambda: not dialog.busy and not dialog.dirty)
            dialog.close()
            self.wait_for(lambda: self.window.detail.start_button.isEnabled())
            QTest.mouseClick(self.window.detail.start_button, Qt.MouseButton.LeftButton)
            self.wait_for(engine.started.is_set)
            self.assertEqual([c.section for c in engine.calls[0][0].enabled_channels], ['channel_1'])
            self.wait_for(lambda: self.window.projects[0].progress == 68)
            self.window.detail.set_channel_mode(1)
            model = self.window.detail.channel_model
            matrix = self.window.detail.channels
            self.assertEqual(model.rowCount(), 1)
            self.assertEqual(matrix.tiles[0].text().splitlines()[-1], 'VLAN101 / COM1')
            self.assertEqual((model.index(0, 3).data(), model.index(0, 4).data()), ('VLAN101', 'COM1'))
            self.assertFalse(self.window.detail.channel_edit_button.isEnabled())
            engine.finish.set()
            self.wait_for(lambda: self.window.detail.channel_edit_button.isEnabled())
            self.window.detail.set_channel_mode(0)
            self.assertEqual(matrix.channels[0].state, 'success')
            self.assertTrue(matrix.channels[0].selected)
            self.controller.open_device_inventory(refresh_initial=False)
            table = self.controller.device_inventory_dialog.bindings

            def wiring():
                return [tuple(table.item(row, col).text() for col in range(1, 7))
                        for row in range(table.rowCount())]

            previous = [('DUT01', '已选', 'VLAN101', 'COM1', 'COM102 / CH1', '已保存项目配置')]
            self.assertEqual(wiring(), previous)
            self.controller.open_channels()
            self.wait_for(lambda: identifier in self.controller.configuration_editors)
            dialog = self.controller.configuration_editors[identifier]
            dialog.rows[0].enabled.setChecked(False)
            for _ in range(6):
                dialog.add_button.click()
            dialog.select_all(False)
            target = dialog.rows[-1]
            self.assertEqual(target.number, 7)
            target.enabled.setChecked(True)
            target.vlan.setCurrentText('VLAN107')
            target.port.setCurrentText('COM7')
            target.power_port.setCurrentText('COM104')
            target.power_channel.setCurrentIndex(target.power_channel.findData('10'))
            dialog.request_save()
            self.wait_for(lambda: dialog.save_review is not None)
            dialog.save_review.reject()
            self.wait_for(lambda: not dialog.busy and dialog.dirty)
            self.assertEqual(wiring(), previous)
            self._confirm_channel_save(dialog)
            self.wait_for(lambda: not dialog.busy and not dialog.dirty
                          and [channel.number for channel in matrix.channels] == [7])
            self.wait_for(lambda: wiring() == [('DUT07', '已选', 'VLAN107', 'COM7', 'COM104 / CH10', '已保存项目配置')])
            context = self.controller.adapter._service.projects.opened[identifier]
            saved = ChannelConfigStore(context.config_dir / 'network_card_ip.ini').load()
            self.assertEqual([(c.section, c.vlan_name, c.serial_port) for c in saved], [('channel_7', 'VLAN107', 'COM7')])
            finished_channel = self.window.projects[0].channels[0]
            self.assertEqual((finished_channel.state, finished_channel.cycle), ('success', 68))
            self.assertEqual((finished_channel.vlan, finished_channel.port), ('VLAN101', 'COM1'))
            self.assertEqual(finished_channel.power_output, 'COM102/CH1')
            self.assertEqual(matrix.tiles[0].text().splitlines(), ['DUT07  未知', '已选'])
            self.assertEqual(model.channels, matrix.channels)
            self.assertEqual((model.index(0, 3).data(), model.index(0, 4).data()), ('未配置', '未配置'))
            self.assertEqual(self.window.projects[0].channel_snapshot_label, '本次任务配置快照')
