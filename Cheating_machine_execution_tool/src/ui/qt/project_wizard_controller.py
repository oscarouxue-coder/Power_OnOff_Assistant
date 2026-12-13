"""Bind the local project wizard to one workspace request and project at a time."""
from PySide6.QtWidgets import QMessageBox

from .project_wizard import ProjectWizard


class ProjectWizardController:
    def __init__(self, workspace):
        self.workspace = workspace
        self.catalog_request = None
        page = workspace.window.templates_page
        page.catalog_requested.connect(self._catalog)
        page.reuse_requested.connect(self._reuse)
        page.source_action.connect(self._source)
        self.dialog = None
        self.pending = None
        self.token = ''
        self.final_save = False
        self.loaded_revision = ''

    def _catalog(self):
        if self.workspace.ready and not self.workspace.closing and self.catalog_request is None:
            self.catalog_request = self.workspace.submit('wizard_draft_presets')

    def _source(self, key, action):
        workspace = self.workspace
        workspace.window.select_project(key)
        if workspace.window.selected_project != key:
            return
        if action == 'duplicate':
            if workspace.duplicate_action.isEnabled():
                workspace.duplicate_project()
            else:
                workspace._feedback(key, '无法另存，请先结束任务并关闭配置窗口')
        elif action == 'preset':
            self.open(workspace._current(), save_model=True)

    def _reuse(self, preset):
        self.open(preset=preset)

    @staticmethod
    def _apply(dialog, preset):
        if preset not in dialog.presets or dialog.busy:
            dialog.feedback.setText('模板已变化或向导正忙，请重新核对模板版本', state='warning')
            return
        dialog.pages.setCurrentIndex(0)
        dialog.preset_choice.setCurrentIndex(dialog.presets.index(preset) + 1)
        dialog._apply_preset()

    def _send(self, operation, *args):
        dialog = self.dialog
        if not dialog or self.pending is not None or self.workspace.closing:
            return
        request = self.workspace.submit(operation, *args)
        if request is None:
            dialog.feedback.setText(self.workspace.window.statusBar().currentMessage(),
                                    state=self.workspace.window.statusBar().feedback.state)
            return
        self.pending = request
        dialog.set_busy(True)

    def open(self, project=None, *, preset=None, save_model=False):
        if not self.workspace.ready or self.workspace.closing:
            return
        identifier = project.project_id if project else ''
        if self.dialog is not None:
            if self.dialog.project_id == identifier:
                self.dialog.showNormal()
                self.dialog.raise_()
                if preset:
                    self._apply(self.dialog, preset)
                if save_model:
                    self._save_preset()
                return
            if not self.dialog.close():
                return
        self.token = ''
        self.loaded_revision = ''
        dialog = self.dialog = ProjectWizard(self.workspace.window, project_id=identifier,
                                              name=project.name if project else '')
        dialog.finished.connect(lambda _result: self._closed(dialog))
        dialog.draft_requested.connect(lambda: self._save(False))
        dialog.commit_requested.connect(lambda: self._save(True))
        if identifier:
            dialog.project_menu.aboutToShow.connect(self._update_preset_action)
            dialog.save_preset_action.triggered.connect(self._save_preset)
        if not identifier:
            dialog.validate_requested.connect(lambda step, profile, values:
                self._send('wizard_draft_validate', step, profile, values))
            dialog.environment.resources_requested.connect(self.workspace.refresh_resources)
            inventory, leases = self.workspace.adapter.device_inventory_snapshot()
            dialog.environment.finish_resources(dict(adapters=[row.alias for row in inventory.adapters],
                ports=inventory.ports, errors=[]))
            dialog.environment.set_power_claims(leases.entries)
        dialog.requested_preset = preset
        dialog.save_model = save_model
        dialog.show()
        if identifier:
            self._send('wizard_profile_get', identifier)
        else:
            self._send('wizard_draft_get')

    def _closed(self, dialog):
        if self.dialog is dialog:
            self.dialog = None
            self.final_save = False
        dialog.deleteLater()

    def _save(self, final):
        dialog = self.dialog
        self.final_save = final
        if dialog.project_id:
            self._send('wizard_profile_save', dialog.project_id, dialog.profile(), self.token,
                       None, final)
        elif final:
            try:
                settings = dialog.chosen_test_settings()
            except (KeyError, ValueError, TypeError) as error:
                dialog.pages.setCurrentIndex(2)
                dialog.feedback.show_required('请核对测试配置或跳过此步：' + str(error))
                return
            self._send('wizard_create', dialog.directory.text().strip(), dialog.name.text().strip(),
                       dialog.effective_profile(), self.token, dialog.chosen_environment(), settings,
                       dict(dialog.applied_steps.get(dialog.test_type.currentData(), {})))
        else:
            self._send('wizard_draft_save', dialog.draft(), self.token)

    def _preset_problem(self):
        dialog = self.dialog
        if not dialog or not dialog.project_id or self.workspace.closing or dialog.busy:
            return '项目正忙'
        project = next((p for p in self.workspace.window.projects if p.project_id == dialog.project_id), None)
        if dialog.preset_error.text():
            return dialog.preset_error.text()
        if not project or not project.saved_revision or self.loaded_revision != project.saved_revision:
            return '请重新打开向导核对当前保存版本'
        if project.dirty or dialog.has_unsaved_inputs():
            return '请先保存项目与向导中的修改'
        if not dialog.model.text().strip() or not dialog.test_type.currentData():
            return '请先保存产品型号和测试类型'
        return ''

    def _update_preset_action(self):
        action = self.dialog.save_preset_action
        problem = self._preset_problem()
        action.setEnabled(not problem)
        action.setToolTip(problem or '使用当前项目保存版本中的测试计划')

    def _save_preset(self):
        dialog = self.dialog
        problem = self._preset_problem()
        if problem:
            if dialog:
                dialog.feedback.setText(problem, state='warning')
            return
        model, kind = dialog.model.text().strip(), dialog.test_type.currentData()
        version = next((p['version'] for p in dialog.presets
                        if p['model'].casefold() == model.casefold() and p['test_type'] == kind), 0)
        buttons = QMessageBox.StandardButton
        detail = f'更新已有型号模板（当前版本 {version}）' if version else '创建型号模板'
        answer = QMessageBox.question(dialog, '保存为型号模板',
            f'{detail}「{model} · {dialog.test_type.currentText()}」？\n将提取专属测试计划。',
            buttons.Yes | buttons.No, buttons.No)
        if answer == buttons.Yes:
            self._send('wizard_preset_save', dialog.project_id, self.loaded_revision, version)

    def handle_result(self, result):
        if self.catalog_request is not None and result.identifier == self.catalog_request:
            self.catalog_request = None
            payload = result.payload or {}
            self.workspace.window.templates_page.set_presets(payload.get('presets', ()),
                                                            result.error or payload.get('preset_error', ''))
            return True
        dialog = self.dialog
        if dialog is None or result.identifier != self.pending:
            return False
        self.pending = None
        dialog.set_busy(False)
        if result.error:
            self.final_save = False
            if result.operation == 'wizard_draft_validate' and result.review:
                editor = dialog.environment if dialog.pages.currentIndex() == 1 else dialog.power_editor
                dialog.feedback.show_review(result.error, (lambda: editor.focus_review(result.review)) if editor else None, required=True)
            else:
                self.workspace.blocker_review.inline(dialog, result, dialog.project_id)
            if result.operation == 'wizard_profile_get':
                self.workspace.blocker_review.finish(dialog.project_id, 'wizard', None)
            return True
        operation = result.operation
        payload = result.payload
        if operation in ('wizard_draft_get', 'wizard_profile_get'):
            dialog.platform.clear()
            dialog.platform.addItems(payload.get('platforms', ['openWRT']))
            dialog.platform.setCurrentIndex(-1)
        if operation in ('wizard_draft_get', 'wizard_profile_get', 'wizard_preset_save'):
            dialog.set_presets(payload.get('presets', ()))
            error = payload.get('preset_error', '')
            dialog.preset_error.setText(error, state='error')
            dialog.preset_error.setVisible(bool(error))
        if operation in ('wizard_draft_get', 'wizard_draft_save'):
            self.token = payload['token']
            if operation == 'wizard_draft_get':
                dialog.set_power_cycles(payload.get('power_cycles'))
                dialog.set_test_defaults(payload.get('test_defaults'), payload.get('test_defaults_error', ''))
                if payload['draft']:
                    dialog.blank.show()
                    try:
                        old_destination = dialog.load(payload['draft'])
                    except (ValueError, TypeError, KeyError, AttributeError):
                        dialog.load({})
                        dialog.feedback.setText('向导草稿格式无法读取，可从空白开始', state='error')
                        dialog.pages.setEnabled(False)
                        dialog.forward.setEnabled(False)
                        dialog.save_draft.setEnabled(False)
                    else:
                        if old_destination:
                            dialog.feedback.show_required('已恢复旧版草稿，请重新选择「保存到」的父目录')
                        else:
                            dialog.feedback.setText('已恢复向导草稿', state='completed')
                else:
                    dialog.remember()
                if dialog.requested_preset and dialog.pages.isEnabled():
                    self._apply(dialog, dialog.requested_preset)
                    dialog.requested_preset = None
            else:
                dialog.remember()
                dialog.feedback.setText('向导草稿已保存', state='completed')
        elif operation == 'wizard_draft_validate':
            dialog.finish_optional_step(True)
        elif operation in ('wizard_profile_get', 'wizard_profile_save'):
            self.token = payload['token']
            if operation == 'wizard_profile_get':
                dialog.load_current(payload)
                project = next((p for p in self.workspace.window.projects if p.project_id == dialog.project_id), None)
                self.loaded_revision = payload.get('saved_revision', project.saved_revision if project else '')
                if payload['profile']:
                    if project is not None and project.dirty:
                        dialog.feedback.setText('已载入项目草稿，请确认设置后保存为正式版本', state='warning')
                self.workspace.blocker_review.finish(dialog.project_id, 'wizard', dialog)
            else:
                dialog.remember()
                if self.final_save:
                    self.final_save = False
                    self.workspace._recent_projects = payload.get('recent_projects', self.workspace._recent_projects)
                    dialog.accept()
                    self.workspace.window.statusBar().showMessage('项目设置已保存', 5000, state='completed')
                else:
                    dialog.feedback.setText('项目草稿已保存，正式版本尚未更新', state='completed')
        elif operation == 'wizard_create':
            dialog.remember()
            dialog.accept()
            self.workspace._recent_projects = payload
            window = self.workspace.window
            window.select_project(result.project_id)
        elif operation == 'wizard_preset_save':
            self.workspace.window.templates_page.set_presets(payload['presets'])
            dialog.feedback.setText('已保存型号模板', state='completed')
        if operation == 'wizard_profile_get' and dialog.save_model:
            dialog.save_model = False
            self._save_preset()
        return True

    def prune(self, opened):
        dialog = self.dialog
        if dialog and dialog.project_id and dialog.project_id not in opened and not dialog.busy:
            dialog.accept()
