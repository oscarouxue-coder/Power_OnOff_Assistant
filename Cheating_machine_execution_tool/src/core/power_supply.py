from __future__ import annotations

import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from collections.abc import Callable, Iterable
from typing import Protocol

import serial
from src.core.host_resource_lock import HostResourceBusy, HostResourceLock
from src.models.power_channel_mapping import index_power_bindings


POWER_SUPPLY_BAUDRATE = 19200
POWER_ON_FRAME_INTERVAL_SECONDS = 1
POWER_CYCLE_OFF_DELAY_SECONDS = 1.5
POWER_CYCLE_ON_DELAY_SECONDS = 3.0
ALL_CHANNELS_OFF_FRAME = bytes((0x55, 0x00, 0xAD, 0x00, 0x00, 0xAD))


class SerialPort(Protocol):
    def write(self, data: bytes) -> int:
        ...

    def close(self) -> None:
        ...


SerialFactory = Callable[..., SerialPort]
OutputCallback = Callable[[str], None]
ChannelPoweredCallback = Callable[[int], None]


class PowerSupplyError(RuntimeError):
    """程控电源串口通信失败。"""


_queue_condition = threading.Condition()
_port_queues = {}


@contextmanager
def power_frame_access(port, *, stopped=lambda: False, timeout=30.0, on_wait=lambda: None):
    """Serialize one physical write, including open/close, across workers."""
    from src.core.host_resource_lock import physical_key
    port = physical_key('power:' + port).split(':', 1)[1]
    deadline = time.monotonic() + timeout
    ticket = object()
    guard = None
    waiting = False
    with _queue_condition:
        queue = _port_queues.setdefault(port, deque())
        queue.append(ticket)
    try:
        while True:
            if stopped():
                raise PowerSupplyError('等待程控电源期间已停止，未下发指令')
            if time.monotonic() >= deadline:
                raise PowerSupplyError(f'等待程控电源 {port.upper()} 超时，未下发指令')
            with _queue_condition:
                first = queue[0] is ticket
            if first:
                candidate = HostResourceLock(['power:' + port], namespace='power-frame-v1', reentrant=False)
                try:
                    guard = candidate.acquire()
                except HostResourceBusy:
                    pass
                else:
                    break
            if not waiting:
                on_wait()
                waiting = True
            with _queue_condition:
                _queue_condition.wait(0.05)
        if stopped():
            raise PowerSupplyError('等待程控电源期间已停止，未下发指令')
        yield
    finally:
        if guard is not None:
            guard.close()
        with _queue_condition:
            queue.remove(ticket)
            if not queue:
                _port_queues.pop(port, None)
            _queue_condition.notify_all()


def channel_power_frame(channel: int, powered_on: bool) -> bytes:
    """返回旧 Auto_Power_On_Off_Tool 使用的单通道开关帧。"""
    if not 1 <= channel <= 16:
        raise ValueError(f"程控电源通道必须在 1-16：{channel}")
    command = 0xA0 if powered_on else 0xA1
    checksum = (0xA1 if powered_on else 0xA0) ^ channel
    return bytes((0x55, 0x01, command, 0x00, channel, checksum))


class ProgrammablePowerSupply:
    """无界面程控电源控制器，协议与旧 Auto_Power_On_Off_Tool 保持一致。"""

    def __init__(
        self,
        port: str,
        *,
        baudrate: int = POWER_SUPPLY_BAUDRATE,
        serial_factory: SerialFactory = serial.Serial,
        sleep_fn: Callable[[float], None] = time.sleep,
        on_output: OutputCallback | None = None,
        on_write_attempt: Callable[[], None] | None = None,
        stopped: Callable[[], bool] = lambda: False,
    ) -> None:
        normalized_port = port.strip().upper()
        if not re.fullmatch(r"COM\d+", normalized_port):
            raise ValueError(f"程控电源串口格式不正确：{port}")
        if baudrate <= 0:
            raise ValueError(f"程控电源波特率必须为正数：{baudrate}")
        self.port = normalized_port
        self.baudrate = baudrate
        self._serial_factory = serial_factory
        self._sleep = sleep_fn
        self._on_output = on_output
        self._on_write_attempt = on_write_attempt
        self._stopped = stopped
        self._serial: SerialPort | None = None
        self._host_resource_lock = None

    def __enter__(self) -> "ProgrammablePowerSupply":
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        self.close()

    def open(self) -> None:
        if self._serial is not None:
            return
        try:
            self._host_resource_lock = HostResourceLock(["power:" + self.port]).acquire()
            self._serial = self._serial_factory(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=1,
                write_timeout=2,
            )
        except Exception as exc:
            if self._host_resource_lock:
                self._host_resource_lock.close()
                self._host_resource_lock = None
            raise PowerSupplyError(f"打开程控电源串口 {self.port} 失败：{exc}") from exc
        self._emit(f"已打开程控电源串口：{self.port}，{self.baudrate} 8N1。")

    def close(self) -> None:
        if self._serial is None:
            return
        try:
            self._serial.close()
        except Exception:
            if self._host_resource_lock:
                self._host_resource_lock.mark_cleanup_failed()
            raise
        else:
            if self._host_resource_lock:
                self._host_resource_lock.close()
                self._host_resource_lock = None
            self._emit(f"已关闭程控电源串口：{self.port}。")
        finally:
            self._serial = None

    def power_on_channels(
        self,
        channels: Iterable[int],
        *,
        on_channel_powered: ChannelPoweredCallback | None = None,
        off_delay_seconds: float = POWER_CYCLE_OFF_DELAY_SECONDS,
        on_delay_seconds: float = POWER_CYCLE_ON_DELAY_SECONDS,
    ) -> list[int]:
        """逐通道断电再上电；调用方可覆盖两个阶段的等待时间。"""
        selected = _normalize_channels(channels)
        for channel in selected:
            self._write_frame(channel_power_frame(channel, False), f"关闭通道 {channel}")
            self._sleep(float(off_delay_seconds))
            self._write_frame(channel_power_frame(channel, True), f"开启通道 {channel}")
            if on_channel_powered:
                on_channel_powered(channel)
            self._sleep(float(on_delay_seconds))
        return selected

    def turn_on_channels(
        self,
        channels: Iterable[int],
        *,
        on_channel_powered: ChannelPoweredCallback | None = None,
    ) -> list[int]:
        """仅开启指定通道，不发送任何关闭或全断电指令。"""
        return self._set_channels_power(channels, powered_on=True, on_channel_powered=on_channel_powered)

    def turn_off_channels(self, channels: Iterable[int]) -> list[int]:
        """仅关闭指定通道，不发送全断电指令。"""
        return self._set_channels_power(channels, powered_on=False)

    def write_channel(self, channel: int, powered_on: bool) -> None:
        action = '开启' if powered_on else '关闭'
        message = f"下发程控电源指令：{self.port}，CH{channel}，{'上电' if powered_on else '下电'}"
        self._write_frame(channel_power_frame(channel, powered_on), f'{action}通道 {channel}',
                          success_message=message)

    def _set_channels_power(
        self,
        channels: Iterable[int],
        *,
        powered_on: bool,
        on_channel_powered: ChannelPoweredCallback | None = None,
    ) -> list[int]:
        selected = _normalize_channels(channels)
        for index, channel in enumerate(selected):
            if index:
                self._sleep(POWER_ON_FRAME_INTERVAL_SECONDS)
            action = "开启" if powered_on else "关闭"
            self._write_frame(channel_power_frame(channel, powered_on), f"{action}通道 {channel}")
            if powered_on and on_channel_powered:
                on_channel_powered(channel)
        return selected

    def _write_frame(self, frame: bytes, action: str, *, success_message: str | None = None) -> None:
        if self._serial is None:
            with power_frame_access(self.port, stopped=self._stopped,
                                    on_wait=lambda: self._emit(f'等待程控电源串口：{self.port}')):
                self.open()
                try:
                    self._write_open_frame(frame, action, success_message=success_message)
                finally:
                    self.close()
        else:
            self._write_open_frame(frame, action, success_message=success_message)

    def _write_open_frame(self, frame: bytes, action: str, *, success_message: str | None = None) -> None:
        if self._serial is None:
            raise PowerSupplyError("程控电源串口未打开。")
        if self._on_write_attempt is not None:
            self._on_write_attempt()
        try:
            written = self._serial.write(frame)
        except Exception as exc:
            raise PowerSupplyError(f"{action}失败：{exc}") from exc
        if written != len(frame):
            raise PowerSupplyError(f"{action}写入不完整：期望 {len(frame)} 字节，实际 {written} 字节。")
        flush = getattr(self._serial, 'flush', None)
        if flush is not None:
            flush()
        self._emit(success_message if success_message is not None else
                   f"{action}：{' '.join(f'{value:02X}' for value in frame)}")

    def _emit(self, message: str) -> None:
        if self._on_output:
            self._on_output(message)


def _normalize_channels(channels: Iterable[int]) -> list[int]:
    selected: list[int] = []
    for channel in channels:
        if not isinstance(channel, int) or isinstance(channel, bool) or not 1 <= channel <= 16:
            raise ValueError(f"程控电源通道必须在 1-16：{channel}")
        if channel not in selected:
            selected.append(channel)
    if not selected:
        raise ValueError("至少需要选择一个程控电源通道。")
    return selected


class ProjectPowerRouter:
    """Translate project channels at the final write boundary.

    The existing supply owns per-frame locking and open/write/close. No
    physical port is opened while building the routing table.
    """

    def __init__(self, bindings, *, on_output=None, **supply_options):
        self._bindings = index_power_bindings(bindings)
        self._emit = on_output or (lambda _: None)
        self._options = supply_options

    def target(self, project_channel):
        if type(project_channel) is not int or project_channel not in self._bindings:
            raise PowerSupplyError(f'拒绝未登记项目通道 CH{project_channel} 的电源指令')
        return self._bindings[project_channel]

    def write_channel(self, project_channel, powered_on):
        binding = self.target(project_channel)
        if type(powered_on) is not bool:
            raise PowerSupplyError('电源动作必须明确为上电或下电')
        prefix = f'项目 CH{project_channel:02d}：'

        def output(message):
            dispatch = '下发程控电源指令：'
            if message.startswith(dispatch):
                message = dispatch + prefix + message[len(dispatch):]
            self._emit(message)

        supply = ProgrammablePowerSupply(binding.port, on_output=output, **self._options)
        supply.write_channel(binding.physical_channel, powered_on)
