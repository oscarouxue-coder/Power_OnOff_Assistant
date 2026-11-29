"""One explicit local business request, frozen target set and original job receipt."""
import re

from src.models.ai_session_scope import DUT_PREFIX, dut_labels
from src.models.ai_actions import ActionAssessment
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


def job_label(name, channels, state):
    states = {'succeeded': '已完成', 'failed': '失败', 'stopped': '已停止', 'unknown': '待核实', 'skipped': '已跳过'}
    return ' · '.join(filter(None, (dut_labels(channels), name, states.get(state, state))))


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
        if name not in ('query_device_version', 'power_on', 'power_off'):
            return False
        executor = PcConversationExecutor(stop, self.owner.emit)
        try:
            self.owner.emit(f'[Ai助手] 受理本地业务 {name}，按已确认通道权限执行原业务预检')
            params = dict(channel_ids=[t['channel'] for t in session['batch_targets']])
            assessment = (ActionAssessment('unknown', '固定版本读取；登录后可能执行已配置指令，请核对样机登录及目标通道')
                          if name == 'query_device_version' else
                          ActionAssessment('dangerous', '请核对本次业务及目标通道'))
            receipt = self.execute(identifier, name, params, stop, executor, lambda _: assessment)
            if receipt.get('job_id'):
                self.owner.message(identifier, 'system', '已准入原业务任务 ' + receipt['job_id'] + '，等待实际结果。', 'progress')
            else:
                reason = receipt.get('error') or receipt.get('notice') or '未取得业务准入回执。'
                self.owner.message(identifier, 'assistant', '版本查询未执行：' + reason
                                   if name == 'query_device_version' else reason)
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
        receipt = super().execute(identifier, name, params, stop, executor, review)
        job = receipt.get('job_id')
        if job:
            store.update_chat(identifier, native_job_id=job)
        elif receipt.get('dispatched') is False:
            store.update_chat(identifier, native_terminal=receipt.get('action_state') or '未下发')
        return receipt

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
        if row is None or row['state'] not in TERMINAL:
            return False
        kind = 'native_job:' + row['job_id']
        if not any(m.get('kind') == kind for m in self.owner.store.chat_items(identifier)):
            self.owner.message(identifier, 'assistant', self.format_receipt(row), kind)
        session = self.owner.store.chat(identifier)
        label = next((name for name, tool in BUSINESS_OPERATIONS.items() if tool == session.get('qt_business_tool')), row['capability_id'])
        channels = [target['channel'] for target in session.get('batch_targets', ())]
        self.owner.store.update_chat(identifier, native_terminal=row['state'], qt_job_label=job_label(label, channels, row['state']))
        return True

    def status_text(self, identifier):
        row = self.receipt(identifier)
        if not row:
            return '未查到原业务任务的准入回执；请核对审批和执行日志。'
        return self.format_receipt(row)

    @staticmethod
    def format_receipt(row):
        lines = [f"原任务 {row['job_id']} · {row['state']} · {row.get('stage', '')}"]
        result = row.get('result') or {}
        if isinstance(result, dict):
            if row['capability_id'] == 'device.version' and result.get('items'):
                lines.append(result_table(result['items']))
            if result.get('error'):
                lines.append(str(result['error']))
        lines.extend(str(event['message']) for event in row.get('events', ())[-12:] if event.get('message'))
        return '\n'.join(lines)
