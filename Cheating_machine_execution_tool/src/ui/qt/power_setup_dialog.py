"""Qt surface for the workspace's guided power-test preparation session."""
import json

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QInputDialog, QLineEdit, QMenu,
                               QMessageBox, QPlainTextEdit, QToolButton, QVBoxLayout)

from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.theme import button, label


class PowerSetupDialog(QDialog):
    def __init__(self, controller):
        super().__init__(controller.workspace.window)
        self.controller = controller
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle('Ai助手 · 开关机挂测准备')
        self.resize(820, 660)
        self.view = None
        self.pending = False
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'power-cycle', '开关机挂测准备'))
        self.prompt = label('', 'section')
        self.prompt.setWordWrap(True)
        layout.addWidget(self.prompt)
        self.material = QPlainTextEdit()
        self.material.setReadOnly(True)
        self.material.setAccessibleName('本批草稿、复核和实际回执')
        layout.addWidget(self.material, 1)
        self.status = FeedbackText()
        layout.addWidget(self.status)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText('输入本轮准备信息')
        self.input.returnPressed.connect(self.send)
        row.addWidget(self.input, 1)
        self.send_button = button('发送', self.send, 'primary')
        self.review_button = button('预览本步', lambda: controller.request('setup_review'))
        self.confirm_button = button('确认本步', self.confirm, 'primary')
        self.stop_button = button('安全停止', self.stop, 'danger')
        for control in (self.send_button, self.review_button, self.confirm_button, self.stop_button):
            row.addWidget(control)
        menu_button = button('更多操作')
        menu = QMenu(menu_button)
        menu.addAction('工作台 AI 模型连接', controller.workspace.model_settings.open_workspace)
        menu.addAction('环境配置', lambda: controller.open_editor('channels'))
        menu.addAction('测试配置', lambda: controller.open_editor('configuration'))
        menu.addAction('刷新网卡和串口候选', lambda: controller.workspace.submit('refresh_inventory', ''))
        menu.addAction('查看已保存配置及候选', lambda: controller.request('setup_read'))
        menu.addAction('修改参测范围或测试配置', self.revise)
        menu.addAction('重新准备失败步骤…', self.retry)
        menu.addAction('新建准备会话', self.reset)
        menu_button.setMenu(menu)
        row.addWidget(menu_button)
        layout.addLayout(row)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(1000)
        self.refresh()

    def refresh(self):
        view = self.view or {}
        review = view.get('review')
        ready = bool(self.view and not self.pending and not view.get('busy'))
        can_send = (ready and view['stage'] in ('project', 'environment', 'configuration', 'steps')
                    and not review and not (view['stage'] == 'steps' and view['committed'] and not view['editable_step']))
        self.input.setEnabled(can_send)
        self.send_button.setEnabled(can_send)
        self.review_button.setEnabled(ready and not review and view.get('stage') != 'running')
        self.confirm_button.setVisible(bool(review))
        self.confirm_button.setEnabled(ready and bool(review))
        self.stop_button.setVisible(bool(view.get('job')) and view.get('active', True))
        self.stop_button.setEnabled(ready)
        if not view:
            return
        self.prompt.setText(view['prompt'])
        materials = review['summary'] if review else self._format_material(view)
        if self.material.toPlainText() != materials:
            self.material.setPlainText(materials)

    @staticmethod
    def _format_material(view):
        if view.get('project_material') is not None:
            return view['project_material']
        if view.get('stage') == 'configuration':
            return view.get('known', '')
        draft = view['draft']
        if view.get('wiring') is not None:
            draft = view['wiring']
        steps = view['steps']
        return '\n\n'.join(item for item in (view.get('known', ''), draft if draft != '{}' else '',
                                                steps if steps != '[]' else '', view.get('events', '')) if item)

    def show_result(self, view):
        self.pending = False
        self.view = view
        self.status.setText(view.get('note', ''), state=view.get('note_state', 'info'))
        self.refresh()

    def send(self):
        if self.input.text().strip() and self.controller.request('setup_send', self.input.text()):
            self.input.clear()

    def poll(self):
        if self.view and not self.pending and (self.view['busy'] or (self.view['job'] and self.view['active']) or
                any(step.get('status') == 'running' for step in json.loads(self.view['steps']))):
            self.controller.request('setup_poll')

    def confirm(self):
        review = self.view['review']
        result = QMessageBox.question(self, '确认本步', '是否执行上方已核对的本步操作？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if result == QMessageBox.StandardButton.Yes:
            self.controller.request('setup_confirm', review['token'])
        else:
            self.controller.request('setup_cancel_review')

    def stop(self):
        result = QMessageBox.question(self, '安全停止', '是否请求停止本批挂测并等待原任务收尾？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if result == QMessageBox.StandardButton.Yes:
            self.controller.request('setup_stop')

    def retry(self):
        if not self.view or not self.view['id']:
            return
        options = [(index, step) for index, step in enumerate(json.loads(self.view['steps']))
                   if step.get('status') in ('failed', 'stopped', 'skipped')]
        if not options:
            self.status.setText('没有可重新准备的已失败步骤', state='warning')
            return
        names = [f"{index + 1}. {step['kind']} · {step['channels']}" for index, step in options]
        text, accepted = QInputDialog.getItem(self, '重新准备步骤', '请选择已核对的步骤', names, 0, False)
        if accepted:
            self.controller.request('setup_retry', options[names.index(text)][0])

    def revise(self):
        self.controller.request('setup_revise')

    def reset(self):
        answer = QMessageBox.question(self, '新建准备会话', '新会话将重新收集本批准备信息。是否继续？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            self.controller.request('setup_reset')


class PowerSetupController:
    def __init__(self, workspace):
        self.workspace = workspace
        self.dialog = None
        self.requests = {}
        for control in workspace.window.ai_chat_action.associatedObjects():
            if isinstance(control, QToolButton):
                menu = QMenu(control)
                menu.addAction('开关机挂测准备…', self.open_current)
                control.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                control.customContextMenuRequested.connect(lambda point, w=control, m=menu: m.popup(w.mapToGlobal(point)))

    def open_current(self):
        project = self.workspace._current()
        self.workspace.ai_chat.open_setup(project.project_id if project else '')

    def open(self, key='', initial='', from_workspace=False):
        if not self.workspace.ready or self.workspace.closing:
            return
        if self.dialog is None:
            self.dialog = PowerSetupDialog(self)
            self.dialog.finished.connect(self.closed)
            self._submit('setup_open', key, from_workspace)
        elif not self.dialog.pending and self.dialog.view and (
                from_workspace or key and key != self.dialog.view['project']):
            self._submit('setup_open', key, from_workspace)
        self.dialog.showNormal()
        self.dialog.raise_()
        if initial:
            self.dialog.input.setText(initial)

    def closed(self):
        self.dialog = None

    def request(self, operation, *args):
        if self.dialog is None or self.dialog.pending or self.dialog.view is None:
            return False
        return self._submit(operation, self.dialog.view['id'], *args)

    def _submit(self, operation, *args):
        identifier = self.workspace.submit(operation, *args)
        if identifier is None:
            return False
        self.requests[identifier] = self.dialog
        self.dialog.pending = True
        self.dialog.refresh()
        return True

    def handle_result(self, result):
        dialog = self.requests.pop(result.identifier, None)
        if dialog is None:
            return False
        if dialog is not self.dialog or self.workspace.closing:
            return True
        if result.error:
            # Approvals are consumed by the worker even if the operation fails.
            if result.operation == 'setup_confirm' and dialog.view:
                dialog.view = dict(dialog.view, review=None)
            dialog.pending = False
            dialog.status.show_result_error(result)
            dialog.refresh()
        else:
            dialog.show_result(result.payload)
        return True

    def open_editor(self, kind):
        view = self.dialog.view if self.dialog else None
        if view and view['project'] and self.workspace.window.selected_project != view['project']:
            self.workspace.window.select_project(view['project'])
        if view and view['project'] and self.workspace.window.selected_project == view['project']:
            self.workspace._open_editor(kind)
