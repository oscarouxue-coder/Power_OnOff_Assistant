"""Bind the editor draft and this confirmation's selected DUTs to one pretest job."""
from dataclasses import asdict, dataclass, field, replace
import time
import uuid

from line_check_assistant.config_store import ChannelConfig
from line_check_assistant.test_item_config_store import ExpectedSegment, OrderConfig, OrderItem, TelnetSettings
from src.models.ai_session_scope import dut_labels
from src.models.capabilities import CapabilityError, CapabilitySpec, object_schema
from src.models.command_checks import (checks_for_channel, describe, has_dut_expectations,
    validate as validate_command_checks)
from src.models.test_item_pretest_models import PretestRequest, PretestResult
from src.services.capability_configuration_service import configuration_schema
from src.services.capability_device_services import CHANNEL_PROPERTIES
from src.services.command_check_service import resolve_command_dut_channels
from src.services.line_check_resources import verify_network_resources
from src.services.project_status_service import result_state
from src.services.property_pretest import (PropertyPretestResult, draft_property_items, require_property_baselines,
    resolve_property_checks, run_property_checks, saved_property_login)
from src.services.telnet_post_login_service import describe_telnet_post_login
from src.services.test_item_pretest_service import prepare_pretest_draft, prepare_pretest_request, run_pretest


def _channel_number(channel):
    return int(channel.section.rsplit('_', 1)[1])


def _review_targets(request, property_targets=None):
    property_targets = property_targets or {}
    per_dut = [item for item in request.command_checks or () if has_dut_expectations(item)]
    targets = []
    telnet = request.telnet
    for channel in request.channels:
        number = _channel_number(channel)
        command_count = len(request.commands_for(channel))
        destination = channel.device_manage_ip
        if command_count:
            destination += f':{telnet.port}'
        target = dict(number=number, adapter=channel.vlan_name or channel.adapter_alias,
            source=channel.network_card_ip, destination=destination, command_count=command_count)
        properties = property_targets.get(channel.section)
        if properties:
            target.update(property_count=len(properties.checks), property_blockers=properties.blockers())
        details = [f"{item['name']}\n{item['command']}\n{describe(item)}"
                   for item in checks_for_channel(per_dut, number, request.dut_channels)]
        if details:
            text = '\n\n'.join(details)
            target['expectations'] = text.replace(telnet.password, '***') if telnet.password else text
        targets.append(target)
    return tuple(targets)


@dataclass(frozen=True)
class PretestConfirmation:
    token: str
    editor: str
    binding: str
    created: float
    request: PretestRequest = field(repr=False)
    property_items: tuple = field(repr=False)
    property_targets: dict = field(repr=False)


class QtPretest:
    def __init__(self, execution):
        self.execution = execution
        self.capabilities = execution.capabilities
        self.pending = None
        self.latest = ''
        text = dict(type='string', minLength=32, maxLength=32)
        session = dict(token=text)
        for name, handler, fields, risk in (
            ('preview', self.preview, dict(session, revision=dict(type='string', minLength=64, maxLength=64),
                telnet=configuration_schema('telnet'), order=configuration_schema('order'),
                command_checks=dict(type='object', additionalProperties=True),
                property_consistency=dict(type='object', additionalProperties=True)), 'read'),
            ('execute', self.execute, dict(session, confirmation=text, **CHANNEL_PROPERTIES), 'dangerous'),
            ('cancel', self.cancel, session, 'read'),
            ('stop', self.stop, session, 'modify'),
        ):
            self.capabilities.registry.register(CapabilitySpec('pretest.editor.' + name, '本机预备测试',
                '本机确认后使用编辑器当前快照执行单次预备测试',
                object_schema(fields, tuple(key for key in fields if key not in
                    ('order', 'command_checks', 'property_consistency', 'telnet'))),
                handler, sources=('gui',), risk=risk, execution_mode='job' if name == 'execute' else 'sync',
                cancellation='cooperative' if name == 'execute' else 'none',
                resource_requirements=('device-business', 'channel', 'adapter') if name == 'execute' else ()))

    def _check(self, token):
        if not token or self.execution.configuration.token != token:
            raise CapabilityError('editor_expired', '测试项配置窗口已失效')

    def _directory(self):
        return self.execution.context.saved_root / 'Auto_power_on_off_tool/config'

    def _prepare_guard(self, token):
        self._check(token)
        if self.execution.workspace_close_requested():
            raise CapabilityError('closing', '工作区正在退出，未启动预备测试')
        self.execution._prepare_guard(own_configuration=token)

    @property
    def candidate_ids(self):
        if self.pending is None:
            raise CapabilityError('confirmation_expired', '预备测试确认已失效，请重新核对')
        return tuple(_channel_number(channel) for channel in self.pending.request.channels)

    def preview(self, arguments, authority):
        token = arguments['token']
        self.pending = None
        self._prepare_guard(token)
        if arguments['revision'] != self.execution.configuration._revision():
            raise CapabilityError('configuration_changed', '项目配置已变化，请重新加载后核对草稿')
        binding = self.execution._binding()
        data = self.execution._snapshot()
        channels = [ChannelConfig(**row) for row in data['channels'] if row['enabled']]
        telnet = TelnetSettings(**arguments['telnet']) if 'telnet' in arguments else None
        order = OrderConfig(0, [OrderItem(command=item.get('command', '').strip(), retry_times=1,
            expected_segments=[ExpectedSegment(**segment) for segment in item.get('expected_segments', ())])
            for item in arguments.get('order', {}).get('items', ())])
        try:
            checks = None
            dut_channels = {}
            if 'command_checks' in arguments:
                checks = tuple(item for item in validate_command_checks(arguments['command_checks'])['items'] if item['enabled'])
                dut_channels = resolve_command_dut_channels(self._directory(), checks)
                order = OrderConfig(0, [])
            property_items = draft_property_items(arguments.get('property_consistency'))
            property_targets = resolve_property_checks(self.execution.context, self._directory(), channels, property_items)
            request = prepare_pretest_draft(channels, order, telnet, command_checks=checks, dut_channels=dut_channels,
                                            property_channels=property_targets)
        except (OSError, ValueError) as error:
            raise CapabilityError('configuration_incomplete', str(error)) from None
        if self.execution._binding() != binding:
            raise CapabilityError('configuration_changed', '预检期间项目配置已变化')
        targets = _review_targets(request, property_targets)
        numbers = {target['number'] for target in targets}
        if len(numbers) != len(targets) or not numbers.issubset(range(1, 17)):
            raise CapabilityError('invalid_target', '样机编号重复或超出范围，请核对通道配置')
        confirmation = uuid.uuid4().hex
        self.pending = PretestConfirmation(confirmation, token, binding, time.monotonic(), request,
                                           property_items, property_targets)
        self.execution._log(f'[Qt预备测试] 已校验草稿，等待本机确认本次测试样机（可选 {len(targets)} 台）')
        has_commands = any(row['command_count'] for row in targets)
        risk = '将准备网卡并登录所选样机。'
        if has_commands:
            risk += '命令可能改变设备状态。'
        risk += '当前草稿不会自动保存。'
        return dict(confirmation=confirmation, project_name=self.execution.context.identity.name,
            command_count=request.command_count, property_count=len(property_items),
            post_login=describe_telnet_post_login(telnet) if has_commands else '',
            risk=risk, targets=targets)

    def execute(self, arguments, authority):
        pending, self.pending = self.pending, None
        token = arguments['token']
        self._prepare_guard(token)
        if (not pending or pending.token != arguments['confirmation'] or pending.editor != token
                or time.monotonic() - pending.created > 120):
            raise CapabilityError('confirmation_expired', '预备测试确认已失效，请重新核对')
        draft = pending.request
        selected = set(arguments['channel_ids'])
        channels = tuple(channel for channel in draft.channels if _channel_number(channel) in selected)
        if not selected or len(channels) != len(selected):
            raise CapabilityError('invalid_target', '所选样机不在本次预备测试的候选范围内，请重新核对')
        project = self.execution.context
        property_targets = {channel.section: pending.property_targets[channel.section] for channel in channels
                            if channel.section in pending.property_targets}

        def recheck_baselines():
            current = resolve_property_checks(project, self._directory(), channels, pending.property_items)
            require_property_baselines(current)
            if current != property_targets:
                raise ValueError('属性检测目标或基准已变化，请重新确认预备测试')

        try:
            require_property_baselines(property_targets)
            recheck_baselines()
            property_login = saved_property_login(self._directory()) if property_targets else None
            request = prepare_pretest_request(channels, draft.order, draft.telnet, command_checks=draft.command_checks,
                                              dut_channels=draft.dut_channels, property_channels=property_targets)
        except (OSError, ValueError) as error:
            raise CapabilityError('configuration_incomplete', str(error)) from None
        numbers = tuple(_channel_number(channel) for channel in request.channels)
        active_channels = tuple(channel for channel in request.channels
                                if channel.section in property_targets or request.commands_for(channel))
        active = tuple(_channel_number(channel) for channel in active_channels)
        aliases = self.execution._verify_nics(active, pending.binding, network_operation='预备测试')
        coordinator = self.execution.workspace.resources
        network_keys = verify_network_resources(project, active_channels, coordinator, aliases, '预备测试')
        resources = (*network_keys, *(f'channel:{number}' for number in active))
        operator = replace(authority, operation_id=pending.token, channels=numbers)

        def recheck_network():
            self.execution._verify_nics(active, pending.binding, expected=aliases,
                                        network_operation='预备测试', register=False)
            current_keys = verify_network_resources(project, active_channels, coordinator, aliases, '预备测试')
            if set(current_keys) != set(network_keys):
                raise CapabilityError('configuration_changed', '预备测试网卡地址在准入时变化，请重新核对')

        def recheck():
            self._prepare_guard(token)
            try:
                recheck_baselines()
            except (OSError, ValueError) as error:
                raise CapabilityError('configuration_incomplete', str(error)) from None
            recheck_network()
            self.execution._log(f'[Qt预备测试] 已锁定并复核 {dut_labels(active)} 的设备及网卡资源')

        def run(context, snapshot, channels):
            context.stop.checkpoint()
            recheck_network()
            context.event('pretest', f'对 {dut_labels(active)} 执行已确认的检测，每项一次', dispatched=True)

            def emit(text, tag, **fields):
                context.event('pretest.' + tag if tag else 'pretest', text, **fields)

            skipped = tuple(number for number in numbers if number not in active)
            if skipped:
                emit(f'[预备测试] 跳过 {dut_labels(skipped)}：没有适用的检测项', 'warning')
            properties = run_property_checks(request.channels, property_targets, property_login, aliases,
                                             context.stop.event, emit)
            command_total = sum(len(request.commands_for(channel)) for channel in request.channels)
            commands = PretestResult(command_total)
            if command_total and not context.stop.is_set():
                commands = run_pretest(request, context.stop.event, emit)
            outcome = result_state(commands)
            if properties.failed:
                outcome = 'failed'
            elif properties.passed and outcome == 'skipped':
                outcome = 'succeeded'
            state = 'stopped' if context.stop.is_set() else 'skipped' if outcome == 'unchecked' else outcome
            return dict(ok=state == 'succeeded', state=state, outcome=outcome,
                        result=asdict(commands), property_result=asdict(properties))

        self.execution._admission_binding = pending.binding
        try:
            started = self.capabilities.devices._job('pretest.start', {'channel_ids': list(numbers)}, operator, run,
                recorded_extra={'source': 'editor_draft', 'command_count': request.command_count,
                                'property_count': sum(len(target.checks) for target in property_targets.values())},
                precheck=recheck, verified_resources=resources)
        finally:
            self.execution._admission_binding = None
        identifier = started['job_id']
        self.execution.jobs[identifier] = dict(authority=operator, after=0, status=None, channels={}, progress=None,
            title='预备测试', result_view='查看测试项配置和项目日志')
        self.latest = self.execution.latest = identifier
        self.execution.parameters = ()
        self.execution._log(f'[Qt预备测试] 已确认并提交 {dut_labels(numbers)}，共 {len(numbers)} 台', job_id=identifier)
        return identifier

    def cancel(self, arguments, authority):
        self._check(arguments['token'])
        self.pending = None
        self.execution._log('[Qt预备测试] 操作员取消，未启动任务', 'WARN')

    def stop(self, arguments, authority):
        self._check(arguments['token'])
        if self.latest and self.latest == self.execution.latest:
            return self.execution.stop(self.latest)
        return {}

    def snapshot(self):
        identifier = self.latest
        if not identifier or identifier != self.execution.latest:
            return '', '', False, ''
        status = self.execution.jobs[identifier]['status'] or {}
        result = status.get('result')
        if not isinstance(result, dict):
            result = {}
        state = status.get('state', 'queued')
        counts = result.get('result')
        keys = ('total', 'executed', 'passed', 'failed', 'unchecked', 'device_errors')
        has_command_counts = isinstance(counts, dict) and all(
            type(counts.get(key)) is int and counts[key] >= 0 for key in keys)
        if has_command_counts:
            message = (f"共 {counts['total']} 条，已下发 {counts['executed']}，成功 {counts['passed']}，"
                       f"失败 {counts['failed']}，未校验 {counts['unchecked']}，"
                       f"未执行 {counts['total'] - counts['executed']}，设备异常 {counts['device_errors']}。")
        else:
            message = result.get('error', '')
        properties = result.get('property_result')
        property_keys = ('total', 'passed', 'failed')
        if isinstance(properties, dict) and properties.get('total') and all(
                type(properties.get(key)) is int and properties[key] >= 0 for key in property_keys):
            summary = PropertyPretestResult(*(properties[key] for key in property_keys)).summary()
            message = (('命令检测 ' + message + ' · ') if has_command_counts and counts['total'] else '') + summary
        active = not self.execution.idle
        if state == 'skipped' and result.get('outcome') == 'unchecked':
            state = 'unchecked'
        return identifier, state, active, message
