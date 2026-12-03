from __future__ import annotations

import threading
import time
import uuid
import re
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from contextlib import nullcontext
from src.models.upgrade_stop import UpgradeStopped
from .upgrade_stop_service import StopAwareSerialSession, stopped_result
from pathlib import Path
from typing import Callable, Iterable

from line_check_assistant.network_ops import CommandResult, prepare_network_for_sample
from src.config import DEFAULT_LOG_DIR
from src.core import SerialSessionManager, TftpServerHandle, upload_firmware, vlan_to_serial_port, wait_for_bindable_ip
from src.core.power_supply import (
    POWER_CYCLE_OFF_DELAY_SECONDS,
    POWER_CYCLE_ON_DELAY_SECONDS,
    ProgrammablePowerSupply,
)
from src.models import FullPackageUpgradeRequest, SerialSettings
from .power_on_service import power_on_selected_channels
from src.models.boot_entry import BOOT_ENTRY_SDMC
from .sdmc_boot_entry import enter_sdmc_boot
from .web_gateway_upgrade_service import TRANSFER_WEB_GATEWAY, start_gateway_upgrade


TRANSFER_TFTP_COMMAND = "Tftp指令"
TRANSFER_TFTP_PUT = "Tftp Put"
TFTP_PUT_DEVICE_IP = "192.168.1.1"
POWER_RECYCLE_AFTER_UPGRADE_SECONDS = 90
POWER_ON_SETTLE_SECONDS = 120
POST_TFTP_NO_FACTORY_SETTLE_SECONDS = 3
UPGRADE_POWER_OFF_DELAY_SECONDS = 1.0
UPGRADE_POWER_ON_DELAY_SECONDS = 1.0
BOOT_LOGIN_TIMEOUT_SECONDS = 600
# 首次发送计入每台三次尝试的总预算。
TFTP_COMMAND_TIMEOUT_SECONDS = 600
TFTP_COMMAND_MAX_RETRIES = 3
TFTP_COMMAND_RETRY_DELAY_SECONDS = 1.0
TFTP_PUT_TIMEOUT_SECONDS = 600
FINAL_LOGIN_TIMEOUT_SECONDS = 1200
TFTP_SUBNET_MASK = "255.255.255.0"
TFTP_BIND_READY_TIMEOUT_SECONDS = 15.0
BOOT_USERNAME = "telecomadmin"
BOOT_PASSWORD = "nE7jA%5m"
FACTORY_RESET_COMMAND = "firstboot -y;reboot"
BOOT_USERNAME_PROMPTS = ("username:", "user name:")
BOOT_PASSWORD_PROMPTS = ("passvord:", "password:")
BOOT_LOGIN_RESULT_PROMPTS = ("#", ">", "login incorrect", "incorrect")
TFTP_PUT_BOOT_RESULT_PROMPTS = ("=>", "ecnt>", "u-boot>", "#", ">", "username:", "user name:")
BOOT_USERNAME_STABILITY_SECONDS = 1.0

# _display() 使用 decode(errors="replace"),无效 UTF-8 字节会渲染为该字符。
# 检测到该字符即视为响应包含乱码字节。
GARBLED_REPLACEMENT_MARKER = "�"
GARBLED_LOGIN_RESULT_PROMPTS = ("#", ">", "ecnt>", "u-boot>")


def _looks_like_garbled_response(text: str) -> bool:
    """粗略判断：响应中包含 UTF-8 解码失败标记即视为乱码。"""
    return bool(text) and GARBLED_REPLACEMENT_MARKER in text


@dataclass(frozen=True)
class FullPackageUpgradeItemResult:
    request: FullPackageUpgradeRequest
    result: CommandResult


class UpgradePowerCycleCoordinator:
    """按程控电源 COM 口串行化短暂断电/上电帧，启动等待在锁外并行进行。

    同一批次复用供电控制对象，每条指令使用独立串口打开及关闭周期。
    调用方仍在批次结束后调用 `close()`，或用 `with` 语法自动收尾。
    """

    def __init__(
        self,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        supply_factory: Callable[..., ProgrammablePowerSupply] = ProgrammablePowerSupply,
    ) -> None:
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._supply_factory = supply_factory
        self._locks: dict[str, threading.Lock] = {}
        self._supplies: dict[str, ProgrammablePowerSupply] = {}
        self._locks_guard = threading.Lock()

    def __enter__(self) -> "UpgradePowerCycleCoordinator":
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        self.close()

    def _get_supply(
        self,
        port: str,
        on_output: Callable[[str], None] | None,
    ) -> ProgrammablePowerSupply:
        with self._locks_guard:
            supply = self._supplies.get(port)
            if supply is None:
                supply = self._supply_factory(port, on_output=on_output)
                self._supplies[port] = supply
            return supply

    def power_on_channel(
        self,
        serial_port: str,
        channel: int,
        *,
        wait_seconds: float,
        on_output: Callable[[str], None] | None = None,
        on_channel_powered: Callable[[int], None] | None = None,
        off_delay_seconds: float = POWER_CYCLE_OFF_DELAY_SECONDS,
        on_delay_seconds: float = POWER_CYCLE_ON_DELAY_SECONDS,
        stop_control=None,
    ) -> CommandResult:
        port = serial_port.strip().upper()
        if not port:
            message = "未选择程控电源 COM 口。请手动重启样机后，再进行后续步骤；不会向任何 COM 口下发指令。"
            if on_output:
                on_output(message)
            return CommandResult(True, message)
        with self._locks_guard:
            lock = self._locks.setdefault(port, threading.Lock())

        with lock:
            if stop_control:
                stop_control.checkpoint()
            command_started = self._monotonic()
            try:
                supply = self._get_supply(port, on_output)
                supply.power_on_channels(
                    [channel],
                    on_channel_powered=on_channel_powered,
                    off_delay_seconds=off_delay_seconds,
                    on_delay_seconds=on_delay_seconds,
                )
                result = CommandResult(True, f"程控电源已直接上电：{port}，通道 {channel}。")
            except Exception as exc:
                result = CommandResult(False, f"程控电源直接上电失败：{exc}")
            command_elapsed = self._monotonic() - command_started

        if result.ok:
            remaining = max(0.0, float(wait_seconds) - command_elapsed)
            if remaining:
                if on_output:
                    on_output(f"程控电源通道 {channel} 指令完成，继续等待样机启动：{remaining:.1f} 秒。")
                self._sleep(remaining)
        return result

    def close(self) -> None:
        """关闭本批次持有的所有程控电源 COM；幂等。"""
        with self._locks_guard:
            supplies = list(self._supplies.values())
            self._supplies.clear()
        for supply in supplies:
            try:
                supply.close()
            except Exception:
                # 关闭失败不抛：批次结束语义以"已尝试关闭"为准。
                pass


class _TftpAttempt:
    """Incremental markers from RX after one command, in wire order."""

    markers = re.compile(
        rb"(?:ARP )?Retry count exceeded(?:; starting again)?|(?:^|[\r\n])[ \t]*U-Boot>"
        rb"|done|write|writing|eras(?:e|ing)|flashing|programming", re.I)
    overlap = len(b"ARP Retry count exceeded; starting again") - 1

    def __init__(self, cursor):
        self.cursor = cursor
        self.tail = b""
        self.done = False
        self.write = False
        self.flash_started = False
        self.error = ""
        self.returned_to_boot = False

    def feed(self, block):
        data = self.tail + block
        for match in self.markers.finditer(data):
            if match.end() <= len(self.tail):
                continue
            token = match.group().strip().lower()
            if b"retry count exceeded" in token:
                self.error = match.group().decode("ascii")
                self.returned_to_boot = False
            elif token == b"u-boot>":
                self.returned_to_boot = bool(self.error)
            elif token == b"done":
                self.done = True
            else:
                self.flash_started = True
                if token == b"write":
                    self.write = True
        self.tail = data[-self.overlap:]
        self.cursor += len(block)

    @property
    def complete(self):
        return self.done and self.write

    @property
    def retryable(self):
        return self.returned_to_boot and not self.flash_started


class SerialUpgradeController:
    def __init__(
        self,
        session,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        stop_control=None,
    ) -> None:
        self.stop_control = stop_control
        self.firmware_submitted = False
        self._cancel = threading.Event()
        self.session = StopAwareSerialSession(session, stop_control, self._cancel) if stop_control else session
        self.sleep = (lambda seconds: stop_control.sleep(seconds, sleep_fn)) if stop_control else sleep_fn
        self._monotonic_fn = monotonic_fn
        self._tftp_put_boot_prompt_cursor: int | None = None

    def cancel(self) -> None:
        self._cancel.set()

    def wait_for_boot_login(self, power_started: threading.Event, timeout_seconds: float = BOOT_LOGIN_TIMEOUT_SECONDS) -> CommandResult:
        ready = self.stop_control.wait_event(power_started, timeout_seconds) if self.stop_control else power_started.wait(timeout_seconds)
        if not ready:
            return CommandResult(False, "等待程控电源写入上电帧信号超时。")
        try:
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline and not self._cancel.is_set():
                # 每轮只发送一个探测回车。_login_boot 命中完整、稳定的 UserName 后，
                # 不会再进入本循环发送周期性回车。
                result = self._login_boot(max_attempts=1, username_timeout_seconds=1)
                if result.ok:
                    return result
        except RuntimeError as exc:
            # 串口异常(未打开 / 已关闭 / 写入失败)，立即停掉 cancel 让上层清理。
            self._cancel.set()
            return CommandResult(False, f"串口交互异常，boot 登录中断:{exc}")
        except Exception as exc:
            self._cancel.set()
            return CommandResult(False, f"boot 登录异常:{exc}")
        return CommandResult(False, "进入 boot 或 boot 登录超时。")

    def _wait_for_clean_boot_username(self, timeout_seconds: float) -> str | None:
        """发送一次探测回车，等待未夹带旧 Password 的完整 UserName 提示符。"""
        username_cursor = self.session.cursor()
        self.session.write(b"\r")
        username_prompt = self.session.wait_for_any(
            BOOT_USERNAME_PROMPTS,
            timeout_seconds,
            username_cursor,
        )
        if username_prompt not in BOOT_USERNAME_PROMPTS:
            return None

        # 某些上电瞬态会一次性吐出上一轮的 UserName/Password。此时尚未填写用户名，
        # 因而 Password 不可能是本轮用户名提交后的有效密码提示，必须整轮丢弃。
        early_password = self.session.wait_for_any(
            BOOT_PASSWORD_PROMPTS,
            BOOT_USERNAME_STABILITY_SECONDS,
            username_cursor,
        )
        if early_password in BOOT_PASSWORD_PROMPTS:
            return None
        return username_prompt

    def _login_boot(self, max_attempts: int = 3, username_timeout_seconds: float = 5) -> CommandResult:
        """按完整且稳定的 UserName/Password 提示符逐步登录 boot。"""
        for _attempt in range(max_attempts):
            try:
                username_prompt = self._wait_for_clean_boot_username(username_timeout_seconds)
                if username_prompt not in BOOT_USERNAME_PROMPTS:
                    continue

                # 仅在完整 UserName: / User Name: 提示符稳定到达后发送用户名。
                self.session.write(BOOT_USERNAME.encode("utf-8"))
                self.sleep(1.0)
                self.session.write(b"\r")

                # 用户名回车后重新取游标；此前缓存中的 Password: 不得触发密码发送。
                password_cursor = self.session.cursor()
                password_prompt = self.session.wait_for_any(BOOT_PASSWORD_PROMPTS, 30, password_cursor)
                if password_prompt not in BOOT_PASSWORD_PROMPTS:
                    # 现场：UART 输出损坏导致 Password: 提示符也是乱码；UART 输入正常。
                    # 若用户名回显含有 UTF-8 替换标记,盲发密码一次,如果样机已接受账号
                    # 就能进入 shell;否则继续常规重试。
                    recent_text = self.session.peek_since(password_cursor)
                    if recent_text and _looks_like_garbled_response(recent_text):
                        salvage = self._try_login_after_garbled_username(password_cursor)
                        if salvage.ok:
                            return salvage
                    continue

                # 仅在完整 Password: / Passvord: 提示符稳定到达后发送密码。
                self.session.write(BOOT_PASSWORD.encode("utf-8"), sensitive=True)
                self.sleep(1.0)
                self.session.write(b"\r", sensitive=True)
                result_cursor = self.session.cursor()
                result = self.session.wait_for_any(BOOT_LOGIN_RESULT_PROMPTS, 20, result_cursor)
                if result in ("#", ">"):
                    return CommandResult(True, "boot 登录完成。")
            except UpgradeStopped:
                raise
            except RuntimeError as exc:
                return CommandResult(False, f"串口交互异常，boot 登录失败:{exc}")
            except Exception as exc:
                return CommandResult(False, f"boot 登录异常:{exc}")
        return CommandResult(False, "boot 登录失败。")

    def _try_login_after_garbled_username(self, password_cursor: int) -> CommandResult:
        """用户名回显异常时盲发一次密码,验证样机是否已接受账号。

        适用场景:UART 输出损坏导致 Password: 提示符也是乱码,但 UART 输入正常。
        如果样机实际已接受账号,密码后应进入 shell 提示符。
        """
        self.session.write(BOOT_PASSWORD.encode("utf-8"), sensitive=True)
        self.sleep(1.0)
        self.session.write(b"\r", sensitive=True)
        result_cursor = self.session.cursor()
        result = self.session.wait_for_any(GARBLED_LOGIN_RESULT_PROMPTS, 12, result_cursor)
        if result in GARBLED_LOGIN_RESULT_PROMPTS:
            return CommandResult(
                True,
                f"用户名回显乱码，盲发密码后检测到 shell 提示符 {result!r}。",
            )
        return CommandResult(False, "用户名回显乱码，盲发密码未检测到 shell 提示符。")

    def send_tftp_command_and_wait(
        self,
        command: str,
        on_output: Callable[[str], None] | None = None,
    ) -> CommandResult:
        """Resend only after a device error followed by a fresh boot prompt."""
        emit = on_output or (lambda _message: None)
        for attempt in range(1, TFTP_COMMAND_MAX_RETRIES + 1):
            if self.stop_control:
                self.stop_control.checkpoint()
            observation = _TftpAttempt(self.session.cursor())
            with self.stop_control.protect() if self.stop_control else nullcontext():
                self.firmware_submitted = True
                self.session.send_line(command)
                deadline = self._monotonic_fn() + TFTP_COMMAND_TIMEOUT_SECONDS
                action = "自动重试 TFTP 命令" if attempt > 1 else "TFTP 命令"
                emit(f"{action}：第 {attempt}/{TFTP_COMMAND_MAX_RETRIES} 次发送 {command}")
                self._wait_for_tftp_result(observation, deadline, emit)
            if self.stop_control:
                self.stop_control.checkpoint("固件已提交/命令已下发，当前传输等待结束；设备结果待确认，跳过重试、重启和恢复出厂。")
            if observation.retryable and attempt < TFTP_COMMAND_MAX_RETRIES:
                emit(f"样机已返回 U-Boot>，剩余 {TFTP_COMMAND_MAX_RETRIES - attempt} 次自动重试。")
                self.sleep(TFTP_COMMAND_RETRY_DELAY_SECONDS)
                # Drain RX received during backoff before authorizing another command.
                end = self.session.cursor()
                while observation.cursor < end:
                    observation.feed(self.session.read_rx_chunk(observation.cursor, 0))
                if not observation.complete and not observation.retryable:
                    with self.stop_control.protect() if self.stop_control else nullcontext():
                        self._wait_for_tftp_result(observation, deadline, emit)
                    if self.stop_control:
                        self.stop_control.checkpoint()
                if observation.retryable:
                    continue
            if observation.complete:
                message = f"TFTP 命令在第 {attempt} 次尝试时检测到完成标记 done + write。"
                emit(message)
                return CommandResult(True, message)
            if observation.retryable:
                reason = f"已达最大尝试次数 {attempt}（含首次）"
            elif observation.flash_started:
                reason = "已有写入迹象，未集齐完成标记，跳过重发"
            else:
                reason = "等待样机串口 TFTP 完成标记超时"
            detail = f"，设备回报 {observation.error}" if observation.error else ""
            message = f"第 {attempt} 次 TFTP 失败：{reason}{detail}。"
            emit(message)
            return CommandResult(False, message)

    def _wait_for_tftp_result(self, observation, deadline, emit):
        while True:
            remaining = max(0, deadline - self._monotonic_fn())
            block = self.session.read_rx_chunk(observation.cursor, remaining)
            if not block:
                return
            previous_error = observation.error
            observation.feed(block)
            if observation.error and not previous_error:
                emit(f"样机串口报告 {observation.error}，核对后续 Boot 提示及写入状态。")
            if observation.complete or observation.retryable or remaining == 0:
                return

    def monitor_post_tftp(self, seconds: float = POWER_RECYCLE_AFTER_UPGRADE_SECONDS) -> bool:
        cursor = self.session.cursor()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not self._cancel.is_set():
            marker = self.session.wait_for_any(("boot", "bood"), 1, cursor)
            if marker:
                self.sleep(1)
                self.session.send_line("reset")
                return True
        return False

    def _begin_tftp_put_boot_observation(self) -> None:
        # 在上电前保留观察起点，不影响 Tftp指令 或 SDMC 分支的游标时序。
        self._tftp_put_boot_prompt_cursor = self.session.cursor()

    def _latest_tftp_put_boot_prompt(self) -> str | None:
        """按到达顺序取本轮最后一个完整登录提示，不能优先命中旧 UserName。"""
        if self._tftp_put_boot_prompt_cursor is None:
            return None
        text = self.session.peek_since(self._tftp_put_boot_prompt_cursor)
        prompts = list(re.finditer(r"username:|user name:|password:|passvord:", text, re.I))
        return prompts[-1].group().lower() if prompts else None

    def wait_for_tftp_put_boot_username(self, timeout_seconds: float = BOOT_LOGIN_TIMEOUT_SECONDS) -> CommandResult:
        """保留旧兼容入口；实际升级流程统一使用 wait_for_boot_login。"""
        if self._tftp_put_boot_prompt_cursor is None:
            self._begin_tftp_put_boot_observation()
        cursor = self._tftp_put_boot_prompt_cursor
        deadline = self._monotonic_fn() + timeout_seconds
        prompt = None
        while self._monotonic_fn() < deadline and not self._cancel.is_set():
            # 发送前再次检查，避免在两轮交界或上电等待期间已收到提示仍补发回车。
            prompt = self._latest_tftp_put_boot_prompt()
            if prompt:
                break
            self.session.write(b"\r")
            self.sleep(min(0.5, max(0.0, deadline - self._monotonic_fn())))
            if self._cancel.is_set():
                break
            # 接收线程在半秒内持续收集；此处只检查，不再追加等待或回车。
            found = self.session.wait_for_any(BOOT_USERNAME_PROMPTS + BOOT_PASSWORD_PROMPTS, 0, cursor)
            prompt = self._latest_tftp_put_boot_prompt() or found
            if prompt:
                break
        if self._cancel.is_set():
            return CommandResult(False, "等待 UserName 提示符已取消，已停止循环回车。")
        if prompt in BOOT_PASSWORD_PROMPTS:
            return CommandResult(False, "boot 登录提示符错位：发送账号前已出现 Password 提示符，已停止循环回车和凭据发送。")
        if prompt in BOOT_USERNAME_PROMPTS:
            return CommandResult(True, "检测到 UserName 提示符，已停止循环回车。")
        return CommandResult(False, "等待 UserName 提示符超时，未进入 boot 登录阶段。")

    def login_tftp_put_boot_after_username(self) -> CommandResult:
        """保留旧兼容入口；实际升级流程统一使用 wait_for_boot_login。"""
        for attempt in range(1, 4):
            try:
                if self._cancel.is_set():
                    return CommandResult(False, "boot 登录已取消，已停止凭据发送。")
                # 同事脚本在 UserName: 后直接发送账号加回车，随后等待 Password:。
                # 游标必须在写用户名之前取得：部分样机在用户名回显的同一批数据中
                # 已输出 Password:；若等到写入后再取游标，会把该提示当成旧数据跳过。
                password_cursor = self.session.cursor()
                if self._latest_tftp_put_boot_prompt() in BOOT_PASSWORD_PROMPTS:
                    return CommandResult(False, "boot 登录提示符错位：发送账号前已出现 Password 提示符，已停止凭据发送。")
                self.session.write(f"{BOOT_USERNAME}\r".encode("utf-8"))
                self.sleep(0.3)
                password_prompt = self.session.wait_for_any(BOOT_PASSWORD_PROMPTS, 10, password_cursor)
                if password_prompt not in BOOT_PASSWORD_PROMPTS:
                    # 现场：UART 输出损坏导致 Password: 提示符也是乱码;盲发密码一次验证登录。
                    recent_text = self.session.peek_since(password_cursor)
                    if recent_text and _looks_like_garbled_response(recent_text):
                        salvage = self._try_login_after_garbled_username(password_cursor)
                        if salvage.ok:
                            return salvage
                    return CommandResult(False, "boot 登录未检测到 Password 提示符。")

                # ECNT> 等 shell 提示同样可能在密码回显的同一批数据中到达，
                # 因此也必须在写密码前记录游标，不能等 1 秒后再开始等待。
                result_cursor = self.session.cursor()
                self.session.write(f"{BOOT_PASSWORD}\r".encode("utf-8"), sensitive=True)
                # 若设备返回 UserName 而重试，只检查本次密码提交后的新登录阶段。
                self._tftp_put_boot_prompt_cursor = result_cursor
                self.sleep(1.0)
                result = self.session.wait_for_any(TFTP_PUT_BOOT_RESULT_PROMPTS, 12, result_cursor)
                if result in ("=>", "ecnt>", "u-boot>", "#", ">"):
                    return CommandResult(True, "boot 登录完成。")
                if result in BOOT_USERNAME_PROMPTS and attempt < 3:
                    # 同事脚本检测到 UserName 再次出现时会重试账号密码。
                    self.sleep(1.0)
                    continue
                return CommandResult(False, "boot 登录后未检测到 shell 提示符。")
            except UpgradeStopped:
                raise
            except RuntimeError as exc:
                return CommandResult(False, f"串口交互异常，boot 登录失败:{exc}")
            except Exception as exc:
                return CommandResult(False, f"boot 登录异常:{exc}")
        return CommandResult(False, "boot 登录失败。")

    @staticmethod
    def _contains_final_system_shell_prompt(output: str, password: str) -> bool:
        """只接受独立 shell 提示符行，不能把密码回显中的 # / > 当作登录成功。"""
        password_text = password.strip().casefold()
        for raw_line in re.split(r"[\r\n]+", output):
            line = raw_line.strip()
            if not line or line.casefold() == password_text:
                continue
            if line in ("#", ">"):
                return True
            if re.fullmatch(r"\S+[>#]", line):
                return True
        return False

    def _wait_for_final_system_login_result(
        self,
        cursor: int,
        password: str,
        timeout_seconds: float,
    ) -> str | None:
        """返回 success / failure / None，并过滤密码回显中的 shell 字符。"""
        deadline = self._monotonic_fn() + timeout_seconds
        wait_cursor = cursor
        markers = ("login incorrect", "incorrect", "#", ">")
        while self._monotonic_fn() < deadline and not self._cancel.is_set():
            recent_text = self.session.peek_since(cursor)
            lowered = recent_text.casefold()
            if "login incorrect" in lowered or "incorrect" in lowered:
                return "failure"
            if self._contains_final_system_shell_prompt(recent_text, password):
                return "success"

            remaining = deadline - self._monotonic_fn()
            if remaining <= 0:
                break
            marker = self.session.wait_for_any(markers, min(1.0, remaining), wait_cursor)
            if marker in ("login incorrect", "incorrect"):
                return "failure"

            # wait_for_any 可能命中密码回显中的 #。推进观察游标后继续等待新数据，
            # 防止同一字符被反复命中形成忙循环。
            next_cursor = self.session.cursor()
            if next_cursor == wait_cursor and not recent_text and marker in ("#", ">"):
                # 兼容仅提供 marker 的旧测试替身；真实 SerialSession 总能提供接收历史。
                return "success"
            wait_cursor = next_cursor
        return None

    def login_final_system(self, username: str, password: str) -> CommandResult:
        cursor = self.session.cursor()
        for attempt in range(1, 6):
            self.session.write(b"\r")
            login_wait = 900 if attempt == 1 else 2
            if self.session.wait_for_any(("login",), login_wait, cursor) is None:
                continue
            self.session.send_line(username)
            if self.session.wait_for_any(("password", "passvord"), 60, cursor) is None:
                continue
            self.session.send_line(password, sensitive=True)
            result = self._wait_for_final_system_login_result(cursor, password, 60)
            if result == "success":
                return CommandResult(True, "最终系统登录完成。")
            if attempt < 5:
                self.sleep(2)
        return CommandResult(False, "最终系统登录失败。")

    def interrupt_boot_with_enter(self, enter_interval: float = 1.0, timeout_seconds: float = BOOT_LOGIN_TIMEOUT_SECONDS) -> CommandResult:
        """reboot 后每隔 enter_interval 秒发送一次回车,直到检测到 boot/login 提示符。

        用于在样机重启后通过串口回车中断自动启动,使其进入 boot 菜单;
        命中提示符后由调用方决定后续是 _login_boot 还是直接执行命令。
        """
        cursor = self.session.cursor()
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline and not self._cancel.is_set():
            self.session.write(b"\r")
            found = self.session.wait_for_any(
                ("username:", "user name:", "passvord:", "password:", "#", ">"),
                enter_interval,
                cursor,
            )
            if found:
                return CommandResult(True, f"检测到串口提示符 {found!r},停止发送回车。")
        return CommandResult(False, "reboot 后未检测到 boot/login 提示符,样机可能未按预期重启。")

    def restore_factory_if_enabled(
        self,
        enabled: bool,
        on_command_sent: Callable[[str], None] | None = None,
    ) -> None:
        if not enabled:
            return
        if self.stop_control:
            self.stop_control.checkpoint()
        with self.stop_control.protect() if self.stop_control else nullcontext():
            self.session.write(FACTORY_RESET_COMMAND.encode("utf-8"))
            if on_command_sent:
                on_command_sent(f"TX {FACTORY_RESET_COMMAND}")
            self.sleep(1)
            self.session.write(b"\r")
        self.sleep(8)


def prepare_tftp_network(
    server_interface: str,
    server_ip: str,
    on_output: Callable[[str], None] | None = None,
    sleep_fn=time.sleep,
    bind_ready_fn: Callable[[str, float], bool] | None = None,
) -> CommandResult:
    def emit(message: str) -> None:
        if on_output:
            on_output(message)

    emit(f"准备 TFTP 网卡：{server_interface} -> {server_ip}")
    prepared = prepare_network_for_sample(
        server_interface,
        server_ip,
        TFTP_SUBNET_MASK,
        on_output=emit,
        sleep_fn=sleep_fn,
        settle_seconds=1.0,
        reuse_if_ready=True,
    )
    if not prepared.ok:
        return prepared
    emit(f"等待 TFTP 网卡 IP {server_ip} 完成绑定（最长 {TFTP_BIND_READY_TIMEOUT_SECONDS:.0f} 秒）。")
    ready = (bind_ready_fn or wait_for_bindable_ip)(server_ip, TFTP_BIND_READY_TIMEOUT_SECONDS)
    if not ready:
        return CommandResult(
            False,
            f"TFTP 网卡 IP 在 {TFTP_BIND_READY_TIMEOUT_SECONDS:.0f} 秒内仍不可绑定：{server_interface} / {server_ip}。"
            "请检查网卡 IP 状态、重复 IP 或驱动。",
        )
    return CommandResult(True, f"TFTP 网卡已准备好：{server_interface} / {server_ip}")


def _power_cycle_current_channel(
    request: FullPackageUpgradeRequest,
    emit: Callable[[str], None],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    power_cycle_coordinator: UpgradePowerCycleCoordinator | None = None,
    wait_seconds: float = 0,
    on_channel_powered: Callable[[int], None] | None = None,
    off_delay_seconds: float = POWER_CYCLE_OFF_DELAY_SECONDS,
    on_delay_seconds: float = POWER_CYCLE_ON_DELAY_SECONDS,
    stop_control=None,
) -> CommandResult:
    """对当前请求对应的程控电源通道执行一次下电 + 上电。

    并行模式下走 UpgradePowerCycleCoordinator 串行化电源 COM 口;
    串行模式下走 power_on_selected_channels；调用方可分别指定入 boot 与 repower 时序。
    """
    if stop_control:
        stop_control.checkpoint()
    if (request.power_serial_port or "").strip():
        emit(
            f"样机升级上下电时序：断电后等待 {off_delay_seconds:g} 秒，"
            f"上电后等待 {on_delay_seconds:g} 秒。"
        )
    if power_cycle_coordinator is not None:
        return power_cycle_coordinator.power_on_channel(
            request.power_serial_port,
            request.power_channel,
            wait_seconds=wait_seconds,
            on_output=emit,
            on_channel_powered=on_channel_powered,
            off_delay_seconds=off_delay_seconds,
            on_delay_seconds=on_delay_seconds,
            **({"stop_control": stop_control} if stop_control else {}),
        )
    return power_on_selected_channels(
        request.power_serial_port,
        [request.power_channel],
        wait_seconds=wait_seconds,
        on_output=emit,
        on_channel_powered=on_channel_powered,
        sleep_fn=sleep_fn,
        off_delay_seconds=off_delay_seconds,
        on_delay_seconds=on_delay_seconds,
    )


def _run_tftp_command_with_power_supply(
    request: FullPackageUpgradeRequest,
    controller: "SerialUpgradeController",
    port: str,
    emit: Callable[[str], None],
    sleep_fn: Callable[[float], None],
    power_cycle_coordinator: UpgradePowerCycleCoordinator | None = None,
    strict_tftp_bind: bool = False,
    stop_control=None,
) -> CommandResult:
    """Tftp指令(样机主动拉固件)链路:程控电源上电中断 boot,TFTP 完成后未命中 reset 时再次上电复位。

    串口已开启且 controller 已绑定,本函数在 run_single_full_package_upgrade 的 try 块内调用,
    异常由调用方统一捕获。
    """
    power_enabled = bool((request.power_serial_port or "").strip())
    if power_enabled:
        emit(
            f"开始直接控制程控电源，串口：{request.power_serial_port}，"
            f"通道：{request.power_channel}。"
        )
    else:
        emit("未选择程控电源 COM 口。请手动重启样机后，再进行 Tftp指令 boot 登录。")
    power_started = threading.Event()
    boot_result: list[CommandResult] = []

    def boot_worker() -> None:
        try:
            if request.boot_entry_method == BOOT_ENTRY_SDMC:
                if not (stop_control.wait_event(power_started, BOOT_LOGIN_TIMEOUT_SECONDS) if stop_control else power_started.wait(BOOT_LOGIN_TIMEOUT_SECONDS)):
                    boot_result.append(CommandResult(False, "等待程控电源写入上电帧信号超时。"))
                else:
                    boot_result.append(enter_sdmc_boot(controller.session, controller._cancel, emit))
            else:
                boot_result.append(controller.wait_for_boot_login(power_started))
        except Exception as exc:
            # 兜底:任何未在 wait_for_boot_login 内捕获的异常都变成 CommandResult 失败,
            # 避免 daemon 线程因为未处理 RuntimeError 退出后,主线程看到的是空 boot_result
            # (此时错误信息只有笼统的 "boot 登录线程未返回结果。",看不到底层原因)。
            controller.cancel()
            boot_result.append(CommandResult(False, f"boot 登录线程异常:{exc}"))

    worker = threading.Thread(target=boot_worker, name=f"boot-login-{port}", daemon=True)
    worker.start()

    def on_channel_powered(channel: int) -> None:
        if channel == request.power_channel:
            emit("程控电源已写入上电帧，等待电源动作完成后开始串口回车进入 boot。")

    def power_on_current_channel(
        on_powered: Callable[[int], None] | None = None,
        *,
        off_delay_seconds: float = POWER_CYCLE_OFF_DELAY_SECONDS,
        on_delay_seconds: float = POWER_CYCLE_ON_DELAY_SECONDS,
    ) -> CommandResult:
        return _power_cycle_current_channel(
            request=request,
            emit=emit,
            sleep_fn=sleep_fn,
            power_cycle_coordinator=power_cycle_coordinator,
            # power_on_channels() 已在开启帧后执行本次升级专用的 1 秒稳定等待。
            # 不再补足旧的 10 秒启动等待，返回后立即放行 boot 串口线程。
            wait_seconds=0,
            **({"stop_control": stop_control} if stop_control else {}),
            on_channel_powered=on_powered,
            off_delay_seconds=off_delay_seconds,
            on_delay_seconds=on_delay_seconds,
        )

    try:
        power = power_on_current_channel(
            on_channel_powered,
            off_delay_seconds=UPGRADE_POWER_OFF_DELAY_SECONDS,
            on_delay_seconds=UPGRADE_POWER_ON_DELAY_SECONDS,
        )
    except Exception:
        controller.cancel()
        power_started.set()
        worker.join()
        raise
    if not power.ok:
        controller.cancel()
        power_started.set()
        worker.join(timeout=BOOT_LOGIN_TIMEOUT_SECONDS + 5)
        return power
    # power_on_channels() 返回时，本次升级专用的上电后 1 秒稳定等待已经结束。
    # 此处立即放行 worker，避免再额外等待而错过 boot 进入窗口。
    if power_enabled:
        emit("程控电源上电稳定 1 秒完成，开始 SDMC 进入 boot。" if request.boot_entry_method == BOOT_ENTRY_SDMC else "程控电源上电稳定 1 秒完成，开始串口循环回车进入 boot。")
    # 必须等电源函数返回，不能在 on_channel_powered 回调中提前启动登录。
    power_started.set()
    worker.join(timeout=BOOT_LOGIN_TIMEOUT_SECONDS + 5)
    if worker.is_alive():
        controller.cancel()
        worker.join()
    if stop_control:
        stop_control.checkpoint()
    if not boot_result:
        return CommandResult(False, "boot 登录线程未返回结果。")
    if not boot_result[0].ok:
        return boot_result[0]
    emit("boot 登录完成，准备传输环境。")

    if stop_control:
        stop_control.checkpoint()
    network = prepare_tftp_network(request.server_interface, request.tftp_server_ip, emit, sleep_fn)
    if stop_control:
        stop_control.checkpoint()
    if not network.ok:
        return network

    server = TftpServerHandle(
        request.tftp_server_ip,
        request.firmware_path,
        allow_any_fallback=not strict_tftp_bind,
        on_file_requested=lambda: emit("TFTP 已收到固件请求，开始提供固件。"),
        on_diagnostic=emit,
    )
    try:
        server.start()
        listened_ip = server.bind_ip_actually_used or "0.0.0.0"
        emit(f"TFTPy 服务已监听：{listened_ip}:{server.port}，文件映射为 tclinux_allinone。")
        tftp_result = controller.send_tftp_command_and_wait(
            f"tftp {request.tftp_server_ip}:tclinux_allinone",
            on_output=emit,
        )
        if not tftp_result.ok:
            return tftp_result
    finally:
        server.stop()

    emit("TFTP 传输完成，开始观察 boot 重启标记。")
    if stop_control:
        stop_control.checkpoint("固件已提交/命令已下发，当前传输等待结束；设备结果待确认，跳过重试、重启和恢复出厂。")
    reset_sent = controller.monitor_post_tftp()
    if stop_control:
        stop_control.checkpoint()
    post_transfer_wait_seconds = (
        POWER_ON_SETTLE_SECONDS if request.restore_factory else POST_TFTP_NO_FACTORY_SETTLE_SECONDS
    )
    if reset_sent:
        emit(
            "检测到 Boot/Bood，已发送 reset，等待 120 秒。"
            if request.restore_factory
            else "检测到 Boot/Bood，已发送 reset，等待 3 秒后结束当前通道升级。"
        )
        (stop_control.sleep(post_transfer_wait_seconds, sleep_fn) if stop_control else sleep_fn(post_transfer_wait_seconds))
    else:
        emit("未检测到 boot reset，开始重新上电。" if power_enabled else "未检测到 boot reset；未配置程控电源，跳过重新上电。")
        repower = power_on_current_channel()
        if not repower.ok:
            return repower
        if power_enabled or not request.restore_factory:
            emit(
                "后备重新上电完成，等待 120 秒。"
                if request.restore_factory
                else "后备重新上电完成，等待 3 秒后结束当前通道升级。"
            )
            (stop_control.sleep(post_transfer_wait_seconds, sleep_fn) if stop_control else sleep_fn(post_transfer_wait_seconds))
    if not request.restore_factory:
        emit("恢复出厂：关闭，跳过最终系统登录，当前通道升级流程完成。")
        return CommandResult(True, f"{request.vlan} 全包升级流程完成（未恢复出厂）。")
    final = controller.login_final_system(request.final_username, request.final_password)
    if not final.ok:
        return final
    controller.restore_factory_if_enabled(request.restore_factory, on_command_sent=emit)
    return CommandResult(True, f"{request.vlan} 全包升级流程完成。")


def run_single_full_package_upgrade(
    request: FullPackageUpgradeRequest,
    session_manager: SerialSessionManager,
    on_output: Callable[[str], None] | None = None,
    on_session_ready: Callable[[str, object, Path], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    power_cycle_coordinator: UpgradePowerCycleCoordinator | None = None,
    strict_tftp_bind: bool = False,
    stop_control=None,
) -> CommandResult:
    def emit(message: str) -> None:
        if on_output:
            on_output(message)

    port = (request.serial_port or "").strip().upper() or vlan_to_serial_port(request.vlan)
    owner = f"upgrade:{uuid.uuid4()}"
    # 统一使用全局默认日志目录(目前固定为 D:\Serial_Log),与其他串口日志合并保存
    log_dir = DEFAULT_LOG_DIR
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    log_path = log_dir / f"{request.vlan}_upgrade_{time.strftime('%Y%m%d_%H%M%S')}.log"
    session = None
    server = None
    controller = None
    web_browser = None
    try:
        if stop_control:
            stop_control.checkpoint()
        if request.transfer_method not in (TRANSFER_TFTP_COMMAND, TRANSFER_TFTP_PUT, TRANSFER_WEB_GATEWAY):
            return CommandResult(False, "不支持的全包固件传输方式。")
        emit(f"进入 Boot 方式：{request.boot_entry_method}")
        settings = SerialSettings(port=port)
        session = session_manager.acquire_control(owner, settings, log_path)
        if on_session_ready:
            on_session_ready(request.vlan, session, log_path)
        controller = SerialUpgradeController(session, sleep_fn, **({"stop_control": stop_control} if stop_control else {}))

        # Tftp指令(样机主动拉固件):使用程控电源上电中断 boot,
        # TFTP 传输完成后未命中 boot reset 时再次上电复位。
        # 该分支内部自管 TFTPy server,不在主流程中启停。
        if request.transfer_method == TRANSFER_TFTP_COMMAND:
            return _run_tftp_command_with_power_supply(
                request=request,
                controller=controller,
                port=port,
                emit=emit,
                sleep_fn=sleep_fn,
                power_cycle_coordinator=power_cycle_coordinator,
                strict_tftp_bind=strict_tftp_bind,
                stop_control=stop_control,
            )

        # Tftp Put / web打开网关：先对当前通道下电 + 上电，
        # 传统 Boot 登录复用 Tftp指令 的同一入口与时序。
        power_enabled = bool((request.power_serial_port or "").strip())
        if power_enabled:
            emit(
                f"{request.transfer_method} 前置下电 + 上电：程控电源串口 {request.power_serial_port}，"
                f"通道 {request.power_channel}。"
            )
        else:
            emit(f"未选择程控电源 COM 口。请手动重启样机后，再进行 {request.transfer_method} boot 登录。")
        power_cycle = _power_cycle_current_channel(
            request=request,
            emit=emit,
            sleep_fn=sleep_fn,
            power_cycle_coordinator=power_cycle_coordinator,
            wait_seconds=0,
            **({"stop_control": stop_control} if stop_control else {}),
            off_delay_seconds=UPGRADE_POWER_OFF_DELAY_SECONDS,
            on_delay_seconds=UPGRADE_POWER_ON_DELAY_SECONDS,
        )
        if stop_control:
            stop_control.checkpoint()
        if not power_cycle.ok:
            return power_cycle
        emit(f"程控电源下电 + 上电完成:{power_cycle.message}" if power_enabled else power_cycle.message)
        if power_enabled:
            emit(f"程控电源上电稳定 1 秒完成，串口 {port} 开始 SDMC 进入 boot。" if request.boot_entry_method == BOOT_ENTRY_SDMC else f"程控电源上电稳定 1 秒完成，串口 {port} 开始循环回车等待 UserName 提示符进入 boot。")
        else:
            emit(f"串口 {port} 已开启，准备 SDMC 进入 boot。" if request.boot_entry_method == BOOT_ENTRY_SDMC else f"串口 {port} 已开启，准备等待 UserName 提示符进入 boot。")

        # _power_cycle_current_channel 返回时，开启帧后的升级专用 1 秒稳定窗口已经完成。
        # 立即开始循环回车，不再叠加第二个 1 秒等待。
        if request.boot_entry_method == BOOT_ENTRY_SDMC:
            boot_login = enter_sdmc_boot(controller.session, controller._cancel, emit)
            if stop_control:
                stop_control.checkpoint()
            if not boot_login.ok:
                return boot_login
        else:
            # 此分支电源调用已返回；用已就绪事件同步复用现有登录入口，
            # 不新建线程，也不改变 Tftp指令 分支的事件/线程与游标时序。
            power_started = threading.Event()
            power_started.set()
            emit("开始循环回车并按提示符登录 Boot。")
            boot_login = controller.wait_for_boot_login(power_started)
            emit(boot_login.message)
            if stop_control:
                stop_control.checkpoint()
            if not boot_login.ok:
                return boot_login
        if stop_control:
            stop_control.checkpoint()
        emit("boot 登录完成，准备打开网关Web升级界面。" if request.transfer_method == TRANSFER_WEB_GATEWAY
             else "boot 登录完成，准备使用 TFTPy 传输环境。")

        if request.transfer_method == TRANSFER_WEB_GATEWAY:
            web_browser = start_gateway_upgrade(request, emit, sleep_fn, **({"stop_control": stop_control} if stop_control else {}))
            controller.firmware_submitted = True
        else:
            network = prepare_tftp_network(request.server_interface, request.tftp_server_ip, emit, sleep_fn)
            if stop_control:
                stop_control.checkpoint()
            if not network.ok:
                return network
            # Tftp Put 分支:直接推送固件到 192.168.1.1。Tftp指令 分支在上方已经 return,不会落到这里。
            controller.firmware_submitted = True
            upload_firmware(
                request.firmware_path,
                TFTP_PUT_DEVICE_IP,
                request.tftp_server_ip,
                timeout_seconds=TFTP_PUT_TIMEOUT_SECONDS,
                on_output=emit,
            )
            emit("TFTP 传输完成，开始观察 boot 重启标记。")
        if stop_control:
            stop_control.checkpoint("固件已提交/命令已下发，当前传输等待结束；设备结果待确认，跳过重试、重启和恢复出厂。")
        reset_sent = controller.monitor_post_tftp()
        if stop_control:
            stop_control.checkpoint()
        post_transfer_wait_seconds = (
            POWER_ON_SETTLE_SECONDS if request.restore_factory else POST_TFTP_NO_FACTORY_SETTLE_SECONDS
        )
        if reset_sent:
            emit(
                "检测到 Boot/Bood，已发送 reset，等待 120 秒。"
                if request.restore_factory
                else "检测到 Boot/Bood，已发送 reset，等待 3 秒后结束当前通道升级。"
            )
            (stop_control.sleep(post_transfer_wait_seconds, sleep_fn) if stop_control else sleep_fn(post_transfer_wait_seconds))
        else:
            # 与 Tftp指令一致：传输后未观察到自动 reset 时，使用当前通道的
            # 后备下电 + 上电复位。该后备时序保持普通电源默认值，不能套用首轮
            # 入 boot 专用的 1 秒 / 1 秒时序。
            emit(
                "未检测到 boot reset，开始重新上电。"
                if power_enabled
                else "未检测到 boot reset；未配置程控电源，跳过重新上电。"
            )
            repower = _power_cycle_current_channel(
                request=request,
                emit=emit,
                sleep_fn=sleep_fn,
                power_cycle_coordinator=power_cycle_coordinator,
                wait_seconds=0,
                **({"stop_control": stop_control} if stop_control else {}),
            )
            if not repower.ok:
                return repower
            if power_enabled or not request.restore_factory:
                emit(
                    "后备重新上电完成，等待 120 秒。"
                    if request.restore_factory
                    else "后备重新上电完成，等待 3 秒后结束当前通道升级。"
                )
                (stop_control.sleep(post_transfer_wait_seconds, sleep_fn) if stop_control else sleep_fn(post_transfer_wait_seconds))
        if not request.restore_factory:
            emit("恢复出厂：关闭，跳过最终系统登录，当前通道升级流程完成。")
            return CommandResult(True, f"{request.vlan} 全包升级流程完成（未恢复出厂）。")
        final = controller.login_final_system(request.final_username, request.final_password)
        if not final.ok:
            return final
        controller.restore_factory_if_enabled(request.restore_factory, on_command_sent=emit)
        return CommandResult(True, f"{request.vlan} 全包升级流程完成。")
    except UpgradeStopped as exc:
        detail = str(exc)
        if controller is not None and controller.firmware_submitted and "结果待确认" not in detail:
            detail += " 固件已提交/命令已下发，设备结果待确认。"
        result = stopped_result(request.vlan, detail)
        emit(result.message)
        return result
    except Exception as exc:
        return CommandResult(False, f"{request.vlan} 串行升级异常：{exc}")
    finally:
        if web_browser is not None:
            try:
                if stop_control and stop_control.is_set():
                    web_browser.wait_for_upload_completion()
                web_browser.close()
            except Exception as exc:
                emit(f"Web升级浏览器清理失败：{exc}")
        if server is not None:
            server.stop()
        if controller is not None:
            controller.cancel()
        if session is not None:
            session_manager.release(owner, port)


def run_parallel_tftp_command_upgrades(
    requests: Iterable[FullPackageUpgradeRequest],
    session_manager: SerialSessionManager,
    *,
    max_workers: int = 2,
    on_output: Callable[[str, str], None] | None = None,
    on_session_ready: Callable[[str, object, Path], None] | None = None,
    on_item_started: Callable[[FullPackageUpgradeRequest], None] | None = None,
    on_item_complete: Callable[[FullPackageUpgradeItemResult], None] | None = None,
    stop_control=None,
) -> list[FullPackageUpgradeItemResult]:
    """以固定并行度执行样机主动拉取固件流程，单台失败不取消其它样机。"""
    all_requests = list(requests)
    pending = list(all_requests)
    if max_workers < 1:
        raise ValueError("并行升级数量必须至少为 1。")
    if any(request.transfer_method != TRANSFER_TFTP_COMMAND for request in pending):
        raise ValueError("并行升级仅支持 Tftp指令。")

    active: dict[object, FullPackageUpgradeRequest] = {}
    completed: dict[int, FullPackageUpgradeItemResult] = {}

    def run_one(request: FullPackageUpgradeRequest, coordinator: UpgradePowerCycleCoordinator) -> CommandResult:
        def emit(message: str) -> None:
            if on_output:
                on_output(request.vlan, message)

        return run_single_full_package_upgrade(
            request,
            session_manager,
            on_output=emit,
            on_session_ready=on_session_ready,
            power_cycle_coordinator=coordinator,
            strict_tftp_bind=True,
            **({"stop_control": stop_control} if stop_control else {}),
        )

    # coordinator 用 with 包裹，批次结束自动 close 所有持有的程控电源 COM。
    with UpgradePowerCycleCoordinator() as coordinator, ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="parallel-tftp"
    ) as executor:
        while pending or active:
            if stop_control and stop_control.is_set():
                for request in pending:
                    item = FullPackageUpgradeItemResult(request, stopped_result(request.vlan, skipped=True))
                    completed[id(request)] = item
                    if on_item_complete:
                        on_item_complete(item)
                pending.clear()
            while pending and len(active) < max_workers and not (stop_control and stop_control.is_set()):
                request = pending.pop(0)
                if on_item_started:
                    on_item_started(request)
                active[executor.submit(run_one, request, coordinator)] = request

            done, _pending_futures = wait(active, timeout=0.1 if stop_control else None, return_when=FIRST_COMPLETED)
            for future in done:
                request = active.pop(future)
                try:
                    result = future.result()
                except Exception as exc:
                    result = CommandResult(False, f"{request.vlan} 并行升级异常：{exc}")
                item = FullPackageUpgradeItemResult(request=request, result=result)
                completed[id(request)] = item
                if on_item_complete:
                    on_item_complete(item)

    return [completed[id(request)] for request in all_requests]


def run_parallel_tftp_put_upgrades(
    requests: Iterable[FullPackageUpgradeRequest],
    session_manager: SerialSessionManager,
    *,
    max_workers: int = 2,
    on_output: Callable[[str, str], None] | None = None,
    on_session_ready: Callable[[str, object, Path], None] | None = None,
    on_item_started: Callable[[FullPackageUpgradeRequest], None] | None = None,
    on_item_complete: Callable[[FullPackageUpgradeItemResult], None] | None = None,
    stop_control=None,
) -> list[FullPackageUpgradeItemResult]:
    """以固定并行度执行本机 TFTPy Client 推送固件流程，单台失败不取消其它样机。"""
    all_requests = list(requests)
    pending = list(all_requests)
    if max_workers < 1:
        raise ValueError("并行升级数量必须至少为 1。")
    if any(request.transfer_method != TRANSFER_TFTP_PUT for request in pending):
        raise ValueError("并行升级仅支持 Tftp Put。")

    # Tftp Put 的 TFTPy 是客户端；协调器只保护共享程控电源 COM 口，
    # 各 VLAN 的串口、网卡准备和上传仍由各 worker 独立推进。
    active: dict[object, FullPackageUpgradeRequest] = {}
    completed: dict[int, FullPackageUpgradeItemResult] = {}

    def run_one(request: FullPackageUpgradeRequest, coordinator: UpgradePowerCycleCoordinator) -> CommandResult:
        def emit(message: str) -> None:
            if on_output:
                on_output(request.vlan, message)

        return run_single_full_package_upgrade(
            request,
            session_manager,
            on_output=emit,
            on_session_ready=on_session_ready,
            power_cycle_coordinator=coordinator,
            strict_tftp_bind=False,
            **({"stop_control": stop_control} if stop_control else {}),
        )

    with UpgradePowerCycleCoordinator() as coordinator, ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="parallel-tftp-put"
    ) as executor:
        while pending or active:
            if stop_control and stop_control.is_set():
                for request in pending:
                    item = FullPackageUpgradeItemResult(request, stopped_result(request.vlan, skipped=True))
                    completed[id(request)] = item
                    if on_item_complete:
                        on_item_complete(item)
                pending.clear()
            while pending and len(active) < max_workers and not (stop_control and stop_control.is_set()):
                request = pending.pop(0)
                if on_item_started:
                    on_item_started(request)
                active[executor.submit(run_one, request, coordinator)] = request

            done, _pending_futures = wait(active, timeout=0.1 if stop_control else None, return_when=FIRST_COMPLETED)
            for future in done:
                request = active.pop(future)
                try:
                    result = future.result()
                except Exception as exc:
                    result = CommandResult(False, f"{request.vlan} 并行升级异常：{exc}")
                item = FullPackageUpgradeItemResult(request=request, result=result)
                completed[id(request)] = item
                if on_item_complete:
                    on_item_complete(item)

    return [completed[id(request)] for request in all_requests]
