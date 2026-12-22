"""Qt report handoff uses the existing continuous diagnosis checkpoint and receipts."""
from dataclasses import asdict, replace
from unittest import TestCase
from unittest.mock import Mock, patch

import test_ai_conversation as fixtures
import test_ai_diagnostic_task as continuous
from test_ai_core import chat
from test_ai_debug import TARGET
from src.services.qt_ai_chat import QtAiChat, _local_chat_mode


class ReportSupplementTests(TestCase):
    stop_services = fixtures.ConversationTests.stop_services
    hold_first_response = continuous.DiagnosticTaskTests.hold_first_response
    supplement_receipts = continuous.DiagnosticTaskTests.supplement_receipts

    def setUp(self):
        fixtures.ConversationTests.setUp(self)
        self.store.save_report('source', dict(job='source', channel=1, target=asdict(TARGET), run_id='old',
            diagnostic_task=dict(goal='核对注册异常', checks=[], findings=[]),
            investigation_evidence={'E1': '实测 O2'}, report='现场记录', provider='fixture',
            model='fixture', status='完成'))
        self.id = self.service.create_session_from_report('source', self.profile)
        self.service.local_mode = lambda row: _local_chat_mode(row, self.service.context.run_id)
        self.panel = QtAiChat.__new__(QtAiChat)
        self.panel.selected = self.id
        self.panel.store = self.store
        self.panel.conversation = self.service
        self.panel.closing = False
        self.panel.snapshot = Mock(return_value='updated')

    def test_correction_is_applied_once_at_checkpoint_and_never_grants_monitor_access(self):
        entered, release = self.hold_first_response()
        self.responses.extend([chat('初步判断'), chat('已参考补充')])
        hint = 'DUT02 与本次无关，先核对原始时间线'
        try:
            self.service.send(self.id, '继续排查')
            self.assertTrue(entered.wait(5))
            row = self.store.chat(self.id)
            ticket = self.panel._report_supplement(row)
            self.assertEqual(ticket.report, 'source')
            self.assertIsNone(self.panel._report_supplement(dict(row, diagnosis_only=False)))
            self.assertIsNone(self.panel._report_supplement(dict(row, profile=dict(protocol='zcode'))))
            with patch.object(self.service.permissions, 'activate') as activate, patch.object(self.panel, '_send') as send:
                self.assertEqual(self.panel.execute('ai_chat_send', (self.id, hint, ticket)), 'updated')
                activate.assert_not_called()
                send.assert_not_called()
            self.assertEqual([r[2] for r in self.supplement_receipts()], ['received'])
        finally:
            release.set()
        self.service.jobs.join()
        self.assertEqual([r[2] for r in self.supplement_receipts()], ['confirmed'])
        self.assertEqual([sum(m.get('content') == hint for m in r['messages']) for r in self.requests], [0, 1])
        self.assertEqual(self.store.chat(self.id)['target'], asdict(TARGET))
        self.assertFalse(self.service.collection_status(self.id)['enabled'])
        self.assertIsNone(self.panel._report_supplement(self.store.chat(self.id)))
        self.assertEqual(self.store.report('source')['report'], '现场记录')

    def test_wrong_or_closed_turn_never_becomes_another_question_or_command(self):
        entered, release = self.hold_first_response()
        try:
            self.service.send(self.id, '继续排查')
            self.assertTrue(entered.wait(5))
            ticket = self.panel._report_supplement(self.store.chat(self.id))
            for wrong in (replace(ticket, session='other'), replace(ticket, turn='other'), replace(ticket, report='other')):
                with self.assertRaises(ValueError):
                    self.panel.execute('ai_chat_send', (self.id, '/停止任务 old', wrong))
            with self.assertRaises(ValueError):
                self.service.supplement_report(self.id, ticket.report, 'different turn', '迟到内容')
            self.service.stop(self.id)
            with self.assertRaises(ValueError):
                self.panel.execute('ai_chat_send', (self.id, '/停止任务 old', ticket))
        finally:
            release.set()
        self.service.jobs.join()
        with self.assertRaises(ValueError):
            self.panel.execute('ai_chat_send', (self.id, '迟到内容', ticket))
        self.assertFalse(self.supplement_receipts())
        self.assertEqual(len(self.requests), 1)
