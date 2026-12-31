"""Local, one-shot DUT selection for a frozen pretest draft."""
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout,
                               QScrollArea, QVBoxLayout, QWidget)

from src.models.ai_session_scope import dut_label
from src.ui.qt.showcase_components import ElidedCaption, ModuleHeader, semantic_icon
from src.ui.qt.theme import V13_PALETTE, button, card, label
from src.ui.qt.typography import scaled


class PretestReview(QDialog):
    def __init__(self, parent, payload):
        super().__init__(parent)
        self.setWindowTitle('确认执行预备测试 · ' + payload['project_name'])
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'inspect'))
        property_count = payload.get('property_count', 0)
        header = (f"命令检测 {payload['command_count']} 条，属性检测 {property_count} 项。每台仅执行适用项，每项一次。"
                  if property_count else f"共 {payload['command_count']} 条测试命令，每台只执行各自适用的命令，每条一次。")
        heading = label(header)
        heading.setWordWrap(True)
        layout.addWidget(heading)

        panel = card()
        layout.addWidget(panel, 1)
        body = QVBoxLayout(panel)
        tools = QHBoxLayout()
        tools.addWidget(label('目标样机', 'section'))
        self.count = label('', 'muted')
        tools.addWidget(self.count)
        tools.addStretch()
        self.select_all = button('全选', lambda: self._select_all(True), 'link')
        self.clear_all = button('清除选择', lambda: self._select_all(False), 'link')
        tools.addWidget(self.select_all)
        tools.addSpacing(8)
        tools.addWidget(self.clear_all)
        body.addLayout(tools)

        self.scroll = QScrollArea()
        self.scroll.setAccessibleName('本次预备测试目标')
        self.scroll.setWidgetResizable(True)
        body.addWidget(self.scroll, 1)
        content = QWidget()
        content.setProperty('moduleSurface', True)
        rows = QGridLayout(content)
        rows.setContentsMargins(0, 2, 0, 2)
        rows.setHorizontalSpacing(scaled(10))
        rows.setVerticalSpacing(0)
        for col, weight in enumerate((4, 7, 5, 0, 5), 1):
            rows.setColumnStretch(col, weight)
        for col, title in enumerate(('样机', 'VLAN / 网卡', 'PC 源 IP', '', '管理 IP / 端口'), 1):
            if title:
                rows.addWidget(label(title, 'muted'), 0, col)
        rows.setRowMinimumHeight(0, scaled(27))
        self.checks = {}
        self.command_counts = {}
        self.expectation_details = {}
        self.property_rows = {}
        self.blocker_details = {}
        targets = payload['targets']
        for index, row in enumerate(targets, 1):
            position = index * 2 - 1
            number = row['number']
            count = row.get('command_count', payload['command_count'])
            self.command_counts[number] = count
            highlight = QFrame(content)
            highlight.setStyleSheet(f'background: {V13_PALETTE.selected_background}; border-radius: 5px;')
            rows.addWidget(highlight, position, 0, 1, 7)
            check = QCheckBox(f'{dut_label(number)} · {count} 条' if not property_count else dut_label(number))
            self.checks[number] = check
            check.setChecked(len(targets) == 1)
            highlight.setVisible(check.isChecked())
            check.toggled.connect(highlight.setVisible)
            check.toggled.connect(self._update_selection)
            rows.addWidget(check, position, 1, Qt.AlignmentFlag.AlignLeft)
            details_row = QVBoxLayout()
            if property_count:
                properties = row.get('property_count', 0)
                blockers = row.get('property_blockers', ())
                state = f'基准未就绪 {len(blockers)} 项' if blockers else '基准就绪' if properties else ''
                summary = label(f'命令 {count} 条 · 属性 {properties} 项' + (f' · {state}' if state else ''), 'muted')
                details_row.addWidget(summary)
                self.property_rows[number] = properties
                if blockers:
                    details = label('\n'.join(blockers))
                    details.setTextFormat(Qt.TextFormat.PlainText)
                    details.setStyleSheet(f'color: {V13_PALETTE.warning.text};')
                    details.setWordWrap(True)
                    self.blocker_details[number] = details
                    details_row.addWidget(details)
            adapter = ElidedCaption()
            adapter.setTextFormat(Qt.TextFormat.PlainText)
            adapter.setText(row['adapter'] or '未配置')
            adapter.setToolTip('<qt>' + escape(adapter.text()) + '</qt>')
            rows.addWidget(adapter, position, 2)
            rows.addWidget(label(row['source'] or '未配置'), position, 3)
            rows.addWidget(label('→', 'muted'), position, 4)
            rows.addWidget(label(row['destination']), position, 5)
            rows.setRowMinimumHeight(position, scaled(32))
            if row.get('expectations'):
                details = label(row['expectations'])
                details.setTextFormat(Qt.TextFormat.PlainText)
                details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                details.setWordWrap(True)
                details.hide()
                self.expectation_details[number] = details
                details_row.addWidget(details)
            if details_row.count():
                details_row.setContentsMargins(0, 0, 0, scaled(4))
                rows.addLayout(details_row, position + 1, 1, 1, 5)
        rows.setRowStretch(2 * len(targets) + 1, 1)
        self.scroll.setWidget(content)
        self.show_expectations = QCheckBox('显示所选 DUT 的期望值')
        self.show_expectations.setVisible(bool(self.expectation_details))
        self.show_expectations.toggled.connect(self._update_selection)
        body.addWidget(self.show_expectations)

        self.post_login = label(payload['post_login'])
        self.post_login.setWordWrap(True)
        self.post_login.setVisible(bool(payload['post_login']))
        layout.addWidget(self.post_login)
        if property_count:
            login = label('属性检测使用项目已保存的登录设置。', 'muted')
            layout.addWidget(login)
        warning = QHBoxLayout()
        icon = label('')
        ink = V13_PALETTE.warning.text
        icon.setPixmap(semantic_icon('warning', ink).pixmap(18, 18))
        warning.addWidget(icon)
        self.risk = label(payload['risk'])
        self.risk.setWordWrap(True)
        self.risk.setStyleSheet(f'color: {ink}; font-weight: 600;')
        warning.addWidget(self.risk, 1)
        layout.addLayout(warning)

        self.baseline_feedback = label('请核对所选 DUT，获取、确认并保存缺少的基准。')
        self.baseline_feedback.setStyleSheet(f'color: {V13_PALETTE.warning.text};')
        self.baseline_feedback.setWordWrap(True)
        layout.addWidget(self.baseline_feedback)

        actions = QHBoxLayout()
        actions.addStretch()
        self.cancel = button('取消', self.reject)
        self.confirm = button('', self.accept, 'primary')
        actions.addWidget(self.cancel)
        actions.addWidget(self.confirm)
        layout.addLayout(actions)
        for control in (self.select_all, self.clear_all, self.cancel, self.confirm):
            control.setAutoDefault(False)
        self.cancel.setDefault(True)
        self.cancel.setFocus()
        self._update_selection()
        screen = self.screen().availableGeometry()
        height = scaled(262 + (55 if property_count else 32) * min(len(targets), 8))
        self.resize(min(scaled(620), int(screen.width() * .92)), min(height, int(screen.height() * .88)))

    def selected_channels(self):
        return tuple(number for number, check in self.checks.items() if check.isChecked())

    def _select_all(self, checked):
        for check in self.checks.values():
            check.setChecked(checked)

    def _update_selection(self):
        selected = self.selected_channels()
        count = len(selected)
        self.count.setText(f'已选 {count} / {len(self.checks)} 台')
        self.confirm.setText(f'确认执行（{count} 台）')
        blocked = any(number in self.blocker_details for number in selected)
        has_checks = any(self.command_counts[number] or self.property_rows.get(number) for number in selected)
        self.confirm.setEnabled(has_checks and not blocked)
        self.baseline_feedback.setVisible(blocked)
        for number, details in self.blocker_details.items():
            details.setVisible(number in selected)
        for number, details in self.expectation_details.items():
            details.setVisible(self.show_expectations.isChecked() and number in selected)


def review_pretest(parent, payload):
    dialog = PretestReview(parent, payload)
    try:
        return dialog.selected_channels() if dialog.exec() == QDialog.DialogCode.Accepted else ()
    finally:
        dialog.deleteLater()
