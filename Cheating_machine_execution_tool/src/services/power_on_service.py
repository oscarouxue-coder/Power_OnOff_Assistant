from __future__ import annotations

import time
from collections.abc import Callable, Iterable

from src.models.ai_session_scope import dut_label
from line_check_assistant.network_ops import CommandResult
from src.core.power_supply import (
    POWER_CYCLE_OFF_DELAY_SECONDS,
    POWER_CYCLE_ON_DELAY_SECONDS,
    POWER_ON_FRAME_INTERVAL_SECONDS,
    POWER_SUPPLY_BAUDRATE,
    ProgrammablePowerSupply,
    ProjectPowerRouter,
    SerialFactory,
    channel_power_frame,
)
from src.models.power_channel_mapping import index_power_bindings


def set_mapped_channels_power(bindings, *, powered_on, on_output=None,
                              on_write_attempt=None, stopped=lambda: False,
                              serial_factory=None, sleep_fn=time.sleep):
    """Single action over saved physical bindings, preserving project order and spacing."""
    emit = on_output or (lambda _: None)
    action = '上电' if powered_on else '下电'
    try:
        indexed = index_power_bindings(bindings)
        if not indexed or type(powered_on) is not bool:
            raise ValueError('须明确选择已配置电源映射的项目通道及动作')
        options = dict(stopped=stopped, on_write_attempt=on_write_attempt, sleep_fn=sleep_fn)
        if serial_factory is not None:
            options['serial_factory'] = serial_factory
        router = ProjectPowerRouter(indexed.values(), on_output=emit, **options)
        for index, channel in enumerate(indexed):
            if stopped():
                raise RuntimeError('已停止，未继续下发后续电源指令')
            if index:
                sleep_fn(POWER_ON_FRAME_INTERVAL_SECONDS)
            if stopped():
                raise RuntimeError('已停止，未继续下发后续电源指令')
            router.write_channel(channel, powered_on)
        return CommandResult(True, f'程控电源已{action}：' + '、'.join(
            f'{dut_label(binding.project_channel)}→{binding.port}/CH{binding.physical_channel}'
            for binding in indexed.values()))
    except Exception as exc:
        message = f'程控电源{action}失败或停止：{exc}'
        emit(message)
        return CommandResult(False, message)


def _skip_when_power_serial_port_is_empty(
    serial_port: str,
    emit: Callable[[str], None],
) -> CommandResult | None:
    if (serial_port or "").strip():
        return None
    message = "未选择程控电源 COM 口。请手动重启样机后，再进行后续步骤；不会向任何 COM 口下发指令。"
    emit(message)
    return CommandResult(True, message)


def power_on_selected_channels(
    serial_port: str,
    channels: Iterable[int],
    *,
    wait_seconds: float = 0,
    on_output: Callable[[str], None] | None = None,
    on_channel_powered: Callable[[int], None] | None = None,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    off_delay_seconds: float = POWER_CYCLE_OFF_DELAY_SECONDS,
    on_delay_seconds: float = POWER_CYCLE_ON_DELAY_SECONDS,
) -> CommandResult:
    """仅对指定通道执行断电再上电，不发送全部断电帧。"""

    def emit(message: str) -> None:
        if on_output:
            on_output(message)

    skipped = _skip_when_power_serial_port_is_empty(serial_port, emit)
    if skipped is not None:
        return skipped
    started_at = monotonic_fn()
    try:
        selected_channels = list(channels)
        if not selected_channels:
            raise ValueError("至少需要选择一个程控电源通道。")
        for channel in selected_channels:
            channel_power_frame(channel, True)
        options = {
            "baudrate": POWER_SUPPLY_BAUDRATE,
            "sleep_fn": sleep_fn,
            "on_output": emit,
        }
        if serial_factory is not None:
            options["serial_factory"] = serial_factory
        with ProgrammablePowerSupply(serial_port, **options) as supply:
            selected = supply.power_on_channels(
                selected_channels,
                on_channel_powered=on_channel_powered,
                off_delay_seconds=off_delay_seconds,
                on_delay_seconds=on_delay_seconds,
            )
        remaining = max(0.0, float(wait_seconds) - (monotonic_fn() - started_at))
        if remaining:
            emit(f"程控电源指令已完成，继续等待样机启动：{remaining:.1f} 秒。")
            sleep_fn(remaining)
        channel_text = "、".join(str(channel) for channel in selected)
        return CommandResult(True, f"程控电源已直接上电：{serial_port.upper()}，通道 {channel_text}。")
    except Exception as exc:
        return CommandResult(False, f"程控电源直接上电失败：{exc}")


def turn_on_selected_channels(
    serial_port: str,
    channels: Iterable[int],
    *,
    wait_seconds: float = 0,
    on_output: Callable[[str], None] | None = None,
    on_channel_powered: Callable[[int], None] | None = None,
    on_write_attempt: Callable[[], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> CommandResult:
    """间隔开启指定通道，不执行断电或单通道关闭。"""
    return _set_selected_channels_power(
        serial_port,
        channels,
        powered_on=True,
        wait_seconds=wait_seconds,
        on_output=on_output,
        on_channel_powered=on_channel_powered,
        on_write_attempt=on_write_attempt,
        stopped=stopped,
        serial_factory=serial_factory,
        sleep_fn=sleep_fn,
    )


def turn_off_selected_channels(
    serial_port: str,
    channels: Iterable[int],
    *,
    on_output: Callable[[str], None] | None = None,
    on_write_attempt: Callable[[], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> CommandResult:
    """间隔关闭指定通道，不发送全断电指令。"""
    return _set_selected_channels_power(
        serial_port,
        channels,
        powered_on=False,
        on_output=on_output,
        on_write_attempt=on_write_attempt,
        stopped=stopped,
        serial_factory=serial_factory,
        sleep_fn=sleep_fn,
    )


def _set_selected_channels_power(
    serial_port: str,
    channels: Iterable[int],
    *,
    powered_on: bool,
    wait_seconds: float = 0,
    on_output: Callable[[str], None] | None = None,
    on_channel_powered: Callable[[int], None] | None = None,
    on_write_attempt: Callable[[], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    serial_factory: SerialFactory | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> CommandResult:

    def emit(message: str) -> None:
        if on_output:
            on_output(message)

    skipped = _skip_when_power_serial_port_is_empty(serial_port, emit)
    if skipped is not None:
        return skipped
    try:
        selected_channels = list(channels)
        if not selected_channels:
            raise ValueError("至少需要选择一个程控电源通道。")
        for channel in selected_channels:
            channel_power_frame(channel, powered_on)
        options = {
            "baudrate": POWER_SUPPLY_BAUDRATE,
            "sleep_fn": sleep_fn,
            "on_output": emit,
        }
        if on_write_attempt is not None:
            options["on_write_attempt"] = on_write_attempt
        if stopped is not None:
            options["stopped"] = stopped
        if serial_factory is not None:
            options["serial_factory"] = serial_factory
        with ProgrammablePowerSupply(serial_port, **options) as supply:
            if powered_on:
                selected = supply.turn_on_channels(selected_channels, on_channel_powered=on_channel_powered)
            else:
                selected = supply.turn_off_channels(selected_channels)
        startup_wait = max(0.0, float(wait_seconds))
        if startup_wait:
            emit(f"全部{'开启' if powered_on else '关闭'}指令已完成，继续等待：{startup_wait:.1f} 秒。")
            sleep_fn(startup_wait)
        channel_text = "、".join(str(channel) for channel in selected)
        action = "上电" if powered_on else "下电"
        return CommandResult(True, f"程控电源已{action}：{serial_port.upper()}，通道 {channel_text}。")
    except Exception as exc:
        action = "上电" if powered_on else "下电"
        return CommandResult(False, f"程控电源{action}失败：{exc}")
