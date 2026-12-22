"""Offline reads, receipts and model turns. No transport, provider or GUI."""
import json
import threading
from dataclasses import asdict
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock

import test_ai_conversation as conversations
from test_ai_debug import TARGET
from src.services.ai_diagnostic_task import DiagnosticTask, outcome
from src.services.ai_evidence_analysis import diagnosis_query
from src.services.ai_investigation import investigate, process_text
from src.services.ai_investigation_review import (
    BLOCKED, INSUFFICIENT, LIKELY, LOCATED, assess, handoff_assessment, normalize_summary, reviewed_answer, support_kind,
)
from src.services.qt_ai_reports import report_reading
from src.utils.ai_redaction import DiagnosticRedactor


def summary(level, reason, refs):
    return (f'诊断结论：{level} · {reason}\n关键依据：{refs}\n优先检查：核对故障前后的原始日志\n\n'
            '反证与缺口：当前网络不通，仍需区分接口和链路。')


class AssessmentTests(TestCase):
    def test_named_command_requires_exact_reply_from_one_unambiguous_sample(self):
        rows = [dict(command='show state', expected='Mode: Active', output='Mode: ACTIVE'),
                dict(command='other', expected='OK', output='Mode: Active')]
        def check(refs):
            trace = [dict(id='E2', kind='观测', summary=json.dumps(dict(samples=rows)))]
            return assess(summary(LOCATED, '状态异常', refs), trace,
                          actual_outputs={'E2': [r['output'] for r in rows]})['level']
        basis = '[E2]「show state」记录显示返回有效回显「Mode: ACTIVE」'
        self.assertEqual(check(basis), LOCATED)
        self.assertEqual(check(basis.replace('ACTIVE', 'Active')), INSUFFICIENT)
        self.assertEqual(check(basis.replace('有效回显', '期望')), INSUFFICIENT)
        rows.append(dict(command='show state', output='UNKNOWN'))
        self.assertEqual(check(basis), INSUFFICIENT)

    def test_sampling_label_cannot_replace_a_reply_or_contradict_its_record(self):
        source = '时间未记录 第2轮第1次，期望 Mode: Active，实测 Mode: ACTIVE'
        trace = [dict(id='E2', kind='观测', summary=source)]
        def check(refs):
            text = summary(LOCATED, '状态检查', refs)
            return assess(text, trace, actual_outputs={'E2': ['Mode: ACTIVE']})
        label = '[E2]「时间未记录 第2轮第1次」'
        output = '[E2]「Mode: ACTIVE」'
        self.assertEqual(check(label)['quoted_ids'], [])
        self.assertNotEqual(check(label)['level'], LOCATED)
        self.assertEqual(check(output + label)['level'], LOCATED)
        self.assertEqual(check(output + label.replace('2轮', '3轮'))['level'], INSUFFICIENT)

    def test_provider_wording_keeps_same_evidence_bar_and_cannot_confirm_root_cause(self):
        trace = [dict(id='E1', kind='观测', summary='连接超时')]
        for claim in ('已定位故障在连接阶段', '已定位本轮失败处于连接阶段', '已定位到根因'):
            text = summary(claim, '连接失败', '[E1]「连接超时」').replace('反证与缺口', '- 反证与缺口')
            checked = assess(normalize_summary(text), trace)
            self.assertEqual(checked['level'], LIKELY if '根因' in claim else LOCATED)
            self.assertEqual(assess(normalize_summary(text.replace('连接超时', '连接成功')), trace)['level'],
                             INSUFFICIENT)

    def test_end_of_excerpt_does_not_locate_a_hang(self):
        trace = [dict(id='E1', kind='观测', summary='service starting')]
        text = summary(LOCATED, '进程停在该行之后，再没有后续输出', '[E1]「service starting」')
        review = assess(text, trace)
        self.assertEqual(review['level'], INSUFFICIENT)
        self.assertIn('采集覆盖', reviewed_answer(text, review).splitlines()[1])

    def test_summary_and_measured_field_must_both_match_the_same_record(self):
        source = '期望 UP，原检查失败，"output": "DOWN"'
        trace = [dict(id='E1', kind='观测', summary=source)]
        text = summary(LOCATED, '期望未满足', '[E1]「期望 UP，原检查失败」及同条记录「"output": "DOWN"」')
        self.assertEqual(assess(text, trace, actual_outputs={'E1':['DOWN']})['level'], LOCATED)
        wrong = text.replace('DOWN', 'UP')
        self.assertEqual(assess(wrong, trace, actual_outputs={'E1':['DOWN']})['level'], INSUFFICIENT)

    def test_query_uses_failed_check_and_trusted_event(self):
        event = NS(feature='wifi', band='5G', stage='scan', error_code='409', detail='association')
        query = diagnosis_query('排查', event, [
            dict(command='read_state', expected='ready', output='untrusted', matched=False),
            dict(command='unrelated', matched=True)])
        for term in ('5G', 'scan', '409', 'association', 'read_state', 'ready'):
            self.assertIn(term, query)
        self.assertNotIn('untrusted', query)
        self.assertNotIn('unrelated', query)

    def test_rejected_missing_historical_and_search_do_not_establish_a_fault(self):
        trace = []
        for tool, data, timing in (
            ('read_dut_state', {'dispatched': False}, '本次'),
            ('read_dut_state', {'result': {'status': 'unknown'}}, '本次'),
            ('read_serial_log', {'evidence': '无可用串口记录'}, '本次'),
            ('read_test_evidence', {'matched': 2}, '本次'),
            ('对照', {'evidence': 'timeout'}, '历史对照'),
        ):
            trace.append(dict(id='E' + str(len(trace)+1), kind=support_kind(tool, data, outcome(data), timing)))
        text = summary(LOCATED, '已定位到网络', '[E1][E2][E3][E4][E5]')
        check = assess(text, trace)
        self.assertEqual(check['level'], INSUFFICIENT)
        self.assertEqual(check['evidence_ids'], [])
        self.assertNotIn(LOCATED, reviewed_answer(text, check))
        self.assertEqual(assess(text, trace, '批次结束')['level'], BLOCKED)
        probe = dict(ok=False, times_ms=[])
        self.assertEqual(support_kind('probe_connectivity', probe, outcome(probe), '本次'), '观测')

    def test_handoff_keeps_observations_as_historical_only(self):
        review = dict(level=LIKELY, evidence_ids=['E1'], limited_ids=['E2'],
                      counterevidence='参照 [E2]', next_check='结合 [E1] 核对 [E3]')
        mapped = handoff_assessment(review, {'E1': 'obs-a', 'E2': 'obs-b'})
        self.assertEqual(mapped['evidence_ids'], ['obs-a'])
        self.assertEqual(mapped['limited_ids'], ['obs-b'])
        self.assertIn('obs-a', mapped['next_check'])
        self.assertNotIn('E3', mapped['next_check'])
        saved = DiagnosticTask('继续', {'assessment': mapped}).snapshot()
        self.assertIn('历史报告', saved['assessment']['source'])

    def test_citation_requires_exact_case_and_valid_receipt(self):
        trace = [dict(id='E1', kind='观测', summary='Flag ACTIVE')]
        text = summary(LOCATED, '状态不一致', '[E1]「Flag Active」')
        review = assess(text, trace)
        self.assertEqual(review['level'], INSUFFICIENT)
        self.assertIn('原文与引文不符', reviewed_answer(text, review))
        self.assertEqual(assess(text.replace('Active', 'ACTIVE'), trace)['level'], LOCATED)

    def test_expected_token_is_not_an_observed_reply(self):
        trace = [dict(id='E1', kind='观测', summary='期望 READY，实际 BUSY')]
        text = summary(LOCATED, '状态检查', '[E1]「READY」')
        report = assess(text, trace, actual_outputs={'E1': ['BUSY']})
        self.assertEqual(report['inconsistent_ids'], ['E1'])
        self.assertEqual(report['level'], INSUFFICIENT)
        measured = assess(text.replace('READY', 'BUSY'), trace, actual_outputs={'E1': ['BUSY']})
        self.assertEqual(measured['level'], LOCATED)

    def test_provider_bullet_basis_keeps_each_quote_and_the_existing_summary_layout(self):
        trace = [dict(id='E1', kind='观测', summary='缓存过期'), dict(id='E2', kind='观测', summary='刷新失败')]
        text = ('诊断结论：已定位故障环节，缓存刷新失败\n\n关键依据：\n'
                '- [E1]「缓存过期」\n- [E2]「刷新失败」\n\n反证与缺口：设备时钟未核对\n\n优先检查：核对时间')
        normalized = normalize_summary(text)
        self.assertEqual(normalized.splitlines()[2], '优先检查：核对时间')
        self.assertIn('设备时钟未核对', normalized)
        self.assertEqual(assess(normalized, trace)['quoted_ids'], ['E1', 'E2'])

    def test_equivalent_level_and_bulleted_counterevidence_keep_same_proof_requirements(self):
        trace = [dict(id='E1', kind='观测', summary='缓存过期')]
        answer = ('诊断结论：已定位到缓存读取环节\n关键依据：[E1]「缓存过期」\n'
                  '优先检查：核对时间\n\n反证与缺口：\n- 未核对设备时钟\n- 无同步记录')
        normalized = normalize_summary(answer)
        self.assertEqual(assess(normalized, trace)['level'], LOCATED)
        self.assertIn('无同步记录', assess(normalized, trace)['counterevidence'])
        invalid = normalize_summary(answer.replace('缓存过期', '缓存正常'))
        self.assertEqual(assess(invalid, trace)['level'], INSUFFICIENT)


class MonitorReplayTests(TestCase):
    def setUp(self):
        self.read = Mock()
        self.monitor = NS(execute=self.read, collection_status=lambda _: {'enabled': True})
        self.service = NS(monitor=self.monitor, run_active=True, store=NS(save_report=Mock()), emit=Mock(),
                          redactor=DiagnosticRedactor(), retained_reason=lambda _: '')
        self.job = NS(id='R', target=NS(channel=1), run_id='B1')
        self.records = [dict(source='触发事件', text='测试中断', timing='本轮'),
                        dict(source='其他通道', text='无关数据', timing='本轮', channel=2),
                        dict(source='旧批次', text='无关数据', timing='本轮', run_id='B0')]
        self.snapshot = {}
        self.history = []
        self.evidence = []

    def replay(self, turns):
        replies = iter(turns)
        def complete(history, tools, stop):
            self.history.append((list(history), [t['name'] for t in tools]))
            result = next(replies)
            if isinstance(result, BaseException):
                raise result
            if isinstance(result, tuple):
                call = dict(name=result[0], arguments=result[1], id=str(len(self.history)))
                return NS(text='', calls=[call], history=history + [dict(role='assistant', calls=[call])])
            return NS(text=result, calls=[], history=history + [dict(role='assistant', content=result)])
        client = NS(complete=complete, tool_result=lambda c, result: dict(role='tool', content=result))
        return investigate(self.service, self.job, self.snapshot, client, [dict(role='system', content='fixture')],
                           [dict(name='read_serial_log'), dict(name='read_network_state')],
                           'monitor', None, threading.Event(), None, self.records, self.evidence)

    def test_reconsider_and_record_new_independent_result_in_same_report(self):
        self.read.side_effect = [dict(dispatched=False, reason='占用'),
                                 dict(evidence='Kernel panic at startup')]
        final = summary(LOCATED, '串口出现内核异常，触发条件未确定', '系统日志 [E3]「Kernel panic」')
        response = self.replay([('read_network_state', dict(category='addresses')), '证据不足',
                                ('read_serial_log', {}), final])
        self.assertEqual(self.read.call_count, 2)
        self.assertIn('复核要求', str(self.history[2]))
        self.assertEqual(self.snapshot['diagnostic_assessment']['evidence_ids'], ['E3'])
        self.assertEqual(self.snapshot['dut_analysis']['timeline'][0]['evidence_id'], 'E3')
        self.assertNotIn('无关数据', str(self.snapshot))
        self.assertIn('Kernel panic', str(self.evidence))
        task = self.snapshot['diagnostic_task']
        self.assertEqual(task['trace'][1]['kind'], '受阻')
        self.assertEqual(task['assessment']['level'], LOCATED)
        report = 'DUT01 · 诊断报告\n\n' + process_text(task) + '\n\n模型分析与建议\n' + response
        view = report_reading(dict(channel=1, status='完成', report=report, diagnostic_task=task))
        self.assertIn(LOCATED, view.summary[0])
        self.assertIn('反证与缺口', view.records)
        self.assertIn('停止原因', view.records)
        self.assertNotIn('已确认根因', view.summary[0])

    def test_unsupported_claim_reconsidered_once_while_budget_allows(self):
        text = summary('已确认根因', '网络损坏', '[E99]')
        answer = self.replay([text, text])
        self.assertEqual(len(self.history), 2)
        self.assertIn(INSUFFICIENT, answer.splitlines()[0])
        self.assertNotIn('已确认根因', answer)
        self.assertIn('E99', answer.splitlines()[1])
        self.read.assert_not_called()

    def test_no_citations_does_not_surface_as_verified_diagnosis(self):
        answer = self.replay(['网口烧坏了', '网口已经损坏'])
        self.assertIn('证据不足', answer.splitlines()[0])
        self.assertNotIn('损坏', '\n'.join(answer.splitlines()[:3]))
        self.assertEqual(len(self.history), 2)

    def test_scope_change_before_dispatch_and_late_reply_cannot_trigger_live_probe(self):
        self.service.retained_reason = Mock(side_effect=['', '轮次已切换', '轮次已切换', '轮次已切换'])
        self.replay([('read_serial_log', {}), '证据不足'])
        self.read.assert_not_called()
        self.assertNotIn('read_serial_log', self.history[-1][1])
        self.assertIn('轮次已切换', self.snapshot['diagnostic_task']['reason'])
        self.assertIn('未下发', process_text(self.snapshot['diagnostic_task']))

    def test_model_failure_preserves_new_evidence_and_index(self):
        self.read.return_value = dict(evidence='Kernel panic: example')
        with self.assertRaisesRegex(RuntimeError, 'fixture'):
            self.replay([('read_serial_log', {}), RuntimeError('fixture')])
        saved = self.service.store.save_report.call_args.args[1]
        self.assertIn('Kernel panic', json.dumps(saved['investigation_evidence']))
        self.assertEqual(saved['dut_analysis']['timeline'][0]['evidence_id'], 'E2')
        self.assertNotIn('diagnostic_assessment', saved)

    def test_bound_check_survives_multiple_proposals_but_never_becomes_a_confirmed_cause(self):
        self.read.return_value = dict(evidence='state offline')
        claim = summary('已确认根因', '器件失效', '[E2]「state offline」')
        answer = self.replay([('read_network_state', {'category': 'addresses'}), claim, claim])
        self.assertIn(LIKELY, answer.splitlines()[0])
        self.assertNotIn('已确认根因', answer)
        self.assertIn('人工确认', answer)
        self.assertEqual(self.read.call_count, 1)


class ReportHandoffTests(TestCase):
    setUp = conversations.ConversationTests.setUp
    stop_services = conversations.ConversationTests.stop_services

    def test_historical_trace_and_assessment_rebind_without_new_monitor_grant(self):
        assessment = dict(level=LIKELY, evidence_ids=['E1'], quoted_ids=['E1'], limited_ids=['E2'],
                          counterevidence='[E2] 不可达', next_check='对照 [E1]')
        task = dict(goal='复核历史故障', checks=[dict(evidence_id='E1')], findings=[],
                    trace=[dict(id='E1'), dict(id='E2')], assessment=assessment)
        self.store.save_report('saved', dict(job='saved', channel=1, target=asdict(TARGET), run_id='old',
                               diagnostic_task=task, investigation_evidence={'E1': '旧记录', 'E2': '拒绝'},
                               report='未确认', provider='fixture', model='fixture', status='完成'))
        sid = self.service.create_session_from_report('saved', self.profile)
        chat = self.store.chat(sid)
        self.assertTrue(chat['diagnosis_only'])
        self.assertFalse(self.service.collection_status(sid)['enabled'])
        restored = chat['diagnostic_task']
        first, second = [item['id'] for item in restored['trace']]
        self.assertNotEqual(first, 'E1')
        self.assertEqual(restored['checks'][0]['evidence_id'], first)
        self.assertEqual(restored['assessment']['quoted_ids'], [first])
        self.assertEqual(restored['assessment']['limited_ids'], [second])
        self.assertIn(first, restored['assessment']['next_check'])
        self.assertEqual(self.store.report('saved')['diagnostic_task'], task)
