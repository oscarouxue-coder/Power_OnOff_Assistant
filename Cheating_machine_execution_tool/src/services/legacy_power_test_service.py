"""无 GUI 执行旧工具 ``Start All`` 开关机测试业务。

旧 ``Auto_Power_On_Off_Tool.py`` 把业务编排、PyQt 控件和相对路径绑定在一起。
本适配层不 import / 实例化旧 ``UiCase``，而是在独立子进程中直接复用其
``PowerOnOffTelnet`` / ``PowerOnOffSsh``、串口和电源控制业务类，并把旧界面
``Logs`` 对应的三个 ``show_signal*`` 信号及旧结果文件中的每轮正常结论转发到
新工具主执行日志。
"""
from __future__ import annotations

import builtins
import configparser
import multiprocessing
import os
import queue
import re
import sys
import threading
import time
import types
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from line_check_assistant.legacy_ui_defaults_store import LegacyUiDefaultsStore
from src.core.power_supply import channel_power_frame
from src.models.project_review import ReviewRequired
from src.models.power_channel_mapping import PowerChannelBinding, index_power_bindings
from src.services.feishu_notifications import LegacyCommandNoticeEvidence, TestNotificationProxy, checked_command_notice
from src.services.power_test_wifi_service import PowerTestWifiScheduler
from src.services.power_test_wifi_history_service import PowerTestWifiHistory
from src.services.power_test_wifi_log_service import WifiResultLogQueue, WifiResultLogWriter


LEGACY_CONFIG_FILENAME = "config.ini"
LEGACY_TEST_PROJECT_FILENAME = "test_project_config.ini"
LEGACY_STOP_GRACE_SECONDS = 10.0
LEGACY_PROCESS_POLL_SECONDS = 0.2
LEGACY_RESULT_DRAIN_SECONDS = 1.0
LEGACY_LOG_DEDUP_SECONDS = 2.0
LEGACY_LOG_WHITESPACE_PATTERN = re.compile(r"\s+")
LEGACY_IPV4_PATTERN = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
LEGACY_NETWORK_CARD_PINGED_PATTERN = re.compile(
    r"^The network card with IP\s+(?P<source_ip>(?:\d{1,3}\.){3}\d{1,3})\s+"
    r"has been pinged$",
    re.IGNORECASE,
)
LEGACY_LOGIN_SUCCESS_PATTERN = re.compile(
    r"^(?P<source_ip>(?:\d{1,3}\.){3}\d{1,3})\s*登录成功$"
)
LEGACY_NORMAL_CYCLE_RESULT_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?:\s*"
    r"通道(?P<channel>\d+)下挂的设备在第(?P<cycle>\d+)次测试时正常$"
)
LEGACY_RESULT_LINE_TIMESTAMP_PATTERN = re.compile(
    rb"^(?:\d{4}-\d{2}-\d{2}(?:[-_ ]?)\d{2}:\d{2}:\d{2}"
    rb"(?:[.,]\d+)?|\d{14})(?:\s|:|$)"
)
LEGACY_CYCLE_START_PATTERN = re.compile(
    r"^\*+\s*通道\s*【(?P<channel>\d+)】\s*开始第\s*(?P<cycle>\d+)\s*次测试\s*\*+$"
)
LEGACY_COMMAND_RESULT_FILENAME_PATTERN = re.compile(
    r"^device_(?P<device_number>\d+)_command_results_.+\.log$"
)
LEGACY_COMMAND_RETRY_PATTERN = re.compile(
    r"^通道\s*(?P<channel>\d+)\s*执行指令：\s*(?P<command>.+?)，"
    r"在第\s*(?P<attempt>\d+)\s*次时出现错误；准备第\s*"
    r"(?P<next_attempt>\d+)\s*/\s*(?P<total>\d+)\s*次验证$"
)
LEGACY_COMMAND_FAILURE_PATTERN = re.compile(
    r"^通道\s*(?P<channel>\d+)\s*尝试执行指令：\s*(?P<command>.+?)\s+"
    r"(?P<attempts>\d+)次进行验证，验证失败$"
)
LEGACY_COMMAND_RETRY_SUCCESS_PATTERN = re.compile(
    r"^通道\s*(?P<channel>\d+)\s*发送指令\s*(?P<command>.+?)\s*重试了\s*"
    r"(?P<retries>\d+)次之后，执行成功$"
)
LEGACY_HISTORY_ERROR_PATTERNS = (
    ("retry", re.compile(
        r"^通道\s*(?P<channel>\d+)\s*第\s*\d+\s*次连接\s*telnet\s*失败，"
        r"等待\s*\d+\s*s\s*再连接一次[；;]?$", re.IGNORECASE,
    )),
    ("failed", re.compile(
        r"^.+?在通道\s*(?P<channel>\d+)\s*[:：]\s*执行错误时发生异常\s*[:：].+$",
    )),
    ("failed", re.compile(
        r"^通道\s*(?P<channel>\d+)\s*发送\s+ping\s+error\s+信号[；;]?$",
        re.IGNORECASE,
    )),
)
LEGACY_KEY_RESULT_MARKERS = (
    "登录成功",
    "连接成功",
    "测试完成",
    "重试了",
    "扫描到了ssid",
    "网卡速率",
    "ping通",
    "pinged",
    "PING is OK",
    "wifi connected",
    "发送邮件成功",
)


@dataclass(frozen=True)
class LegacyPowerChannel:
    number: int
    network_card_ip: str


@dataclass(frozen=True)
class LegacyPowerTestRequest:
    tool_root: Path
    communication_method: str
    serial_port: str
    baud_rate: str
    selected_profile: str
    profile_filename: str
    startup_time: int
    interval_time: int
    number_of_tests: int
    wait_command_done: int
    telnet_enable: bool
    emails: str
    connect_wifi_enable: bool
    product_solution: str
    wifi_test_2g_enable: bool
    wifi_test_5g_enable: bool
    wifi_auth_mode: str
    wifi_cipher: str
    wifi_choose_wireless_card: bool
    wifi_wireless_card_name: str
    channels: tuple[LegacyPowerChannel, ...]
    ping_target_ip: str = ""
    wifi_connection_test_mode: str = "per_band"
    wifi_security_source: str = "auto"
    wireless_ping_enable: bool = False
    wireless_ping_target: str = ""
    shared_power: bool = False
    power_bindings: tuple[PowerChannelBinding, ...] = ()
    property_source: object = None
    property_retry_interval_seconds: int = 60
    use_command_checks: bool = False
    suppress_legacy_push: bool = False
    command_total_attempts: Optional[int] = None


@dataclass(frozen=True)
class LegacyPowerTestResult:
    ok: bool
    detail: str


def wifi_request_summary(request):
    if request.communication_method != 'telnet' or not request.connect_wifi_enable:
        return ''
    mode = '分别验证频段' if request.wifi_connection_test_mode == 'per_band' else '双频合一'
    source = '自动识别' if request.wifi_security_source == 'auto' else f'手动{request.wifi_auth_mode}/{request.wifi_cipher}'
    card = request.wifi_wireless_card_name if request.wifi_choose_wireless_card else '自动选择首张可用无线网卡'
    ping = request.wireless_ping_target if request.wireless_ping_enable else '关闭'
    return (f'WiFi模式={mode}，认证={source}，网卡={card}，无线Ping={ping}；'
            '测试将断开所选无线网卡当前连接，仅使用任务临时配置；无线Ping与有线Ping独立。')


Output = Callable[[str], None]
ProgressOutput = Callable[[int, int], None]
ChannelProgressOutput = Callable[[int, int, int, str], None]
ChannelStatusOutput = Callable[[int, str, str], None]
ChannelHistoryOutput = Callable[[int, int, str, str], None]


def _format_power_frame(port: str, payload) -> str:
    frame = bytes(payload)
    if len(frame) == 6 and 1 <= frame[4] <= 16 and frame[2] in (0xA0, 0xA1):
        powered_on = frame[2] == 0xA0
        if frame == channel_power_frame(frame[4], powered_on):
            return f"{port}，CH{frame[4]}，{'上电' if powered_on else '下电'}"
    return f"{port}，非单通道指令：{frame.hex(' ').upper()}"


def _should_forward_legacy_log(level: str, text: str, source: str) -> bool:
    """保留操作员信号和关键结果，过滤旧 logger 的高频底层 INFO。"""
    normalized_level = level.strip().lower()
    if text.startswith("[WiFi测试]"):
        return True
    if normalized_level in {"warning", "error"}:
        return True
    if source == "signal":
        return True
    if source != "logger":
        return True
    compact_text = LEGACY_LOG_WHITESPACE_PATTERN.sub(" ", text).strip()
    return len(compact_text) <= 300 and any(
        marker.lower() in compact_text.lower() for marker in LEGACY_KEY_RESULT_MARKERS
    )


def _legacy_log_dedup_key(level: str, text: str) -> tuple[str, str]:
    return (
        level.strip().lower(),
        LEGACY_LOG_WHITESPACE_PATTERN.sub(" ", text).strip(),
    )


def _overall_completed_cycle(
    completed_by_channel: dict[int, int],
    result_line: str,
    total_cycles: int,
) -> int | None:
    """记录单通道正常完成轮次，返回所有已选通道都完成的最小轮次。"""
    normalized_line = result_line.strip()
    match = LEGACY_NORMAL_CYCLE_RESULT_PATTERN.fullmatch(normalized_line)
    if match is not None:
        completed_cycle = int(match.group("cycle"))
    else:
        match = LEGACY_CYCLE_START_PATTERN.fullmatch(normalized_line)
        if match is None:
            return None
        # 新一轮已开始，说明上一轮已经完成；兼容 only_power_off_on 不写正常结果行的路径。
        completed_cycle = int(match.group("cycle")) - 1
    channel = int(match.group("channel"))
    if channel not in completed_by_channel:
        return None
    cycle = max(0, min(completed_cycle, total_cycles))
    completed_by_channel[channel] = max(completed_by_channel[channel], cycle)
    return min(completed_by_channel.values()) if completed_by_channel else 0


def _legacy_channel_progress_from_log(
    result_line: str,
    total_cycles: int,
) -> tuple[int, int, str] | None:
    """从旧日志提取单通道完成轮次与当前阶段，供主界面独立概览使用。"""
    normalized_line = result_line.strip()
    match = LEGACY_NORMAL_CYCLE_RESULT_PATTERN.fullmatch(normalized_line)
    if match is not None:
        cycle = max(0, min(int(match.group("cycle")), total_cycles))
        return int(match.group("channel")), cycle, f"第{cycle}轮完成"
    match = LEGACY_CYCLE_START_PATTERN.fullmatch(normalized_line)
    if match is None:
        return None
    current_cycle = int(match.group("cycle"))
    completed_cycle = max(0, min(current_cycle - 1, total_cycles))
    return int(match.group("channel")), completed_cycle, f"第{current_cycle}轮执行中"


def _extract_ipv4(value: str) -> str:
    match = LEGACY_IPV4_PATTERN.search(value)
    return match.group(0) if match is not None else ""


def _format_legacy_operator_log(text: str, ping_target_ip: str) -> str:
    """把旧工具英文关键结果转换为新工具的操作员日志。"""
    compact_text = LEGACY_LOG_WHITESPACE_PATTERN.sub(" ", text).strip()
    match = LEGACY_NETWORK_CARD_PINGED_PATTERN.fullmatch(compact_text)
    if match is None:
        return text
    source_ip = match.group("source_ip")
    if ping_target_ip:
        return f"Ping 成功：源网卡 {source_ip} → 目标样机 {ping_target_ip}"
    return f"Ping 成功：源网卡 {source_ip} 已连通目标样机"


def _legacy_channel_status_from_log(text: str) -> tuple[int, str, str] | None:
    """从旧业务明确的轮次结果和重试/失败信号提取通道状态。"""
    compact_text = LEGACY_LOG_WHITESPACE_PATTERN.sub(" ", text).strip()
    normal_match = LEGACY_NORMAL_CYCLE_RESULT_PATTERN.fullmatch(compact_text)
    if normal_match is not None:
        return (
            int(normal_match.group("channel")),
            "success",
            f"第{int(normal_match.group('cycle'))}轮测试正常",
        )
    start_match = LEGACY_CYCLE_START_PATTERN.fullmatch(compact_text)
    if start_match is not None:
        return (
            int(start_match.group("channel")),
            "running",
            f"第{int(start_match.group('cycle'))}轮执行中",
        )
    retry_match = LEGACY_COMMAND_RETRY_PATTERN.fullmatch(compact_text)
    if retry_match is not None:
        return (
            int(retry_match.group("channel")),
            "retry",
            (
                f"执行指令：{retry_match.group('command')}，在第"
                f"{retry_match.group('attempt')}次时出现错误；准备第"
                f"{retry_match.group('next_attempt')}/{retry_match.group('total')}次验证"
            ),
        )
    failure_match = LEGACY_COMMAND_FAILURE_PATTERN.fullmatch(compact_text)
    if failure_match is not None:
        return (
            int(failure_match.group("channel")),
            "failed",
            (
                f"执行指令：{failure_match.group('command')} "
                f"{failure_match.group('attempts')}次验证失败"
            ),
        )
    retry_success_match = LEGACY_COMMAND_RETRY_SUCCESS_PATTERN.fullmatch(compact_text)
    if retry_success_match is not None:
        return (
            int(retry_success_match.group("channel")),
            "success",
            (
                f"执行指令：{retry_success_match.group('command')} 重试"
                f"{retry_success_match.group('retries')}次后验证成功"
            ),
        )
    return None


def _legacy_channel_history_error_from_log(text: str) -> tuple[int, str, str] | None:
    """补充旧工具错误历史；不把过程异常作为通道最终结果。"""
    compact_text = LEGACY_LOG_WHITESPACE_PATTERN.sub(" ", text).strip()
    for status, pattern in LEGACY_HISTORY_ERROR_PATTERNS:
        match = pattern.fullmatch(compact_text)
        if match is not None:
            return int(match.group("channel")), status, text.strip()
    return None


def prepare_legacy_power_test_request(
    tool_root: Path,
    channels: Iterable[LegacyPowerChannel],
    *, allow_independent_power: bool = False,
) -> LegacyPowerTestRequest:
    """读取旧工具现用配置并形成无 GUI ``Start All`` 请求。"""
    resolved_root = Path(tool_root).resolve()
    config_dir = resolved_root / "config"
    config_path = config_dir / LEGACY_CONFIG_FILENAME
    defaults = LegacyUiDefaultsStore(config_path).load()
    defaults = LegacyUiDefaultsStore(config_path).validate(defaults)

    selected_channels = tuple(channels)
    if not selected_channels:
        raise ReviewRequired('invalid_target', "执行开关机测试至少需要一个已勾选通道", 'channels', 'enabled')
    invalid_channels = [str(item.number) for item in selected_channels if not 1 <= item.number <= 16]
    if invalid_channels:
        raise ValueError(f"旧工具仅支持电源通道 1～16：{', '.join(invalid_channels)}")
    missing_ips = [str(item.number) for item in selected_channels if not item.network_card_ip.strip()]
    if missing_ips:
        raise ReviewRequired('configuration_incomplete', f"以下通道缺少 PC 静态 IP：{', '.join(missing_ips)}",
                             'channels', 'vlan', channels=map(int, missing_ips))
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    parser.read(config_path, encoding="utf-8")
    if not parser.has_section("config"):
        raise ValueError(f"配置文件缺少 [config]：{config_path}")
    profile_filename = ""
    for profile_name, filename in parser.items("config"):
        if profile_name.strip().lower() == defaults["selected_profile"].strip().lower():
            profile_filename = filename.strip()
            break
    if not profile_filename:
        raise ValueError(
            f"[ui_defaults] selected_profile 未出现在 [config]：{defaults['selected_profile']}"
        )
    profile_path = config_dir / profile_filename
    if not profile_path.is_file():
        raise FileNotFoundError(f"旧工具测试方案不存在：{profile_path}")

    profile_parser = configparser.RawConfigParser()
    profile_parser.read(profile_path, encoding="utf-8")
    from line_check_assistant.config_store import ChannelConfigStore
    power_store = ChannelConfigStore(config_dir / 'network_card_ip.ini')
    power_bindings = ()
    serial_port = ''
    if power_store.has_independent_power_mapping():
        if not allow_independent_power:
            raise ReviewRequired('configuration_incomplete', '独立电源映射须由已适配的受保护入口执行', 'channels', 'power')
        try:
            indexed = index_power_bindings(power_store.load_power_bindings())
            numbers = tuple(item.number for item in selected_channels)
            if len(set(numbers)) != len(numbers) or any(number not in indexed for number in numbers):
                raise ValueError('所选项目通道缺少完整电源映射或通道重复')
            power_bindings = tuple(indexed[number] for number in numbers)
        except ValueError as error:
            raise ReviewRequired('configuration_incomplete', str(error), 'channels', 'power') from error
    else:
        # Retain the historical parser's case-insensitive legacy option lookup.
        power_parser = configparser.RawConfigParser()
        power_parser.read(config_dir / 'network_card_ip.ini', encoding='utf-8')
        serial_port = power_parser.get('power_supply', 'serial_port', fallback='').strip().upper()
    if not serial_port and not power_bindings:
        raise ReviewRequired('configuration_incomplete', "执行开关机测试需要配置程控电源 COM 口", 'channels', 'power')
    telnet_default_on = profile_parser.get(
        "telnet", "telnet_default_on", fallback="1"
    ).strip()
    if telnet_default_on not in {"0", "1"}:
        raise ReviewRequired('configuration_incomplete', "[telnet] telnet_default_on 只能是 0 或 1",
                             'configuration', 'telnet_default_on')
    connect_wifi_enable = profile_parser.getboolean(
        "connect_wifi", "enable", fallback=False
    )
    product_solution = profile_parser.get(
        "connect_wifi", "product_solution", fallback="openwrt"
    ).strip().lower() or 'openwrt'
    wifi_test_2g_enable = profile_parser.getboolean(
        "connect_wifi", "test_2g_enable", fallback=True
    )
    wifi_test_5g_enable = profile_parser.getboolean(
        "connect_wifi", "test_5g_enable", fallback=True
    )
    wifi_auth_mode = profile_parser.get(
        "connect_wifi", "auth_mode", fallback="WPA2-PSK"
    ).strip() or "WPA2-PSK"
    wifi_cipher = profile_parser.get(
        "connect_wifi", "cipher", fallback="AES"
    ).strip() or "AES"
    wifi_choose_wireless_card = profile_parser.getboolean(
        "connect_wifi", "choose_wireless_card", fallback=False
    )
    wifi_wireless_card_name = profile_parser.get(
        "connect_wifi", "wireless_card_name", fallback=""
    ).strip()
    if connect_wifi_enable and wifi_choose_wireless_card and not wifi_wireless_card_name:
        raise ReviewRequired('configuration_incomplete', "WiFi 连接测试已勾选指定无线网卡，但无线网卡名称为空",
                             'configuration', 'wireless_card_name')
    from src.models.wifi_test_models import WifiTestOptions
    from src.services.wifi_connection_service import validate_wifi_options
    wifi_options = WifiTestOptions(
        profile_parser.get('connect_wifi', 'connection_test_mode', fallback='per_band').strip(),
        profile_parser.get('connect_wifi', 'security_source', fallback='auto').strip(),
        profile_parser.getboolean('connect_wifi', 'wireless_ping_enable', fallback=False),
        profile_parser.get('connect_wifi', 'wireless_ping_target', fallback='').strip(),
    )
    if defaults['communication_method'] == 'telnet':
        validate_wifi_options(wifi_options, connect_wifi_enable, product_solution)
    request_url = profile_parser.get(
        defaults["communication_method"], "request_url", fallback=""
    ).strip()
    ping_target_ip = _extract_ipv4(request_url)
    emails = parser.get("Emails", "emails", fallback="").strip().replace('"', "")
    property_retry_interval_seconds = 60
    test_project_config_path = config_dir / LEGACY_TEST_PROJECT_FILENAME
    if test_project_config_path.is_file():
        from line_check_assistant.test_item_config_store import TestItemConfigStore
        property_retry_interval_seconds = TestItemConfigStore(test_project_config_path).load().order.command_fail_retry_interval_time

    return LegacyPowerTestRequest(
        tool_root=resolved_root,
        communication_method=defaults["communication_method"],
        serial_port=serial_port,
        baud_rate=defaults["baud_rate"],
        selected_profile=defaults["selected_profile"],
        profile_filename=profile_filename,
        startup_time=int(defaults["startup_time"]),
        interval_time=int(defaults["interval_time"]),
        number_of_tests=int(defaults["number_of_tests"]),
        wait_command_done=int(defaults["wait_command_done"]),
        telnet_enable=telnet_default_on == "0",
        emails=emails,
        connect_wifi_enable=connect_wifi_enable,
        product_solution=product_solution,
        wifi_test_2g_enable=wifi_test_2g_enable,
        wifi_test_5g_enable=wifi_test_5g_enable,
        wifi_auth_mode=wifi_auth_mode,
        wifi_cipher=wifi_cipher,
        wifi_choose_wireless_card=wifi_choose_wireless_card,
        wifi_wireless_card_name=wifi_wireless_card_name,
        channels=selected_channels,
        ping_target_ip=ping_target_ip,
        wifi_connection_test_mode=wifi_options.connection_test_mode,
        wifi_security_source=wifi_options.security_source,
        wireless_ping_enable=wifi_options.wireless_ping_enable,
        wireless_ping_target=wifi_options.wireless_ping_target,
        shared_power=bool(power_bindings),
        power_bindings=power_bindings,
        property_retry_interval_seconds=property_retry_interval_seconds,
    )


def run_legacy_power_test(request, emit, stop_event, *, process_context=None,
                          on_progress=None, on_channel_progress=None,
                          on_channel_status=None, on_channel_history=None,
                          resume_session=None, initial_completed=None,
                          initialize_power=True, diagnostic_observer=None, on_terminal_failure=None):
    """Run one serial-port owner; recovery sessions retain channel state."""
    kwargs = dict(process_context=process_context, on_progress=on_progress,
                  on_channel_progress=on_channel_progress,
                  on_channel_status=on_channel_status, on_channel_history=on_channel_history,
                  resume_session=resume_session, initial_completed=initial_completed,
                  initialize_power=initialize_power)
    if diagnostic_observer is not None:
        kwargs["diagnostic_observer"] = diagnostic_observer
    if on_terminal_failure is not None:
        kwargs['on_terminal_failure'] = on_terminal_failure
    if resume_session is None:
        return _run_legacy_power_test(request, emit, stop_event, **kwargs)
    # Recovery callers already own process_lock. Original runs acquire it here.
    if initialize_power:
        resume_session.process_lock.acquire()
    try:
        return _run_legacy_power_test(request, emit, stop_event, **kwargs)
    finally:
        resume_session.detach()
        if initialize_power:
            resume_session.original_done = True
            resume_session.process_lock.release()


def _run_legacy_power_test(
    request: LegacyPowerTestRequest,
    emit: Output,
    stop_event: threading.Event,
    *,
    process_context=None,
    on_progress: ProgressOutput | None = None,
    on_channel_progress: ChannelProgressOutput | None = None,
    on_channel_status: ChannelStatusOutput | None = None,
    on_channel_history: ChannelHistoryOutput | None = None,
    resume_session=None, initial_completed=None, initialize_power=True,
    diagnostic_observer=None, on_terminal_failure=None,
) -> LegacyPowerTestResult:
    """在独立无 GUI 子进程运行旧 ``Start All``，同步等待最终结果。"""
    context = process_context or multiprocessing.get_context("spawn")
    diagnostic_run_id = resume_session.run_id if resume_session is not None else uuid.uuid4().hex
    def observe_diagnostic(message):
        if diagnostic_observer is not None:
            try:
                diagnostic_observer(dict(message, run_id=diagnostic_run_id))
            except Exception:
                pass  # AI旁路故障不改变测试流程、判据和停止语义。
    observe_diagnostic({"type": "diagnostic_start"})
    for channel in request.channels:
        observe_diagnostic({"type": "diagnostic_settings", "channel": channel.number,
            "attempt": (resume_session.attempts.get(channel.number, 0) if resume_session else 0),
            "settings": {"communication_method": request.communication_method,
                         "number_of_tests": request.number_of_tests,
                         "wireless_ping_target": request.wireless_ping_target,
                         "wifi_wireless_card_name": request.wifi_wireless_card_name if request.wifi_choose_wireless_card else "",
                         "wifi_test_2g_enable": request.wifi_test_2g_enable,
                         "wifi_test_5g_enable": request.wifi_test_5g_enable}})
    message_queue = context.Queue()
    child_stop_event = context.Event()
    initial_completed = initial_completed or {}
    control_queue = context.Queue() if resume_session is not None else None
    worker_args = (request, message_queue, child_stop_event)
    if resume_session is not None or initial_completed or not initialize_power:
        worker_args += (control_queue, resume_session.run_id if resume_session else uuid.uuid4().hex,
                        dict(resume_session.attempts) if resume_session else {},
                        initial_completed, initialize_power)
    process = context.Process(
        target=_legacy_start_all_worker,
        args=worker_args,
        name="legacy-start-all-headless",
    )
    emit(
        "[执行开关机测试] 启动旧 Start All 无GUI业务："
        f"通信={request.communication_method}，"
        + ("电源映射=" + '、'.join(f'CH{b.project_channel:02d}→{b.port}/CH{b.physical_channel}' for b in request.power_bindings) + '，'
            if request.power_bindings else f"COM={request.serial_port}，") +
        f"通道={[item.number for item in request.channels]}，循环={request.number_of_tests}次"
    )
    if request.connect_wifi_enable:
        wifi_card = (
            request.wifi_wireless_card_name
            if request.wifi_choose_wireless_card
            else "自动选择首张可用无线网卡"
        )
        emit(
            "[执行开关机测试] WiFi连接配置：主控=启用，"
            f"2.4G={'启用' if request.wifi_test_2g_enable else '关闭'}，"
            f"5G={'启用' if request.wifi_test_5g_enable else '关闭'}，"
            f"方案={request.product_solution}，认证={request.wifi_auth_mode}，"
            f"加密={request.wifi_cipher}，网卡={wifi_card}"
        )
        if request.communication_method == 'telnet':
            emit('[执行开关机测试] ' + wifi_request_summary(request))
    else:
        emit("[执行开关机测试] WiFi连接配置：主控=关闭，本次跳过 WiFi 连接测试。")
    completed_by_channel = {item.number: initial_completed.get(item.number, 0) for item in request.channels}
    last_reported_cycle = 0
    if on_progress is not None:
        on_progress(min(completed_by_channel.values()), request.number_of_tests)
    process.start()
    try:
        if resume_session is not None:
            resume_session.attach(control_queue, tuple(completed_by_channel))
        if on_channel_progress is not None:
            for channel in request.channels:
                completed = completed_by_channel[channel.number]
                on_channel_progress(channel.number, completed, request.number_of_tests,
                                    f"等待第{completed + 1}轮")

        final_result: LegacyPowerTestResult | None = None
        stop_deadline: float | None = None
        exit_drain_deadline: float | None = None
        recent_log_times: dict[tuple[str, str], float] = {}
        last_forwarded_log_key: tuple[str, str] | None = None
        forwarded_login_success_ips: set[str] = set()
        channel_details: dict[int, str] = {}
        finished_channels: set[int] = set()
        started_by_channel: dict[int, int] = {}
        failed_verifications = {}
        legacy_command_notices = LegacyCommandNoticeEvidence()
        checked_command_notices = {}
        property_collecting = False
        wifi_history = PowerTestWifiHistory(completed_by_channel, request.number_of_tests)

        def active_command_cycle(channel):
            if channel not in completed_by_channel or channel in finished_channels:
                return None
            # 旧 SSH 没有逐轮开始信号，结果文件会在进入下一轮前交付已完成轮次。
            cycle = max(started_by_channel.get(channel, 0), completed_by_channel[channel] + 1)
            return cycle if cycle <= request.number_of_tests else None

        emit(
            "[执行开关机测试] 已启用精简日志：保留每轮开始/正常结论、关键结果、"
            "警告/错误、程控电源指令和最终结论。"
        )
        while process.is_alive() or final_result is None or property_collecting:
            if stop_event.is_set() and not child_stop_event.is_set():
                emit("[执行开关机测试] 收到停止请求，正在通知旧业务停止所有通道。")
                child_stop_event.set()
                stop_deadline = time.monotonic() + LEGACY_STOP_GRACE_SECONDS
            if stop_deadline is not None and process.is_alive() and time.monotonic() >= stop_deadline:
                emit("[执行开关机测试] 旧业务未在停止宽限期内退出，终止本次无GUI专用子进程。")
                process.terminate()
                process.join(timeout=2)
                return LegacyPowerTestResult(False, "用户停止，旧业务子进程已终止")

            try:
                message = message_queue.get(timeout=LEGACY_PROCESS_POLL_SECONDS)
            except queue.Empty:
                if not process.is_alive():
                    if exit_drain_deadline is None:
                        exit_drain_deadline = time.monotonic() + LEGACY_RESULT_DRAIN_SECONDS
                    elif time.monotonic() >= exit_drain_deadline:
                        break
                continue

            if resume_session is not None:
                if not resume_session.accepts(message):
                    continue
                resume_session.observe(message)
            message_type = message.get("type")
            if message_type == 'command_notice_failure':
                channel = message['channel']
                cycle = active_command_cycle(channel)
                if cycle is not None and message['cycle'] == cycle:
                    checked_command_notices[channel] = message
                continue
            if message_type in ('command_check', 'ra0_check') and not request.use_command_checks:
                cycle = active_command_cycle(message.get('channel'))
                if cycle is not None and message.get('cycle') == cycle:
                    legacy_command_notices.observe(message)
            if message_type == 'test_notification' and not message.get('normal') and not message.get('kind'):
                # 续跑代次已经过滤。仅补充当前通道的检测证据，不改变通知时机或测试结论。
                channel = message.get('channel')
                cycle = started_by_channel.get(channel, 0)
                if cycle > completed_by_channel.get(channel, 0) and channel not in finished_channels:
                    message.setdefault('cycle', cycle)
                if message.get('reason') == 'command' and channel in failed_verifications:
                    failure_cycle, fields = failed_verifications.pop(channel)
                    if (failure_cycle == active_command_cycle(channel)
                            and message.get('cycle', failure_cycle) == failure_cycle):
                        message.update(fields)
                        message.setdefault('cycle', failure_cycle)
                if message.get('reason') == 'wifi_test':
                    message['reason'] = wifi_history.failure_code(channel, message.get('cycle'), message.get('band'))
            observe_diagnostic(message)
            if message_type == "property_lifecycle":
                property_collecting = message["active"]
                continue
            if message_type == "property_log":
                emit(f"[执行开关机测试] [属性一致性] {message['message']}")
                continue
            if message_type == "property_history":
                channel_number = int(message.get("channel", 0))
                cycle = int(message.get("cycle", 0))
                status = str(message.get("status", "failed"))
                detail = str(message.get("detail", "属性一致性检测未通过"))
                if channel_number in completed_by_channel:
                    if on_channel_history is not None:
                        on_channel_history(channel_number, cycle, status, detail)
                    if status == "failed":
                        channel_details[channel_number] = detail
                    elif status == "success":
                        channel_details.pop(channel_number, None)
                continue
            if message_type == 'wifi_log_created':
                # 路径已由当前会话登记；不参与业务结果、进度或日志去重。
                continue
            if message_type == 'result_log_created':
                continue  # 只读证据登记，不参与原测试结果。
            if message_type == "channel_started":
                channel_number = message["channel"]
                wifi_history.reset(channel_number)
                failed_verifications.pop(channel_number, None)
                legacy_command_notices.reset(channel_number)
                checked_command_notices.pop(channel_number, None)
                if message.get("attempt", 0):
                    finished_channels.discard(channel_number)
                    started_by_channel.pop(channel_number, None)
                    detail = f"续跑开始：第{message['completed'] + 1}/{request.number_of_tests}轮"
                    channel_details.pop(channel_number, None)
                    if on_channel_status:
                        on_channel_status(channel_number, "running", detail)
                    if on_channel_history:
                        on_channel_history(channel_number, message['completed'] + 1, "resume", detail)
                    emit(f"[通道续跑] 通道 {channel_number} {detail}。")
                continue
            if message_type == "log":
                level = str(message.get("level", "info")).upper()
                raw_text = str(message.get("message", ""))
                source = str(message.get("source", "signal")).lower()
                for channel_number, cycle, status, detail in wifi_history.consume(raw_text):
                    if status == "success":
                        channel_details.pop(channel_number, None)
                    else:
                        channel_details[channel_number] = detail
                    if on_channel_history is not None:
                        on_channel_history(channel_number, cycle, status, detail)
                    if on_channel_status is not None:
                        on_channel_status(channel_number, status, detail)
                history_error = _legacy_channel_history_error_from_log(raw_text)
                if history_error is not None and on_channel_history is not None:
                    channel_number, status, detail = history_error
                    if channel_number in completed_by_channel:
                        current_cycle = min(
                            max(completed_by_channel[channel_number] + 1, 1),
                            request.number_of_tests,
                        )
                        on_channel_history(channel_number, current_cycle, status, detail)
                normalized_text = LEGACY_LOG_WHITESPACE_PATTERN.sub(" ", raw_text).strip()
                channel_status = _legacy_channel_status_from_log(normalized_text)
                normal_match = LEGACY_NORMAL_CYCLE_RESULT_PATTERN.fullmatch(normalized_text)
                start_match = LEGACY_CYCLE_START_PATTERN.fullmatch(normalized_text)
                if channel_status is not None:
                    channel_number = channel_status[0]
                    # 旧轮次正常行可能被重复转发；不能覆盖下一轮异常或最终失败。
                    if channel_number not in completed_by_channel or channel_number in finished_channels:
                        channel_status = None
                    elif normal_match is not None and not (
                        completed_by_channel[channel_number]
                        < int(normal_match.group("cycle")) <= request.number_of_tests
                    ):
                        channel_status = None
                    elif start_match is not None:
                        cycle = int(start_match.group("cycle"))
                        if not (
                            max(completed_by_channel[channel_number],
                                started_by_channel.get(channel_number, 0))
                            < cycle <= request.number_of_tests
                        ):
                            channel_status = None
                        else:
                            started_by_channel[channel_number] = cycle
                if channel_status is not None:
                    channel_number, status, detail = channel_status
                    failed_verifications.pop(channel_number, None)
                    if start_match is not None or normal_match is not None:
                        legacy_command_notices.reset(channel_number)
                        checked_command_notices.pop(channel_number, None)
                    if status == 'failed' and source == 'signal':
                        failure = LEGACY_COMMAND_FAILURE_PATTERN.fullmatch(normalized_text)
                        cycle = active_command_cycle(channel_number)
                        if cycle is not None and failure and len(failure['attempts']) <= 4:
                            count = int(failure['attempts'])
                            fields = dict(verification_count=count)
                            # 行内命令以原文关联，避免折叠空白后误认为允许公开的命令。
                            original = LEGACY_COMMAND_FAILURE_PATTERN.fullmatch(raw_text.rstrip('\r\n'))
                            if original:
                                command = original['command']
                                if request.use_command_checks:
                                    checked = checked_command_notices.pop(channel_number, None)
                                    if checked and checked['cycle'] == cycle and checked['command'] == command:
                                        fields = checked['fields']
                                else:
                                    fields = legacy_command_notices.take(channel_number, cycle, command, count)
                            failed_verifications[channel_number] = (cycle, fields)
                    if status == "running" or normal_match is not None:
                        channel_details.pop(channel_number, None)
                    else:
                        channel_details[channel_number] = detail
                    # 重试过程和最终失败必须在主日志精简/去重之前单独上报；
                    # "重试后成功"也属于本次重试历史的一部分，不能因状态恢复而丢失。
                    if on_channel_history is not None and (
                        status in {"retry", "failed"}
                        or (status == "success" and "重试" in detail)
                    ):
                        completed_cycle = completed_by_channel.get(channel_number, 0)
                        current_cycle = min(
                            max(completed_cycle + 1, 1), request.number_of_tests
                        )
                        on_channel_history(channel_number, current_cycle, status, detail)
                    if on_channel_status is not None:
                        on_channel_status(channel_number, status, detail)
                channel_progress = _legacy_channel_progress_from_log(
                    normalized_text,
                    request.number_of_tests,
                )
                if channel_progress is not None:
                    channel_number, completed_cycle, stage = channel_progress
                    if channel_number in completed_by_channel:
                        completed_by_channel[channel_number] = max(
                            completed_by_channel[channel_number],
                            completed_cycle,
                        )
                        if resume_session is not None:
                            resume_session.progress(channel_number, completed_by_channel[channel_number])
                        if on_channel_progress is not None:
                            on_channel_progress(
                                channel_number,
                                completed_by_channel[channel_number],
                                request.number_of_tests,
                                stage,
                            )
                completed_cycle = _overall_completed_cycle(
                    completed_by_channel,
                    normalized_text,
                    request.number_of_tests,
                )
                if (
                    on_progress is not None
                    and completed_cycle is not None
                    and completed_cycle > last_reported_cycle
                ):
                    last_reported_cycle = completed_cycle
                    on_progress(completed_cycle, request.number_of_tests)
                if not _should_forward_legacy_log(level, raw_text, source):
                    continue
                text = _format_legacy_operator_log(raw_text, request.ping_target_ip)
                login_match = LEGACY_LOGIN_SUCCESS_PATTERN.fullmatch(
                    LEGACY_LOG_WHITESPACE_PATTERN.sub(" ", text).strip()
                )
                if login_match is not None:
                    source_ip = login_match.group("source_ip")
                    if source_ip in forwarded_login_success_ips:
                        continue
                    forwarded_login_success_ips.add(source_ip)
                dedup_key = _legacy_log_dedup_key(level, text)
                if dedup_key == last_forwarded_log_key:
                    continue
                now = time.monotonic()
                if now - recent_log_times.get(dedup_key, float("-inf")) < LEGACY_LOG_DEDUP_SECONDS:
                    continue
                recent_log_times[dedup_key] = now
                if len(recent_log_times) > 128:
                    recent_log_times = {
                        key: seen_at
                        for key, seen_at in recent_log_times.items()
                        if now - seen_at < LEGACY_LOG_DEDUP_SECONDS
                    }
                emit(f"[旧工具Logs][{level}] {text}")
                last_forwarded_log_key = dedup_key
            elif message_type == "channel_result":
                channel_number = int(message.get("channel", 0))
                ok = bool(message.get("ok"))
                if channel_number not in completed_by_channel:
                    continue
                finished_channels.add(channel_number)
                legacy_command_notices.reset(channel_number)
                checked_command_notices.pop(channel_number, None)
                failed_verifications.pop(channel_number, None)
                wifi_failures = wifi_history.finish(
                    channel_number, ok=ok, cancelled=bool(message.get("cancelled")),
                )
                for _, cycle, status, detail in wifi_failures:
                    channel_details[channel_number] = detail
                    if on_channel_history is not None:
                        on_channel_history(channel_number, cycle, status, detail)
                if message.get("cancelled"):
                    detail = "用户停止，保留已完成轮次"
                    completed = completed_by_channel[channel_number]
                    if on_channel_progress is not None:
                        on_channel_progress(channel_number, completed, request.number_of_tests, detail)
                    if on_channel_status is not None:
                        on_channel_status(channel_number, "stopped", detail)
                    emit(f"[执行开关机测试] 通道 {channel_number} 已停止，保留已完成 {completed}/{request.number_of_tests} 轮。")
                    continue
                if ok:
                    status, detail = "success", "所有测试项验证成功"
                    completed_by_channel[channel_number] = request.number_of_tests
                    if resume_session is not None:
                        resume_session.progress(channel_number, request.number_of_tests)
                    if on_channel_progress is not None:
                        on_channel_progress(
                            channel_number,
                            request.number_of_tests,
                            request.number_of_tests,
                            detail,
                        )
                else:
                    status = "failed"
                    detail = channel_details.get(
                        channel_number,
                        "测试失败，详细信息请查看执行日志",
                    )
                    if on_terminal_failure is not None:
                        try:
                            on_terminal_failure(channel_number,
                                                min(completed_by_channel[channel_number] + 1, request.number_of_tests))
                        except Exception:
                            emit('[挂测通知] 通道最终失败事件未交付，原测试结果保持。')
                if message.get('attempt', 0) and on_channel_history and not wifi_failures:
                    on_channel_history(channel_number,
                                       min(completed_by_channel[channel_number] + 1, request.number_of_tests),
                                       status, '续跑' + ('成功：' if ok else '失败：') + detail)
                if on_channel_status is not None:
                    on_channel_status(channel_number, status, detail)
            elif message_type == "stage":
                emit(f"[执行开关机测试] {message.get('message', '')}")
                last_forwarded_log_key = None
            elif message_type == "result":
                final_result = LegacyPowerTestResult(
                    bool(message.get("ok")),
                    str(message.get("detail", "")),
                )

        process.join(timeout=2)
        if process.is_alive():
            process.terminate()
            process.join()
        if final_result is None:
            detail = f"旧业务子进程异常退出，exitcode={process.exitcode}"
            emit(f"[执行开关机测试] 失败：{detail}")
            return LegacyPowerTestResult(False, detail)
        if final_result.ok and on_progress is not None and last_reported_cycle < request.number_of_tests:
            on_progress(request.number_of_tests, request.number_of_tests)
        outcome = '已停止' if stop_event.is_set() else ('成功' if final_result.ok else '失败')
        emit(f"[执行开关机测试] {outcome}：{final_result.detail}")
        return final_result
    finally:
        observe_diagnostic({"type": "diagnostic_stop" if stop_event.is_set() else "diagnostic_end"})
        if process.is_alive():
            process.terminate()
        process.join()
        if resume_session is not None:
            resume_session.detach()
        for ipc_queue in (message_queue, control_queue):
            close = getattr(ipc_queue, 'close', None)
            if callable(close):
                close()


class _HeadlessSignal:
    def __init__(self) -> None:
        self._callbacks: list[Callable[..., None]] = []

    def __getitem__(self, _signature):
        return self

    def connect(self, callback: Callable[..., None]) -> None:
        self._callbacks.append(callback)

    def emit(self, *args) -> None:
        for callback in tuple(self._callbacks):
            callback(*args)


class _HeadlessSignalDescriptor:
    def __init__(self) -> None:
        self._storage_name = ""

    def __set_name__(self, _owner, name: str) -> None:
        self._storage_name = f"__headless_signal_{name}"

    def __get__(self, instance, _owner):
        if instance is None:
            return self
        signal = instance.__dict__.get(self._storage_name)
        if signal is None:
            signal = _HeadlessSignal()
            instance.__dict__[self._storage_name] = signal
        return signal


class _HeadlessQThread:
    def __init__(self, *_args, **_kwargs) -> None:
        pass


def _install_headless_legacy_stubs(request: LegacyPowerTestRequest):
    """替代旧业务只用于信号/配置的 PyQt 类，确保不创建任何 GUI。"""
    qt_package = types.ModuleType("PyQt5")
    qt_package.__path__ = []  # type: ignore[attr-defined]
    qt_core = types.ModuleType("PyQt5.QtCore")
    qt_core.QThread = _HeadlessQThread
    qt_core.pyqtSignal = lambda *_args, **_kwargs: _HeadlessSignalDescriptor()
    sys.modules["PyQt5"] = qt_package
    sys.modules["PyQt5.QtCore"] = qt_core

    class HeadlessOnuConfig:
        connect_wifi_enable_status = int(request.connect_wifi_enable)
        choose_test_2g_flag = int(request.wifi_test_2g_enable)
        choose_test_5g_flag = int(request.wifi_test_5g_enable)
        connect_wifi_auth_mode = request.wifi_auth_mode
        connect_wifi_ciper = request.wifi_cipher
        Onu_solution_type = request.product_solution
        choose_wireless_card_flag = int(request.wifi_choose_wireless_card)
        choose_wireless_card_name = request.wifi_wireless_card_name
        wifi_connection_test_mode = getattr(request, 'wifi_connection_test_mode', 'per_band')
        iface_names: list[str] = []

    onu_module = types.ModuleType("test_case.Onu_config")
    onu_module.OnuCongfig = HeadlessOnuConfig
    sys.modules["test_case.Onu_config"] = onu_module
    return HeadlessOnuConfig


class _ForwardingLegacyLogger:
    """旧业务 logger 适配；仅用户明确允许的WiFi信息摘要保留明文密码。"""

    def __init__(self, message_queue, secrets: Sequence[str]) -> None:
        self.message_queue = message_queue
        self.secrets = tuple(secret for secret in secrets if secret)

    def redact(self, message) -> str:
        text = str(message)
        for secret in self.secrets:
            text = text.replace(secret, "***")
        return text

    def _write(self, level: str, message) -> None:
        self.message_queue.put(
            {
                "type": "log",
                "level": level,
                "message": self.redact(message),
                "source": "logger",
            }
        )

    def info(self, message, *_args, **_kwargs) -> None:
        self._write("info", message)

    def wifi_credentials(self, channel: int, cycle: int, values) -> None:
        """每次通道执行首次读取后显示一次；不放开其它日志的敏感值过滤。"""
        self.message_queue.put({
            "type": "log", "level": "info", "source": "logger",
            "message": (f"[WiFi测试] 通道{channel} 第{cycle}轮 WiFi信息："
                        f"2.4G SSID={values[0]}，密码={values[1]}；"
                        f"5G SSID={values[2]}，密码={values[3]}"),
        })

    def warning(self, message, *_args, **_kwargs) -> None:
        self._write("warning", message)

    def error(self, message, *_args, **_kwargs) -> None:
        self._write("error", message)

    def debug(self, message, *_args, **_kwargs) -> None:
        return


class _ForwardingLegacyResultFile:
    """保留旧结果文件写入，并转发完整的单轮正常结果行。

    生产开关机任务可启用 ``timestamp_lines``，为每条非空物理行补充本地
    时间戳。默认关闭以兼容只读转发和历史测试。
    """

    def __init__(self, opened_file, message_queue, *, timestamp_lines: bool = False) -> None:
        self._opened_file = opened_file
        self._message_queue = message_queue
        self._text_buffer = ""
        self._timestamp_lines = timestamp_lines
        self._write_buffer = b""

    def write(self, data):
        if isinstance(data, str):
            payload = data.encode("utf-8")
        elif isinstance(data, (bytes, bytearray, memoryview)):
            payload = bytes(data)
        else:
            raise TypeError("结果日志只支持写入 str 或 bytes")

        if not self._timestamp_lines:
            written = self._opened_file.write(payload)
            captured = payload[:written] if isinstance(written, int) else payload
            self._capture(captured.decode("utf-8", errors="replace"))
            return written

        self._write_buffer += payload
        while b"\n" in self._write_buffer:
            line, self._write_buffer = self._write_buffer.split(b"\n", 1)
            self._write_timestamped_line(line + b"\n")
        return len(data)

    def _write_timestamped_line(self, line: bytes) -> None:
        body = line[:-1]
        newline = b"\n"
        if body.endswith(b"\r"):
            body = body[:-1]
            newline = b"\r\n"
        original_line = body + newline
        self._capture(body.decode("utf-8", errors="replace"))
        if not body or LEGACY_RESULT_LINE_TIMESTAMP_PATTERN.match(body):
            output = original_line
        else:
            timestamp = time.strftime("%Y-%m-%d-%H:%M:%S", time.localtime()).encode("ascii")
            output = timestamp + b" " + original_line
        self._opened_file.write(output)

    def _flush_timestamp_buffer(self) -> None:
        if not self._write_buffer:
            return
        body = self._write_buffer
        self._write_buffer = b""
        self._capture(body.decode("utf-8", errors="replace").rstrip("\r"))
        if not body or LEGACY_RESULT_LINE_TIMESTAMP_PATTERN.match(body):
            output = body
        else:
            timestamp = time.strftime("%Y-%m-%d-%H:%M:%S", time.localtime()).encode("ascii")
            output = timestamp + b" " + body
        self._opened_file.write(output)

    def _capture(self, text: str) -> None:
        self._text_buffer += text
        while "\n" in self._text_buffer:
            line, self._text_buffer = self._text_buffer.split("\n", 1)
            self._forward_if_normal_cycle_result(line.rstrip("\r"))

    def _forward_if_normal_cycle_result(self, line: str) -> None:
        if LEGACY_NORMAL_CYCLE_RESULT_PATTERN.fullmatch(line):
            self._message_queue.put(
                {
                    "type": "log",
                    "level": "info",
                    "message": line,
                    "source": "result_file",
                }
            )

    def __enter__(self):
        self._opened_file.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._flush_timestamp_buffer()
        if self._text_buffer:
            self._forward_if_normal_cycle_result(self._text_buffer.rstrip("\r"))
            self._text_buffer = ""
        return self._opened_file.__exit__(exc_type, exc_value, traceback)

    def close(self):
        self._flush_timestamp_buffer()
        return self._opened_file.close()

    def __getattr__(self, name: str):
        return getattr(self._opened_file, name)


def _is_legacy_command_result_file(file, mode: str) -> bool:
    if "b" not in mode or not ({"w", "a"} & set(mode)):
        return False
    try:
        path = Path(file)
    except TypeError:
        return False
    filename_match = LEGACY_COMMAND_RESULT_FILENAME_PATTERN.fullmatch(path.name)
    if filename_match is None:
        return False
    device_number = filename_match.group("device_number")
    return (
        path.parent.name == f"device_{device_number}"
        and path.parent.parent.name == "test_results"
    )


def _install_legacy_result_log_forwarder(message_queue, record_paths=False, *, timestamp_lines=False):
    """在当前旧业务子进程内安装窄范围结果文件转发器。"""
    original_open = builtins.open

    def forwarding_open(file, mode="r", *args, **kwargs):
        opened_file = original_open(file, mode, *args, **kwargs)
        if _is_legacy_command_result_file(file, str(mode)):
            if record_paths:
                try:
                    path = Path(file).resolve()
                    match = LEGACY_COMMAND_RESULT_FILENAME_PATTERN.fullmatch(path.name)
                    message_queue.put({"type": "result_log_created", "channel": int(match["device_number"]),
                                       "path": str(path)})
                except Exception:
                    pass  # 证据登记失败不影响原文件与业务。
            return _ForwardingLegacyResultFile(
                opened_file, message_queue, timestamp_lines=timestamp_lines
            )
        return opened_file

    builtins.open = forwarding_open

    def restore() -> None:
        if builtins.open is forwarding_open:
            builtins.open = original_open

    return restore


def _read_profile_secrets(tool_root: Path, profile_filename: str) -> tuple[str, ...]:
    parser = configparser.RawConfigParser()
    parser.read(tool_root / "config" / profile_filename, encoding="utf-8")
    return tuple(
        parser.get(section, option, fallback="")
        for section, option in (("telnet", "password"), ("ssh", "password"))
    )


def _connect_legacy_log_signals(worker, message_queue) -> None:
    for signal_name, level in (
        ("show_signal", "info"),
        ("show_signal_warning", "warning"),
        ("show_signal_error", "error"),
    ):
        signal = getattr(worker, signal_name, None)
        if signal is None:
            continue
        signal[str].connect(
            lambda text, log_level=level: message_queue.put(
                {
                    "type": "log",
                    "level": log_level,
                    "message": str(text),
                    "source": "signal",
                }
            )
        )


class _AttemptQueue:
    """Stamp channel-thread logs and result-file events before IPC."""
    def __init__(self, target, run_id):
        self.target = target
        self.run_id = run_id
        self.local = threading.local()

    def put(self, message):
        message = dict(message, run_id=self.run_id)
        if hasattr(self.local, 'channel'):
            message.update(channel=self.local.channel, attempt=self.local.attempt)
        self.target.put(message)


def _legacy_start_all_worker(request, message_queue, stop_event, control_queue=None,
                             run_id="", attempts=None, initial_completed=None,
                             initialize_power=True) -> None:
    """子进程入口；必须保持模块顶层，供 Windows spawn / PyInstaller 调用。"""
    attempts = dict(attempts or {})
    initial_completed = initial_completed or {}
    if control_queue is not None:
        message_queue = _AttemptQueue(message_queue, run_id)
    serial_client = None
    legacy_worker = None
    power_consumer = None
    restore_result_log_open = None
    wifi_logs = None
    property_run = None
    try:
        if request.power_bindings:
            mapped = index_power_bindings(request.power_bindings)
            if not request.shared_power or set(mapped) != {item.number for item in request.channels}:
                raise ValueError('独立电源映射必须取得共享电源保护，且与本次全部项目通道一致')
        tool_root = Path(request.tool_root).resolve()
        os.chdir(tool_root)
        from src.services.power_worker_lifetime import publish_power_worker
        publish_power_worker(tool_root)
        # Project snapshots contain configuration/output, while business code stays
        # in the application package. Never change the main process directory.
        from line_check_assistant.paths import resolve_tool_root
        source_root = resolve_tool_root() / "Auto_power_on_off_tool"
        if source_root != tool_root:
            sys.path.insert(0, str(source_root))
        sys.path.insert(0, str(tool_root))
        onu_config_class = _install_headless_legacy_stubs(request)
        if request.connect_wifi_enable:
            import pywifi

            onu_config_class.iface_names = [
                interface.name() for interface in pywifi.PyWiFi().interfaces()
            ]
            if not onu_config_class.iface_names:
                raise RuntimeError("已启用 WiFi 连接测试，但当前电脑没有可用无线网卡")
            if (
                request.wifi_choose_wireless_card
                and request.wifi_wireless_card_name not in onu_config_class.iface_names
            ):
                raise RuntimeError(
                    "指定的无线网卡不存在或未启用："
                    f"{request.wifi_wireless_card_name}；当前可用："
                    f"{', '.join(onu_config_class.iface_names)}"
                )
            if (request.communication_method == 'telnet' and request.wireless_ping_enable
                    and (request.wifi_connection_test_mode == 'unified'
                         or request.wifi_test_2g_enable or request.wifi_test_5g_enable)):
                from src.core.wireless_ping import preflight_raw_socket
                preflight_raw_socket()

        from common.serilal_client import Serial
        if request.communication_method == "telnet":
            from test_case.powe_on_off_telnet import PowerOnOffTelnet as WorkerClass
        else:
            from test_case.power_on_off_ssh import PowerOnOffSsh as WorkerClass

        secrets = _read_profile_secrets(tool_root, request.profile_filename)
        command_checks = None
        command_dut_channels = {}
        if request.use_command_checks:
            from src.services.command_check_service import NO_COMMAND_CHECKS, enabled_checks, resolve_command_dut_channels
            command_checks = enabled_checks(tool_root / 'config')
            command_dut_channels = resolve_command_dut_channels(tool_root / 'config', command_checks)
            summary = f'已加载 {len(command_checks)} 项启用的命令检测' if command_checks else NO_COMMAND_CHECKS
            if command_checks and request.command_total_attempts is not None:
                summary += f'，重试次数 {request.command_total_attempts} 次（含首次）'
            message_queue.put({'type': 'stage', 'message': summary})
        if request.communication_method == 'telnet' and request.connect_wifi_enable:
            output_queue = message_queue
            wifi_logs = WifiResultLogWriter(
                tool_root, lambda text: output_queue.put({'type': 'stage', 'message': text}),
                on_created=lambda channel, attempt, path: output_queue.put(dict(
                    type='wifi_log_created', channel=channel, attempt=attempt, path=str(path))))
            message_queue = WifiResultLogQueue(output_queue, wifi_logs)
        logger = _ForwardingLegacyLogger(message_queue, secrets)
        message_queue.put(
            {
                "type": "stage",
                "message": (
                    (f"程控电源映射 {', '.join(f'CH{b.project_channel:02d}→{b.port}/CH{b.physical_channel}' for b in request.power_bindings)}；"
                     if request.power_bindings else f"程控电源串口 {request.serial_port}/{request.baud_rate}；")
                    + ("按指令打开、发送、关闭；" if request.shared_power else "打开串口；")
                    + ("初始化仅断电已勾选通道。"
                       if initialize_power else "单通道恢复：跳过初始化断电。")
                ),
            }
        )
        if request.shared_power:
            from src.core.power_supply import ProgrammablePowerSupply, PowerSupplyError, ProjectPowerRouter

            def forward_shared_power_output(message):
                if not message.startswith(('已打开程控电源串口：', '已关闭程控电源串口：')):
                    message_queue.put({'type': 'stage', 'message': message})

            class SharedPowerSerial:
                def __init__(self):
                    self.frames = {channel_power_frame(item.number, enabled)
                        for item in request.channels for enabled in (False, True)}
                    options = dict(baudrate=int(request.baud_rate), on_output=forward_shared_power_output,
                                   stopped=stop_event.is_set)
                    self.supply = (ProjectPowerRouter(request.power_bindings, **options) if request.power_bindings
                                   else ProgrammablePowerSupply(request.serial_port, **options))

                def write(self, payload):
                    frame = bytes(payload)
                    try:
                        if frame not in self.frames:
                            raise PowerSupplyError('拒绝未登记通道或全通道程控电源指令')
                        self.supply.write_channel(frame[4], frame[2] == 0xA0)
                    except Exception as exc:
                        target = _format_power_frame(request.serial_port, frame)
                        if request.power_bindings and frame in self.frames:
                            binding = self.supply.target(frame[4])
                            target = f'项目 CH{binding.project_channel:02d}：{binding.port}，CH{binding.physical_channel}，' + ('上电' if frame[2] == 0xA0 else '下电')
                        message_queue.put({
                            'type': 'log', 'level': 'error',
                            'message': f'程控电源操作异常：{target}，{exc}',
                        })
                        raise

                def serial_close(self):
                    if not request.power_bindings:
                        self.supply.close()

                close = serial_close

            serial_client = SharedPowerSerial()
        else:
            serial_client = Serial(request.serial_port, request.baud_rate, logger, timeout=5)
            serial_client.is_open()
            original_serial_write = serial_client.write

            def write_with_execution_log(payload):
                frame = bytes(payload)
                message_queue.put(
                    {
                        "type": "stage",
                        "message": "下发程控电源指令：" + _format_power_frame(request.serial_port, frame),
                    }
                )
                return original_serial_write(payload)

            serial_client.write = write_with_execution_log

        def evidence_event(message):
            try:
                message_queue.put(dict(message, observed_at=time.time()))
            except (OSError, ValueError, EOFError):
                pass  # A diagnostic observer cannot change the power-test result.

        send_frame = serial_client.write
        mapped_frames = {channel_power_frame(item.number, enabled): (item.number, enabled)
                         for item in request.channels for enabled in (False, True)}

        def write_observed_frame(payload):
            result = send_frame(payload)
            target = mapped_frames.get(bytes(payload))
            if target and result is not False:
                evidence_event(dict(type='power_dispatch', channel=target[0], enabled=target[1]))
            return result

        serial_client.write = write_observed_frame

        common_args = (
            serial_client,
            logger,
            request.startup_time,
            request.interval_time,
            request.wait_command_done,
            request.number_of_tests,
            request.profile_filename,
            request.emails,
        )
        if request.communication_method == "telnet":
            legacy_worker = WorkerClass(
                *common_args,
                int(request.telnet_enable),
                request.selected_profile,
                initialize_power=False,
            )
        else:
            legacy_worker = WorkerClass(
                *common_args,
                request.selected_profile,
                initialize_power=False,
            )
        def observe_ra0(channel, cycle, command, expected, check, matched, output):
            evidence_event(dict(type='ra0_check', channel=channel, cycle=cycle, command=command,
                expected=str(expected)[:2048], check=check, matched=matched,
                output=None if output is None else str(output)[:8192]))

        legacy_worker.ra0_observer = observe_ra0
        def observe_check(channel, cycle, command, expected, check, matched, output):
            evidence_event(dict(type='command_check', channel=channel, cycle=cycle,
                command=str(command)[:512], expected=str(expected)[:512], check=check, matched=matched,
                output=output[:2048] if isinstance(output, str) else None))
        legacy_worker.check_observer = observe_check
        if command_checks is not None:
            from src.services.command_check_service import ReplyInterrupted, run_command_checks, ssh_reply, telnet_reply

            def check_commands(client, output, channel, cycle, stopped, reconnect=None):
                telnet = request.communication_method == 'telnet'
                receive = telnet_reply if telnet else ssh_reply
                connection_lost = False

                def read(command, sent, stop):
                    nonlocal connection_lost
                    if connection_lost and reconnect is not None:
                        client.logout_host()
                        if stop() or not reconnect():
                            raise ReplyInterrupted('重新登录 Telnet 失败')
                    try:
                        reply = receive(client, command, sent, stop)
                    except (ReplyInterrupted, EOFError, OSError):
                        connection_lost = True
                        raise
                    connection_lost = False
                    return reply

                def observe(command, expected, attempt, matched, reply):
                    observer = observe_ra0 if command.split() == ['ifconfig', 'ra0'] else observe_check
                    observer(channel, cycle, logger.redact(command), logger.redact(expected), attempt,
                             matched, logger.redact(reply) if reply is not None else None)

                def first_mismatch(command):
                    legacy_worker.dingtalk.webhook_send_message(legacy_worker.device_type,
                        f'通道 {channel} 执行指令：{command} ，在第一次时出现错误')

                def on_failed(item, position, total, causes):
                    try:
                        fields = checked_command_notice(item, position, total, causes)
                    except Exception:
                        evidence_event(dict(type='log', source='logger', level='warning',
                            message=f'[飞书通知] 通道{channel}第{cycle}轮指令异常摘要生成失败，请查看本地命令日志'))
                        return
                    evidence_event(dict(type='command_notice_failure', channel=channel, cycle=cycle,
                        command=logger.redact(item['command']), fields=fields))

                return run_command_checks(command_checks, read, output, logger,
                    channel=channel, cycle=cycle, interval=request.property_retry_interval_seconds,
                    stopped=lambda: stop_event.is_set() or stopped(),
                    prompt=client.login_success_flag if telnet else '', redact=logger.redact, observed=observe,
                    first_mismatch=first_mismatch if telnet else None, dut_channels=command_dut_channels,
                    total_attempts=request.command_total_attempts, on_failed=on_failed)

            legacy_worker.check_commands = check_commands
        legacy_worker.dingtalk.log = logger.info
        legacy_worker.dingtalk = TestNotificationProxy(legacy_worker.dingtalk, message_queue.put,
                                                      suppressed=request.suppress_legacy_push)
        if request.communication_method == "telnet":
            from src.models.wifi_test_models import WifiTestOptions
            legacy_worker.wifi_scheduler = PowerTestWifiScheduler(
                options=WifiTestOptions(request.wifi_connection_test_mode, request.wifi_security_source,
                                        request.wireless_ping_enable, request.wireless_ping_target),
                test_2g=request.wifi_test_2g_enable, test_5g=request.wifi_test_5g_enable)
        _connect_legacy_log_signals(legacy_worker, message_queue)
        restore_result_log_open = _install_legacy_result_log_forwarder(
            message_queue, record_paths=True, timestamp_lines=True
        )

        if request.property_source is not None:
            from src.services.property_consistency_run import PropertyRun
            property_run = PropertyRun.open(request.property_source, tool_root / 'config', stop_event,
                lambda message: message_queue.put({'type': 'property_log', 'message': message}),
                notify=message_queue.put)
            if property_run is None:
                message_queue.put({
                    'type': 'log', 'level': 'error',
                    'message': '属性一致性配置或基准不可用，已在启动设备前拦截本次挂测',
                })
                message_queue.put({
                    'type': 'result', 'ok': False, 'detail': '属性一致性配置或基准不可用',
                })
                return
            message_queue.put({'type': 'property_lifecycle', 'active': True})
            legacy_worker.property_check = lambda channel, cycle, result_file: property_run.check_cycle(
                channel, cycle, retry_times=property_run.settings['retry_count'],
                retry_interval=request.property_retry_interval_seconds,
                write_detail=lambda line: result_file.write((line + '\n').encode('utf-8', errors='backslashreplace')),
            )

        if initialize_power:
            selected_channels = tuple(dict.fromkeys(channel.number for channel in request.channels))
            message_queue.put({
                "type": "stage",
                "message": f"初始化仅断电已勾选通道：{list(selected_channels)}。",
            })
            for channel_number in selected_channels:
                if stop_event.is_set():
                    break
                try:
                    # 初始软件状态不能代表真实电源状态，直接下发关闭帧。
                    serial_client.write(channel_power_frame(channel_number, False))
                except Exception as exc:
                    raise RuntimeError(f"初始化通道 {channel_number} 断电指令下发失败：{exc}") from exc
                message_queue.put({
                    "type": "stage",
                    "message": f"初始化通道 {channel_number} 断电指令已下发（未回读电源状态）。",
                })
                if stop_event.wait(0.5):
                    break
            if stop_event.is_set():
                message_queue.put({
                    "type": "stage", "message": "初始化断电已停止；未启动开关机测试。",
                })
                message_queue.put({
                    "type": "result", "ok": False, "detail": "用户已停止初始化断电，未启动开关机测试",
                })
                return
            message_queue.put({
                "type": "stage", "message": "已勾选通道初始化断电指令全部下发完成。",
            })

        selected = {item.number for item in request.channels}
        for channel_number in range(1, 17):
            setattr(
                legacy_worker,
                f"channel_{channel_number}_flag",
                1 if channel_number in selected else 0,
            )
        legacy_worker.power_control.stopthreadevent = 0
        legacy_worker.power_control.stop_event = stop_event
        power_consumer = threading.Thread(
            target=legacy_worker.power_control.consumer,
            name="legacy-power-command-consumer",
            daemon=True,
        )
        power_consumer.start()

        channel_results: dict[int, bool] = {}
        cancelled_channels = set()
        channel_threads: dict[int, threading.Thread] = {}
        reported_ready = set()

        def run_channel(channel: LegacyPowerChannel, completed=0, attempt=0) -> None:
            legacy_worker.dingtalk.set_channel(channel.number)
            if control_queue is not None:
                message_queue.local.channel = channel.number
                message_queue.local.attempt = attempt
            kwargs = {}
            if attempt or completed:
                kwargs = dict(start_cycle=completed + 1, result_suffix=f"{run_id}_{attempt}")
            if wifi_logs is not None:
                wifi_logs.start_channel(channel.number, attempt)
            try:
                if request.communication_method == "telnet":
                    result = legacy_worker.run_case(
                        channel.network_card_ip,
                        channel.number,
                        stop_event,
                        **kwargs,
                    )
                else:
                    result = legacy_worker.run_case(
                        channel.network_card_ip,
                        channel.number,
                        1,
                        **kwargs,
                    )
                channel_results[channel.number] = bool(result)
                cancelled = result is None
                if cancelled:
                    cancelled_channels.add(channel.number)
                message_queue.put(
                    {"type": "channel_result", "channel": channel.number, "ok": bool(result),
                     "cancelled": cancelled}
                )
            except Exception as exc:  # noqa: BLE001 - 子进程必须回传旧业务异常
                channel_results[channel.number] = False
                message_queue.put(
                    {
                        "type": "log",
                        "level": "error",
                        "message": f"通道 {channel.number} 无GUI执行异常：{exc}",
                    }
                )
                message_queue.put(
                    {"type": "channel_result", "channel": channel.number, "ok": False}
                )
            finally:
                if wifi_logs is not None:
                    wifi_logs.finish_channel()

        message_queue.put(
            {
                "type": "stage",
                "message": f"开始启动已勾选通道：{sorted(selected)}",
            }
        )
        for channel in request.channels:
            if stop_event.is_set():
                break
            if control_queue is not None and attempts.get(channel.number, 0):
                message_queue.put(dict(type='channel_started', channel=channel.number,
                                       attempt=attempts[channel.number],
                                       completed=initial_completed.get(channel.number, 0)))
            thread = threading.Thread(
                target=run_channel,
                args=(channel, initial_completed.get(channel.number, 0), attempts.get(channel.number, 0)),
                name=f"legacy-channel-{channel.number}",
            )
            thread.start()
            channel_threads[channel.number] = thread
            if stop_event.wait(1.0):
                break

        stop_forwarded = False
        while True:
            # Readiness is only published AFTER the thread has actually exited.
            for number, thread in list(channel_threads.items()):
                if not thread.is_alive() and number not in reported_ready:
                    reported_ready.add(number)
                    message_queue.put(dict(type='channel_ready', channel=number,
                                           attempt=attempts.get(number, 0),
                                           ok=channel_results.get(number, False),
                                           cancelled=number in cancelled_channels))
            if control_queue is not None:
                while True:
                    try:
                        command = control_queue.get_nowait()
                    except queue.Empty:
                        break
                    number = command.get('channel')
                    if (stop_event.is_set() or command.get('run_id') != run_id
                            or number not in reported_ready
                            or channel_results.get(number, True)
                            or command.get('attempt', 0) <= attempts.get(number, 0)):
                        continue
                    completed = command['completed']
                    if not 0 <= completed < request.number_of_tests:
                        continue
                    attempts[number] = command['attempt']
                    reported_ready.discard(number)
                    channel_results.pop(number, None)
                    cancelled_channels.discard(number)
                    channel = next(c for c in request.channels if c.number == number)
                    thread = threading.Thread(target=run_channel,
                                              args=(channel, completed, attempts[number]),
                                              name=f'legacy-resume-{number}')
                    message_queue.put(dict(type='channel_started', channel=number,
                                           attempt=attempts[number], completed=completed))
                    channel_threads[number] = thread
                    thread.start()
            if stop_event.is_set() and not stop_forwarded:
                stop_forwarded = True
                request_stop = getattr(legacy_worker, "request_stop", None)
                if callable(request_stop):
                    request_stop()
                for channel_number in range(1, 17):
                    setattr(legacy_worker, f"channel_{channel_number}_flag", 0)
            if all(number in reported_ready for number in channel_threads):
                break
            for thread in list(channel_threads.values()):
                thread.join(timeout=0.05)

        if stop_event.is_set():
            message_queue.put(
                {"type": "result", "ok": False, "detail": "用户已停止执行开关机测试"}
            )
            return
        failed = sorted(
            channel.number
            for channel in request.channels
            if not channel_results.get(channel.number, False)
        )
        if failed:
            message_queue.put(
                {
                    "type": "result",
                    "ok": False,
                    "detail": f"失败通道：{failed}",
                }
            )
        else:
            message_queue.put(
                {
                    "type": "result",
                    "ok": True,
                    "detail": f"{len(request.channels)} 个通道全部完成",
                }
            )
    except Exception as exc:  # noqa: BLE001 - 保证初始化错误可见
        message_queue.put(
            {"type": "log", "level": "error", "message": f"旧 Start All 初始化失败：{exc}"}
        )
        message_queue.put({"type": "result", "ok": False, "detail": str(exc)})
    finally:
        if property_run is not None:
            property_run.cancel()
        if restore_result_log_open is not None:
            restore_result_log_open()
        if legacy_worker is not None:
            try:
                legacy_worker.power_control.stopthreadevent = 1
            except Exception:
                pass
        if power_consumer is not None and power_consumer.ident is not None:
            power_consumer.join()
        if serial_client is not None:
            try:
                serial_client.serial_close()
            except Exception:
                pass
        if property_run is not None:
            property_run.close()
            message_queue.put({'type': 'property_lifecycle', 'active': False})


__all__ = [
    "LegacyPowerChannel",
    "LegacyPowerTestRequest",
    "LegacyPowerTestResult",
    "prepare_legacy_power_test_request",
    "run_legacy_power_test",
]
