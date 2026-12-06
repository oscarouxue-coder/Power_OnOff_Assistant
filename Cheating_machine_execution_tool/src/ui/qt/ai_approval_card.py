"""Inline review of a single service-issued chat or monitor request."""
import json

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout

from src.models.ai_session_scope import dut_labels, target_label
from src.ui.qt.theme import button, label


class AiApprovalCard(QFrame):
    decided = Signal(str, object)

    def __init__(self, monitor=False, *, project_name=''):
        super().__init__()
        self.setProperty('card', True)
        self.monitor = monitor
        self.project_name = project_name
        self.request = None
        self.operator_review = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(3)
        self.summary = label('', 'section')
        self.reason = label('', 'muted')
        for field in (self.summary, self.reason):
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.setWordWrap(True)
            layout.addWidget(field)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName('实际参数、文件差异与操作指纹')
        self.details.setMaximumHeight(self.fontMetrics().lineSpacing() * 6)
        layout.addWidget(self.details)
        row = QHBoxLayout()
        self.expand = button('查看详情', self.toggle_details)
        row.addWidget(self.expand)
        row.addStretch()
        row.addWidget(button('拒绝', lambda: self.decide(False)))
        row.addWidget(button('批准本次操作', lambda: self.decide(True)))
        layout.addLayout(row)
        for control in self.findChildren(QPushButton):
            control.setAutoDefault(False)
        self.hide()

    def toggle_details(self):
        expanded = self.details.isHidden()
        self.details.setVisible(expanded)
        self.expand.setText('收起详情' if expanded else '查看详情')

    def display(self, session, action, *, project_name=None):
        self.operator_review = None
        if not action:
            self.request = None
            self.hide()
            return
        identity = (session, action['id'], action['fingerprint'])
        if identity != self.request:
            self.details.hide()
            self.expand.setText('查看详情')
        self.request = identity
        target = action.get('target')
        params = action['params']
        arguments = params.get('arguments', params)
        channels = arguments.get('channel_ids', ()) if isinstance(arguments, dict) else ()
        target_text = dut_labels(channels) if channels else target_label(action)
        if target:
            target_text = (f"DUT{target['channel']:02d} · {target['vlan']} · {target['port']} · "
                           f"{target['bind_ip']} → {target['host']}:{target['telnet_port']}")
        origin = '项目自动监控' if self.monitor else '当前会话'
        operation = params.get('capability_id', action['name'])
        project_name = self.project_name if project_name is None else project_name
        if project_name and channels and operation in ('device.version', 'query_device_version'):
            self.summary.setText(f'待确认 · 查询《{project_name}》{dut_labels(channels)} 的软件版本')
        else:
            self.summary.setText(f"{origin}待确认 · {target_text} · {operation}")
        reason = (action.get('assessment') or {}).get('reason', '')
        brief = json.dumps(arguments, ensure_ascii=False)
        short_reason = ' '.join(reason.split())
        self.reason.setText((short_reason[:110] + '…' if len(short_reason) > 110 else short_reason)
                            + '\n参数 ' + (brief[:110] + '…' if len(brief) > 110 else brief))
        text = f"目标：{target_text}\n原因：{reason}\n编号：{action['id']}\n指纹：{action['fingerprint']}\n实际参数\n"
        text += json.dumps(params, ensure_ascii=False, indent=2)
        if action.get('preview'):
            text += '\n文件差异\n' + json.dumps(action['preview'], ensure_ascii=False, indent=2)
        if self.details.toPlainText() != text:
            self.details.setPlainText(text)
        self.show()

    def display_operator(self, review):
        if self.operator_review != review:
            self.request = None
            self.operator_review = review
            self.summary.setText('当前会话待确认 · 本机操作')
            summary = ' · '.join(review.summary.splitlines())
            self.reason.setText(summary[:110] + ('…' if len(summary) > 110 else ''))
            self.details.setPlainText(review.summary)
            self.details.hide()
            self.expand.setText('查看详情')
        self.show()

    def decide(self, approved):
        if self.operator_review:
            review = self.operator_review
            self.decided.emit('ai_chat_operator_confirm', (review.session, review.token, approved))
            return
        if self.request is None:
            return
        session, identifier, fingerprint = self.request
        if self.monitor:
            self.decided.emit('ai_chat_monitor_decide', (identifier, fingerprint, approved))
        else:
            self.decided.emit('ai_chat_decide', (session, identifier, fingerprint, approved))
