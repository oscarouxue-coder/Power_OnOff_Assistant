"""Batch-scoped delivery of retry and terminal failure events."""
from pathlib import Path
from queue import Queue
from threading import Thread

from src.models.capabilities import fingerprint
from src.models.ai_session_scope import dut_label
from src.services.message_push_config_service import MessagePushConfigService


def _destination(workspace, directory, policy):
    if policy['destination'] == 'feishu':
        config = workspace.platform_config('feishu').load()
        if not all(config.get(field) for field in ('push_enabled', 'app_id', 'app_secret', 'group', 'corp')):
            raise ValueError('飞书挂测通知未启用或未绑定群')
        from src.services.feishu_notifications import destination
        return ('飞书应用 · 已绑定群 ' + config['group'], destination(config), config)
    from src.core.webhook_target import detect_platform, PLATFORM_NAMES
    config = MessagePushConfigService(Path(directory) / 'config.ini').load()
    platform = detect_platform(config['webhook'])
    identity = fingerprint(config)
    return (PLATFORM_NAMES[platform] + ' Webhook ' + identity[:8] + ' · ' +
            ('@所有人' if config['at_all'] == '1' else '普通通知'), identity, config)


def destination_binding(workspace, directory, policy):
    if not (policy['retry'] or policy['failure']):
        return None
    label, digest, _ = _destination(workspace, directory, policy)
    return dict(label=label, digest=digest)


def send_event(workspace, directory, policy, title, event_id):
    if policy['destination'] == 'feishu':
        raise ValueError('飞书应用通知须由项目通知队列发送')
    from src.services.message_push_config_service import load_push_project_name
    project = load_push_project_name(Path(directory) / 'test_project_config.ini')
    _, current, config = _destination(workspace, directory, policy)
    if current != policy['target']:
        raise ValueError('通知目标或配置已变化')
    body = '项目 ' + project + '\n' + title + '\n请在本机任务历史查看原回执。'
    from src.core.webhook_target import detect_platform
    if detect_platform(config['webhook']) == 'feishu':
        from src.core.feishu_robot import send_text
    else:
        from src.core.dingtalk_robot import send_text
    send_text(config['webhook'], config['secret'], body, at_all=config['at_all'] == '1')


class BatchPowerNotifications:
    def __init__(self, workspace, directory, policy, job, emit, send=send_event, blocked=lambda: False,
                 feishu_notify=None):
        self.workspace, self.directory = workspace, directory
        self.policy, self.job, self.emit, self.send = policy, job, emit, send
        self.blocked = blocked
        self.feishu_notify = feishu_notify
        self.queue = Queue(maxsize=65)
        self._closing = False
        self.seen = set()
        self.failures = set()
        self.thread = Thread(target=self._worker, name='power-batch-notifications', daemon=True)
        self.thread.start()

    def observe(self, kind, channel=None, cycle=None, detail=''):
        if self._closing or not self.policy.get(kind):
            return
        key = (kind, channel, cycle, fingerprint(detail) if kind == 'retry' else '')
        if key in self.seen or (kind == 'failure' and channel is None and self.failures):
            return
        self.seen.add(key)
        if kind == 'failure':
            self.failures.add(channel)
        name = '开关机重试' if kind == 'retry' else '开关机最终失败'
        if type(channel) is int:
            name += ' · ' + dut_label(channel)
        if type(cycle) is int:
            name += f' · 第 {cycle} 轮'
        if self.queue.qsize() >= 64:
            self.emit('通知队列已满，跳过本条通知')
            return
        self.queue.put_nowait((name, fingerprint([self.job, key])[:32], kind, channel, cycle))

    def _worker(self):
        while True:
            item = self.queue.get()
            if item is None:
                return
            name, event_id, kind, channel, cycle = item
            try:
                if self.policy.get('destination') == 'feishu':
                    if self.blocked():
                        self.emit(name + ' · 飞书自动通知已暂停')
                        continue
                    event = dict(type='test_notification', id=event_id, kind=kind, channel=channel, cycle=cycle,
                                 batch=self.job)
                    if (not self.feishu_notify or not self.policy.get('target') or not self.feishu_notify(
                            event, project_path=Path(self.directory) / 'test_project_config.ini',
                            target=self.policy['target'])):
                        self.emit(name + ' · 飞书应用通知未入队')
                    continue
                self.send(self.workspace, self.directory, self.policy, name, event_id)
            except Exception:
                self.emit(name + ' · 发送失败或结果待核实')
            else:
                self.emit(name + ' · 平台已受理')

    def close(self):
        if not self._closing:
            self._closing = True
            self.queue.put_nowait(None)
