"""Project details and test plan editor backed by workspace receipts."""
from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

from PySide6.QtCore import QRegularExpression, Qt, Signal
from PySide6.QtGui import (QColor, QRegularExpressionValidator, QTextBlockFormat, QTextCharFormat,
                           QTextCursor, QTextOption)
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout,
    QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QTextEdit, QScrollArea, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

from src.models.qt_configuration import ConfigurationDraft
from .configuration_dialog import ConfigurationDialog
from .wizard_configuration import environment_editor, environment_inputs, environment_summary, restore_environment
from src.models.project import wizard_project_destination
from src.models.project_profile import COLLECTORS, COLLECTOR_LABELS, FEED_COLLECTORS, TEST_TYPES
from .showcase_components import semantic_icon, test_type_symbol
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.blocker_review import FeedbackText, ReviewFeedback, focus_widget
from .theme import BRAND, button, label
from .window_placement import restore_placement


class ProjectWizard(QDialog):
    draft_requested = Signal()
    commit_requested = Signal()
    validate_requested = Signal(str, object, object)
    TITLES = ('项目与测试类型', '确认项目')
    REVIEW = 1

    def __init__(self, parent=None, *, project_id='', name=''):
        super().__init__(parent)
        self.project_id = project_id
        if not project_id:
            self.TITLES = ('项目与测试类型', '环境配置', '测试配置', '确认项目')
            self.REVIEW = 3
        self.applied_steps = {}
        self.environment_drafts = {}
        self.environment_kind = ''
        self.legacy_kind = ''
        self.power_editor = None
        self.test_defaults = None
        self.unloaded_power = None
        self.test_defaults_error = ''
        self.preset_cycles = None
        self.aging_base = {'target_hours': None, 'collectors': []}
        self.busy = False
        self.setWindowTitle('项目向导' if project_id else '新建项目')
        self.resize(810, 560)
        self.presets = ()
        self.plan_sources = {}
        self.from_draft = False
        self.duts = []
        self.environment_managed = False
        self.legacy_optional_steps = []
        self.legacy_environment = None
        self.power_cycles = None
        layout = QVBoxLayout(self)
        self.header = ModuleHeader(self, 'projects')
        header = self.header.actions
        if project_id:
            self.project_menu = QMenu(self)
            self.project_menu.setToolTipsVisible(True)
            self.save_preset_action = self.project_menu.addAction('保存为型号模板…')
            options = QToolButton()
            options.setText('项目操作')
            options.setMenu(self.project_menu)
            options.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            header.addWidget(options)
        layout.addWidget(self.header)
        self.steps = []
        if not project_id:
            steps = QHBoxLayout()
            steps.setSpacing(4)
            for index, title in enumerate(('项目信息', '环境配置', '测试配置', '确认项目')):
                step = button(title, lambda checked=False, page=index: self._return_to(page), 'link')
                self.steps.append(step)
                steps.addWidget(step, 1)
            layout.addLayout(steps)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        page = QWidget()
        form = QFormLayout(page)
        self.test_type = QComboBox()
        self.test_type.addItem('请选择测试类型', '')
        for key, title in TEST_TYPES.items():
            self.test_type.addItem(title, key)
            symbol = test_type_symbol(key)
            if symbol:
                self.test_type.setItemIcon(self.test_type.count() - 1, semantic_icon(symbol))
        self.name = QLineEdit(name)
        self.name.setReadOnly(bool(project_id))
        self.directory = QLineEdit()
        form.addRow('测试类型', self.test_type)
        form.addRow('项目名称', self.name)
        if not project_id:
            destination = QHBoxLayout()
            self.directory.setAccessibleName('保存到')
            destination.addWidget(self.directory)
            destination.addWidget(button('选择文件夹…', self._browse))
            form.addRow('保存到', destination)
            self.final_path = QPlainTextEdit()
            self.final_path.setReadOnly(True)
            self.final_path.setTabChangesFocus(True)
            self.final_path.setFixedHeight(60)
            self.final_path.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            self.final_path.setAccessibleName('最终路径')
            form.addRow('最终路径', self.final_path)
            self.name.textChanged.connect(self._update_destination_preview)
            self.name.textChanged.connect(self._sync_project_name)
            self.directory.textChanged.connect(self._update_destination_preview)
        self.model = QLineEdit()
        self.platform = QComboBox()
        self.platform.setEditable(True)
        self.platform.setAccessibleName('软件平台（必填）')
        self.platform.lineEdit().setMaxLength(100)
        self.platform.addItem('openWRT')
        self.platform.setCurrentIndex(-1)
        self.version = QLineEdit()
        self.requirements = QPlainTextEdit()
        form.addRow('产品型号', self.model)
        if not project_id:
            presets = QHBoxLayout()
            self.preset_choice = QComboBox()
            self.preset_choice.setAccessibleName('已保存的型号模板及版本')
            self.apply_preset = button('应用模板', self._apply_preset)
            self.preset_choice.currentIndexChanged.connect(
                lambda index: self.apply_preset.setEnabled(index > 0))
            presets.addWidget(self.preset_choice, 1)
            presets.addWidget(self.apply_preset)
            form.addRow('型号模板', presets)
            self.set_presets(())
        form.addRow('软件平台 *', self.platform)
        form.addRow('软件版本', self.version)
        form.addRow('测试要求', self.requirements)
        self.hours = self._number()
        self.type_settings = QStackedWidget()
        power = QWidget()
        self.power_layout = QVBoxLayout(power)
        if project_id:
            self.cycles = QLineEdit()
            self.cycles.setReadOnly(True)
            self.cycles.setPlaceholderText('在测试项配置中设置')
            summary = QFormLayout()
            summary.addRow('测试循环次数', self.cycles)
            self.power_layout.addLayout(summary)
        aging = QWidget()
        aging_layout = QVBoxLayout(aging)
        duration = QFormLayout()
        duration.addRow('目标时长（小时）', self.hours)
        aging_layout.addLayout(duration)
        self.collectors = {}
        self.collector_sources = {}
        checks = QGridLayout()
        for i, key in enumerate(COLLECTORS):
            title = COLLECTOR_LABELS[key]
            widget = self.collectors[key] = QCheckBox(title)
            row, pair = divmod(i, 2)
            checks.addWidget(widget, row, pair * 2)
            if key == 'dut_presence':
                source = label('现场采集', 'muted')
                source.setAccessibleName(title + '的记录来源：现场采集')
                source.setToolTip('由现场接口提供设备在线与启动证据')
            elif key in FEED_COLLECTORS:
                source = self.collector_sources[key] = QComboBox()
                source.setAccessibleName(title + '的记录来源')
                source.addItem('人工记录', 'manual')
                source.addItem('现场采集', 'feed')
                source.setEnabled(False)
                widget.toggled.connect(lambda enabled, box=source: self._set_source_enabled(box, enabled))
            else:
                source = label('绑定网卡 Ping', 'muted')
            checks.addWidget(source, row, pair * 2 + 1)
        aging_layout.addLayout(checks)
        self.type_settings.addWidget(power)
        self.type_settings.addWidget(aging)
        self.pages.addWidget(self._scrollable_page(page))
        if project_id:
            form.addRow(self.type_settings)
        else:
            self.environment = environment_editor(self)
            self.pages.addWidget(self.environment)
            self.pages.addWidget(self._scrollable_page(self.type_settings))
            self.power_message = FeedbackText()
            self.power_layout.addWidget(self.power_message)
        self.review = QTextEdit()
        self.review.document().setDocumentMargin(14)
        self.review.setAcceptRichText(False)
        self.review.setReadOnly(True)
        self.review.setAccessibleName('创建或保存前核对')
        self.pages.addWidget(self.review)
        self.feedback = ReviewFeedback(role='muted')
        layout.addWidget(self.feedback)
        self.preset_error = FeedbackText()
        self.preset_error.hide()
        layout.addWidget(self.preset_error)
        actions = QHBoxLayout()
        self.save_draft = button('保存草稿', self.draft_requested.emit)
        self.blank = button('从空白开始', self._blank)
        self.blank.hide()
        self.back = button('上一步', self._back)
        self.skip = button('跳过', lambda: self.finish_optional_step(False))
        self.forward = button('下一步', self._next, 'primary')
        self.close_button = button('关闭', self.reject)
        actions.addWidget(self.save_draft)
        actions.addWidget(self.blank)
        actions.addStretch()
        for control in (self.back, self.skip, self.forward, self.close_button):
            actions.addWidget(control)
        layout.addLayout(actions)
        self.test_type.currentIndexChanged.connect(self._type_changed)
        self.pages.currentChanged.connect(self._page_changed)
        self._type_changed()
        self._page_changed()
        self.remember()
        restore_placement(self, None, reference_window=parent)

    @staticmethod
    def _scrollable_page(widget):
        page = QScrollArea()
        page.setFrameShape(QScrollArea.Shape.NoFrame)
        page.setWidgetResizable(True)
        widget.setProperty('moduleSurface', True)
        page.setWidget(widget)
        return page

    @staticmethod
    def _number():
        result = QLineEdit()
        result.setPlaceholderText('未填写')
        result.setValidator(QRegularExpressionValidator(QRegularExpression('[0-9]+'), result))
        return result

    @staticmethod
    def _quantity(field):
        text = field.text().strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            # Preserve invalid unfinished input in a draft. Publishing validates the profile.
            return text

    def _browse(self):
        value = QFileDialog.getExistingDirectory(self, '选择保存位置', self.directory.text())
        if value:
            self.directory.setText(value)

    def _destination(self):
        return wizard_project_destination(self.directory.text().strip(), self.name.text(), self.test_type.currentData())

    def _update_destination_preview(self):
        path, placeholder = '', '—'
        if self.directory.text().strip() and self.name.text().strip() and self.test_type.currentData():
            try:
                path = str(self._destination())
            except ValueError as error:
                placeholder = str(error)
        self.final_path.setPlainText(path)
        self.final_path.setToolTip(path)
        self.final_path.setPlaceholderText(placeholder)

    def set_presets(self, presets):
        self.presets = tuple(presets)
        if self.project_id:
            return
        self.preset_choice.clear()
        self.preset_choice.addItem('请选择模板' if self.presets else '暂无型号模板')
        for preset in self.presets:
            title = f"{preset['model']} · {TEST_TYPES[preset['test_type']]} · 版本 {preset['version']}"
            self.preset_choice.addItem(title)
        self.preset_choice.setEnabled(bool(self.presets))
        self.apply_preset.setEnabled(False)

    def _apply_preset(self):
        index = self.preset_choice.currentIndex() - 1
        if self.busy or not 0 <= index < len(self.presets):
            return
        preset = self.presets[index]
        current = self.profile()
        changes_identity = ((current['test_type'] and current['test_type'] != preset['test_type']) or
                            (current['model'] and current['model'] != preset['model']))
        has_plan = current['test_type'] == 'service_aging' and any(current['type_config'].values())
        changes_plan = preset['test_type'] == 'service_aging' and current['type_config'] != preset['type_config']
        title = self.preset_choice.currentText()
        if changes_identity or (has_plan and changes_plan):
            buttons = QMessageBox.StandardButton
            answer = QMessageBox.question(self, '应用型号模板', f'使用「{title}」替换当前型号、类型和测试方案？',
                                          buttons.Yes | buttons.No, buttons.No)
            if answer != buttons.Yes:
                return
        self.plan_sources[preset['test_type']] = title
        self.test_type.setCurrentIndex(self.test_type.findData(preset['test_type']))
        self.model.setText(preset['model'])
        if preset['test_type'] == 'service_aging':
            self._load_plan(preset)
            self.aging_base = deepcopy(preset['type_config'])
        else:
            self.preset_cycles = preset['type_config'].get('target_cycles')
            if self.power_editor and self.preset_cycles is not None:
                self.power_editor.fields['runtime']['number_of_tests'].setText(str(self.preset_cycles))
        self.feedback.setText('已应用「' + title + '」，可继续修改或保存草稿', state='completed')

    def _type_changed(self):
        selected = self.test_type.currentData()
        aging = selected == 'service_aging'
        self.type_settings.setCurrentIndex(int(aging))
        if self.project_id:
            self.type_settings.setVisible(bool(selected))
        else:
            self._switch_environment(selected)
            self._update_destination_preview()

    @staticmethod
    def _set_source_enabled(source, enabled):
        source.setEnabled(enabled)
        if not enabled:
            source.setCurrentIndex(0)

    def profile(self):
        selected = self.test_type.currentData()
        if selected == 'service_aging':
            config = self._aging_config()
        else:
            config = dict(target_cycles=self.power_cycles)
        return dict(schema_version=1, test_type=selected, model=self.model.text().strip(),
                    software_platform=self.platform.currentText().strip(),
                    software_version=self.version.text().strip(), requirements=self.requirements.toPlainText().strip(),
                    duts=deepcopy(self.duts), optional_steps=list(self.legacy_optional_steps),
                    type_config=config, **({'environment_channels': True} if self.environment_managed else {}))

    def _aging_config(self):
        collectors = [key for key, box in self.collectors.items() if box.isChecked()]
        config = dict(target_hours=self._quantity(self.hours), collectors=collectors)
        feeds = [key for key in collectors if key == 'dut_presence' or
                 (key in self.collector_sources and self.collector_sources[key].currentData() == 'feed')]
        if feeds:
            config['feed_collectors'] = feeds
        return config

    def _switch_environment(self, kind):
        if self.environment_kind and self.environment.dirty:
            self.environment_drafts[self.environment_kind] = environment_inputs(self.environment)
        self.environment_kind = kind
        fallback = self.legacy_environment if kind == self.legacy_kind else None
        restore_environment(self.environment, kind, self.environment_drafts.get(kind, fallback), self.duts)

    def set_test_defaults(self, values, error=''):
        self.test_defaults = values
        self.test_defaults_error = error or '测试配置模板尚未载入'
        self.power_message.setText(self.test_defaults_error if values is None else '', state='error')
        self.power_message.setVisible(values is None)
        if values is None:
            return
        draft = ConfigurationDraft('', '', '', '', deepcopy(values))
        if self.power_editor is None:
            self.power_editor = ConfigurationDialog(draft, self.type_settings, embedded=True)
            self.power_layout.addWidget(self.power_editor, 1)
        else:
            self.power_editor.set_draft(draft)
        self._sync_project_name()
        self.power_editor.dirty = False

    def _sync_project_name(self):
        if self.power_editor:
            self.power_editor.fields['project_info']['project_name'].setText(self.name.text().strip())

    def _step_applied(self, key):
        return self.applied_steps.get(self.test_type.currentData(), {}).get(key, False)

    def chosen_environment(self):
        if self._step_applied('environment'):
            return environment_inputs(self.environment)
        if not self.legacy_kind or self.legacy_kind == self.test_type.currentData():
            return self.legacy_environment
        return None

    def chosen_test_settings(self):
        if self.test_type.currentData() != 'power_cycle':
            return None
        if self._step_applied('test_settings'):
            if self.power_editor is None:
                raise ValueError(self.test_defaults_error)
            return {'values': self.power_editor.capture()['values']}
        if self.preset_cycles is not None:
            return {'cycles': self.preset_cycles}
        return None

    def effective_profile(self):
        profile = self.profile()
        if profile['test_type'] == 'service_aging':
            if not self._step_applied('test_settings'):
                profile['type_config'] = deepcopy(self.aging_base)
        else:
            cycles = self.preset_cycles if self.preset_cycles is not None else self.power_cycles
            if self.power_editor and self._step_applied('test_settings'):
                cycles = self._quantity(self.power_editor.fields['runtime']['number_of_tests'])
            profile['type_config'] = {'target_cycles': cycles}
        return profile

    def draft(self):
        values = dict(name=self.name.text().strip(), parent_directory=self.directory.text().strip(),
                      profile=self.profile(), page=self.pages.currentIndex())
        if not self.project_id:
            environments = deepcopy(self.environment_drafts)
            if self.environment_kind and self.environment.dirty:
                environments[self.environment_kind] = environment_inputs(self.environment)
            values['configuration_steps'] = dict(applied=deepcopy(self.applied_steps), environments=environments,
                aging_base=deepcopy(self.aging_base), aging=self._aging_config(), preset_cycles=self.preset_cycles,
                legacy_kind=self.legacy_kind, power=self.power_editor.raw_values() if self.power_editor else deepcopy(self.unloaded_power))
        if self.legacy_environment is not None:
            values['environment'] = deepcopy(self.legacy_environment)
        return values

    def load(self, draft):
        self.plan_sources.clear()
        self.from_draft = bool(draft.get('configuration_steps') or draft.get('profile'))
        profile = draft.get('profile') or {}
        if not isinstance(profile, dict) or profile.get('schema_version', 1) != 1:
            raise ValueError('向导草稿档案格式或版本不受支持')
        legacy_destination = not self.project_id and 'directory' in draft and 'parent_directory' not in draft
        if not self.project_id:
            self.name.setText(draft.get('name', ''))
            self.directory.setText(draft.get('parent_directory', ''))
        self.test_type.setCurrentIndex(max(0, self.test_type.findData(profile.get('test_type'))))
        self.model.setText(profile.get('model', ''))
        self.platform.setCurrentText(profile.get('software_platform', ''))
        self.version.setText(profile.get('software_version', ''))
        self.requirements.setPlainText(profile.get('requirements', ''))
        self.duts = deepcopy(profile.get('duts', []))
        for dut in self.duts:
            if not dut.get('dut_id'):
                dut['dut_id'] = str(uuid4())
        self.environment_managed = bool(profile.get('environment_channels'))
        self._load_plan(profile)
        self.legacy_optional_steps = list(profile.get('optional_steps', ()))
        self.legacy_environment = deepcopy(draft.get('environment'))
        index = int(draft.get('page', 0))
        page = self.REVIEW if not legacy_destination and index > 0 else 0
        if not self.project_id:
            kind = self.test_type.currentData()
            steps = draft.get('configuration_steps', {})
            self.applied_steps = deepcopy(steps.get('applied', {}))
            self.environment_drafts = deepcopy(steps.get('environments', {}))
            self.legacy_kind = steps.get('legacy_kind') or (kind if self.legacy_environment else '')
            self.environment_kind = ''
            self._switch_environment(kind)
            base = profile.get('type_config', {}) if kind == 'service_aging' else {}
            self.aging_base = deepcopy(steps.get('aging_base', base))
            self.preset_cycles = steps.get('preset_cycles')
            if 'aging' in steps:
                self._load_plan({'type_config': steps['aging']})
            self.unloaded_power = deepcopy(steps.get('power'))
            if self.test_defaults is not None:
                self.set_test_defaults(self.test_defaults)
                if steps.get('power') is not None:
                    recovered = replace(self.power_editor.draft, recovered_values=steps['power'])
                    self.power_editor.set_draft(recovered, restore=True)
                    self._sync_project_name()
            if steps and not legacy_destination:
                page = max(0, min(index, self.REVIEW))
        self.pages.setCurrentIndex(page)
        self._page_changed()
        self.remember()
        return legacy_destination

    def load_current(self, payload):
        self.set_power_cycles(payload.get('power_cycles'))
        self.load(dict(profile=payload['profile']))

    def set_power_cycles(self, cycles):
        self.power_cycles = cycles
        if self.project_id:
            self.cycles.setText('' if cycles is None else str(cycles))

    def _load_plan(self, profile):
        config = profile.get('type_config', {})
        self.hours.setText('' if config.get('target_hours') is None else str(config['target_hours']))
        for key, box in self.collectors.items():
            box.setChecked(key in config.get('collectors', ()))
        for key, source in self.collector_sources.items():
            chosen = self.collectors[key].isChecked() and key in config.get('feed_collectors', ())
            source.setCurrentIndex(source.findData('feed' if chosen else 'manual'))

    def remember(self):
        self._saved = self.draft()

    def has_unsaved_inputs(self):
        draft = self.draft()
        return any(value != self._saved.get(key) for key, value in draft.items() if key != 'page')

    def _blank(self):
        buttons = QMessageBox.StandardButton
        answer = QMessageBox.question(self, '从空白开始', '清空窗口中的输入？之前保存的向导草稿仍可在重新打开时恢复。',
                                      buttons.Yes | buttons.No, buttons.No)
        if answer == buttons.Yes:
            self.load({})
            self.set_busy(False)
            self.blank.hide()
            self.feedback.setText('已开始空白向导', state='info')

    def _return_to(self, page):
        # Backward navigation only. Forward still runs each original validation.
        if not self.busy and page < self.pages.currentIndex():
            self.feedback.clear()
            self.pages.setCurrentIndex(page)

    def _refresh_steps(self):
        page = self.pages.currentIndex()
        for index, step in enumerate(self.steps):
            title = ('项目信息', '环境配置', '测试配置', '确认项目')[index]
            done = index < page
            skipped = done and index in (1, 2) and not self._step_applied(('environment', 'test_settings')[index - 1])
            marker = '已跳过' if skipped else '✓' if done else str(index + 1)
            step.setText(f'{marker}  {title}')
            step.setAccessibleName(('修改' if done else '当前步骤' if index == page else '待填写') + title)
            step.setToolTip('返回修改' + title if done else title)
            step.setEnabled(done and not self.busy)
            step.setStyleSheet(f'color: {BRAND}; font-weight: 700; border-bottom: 2px solid {BRAND}'
                               if index == page else '')

    def _back(self):
        self.pages.setCurrentIndex(max(0, self.pages.currentIndex() - 1))
        self.feedback.clear()

    def _next(self):
        page = self.pages.currentIndex()
        if page in (0, self.REVIEW):
            if not self.test_type.currentData() or not self.name.text().strip():
                self.pages.setCurrentIndex(0)
                field = self.test_type if not self.test_type.currentData() else self.name
                self.feedback.show_review('请选择测试类型，并填写项目名称', lambda: focus_widget(field), required=True)
                return
            if not self.project_id:
                try:
                    self._destination()
                except ValueError as error:
                    self.pages.setCurrentIndex(0)
                    message = str(error) if self.directory.text().strip() else '请选择保存位置'
                    self.feedback.show_review(message, lambda: focus_widget(self.directory), required=True)
                    return
                if not self.platform.currentText().strip():
                    self.pages.setCurrentIndex(0)
                    self.feedback.show_review('请填写软件平台', lambda: focus_widget(self.platform), required=True)
                    return
        if not self.project_id and page in (1, 2):
            try:
                if page == 1:
                    key, values = 'environment', environment_inputs(self.environment)
                elif self.test_type.currentData() == 'power_cycle':
                    if self.power_editor is None:
                        raise ValueError(self.test_defaults_error)
                    key, values = 'test_settings', self.power_editor.capture()['values']
                else:
                    key, values = 'test_settings', None
                profile = self.profile()
                if page == 1:
                    # Test inputs are validated on their own optional page.
                    profile = dict(profile, type_config={})
                self.validate_requested.emit(key, profile, values)
            except ValueError as error:
                self.feedback.show_required(str(error))
            return
        if page == self.REVIEW:
            self.commit_requested.emit()
        else:
            self.feedback.clear()
            self.pages.setCurrentIndex(page + 1)

    def finish_optional_step(self, applied):
        page = self.pages.currentIndex()
        if self.busy or self.project_id or page not in (1, 2):
            return
        key = 'environment' if page == 1 else 'test_settings'
        self.applied_steps.setdefault(self.test_type.currentData(), {})[key] = applied
        self.feedback.clear()
        self.pages.setCurrentIndex(page + 1)

    def focus_review(self, target):
        if not self.project_id and target.field in ('environment', 'test_settings', 'hours', 'collectors'):
            self.pages.setCurrentIndex(1 if target.field == 'environment' else 2)
            if target.field in ('environment', 'test_settings'):
                return True
        else:
            self.pages.setCurrentIndex(0)
        if target.field == 'collectors':
            return focus_widget(next(iter(self.collectors.values()), None))
        return focus_widget(getattr(self, target.field, None))

    def _page_changed(self):
        page = self.pages.currentIndex()
        current = self.pages.currentWidget()
        if isinstance(current, QScrollArea):
            current.verticalScrollBar().setValue(0)
        self.header.set_caption(self.TITLES[page])
        self._refresh_steps()
        self.skip.setVisible(not self.project_id and page in (1, 2))
        self.skip.setEnabled(not self.busy)
        if not self.project_id and page == 2:
            self._sync_project_name()
        self.back.setEnabled(page != 0 and not self.busy)
        self.forward.setText(('保存项目设置' if self.project_id else '创建项目') if page == self.REVIEW else '下一步')
        self.forward.setEnabled(not self.busy)
        if page == self.REVIEW:
            p = self.profile() if self.project_id else self.effective_profile()
            lines = ['项目信息', '项目名称  ' + self.name.text(), '测试类型  ' + self.test_type.currentText()]
            if not self.project_id:
                lines.append('最终路径  ' + (self.final_path.toPlainText() or '请核对保存位置和项目名称'))
            lines.extend(('产品型号  ' + (p['model'] or '未填写'), '软件平台  ' + (p.get('software_platform') or '未填写'),
                          '软件版本  ' + (p['software_version'] or '未填写'),
                          '测试要求  ' + (p['requirements'] or '未填写')))
            headings = {0}
            if not self.project_id:
                env = self.chosen_environment()
                env_status = ('采用本页设置' if self._step_applied('environment') else
                              '已跳过，沿用旧草稿' if env is not None else '已跳过，沿用建项默认值')
                source = self.plan_sources.get(p['test_type'])
                fallback = '型号模板 ' + source if source else '已恢复的草稿方案' if self.from_draft else '建项默认值'
                test_status = '采用本页设置' if self._step_applied('test_settings') else '已跳过，沿用' + fallback
                headings.add(len(lines))
                lines.append(f'环境配置    ·    {env_status}')
                lines.extend(environment_summary(env, aging=p['test_type'] == 'service_aging'))
                headings.add(len(lines))
                lines.append(f'测试配置    ·    {test_status}')
            if p['test_type'] == 'power_cycle':
                cycles = p['type_config'].get('target_cycles')
                lines.append('测试循环次数  ' + (str(cycles) if cycles is not None else '请在测试项配置中设置'))
            else:
                lines.append('目标时长（小时）：' + str(p['type_config'].get('target_hours') or '未填写'))
                names = [COLLECTOR_LABELS[key] for key in p['type_config'].get('collectors', ())]
                lines.append('监测业务：' + ('、'.join(names) if names else '未选择'))
                feeds = p['type_config'].get('feed_collectors', ())
                if feeds:
                    lines.append('现场采集：' + '、'.join(COLLECTOR_LABELS[key] for key in feeds))
            if self.legacy_environment is not None and not self.project_id and self.chosen_environment() is self.legacy_environment:
                lines.append('将沿用旧草稿中的通道设置。创建后可在项目主界面的「环境配置」核对。')
            self._show_review(lines, headings)

    def _show_review(self, lines, headings):
        # Insert plain text only, including multi-line operator input and local paths.
        self.review.clear()
        cursor = self.review.textCursor()
        cursor.beginEditBlock()
        for index, text in enumerate(lines):
            heading = index in headings
            block = QTextBlockFormat()
            block.setTopMargin(12 if heading and index else 0)
            block.setBottomMargin(6 if heading else 3)
            block.setLeftMargin(0 if heading else 12)
            style = QTextCharFormat()
            if heading:
                style.setFontWeight(700)
                style.setForeground(QColor(BRAND))
            if index:
                cursor.insertBlock(block)
            else:
                cursor.setBlockFormat(block)
            cursor.insertText(text, style)
        cursor.endEditBlock()
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        self.review.setTextCursor(cursor)

    def set_busy(self, value):
        self.busy = value
        self._refresh_steps()
        self.pages.setEnabled(not value)
        self.save_draft.setEnabled(not value)
        self.blank.setEnabled(not value)
        self.close_button.setEnabled(not value)
        self._page_changed()

    def may_close(self):
        if self.busy:
            return False
        if not self.has_unsaved_inputs():
            return True
        buttons = QMessageBox.StandardButton
        return QMessageBox.question(self, '关闭项目向导', '放弃本次未保存的输入？',
                                    buttons.Yes | buttons.No, buttons.No) == buttons.Yes

    def reject(self):
        if self.may_close():
            super().reject()

    def closeEvent(self, event):
        if self.may_close():
            super().reject()
            event.accept()
        else:
            event.ignore()
