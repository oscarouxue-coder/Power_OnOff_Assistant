"""Edit and review per-DUT SIP account settings without contacting devices."""
import re
from collections import Counter

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QGridLayout,
    QHeaderView, QHBoxLayout, QLineEdit, QSizePolicy, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget)

from src.models.ai_session_scope import dut_label
from src.models.capabilities import CapabilityError
from src.services.dut_management_patch import VOICE_FIELDS
from src.services.dut_voice_batch import ACCOUNT_FIELDS, SEQUENCE_FIELDS, voice_account_values
from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.showcase_components import configure_password_field
from src.ui.qt.theme import button, label


class _VoiceSequenceEditor:
    def __init__(self, layout, row, field, common, rule, update):
        self.enabled = QCheckBox(VOICE_FIELDS[field])
        self.template = QLineEdit(rule['template'] if rule else common.get(field, ''))
        self.template.setMaxLength(4096)
        self.position = QComboBox()
        self.position.setMinimumContentsLength(12)
        self.position.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.step = QSpinBox()
        self.step.setRange(1, 2147483647)
        self.step.setValue(rule['step'] if rule else 1)
        self.select = button('使用选区', self._selected_digits)
        self.select.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for column, widget in enumerate((self.enabled, self.template, self.position, self.select, self.step)):
            layout.addWidget(widget, row, column)
        self.template.textChanged.connect(self._reset_positions)
        self._reset_positions()
        if rule:
            self._set_position(rule['start'], rule['length'])
        self.enabled.setChecked(bool(rule))
        self._enable_inputs()
        self.enabled.toggled.connect(self._enable_inputs)
        self.enabled.toggled.connect(update)
        self.template.textChanged.connect(update)
        self.position.currentIndexChanged.connect(update)
        self.step.valueChanged.connect(update)

    def _enable_inputs(self):
        for widget in (self.template, self.position, self.select, self.step):
            widget.setEnabled(self.enabled.isChecked())

    def _reset_positions(self):
        self.position.clear()
        for match in re.finditer(r'[0-9]+', self.template.text()):
            self._add_position(match.start(), len(match.group()))
        self.position.setCurrentIndex(0 if self.position.count() == 1 else -1)

    def _add_position(self, start, length):
        text = self.template.text()
        end = start + length
        self.position.addItem(text[:start] + '[' + text[start:end] + ']' + text[end:], (start, length))

    def _set_position(self, start, length):
        index = self.position.findData((start, length))
        if index < 0:
            self._add_position(start, length)
            index = self.position.count() - 1
        self.position.setCurrentIndex(index)

    def _selected_digits(self):
        digits = self.template.selectedText()
        if not re.fullmatch(r'[0-9]+', digits):
            self.position.setCurrentIndex(-1)
            return
        # QLineEdit positions are UTF-16 offsets, Python slices count code points.
        prefix = self.template.text().encode('utf-16-le')[:2 * self.template.selectionStart()]
        self._set_position(len(prefix.decode('utf-16-le')), len(digits))

    def rule(self, field):
        position = self.position.currentData()
        if position is None:
            raise ValueError(f'请为{VOICE_FIELDS[field]}选择要递增的数字，可在起始值中框选数字')
        start, length = position
        return dict(template=self.template.text(), start=start, length=length, step=self.step.value())


class DutVoiceBatchDialog(QDialog):
    def __init__(self, targets, line_index, common, draft, parent):
        super().__init__(parent)
        self.setWindowTitle('批量配置语音账号')
        self.resize(1040, 480)
        self.common = common
        self.rows = {}
        self.rules = {}
        self.batch = None
        layout = QVBoxLayout(self)
        layout.addWidget(label(f'语音线路 {line_index} · {len(targets)} 台 DUT', 'section'))
        rules = QGridLayout()
        for column, title in enumerate(('递增字段', 'DUT01 起始值', '递增位置', '', '步长')):
            if title:
                rules.addWidget(label(title), 0, column)
        rules.setColumnStretch(1, 2)
        rules.setColumnStretch(2, 2)
        layout.addLayout(rules)
        for row, field in enumerate(SEQUENCE_FIELDS, 1):
            self.rules[field] = _VoiceSequenceEditor(rules, row, field, common,
                (draft or {}).get('rules', {}).get(field), self._update)
        table = _table(len(targets), ('目标样机', *(VOICE_FIELDS[field] for field in ACCOUNT_FIELDS)))
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        saved = {row['number']: row for row in (draft or {}).get('assignments', ())}
        for row, target in enumerate(targets):
            number = target['number']
            _item(table, row, 0, f"{dut_label(number)} · {target['vlan']}")
            self.rows[number] = {}
            for column, field in enumerate(ACCOUNT_FIELDS, 1):
                self._add_editor(table, row, column, number, field, saved.get(number, {}))
            table.setRowHeight(row, 42)
        layout.addWidget(table, 1)
        self.feedback = FeedbackText(role='muted')
        layout.addWidget(self.feedback)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.apply_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.apply_button.setText('应用到本次配置')
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('取消')
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._update()

    def _add_editor(self, table, row, column, number, field, saved):
        cell = QWidget(table)
        layout = QHBoxLayout(cell)
        layout.setContentsMargins(4, 0, 4, 0)
        mode = QComboBox(cell)
        for title, value in (('继承', 'inherit'), ('单独填写', 'custom'), ('保留原值', 'keep')):
            mode.addItem(title, value)
        edit = QLineEdit(cell)
        edit.setMaxLength(4096)
        edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        if field == 'auth_password':
            configure_password_field(edit)
        if field in saved:
            mode.setCurrentIndex(1 if saved[field] else 2)
            edit.setText(saved[field])
        layout.addWidget(mode)
        layout.addWidget(edit, 1)
        self.rows[number][field] = (mode, edit)
        mode.currentIndexChanged.connect(self._update)
        edit.textChanged.connect(self._update)
        table.setCellWidget(row, column, cell)

    def _make_batch(self):
        rules = {field: editor.rule(field) for field, editor in self.rules.items() if editor.enabled.isChecked()}
        assignments = []
        for number, fields in self.rows.items():
            row = {'number': number}
            for field, (mode, edit) in fields.items():
                if mode.currentData() == 'keep':
                    row[field] = ''
                elif mode.currentData() == 'custom':
                    if not edit.text().strip():
                        raise ValueError(f'{dut_label(number)} · 请填写{VOICE_FIELDS[field]}')
                    row[field] = edit.text()
            voice_account_values(self.common, rules, row)
            assignments.append(row)
        return dict(rules=rules, assignments=assignments)

    def _update(self, *_):
        if not hasattr(self, 'feedback'):
            return
        try:
            batch = self._make_batch()
        except (CapabilityError, ValueError) as error:
            batch = None
            self.feedback.setText(str(error), state='error')
        else:
            self.feedback.clear()
        resolved = {row['number']: voice_account_values(self.common, batch['rules'], row)
                    for row in batch['assignments']} if batch else {}
        for number, fields in self.rows.items():
            for field, (mode, edit) in fields.items():
                custom = mode.currentData() == 'custom'
                edit.setReadOnly(not custom)
                if custom:
                    edit.setPlaceholderText('请输入')
                    edit.setToolTip('')
                else:
                    value = resolved.get(number, {}).get(field, '')
                    shown = '已填写密码' if field == 'auth_password' and value else value
                    edit.setPlaceholderText((shown or '保留原值') if batch else '')
                    edit.setToolTip(shown)
                    if edit.text():
                        # Inherited cells must show the effective value after a mode switch.
                        with QSignalBlocker(edit):
                            edit.clear()
        self.apply_button.setEnabled(batch is not None)
        self.batch = batch

    def _accept(self):
        if self.batch is not None:
            self.accept()


def _table(rows, columns):
    table = QTableWidget(rows, len(columns))
    table.setHorizontalHeaderLabels(columns)
    table.verticalHeader().hide()
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    return table


def _item(table, row, column, value):
    item = QTableWidgetItem(value)
    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    item.setToolTip(value)
    table.setItem(row, column, item)


def confirm_voice_batch(parent, preview):
    dialog = QDialog(parent)
    dialog.setWindowTitle('确认逐台下发语音配置')
    dialog.resize(1060, 440)
    layout = QVBoxLayout(dialog)
    summary = label(preview['summary'].strip())
    summary.setWordWrap(True)
    layout.addWidget(summary)
    rows = preview['voice_rows']
    duplicates = Counter(row['auth_username'] for row in rows if row['auth_username'])
    table = _table(len(rows), ('目标 / 线路', '连接', '显示名称', '认证账号', '认证密码'))
    for index, row in enumerate(rows):
        account = row['auth_username']
        values = (f"{dut_label(row['number'])} · 线路 {row['line_index']}",
                  f"{row['vlan']} · {row['source']} → {row['host']}",
                  row['display_name'] or '保留原值',
                  account + '（重复）' if duplicates[account] > 1 else account or '保留原值',
                  row['password_action'])
        for column, value in enumerate(values):
            _item(table, index, column, value)
    layout.addWidget(table, 1)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
    ok.setText('确认下发')
    ok.setAutoDefault(False)
    cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
    cancel.setText('取消')
    cancel.setDefault(True)
    cancel.setFocus()
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
