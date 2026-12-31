"""Load and execute the business checks frozen in a project configuration."""
import json
import re
from threading import Event, Thread
import time

from src.models.command_checks import (
    FILE_NAME, checks_for_channel, defaults, describe, is_prompt, matches, output_value, validate,
)
from src.services.project_profile_store import read_project_profile


NO_COMMAND_CHECKS = '本次跳过命令检测：没有启用的命令检测项'
NO_APPLICABLE_CHECKS = '本次跳过命令检测：当前选择没有适用的命令检测项'
REPLY_TIMEOUT = 10
WIRELESS_QUERY_INTERFACES = ('wl0', 'wl1', 'wl2', 'ra0')
_WIRELESS_QUERY = re.compile(r'ifconfig[ \t]+([a-z0-9]+)')


def wireless_query_interface(command):
    match = _WIRELESS_QUERY.fullmatch(command)
    return match[1] if match and match[1] in WIRELESS_QUERY_INTERFACES else ''


def command_failure_cause(command, reply, reason=''):
    interface = wireless_query_interface(command)
    if interface and isinstance(reply, str):
        missing = f'ifconfig: {interface}: error fetching interface information: Device not found'
        if any(line.strip() == missing for line in reply.splitlines()):
            return 'interface_missing'
    if reason == '等待回显超时':
        return 'reply_timeout'
    if reason == '等待 SSH 下发确认超时':
        return 'dispatch_timeout'
    if reason in ('设备连接中断', 'SSH 指令通道异常', '重新登录 Telnet 失败') or reason.startswith('连接异常（'):
        return 'connection'
    if reason.startswith('SSH 指令退出状态 '):
        return 'command_error'
    if reason == '回显为空' or (not reason and not output_value(reply or '', command)):
        return 'no_reply'
    if reason in ('', '判断条件未全部满足'):
        return 'mismatch'
    return ''


def load_command_checks(directory):
    try:
        with (directory / FILE_NAME).open(encoding='utf-8') as source:
            return validate(json.load(source))
    except FileNotFoundError:
        return defaults()


def enabled_checks(directory):
    return tuple(row for row in load_command_checks(directory)['items'] if row['enabled'])


def resolve_command_dut_channels(directory, items):
    if not any(item.get('dut_ids') for item in items):
        return {}
    profile = read_project_profile(directory)
    duts = profile['duts'] if profile else []
    by_id = {row['dut_id']: row for row in duts}
    channel_numbers = [row['channel'] for row in duts]
    mapped = {}
    for item in items:
        for key in item.get('dut_ids', ()):
            target = by_id.get(key)
            if not target or target['channel'] is None or channel_numbers.count(target['channel']) != 1:
                label = f"（{target['label']}）" if target else ''
                raise ValueError(f"命令检测「{item['name']}」的适用 DUT{label}缺少唯一的已保存通道映射，请核对适用 DUT 和环境配置")
            mapped[key] = target['channel']
    return mapped


def command_scope_summary(items, channels, dut_channels):
    if not items:
        return NO_COMMAND_CHECKS
    if not dut_channels:
        return f'每轮执行 {len(items)} 项命令检测'
    counts = [len(checks_for_channel(items, channel, dut_channels)) for channel in channels]
    if not any(counts):
        return NO_APPLICABLE_CHECKS
    if min(counts) == max(counts):
        return f'按适用 DUT 每轮执行命令检测（每台 {max(counts)} 项）'
    return f'按适用 DUT 每轮执行命令检测（每台 {min(counts)}～{max(counts)} 项）'


class ReplyInterrupted(Exception):
    def __init__(self, reason, output=b''):
        super().__init__(reason)
        self.output = output if isinstance(output, str) else output.decode('utf-8', errors='replace')


def _receive(read, complete, stopped):
    deadline = time.monotonic() + REPLY_TIMEOUT
    output = bytearray()
    while True:
        if stopped():
            raise ReplyInterrupted('已停止等待回显', output)
        if time.monotonic() >= deadline:
            raise ReplyInterrupted('等待回显超时', output)
        try:
            output.extend(read())
            if complete(output):
                return output.decode('utf-8', errors='replace')
        except (EOFError, OSError) as error:
            raise ReplyInterrupted('设备连接中断', output) from error
        time.sleep(0.05)


def telnet_reply(client, command, sent, stopped):
    connection = client.tn
    connection.read_very_eager()
    if stopped():
        raise ReplyInterrupted('下发前已停止')
    connection.write(command.encode('utf-8') + b'\n')
    sent()

    def completed(output):
        lines = output.decode('utf-8', errors='replace').splitlines()
        return bool(lines and is_prompt(lines[-1], client.login_success_flag))

    return _receive(connection.read_very_eager, completed, stopped)


def ssh_reply(client, command, sent, stopped):
    from paramiko import SSHException
    transport = client.ssh_client.get_transport()
    if not transport or not transport.is_active():
        raise ReplyInterrupted('设备连接中断')
    try:
        with transport.open_session(timeout=REPLY_TIMEOUT) as channel:
            channel.settimeout(REPLY_TIMEOUT)
            channel.set_combine_stderr(True)
            if stopped():
                raise ReplyInterrupted('下发前已停止')
            dispatched = Event()
            interrupted = []

            def watch_dispatch():
                deadline = time.monotonic() + REPLY_TIMEOUT
                while not dispatched.wait(0.05):
                    if stopped() or time.monotonic() >= deadline:
                        interrupted.append('等待 SSH 下发确认已停止' if stopped() else '等待 SSH 下发确认超时')
                        channel.close()
                        break

            watcher = Thread(target=watch_dispatch, name='ssh-check-dispatch', daemon=True)
            watcher.start()
            try:
                channel.exec_command(command)
            except SSHException:
                if interrupted:
                    raise ReplyInterrupted(interrupted[0]) from None
                raise
            finally:
                dispatched.set()
                watcher.join()
            sent()
            reply = _receive(lambda: channel.recv(32768) if channel.recv_ready() else b'',
                             lambda _: channel.exit_status_ready() and not channel.recv_ready(), stopped)
            status = channel.recv_exit_status()
            if status != 0:
                raise ReplyInterrupted(f'SSH 指令退出状态 {status}', reply)
            return reply
    except SSHException as error:
        raise ReplyInterrupted('SSH 指令通道异常') from error


def run_command_checks(items, read, log_file, logger, *, channel, cycle, interval, stopped,
                       prompt='', redact=lambda value: value, observed=None, first_mismatch=None, dut_channels=None,
                       total_attempts=None, on_failed=None):
    """Return the failed item, an empty dict on completion, or None on stop."""
    def record(line, *, warning=False):
        line = redact(line)
        log_file.write((line + '\n').encode('utf-8', errors='replace'))
        (logger.warning if warning else logger.info)(line)

    scope = f'通道{channel} 第{cycle}轮'
    if stopped():
        record(f'{scope} 停止：剩余指令未下发')
        return None
    if not items:
        record(f'{scope} {NO_COMMAND_CHECKS}')
    applicable = checks_for_channel(items, channel, dut_channels or {})
    if items and not applicable:
        record(f'{scope} {NO_APPLICABLE_CHECKS}')
    elif len(applicable) < len(items):
        record(f'{scope} 按适用 DUT 跳过 {len(items) - len(applicable)} 项命令检测')
    for position, item in enumerate(applicable, 1):
        command, expected = item['command'], describe(item)
        total = item['attempts'] if total_attempts is None else total_attempts
        failure_causes = []
        record(f'指令: {command} 的执行 timeout: {REPLY_TIMEOUT},execute_times: {total}')
        record(f'开始执行指令： {command}')
        for attempt in range(1, total + 1):
            if stopped():
                record(f'{scope} 停止：剩余指令未下发')
                return None
            timestamp = time.strftime('%Y-%m-%d-%H:%M:%S')
            record(f'{timestamp} ：第{attempt}次执行 {command} 指令 ===============================》')
            record(f'{scope} 判断规则：{expected}')
            reply = ''
            try:
                reply = read(command, lambda: record(f'{scope} 下发指令：{command}'), stopped)
                verdict = matches(reply, item, prompt)
                reason = '匹配成功' if verdict else '回显为空' if verdict is None else '判断条件未全部满足'
            except ReplyInterrupted as error:
                reply, verdict, reason = error.output, False, str(error)
            except (EOFError, OSError) as error:
                verdict, reason = False, '连接异常（' + type(error).__name__ + '）'
            record(f'{command}在通道{channel}:执行结果：{reply}\n长度：{len(reply)}')
            if stopped():
                record(f'{scope} 停止：{reason}，结果未校验')
                return None
            matched = bool(verdict)
            record(f'{scope} 尝试 {attempt}/{total}：{reason}')
            if observed is not None:
                observed(command, expected, attempt, matched, reply or None)
            if matched:
                if attempt > 1:
                    record(f'指令 {command} 重试了 {attempt - 1}次之后，执行成功')
                    logger.warning(redact(f'通道 {channel} 发送指令 {command} 重试了 {attempt - 1}次之后，执行成功'))
                break
            if on_failed is not None:
                failure_causes.append(command_failure_cause(command, reply, reason))
            if attempt < total:
                record(f'通道 {channel} 执行指令：{command}，在第{attempt}次时出现错误；'
                       f'准备第{attempt + 1}/{total}次验证', warning=True)
                record(f'{scope} 等待 {interval} 秒后重试')
            if attempt == 1 and reason == '判断条件未全部满足' and first_mismatch is not None:
                first_mismatch(redact(command))
            if attempt < total:
                deadline = time.monotonic() + interval
                while not stopped() and time.monotonic() < deadline:
                    time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        record('*' * 50)
        if not matched:
            if on_failed is not None:
                on_failed(item, position, total, tuple(failure_causes))
            return dict(item, command=redact(command), attempts=total)
    return {}
