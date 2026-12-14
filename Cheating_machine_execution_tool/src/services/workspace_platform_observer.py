"""Machine-only direct robot replies on the existing shared SDK transport."""
import queue
import threading
import time

from src.models.remote_gateway import RemotePrincipal
from src.services.remote_endpoint_grants import external_serial_text, permits_endpoint
from src.services.remote_reply_output import EMPTY_REPLY, sanitize_reply


class WorkspacePlatformObserver:
    def __init__(self, pool, config, current, emit):
        self.pool, self.config, self.current, self.emit = pool, dict(config), current, emit
        self.stop_event = threading.Event()
        self.last_status = ''
        self.outbox = queue.Queue(64)
        self.worker = threading.Thread(target=self._run, name=pool.kind + '-workspace-replies', daemon=True)
        if pool.kind == 'feishu':
            from src.core.feishu_client import FeishuApi
            self.api = FeishuApi(config['app_id'], config['app_secret'])
            self.transport = pool.factory(None)(config['app_id'], config['app_secret'], self.receive, self.status, api=self.api)
        else:
            self.transport = pool.factory(None)(config['client_id'], config['client_secret'], self.receive, self.status)

    def start(self):
        self.transport.start()
        self.worker.start()

    def receive(self, *args):
        # The pool parses the SDK event once and dispatches machine and project requests.
        return self.pool.receive(*args)

    def status(self, text):
        if self.last_status != text and any(word in str(text) for word in ('失败', '断开', '超时', '异常')):
            self.emit('[电脑接入] ' + self.pool.kind + ' ' + str(text))
        self.last_status = text

    def _allowed(self, message):
        current = self.current()
        if self.stop_event.is_set() or current != self.config or not current.get('enabled'):
            return False
        principal = RemotePrincipal.from_message(self.pool.kind, message)
        if not self.pool.device_keys(principal):
            return False
        if principal.corp != current.get('corp') or not principal.corp:
            return False
        if self.pool.kind == 'dingtalk':
            return principal.robot == current.get('robot_code') and principal.chat == current.get('group')
        return principal.robot == current.get('app_id') and (
            principal.chat_type == 'p2p' and current.get('p2p_enabled') is True or
            principal.chat_type == 'group' and current.get('group_enabled') is True and principal.chat == current.get('group'))

    def authorized_reply(self, message):
        principal = RemotePrincipal.from_message(self.pool.kind, message)
        return self._allowed(message) and (not message.required_endpoint or
            permits_endpoint(self.pool.device_keys(principal), message.required_endpoint))

    def reply(self, message, text):
        try:
            self.outbox.put_nowait((message, text))
        except queue.Full:
            self.emit('[电脑接入] 回复队列已满，请查询原设备状态')
            return False
        return True

    def _run(self):
        while not self.stop_event.is_set():
            try:
                message, text = self.outbox.get(timeout=.2)
            except queue.Empty:
                continue
            try:
                if self.authorized_reply(message):
                    self._send(message, text)
            except Exception:
                self.emit('[电脑接入] 平台未确认收到本次回复，请核对原请求')
            finally:
                self.outbox.task_done()

    def _send(self, message, text):
        secrets = (self.config.get(key) for key in ('app_secret', 'client_secret', 'secret', 'webhook'))
        text = sanitize_reply(external_serial_text(text), secrets=secrets) or EMPTY_REPLY
        if self.pool.kind == 'feishu':
            from src.services.feishu_output import reply_posts
            for post in reply_posts(message.group, 'DUTPilot · ' + self.pool.computer, text):
                if self.authorized_reply(message):
                    self.api.send_post(message.group, post)
        else:
            from src.core.dingtalk_robot import send_text
            from src.core.dingtalk_stream import send_session_text
            from src.services.dingtalk_remote_service import split_text
            for part in split_text(text):
                if not self.authorized_reply(message):
                    return
                if message.webhook and message.expires > int(time.time() * 1000) + 10000:
                    send_session_text(message.webhook, part)
                else:
                    send_text(self.config['webhook'], self.config.get('secret', ''), part, at_all=False)

    def close(self):
        self.stop_event.set()
        self.transport.begin_close()
        return not self.worker.is_alive()
