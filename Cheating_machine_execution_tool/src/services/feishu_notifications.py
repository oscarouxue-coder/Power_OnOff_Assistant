"""测试通知代理与独立飞书发送队列；不改变旧钉钉返回值和业务判据。"""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import queue
import threading
import time
import uuid

from src.models.ai_session_scope import dut_label
from src.core.feishu_client import FeishuApi, NotificationError, send_notification
from src.models.capabilities import fingerprint
from src.services.feishu_output import sanitize
from src.services.message_push_config_service import load_push_project_name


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
            self.emit(dict(type="test_notification", id=uuid.uuid4().hex, normal=bool(normal_flag),
                           channel=getattr(self.local, "channel", None)))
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
    else:
        title = '挂测开关机完成' if normal else '挂测开关机出现异常'
        text = title + ('。' if normal else '，请查看本地主执行日志。')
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
