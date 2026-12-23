"""Local selection for the original one-shot power on/off services."""
from dataclasses import dataclass

from src.models.ai_session_scope import dut_label
from line_check_assistant.network_ops import adapter_alias_from_display
from src.core.serial_inventory import normalize_com_port
from src.models.capabilities import CapabilityError, CapabilitySpec, object_schema
from src.models.project_review import ReviewRequired
from src.models.channel_resource_options import POWER_SERIAL_OPTIONS
from line_check_assistant.config_store import ChannelConfig
from src.models.power_channel_mapping import resolve_power_bindings
from src.services.power_on_service import turn_off_selected_channels, turn_on_selected_channels, set_mapped_channels_power
from src.services.workspace_resources import power_channel_keys, power_binding_keys, power_registration_enabled


CAPABILITY = 'power.qt_single'
POWER_ACTIONS = {'up': '上电', 'down': '下电'}


@dataclass(frozen=True)
class SinglePowerSelection:
    binding: str
    configured_port: str
    numbers: tuple
    detected_ports: tuple
    power_bindings: tuple = ()
    independent: bool = False


@dataclass(frozen=True)
class SinglePowerTarget:
    port: str
    action: str
    binding: str


class QtSinglePower:
    def __init__(self, execution):
        self.execution = execution
        self.approval = None

    def register(self):
        self.execution.capabilities.registry.register(CapabilitySpec(CAPABILITY, '单次自动上/下电',
            '仅本机确认，使用原指定通道的电源服务，空电源口仅记录人工重启确认。',
            object_schema({'token': dict(type='string', minLength=32, maxLength=32)}, ['token']),
            self._execute, risk='dangerous', execution_mode='job', resource_requirements=('device-business', 'power'),
            sources=('gui',)))

    def selection(self, detected_ports):
        execution = self.execution
        execution._prepare_guard()
        binding = execution._binding()
        data = execution._snapshot()
        if execution._binding() != binding:
            raise ReviewRequired('configuration_changed', '读取时配置已变化，请重新核对电源和通道', 'channels', 'power')
        numbers = tuple(int(channel['section'].rsplit('_', 1)[1]) for channel in data['channels'] if channel['enabled'])
        if not numbers or len(set(numbers)) != len(numbers) or any(not 1 <= number <= 16 for number in numbers):
            raise ReviewRequired('invalid_target', '请先勾选并保存有效通道，再执行单次上/下电', 'channels', 'enabled')
        configured = normalize_com_port(data['power_serial_port'])
        rows = [ChannelConfig(**row) for row in data['channels']]
        independent = any(row.power_com is not None or row.power_channel is not None for row in rows)
        mappings = resolve_power_bindings(rows, configured)
        return SinglePowerSelection(binding, configured, numbers, tuple(detected_ports), mappings, independent)

    def preview(self, target, detected_ports):
        selected = self.selection(detected_ports)
        if selected.binding != target.binding:
            raise ReviewRequired('configuration_changed', '项目或通道配置已变化，请重新打开单次上/下电', 'single_power', 'port')
        if target.action not in POWER_ACTIONS or target.port != selected.configured_port:
            raise ReviewRequired('invalid_target', '只能使用项目已保存的电源映射，请重新打开并核对', 'single_power', 'port')
        action = POWER_ACTIONS[target.action]
        targets = '、'.join(f'DUT{number:02d}' for number in selected.numbers)
        summary = f'项目：{self.execution.context.identity.name}\n通道：{targets}\n操作：{action}\n'
        if selected.power_bindings:
            verb = '开启' if target.action == 'up' else '关闭'
            summary += '程控电源：\n' + '\n'.join(f'DUT{b.project_channel:02d} → {b.port}/CH{b.physical_channel}' for b in selected.power_bindings)
            summary += f'\n仅{verb}所列通道，按所列顺序执行，相邻命令间隔 1 秒。'
        else:
            summary += '程控电源：未选择\n请手动重启上述样机。确认后只记录人工操作，无串口指令。'
        return selected, summary

    def dispatch(self, confirmation, authority):
        self.approval = (confirmation, authority)
        try:
            return self.execution.capabilities.execute(CAPABILITY, {'token': confirmation.token}, authority)
        finally:
            self.approval = None

    def _execute(self, arguments, authority):
        if self.approval is None or self.approval[0].token != arguments['token'] or self.approval[1] != authority:
            raise CapabilityError('approval_required', '须从当前项目的单次上/下电界面确认')
        confirmation = self.approval[0]
        target = confirmation.power_target
        execution = self.execution
        numbers = confirmation.channel_ids
        data = execution._snapshot()
        rows = [ChannelConfig(**row) for row in data['channels']]
        independent = any(row.power_com is not None or row.power_channel is not None for row in rows)
        mappings = resolve_power_bindings(rows, data['power_serial_port'])
        if target.port != normalize_com_port(data['power_serial_port']):
            raise CapabilityError('configuration_changed', '确认目标与保存的电源映射不一致')
        aliases = {int(c['section'].rsplit('_', 1)[1]): adapter_alias_from_display(c['adapter_alias'] or c['vlan_name'])
                   for c in data['channels'] if c['enabled']}

        def recheck():
            execution._prepare_guard()
            if execution.workspace_close_requested() or execution._binding() != target.binding:
                raise CapabilityError('configuration_changed', '准入前项目已关闭或配置已变化，未执行单次上/下电')

        resources = ['device-business', *(f'channel:{number}' for number in numbers)]
        from src.services.line_check_resources import project_dut_keys
        resources.extend(project_dut_keys(execution.context, numbers))
        adapters = {}
        if mappings:
            named = tuple(number for number in numbers if aliases.get(number))
            if named:
                adapters = execution._verify_nics(named, target.binding)
            resources.extend('adapter:' + aliases[number].casefold() for number in named)
            configured = normalize_com_port(data['power_serial_port'])
            if (execution.workspace.projects.power_resources is not None and configured == target.port
                    and power_registration_enabled(execution.context.saved_root / 'Auto_power_on_off_tool/config')):
                resources.extend(power_binding_keys(mappings))
            else:
                resources.extend('power:' + b.port for b in mappings)

        def run(context):
            context.stop.checkpoint()
            if execution.workspace_close_requested():
                return dict(ok=False, state='stopped', message='工作区正在关闭，未执行单次上/下电')
            if not mappings:
                message = '操作员已确认手动重启，未向串口发送指令'
                context.event('power_manual', message)
                return dict(ok=True, state='succeeded', message=message, manual=True)
            def mark_write_attempt():
                if not context.dispatched:
                    context.event('power', '开始写入程控电源指令', dispatched=True)

            context.event('power', f'调用单次{POWER_ACTIONS[target.action]}服务：' + '、'.join(
                f'{dut_label(b.project_channel)}→{b.port}/CH{b.physical_channel}' for b in mappings))
            options = dict(on_output=lambda line: context.event('power', line),
                           on_write_attempt=mark_write_attempt, stopped=context.stop.is_set)
            if independent:
                result = set_mapped_channels_power(mappings, powered_on=target.action == 'up', **options)
            else:
                engine = turn_on_selected_channels if target.action == 'up' else turn_off_selected_channels
                result = engine(target.port, numbers, **options)
            state, message = 'succeeded', result.message
            if not result.ok:
                state = 'unknown' if context.dispatched else 'stopped' if context.stop.is_set() else 'failed'
                if not context.dispatched:
                    message += '；程控电源指令未下发'
            context.event('power', message)
            return dict(ok=result.ok, state=state, message=message, dispatched=context.dispatched)

        result = execution.capabilities.jobs.start(CAPABILITY, dict(channel_ids=list(numbers), port=target.port,
            action=target.action, target_binding=target.binding), authority, resources, run, recheck=recheck)
        return result, adapters
