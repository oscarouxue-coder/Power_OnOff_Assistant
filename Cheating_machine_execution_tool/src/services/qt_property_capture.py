"""Local operator workflow for confirmed pre-test property baselines."""
from dataclasses import replace
from pathlib import Path
import sqlite3
import uuid

from src.models.capabilities import CapabilityError, CapabilitySpec, object_schema
from src.services.property_consistency_config import load_property_login
from src.services.capability_jobs import TERMINAL
from src.services.property_consistency_history import PropertyHistory
from src.services.property_consistency_run import capture_baseline_rows, pretest_pairs


class QtPropertyCapture:
    def __init__(self, execution):
        self.execution = execution
        self.capabilities = execution.capabilities
        self.latest = self.editor = self.revision = ''
        self.confirmed = False
        token = dict(type='string', minLength=32, maxLength=32)
        for action, handler, fields, risk in (
            ('capture', self.capture, dict(token=token, revision=dict(type='string', minLength=64, maxLength=64)), 'active_read'),
            ('stop', self.stop, dict(token=token), 'modify'),
            ('confirm', self.confirm, dict(token=token), 'modify'),
        ):
            self.capabilities.registry.register(CapabilitySpec('property.editor.' + action,
                '挂测前属性基准 ' + action, '本机操作员确认的属性基准事务',
                object_schema(fields, tuple(fields)), handler, sources=('gui',), risk=risk,
                execution_mode='job' if action == 'capture' else 'sync',
                resource_requirements=('device-business', 'channel', 'adapter') if action == 'capture' else (),
                cancellation='cooperative' if action == 'capture' else 'none'))

    def _check_editor(self, token):
        if not token or token != self.execution.configuration.token:
            raise CapabilityError('editor_expired', '配置窗口已失效，请重新打开')

    def _directory(self):
        return self.execution.context.saved_root / 'Auto_power_on_off_tool/config'

    def capture(self, arguments, authority):
        token, revision = arguments['token'], arguments['revision']
        self._check_editor(token)
        self.execution._prepare_guard(own_configuration=token)
        if self.execution.other_jobs_active():
            raise CapabilityError('resource_busy', '其它项目正在执行设备任务，请等待收尾')
        if revision != self.execution.configuration._revision():
            raise CapabilityError('configuration_changed', '请重新加载并保存检测项配置')
        try:
            settings, pairs = pretest_pairs(self._directory(), current_rules=True)
            load_property_login(self._directory(), settings)
        except (OSError, ValueError) as error:
            raise CapabilityError('configuration_incomplete', str(error)) from None
        if not pairs:
            raise CapabilityError('configuration_incomplete', '请先启用并保存适用于参测 DUT 的属性检测项')
        numbers = tuple(sorted({target['channel'] for target, _, _ in pairs}))
        binding = self.execution._binding()
        self.execution._verify_nics(numbers, binding)
        operator = replace(authority, channels=numbers, operation_id=uuid.uuid4().hex)
        project = self.execution.context

        def recheck():
            self._check_editor(token)
            if revision != self.execution.configuration._revision():
                raise CapabilityError('configuration_changed', '基准采集前配置已变化')

        def run(context, snapshot, channels):
            context.stop.checkpoint()
            directory = Path(context.configuration_root) / 'Auto_power_on_off_tool/config'
            rows = capture_baseline_rows(project.identity.project_id, directory, numbers, context.stop,
                lambda line: context.event('property', line, dispatched=True), current_rules=True)
            ok = bool(rows) and all(row['state'] == 'BASELINE_CAPTURED' for row in rows) and not context.stop.is_set()
            error = ''
            if ok:
                try:
                    PropertyHistory(project.identity.project_id, project.history).clear_for_new_pretest_capture()
                except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                    ok = False
                    error = f'基准采集成功，但清空旧属性记录失败：{exc}'
                else:
                    context.event('property', '[属性一致性] 基准采集成功，已清空本项目属性历史和旧挂测前基准',
                                  dispatched=True)
            return dict(ok=ok, state='stopped' if context.stop.is_set() else 'succeeded' if ok else 'failed',
                        result=rows, error=error if error else '' if ok else '基准采集未完成，原基准保留')

        self.execution._admission_binding = binding
        try:
            started = self.capabilities.devices._job('property.editor.capture', {'channel_ids': list(numbers)},
                operator, run, precheck=recheck)
        finally:
            self.execution._admission_binding = None
        identifier = started['job_id']
        self.execution.jobs[identifier] = dict(authority=operator, after=0, status=None, channels={}, progress=None,
            title='挂测前属性基准采集', result_view='查看基准与结果', stop_available=True)
        self.latest = self.execution.latest = identifier
        self.editor, self.revision, self.confirmed = token, revision, False
        self.execution.parameters = ()
        self.execution._log('[属性一致性] 已提交挂测前基准采集', job_id=identifier)
        return self.snapshot()

    def _status(self):
        return (self.execution.jobs.get(self.latest, {}).get('status') or {})

    def snapshot(self):
        if not self.latest or self.editor != self.execution.configuration.token:
            return None
        status = self._status()
        state = status.get('state', 'queued')
        result = status.get('result') or {}
        active = state not in TERMINAL or (self.latest == self.execution.latest and not self.execution.idle)
        return dict(job_id=self.latest, state=state, active=active, confirmed=self.confirmed,
            rows=[{k: v for k, v in row.items() if k not in ('protected', 'scope')}
                  for row in result.get('result', ())], error=result.get('error', ''))

    def stop(self, arguments, authority):
        self._check_editor(arguments['token'])
        if self.latest and self.editor == arguments['token'] and self.snapshot()['active']:
            self.capabilities.jobs.cancel(self.latest, self.execution.jobs[self.latest]['authority'])
        return self.snapshot()

    def confirm(self, arguments, authority):
        token = arguments['token']
        self._check_editor(token)
        self.execution.configuration._guard(token)
        if self.editor != token or self.confirmed or not self.latest or self.revision != self.execution.configuration._revision():
            raise CapabilityError('configuration_changed', '采集结果已失效，请重新获取')
        view = self.snapshot()
        if not view or view['active'] or view['state'] != 'succeeded':
            raise CapabilityError('configuration_incomplete', '采集未全部完成，不能确认基准')
        rows = self._status()['result']['result']
        project = self.execution.context
        PropertyHistory(project.identity.project_id, project.history).save_capture(self.latest, rows)
        self.confirmed = True
        self.execution._log('[属性一致性] 已确认基准批次，等待保存项目配置')
        return dict(batch=self.latest, item_ids=sorted({row['item_id'] for row in rows}))
