"""Natural first-paint probes for QtProjectWorkspaceTests on the private Windows desktop."""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QPaintEvent
from PySide6.QtWidgets import QDialog, QFileDialog, QFrame, QLabel, QMessageBox, QPushButton, QWidget
from qt_test_guard import QtTestScope

from src.core.host_resource_lock import HostResourceLock
from src.services.qt_workspace_adapter import ProjectCommandResult


class _FirstPaint(QObject):
    """Observe the actual paint events. Grabbing the widget can trigger a repaint itself."""

    def __init__(self):
        super().__init__()
        self.box = None
        self.times = {}
        self.shows = 0

    def eventFilter(self, widget, event):
        kind = event.type()
        if kind == QEvent.Type.Show and isinstance(widget, QMessageBox):
            self.box = widget
            self.shows += 1
            self.times.setdefault('show', time.monotonic())
        elif self.box is not None:
            if kind == QEvent.Type.Expose and widget is self.box.windowHandle() and widget.isExposed():
                self.times.setdefault('expose', time.monotonic())
            elif kind == QEvent.Type.Paint and isinstance(event, QPaintEvent) and not event.region().isEmpty():
                if widget is self.box:
                    self.times.setdefault('box', time.monotonic())
                elif widget is self.box.button(QMessageBox.StandardButton.Ok):
                    self.times.setdefault('ok', time.monotonic())
                elif isinstance(widget, QLabel) and widget.window() is self.box and widget.text() == self.box.text():
                    self.times.setdefault('body', time.monotonic())
        return False


class _OccupiedPaint(QObject):
    """Track the first natural paint of each visible part of the in-window notice."""
    names = {'projectOccupied' + part for part in ('Overlay', 'Card', 'Title', 'Body', 'Ok')}

    def __init__(self):
        super().__init__()
        self.overlay = None
        self.times = {}
        self.dialogs = []

    def eventFilter(self, widget, event):
        if event.type() == QEvent.Type.Show:
            if isinstance(widget, QDialog):
                self.dialogs.append(widget.windowTitle())
            if widget.objectName() == 'projectOccupiedOverlay' and isinstance(widget, QWidget):
                self.overlay = widget
                self.times.setdefault('show', time.monotonic())
        elif self.overlay is not None and isinstance(event, QPaintEvent) and not event.region().isEmpty():
            name = widget.objectName()
            if name in self.names and isinstance(widget, QWidget) and (
                    widget is self.overlay or self.overlay.isAncestorOf(widget)):
                self.times.setdefault(name, time.monotonic())
        return False


class WarningProbeMixin:
    @contextmanager
    def _painted_warning(self, trigger, title, message):
        # Own each warning independently, including cleanup if any assertion fails.
        with QtTestScope():
            observer = _FirstPaint()
            self.app.installEventFilter(observer)
            try:
                started = time.monotonic()
                trigger()
                self.wait_for(lambda: observer.box is not None)
                times = observer.times
                deadline = times['show'] + 2
                expected = {'show', 'expose', 'box', 'body', 'ok'}
                self.wait_for(lambda: expected <= times.keys() or time.monotonic() >= deadline)
                self.assertEqual(set(times), expected, (title, times))
                self.assertLessEqual(max(times.values()), deadline, (title, times))
                print('WARNING_PAINT_MS', title, {key: round((value - started) * 1000, 1)
                                                   for key, value in times.items()}, flush=True)
                box = observer.box
                self.assertEqual(box.windowTitle(), title)
                self.assertEqual(box.text(), message)
                self.assertTrue(box.isVisible() and box.windowHandle().isExposed())
                self.assertTrue(box.button(QMessageBox.StandardButton.Ok).isVisible())
                self.assertEqual(box.windowOpacity(), 1.0)
                yield box
                self.assertEqual(observer.shows, 1)
            finally:
                self.app.removeEventFilter(observer)
            box.button(QMessageBox.StandardButton.Ok).click()
            self.wait_for(lambda: not any(isinstance(w, QMessageBox) and w.isVisible()
                                          for w in self.app.topLevelWidgets()))

    @contextmanager
    def _other_project_owner(self, directory):
        # Only share this fixture's private namespace. The peer has no GUI or device service.
        namespace = HostResourceLock([]).namespace
        ready = self.root / 'peer-ready'
        program = """
from functools import partial
from pathlib import Path
import sys
from src.services import project_store
project_store.HostResourceLock = partial(project_store.HostResourceLock, namespace=sys.argv[2])
store = project_store.ProjectStore(Path.cwd())
context = store.open(sys.argv[1])
try:
    Path(sys.argv[3]).touch()
    sys.stdin.buffer.read(1)
finally:
    store.close(context)
"""
        with subprocess.Popen([sys.executable, '-X', 'utf8', '-c', program, str(directory), namespace, str(ready)],
                              cwd=str(Path(__file__).resolve().parents[1]), stdin=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as peer:
            try:
                self.wait_for(lambda: ready.exists() or peer.poll() is not None)
                self.assertIsNone(peer.poll(), 'Project owner exited before the test')
                yield
                self.assertIsNone(peer.poll())
            finally:
                try:
                    _, error = peer.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    peer.kill()
                    peer.communicate()
                    raise
                self.assertEqual(peer.returncode, 0, error.decode('utf-8', 'replace'))

    def _occupied_overlay(self, trigger):
        observer = _OccupiedPaint()
        self.app.installEventFilter(observer)
        try:
            started = time.monotonic()
            trigger()
            self.wait_for(lambda: observer.overlay is not None or observer.dialogs)
            self.assertFalse(observer.dialogs)
            deadline = observer.times['show'] + 2
            self.wait_for(lambda: observer.names <= observer.times.keys() or time.monotonic() >= deadline)
            self.assertEqual(set(observer.times), observer.names | {'show'})
            self.assertLessEqual(max(observer.times.values()), deadline, observer.times)
            print('OCCUPIED_PAINT_MS', {key: round((value - started) * 1000, 1)
                                       for key, value in observer.times.items()}, flush=True)
        finally:
            self.app.removeEventFilter(observer)
        overlay = observer.overlay
        self.assertTrue(overlay.isVisible() and not overlay.isWindow())
        self.assertIs(overlay.window(), self.window)
        self.assertEqual(overlay.findChild(QLabel, 'projectOccupiedTitle').text(), '项目已被占用')
        self.assertEqual(overlay.findChild(QLabel, 'projectOccupiedBody').text(),
                         '该项目正在其他 DUTPilot 实例中打开。\n\n请先在其他实例中关闭该项目，然后重试。')
        ok = overlay.findChild(QPushButton, 'projectOccupiedOk')
        self.assertEqual(ok.text(), '确定')
        self.assertTrue(ok.isVisible())
        self.assertTrue(ok.hasFocus())
        return overlay, ok

    def _check_occupied_input(self, overlay, ok):
        card = overlay.findChild(QFrame, 'projectOccupiedCard')
        old_size = self.window.size()
        self.window.resize(1180, 700)
        self.wait_for(lambda: overlay.size() == self.window.size())
        self.assertNotEqual(self.window.size(), old_size)
        self.assertTrue(overlay.rect().contains(card.geometry()))
        self.assertLessEqual((overlay.rect().center() - card.geometry().center()).manhattanLength(), 2)
        # Hit the actual widget above the sidebar button, without sending a click directly to a blocked control.
        button = self.window.overview_button
        pos = button.mapTo(self.window, button.rect().center())
        hit = self.window.childAt(pos)
        self.assertIs(hit, overlay)
        with patch.object(self.controller, 'submit', wraps=self.controller.submit) as submit:
            QTest.mouseClick(hit, Qt.MouseButton.LeftButton, pos=hit.mapFrom(self.window, pos))
            for key in (Qt.Key.Key_O, Qt.Key.Key_S):
                QTest.keyClick(ok, key, Qt.KeyboardModifier.ControlModifier)
            self.app.processEvents()
            self.assertFalse([call for call in submit.call_args_list if call.args[0] in ('open', 'save')])
        self.assertTrue(overlay.isVisible())
        self.window.showMaximized()
        self.wait_for(lambda: self.window.isMaximized() and overlay.size() == self.window.size())
        self.assertLessEqual((overlay.rect().center() - card.geometry().center()).manhattanLength(), 2)
        self.window.showNormal()
        self.window.resize(old_size)
        self.wait_for(lambda: overlay.size() == old_size)

    def test_qt_project_busy_warning_first_paint(self):
        directory = self.root / 'occupied'
        self.controller.submit('create', directory, '项目 B')
        self.wait_for(lambda: len(self.window.projects) == 1)
        identifier = self.window.projects[0].project_id
        self.controller.submit('close', identifier)
        self.wait_for(lambda: not self.window.projects)
        descriptor = directory / 'project.linecheck.json'
        original = descriptor.read_bytes()
        engine, current = self._configured_execution(numbers=range(1, 9), name='项目 A')
        self.wait_for(self.window.detail.channels.isVisible)
        self.window.detail.open_channel(1)
        snapshot, = self.window.detail.dialogs
        self.assertEqual(snapshot.target, (current, 1))
        snapshot.move(self.window.mapToGlobal(self.window.rect().topLeft()))
        self.window.activateWindow()
        self.wait_for(self.window.isActiveWindow)
        self.controller._populate_recent_menu()
        recent, = [a for a in self.controller.recent_menu.actions() if a.toolTip() == str(directory)]
        focus = self.window.sidebar_search
        with self._other_project_owner(directory):
            for turn in range(10):
                if turn == 9:
                    self.window.show_all_projects()
                    trigger = self.window.dashboard.open_button.click
                else:
                    trigger = recent.trigger if turn % 2 else self.controller.open_action.trigger
                selected = self.window.selected_project
                focus.setFocus()
                self.wait_for(focus.hasFocus)
                with patch.object(QFileDialog, 'getOpenFileName', return_value=(str(descriptor), '')) as choose:
                    overlay, ok = self._occupied_overlay(trigger)
                    if turn == 0:
                        # Exercise a full idle interval before any keyboard, pointer or resize event.
                        for _ in range(30):
                            started = time.monotonic()
                            self.wait_for(lambda: time.monotonic() - started >= 1)
                            self.assertGreater(self.controller._last_gui_poll, started)
                            self.assertTrue(overlay.isVisible() and snapshot.isVisible())
                        output = os.environ.get('DUTPILOT_QT_CAPTURE_DIRECTORY')
                        if output:
                            # Capture only after all paint checks and the entire idle interval.
                            screen = self.window.screen().grabWindow(self.window.winId())
                            self.assertTrue(screen.save(str(Path(output) / 'project-occupied.png')))
                        self._check_occupied_input(overlay, ok)
                    self.assertEqual(choose.call_count, int(turn % 2 == 0 or turn == 9))
                    self.assertEqual(self.window.selected_project, selected)
                    self.assertEqual([p.project_id for p in self.window.projects], [current])
                    self.assertEqual(descriptor.read_bytes(), original)
                    self.assertFalse(any(isinstance(w, QMessageBox) and w.isVisible()
                                         for w in self.app.topLevelWidgets()))
                    if turn % 3 == 0:
                        QTest.keyClick(ok, Qt.Key.Key_Return)
                    elif turn % 3 == 1:
                        QTest.keyClick(ok, Qt.Key.Key_Escape)
                    else:
                        QTest.mouseClick(ok, Qt.MouseButton.LeftButton)
                    self.wait_for(focus.hasFocus)
                    self.assertFalse(any(w.isVisible() for w in self.window.findChildren(
                        QWidget, 'projectOccupiedOverlay')))
                    self.assertEqual(list(self.window.detail.dialogs), [snapshot])
                    self.assertTrue(snapshot.isVisible())
        self.controller.open_project(str(descriptor))
        self.wait_for(lambda: self.window.selected_project == identifier)
        self.assertEqual({p.project_id for p in self.window.projects}, {current, identifier})
        self.assertTrue(snapshot.isVisible())
        self.assertFalse(engine.calls)
        self.assertFalse(any(p.active_task_count for p in self.window.projects))

    def test_qt_project_warning_mixed_queue(self):
        review = self.controller.blocker_review
        queue = review.warnings
        with QtTestScope():
            modal = QDialog(self.window)
            modal.setModal(True)
            modal.show()
            self.wait_for(lambda: self.app.activeModalWidget() is modal)
            missing = self.root / 'missing' / 'project.linecheck.json'
            self.controller.open_project(str(missing))
            self.wait_for(lambda: bool(queue._pending))
            self.assertIsNone(queue._active)
            modal.reject()
            self.wait_for(lambda: queue._active is not None)
            layer = queue._active[0]
            self.assertEqual(layer.objectName(), 'projectFileErrorOverlay')
            self.assertIn('找不到', layer.findChild(QLabel, 'projectFileErrorBody').text())
            attempted = []
            tool = QDialog(self.window, Qt.WindowType.Tool)
            tool_button = QPushButton('其他窗口操作', tool)
            tool_button.clicked.connect(lambda: attempted.append(True))
            tool.show()
            self.wait_for(lambda: tool.isVisible())
            QTest.mouseClick(tool_button, Qt.MouseButton.LeftButton)
            QTest.keyClick(tool_button, Qt.Key.Key_Space)
            self.assertFalse(attempted)
            tool.close()
            self.wait_for(lambda: self.window.focusWidget() is layer.ok)
            confirmation = QDialog(self.window)
            confirmation.setModal(True)
            confirm_button = QPushButton('明确确认', confirmation)
            confirm_button.setDefault(True)
            confirm_button.clicked.connect(confirmation.accept)
            confirmation.show()
            self.wait_for(lambda: self.app.activeModalWidget() is confirmation)
            QTest.keyClick(confirm_button, Qt.Key.Key_Return)
            self.wait_for(lambda: not confirmation.isVisible())
            self.wait_for(lambda: self.window.focusWidget() is layer.ok)
            self.assertIs(queue._active[0], layer)
            receipt = ProjectCommandResult(7002, 'open', error='权限不足', error_title='无法打开项目')
            queue.enqueue(self.window, '普通提示', '继续检查', request_id=7001)
            for _ in range(2):
                review.warning(receipt, '项目操作未完成')
            self.assertEqual(len(queue._pending), 2)
            self.assertFalse(self.app.activeModalWidget())
            QTest.keyClick(layer.ok, Qt.Key.Key_Tab)
            self.assertIs(self.window.focusWidget(), layer.ok)
            layer.ok.click()
            self.wait_for(lambda: isinstance(self.app.activeModalWidget(), QMessageBox))
            box = self.app.activeModalWidget()
            self.assertEqual(box.text(), '继续检查')
            box.reject()
            self.wait_for(lambda: queue._active is not None)
            layer = queue._active[0]
            self.assertEqual(layer.findChild(QLabel, 'projectFileErrorBody').text(), '权限不足')
            self.window.resize(800, 440)
            for operation, reason in (('duplicate', '目录不可写'), ('import_legacy', '旧项目目录不可用')):
                review.warning(ProjectCommandResult(0, operation, error=reason), '项目操作未完成')
                layer.ok.click()
                self.wait_for(lambda: queue._active is not None)
                layer = queue._active[0]
                self.assertEqual(layer.findChild(QLabel, 'projectFileErrorBody').text(), reason)
            self.assertTrue(layer.rect().contains(layer.findChild(QFrame, 'projectFileErrorCard').geometry()))
            self.assertFalse(queue._pending)
            self.assertFalse(queue._pending)

    def test_qt_warning_queue_lifecycle(self):
        queue = self.controller.blocker_review.warnings
        shown = []
        reviewed = []

        def visible():
            return [box for box in self.window.findChildren(QMessageBox) if box.isVisible()]

        with QtTestScope():
            parent = QDialog(self.window)
            parent.show()
            with queue.batch():
                for number in (41, 41, 42):
                    queue.enqueue(self.window, '警告', '相同内容', request_id=number)
                queue.enqueue(parent, '关闭窗口', '已经失效')
                queue.enqueue(self.window, '检查', '定位', lambda: reviewed.append(True))
                self.app.processEvents()
                self.assertFalse(visible())
            for close in ('escape', 'close', 'review'):
                self.wait_for(visible)
                box, = visible()
                shown.append(box.text())
                if close == 'escape':
                    self.assertEqual(box.windowModality(), Qt.WindowModality.ApplicationModal)
                    parent.close()
                    QTest.keyClick(box, Qt.Key.Key_Escape)
                    queue.enqueue(self.window, '重复回执', '不应出现', request_id=41)
                elif close == 'close':
                    box.close()
                else:
                    go = next(b for b in box.buttons() if b.text() == '前往确认')
                    go.click()
            self.assertEqual(shown, ['相同内容', '相同内容', '定位'])
            self.assertEqual(reviewed, [True])
            parent.show()
            queue.enqueue(parent, '窗口', '父窗口关闭')
            self.wait_for(visible)
            parent.close()
            self.wait_for(lambda: not visible())
            queue.enqueue(self.window, '退出', '即将关闭')
            queue.enqueue(self.window, '退出', '无需再显示')
            self.wait_for(visible)
            self.controller.request_close()
            self.wait_for(lambda: not self.window.isVisible())
            self.assertFalse(visible())
            self.assertIsNone(queue._active)
            self.assertFalse(queue._pending)

    def test_qt_business_warnings_first_paint(self):
        workspace = self.controller
        workspace.submit('create', self.root / 'business', '操作失败提示')
        self.wait_for(lambda: bool(self.window.selected_project))
        project = self.window.selected_project
        for trigger, operation, title in (
                (workspace.open_upgrade, 'upgrade_show', '升级操作未完成'),
                (workspace.open_dut, 'dut_show', 'DUT操作未完成'),
                (workspace.open_serial, 'serial_show', '串口操作未完成'),
                (workspace.open_configuration, 'configuration_open', '配置操作未完成'),
                (workspace.parameter_writer.open, 'parameter_show', '写参窗口未打开'),
                (workspace.onu_query.open, 'onu_show', 'ONU 窗口未打开'),
                (workspace.feishu_repair.open, 'feishu_repair_start', '飞书 SDK 未安装')):
            with self.subTest(operation=operation):
                message = '测试回执 <未执行> ' + operation
                pending = []
                take_updates = workspace.adapter.take_updates

                def fail_request():
                    with patch.object(workspace, 'submit', return_value=-1) as submit, \
                            patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
                        trigger()
                    submit.assert_called_once()
                    self.assertEqual(submit.call_args.args[0], operation)
                    target = '' if operation == 'feishu_repair_start' else project
                    pending.append(ProjectCommandResult(-1, operation, target, error=message))

                def with_failure():
                    projects, logs, results = take_updates()
                    if pending:
                        results = (*results, pending.pop())
                    return projects, logs, results

                with patch.object(workspace.adapter, 'take_updates', side_effect=with_failure), \
                        self._painted_warning(fail_request, title, message):
                    self.assertFalse(pending)
