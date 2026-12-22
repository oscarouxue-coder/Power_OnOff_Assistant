"""One explicit local business request, frozen target set and original job receipt."""
import re

from src.models.ai_session_scope import DUT_PREFIX, dut_label, dut_labels, source_identity
from src.models.ai_actions import ActionAssessment
from src.models.ai_diagnostics import DiagnosticTarget
from src.models.dut_config_models import DUT_WIFI_BANDS
from src.services.ai_chat_targets import fingerprint as target_fingerprint, same_thread
from src.models.capabilities import CapabilityError, object_schema
from src.services.ai_capability_adapter import AiCapabilityAdapter, FAST_CAPABILITIES
from src.services.ai_pc_conversation import PcConversationExecutor
from src.services.capability_jobs import TERMINAL
from src.services.chat_business_inputs import WaitingForBusinessInput
from src.services.qt_version_chat_receipts import version_result, version_submission


BUSINESS_OPERATIONS = {'查询版本': 'query_device_version', '固件升级': 'start_firmware_upgrade',
               '配置WAN': 'configure_wan', '上电': 'power_on', '下电': 'power_off',
               '挂测': 'start_aging_test', '全流程': 'start_test_pipeline',
               '预备测试': 'start_pretest', '写参': 'write_sample_parameters', '查询WAN': 'query_wan',
               '查询TELNET': 'dut.telnet.query', '开启TELNET': 'dut.telnet.enable',
               '查询2.4G': 'dut.wifi_2g.query', '配置2.4G': 'dut.wifi_2g.configure',
               '查询5G': 'dut.wifi_5g.query', '配置5G': 'dut.wifi_5g.configure',
               '查询6G': 'dut.wifi_6g.query', '配置6G': 'dut.wifi_6g.configure',
               '查询语音': 'dut.voice.query', '配置语音': 'dut.voice.configure',
               '查询TR069': 'dut.tr069.query', '配置TR069': 'dut.tr069.configure'}
_CHANNELS = rf'{DUT_PREFIX}\s*[0-9]+(?:\s*[、,，和与及]\s*{DUT_PREFIX}\s*[0-9]+)*'
_VERSION_CHANNELS = _CHANNELS
RESULT = '查看任务结果'
JOB_STATES = {'queued': '排队中', 'running': '执行中', 'stop_requested': '正在停止',
              'succeeded': '已完成', 'failed': '失败', 'stopped': '已停止', 'unknown': '待核实', 'skipped': '已跳过'}
OPERATION_LABELS = {tool: name for name, tool in BUSINESS_OPERATIONS.items()}
_RECONCILE = re.compile(
    r'^(?:帮我)?核对(?:原任务|上一笔任务|上个任务|任务\s+(?P<job>[0-9a-f]{32}))'
    r'(?:的?结果)?(?:[，,\s]+目标(?:软件)?版本[：:\s]+(?P<version>[^\s，,。]{1,100}))?[。？?]?$', re.I)
_RECONCILE_READ = {'firmware.upgrade': 'device.version', 'dut.wan.configure': 'dut.wan.query'}
_WAN_READ_FIELDS = ('mode', 'service_type', 'vlan_id', 'multicast_vlan_id', 'vlan_priority',
                    'port_bind', 'mtu', 'nat_enabled', 'access_type', 'ip_protocol', 'ipv4_type',
                    'ipv4_address', 'ipv4_netmask', 'ipv4_gateway', 'ipv4_primary_dns', 'ipv4_secondary_dns',
                    'ipv6_type', 'ipv6_address', 'ipv6_prefix', 'ipv6_gateway', 'ipv6_primary_dns', 'ipv6_secondary_dns')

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
        rf'(?:可以\s*)?(?:请|帮我|麻烦)?\s*(?:帮我\s*)?(?:再|继续)?\s*(?:查询|核对|查看|查|读取)\s*'
        rf'(?:一下\s*)?({_VERSION_CHANNELS})\s*(?:的\s*)?(?:样机\s*(?:的\s*)?)?'
        rf'(?:系统软件|内部软件|软件|软|系统|固件)?版本(?:信息)?(?:吗)?[？?。]?', text, re.I)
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


def reconciliation_request(text):
    return _RECONCILE.fullmatch(text.strip())


def _readback_lines(original, observed, expected_version):
    arguments = original['request']['arguments']
    channels = arguments.get('channel_ids', ())
    items = (observed.get('result') or {}).get('items', ())
    if original['capability_id'] == 'firmware.upgrade':
        by_channel = {item['channel']: item for item in items if item.get('status') == 'succeeded' and 'channel' in item}
        result = []
        for channel in channels:
            values = [row.get('software_version') for section, row in by_channel.items()
                      if str(section).rsplit('_', 1)[-1].lstrip('0') == str(channel)]
            version = values[0] if len(values) == 1 else None
            if not version:
                outcome = '软件版本未读到'
            elif not expected_version:
                outcome = f'当前软件版本 {version}，缺少已核实的目标版本'
            else:
                relation = '一致' if version == expected_version else '不一致'
                outcome = f'当前软件版本 {version}，与提供的目标版本 {expected_version} {relation}'
            result.append(f'DUT{channel:02d} · {outcome}')
        return result
    settings = arguments.get('settings') or {}
    if len(channels) != 1 or len(items) != 1 or not items[0].get('ok') or settings.get('operation') != 'modify':
        return ['请在原任务记录中按 DUT 核对连接及明确修改的字段。']
    index = str(settings.get('connection_index') or '')
    connections = [row for row in items[0].get('connections', ()) if index and str(row.get('index')) == index]
    if len(connections) != 1:
        return ['查询回执无法唯一核对原 WAN 连接。']
    row, = connections
    lines = []
    for field in _WAN_READ_FIELDS:
        if field in settings:
            actual = row.get(field)
            state = '未读到' if actual is None or actual == '' else '一致' if actual == settings[field] else '不一致'
            lines.append(f'{field} · {state}')
    return lines or ['原请求没有可直接核对的字段。']


class QtNativeBusinessAdapter(AiCapabilityAdapter):
    def review_request(self, identifier, action, stop):
        session = self.owner.store.chat(identifier)
        name = session['qt_business_tool']
        if name == 'query_device_version':
            return ActionAssessment('unknown', '固定版本读取；登录后可能执行已配置指令，请核对样机登录及目标通道')
        if session.get('qt_business_arguments') is None or name in ('power_on', 'power_off'):
            return ActionAssessment('dangerous', '请核对本次业务及目标通道')
        profile = self.owner._profile(session)
        return self.owner._review_action(identifier, action, profile, self.owner.store.key(profile), stop)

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
            def review(action):
                return self.review_request(identifier, action, stop)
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
            from src.models.capabilities import validate_schema
            validate_schema(arguments, dict(self.service.registry.get(capability).input_schema, required=[]))
            operation = self._operation(identifier, capability, arguments)
            store.update_chat(identifier, native_dispatch=dict(capability=capability, operation=operation))
        try:
            receipt = super().execute(identifier, name, params, stop, executor, review)
        except WaitingForBusinessInput:
            store.update_chat(identifier, native_dispatch=None)
            raise
        except CapabilityError as error:
            self._save_admission(identifier, error.result())
            raise
        job = receipt.get('job_id')
        if job:
            with store.lock:
                store.update_chat(identifier, native_job_id=job,
                                  native_job_state=store.chat(identifier).get('native_job_state') or receipt.get('state'))
                label = task_description(session, arguments)
                reply = (version_submission(receipt, channels) if capability == 'device.version'
                         else f'已接到{label}任务，正在准备执行。')
                changed = store.save_job_reply(identifier, job, self.owner.redactor.text(reply), initial=True)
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
        if row['capability_id'] == 'device.version':
            text = self.format_receipt(row)
        elif state in TERMINAL:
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

    def reconciliation_text(self, session, request, *, archived=False):
        store = self.owner.store
        rows = []
        capabilities = set(_RECONCILE_READ) | set(_RECONCILE_READ.values())
        for row in store.chats():
            if (not same_thread(row, session) or source_identity(row.get('source')) != source_identity(None)
                    or (row.get('profile') or {}).get('protocol') == 'zcode'):
                continue
            dispatched = row.get('native_dispatch') or {}
            if dispatched.get('capability') in capabilities:
                receipt = self.receipt(row['id'])
                if receipt is not None:
                    targets = tuple(sorted(target_fingerprint(DiagnosticTarget(**t)) for t in row.get('batch_targets', ())))
                    rows.append((receipt, targets))
        requested = request['job']
        originals = [(receipt, targets) for receipt, targets in rows if receipt['capability_id'] in _RECONCILE_READ
                     and (not requested or receipt['job_id'] == requested.lower())]
        if not originals:
            return '本会话没有匹配的固件升级或 WAN 修改任务。可在任务历史核对原任务编号。'
        original, targets = max(originals, key=lambda item: item[0]['created'])
        args = original['request']['arguments']
        lines = [f"原任务 {original['job_id']} · {JOB_STATES[original['state']]}",
                 '原目标 ' + dut_labels(args.get('channel_ids', ()))]
        stage = original.get('stage')
        if stage:
            lines.append('最后记录阶段 ' + _UPGRADE_STAGES.get(stage, stage))
        if args.get('firmware_sha256'):
            lines.append('固件文件 SHA256 ' + args['firmware_sha256'])
        if original['state'] not in TERMINAL:
            return '\n'.join(lines + ['任务尚未结束，请继续查看原回执。'])
        reads = [row for row, binding in rows if targets and targets == binding and row['state'] == 'succeeded'
                 and row['capability_id'] == _RECONCILE_READ[original['capability_id']]
                 and row['created'] >= original['updated']]
        if reads:
            observed = max(reads, key=lambda row: row['created'])
            lines.append('依据 ' + observed['job_id'] + ' 的查询回执：')
            lines.extend(_readback_lines(original, observed, request['version']))
        else:
            label = '版本查询' if original['capability_id'] == 'firmware.upgrade' else 'WAN 查询'
            lines.append(f'缺少原任务结束后、目标一致的成功{label}回执。')
            if not archived:
                query = '查询' + dut_labels(args.get('channel_ids', ())) + ('的版本' if original['capability_id'] == 'firmware.upgrade' else '的 WAN')
                lines.append(f'可在本会话发送「{query}」，沿用现有授权和预检。')
            if archived or original['state'] == 'unknown':
                lines.append('请在任务历史交由本机负责人核实原任务及资源状态。')
        if original['state'] == 'unknown':
            lines.append('原任务保留待核实，由本机负责人在任务历史确认结果及依据。')
        return '\n'.join(lines)

    @staticmethod
    def format_receipt(row):
        if row['capability_id'] == 'device.version':
            if row['state'] in TERMINAL:
                return version_result(row)
            return version_submission(row, row['request']['arguments']['channel_ids'])
        lines = [f"原任务 {row['job_id']} · {row['state']} · {row.get('stage', '')}"]
        result = row.get('result') or {}
        if isinstance(result, dict):
            operation = row['capability_id'].split('.')
            if (len(operation) == 3 and operation[0] == 'dut' and operation[1] in DUT_WIFI_BANDS
                    and operation[2] in ('query', 'configure')):
                band = DUT_WIFI_BANDS[operation[1]]
                summaries = []
                for item in result.get('items', ()):
                    status = item.get('settings')
                    detail = item.get('message', '')
                    if status:
                        detail = (f"SSID {status['ssid_index']} · {status['ssid']} · {status['security_mode']} · "
                                  f"信道 {status['channel']} · {status['channel_bandwidth']} · "
                                  f"{status['operating_mode']} · 功率 {status['transmit_power']}%")
                    elif item.get('ssid'):
                        detail = f"{item['ssid']} · {detail}"
                    if 'channel' in item:
                        summaries.append(f"{dut_label(item['channel'])} · {band} WiFi · {detail}")
                if summaries:
                    return '\n'.join(summaries)
                if result.get('error'):
                    return str(result['error'])
            if row['capability_id'] == 'dut.wan.query':
                for item in result.get('items', ()):
                    lines.append('WAN 连接：' + ('、'.join(item.get('connection_names', ())) or item.get('message', '无连接')))
            if result.get('error'):
                lines.append(str(result['error']))
            if row['capability_id'].startswith('onu.'):
                if result.get('message'):
                    lines.append(str(result['message']))
                for item in (*result.get('onus', ()), *result.get('registered_onus', ())):
                    lines.append(' · '.join(str(item[k]) for k in ('serial_number', 'pon_interface', 'state') if item.get(k)))
                if row['capability_id'] == 'onu.register' and row['state'] == 'succeeded':
                    lines.append('OLT 启动配置另行保存。')
            if row['capability_id'] == 'firmware.upgrade':
                if result.get('notice'):
                    lines.append(str(result['notice']))
                lines.extend(f"{item['vlan']} · {item['message']}" for item in result.get('items', ()) if item.get('message'))
        if row.get('stage') == 'process_interrupted':
            lines.append('程序中断，设备实际结果待核实。')
        lines.extend(str(event['message']) for event in row.get('events', ())[-12:] if event.get('message'))
        return '\n'.join(lines)
