"""Qt views only: serial ownership and all I/O live in the service adapter."""
from PySide6.QtCore import QEvent, QPoint, QRegularExpression, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QRegularExpressionValidator, QTextCursor
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QTabWidget,
    QWidget, QPlainTextEdit, QLineEdit, QFileDialog, QMessageBox, QMenu, QScrollBar,
    QLabel, QStyle, QStyleOptionSlider)

from src.ui.qt.blocker_review import FeedbackText, focus_widget
from src.ui.qt.showcase_components import ModuleHeader, PinnableDialog, apply_window_pin
from src.ui.qt.typography import set_terminal_font
from src.ui.qt.theme import BACKGROUND, assert_gui_thread, button, label


class _SerialFeedback(FeedbackText):
    def setText(self, text, *, state='info'):
        super().setText(text, state=state)
        self.setVisible(bool(text))


class _SerialCommandInput(QLineEdit):
    def __init__(self, history, parent=None):
        super().__init__(parent)
        self.setValidator(QRegularExpressionValidator(
            QRegularExpression(r'[^\r\n\x{0085}\x{2028}\x{2029}]{0,4096}'), self))
        self.bind_history(history)

    def keyPressEvent(self, event):
        key = event.key()
        if (key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and event.modifiers() in
                (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier)):
            if not self.isReadOnly():
                self.recall(key)
        elif key not in (Qt.Key.Key_Return, Qt.Key.Key_Enter) or not event.isAutoRepeat():
            super().keyPressEvent(event)
            return
        event.accept()

    def bind_history(self, history):
        self.history = history
        self.reset_line()

    def reset_line(self):
        self._offset = 0
        self._draft = ''
        self.setText('')  # Reset undo history too when sending or rebinding the port.

    def recall(self, key):
        if key == Qt.Key.Key_Up:
            if self._offset >= len(self.history):
                return
            if self._offset == 0:
                self._draft = self.text()
            self._offset += 1
        elif self._offset:
            self._offset -= 1
        else:
            return
        self.setText(self.history[-self._offset] if self._offset else self._draft)


class _SerialReceiveView(QPlainTextEdit):
    """Render the terminal's own command as a suffix of the read-only transcript."""

    def __init__(self, history):
        super().__init__()
        # Reuse single-line editing and history, while the visible caret lives in the transcript.
        self.command = _SerialCommandInput(history, self)
        self.command.hide()
        self._suffix_length = 0  # QTextCursor positions count UTF-16 code units.
        self._preedit = ''
        self.command.textChanged.connect(self._render_draft)
        self.setReadOnly(True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                     Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)

    def _writable(self):
        return self.command.isEnabled() and not self.command.isReadOnly()

    def output_end(self):
        return self.document().characterCount() - 1 - self._suffix_length

    def _render_draft(self):
        cursor = QTextCursor(self.document())
        start = self.output_end()
        cursor.setPosition(start)
        cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(self.command.text())
        if self._preedit:
            cursor.setPosition(start + self.command.cursorPosition())
            cursor.insertText(self._preedit)
        self._suffix_length = self.document().characterCount() - 1 - start

    def _place_caret(self):
        start = self.output_end()
        cursor = QTextCursor(self.document())
        pos = self.command.cursorPosition()
        anchor = pos
        if self._preedit:
            pos += len(self._preedit.encode('utf-16-le')) // 2
            anchor = pos
        elif self.command.hasSelectedText():
            anchor = self.command.selectionStart()
            if pos == anchor:
                anchor = self.command.selectionEnd()
        cursor.setPosition(start + anchor)
        cursor.setPosition(start + pos, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _use_selection(self):
        cursor = self.textCursor()
        start = self.output_end()
        if cursor.selectionStart() >= start:
            self.command.setSelection(cursor.anchor() - start, cursor.position() - cursor.anchor())
        else:
            self.command.end(False)

    def clear(self):
        cursor = QTextCursor(self.document())
        cursor.setPosition(self.output_end(), QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        bar = self.verticalScrollBar()
        if bar.value() < bar.maximum() and self.textCursor().position() < self.output_end():
            return  # Keep scrollback in place for a second click or selection.
        if (event.button() == Qt.MouseButton.LeftButton and self._writable()
                and not self.textCursor().hasSelection()):
            self._use_selection()
            self._place_caret()

    def keyPressEvent(self, event):
        key = event.key()
        cursor = self.textCursor()
        reading = cursor.selectionStart() < self.output_end()
        if (not self._writable() or event.matches(QKeySequence.StandardKey.Copy) or
                key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown, Qt.Key.Key_Escape) or
                (reading and key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up,
                                     Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End)) or
                (event.matches(QKeySequence.StandardKey.SelectAll) and (reading or not self.command.text()))):
            super().keyPressEvent(event)
            return
        self._use_selection()
        self.command.keyPressEvent(event)
        self._place_caret()
        event.accept()

    def inputMethodQuery(self, query):
        if query == Qt.InputMethodQuery.ImEnabled:
            return self._writable()
        if query in (Qt.InputMethodQuery.ImSurroundingText, Qt.InputMethodQuery.ImCursorPosition,
                     Qt.InputMethodQuery.ImAnchorPosition, Qt.InputMethodQuery.ImCurrentSelection):
            return self.command.inputMethodQuery(query)
        return super().inputMethodQuery(query)

    def inputMethodEvent(self, event):
        if self._writable():
            if not self._preedit:
                self._use_selection()
            self._preedit = ''
            self.command.inputMethodEvent(event)
            self._preedit = event.preeditString()
            self._render_draft()
            self._place_caret()
        event.accept()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self._preedit:
            self._preedit = ''
            self._render_draft()


class _SerialLogScrollBar(QScrollBar):
    def contextMenuEvent(self, event):
        if not self.style().styleHint(QStyle.StyleHint.SH_ScrollBar_ContextMenu, None, self):
            super().contextMenuEvent(event)
            return

        menu = QMenu(self)
        click_y = event.pos().y()
        menu.addAction('滚动到此处', lambda: self._scroll_to_click(click_y))
        action = QScrollBar.SliderAction
        for group in (
            (('滚动到顶部', action.SliderToMinimum), ('滚动到底部', action.SliderToMaximum)),
            (('向上翻页', action.SliderPageStepSub), ('向下翻页', action.SliderPageStepAdd)),
            (('向上滚动一行', action.SliderSingleStepSub), ('向下滚动一行', action.SliderSingleStepAdd)),
        ):
            menu.addSeparator()
            for title, scroll_action in group:
                menu.addAction(title, lambda step=scroll_action: self.triggerAction(step))
        menu.aboutToHide.connect(menu.deleteLater)
        event.accept()
        menu.popup(event.globalPos())

    def _scroll_to_click(self, click_y):
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        style = self.style()
        control = QStyle.ComplexControl.CC_ScrollBar
        groove = style.subControlRect(control, option, QStyle.SubControl.SC_ScrollBarGroove, self)
        thumb = style.subControlRect(control, option, QStyle.SubControl.SC_ScrollBarSlider, self)
        # Qt maps the click to the thumb's top edge across its available travel.
        self.setValue(QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(), click_y - groove.top(),
            groove.height() - thumb.height(), option.upsideDown))


class SerialTerminalDialog(PinnableDialog):
    command_requested = Signal(str, dict)
    window_state_changed = Signal(str)

    def __init__(self, snapshot, command_histories):
        super().__init__()
        self.project_name = snapshot['project_name']
        self.setWindowTitle('串口日志 · ' + self.project_name)
        self.setStyleSheet(f'QDialog {{ background: {BACKGROUND}; }}')
        self.resize(1040, 660)
        self.setMinimumSize(560, 380)
        self.token = snapshot['token']
        self.project_id = snapshot['project_id']
        self.views = {}
        self.diagnostic_window = None
        self.busy = False
        self._command_histories = command_histories
        self._send_pending = None
        self.detaching = False
        self._allow_close = False
        self.pin_action = QAction('窗口置顶', self)
        self.pin_action.setCheckable(True)
        self.pin_action.triggered.connect(self._set_pinned, Qt.ConnectionType.QueuedConnection)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.add_caption(outer, self.pin_action)
        self.header = ModuleHeader(self, 'terminal')
        outer.addWidget(self.header)
        layout = QVBoxLayout()
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(6)
        outer.addLayout(layout, 1)
        controls = self.header.actions
        self.open_button = button('打开全部', lambda: self.request('open_all'), 'primary')
        self.stop_button = button('停止全部', lambda: self.request('stop_all'))
        controls.addWidget(self.open_button)
        controls.addWidget(self.stop_button)
        self.directory_button = button('日志目录…', self.choose_directory)
        for control in (self.open_button, self.stop_button, self.directory_button):
            control.setAutoDefault(False)
        controls.addWidget(self.directory_button)
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        self.path.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.path.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.path.customContextMenuRequested.connect(self.directory_menu)
        layout.addWidget(self.path)
        self.tabs = QTabWidget()
        self.tabs.tabBar().installEventFilter(self)
        self.tabs.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabs.tabBar().customContextMenuRequested.connect(self.tab_directory_menu)
        self.tabs.setTabsClosable(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.tabBarClicked.connect(self._focus_tab_input, Qt.ConnectionType.QueuedConnection)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        layout.addWidget(self.tabs, 1)
        self.feedback = _SerialFeedback(role='muted')
        self.feedback.hide()
        layout.addWidget(self.feedback)
        self.apply_snapshot(snapshot)
        self._display = snapshot.get('display')
        if self._display is not None:
            timer = QTimer(self)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
            timer.timeout.connect(self._drain_display)
            self.finished.connect(timer.stop)
            timer.start(25)

    def _drain_display(self):
        active = self.active
        view = self.views.get(active)
        text = self._display.take(active, view['port'] if view else '')
        if view and text:
            self.append_output(view['output'], text)

    @property
    def active(self):
        return next((key for key, view in self.views.items() if view['page'] is self.tabs.currentWidget()), '')

    def focus_review(self, target):
        if target.field == 'channel':
            view = self.views.get(target.reference)
            if not view:
                self.feedback.setText('该通道没有已打开的串口页，未连接设备', state='warning')
                return False
            self.tabs.setCurrentWidget(view['page'])
            return True
        if target.reference:
            view = self.views.get(target.reference)
            return bool(view and focus_widget(view.get(target.field)))
        return focus_widget(getattr(self, target.field, None))

    def request(self, suffix, values=None):
        if self.busy or self.detaching:
            return
        sending = (values['target'], values['entry']) if suffix == 'preview_send' else None
        self.set_busy(True, sending=sending)
        self.command_requested.emit(suffix, dict(token=self.token, **(values or {})))

    def set_busy(self, value, *, sending=None):
        self.busy = value
        self._send_pending = sending
        self._update_controls()

    def _update_controls(self):
        available = not self.detaching and (not self.busy or self._send_pending is not None)
        for control in (self.open_button, self.stop_button, self.directory_button, self.tabs.tabBar()):
            control.setEnabled(available)
        for target, view in self.views.items():
            writable = available and view['writable']
            for entry in ('input', 'body'):
                view[entry].setEnabled(writable)
                view[entry].setReadOnly(self._send_pending == (target, entry))
            view['enter'].setEnabled(writable)

    def eventFilter(self, watched, event):
        if watched is self.tabs.tabBar():
            # Right-click is a target lookup, not a tab selection/input action.
            if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                                QEvent.Type.MouseButtonRelease) and event.button() == Qt.MouseButton.RightButton:
                return True
            if self._send_pending and event.type() in (
                    QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                    QEvent.Type.KeyPress, QEvent.Type.Wheel):
                return True
            if (event.type() == QEvent.Type.KeyPress and
                    event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and
                    event.modifiers() in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier)):
                target = self.active
                if self._focus_tab_input(self.tabs.currentIndex()):
                    self.prepare_send(target)
                return True
        return super().eventFilter(watched, event)

    def _focus_tab_input(self, index):
        # A click on the current tab also restores its input focus. Do not
        # move focus when snapshots add/remove tabs or refresh the output.
        if self.busy or self.detaching or index < 0 or index != self.tabs.currentIndex():
            return False
        view = self.views.get(self.active)
        if view is None or not view['input'].isEnabled():
            return False
        view['input'].setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def _add(self, item):
        key = item['target']
        page = QWidget()
        page.setProperty('moduleSurface', True)
        layout = QVBoxLayout(page)
        status = FeedbackText()
        layout.addWidget(status)
        command = _SerialCommandInput(self._command_histories[item['port'], 'input'])
        output = _SerialReceiveView(self._command_histories[item['port'], 'body'])
        output.setProperty('moduleSurface', True)
        set_terminal_font(output, 10)
        output.setVerticalScrollBar(_SerialLogScrollBar(Qt.Orientation.Vertical, output))
        output.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        output.document().setMaximumBlockCount(5000)
        output.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        output.customContextMenuRequested.connect(lambda point: self.output_menu(key, point))
        layout.addWidget(output, 1)
        row = QHBoxLayout()
        command.setPlaceholderText('输入命令后按 Enter；空输入发送回车')
        for entry, editor in (('input', command), ('body', output.command)):
            editor.returnPressed.connect(lambda source=entry: self.prepare_send(key, entry=source))
            editor.inputRejected.connect(lambda: self.feedback.show_required('请每次输入一行命令，最多 4096 个字符'))
        enter = button('回车', lambda: self.prepare_send(key, True))
        enter.setAutoDefault(False)
        row.addWidget(command, 1)
        row.addWidget(enter)
        layout.addLayout(row)
        self.views[key] = dict(page=page, status=status, output=output, input=command, body=output.command, enter=enter,
            port=item['port'], writable=item['writable'])
        self.tabs.addTab(page, key + ' / ' + item['port'])

    def create_output_menu(self, target):
        view = self.views[target]
        output, port = view['output'], view['port']
        menu = output.createStandardContextMenu()
        menu.addSeparator()
        menu.addAction('查看串口诊断快照…', lambda: self.request('diagnostics', dict(target=target, port=port)))
        menu.addAction('清屏（仅清显示）', output.clear)
        return menu

    def output_menu(self, target, point):
        output = self.views[target]['output']
        menu = self.create_output_menu(target)
        menu.exec(output.mapToGlobal(point))
        menu.deleteLater()

    def _set_pinned(self, pinned):
        if apply_window_pin(self, pinned):
            self.window_state_changed.emit('已置顶' if pinned else '已取消置顶')
        else:
            self.window_state_changed.emit('窗口置顶失败' if pinned else '取消窗口置顶失败')

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            was_minimized = bool(event.oldState() & Qt.WindowState.WindowMinimized)
            if was_minimized != self.isMinimized():
                self.window_state_changed.emit('已最小化' if self.isMinimized() else '已恢复窗口')

    def show_diagnostics(self, snapshot):
        if self.diagnostic_window is not None:
            self.diagnostic_window.close()
        window = QDialog(self)
        window.setProperty('layoutRole', 'serial/diagnostics')
        window.setWindowTitle(f"串口诊断快照 · {self.project_name} · {snapshot['target']} / {snapshot['port']}")
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.resize(720, 460)
        layout = QVBoxLayout(window)
        layout.addWidget(ModuleHeader(window, 'terminal'))
        state = snapshot['state']
        status = '正在关闭' if state['closing_in_program'] else '已打开' if state['opened_in_program'] else '未打开'
        lines = [f"采集时间：{snapshot['captured']}　程序内串口：{status}",
                 '监控所有者：' + ('、'.join(state['monitor_owners']) or '无'),
                 '控制所有者：' + (state['control_owner'] or '无')]
        if state['power_port_conflict']:
            lines.append('当前项目的程控电源也配置了此端口')
        if state['last_open_error']:
            lines.append('最近打开失败：' + state['last_open_error'])
        details = label('\n'.join(lines), 'muted')
        details.setWordWrap(True)
        layout.addWidget(details)
        output = QPlainTextEdit()
        output.setReadOnly(True)
        output.setPlainText(snapshot['text'])
        layout.addWidget(output)
        self.diagnostic_window = window
        window.finished.connect(lambda: setattr(self, 'diagnostic_window', None))
        self.finished.connect(window.close)
        window.show()

    def prepare_send(self, target, force_enter=False, *, entry='input'):
        view = self.views.get(target)
        if view is not None:
            self.request('preview_send', dict(target=target, entry=entry, text='' if force_enter else view[entry].text()))

    def send_completed(self, target, port, entry):
        view = self.views.get(target)
        if view is not None and view['port'] == port:
            view[entry].reset_line()

    def close_tab(self, index):
        target = next((key for key, view in self.views.items() if view['page'] is self.tabs.widget(index)), '')
        if not target or self.busy or self.detaching:
            return
        view = self.views[target]
        answer = QMessageBox.question(self, '确认关闭串口标签', target + ' / ' + view['port'] +
            '\n关闭后停止此标签监控，已保存日志保留。是否继续？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes and self.views.get(target) is view:
            self.request('close_tab', dict(target=target))
        else:
            self.feedback.setText('取消关闭 ' + target + ' / ' + view['port'], state='stopped')
            self.request('cancel', dict(target=target))

    def directory_menu(self, point):
        menu = self.path.createStandardContextMenu()
        menu.addSeparator()
        menu.addAction('打开日志目录', lambda: self.request('folder'))
        menu.exec(self.path.mapToGlobal(point))
        menu.deleteLater()

    def tab_directory_menu(self, point):
        if self.busy or self.detaching:
            return
        bar = self.tabs.tabBar()
        index = bar.tabAt(point)
        if index < 0:
            return
        page = self.tabs.widget(index)
        target = next((key for key, view in self.views.items() if view['page'] is page), '')
        if not target:
            return
        port = self.views[target]['port']
        menu = QMenu(bar)
        menu.addAction('打开日志保存路径', lambda: self.request('folder', dict(target=target, port=port)))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(bar.mapToGlobal(point))

    def choose_directory(self):
        if self.busy or self.detaching:
            return
        if self.project_id == 'independent-serial':
            self.request('folder')
            return
        path = QFileDialog.getExistingDirectory(self, '选择串口日志保存目录', self.path.text())
        if path:
            self.request('directory', dict(path=path))

    @staticmethod
    def append_output(output, text):
        if not text:
            return
        bar = output.verticalScrollBar()
        follow = bar.value() >= bar.maximum()
        # A live cursor follows the same text through prefix/block trimming.
        # Reusing the old scrollbar number would jump by the removed lines.
        anchor = output.cursorForPosition(QPoint(0, 0))
        block = anchor.block()
        line = block.layout().lineForTextPosition(anchor.positionInBlock())
        offset = bar.value() - block.firstLineNumber() - (line.lineNumber() if line.isValid() else 0)
        cursor = QTextCursor(output.document())
        cursor.setPosition(output.output_end())
        cursor.insertText(text)
        # A stream without newlines must be bounded too.
        excess = output.document().characterCount() - 512 * 1024
        if excess > 0:
            trim = QTextCursor(output.document())
            trim.setPosition(0)
            trim.setPosition(excess, QTextCursor.MoveMode.KeepAnchor)
            trim.removeSelectedText()
        if follow:
            bar.setValue(bar.maximum())
        else:
            block = anchor.block()
            line = block.layout().lineForTextPosition(anchor.positionInBlock())
            position = block.firstLineNumber() + (line.lineNumber() if line.isValid() else 0)
            bar.setValue(max(0, position + offset) if anchor.position() else 0)

    def apply_snapshot(self, snapshot):
        assert_gui_thread()
        if snapshot['token'] not in ('', self.token):
            return
        self.path.setText(snapshot['log_dir'])
        keys = {item['target'] for item in snapshot['tabs']}
        for key in tuple(self.views):
            if key not in keys:
                view = self.views.pop(key)
                self.tabs.removeTab(self.tabs.indexOf(view['page']))
                view['page'].deleteLater()
        for item in snapshot['tabs']:
            if item['target'] not in self.views:
                self._add(item)
            view = self.views[item['target']]
            if view['port'] != item['port']:
                for entry in ('input', 'body'):
                    view[entry].bind_history(self._command_histories[item['port'], entry])
            view.update(port=item['port'], writable=item['writable'], monitoring=item.get('monitoring'), closing=item.get('closing'))
            self.tabs.setTabText(self.tabs.indexOf(view['page']), item['target'] + ' / ' + item['port'])
            state = 'monitoring' if item.get('monitoring') else 'stopped'
            if item.get('failed'):
                state = 'error'
            elif item.get('closing'):
                state = 'stopping'
            elif item['dropped']:
                state = 'warning'
            view['status'].setText(item['state'] + (' · 日志：' + item['path'] if item['path'] else '') +
                (' · 手动发送锁定' if not item['writable'] else '') +
                (' · 显示已合并 ' + str(item['dropped']) + ' 字符' if item['dropped'] else ''), state=state)
            self.append_output(view['output'], item['text'])
        self.detaching = snapshot['closing']
        self._update_controls()
        if snapshot.get('failures'):
            self.feedback.setText('部分串口打开失败：' + '、'.join(snapshot['failures']), state='error')
        elif snapshot['dropped_events'] and not self._send_pending:
            self.feedback.setText('显示事件累计跳过 ' + str(snapshot['dropped_events']) + ' 条；原串口日志独立落盘', state='warning')
        if not snapshot['token']:
            self._allow_close = True
            self.close()

    def closeEvent(self, event):
        if self._allow_close:
            return super().closeEvent(event)
        event.ignore()
        if not self.busy and not self.detaching:
            self.request('detach')
            self.feedback.setText('正在等待串口停止并保存日志…', state='stopping')

    def reject(self):
        # Escape follows the same safe cleanup handshake as the window X.
        if self._allow_close:
            super().reject()
        else:
            self.close()
