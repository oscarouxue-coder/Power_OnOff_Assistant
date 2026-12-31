"""测试通知代理与独立飞书发送队列；不改变旧钉钉返回值和业务判据。"""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import queue
import re
import threading
import time
import uuid

from src.models.ai_session_scope import dut_label
from src.core.feishu_client import FeishuApi, NotificationError, send_notification
from src.models.capabilities import fingerprint
from src.services.command_check_service import (
    WIRELESS_QUERY_INTERFACES, command_failure_cause, wireless_query_interface,
)
from src.services.feishu_output import sanitize
from src.services.message_push_config_service import load_push_project_name


_FAILURE_TEXT = {
    'ping': '有线 Ping 检测未通过',
    'telnet_enable': '通过网页开启 Telnet 失败',
    'telnet_login': 'Telnet 登录失败',
    'command': '指令验证未通过',
    'runtime': '挂测程序运行异常，请查看本地主执行日志',
    'wifi_info': '获取 WiFi 信息失败，未执行连接测试',
    'wifi_test': 'WiFi 测试失败',
    'wifi_connect': 'WiFi 连接失败',
    'wifi_environment': 'WiFi 测试环境异常',
    'wifi_scan': 'WiFi 扫描失败',
    'wifi_target': 'WiFi 扫描未发现目标网络或频段不符',
    'wifi_timeout': 'WiFi 连接或稳定性核验超时',
    'wifi_security': 'WiFi 目标网络、网卡与认证配置不兼容',
    'wifi_ping': '无线 Ping 未收到有效回复',
    'wifi_ping_check': '无线 Ping 期间连接核验失败',
    'wifi_cleanup': 'WiFi 临时连接清理失败',
}
_WIFI_BANDS = ('2.4G', '5G', '合一网络')
_COMMAND_CAUSES = {
    'interface_missing': '返回 Device not found（找不到 {interface} 接口）',
    'no_reply': '未取得有效回显',
    'reply_timeout': '等待回显超时',
    'dispatch_timeout': '等待 SSH 下发确认超时',
    'connection': '设备连接异常',
    'command_error': '设备命令返回错误状态',
    'mismatch': '回显未满足判断条件',
}
_COMMAND_RULES = {
    'link_up': '回显包含 UP BROADCAST',
    'nonzero_mac': '回显不含全零 MAC',
    'link_up_nonzero_mac': '回显包含 UP BROADCAST，且不含全零 MAC',
}
_LEGACY_WIRELESS_RULES = {
    'UP BROADCAST': 'link_up',
    '!00:00:00:00:00:00': 'nonzero_mac',
    '!00:00:00:00:00:00&&UP BROADCAST': 'link_up_nonzero_mac',
    'UP BROADCAST&&!00:00:00:00:00:00': 'link_up_nonzero_mac',
}
_MODERN_WIRELESS_RULES = {
    frozenset({('contains', 'UP BROADCAST')}): 'link_up',
    frozenset({('not_contains', '00:00:00:00:00:00')}): 'nonzero_mac',
    frozenset({('contains', 'UP BROADCAST'), ('not_contains', '00:00:00:00:00:00')}): 'link_up_nonzero_mac',
}


def checked_command_notice(item, position, total, causes):
    """只将服务生成的枚举和序号交给飞书通知。"""
    interface = wireless_query_interface(item['command'])
    rule = ''
    if interface:
        conditions = frozenset((row['rule'], row['expected']) for row in item['conditions'])
        rule = _MODERN_WIRELESS_RULES.get(conditions, '')
    last_cause = causes[-1] if causes else ''
    return dict(command_interface=interface, command_position=position, verification_count=total,
                command_rule=rule, command_cause=last_cause,
                command_cause_uniform=len(causes) == total and all(cause == last_cause for cause in causes))


@dataclass(frozen=True)
class _LegacyCommandAttempt:
    number: int
    cause: str
    rule: str
    uniform: bool


class LegacyCommandNoticeEvidence:
    """记录每通道当前轮各失败指令的验证结果，容许失败后调用 ps。"""
    def __init__(self):
        self.channels = {}

    def reset(self, channel):
        self.channels.pop(channel, None)

    def observe(self, event):
        command, attempt = event.get('command'), event.get('check')
        if (not isinstance(command, str) or not 0 < len(command) < 512
                or type(attempt) is not int or not 1 <= attempt <= 9999
                or type(event.get('matched')) is not bool):
            return
        channel, cycle = event['channel'], event['cycle']
        stored_cycle, commands = self.channels.get(channel, (cycle, {}))
        if stored_cycle != cycle:
            commands = {}
        self.channels[channel] = (cycle, commands)
        if event['matched']:
            commands.pop(command, None)
            return
        cause = command_failure_cause(command, event.get('output'))
        rule = _LEGACY_WIRELESS_RULES.get(event['expected'], '') if (
            wireless_query_interface(command) and isinstance(event.get('expected'), str)) else ''
        previous = commands.get(command)
        uniform = attempt == 1 or (
            previous is not None and previous.uniform and previous.number + 1 == attempt
            and previous.cause == cause and previous.rule == rule
        )
        commands[command] = _LegacyCommandAttempt(attempt, cause, rule, uniform)

    def take(self, channel, cycle, command, total):
        stored_cycle, commands = self.channels.pop(channel, (None, {}))
        interface = wireless_query_interface(command)
        fields = dict(command_interface=interface, verification_count=total)
        attempt = commands.get(command) if stored_cycle == cycle else None
        if attempt is not None and attempt.number == total:
            fields.update(command_cause=attempt.cause, command_rule=attempt.rule,
                          command_cause_uniform=attempt.uniform)
        return fields


def _failure_fields(channel, message):
    """只从本通道的已知通知模板提取枚举和轮次，不转发旧正文或异常文本。"""
    if type(channel) is not int or not 1 <= channel <= 16 or not isinstance(message, str):
        return {}
    prefix = f'通道 {channel} '
    if message.startswith(prefix):
        body = message[len(prefix):]
        if body == '发送 ping error 信号':
            return dict(reason='ping')
        if body == 'Open_telnet_Enable 失败':
            return dict(reason='telnet_enable')
        if body == 'telnet_login 失败':
            return dict(reason='telnet_login')
        if body.startswith('尝试执行指令：') and body.endswith(' 多次进行验证，验证失败'):
            return dict(reason='command')
        if body.startswith('程序运行异常：'):
            return dict(reason='runtime')
    if message == f'获取通道【{channel}】 的WiFi信息失败':
        return dict(reason='wifi_info')
    for legacy, band in (('2g', '2.4G'), ('5g', '5G')):
        if message.startswith(f'连接通道【{channel}】的{legacy} ssid 失败:('):
            return dict(reason='wifi_connect', band=band)

    match = re.match(rf'\[WiFi测试\] 通道{channel} 第([1-9][0-9]{{0,8}})轮 ', message)
    if not match:
        return {}
    cycle = int(match[1])
    body = message[match.end():]
    if body.startswith('获取WiFi信息失败'):
        return dict(cycle=cycle, reason='wifi_info')
    if body.startswith('无线测试') and body.endswith('失败'):
        reason = 'wifi_test'
        detail = body[len('无线测试'):-2]
    elif body.startswith('测试环境异常：'):
        reason = 'wifi_environment'
        detail = body[len('测试环境异常：'):]
    else:
        return {}
    band, _, cause = detail.partition('：')
    if cause.startswith('无线Ping全部无有效回复'):
        reason = 'wifi_ping'
    elif re.match(r'第[1-4]/4次扫描失败：', cause):
        reason = 'wifi_scan'
    elif cause == '目标网络、网卡能力与认证约束没有受支持的组合':
        reason = 'wifi_security'
    elif cause.startswith(('临时无线连接清理失败', '临时连接断开未确认')):
        reason = 'wifi_cleanup'
    return dict(cycle=cycle, reason=reason, band=band if band in _WIFI_BANDS else '')


def _failure_text(event):
    reason = event.get('reason')
    text = _FAILURE_TEXT.get(reason) if type(reason) is str else None
    if not text:
        return '未能识别失败项，请查看本地主执行日志'
    count = event.get('verification_count')
    if reason == 'command' and type(count) is int and 1 <= count <= 9999:
        return f'指令验证 {count} 次均未通过' if count > 1 else '指令验证 1 次未通过'
    band = event.get('band')
    if reason.startswith('wifi_') and band in _WIFI_BANDS:
        return f'{band} {text}'
    return text


def _command_failure_lines(event):
    interface = event.get('command_interface')
    public_query = type(interface) is str and interface in WIRELESS_QUERY_INTERFACES
    position = event.get('command_position')
    cause = event.get('command_cause')
    rule = event.get('command_rule')
    count = event.get('verification_count')
    lines = []
    if public_query:
        lines.append(f'失败项：ifconfig {interface}（查询无线接口）')
    elif type(position) is int and 1 <= position <= 100:
        lines.append(f'失败项：本轮第 {position} 项命令检测')
    if type(cause) is str and cause in _COMMAND_CAUSES and (
        cause != 'interface_missing' or public_query
    ):
        actual = _COMMAND_CAUSES[cause].format(interface=interface)
        if event.get('command_cause_uniform') is True and type(count) is int and 1 < count <= 9999:
            lines.append(f'实际结果：{count} 次均{actual}')
        elif type(count) is int and count == 1:
            lines.append(f'实际结果：{actual}')
        else:
            lines.append(f'末次结果：{actual}')
    else:
        lines.append('详情：请按 DUT、轮次和发生时间查看本地命令日志')
    if public_query and type(rule) is str and rule in _COMMAND_RULES:
        lines.append('通过条件：' + _COMMAND_RULES[rule])
    return lines


class TestNotificationProxy:
    def __init__(self, original, emit, *, suppressed=False):
        self.original, self.emit = original, emit
        self.suppressed = suppressed
        self.local = threading.local()

    def set_channel(self, channel):
        self.local.channel = channel

    def __getattr__(self, name):
        return getattr(self.original, name)

    def webhook_send_message(self, device_type, message, normal_flag=0):
        if self.suppressed:
            return True
        try:
            # 先交付旁路事件；原钉钉网络失败/阻塞不影响飞书分发。
            channel = getattr(self.local, 'channel', None)
            fields = {} if normal_flag else _failure_fields(channel, message)
            self.emit(dict(type="test_notification", id=uuid.uuid4().hex, normal=bool(normal_flag),
                           channel=channel, **fields))
        except Exception:
            self.original.log("[飞书通知] 测试结果事件交付失败，原测试及钉钉流程继续")
        return self.original.webhook_send_message(device_type, message, normal_flag)


RETRY_LIMIT = 55 * 60
RETRY_DELAYS = (5, 15, 30, 60)


def destination(config):
    # Same identity as the batch confirmation, independent of the network exit.
    return fingerprint([config[key] for key in ('push_revision', 'app_id', 'group', 'corp')])


def _binding(config):
    return fingerprint([destination(config), config['app_secret']])


@dataclass
class _Notice:
    identifier: str
    binding: str
    label: str
    body: str
    test: bool
    sequence: tuple
    due: float
    expires: float
    retries: int = 0


def _content(event, test, project_path, secret, occurred):
    channel = event.get('channel')
    dut = dut_label(channel) if type(channel) is int and 1 <= channel <= 16 else ''
    header = (' | ' + dut) if dut else ''
    normal = bool(event.get('normal'))
    kind = event.get('kind')
    if test:
        title, text = '手动试发', 'DUTPilot 飞书测试消息。'
    elif kind == 'property':
        title = '属性一致性检测已确认恢复' if normal else '属性一致性检测出现异常'
        text = title + ('。' if normal else '，请查看本地检测记录。')
    elif kind in ('retry', 'failure'):
        title = '开关机重试' if kind == 'retry' else '开关机最终失败'
        if type(event.get('cycle')) is int:
            title += f" · 第 {event['cycle']} 轮"
        text = title + '\n请在本机任务历史查看原回执。'
    elif normal:
        title = '挂测开关机完成'
        text = title + '。'
    else:
        title = '挂测开关机异常'
        cycle = event.get('cycle')
        if type(cycle) is int and 1 <= cycle <= 999999999:
            title += f' · 第 {cycle} 轮'
        text = title + '\n异常原因：' + _failure_text(event)
        if event.get('reason') == 'command':
            text += '\n' + '\n'.join(_command_failure_lines(event))
    # Freeze the saved name and sanitised text before handing off to the background worker.
    label = (dut + ' ' + title).strip()
    try:
        name = load_push_project_name(project_path)
    except ValueError:
        return label, ''
    body = '项目：' + name + header + '\n' + text
    if not test:
        body += '\n发生时间：' + occurred
    return label, sanitize(body, project_path, (secret,))


class FeishuNotificationService:
    """One project, one worker. Delayed retries never sleep ahead of another channel."""
    def __init__(self, config_store, project_path, emit, *, api_factory=FeishuApi,
                 autostart=True, clock=time.monotonic):
        self.config_store, self.project_path, self.emit = config_store, Path(project_path), emit
        self.api_factory, self.clock = api_factory, clock
        self.network = None
        self.queue = queue.Queue(maxsize=128)
        self.lock = threading.RLock()
        self.seen, self.order = set(), deque()
        self.waiting = {}
        self.wake, self.stop, self.auto_blocked = threading.Event(), threading.Event(), threading.Event()
        self.active = None
        self.interrupt = threading.Event()
        self.last_result_state = 'idle'
        self.last_result = "尚未试发"
        self.thread = threading.Thread(target=self._loop, name="feishu-notification", daemon=True)
        if autostart:
            self.thread.start()

    def bind_workspace(self, workspace):
        self.network = workspace.feishu_notification_network
        self.network.register(self)

    @property
    def busy(self):
        return bool(self.queue.unfinished_tasks)

    @property
    def pending_retries(self):
        with self.lock:
            return sum(bool(row.retries) for row in self.waiting.values())

    def enqueue(self, event, *, test=False, project_path=None, target=None):
        if self.stop.is_set():
            return False
        now = self.clock()
        try:
            config = self.config_store.load()
            if not test and (self.auto_blocked.is_set() or not config["push_enabled"]):
                self.emit("[飞书通知] 自动推送关闭，跳过发送")
                return False
            if target is not None and target != destination(config):
                self.emit("[飞书通知] 批次已确认的通知目标已变化，取消发送")
                return False
            if not all(config[key] for key in ("app_id", "app_secret", "group", "corp")):
                raise ValueError("请先保存飞书凭据并绑定通知群")
            identifier = str(event.get("id") or uuid.uuid4().hex)
            sequence = ()
            if event.get('kind') == 'property':
                sequence = ('property', identifier.rpartition(':')[0], event.get('channel'))
            elif target is not None:
                sequence = ('batch', event.get('batch'), event.get('channel'))
            if len(identifier) > 50:
                identifier = fingerprint(identifier)[:32]
            label, body = _content(event, test, project_path or self.project_path, config['app_secret'],
                                   datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
            job = _Notice(identifier, _binding(config), label, body, test, sequence, now, now + RETRY_LIMIT)
            with self.lock:
                if (self.stop.is_set() or (not test and self.auto_blocked.is_set())
                        or identifier in self.seen or identifier in self.waiting):
                    return False
                if self.queue.unfinished_tasks >= self.queue.maxsize:
                    self.emit(f"[飞书通知] {label}，通知队列已满，未发送")
                    return False
                self.queue.put_nowait(job)
                self.seen.add(identifier)
                self.order.append(identifier)
                if len(self.order) > 4096:
                    self.seen.discard(self.order.popleft())
                if test:
                    self.last_result_state = 'sending'
                    self.last_result = "正在发送飞书测试消息…"
                self.emit(f"[飞书通知] {label}，已加入发送队列")
                self.wake.set()
            return True
        except Exception:
            self.last_result_state = 'failed'
            self.last_result = "通知未入队，请检查飞书配置、绑定群和队列状态"
            self.emit("[飞书通知] " + self.last_result)
            return False

    def _valid(self, job, config):
        return (not self.stop.is_set() and not self.interrupt.is_set() and self.clock() < job.expires
                and job.binding == _binding(config)
                and (job.test or (not self.auto_blocked.is_set() and config['push_enabled'])))

    def _send(self, job):
        config = self.config_store.load()

        def log(detail):
            self.emit(f'[飞书通知] {job.label} · {detail}')

        def guard():
            return self._valid(job, self.config_store.load())

        if not self._valid(job, config):
            reason = ('超过55分钟，取消补发' if self.clock() >= job.expires else '配置已变更或通知关闭，取消发送')
            log(reason)
            if job.test:
                self.last_result_state, self.last_result = 'cancelled', reason
            return
        if not job.body:
            raise ValueError('已保存项目名称无效')
        if job.retries:
            log(f'开始第{job.retries}次补发')
        requester = self.network.request(self.interrupt, log, guard=guard) if self.network else None
        try:
            send_notification(self.api_factory, config, job.body, job.identifier,
                              requester=requester, emit=log, guard=guard)
        finally:
            if self.network:
                self.network.record(requester)
        if job.test:
            self.last_result_state = 'accepted'
            self.last_result = "飞书已接受测试消息，请在绑定群核对收到"
        log(('补发成功' if job.retries else '发送成功') + '（飞书已接受），请在绑定群核对')

    def _attempt(self, job):
        try:
            self._send(job)
        except NotificationError as error:
            detail = str(error)
            if error.unknown:
                detail += '，投递结果待核实'
            if job.test:
                self.last_result_state = 'cancelled' if error.cancelled else 'unknown' if error.unknown else 'failed'
                self.last_result = detail
            elif error.retryable and not self.interrupt.is_set():
                delay = RETRY_DELAYS[min(job.retries, len(RETRY_DELAYS) - 1)]
                now = self.clock()
                if now < job.expires:
                    job.retries += 1
                    job.due = min(job.expires, now + delay)
                    if job.due < job.expires:
                        detail += f'，{delay}秒后第{job.retries}次补发'
                    else:
                        detail += '，即将达到55分钟补发期限'
                    self.emit(f'[飞书通知] {job.label} · {detail}')
                    return True
                detail += '，超过55分钟，取消补发'
            self.emit(f'[飞书通知] {job.label} · {detail}')
        except Exception:
            reason = '已保存项目名称无效' if not job.body else '请检查飞书凭据及通知网络设置'
            if job.test:
                self.last_result_state, self.last_result = 'failed', reason
            self.emit(f'[飞书通知] {job.label} · 无法发送，{reason}')
        return False

    def _collect(self):
        while True:
            try:
                job = self.queue.get_nowait()
            except queue.Empty:
                return
            self.waiting[job.identifier] = job

    def _next(self):
        # Order an incident's alert/recovery and a batch channel's retry/failure separately.
        self._collect()
        sequences = set()
        candidate = None
        for job in self.waiting.values():
            if job.sequence:
                if job.sequence in sequences:
                    continue
                sequences.add(job.sequence)
            if candidate is None or job.due < candidate.due:
                candidate = job
        return candidate

    def _loop(self):
        while not self.stop.is_set():
            with self.lock:
                self.wake.clear()
                if self.stop.is_set():
                    return
                job = self._next()
                delay = max(0, job.due - self.clock()) if job else None
                if job and not delay:
                    self.active = job
                    self.interrupt.clear()
            if not job or delay:
                self.wake.wait(delay)
                continue
            retry = False
            try:
                retry = self._attempt(job)
            finally:
                with self.lock:
                    self.active = None
                    if not retry or self.interrupt.is_set():
                        del self.waiting[job.identifier]
                        self.queue.task_done()
            self.stop.wait(.35)

    def _discard(self, include_tests):
        with self.lock:
            self._collect()
            if self.active and (include_tests or not self.active.test):
                self.interrupt.set()
            cancelled = [key for key, job in self.waiting.items()
                         if job is not self.active and (include_tests or not job.test)]
            for key in cancelled:
                del self.waiting[key]
                self.queue.task_done()
            self.wake.set()
            return len(cancelled)

    def set_auto_blocked(self, blocked):
        if blocked:
            self.auto_blocked.set()
            count = self._discard(False) if self.thread.ident is not None else 0
            if count:
                self.emit(f'[飞书通知] 自动通知已停用，取消{count}条待发通知')
        else:
            self.auto_blocked.clear()

    def begin_close(self):
        if self.stop.is_set():
            return
        self.stop.set()
        discarded = self._discard(True)
        self.emit(f"[飞书通知] 关闭时取消{discarded}条待发通知，等待在途请求收尾")

    @property
    def idle(self):
        return not self.thread.is_alive()
