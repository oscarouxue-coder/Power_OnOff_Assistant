"""Project-channel identity and independently configured physical power output.

An absent per-row field means legacy configuration, not an empty binding.
Resolve the entire enabled project before selecting any execution subset.
"""
from dataclasses import dataclass
import re

from src.models.ai_session_scope import dut_label, dut_labels


@dataclass(frozen=True)
class PowerChannelBinding:
    project_channel: int
    port: str
    physical_channel: int

    def __post_init__(self):
        if (type(self.project_channel) is not int or not 1 <= self.project_channel <= 16
                or type(self.physical_channel) is not int or not 1 <= self.physical_channel <= 16
                or not isinstance(self.port, str) or not re.fullmatch(r'COM[1-9]\d*', self.port)):
            raise ValueError('电源绑定须包含有效项目通道、COM及物理通道')


def index_power_bindings(bindings):
    """Fail before dispatch if an immutable execution mapping is ambiguous."""
    result, physical = {}, set()
    for binding in bindings:
        if not isinstance(binding, PowerChannelBinding):
            raise ValueError('无效电源绑定')
        key = (binding.port, binding.physical_channel)
        if binding.project_channel in result or key in physical:
            raise ValueError('项目电源映射存在重复通道')
        result[binding.project_channel] = binding
        physical.add(key)
    return result


def resolve_power_bindings(channels, legacy_port='', *, explicit=False):
    rows = tuple(channels)
    explicit = explicit or any(row.power_com is not None or row.power_channel is not None for row in rows)
    legacy_port = (legacy_port or '').strip().upper()
    if explicit and legacy_port:
        raise ValueError('独立电源映射不能与旧全局电源 COM 同时配置')
    bindings, unconfigured, seen = [], [], {}
    enabled = [row for row in rows if row.enabled]
    project_numbers = set()
    for row in enabled:
        number = int(row.section.rsplit('_', 1)[1])
        name = f'项目 {dut_label(number)}'
        if type(number) is not int or not 1 <= number <= 16:
            raise ValueError(f'{name}：项目通道须在1至16范围内')
        if number in project_numbers:
            raise ValueError(f'{name}：项目通道重复')
        project_numbers.add(number)
        if explicit:
            if row.power_com is None or row.power_channel is None:
                raise ValueError(f'{name}：缺少独立电源映射字段')
            port = row.power_com.strip().upper()
            physical = str(row.power_channel).strip()
        else:
            port, physical = legacy_port, str(number) if legacy_port else ''
        if not port and not physical:
            unconfigured.append(number)
            continue
        if not re.fullmatch(r'COM[1-9]\d*', port) or not re.fullmatch(r'(?:[1-9]|1[0-6])', physical):
            raise ValueError(f'{name}：须同时配置有效电源 COM 和物理 CH1–CH16，或两项均留空')
        key = (port, int(physical))
        if key in seen:
            raise ValueError(f'{name} 与项目 {dut_label(seen[key])} 重复使用 {port}/CH{physical}')
        seen[key] = number
        bindings.append(PowerChannelBinding(number, port, int(physical)))
    if bindings and unconfigured:
        missing = dut_labels(unconfigured)
        raise ValueError(f'项目 {missing} 未配置电源；已启用通道必须全部配置或全部留空')
    if explicit:
        supplies = {binding.port for binding in bindings}
        for row in enabled:
            port = row.serial_port.strip().upper()
            if not port:
                from line_check_assistant.network_ops import adapter_alias_from_display
                from src.core.serial_transport import vlan_to_serial_port
                try:
                    port = vlan_to_serial_port(adapter_alias_from_display(row.vlan_name or row.adapter_alias))
                except ValueError:
                    pass
            if port in supplies:
                raise ValueError(f'{dut_label(row.section)}：样机串口与程控电源 COM 冲突')
    return tuple(bindings)
