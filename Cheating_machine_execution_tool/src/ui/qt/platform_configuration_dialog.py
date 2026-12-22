"""Local credential editor for DingTalk and Feishu."""
from html import escape
from time import monotonic

from PySide6.QtCore import QPoint, QTimer, Qt, Signal
from PySide6.QtWidgets import (QApplication, QDialog, QFormLayout, QHBoxLayout, QLineEdit, QMenu,
                               QMessageBox, QToolTip, QVBoxLayout)

from src.services.qt_imported_connections import PLATFORM_NAMES
from src.services.qt_platform_configuration import FIELDS
from src.ui.qt.blocker_review import ReviewFeedback
from src.ui.qt.showcase_components import ElidedCaption, ModuleHeader, configure_password_field
from src.ui.qt.theme import button, card


FIELD_LABELS = {
    'client_id': 'Client ID / AppKey', 'client_secret': 'Client Secret（留空保留）',
    'robot_code': 'Robot Code', 'webhook': '群 Webhook', 'secret': '群 Webhook 加签密钥',
    'ai_card_template_id': 'AI 卡片模板 ID', 'app_id': 'App ID', 'app_secret': 'App Secret（留空保留）',
}


class _BindingFeedback(ReviewFeedback):
    copy_requested = Signal(str, QPoint)

    def __init__(self):
        super().__init__(role='muted')
        self._copy_text = ''
        self._pressed = False

    def setText(self, text, *, state='info', copy_text=''):
        if self._copy_text and copy_text != self._copy_text and QToolTip.text() == self.toolTip():
            QToolTip.hideText()
        super().setText(text, state=state)
        if copy_text == self._copy_text:
            return
        self._pressed = False
        self._copy_text = copy_text
        if copy_text:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(f'{text}\n点击复制绑定消息')
        else:
            self.unsetCursor()
            self.setToolTip(text)

    def mousePressEvent(self, event):
        if self._copy_text and event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._pressed and event.button() == Qt.MouseButton.LeftButton:
            self._pressed = False
            if self.rect().contains(event.position().toPoint()):
                self.copy_requested.emit(self._copy_text, event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseReleaseEvent(event)


class PlatformConfigurationDialog(QDialog):
    def __init__(self, workspace, project, kind):
        super().__init__(workspace.window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setModal(True)
        self.workspace, self.project_id, self.kind = workspace, project.project_id if project else '', kind
        self.setWindowTitle(f'{PLATFORM_NAMES[kind]}应用配置 · {project.name if project else "本工作台"}')
        self.request = None
        self.view = None
        self.binding = None
        self.trial_busy = False
        self.close_after_cancel = False
        self._refresh_id = None
        self._closing_since = None
        self._closing_receipt = None
        self._slow_close = False
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.poll)
        self.finished.connect(self._stop_polling)
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'settings'))
        panel = card()
        form = QFormLayout(panel)
        self.fields = {}
        for key in FIELDS[kind]:
            field = QLineEdit()
            if key in ('client_secret', 'webhook', 'secret', 'app_secret'):
                configure_password_field(field)
            self.fields[key] = field
            form.addRow(FIELD_LABELS[key], field)
        layout.addWidget(panel)
        self.connection = ElidedCaption()
        self.connection.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.connection)
        self.feedback = _BindingFeedback()
        self.feedback.copy_requested.connect(self._copy_binding)
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        actions.addStretch()
        self.save_button = button('保存应用配置', self.save, 'primary')
        actions.addWidget(self.save_button)
        self.bind_button = button('开始绑定群…', self.change_binding)
        actions.addWidget(self.bind_button)
        self.more = button('更多操作')
        menu = QMenu(self.more)
        self.peer_check = menu.addAction('检查连接', lambda: self._binding_request('platform_peer_check'))
        self.peer_edit = menu.addAction('测试电脑与项目路由…', lambda: self._binding_request('platform_peer_edit'))
        self.peer_editor = None
        self.cancel_binding_action = menu.addAction('取消当前绑定', self.cancel_binding)
        self.trial_action = menu.addAction('发送飞书测试消息…', self.start_trial)
        self.trial_action.setVisible(kind == 'feishu')
        self.network_action = menu.addAction('通知网络设置…', self.open_notification_network)
        self.network_action.setVisible(kind == 'feishu')
        self.network_editor = None
        self.notify_action = menu.addAction('启用飞书挂测通知…', self.change_notifications)
        self.notify_action.setVisible(kind == 'feishu')
        self.direct_actions = {}
        for channel, title in (('group', '群聊直连'), ('p2p', '单聊直连')):
            if channel == 'group' or kind == 'feishu':
                action = menu.addAction(title, lambda checked=False, mode=channel: self.change_direct(mode))
                self.direct_actions[channel] = (action, title)
        self.more.setMenu(menu)
        actions.addWidget(self.more)
        self.close_button = button('关闭', self.close)
        actions.addWidget(self.close_button)
        layout.addLayout(actions)
        self.resize(560, self.sizeHint().height())
        for field in self.fields.values():
            field.textChanged.connect(self._sync)
        self.request = workspace.submit('platform_configuration_open', self.project_id, self.kind)
        self._sync()

    def _sync(self):
        settling = self.request is not None or self.trial_busy or self.network_editor is not None
        editable = not settling and self.view is not None and not self.view['blocked'] and not self.binding
        for field in self.fields.values():
            field.setEnabled(editable)
        self.save_button.setEnabled(editable)
        peer_available = not settling and self.binding is None and self.view is not None
        self.peer_check.setEnabled(peer_available)
        self.peer_edit.setEnabled(peer_available and self.view['values'] == self._values())
        self.network_action.setEnabled(self.kind == 'feishu' and peer_available)
        changed = self.view is not None and self.view['values'] != self._values()
        self.bind_button.setText('确认群绑定…' if self.binding and self.binding['candidate'] else '开始绑定群…')
        self.bind_button.setEnabled(not settling and (bool(self.binding['candidate']) if self.binding else editable and not changed))
        reason = self.view['blocked'] if self.view else '正在读取配置。'
        if self._slow_close:
            reason = '连接尚未关闭，请检查连接状态。'
        if self.binding:
            reason = '请先结束当前群绑定。'
        elif settling:
            reason = '请等待当前操作完成。'
        self.save_button.setToolTip('' if editable else reason)
        if self.binding and not self.binding['candidate']:
            reason = '正在等待目标群发送绑定消息。'
        elif changed and not reason:
            reason = '请先保存应用配置。'
        self.bind_button.setToolTip('' if self.bind_button.isEnabled() else reason)
        self.cancel_binding_action.setEnabled(not settling and self.binding is not None)
        self.trial_action.setEnabled(not settling and self.binding is None and self.view is not None
                                     and self.view['trial'] is not None)

        for channel, (action, title) in self.direct_actions.items():
            enabled = bool(self.view and self.view['direct'][channel])
            action.setText(('停用' if enabled else '启用') + title + '…')
            action.setEnabled(not settling and self.binding is None and self.view is not None
                              and not self.view['mode_blocked'] and not changed)
        notify_enabled = bool(self.view and self.view['notifications_enabled'])
        self.notify_action.setText('停用飞书挂测通知…' if notify_enabled else '启用飞书挂测通知…')
        self.notify_action.setEnabled(not settling and self.binding is None and self.view is not None
                                      and (notify_enabled or self.view['trial'] is not None))
        if self._closing_since is not None and not settling and not self.binding and self.peer_editor is None:
            if not self.timer.isActive():
                self.timer.start(2000 if self._slow_close else 500)

    def _values(self):
        return {key: field.text() for key, field in self.fields.items()}

    def _copy_binding(self, command, position):
        try:
            clipboard = QApplication.clipboard()
            clipboard.setText(command)
            copied = clipboard.text() == command
        except (OSError, RuntimeError):
            copied = False
        message = '✓ 已复制绑定消息' if copied else '复制失败，请重试'
        QToolTip.showText(position, message, self.feedback, self.feedback.rect(), 1500)
        self.workspace.adapter.record_binding_copy(self.project_id, PLATFORM_NAMES[self.kind], copied)

    def save(self):
        if not self.save_button.isEnabled():
            return
        message = ('保存后仍保持停用。钉钉配置会同时更新本项目草稿里的通知 Webhook 和签名密钥。是否保存？'
                   if self.kind == 'dingtalk' else '保存后仍保持停用。更换凭据会清除旧群绑定。是否保存？')
        choice = QMessageBox.question(self, '保存应用配置', message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if choice == QMessageBox.StandardButton.Yes:
            self.request = self.workspace.submit('platform_configuration_save', self.project_id, self.kind,
                                                  self.view['revision'], self._values())
            self._sync()

    def _binding_request(self, operation, *arguments):
        if self.request is None:
            if self._closing_since is not None:
                # The explicit action owns its receipt and supersedes any in-flight status read.
                self._refresh_id = None
                if operation != 'platform_peer_edit':
                    self._closing_receipt = None
                self.timer.stop()
                self.timer.setInterval(500)
            self.request = self.workspace.submit(operation, self.project_id, self.kind, *arguments)
            self._sync()

    def change_binding(self):
        if not self.bind_button.isEnabled():
            return
        if self.binding is None:
            self._binding_request('platform_binding_start', self.view['revision'])
            return
        candidate = self.binding['candidate']
        self.timer.stop()
        try:
            choice = QMessageBox.question(self, '确认群绑定',
                f'群：{candidate["name"]}\n群 ID：{candidate["group"]}\n是否绑定到此群？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        finally:
            self.timer.start()
        if choice == QMessageBox.StandardButton.Yes:
            self._binding_request('platform_binding_confirm', candidate)

    def poll(self):
        if self.binding is not None:
            self._binding_request('platform_binding_state')
        elif self.trial_busy:
            self._binding_request('platform_trial_state')
        elif self._closing_since is not None and self.request is None and self.peer_editor is None and self.network_editor is None:
            if not self._slow_close and monotonic() - self._closing_since >= 15:
                self._slow_close = True
                self.timer.setInterval(2000)
                self._log_close('等待连接关闭已超过 15 秒，将继续检查。', 'WARN')
                self._show_status(self.view, self._closing_receipt)
                self._sync()
            if self._refresh_id is None:
                self._refresh_id = self.workspace.submit('platform_close_state', self.project_id, self.kind)

    def _stop_polling(self):
        self.timer.stop()
        self.timer.setInterval(500)
        self._refresh_id = None
        self._closing_since = None
        self._slow_close = False

    def _log_close(self, message, level='INFO'):
        self.workspace.adapter.record_platform_close(self.project_id, PLATFORM_NAMES[self.kind], message, level)

    def _refresh_result(self, result):
        self._refresh_id = None
        view = result.payload
        if view is None and not result.error:
            return
        if result.error or view['revision'] != self.view['revision']:
            self._stop_polling()
            reason = result.error or '应用配置已变化，请重新打开窗口核对。'
            self.view = dict(self.view, blocked=reason, closing=False)
            self._log_close('连接状态刷新失败，请重新打开窗口核对。', 'ERROR')
            if self._closing_receipt is not None:
                self.feedback.setText(reason, state='error' if result.error else 'warning')
        else:
            # Never populate fields or advance the saved revision on a background read.
            self._show_status(view, self._closing_receipt)
        self._sync()

    def _track_close(self, view, operation):
        if view.get('closing'):
            if self._closing_since is None:
                self._closing_since = monotonic()
                self._log_close('正在等待连接关闭。')
            self._closing_receipt = operation
        elif self._closing_since is not None:
            self._stop_polling()
            self._log_close('连接状态已刷新。' if view['blocked'] else '连接已关闭，已恢复配置编辑。')

    def _show_status(self, view, operation):
        self.view = view
        self._track_close(view, operation)
        connection = view.get('connection', '')
        if operation is None and self._slow_close:
            connection = '连接尚未关闭，请检查连接状态。' + connection
        self.connection.setText(connection)
        self.connection.setToolTip('<qt>' + escape(connection) + '</qt>')
        if operation is None:
            return
        if view['mode_blocked']:
            self.feedback.setText(view['blocked'], state='warning' if self.project_id else 'info')
            return
        receipt = {'platform_peer_save': '测试电脑配置已保存，下次启动生效。',
                   'platform_configuration_save': '已保存。', 'platform_binding_cancel': '已取消群绑定。',
                   'platform_binding_state': '群绑定已结束或过期。', 'platform_binding_start': '群绑定已结束或过期。',
                   'platform_binding_confirm': '群绑定成功。'}.get(operation, '')
        if operation == 'platform_notifications_set':
            receipt = '挂测通知已启用。' if view['notifications_enabled'] else '挂测通知已停用。'
        elif operation == 'platform_direct_set':
            channel = self._direct_channel
            receipt = self.direct_actions[channel][1] + ('已启用。' if view['direct'][channel] else '已停用。')
        if self._slow_close:
            self.feedback.setText('连接尚未关闭，请检查连接状态。', state='warning')
        elif view.get('closing'):
            self.feedback.setText(receipt + view['blocked'], state='stopping')
        else:
            group = view['group']
            bound = view.get('bound', bool(group))
            details = '已绑定群' if bound else '尚未绑定群'
            if operation == 'platform_binding_confirm':
                receipt, details = '', '群绑定成功'
            if bound and group:
                details += '：' + group
            state = 'completed' if bound or receipt else 'info'
            if operation in ('platform_binding_cancel', 'platform_binding_state', 'platform_binding_start'):
                state = 'stopped'
            self.feedback.setText(receipt + details, state=state)

    def cancel_binding(self):
        if self.binding is not None and self.request is None:
            self.feedback.setText('正在取消群绑定…', state='running')
            self._binding_request('platform_binding_cancel')

    def start_trial(self):
        if not self.trial_action.isEnabled():
            return
        trial = self.view['trial']
        answer = QMessageBox.question(self, '发送飞书测试消息',
            f'消息项目名：{trial["project"]}\n群 ID：{trial["group"]}\n是否发送一条测试消息？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self._binding_request('platform_trial_start', self.view['revision'], trial)

    def open_notification_network(self):
        if self.network_action.isEnabled():
            self.feedback.setText('正在读取飞书通知网络设置…', state='running')
            self._binding_request('platform_notification_network_open')

    def _save_notification_network(self, revision, mode, guid):
        self._binding_request('platform_notification_network_save', revision, mode, guid)

    def _network_finished(self, result):
        self.network_editor.deleteLater()
        self.network_editor = None
        if result != QDialog.DialogCode.Accepted:
            self.feedback.setText('已取消修改飞书通知网络设置。', state='stopped')
        self._sync()

    def change_direct(self, channel):
        action, title = self.direct_actions[channel]
        if not action.isEnabled():
            return
        enable = not self.view['direct'][channel]
        if enable:
            audience = ('绑定群中的成员' if channel == 'group' else '本飞书应用可用范围内的企业成员')
            permission = ('新会话默认完全访问，当前范围内会跳过常规逐项批准。' if self.kind == 'feishu' else
                          '新会话默认帮我批准，危险操作须具体批准。')
            text = (f'{audience}将可向机器人请求当前已授权项目的 AI 排障。{permission}'
                    '回复将发回原聊天，资源占用和停止保护继续生效。是否启用？')
        else:
            text = '停止此类型的新消息和排障会话，已独立准入的业务继续按原流程运行。是否停用？'
        answer = QMessageBox.question(self, title, text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self._direct_channel = channel
            self._binding_request('platform_direct_set', self.view['revision'], channel, enable)

    def change_notifications(self):
        if not self.notify_action.isEnabled():
            return
        enabled = not self.view['notifications_enabled']
        target = self.view['trial']
        message = (f'挂测结果将发送到飞书群 {target["group"]}。是否启用？' if enabled
                   else '是否停用飞书自动挂测通知？')
        answer = QMessageBox.question(self, '飞书挂测通知', message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self._binding_request('platform_notifications_set', self.view['revision'], enabled)

    def handle_result(self, result):
        if self._refresh_id is not None and result.identifier == self._refresh_id:
            self._refresh_result(result)
            return
        if result.identifier != self.request:
            return
        self.request = None
        if result.error:
            if result.operation == 'platform_notification_network_save' and self.network_editor is not None:
                self.network_editor.save_error(result)
                return
            if result.operation == 'platform_peer_save' and self.peer_editor is not None:
                for feedback in (self.feedback, self.peer_editor.feedback):
                    feedback.show_result_error(result)
                self._sync()
                self.peer_editor.open()
                return
            if result.operation == 'platform_binding_state':
                self.timer.stop()
                self.binding = None
            if result.operation == 'platform_trial_state':
                self.trial_busy = False
                self.timer.stop()
            self.close_after_cancel = False
            self.workspace.blocker_review.inline(self, result, self.project_id)
            self._sync()
            return
        if result.operation == 'platform_notification_network_open':
            from src.ui.qt.feishu_notification_network_dialog import FeishuNotificationNetworkDialog
            self.network_editor = FeishuNotificationNetworkDialog(self, result.payload)
            self.network_editor.save_requested.connect(self._save_notification_network)
            self.network_editor.finished.connect(self._network_finished)
            self.network_editor.open()
            self._sync()
            return
        if result.operation == 'platform_notification_network_save':
            mode = self.network_editor.mode.currentText()
            self.network_editor.accept()
            self.feedback.setText(f"已保存飞书通知网络设置 · {mode} · 待补发 {result.payload['pending']} 条", state='completed')
            return
        if result.operation == 'platform_peer_edit':
            from src.ui.qt.peer_configuration_dialog import PeerConfigurationDialog
            self.peer_editor = PeerConfigurationDialog(self, self.kind, result.payload)
            self.peer_editor.finished.connect(self._peer_finished)
            self.peer_editor.open()
            return
        if result.operation == 'platform_peer_check':
            self.feedback.setText(result.payload)
            self._sync()
            return
        if result.operation == 'platform_peer_save':
            self.peer_editor.deleteLater()
            self.peer_editor = None
        if result.operation in ('platform_trial_start', 'platform_trial_state'):
            self.trial_busy = result.payload['busy']
            self.feedback.setText(result.payload['message'],
                                  state='running' if self.trial_busy else result.payload.get('state', 'info'))
            if self.trial_busy:
                self.timer.start()
            else:
                self.timer.stop()
            self._sync()
            return
        if result.operation in ('platform_binding_start', 'platform_binding_state'):
            state = result.payload
            self.binding = state if state['code'] else None
            if self.binding is None:
                self.timer.stop()
                if state.get('view'):
                    self._show_status(state['view'], result.operation)
                else:
                    self.feedback.setText('群绑定已结束或过期。', state='stopped')
            else:
                self.timer.start()
                if state['candidate']:
                    self.feedback.setText('已收到绑定申请，请核对群 ID。', state='warning')
                else:
                    command = '绑定 ' + state['code']
                    self.feedback.setText(f'请在目标群 @机器人发送：{command}（五分钟内有效）',
                                          state='waiting', copy_text=command)
            self._sync()
            return
        self.timer.stop()
        self.binding = None
        self._show_status(result.payload, result.operation)
        for key, value in self.view['values'].items():
            self.fields[key].setText(value)
        self._sync()
        if self.close_after_cancel:
            self.done(QDialog.DialogCode.Rejected)

    def _peer_finished(self, result):
        editor = self.peer_editor
        if result == QDialog.DialogCode.Accepted:
            self._binding_request('platform_peer_save', editor.view['revision'], editor.values())
        else:
            editor.deleteLater()
            self.peer_editor = None
            self._sync()

    def _can_close(self):
        if self.request is not None or self.trial_busy or self.network_editor is not None:
            return False
        if self.binding is not None:
            self.close_after_cancel = True
            self.cancel_binding()
            return False
        if self.view is None or self.view['values'] == self._values():
            return True
        return QMessageBox.question(self, '放弃未保存的修改', '是否放弃应用配置中的未保存输入？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def reject(self):
        if self._can_close():
            super().reject()

    def closeEvent(self, event):
        if self._can_close():
            self.done(QDialog.DialogCode.Rejected)
        else:
            event.ignore()
