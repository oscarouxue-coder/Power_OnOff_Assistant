"""One explicit local business request, frozen target set and original job receipt."""
import re

from src.models.ai_session_scope import DUT_PREFIX, dut_labels
from src.models.ai_actions import ActionAssessment
from src.models.ai_diagnostics import DiagnosticTarget
from src.services.ai_chat_targets import fingerprint as target_fingerprint
from src.models.capabilities import CapabilityError, object_schema
from src.services.ai_capability_adapter import AiCapabilityAdapter, FAST_CAPABILITIES
from src.services.ai_pc_conversation import PcConversationExecutor
from src.services.ai_version_query_service import result_table
from src.services.capability_jobs import TERMINAL


BUSINESS_OPERATIONS = {'查询版本': 'query_device_version', '固件升级': 'start_firmware_upgrade',
               '配置WAN': 'configure_wan', '上电': 'power_on', '下电': 'power_off',
               '挂测': 'start_aging_test', '全流程': 'start_test_pipeline',
               '预备测试': 'start_pretest', '写参': 'write_sample_parameters', '查询WAN': 'query_wan',
               '查询TELNET': 'dut.telnet.query', '开启TELNET': 'dut.telnet.enable',
               '查询2.4G': 'dut.wifi_2g.query', '配置2.4G': 'dut.wifi_2g.configure',
               '查询5G': 'dut.wifi_5g.query', '配置5G': 'dut.wifi_5g.configure',
               '查询语音': 'dut.voice.query', '配置语音': 'dut.voice.configure',
               '查询TR069': 'dut.tr069.query', '配置TR069': 'dut.tr069.configure'}
_CHANNELS = rf'{DUT_PREFIX}\s*[0-9]+(?:\s*[、,，和与及]\s*{DUT_PREFIX}\s*[0-9]+)*'
_VERSION_CHANNELS = _CHANNELS
RESULT = '查看任务结果'
JOB_STATES = {'queued': '排队中', 'running': '执行中', 'stop_requested': '正在停止',
              'succeeded': '已完成', 'failed': '失败', 'stopped': '已停止', 'unknown': '待核实', 'skipped': '已跳过'}
OPERATION_LABELS = {tool: name for name, tool in BUSINESS_OPERATIONS.items()}

_UPGRADE_STAGES = {
    'preparing': '正在准备升级', 'engine': '正在执行升级流程', 'entering_boot': '正在进入 Boot',
    'preparing_transfer': '正在准备固件传输环境', 'waiting_tftp_request': 'TFTP 已监听，正在等待设备请求固件',
    'transferring': '正在传输固件', 'flashing_requested': '正在触发设备升级',
    'flash_markers_observed': '已检测到 done 和 write 标记', 'waiting_reboot': '正在等待设备重启',
    'engine_verification': '正在核对设备上线状态', 'verification_skipped': '已跳过最终系统登录',
    'engine_result': '正在汇总升级结果',
}


def task_description(session, arguments):
    name = session['qt_business_tool']
    operation = OPERATION_LABELS.get(name, name)
    if name == 'start_firmware_upgrade' and arguments.get('upgrade_type'):
        method = arguments.get('transfer_method', '').replace('Tftp指令', 'TFTP 指令')
        operation = method + arguments['upgrade_type']
    channels = dut_labels(t['channel'] for t in session['batch_targets'])
    return f'{channels} 的{operation}'


def job_label(name, channels, state):
    return ' · '.join(filter(None, (dut_labels(channels), name, JOB_STATES.get(state, state))))


def business_list_entry(root, session):
    draft = root.get('business_draft')
    if draft:
        targets = draft['targets']
        return (job_label(OPERATION_LABELS.get(draft['operation'], '设备业务'), targets, ''),
                '等待补充参数' if targets else '等待选择设备')
    if root.get('qt_receipt_choices'):
        return '', '等待选择任务'
    if session.get('routing_pending'):
        return '', '等待选择设备'
    operator_jobs = session.get('qt_operator_jobs')
    if operator_jobs:
        label = next(iter(operator_jobs.values())) if len(operator_jobs) == 1 else f'{len(operator_jobs)} 项业务任务'
        return label, '等待任务回执'
    name = session.get('qt_business_tool')
    saved_label = session.get('qt_job_label', '')
    if name not in OPERATION_LABELS:
        return saved_label, ''
    channels = [t['channel'] for t in session.get('batch_targets', ())]
    terminal = session.get('native_terminal')
    label = job_label(OPERATION_LABELS[name], channels, '')
    if session.get('native_job_id'):
        state = terminal if terminal in TERMINAL else session.get('native_job_state')
        if terminal in TERMINAL:
            label = job_label(OPERATION_LABELS[name], channels, terminal)
        return saved_label or label, JOB_STATES.get(state, '已受理')
    if saved_label:
        return saved_label, ''
    # Older records used the action outcome for both preflight and task completion.
    if name == 'start_firmware_upgrade' and session.get('qt_firmware_confirmation'):
        return label, '等待固件适配确认'
    code = session.get('qt_admission_code')
    if code == 'previous_result_unknown' or terminal == 'unknown':
        return label, '待核实'
    if code in ('resource_busy', 'serial_busy'):
        return label, '资源占用'
    if code == 'compatibility_confirmed':
        return label, '已确认适配'
    if terminal:
        return label, {'blocked': '未获批准', 'rejected': '已拒绝', 'cancelled': '已取消'}.get(terminal, '未启动')
    return label, ''


def local_business_request(text):
    text = text.strip()
    natural = re.fullmatch(
        rf'(?:请|帮我|麻烦)?\s*(?:帮我\s*)?(?:再|继续)?\s*(?:查询|核对|查看|查|读取)\s*'
        rf'(?:一下\s*)?({_VERSION_CHANNELS})\s*(?:的\s*)?(?:样机\s*(?:的\s*)?)?'
        rf'(?:系统软件|内部软件|软件|软|系统|固件)?版本(?:信息)?[？?。]?', text, re.I)
    if natural:
        operation, targets = '查询版本', natural[1]
    elif text.startswith('/业务'):
        operations = '|'.join(map(re.escape, BUSINESS_OPERATIONS))
        match = re.fullmatch(rf'/业务\s+({operations})\s+({_CHANNELS})(?:\s+([^\n]+))?', text, re.I)
        if not match:
            raise ValueError('请使用“/业务 操作 DUT03、DUT04 参数”，操作支持' + '、'.join(BUSINESS_OPERATIONS))
        operation, targets = match[1].upper(), match[2]
        if match[3] and operation in ('上电', '下电', '查询版本'):
            raise ValueError('请求含额外条件，请核实条件后再提交明确业务。')
    else:
        return None
    numbers = tuple(int(x) for x in re.findall(r'\d+', targets))
    if len(set(numbers)) != len(numbers) or any(not 1 <= n <= 16 for n in numbers):
        raise ValueError('目标无效：请提供不重复的 DUT01 至 DUT16。')
    return BUSINESS_OPERATIONS[operation], numbers


class QtNativeBusinessAdapter(AiCapabilityAdapter):
    def fixed_request(self, identifier, stop):
        session = self.owner.store.chat(identifier)
        name = session['qt_business_tool']
        prepared = session.get('qt_business_arguments')
        if prepared is None and name not in ('query_device_version', 'power_on', 'power_off'):
            return False
        executor = PcConversationExecutor(stop, self.owner.emit)
        try:
            self.owner.emit(f'[Ai助手] 受理本地业务 {name}，按已确认通道权限执行原业务预检')
            params = dict(prepared or {}, channel_ids=[t['channel'] for t in session['batch_targets']])
            if name.startswith('dut.'):
                params = dict(capability_id=name, arguments=params)
                name = 'execute_capability'
            assessment = (ActionAssessment('unknown', '固定版本读取；登录后可能执行已配置指令，请核对样机登录及目标通道')
                          if name == 'query_device_version' else
                          ActionAssessment('dangerous', '请核对本次业务及目标通道'))
            def review(action):
                if prepared is None or name in ('power_on', 'power_off', 'query_device_version'):
                    return assessment
                profile = self.owner._profile(session)
                return self.owner._review_action(identifier, action, profile, self.owner.store.key(profile), stop)
            try:
                receipt = self.execute(identifier, name, params, stop, executor, review)
            except CapabilityError as error:
                receipt = error.result()
                if not self.owner.store.chat(identifier).get('native_dispatch'):
                    self._save_admission(identifier, receipt)
            if prepared is not None and receipt.get('code') in ('firmware_not_found', 'invalid_firmware'):
                # A rejected preflight is safe to correct in the same thread. A job
                # receipt, unknown result or rejected approval must never reopen it.
                store = self.owner.store
                with store.lock:
                    root = self.owner.router.chat_targets.root(session)
                    if (root.get('thread_execution') == identifier and not root.get('business_draft')
                            and root.get('dut_selection') == session.get('qt_request_selection')):
                        targets = {str(t['channel']): target_fingerprint(DiagnosticTarget(**t))
                                   for t in session['batch_targets']}
                        question = receipt['error'] + '，请提供新的固件路径。'
                        store.update_chat(root['id'], business_draft=dict(operation=name, targets=targets,
                            arguments={k: v for k, v in prepared.items() if k != 'firmware_path'},
                            request='更正固件路径', question=question))
                        receipt['error'] = question
            if not receipt.get('job_id'):
                self.owner.store.update_chat(identifier, qt_business_notice=receipt.get('error') or receipt.get('notice'))
            if receipt.get('error'):
                self.owner.emit('[Ai助手] 业务未完成：' + str(receipt['error']))
            if not receipt.get('job_id'):
                reason = receipt.get('error') or receipt.get('notice') or '未取得业务准入回执。'
                if receipt.get('confirmation'):
                    firmware = receipt.get('firmware') or {}
                    reason += ('\n' + dut_labels(params['channel_ids']) + ' · ' + str(firmware.get('path', ''))
                               + '\nSHA256 ' + str(firmware.get('sha256', '')) + '\n' + receipt['confirmation'])
                self.owner.message(identifier, 'assistant', '版本查询未执行：' + reason
                                   if name == 'query_device_version' else reason, 'business_feedback')
            self.owner.store.update_chat(identifier, status='可继续')
            return True
        finally:
            executor.close()

    def tools_for(self, identifier, text):
        session = self.owner.store.chat(identifier)
        if session.get('native_dispatch'):
            return []
        name = session['qt_business_tool']
        if name.startswith('dut.') and name in BUSINESS_OPERATIONS.values():
            spec = self.service.registry.get(name)
            params = object_schema(dict(capability_id=dict(type='string', enum=[name]),
                                        arguments=spec.input_schema), ('capability_id', 'arguments'))
            return [dict(name='execute_capability', description=spec.description, parameters=params)]
        return [self.service.registry.tool_schema(FAST_CAPABILITIES[name][0], name)]

    def authority(self, identifier, operation_id='query', approved=False):
        session = self.owner.store.chat(identifier)
        if not self.owner.local_business_active(session):
            raise CapabilityError('target_changed', '原项目通道、会话或诊断授权已变化，请在聊天权限入口核对当前模型及通道。')
        return super().authority(identifier, operation_id, approved)

    def execute(self, identifier, name, params, stop, executor, review):
        store = self.owner.store
        with store.lock:
            session = store.chat(identifier)
            requested = session.get('qt_business_tool')
            if name == 'execute_capability':
                capability, arguments = params.get('capability_id'), params.get('arguments')
                matches = capability == requested and isinstance(arguments, dict) and capability in BUSINESS_OPERATIONS.values()
            else:
                matches = name == requested and name in FAST_CAPABILITIES and name in BUSINESS_OPERATIONS.values()
                capability, arguments = (FAST_CAPABILITIES[name][0] if matches else None), params
            if not matches:
                raise CapabilityError('tool_forbidden', '本次请求仅允许指定业务。')
            channels = tuple(t['channel'] for t in session['batch_targets'])
            if tuple(arguments.get('channel_ids') or ()) != channels:
                raise CapabilityError('target_changed', '工具参数与本次确认的通道不一致。')
            if session.get('native_dispatch'):
                raise CapabilityError('already_requested', '本会话已处理过本次请求，请查看原任务结果。')
            self.service.registry.validate(capability, arguments)
            operation = self._operation(identifier, capability, arguments)
            store.update_chat(identifier, native_dispatch=dict(capability=capability, operation=operation))
        try:
            receipt = super().execute(identifier, name, params, stop, executor, review)
        except CapabilityError as error:
            self._save_admission(identifier, error.result())
            raise
        job = receipt.get('job_id')
        if job:
            with store.lock:
                store.update_chat(identifier, native_job_id=job,
                                  native_job_state=store.chat(identifier).get('native_job_state') or receipt.get('state'))
                label = task_description(session, arguments)
                changed = store.save_job_reply(identifier, job, self.owner.redactor.text(
                    f'已接到{label}任务，正在准备执行。'), initial=True)
            if changed:
                self.owner.notify(identifier)
        elif receipt.get('dispatched') is False:
            self._save_admission(identifier, receipt)
        return receipt

    def _save_admission(self, identifier, receipt):
        state = receipt.get('action_state') or '未准入'
        if state == 'blocked' and receipt.get('action_id'):
            state = self.owner.store.action(receipt['action_id'])['state']
        fields = dict(native_terminal=state, qt_admission_code=receipt.get('code'),
                      qt_business_notice=receipt.get('error') or receipt.get('notice'))
        if receipt.get('code') == 'compatibility_confirmation_required':
            fields['qt_firmware_confirmation'] = receipt.get('confirmation')
        self.owner.store.update_chat(identifier, **fields)

    def receipt(self, identifier):
        session = self.owner.store.chat(identifier)
        saved = session.get('native_dispatch')
        if not saved:
            return None
        # Receipt lookup uses the original identity. It never requires device access.
        authority = super().authority(identifier, operation_id=saved['operation'])
        return self.service.jobs.find(saved['capability'], authority)

    def publish_terminal(self, identifier):
        row = self.receipt(identifier)
        if row is None:
            return False
        session = self.owner.store.chat(identifier)
        arguments = (row.get('request') or {}).get('arguments') or session.get('qt_business_arguments') or {}
        description = task_description(session, arguments)
        state = row['state']
        if state in TERMINAL:
            outcome = '结果待核实' if state == 'unknown' else JOB_STATES[state]
            text = f'{description} · {outcome}\n' + self.format_receipt(row)
        elif state == 'stop_requested':
            text = f'{description}已请求停止，正在等待安全停止。'
        elif state == 'queued':
            text = f'已接到{description}任务，正在准备执行。'
        else:
            stage = _UPGRADE_STAGES.get(row.get('stage')) if row['capability_id'] == 'firmware.upgrade' else None
            if stage and len(session['batch_targets']) > 1:
                stage = '最近任务进度：' + stage
            text = description + '，' + (stage or '正在执行') + '。'
        changed = self.owner.store.save_job_reply(identifier, row['job_id'], self.owner.redactor.text(text))
        if row['state'] not in TERMINAL:
            if session.get('native_job_state') == row['state']:
                return changed
            self.owner.store.update_chat(identifier, native_job_state=row['state'], native_job_id=row['job_id'])
            return True
        if session.get('native_terminal') == state:
            return True
        label = OPERATION_LABELS.get(session.get('qt_business_tool'), row['capability_id'])
        channels = [target['channel'] for target in session.get('batch_targets', ())]
        self.owner.store.update_chat(identifier, native_job_id=row['job_id'], native_terminal=row['state'],
                                     qt_job_label=job_label(label, channels, row['state']))
        return True

    def status_text(self, identifier):
        row = self.receipt(identifier)
        if not row:
            notice = self.owner.store.chat(identifier).get('qt_business_notice')
            return notice or '未查到原业务任务的准入回执；请核对审批和执行日志。'
        return self.format_receipt(row)

    @staticmethod
    def format_receipt(row):
        lines = [f"原任务 {row['job_id']} · {row['state']} · {row.get('stage', '')}"]
        result = row.get('result') or {}
        if isinstance(result, dict):
            if row['capability_id'] == 'device.version' and result.get('items'):
                lines.append(result_table(result['items']))
            if row['capability_id'] == 'dut.wan.query':
                for item in result.get('items', ()):
                    lines.append('WAN 连接：' + ('、'.join(item.get('connection_names', ())) or item.get('message', '无连接')))
            if result.get('error'):
                lines.append(str(result['error']))
            if row['capability_id'] == 'firmware.upgrade':
                if result.get('notice'):
                    lines.append(str(result['notice']))
                lines.extend(f"{item['vlan']} · {item['message']}" for item in result.get('items', ()) if item.get('message'))
        if row.get('stage') == 'process_interrupted':
            lines.append('程序中断，设备实际结果待核实。')
        lines.extend(str(event['message']) for event in row.get('events', ())[-12:] if event.get('message'))
        return '\n'.join(lines)
