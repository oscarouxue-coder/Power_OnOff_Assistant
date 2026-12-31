"""Direct platform project ownership for the Qt workspace."""
from contextlib import ExitStack
import os

from src.services.dingtalk_remote_service import DingTalkRemoteService
from src.services.feishu_remote_service import FeishuRemoteService
from src.services.workspace_platforms import PooledLease
from src.services.platform_chat_permissions import permits_full, principal_from_source
from src.services.qt_peer_settings import _read, settings_path
from src.services.remote_endpoint_grants import external_serial_text, member_keys, permits_endpoint, request_for_key
from src.models.remote_gateway import RemotePrincipal
from src.services.workspace_platform_observer import WorkspacePlatformObserver


class QtDirectPlatforms:
    def __init__(self, workspace, project_chat, closing_project):
        self.workspace, self.project_chat = workspace, project_chat
        self.closing_project = closing_project
        self.active = {}
        self.observers = {}
        self.observer_errors = {}
        for pool in self.workspace.platforms.values():
            pool.allows_full = lambda principal: permits_full(_read(self.workspace), principal)
            pool.device_keys = lambda principal: member_keys(_read(self.workspace), principal)
            pool.read_device = self.read_device

    def _create(self, context, kind):
        key = context.identity.project_id
        chat = self.project_chat(context)
        chat.enable_direct_platform(lambda source: self.authorized(key, source))
        chat.conversation.input_source_allowed = lambda project, source, number: self.authorized(project, source)
        constructor = DingTalkRemoteService if kind == 'dingtalk' else FeishuRemoteService
        runtime = constructor(chat.conversation, self.workspace.platform_config(kind, context),
            context.config_dir / 'test_project_config.ini', transport_factory=self.workspace.platforms[kind].factory(key),
            lease_factory=PooledLease, project_guarded=True)
        runtime.workspace_project_label = context.identity.name + ' · ' + self.workspace.platforms[kind].computer
        chat.conversation.direct_business_permission = self.business_permission
        chat.conversation.direct_history_references = self.history_references
        runtime.register_global_turn = lambda message, execution, cursor: self.workspace.platforms[kind].register_turn(
            key, message, execution, cursor)
        runtime.global_message_root = lambda message: self.workspace.platforms[kind].message_root(
            RemotePrincipal.from_message(kind, message), message.id)
        runtime.authorized_reply = lambda message: self.authorized(key, dict(kind=kind, robot=message.robot,
            corp=message.corp, group=message.group, sender=message.sender, chat_type=getattr(message, 'chat_type', 'group'))) and (
            not message.required_endpoint or permits_endpoint(self.workspace.platforms[kind].device_keys(
                RemotePrincipal.from_message(kind, message)), message.required_endpoint))
        setattr(chat, 'remote' if kind == 'dingtalk' else 'feishu_remote', runtime)
        self.workspace.controllers[key] = chat
        self.active[key, kind] = (chat, runtime)
        return runtime

    def read_device(self, key, authorized):
        from src.services.workspace_public_tools import host_inventory, read_temporary_endpoint
        if not authorized():
            raise ValueError('授权已失效')
        if key == 'host.inventory':
            return host_inventory()
        request = request_for_key(key)
        body = read_temporary_endpoint(self.workspace, request, authorized)
        return external_serial_text(body) if request.action == 'serial_open' else body

    def business_permission(self, source, root=''):
        principal = principal_from_source(source)
        pool = self.workspace.platforms[principal.platform]
        if root and pool.permissions.thread(principal)[1] != root:
            raise ValueError('原平台会话已经结束，未执行新的操作')
        return pool.permissions.business_permission(principal, pool.allows_full(principal))

    def history_references(self, source):
        principal = principal_from_source(source)
        pool = self.workspace.platforms[principal.platform]
        return pool.history_references(principal)

    def _direct_mode(self):
        return (os.environ.get("LINECHECK_DISABLE_CAPABILITIES") != "1" and self.workspace.peer_runtime is None
                and not self.workspace.remote_access_error and not self.workspace.maintenance.active)

    def authorized(self, key, source):
        kind = source.get('kind')
        row = self.active.get((key, kind))
        if row is None or not self._direct_mode() or key not in self.workspace.remote_projects or self.closing_project(key):
            return False
        chat, runtime = row
        if chat.closing or runtime.stop_event.is_set() or runtime.transport is None or runtime.transport.idle:
            return False
        try:
            configured = self.workspace.platform_config(kind).load()
        except ValueError:
            return False
        with runtime.lock:
            config = runtime.config
            if config != configured or not config['enabled'] or not source.get('sender'):
                return False
            if kind == 'dingtalk':
                return (source.get('robot'), source.get('corp'), source.get('group')) == (
                        config['robot_code'], config['corp'], config['group'])
            if source.get('robot') != config['app_id'] or source.get('corp') != config['corp']:
                return False
            return ((source.get('chat_type') == 'group' and config['group_enabled']
                     and source.get('group') == config['group'])
                    or (source.get('chat_type') == 'p2p' and config['p2p_enabled'] and bool(source.get('group'))))

    def change(self, context, kind, channel, enabled):
        key = context.identity.project_id
        if not self._direct_mode():
            raise ValueError('当前不是可用的直连接入模式。')
        if type(enabled) is not bool or (kind, channel) not in (
                ('dingtalk', 'group'), ('feishu', 'group'), ('feishu', 'p2p')):
            raise ValueError('平台接入设置无效。')
        if enabled and key not in self.workspace.remote_projects:
            raise ValueError('请先在本机确认该项目的远程访问范围。')
        row = self.active.get((key, kind))
        runtime = row[1] if row else self._create(context, kind)
        if kind == 'dingtalk':
            runtime.enable(enabled)
        else:
            runtime.enable(channel, enabled)
        self.refresh()

    def refresh(self):
        if not self._direct_mode():
            return
        for key, _ in tuple(self.active):
            if key not in self.workspace.remote_projects:
                self.close_project(key)
        if not self.workspace.remote_projects and not self.observers and not settings_path(self.workspace).is_file():
            return
        self.workspace.synchronize_platforms()
        device_rules = _read(self.workspace).get('remote_device_access', {})
        for kind in ('dingtalk', 'feishu'):
            try:
                configured = self.workspace.platform_config(kind).load()
            except ValueError:
                continue
            rule = device_rules.get(kind, {})
            enabled = bool(configured['enabled'] and rule.get('robot') == configured.get(
                'robot_code' if kind == 'dingtalk' else 'app_id') and rule.get('corp') == configured.get('corp') and
                (any(rule.get('members', {}).values()) or any(rule.get('temporary', {}).values())))
            observer = self.observers.get(kind)
            if observer and (not enabled or observer.config != configured or observer.stop_event.is_set()):
                if not observer.close():
                    continue
                self.observers.pop(kind)
                observer = None
            if enabled and not observer:
                observer = WorkspacePlatformObserver(self.workspace.platforms[kind], configured,
                    lambda k=kind: self.workspace.platform_config(k).load() if self._direct_mode() else {}, self.workspace.emit)
                try:
                    observer.start()
                except Exception as error:
                    observer.close()
                    failure = type(error).__name__
                    if self.observer_errors.get(kind) != failure:
                        self.workspace.emit('[' + kind + '电脑接入] 启动失败：' + failure)
                        self.observer_errors[kind] = failure
                else:
                    self.observers[kind] = observer
                    self.observer_errors.pop(kind, None)
            if not configured['enabled']:
                continue
            for key in self.workspace.remote_projects:
                context = self.workspace.projects.opened.get(key)
                if context is None or self.closing_project(key):
                    continue
                row = self.active.get((key, kind))
                if row is None:
                    runtime = self._create(context, kind)
                    try:
                        runtime.start()
                    except (RuntimeError, ValueError) as error:
                        runtime.status('未连接：' + type(error).__name__)
                        self.workspace.emit('[' + kind + '接入] 直连启动失败，凭据省略')

    def prepare_project_recycle(self, project_id):
        runtimes = [runtime for (key, _), (_, runtime) in self.active.items()
                    if key == project_id and not runtime.stop_event.is_set()]
        with ExitStack() as stack:
            for runtime in runtimes:
                stack.enter_context(runtime.lock)
            for runtime in runtimes:
                if (runtime.mailbox.has_pending() or runtime.outbox.unfinished_tasks
                        or (getattr(runtime, 'reaction_outbox', None) and runtime.reaction_outbox.unfinished_tasks)
                        or runtime.tokens):
                    return False
            for runtime in runtimes:
                runtime.begin_close()
        return True

    def close_project(self, project_id=None):
        pending = False
        if project_id is None:
            for kind, observer in tuple(self.observers.items()):
                if observer.close():
                    self.observers.pop(kind)
                else:
                    pending = True
        for identity, (chat, runtime) in tuple(self.active.items()):
            key, kind = identity
            if project_id is not None and key != project_id:
                continue
            runtime.begin_close()
            if not runtime.idle:
                pending = True
                continue
            runtime.close()
            self.active.pop(identity)
            setattr(chat, 'remote' if kind == 'dingtalk' else 'feishu_remote', None)
        return not pending
