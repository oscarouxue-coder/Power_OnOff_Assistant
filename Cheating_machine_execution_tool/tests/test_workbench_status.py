import threading
from types import SimpleNamespace
import unittest

from src.services.workbench_status_service import workbench_projects, run_channel_snapshot


class WorkbenchStatusTests(unittest.TestCase):
    def test_duplicate_captions_follow_current_paths_and_disappear_on_close(self):
        from dataclasses import replace
        from src.models.workbench_presentation import ProjectView
        from src.services.workbench_guidance import project_captions
        base = ProjectView('p', '同名', '开关机', 'T1', 'idle', '空闲', '—', '—', None, '',
                           directory=r'C:\甲\项目')
        other = replace(base, project_id='q', directory=r'C:\乙\项目')
        first, second = project_captions((base, other))
        self.assertEqual((first.caption, second.caption), (r'同名（甲\项目）', r'同名（乙\项目）'))
        self.assertEqual(next(project_captions((first,))), base)

    def test_preparation_and_handover_only_report_supplied_evidence(self):
        from dataclasses import replace
        from src.models.workbench_presentation import ChannelView, ProjectView, SavedChannelBinding
        from src.services.workbench_guidance import handover, preparation, review_channels, start_reason
        row = SavedChannelBinding(3, True, 'vlan103', 'COM3', 'COM101 / CH1')
        project = ProjectView('p', '开关机', '开关机', 'T1', 'idle', '空闲', '—', '—', None, '',
                              saved_channel_bindings=(row,), mapped_channels=(), project_type='power_cycle')
        self.assertIn('未绑定样机 DUT03', preparation(project))
        self.assertEqual(list(review_channels(project)), [3])
        self.assertFalse(preparation(replace(project, mapped_channels=(3,))))
        self.assertFalse(preparation(replace(project, active_task_count=1)))
        self.assertIn('配置窗口', start_reason(replace(project, editor_open=True)))
        retry = ChannelView(3, 'retry', 50, 500, selected=True)
        summary = handover(replace(project, channels=(retry,), run_id='task'), 'now')
        self.assertIn('正在重试：DUT03', summary)
        self.assertIn('50 / 500', summary)
        self.assertIn('历史失败：—', summary)
        aging = replace(project, project_type='service_aging', run_id='run', test_overview=dict(
            evidence_run_id='run', elapsed_seconds=3600, rows=[
                dict(label='DUT03', collector='ping', observed_seconds=100, abnormal_seconds=8,
                     checks=3, state='abnormal', source='feed')]))
        self.assertIn('有效观测 100 秒 · 异常 8 秒', handover(aging, 'now'))
        self.assertNotIn('100 秒', handover(replace(aging, run_id='different'), 'now'))

    def test_setup_running_and_finished_text_only_report_snapshot_fields(self):
        from dataclasses import replace
        from src.models.workbench_presentation import ChannelView, ProjectView, SavedChannelBinding
        from src.services.workbench_guidance import setup_summary, snapshot_summary, power_activity
        row = SavedChannelBinding(1, True, 'vlan101', 'COM1', 'COM102 / CH1')
        idle = ProjectView('p', '项目', '开关机', 'T', 'idle', '空闲', '—', '—', None, '',
                           saved_channel_bindings=(row,), project_type='power_cycle', directory='test')
        self.assertEqual(setup_summary(idle), '已配置 1 个通道 · 现场环境待检查')
        self.assertEqual(setup_summary(replace(idle, dirty=True)), '待核对项目配置')
        running = replace(idle, run_id='r', configuration_identity=('t', 'r', 'a'), saved_revision='b',
                          active_task_count=1, channels=(ChannelView(1, 'success', selected=True),
                                                       ChannelView(2, 'retry', selected=True),
                                                       ChannelView(3, 'running')))
        self.assertFalse(setup_summary(running))
        self.assertEqual(snapshot_summary(running), '与已保存版本不同')
        self.assertEqual(power_activity(running), '正在重试 1 台 · 正常 1 台')
        self.assertEqual(power_activity(replace(running, active_task_count=0, finished_text='结束于 10:15')),
                         '结束于 10:15')

    def test_round_totals_need_all_receipts_from_the_original_batch(self):
        from dataclasses import replace
        from src.models.workbench_presentation import ProjectView
        from src.services.power_run_overview import with_round_totals
        rows = [dict(channel=i, completed=68, success=68, failure=int(i == 1)) for i in (1, 3, 7)]
        evidence = dict(job_id='task', selected=(1, 3, 7), rows=rows, caught_up=True)
        project = ProjectView('p', '开关机', '开关机', 'T', 'running', '运行中', '—', '—', 68, '',
                              project_type='power_cycle', run_id='task', test_overview=evidence)
        view = with_round_totals(project)
        self.assertEqual((view.success_text, view.failure_text, view.attention_text), ('204 轮', '1 轮', '—'))
        for change in (dict(job_id='other'), dict(caught_up=False), dict(rows=rows[:2]),
                       dict(rows=[dict(rows[0], success=None), *rows[1:]])):
            incomplete = replace(project, test_overview=dict(evidence, **change))
            self.assertEqual(with_round_totals(incomplete).success_text, '—')
        command = replace(project, count_unit='条命令', success_count=4)
        self.assertEqual(with_round_totals(command).success_text, '4 条命令')

    def test_retained_channels_from_a_previous_run_are_not_aggregated(self):
        progress = {1: (5, 100, 'current'), 2: (90, 100, 'previous')}
        states = {1: ('running', ''), 2: ('success', '')}
        current, results = run_channel_snapshot(progress, states, [1])
        self.assertEqual(set(current), {1})
        self.assertNotIn(2, results)
        self.assertEqual(run_channel_snapshot(progress, states, None), ({}, {}))
        self.assertEqual(set(progress), {1, 2})

    def rows(self, progress, states=None, records=None):
        service = SimpleNamespace(lock=threading.RLock(), records=records or {})
        project = dict(project_id='p', name='test', state='running', active_task_count=1,
                       unknown_task_count=0, last_result='', updated_at=0)
        return workbench_projects(service, [project], {'p': (progress, states or {})})[0]

    def test_different_channel_rounds_do_not_become_a_single_percentage(self):
        row = self.rows({1: (10, 100, 'waiting'), 2: (30, 100, 'running')})
        self.assertIsNone(row['fraction'])
        self.assertIn('10–30', row['progress_text'])
        self.assertIn('正常 0', row['channel_text'])

    def test_equal_rounds_and_explicit_results_are_projected_without_mutation(self):
        progress = {1: (20, 100, 'complete'), 2: (20, 100, 'complete')}
        row = self.rows(progress, {1: ('success', ''), 2: ('failed', '')})
        self.assertEqual(row['fraction'], .2)
        self.assertIn('正常 1  失败 1', row['channel_text'])
        self.assertEqual(progress[1], (20, 100, 'complete'))

    def test_aging_capability_is_explicitly_presented_as_power_cycling(self):
        record = dict(project_id='p', state='running', operation='aging.start', started_at=1, updated_at=1)
        row = self.rows({}, records={'job': record})
        self.assertEqual(row['task_label'], '开关机挂测')
        self.assertIsNone(row['fraction'])
        self.assertIn('尚无', row['channel_text'])

    def test_invalid_historical_start_time_does_not_break_overview(self):
        record = dict(project_id='p', state='running', started_at='invalid', updated_at=1)
        self.assertEqual(self.rows({}, records={'job': record})['started_text'], '开始时间待核实')
