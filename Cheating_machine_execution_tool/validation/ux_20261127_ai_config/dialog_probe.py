"""Reproduce the two dialog layouts using only in-memory fixture read models."""
import json
import os
from dataclasses import replace
from pathlib import Path
from statistics import median
from time import perf_counter, process_time
from types import SimpleNamespace
from unittest import TestCase

from qt_test_guard import install_qt_test_scope
from src.models.qt_ai_chat import ChatActivityView, ChatMessageView, ChatSessionView, ChatWorkspaceView
from src.models.qt_configuration import ConfigurationDraft
from src.services.qt_channel_configuration import channel_environment
from src.ui.qt.ai_chat_dialog import AiChatDialog
from src.ui.qt.channel_configuration_dialog import ChannelConfigurationDialog
from src.ui.qt.theme import apply_theme


class DialogProbe(TestCase):
    def test_scoped_receipts_navigation_and_review(self):
        from PySide6.QtWidgets import QPushButton, QPlainTextEdit
        from src.models.qt_ai_chat import ChatToolReceipt

        app = install_qt_test_scope(self).app
        apply_theme(app)
        output = Path(os.environ['DUTPILOT_UX_OUTPUT'])
        project = SimpleNamespace(project_id='fixture', name='隔离项目')
        row = ChatSessionView('session-a', '原任务排查', '通道 7', '模拟模型', '会话可继续')
        activity = ChatActivityView('session-a', 'model_reply', 'req-a', 'running', '等待本轮结果')
        memory = dict(diagnostic_task=dict(steps=[dict(status='completed', text='模型计划')],
            checks=[dict(tool='lookup', evidence_id='obs-1', failed=False),
                    dict(tool='collect', evidence_id='obs-2', failed=True),
                    dict(tool='unknown-result', evidence_id='obs-3')]))
        view = ChatWorkspaceView((row,), row.identifier, (), writable=True, activity=activity,
            source_run='batch-a', source_report='report-a', receipts=ChatToolReceipt.from_session(memory))
        chat = AiChatDialog(project, None)
        chat.resize(1240, 750)
        chat.show_view(view)
        chat.set_busy(False)
        chat.show()
        app.processEvents()
        self.assertTrue(chat.details.isVisible())
        self.assertIn('req-a', chat.request_info.text())
        self.assertIn('batch-a', chat.evidence_info.text())
        self.assertEqual(chat.receipts.topLevelItemCount(), 2)
        self.assertEqual(chat.receipts.topLevelItem(1).text(1), '失败或受阻')
        self.assertTrue(chat.grab().save(str(output / 'ai-receipts.png')))
        decisions = []
        chat.action_requested.connect(lambda operation, args: decisions.append((operation, args)))
        action = dict(id='fixture-action', name='核对原批次', fingerprint='fixture-fingerprint',
                      assessment=dict(reason='核对所选批次'), params=dict(batch='batch-a'),
                      target=dict(channel=7, vlan='VLAN107', port='COM7', bind_ip='192.0.2.107',
                                  host='192.0.2.1', telnet_port=23))
        chat.review_action_result(row.identifier, action)
        app.processEvents()
        self.assertTrue(chat.approval_link.isVisible())
        review = chat.review_dialog
        content = review.findChild(QPlainTextEdit).toPlainText()
        for identity in ('fixture-action', 'fixture-fingerprint', 'batch-a', '通道7'):
            self.assertIn(identity, content)
        self.assertTrue(review.grab().save(str(output / 'ai-approval.png')))
        next(b for b in review.findChildren(QPushButton) if b.text() == '拒绝').click()
        self.assertEqual(decisions[-1], ('ai_chat_decide', (row.identifier, action['id'], action['fingerprint'], False)))
        chat.resize(620, 500)
        app.processEvents()
        self.assertFalse(chat.details.isVisible())
        chat.detail_toggle.click()
        self.assertTrue(chat.details.isVisible())
        self.assertFalse(chat.conversation.isVisible())
        chat.detail_toggle.click()
        self.assertTrue(chat.conversation.isVisible())
        next_row = replace(row, identifier='session-b', title='很长的会话标题' * 40)
        chat.show_view(ChatWorkspaceView((next_row,), next_row.identifier, (), activity=activity))
        self.assertNotIn('req-a', chat.request_info.text())
        self.assertNotIn('batch-a', chat.evidence_info.text())
        self.assertTrue(chat.receipts.isHidden())
        self.assertLessEqual(chat.width(), 620)
        chat.close()
        values = channel_environment()
        editor = ChannelConfigurationDialog(ConfigurationDraft('fixture', project.name, 'token', 'revision', values))
        editor.resize(1100, 730)
        editor.show()
        app.processEvents()
        self.assertTrue(editor.column_header.isVisible())
        self.assertFalse(editor.rows[0].captions[0].isVisible())
        editor.resize(620, 500)
        app.processEvents()
        self.assertFalse(editor.column_header.isVisible())
        self.assertTrue(editor.rows[0].captions[0].isVisible())
        answers = []
        editor.show_save_review(dict(device_ip='192.0.2.1', mappings=(('CH07','VLAN107','COM7','192.0.2.107','COM101 / CH7'),),
            uses_power=True, power_ports=('COM101',), differences=('CH07 · 通道：未选 → 已选',), has_dut_edits=False,
            summary='已核对该项目的配置变更；本次仅保存配置。'), answers.append)
        app.processEvents()
        review = editor.save_review
        self.assertEqual(answers, [])
        self.assertIn('未选 → 已选', review.findChild(QPlainTextEdit).toPlainText())
        self.assertTrue(review.grab().save(str(output / 'configuration-review.png')))
        back = next(b for b in review.findChildren(QPushButton) if b.isDefault())
        self.assertEqual(back.text(), '返回修改')
        back.click()
        self.assertEqual(answers, [False])
        editor.close()

    def test_windows_and_stream(self):
        app = install_qt_test_scope(self).app
        apply_theme(app)
        output = Path(os.environ['DUTPILOT_UX_OUTPUT'])
        output.mkdir(exist_ok=True)
        project = SimpleNamespace(project_id='fixture', name='隔离验证项目')
        sessions = (ChatSessionView('fixture-1', '归档观测核对', 'CH07', '本地模拟模型', '等待回复', '历史归档'),
                    ChatSessionView('fixture-2', '设备连接记录', '普通问答', '本地模拟模型', '完成'))
        stamp = '2026-11-27T10:01:00'
        messages = (ChatMessageView('user', '帮我核对这次验证批次的归档记录。', stamp, 'text'),
                    ChatMessageView('assistant', '已收到问题。请先选择要核对的原始记录。', stamp, 'text'))
        activity = ChatActivityView('fixture-1', 'model_reply', 'mock-07', 'running', '正在读取模拟回复')
        view = ChatWorkspaceView(sessions, 'fixture-1', messages, context='验证批次 · 本地归档',
                                 writable=True, running=True, activity=activity)
        chat = AiChatDialog(project, None)
        chat.show_view(view)
        chat.set_busy(False)
        chat.resize(1240, 750)
        chat.show()
        app.processEvents()
        self.assertTrue(chat.grab().save(str(output / 'ai-wide.png')))
        chat.resize(700, 520)
        app.processEvents()
        self.assertTrue(chat.grab().save(str(output / 'ai-compact.png')))
        self.assertTrue(chat.send_button.isVisible())
        history = tuple(ChatMessageView('assistant' if i % 2 else 'user', f'记录 {i} · 核对原始回执', stamp, 'text') for i in range(100))
        projected = replace(view, messages=history)
        chat.show_view(projected)
        app.processEvents()
        durations = []
        cpu_start = process_time()
        start = perf_counter()
        for i in range(1, 101):
            tick = perf_counter()
            chat.show_view(replace(projected, draft='模拟流式输出' * i))
            app.processEvents()
            durations.append((perf_counter() - tick) * 1000)
        timing = dict(updates=100, history=len(history), cpu_seconds=process_time()-cpu_start,
                      elapsed_seconds=perf_counter()-start, median_ms=median(durations), p95_ms=sorted(durations)[94])
        self.assertIn('记录 99', chat.transcript.toPlainText())
        self.assertIn('模拟流式输出' * 100, chat.transcript.toPlainText())
        chat.close()
        values = channel_environment()
        values['device_ip'] = '192.0.2.1'
        for index in (0, 1, 6):
            values['channels'][index].update(enabled=True, vlan_name=f'VLAN{101+index}',
                serial_port=f'COM{index+1}', power_com='COM101',power_channel=str(index+1),network_card_ip=f'192.0.2.{101+index}')
        editor = ChannelConfigurationDialog(ConfigurationDraft('fixture', project.name, 'token', 'revision', values))
        editor.show()
        for width, height, name in ((1100, 740, 'wide'), (620, 500, 'compact')):
            editor.resize(width, height)
            app.processEvents()
            self.assertEqual(editor.scroll.horizontalScrollBar().maximum(), 0)
            self.assertTrue(editor.grab().save(str(output / f'configuration-{name}.png')))
        self.assertEqual(len(editor.rows), 16)
        editor.close()
        app.processEvents()
        (output / 'stream.json').write_text(json.dumps(timing, indent=2), encoding='utf-8')
