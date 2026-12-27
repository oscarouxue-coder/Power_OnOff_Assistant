"""Host-owned continuation of an unsubmitted business request. Never serialize replies."""
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import json
import hmac
import re
from threading import RLock, local
from time import monotonic
from uuid import uuid4
from weakref import WeakValueDictionary

from line_check_assistant.test_item_config_store import TestItemConfigStore
from src.models.capabilities import CapabilityError, fingerprint, validate_schema
from src.services.ai_chat_targets import selection_command, thread_id
from src.services.version_connection_inputs import ENDPOINTS, LABELS, VersionConnectionInputs, required_inputs, valid_ip


class WaitingForBusinessInput(Exception):
    """Unwind the conversation worker and its diagnostic lock before waiting for a human."""


PREFIX = '/补参'
GROUP_CONTROLS = ('填好了', '取消')
_directory = WeakValueDictionary()
_directory_lock = RLock()
ARGUMENT_LABELS = {'firmware_path': '固件路径', 'upgrade_type': '升级方式', 'table_path': '参数表路径',
                   'tasks': '测试项', 'channel_ids': '目标 DUT', 'settings': '设置'}
ALIASES = dict(用户名='user', 账号='user', 密码='password', 样机IP='device_host',
               管理IP='device_host', 网卡IP='bind_ip', 源IP='bind_ip')
PASSWORD_REPLY = '/本次密码 '
_LOGIN_INPUT = re.compile(r'(?:密码|用户名|账号|口令|密钥|password|username|secret|user|api[_-]?key)\s*(?:[=：:]|是|为)', re.I)
_PAUSE = re.compile(r'(?:暂时|先|暂)?(?:搁置|暂停|放一放|放一下|不查了|别查了|不填了|不补了|等等|等一下)(?:一下|原任务|本次查询|补参)?')
_RESUME = ('恢复原任务', '继续原任务', '继续补充', '继续补参', '恢复查询', '继续原查询', '继续查询')
_CANCEL = ('取消', '算了', '取消本次请求', '取消原任务', '取消原查询', '取消补参', '放弃本次请求')


def is_login_input(text):
    return bool(_LOGIN_INPUT.search(text) or text.lstrip().startswith((PREFIX, PASSWORD_REPLY)))


def reply_control(text):
    """Only known commands and recognisable new questions leave the local form."""
    if is_login_input(text):
        return None
    if selection_command(text) or re.fullmatch(r'(?:请)?切换(?:到)?项目[^\r\n=]+', text.strip()):
        return 'switch', ()
    if re.search(r'[=\r\n]', text):
        return None
    phrase = text.strip().rstrip('。！!')
    if phrase in _CANCEL + _RESUME or _PAUSE.fullmatch(phrase):
        return None
    if re.match(r'^(?:改查|改为查询|换成查|改成查|改为检查|改为查看|改看)', phrase):
        return 'replace', ()
    if '版本' in text and not re.search(r'[=\r\n]', text) and not text.lstrip().startswith('/'):
        from src.services.qt_global_project_access import project_dut_question
        from src.services.qt_native_business import local_business_request
        question = project_dut_question(text, ())
        request = local_business_request(question.text)
        if request and request[0] == 'query_device_version':
            return question.project_name, tuple(request[1])
    if (not re.search(r'[:：]', phrase)
            and not re.search(r'同一台|同一设备|沿用', phrase)
            and (re.match(r'^(?:先别查了[，, ]*|先不查了[，, ]*|先放一放[，, ]*|先暂停[，, ]*)?'
                          r'(?:请问|为什么|怎么|能否|是否|帮我|请帮我|先看|看一下|看看|查询|查看|检查|解释|插问|我想问|另外问)', phrase)
                 or re.search(r'[\u4e00-\u9fff].*(?:[？?]|吗|呢)$', phrase))):
        return 'question', ()
    return None


@dataclass(eq=False)
class InputRequest:
    session: str
    root: str
    adapter: object = field(repr=False)
    authority: object = field(repr=False)
    operation: str
    tool: str
    arguments: dict = field(repr=False)
    original_turn: str
    source: dict
    missing: dict
    requested_fields: dict = field(default_factory=dict)
    token: str = field(default_factory=lambda: uuid4().hex[:16])
    overrides: dict = field(default_factory=dict, repr=False)
    edited_targets: dict = field(default_factory=dict, repr=False)
    connection_binding: str = ''
    editable: frozenset = frozenset()
    direct_request: tuple = field(default=(), repr=False)
    reuse: tuple = ()
    reuse_binding: str = ''
    reused_fields: tuple = ()
    remember: bool = False
    save_binding: str = ''
    ready: bool = False
    waiting_cleanup: bool = False
    paused: bool = False
    expires: float = field(default_factory=lambda: monotonic() + 900)
    deliveries: set = field(default_factory=set)

    def connection(self):
        return VersionConnectionInputs(tuple((n, key, v) for (n, key), v in self.overrides.items()))

    @property
    def wants_password(self):
        return (not self.paused and not self.ready and self.authority.source == 'local'
                and self.operation == 'device.version' and (0, 'password') in self.missing)

    def prompt(self):
        project = self.adapter.service.project_context
        name = f'《{project.identity.name}》' if project else ''
        channels = '、'.join(f'DUT{n:02d}' for n in self.arguments.get('channel_ids', ()))
        subject = (f'查询{name}{channels}的软件版本' if self.operation == 'device.version' else
                   f'{name}{channels} {self.adapter.service.registry.get(self.operation).name}'.strip())
        result = subject + '还缺少' + '、'.join(self.missing.values()) + '。'
        wants_login = (0, 'password') in self.missing or (0, 'user') in self.missing
        if self.reuse and wants_login:
            result += f' 要沿用《{self.reuse[0]}》DUT{self.reuse[1]:02d} 的登录资料吗？可回复“沿用”。'
        else:
            result += ' 请按“字段=值”补充，可分行填写。已在配置窗口补好可回复“填好了”。'
            if project and wants_login and len(self.arguments.get('channel_ids', ())) == 1:
                result += ' 若是另一项目的同一台设备，可告诉我“和《项目名》的 DUT01 是同一台”。'
        if self.operation == 'device.version' and project:
            result += ' 默认只用于本次。如需保存，可加一行“记住到当前项目”；IP 保存到对应通道，登录资料供本项目各通道使用。'
        if self.source.get('kind') in ('dingtalk', 'feishu'):
            result += f' 私聊本机器人，以“{PREFIX} {self.token} ”开头回复。'
            if self.source.get('chat_type', 'group') == 'group':
                result += f' 在项目窗口保存后，也可在原群回复“{PREFIX} {self.token} 填好了”。'
        return result


def remote_reply(platform, message, private, router=None):
    """Intercept the reserved envelope before any platform mailbox/history writes."""
    if not message.text.lstrip().startswith(PREFIX):
        # A labelled credential pasted into the original group must never become
        # a new model turn or a durable inbox item, even without the ticket.
        if _LOGIN_INPUT.search(message.text):
            with _directory_lock:
                managers = tuple(set(_directory.values()))
            for manager in managers:
                if manager.expects_remote(platform, message, private):
                    return True
        return False
    parts = message.text.strip().split(maxsplit=2)
    if len(parts) == 3 and (private or parts[2] in GROUP_CONTROLS):
        peer, dot, token = parts[1].rpartition('.')
        if dot and router and peer != router.local:
            if peer in router.peers and re.fullmatch('[a-f0-9]{16}', token):
                # Verify that this host holds the original request before forwarding any reply text.
                challenge = uuid4().hex
                identity = dict(platform=platform, robot=message.robot, corp=message.corp, sender=message.sender,
                                group_control='' if private else message.group)
                proof = router._call(peer, dict(op='business_input_probe', prefix=token[:8],
                                                challenge=challenge, **identity))
                expected = hmac.digest(token.encode(), challenge.encode(), 'sha256').hex()
                if isinstance(proof, str) and hmac.compare_digest(proof, expected):
                    router._call(peer, dict(op='business_input_reply', token=parts[1], message_id=message.id,
                                            answer=parts[2], **identity))
            return True
        with _directory_lock:
            manager = _directory.get(parts[1])
        if manager:
            manager.remote(parts[1], platform, message, parts[2], private)
    return True


def peer_input(router, sender, packet):
    """Accept a reply only for an existing private continuation on this machine."""
    if sender not in router.peers or not router.bridge.enabled:
        return ''
    identity = tuple(packet.get(k) for k in ('platform', 'robot', 'corp', 'sender'))
    with _directory_lock:
        managers = tuple(set(_directory.values()))
    for manager in managers:
        with manager.lock:
            for req in tuple(manager.requests.values()):
                group = packet.get('group_control', '')
                if (req.source.get('gateway_instance_id') != router.local or req.ready or manager.pending(req.root) is not req
                        or (group and (req.source.get('chat_type', 'group') != 'group' or group != req.source.get('group')))
                        or identity != tuple(req.source.get(k) for k in ('kind', 'robot', 'corp', 'sender'))):
                    continue
                session = manager.owner.store.chat(req.session)
                if (manager._turn(session) != req.original_turn or
                        not manager.owner.project_business_authorized(req.source, session)):
                    continue
                if packet['op'] == 'business_input_probe':
                    token = req.token.rsplit('.', 1)[-1]
                    challenge = packet.get('challenge', '')
                    if (packet.get('prefix') == token[:8] and isinstance(challenge, str)
                            and re.fullmatch('[a-f0-9]{32}', challenge)):
                        return hmac.digest(token.encode(), challenge.encode(), 'sha256').hex()
                elif (req.token == packet.get('token') and isinstance(packet.get('answer'), str)
                        and 0 < len(packet['answer']) <= 32768 and isinstance(packet.get('message_id'), str)):
                    from types import SimpleNamespace
                    manager.remote(req.token, identity[0], SimpleNamespace(robot=identity[1], corp=identity[2],
                        sender=identity[3], id=packet['message_id'], group=group), packet['answer'], not group)
                    return True
    return ''


class BusinessInputs:
    def __init__(self, owner):
        self.owner = owner
        self.lock = RLock()
        self.requests = {}
        self.executing = {}
        self.checking = local()

    def edited_target(self, identifier, target):
        req = getattr(self.checking, 'request', None) or self.executing.get(identifier)
        return req.edited_targets.get(target) if req and req.session == identifier else None

    @staticmethod
    def _turn(session):
        peer = (session.get('source') or {}).get('gateway_instance_id')
        return session.get('gateway_request_id' if peer else 'capability_turn', '')

    def expects_remote(self, platform, message, private):
        with self.lock:
            return any((private or r.source.get('group') == message.group)
                       and (platform, message.robot, message.corp, message.sender) ==
                       tuple(r.source.get(k) for k in ('kind', 'robot', 'corp', 'sender'))
                       for r in self.requests.values())

    def _remove(self, req):
        self.requests.pop(req.root, None)
        with _directory_lock:
            _directory.pop(req.token, None)

    def pending(self, root):
        with self.lock:
            req = self.requests.get(root)
            if req and monotonic() >= req.expires:
                return None
            return req

    def discard(self, root):
        with self.lock:
            req = self.requests.get(root)
            if req:
                self._remove(req)
        if req:
            try:
                session = self.owner.store.chat(req.session)
            except ValueError:
                return True
            if self._turn(session) == req.original_turn and session.get('status') == '等你补充':
                self.owner.store.update_chat(req.session, status='可继续')
        return bool(req)

    def expire(self):
        with self.lock:
            expired = [req for req in self.requests.values() if monotonic() >= req.expires]
            for req in expired:
                self._remove(req)
        for req in expired:
            try:
                session = self.owner.store.chat(req.session)
            except ValueError:
                continue
            if self._turn(session) == req.original_turn and session.get('status') == '等你补充':
                self.owner.store.update_chat(req.session, status='可继续')
                self.owner.message(req.session, 'assistant', '本次补充已过期，请重新发起业务。', 'question')

    def close(self):
        with self.lock:
            for req in tuple(self.requests.values()):
                self._remove(req)

    def _missing(self, req):
        spec = req.adapter.service.registry.get(req.operation)
        schema = spec.input_schema
        missing = {(0, k): ARGUMENT_LABELS.get(k, k) for k in schema.get('required', ()) if k not in req.arguments}
        if any(key in {'token', 'revision', 'fingerprint', 'preview_digest', 'confirmation_id'}
               for _, key in missing):
            raise CapabilityError('preview_required', '请先通过原业务入口获取本次预览或确认。')
        if req.operation == 'device.version' and not missing:
            devices = req.adapter.service.devices
            _, channels = devices.selected(req.arguments, req.authority)
            login = TestItemConfigStore(devices.config_path).load(required=True).telnet
            missing.update(required_inputs(channels, login, req.connection()))
            if missing or req.connection_binding:
                editable = req.editable if req.connection_binding else frozenset(missing)
                selected = []
                for channel in channels:
                    number = int(channel.section.rsplit('_', 1)[1])
                    values = asdict(channel)
                    for key, attribute in ENDPOINTS.items():
                        if (number, key) in editable:
                            values.pop(attribute)
                    selected.append(values)
                binding = fingerprint([selected, {k: v for k, v in asdict(login).items() if (0, k) not in editable}])
                if req.connection_binding and binding != req.connection_binding:
                    raise CapabilityError('target_changed', '等待补充期间，原通道或其他登录设置已变化，请重新发起查询。')
                req.editable, req.connection_binding = editable, binding
        return missing

    def check(self, adapter, identifier, tool, operation, args, authority):
        session = self.owner.store.chat(identifier)
        if (session.get('profile') or {}).get('protocol') == 'zcode':
            return authority
        spec = adapter.service.registry.get(operation)
        if authority.source not in spec.sources:
            raise CapabilityError('source_forbidden', '当前来源不能执行此业务')
        if authority.peer_capabilities and operation not in authority.peer_capabilities:
            raise CapabilityError('source_forbidden', '本项目对等入口未授权此业务。')
        authority.check(args.get('channel_ids', ()))
        validate_schema(args, dict(spec.input_schema, required=[]))
        with self.lock:
            active = self.executing.get(identifier)
            req = active or InputRequest(identifier, thread_id(session), adapter, authority, operation, tool,
                deepcopy(args), self._turn(session), session.get('source') or {}, {})
            if not active:
                req.direct_request = getattr(self.owner, 'direct_requests', {}).get(identifier, ())
            if active and (req.operation != operation or req.arguments != args or req.authority != authority):
                raise CapabilityError('authorization_changed', '补答期间业务授权或目标变化，请重新核对。')
            missing = self._missing(req)
            if not missing:
                return replace(authority, version_inputs=req.connection()) if req.overrides else authority
            req.missing = missing
            req.requested_fields.update(missing)
            if not active and req.source.get('gateway_instance_id'):
                req.token = req.source['gateway_instance_id'] + '.' + req.token
            if (not active and operation == 'device.version' and adapter.service.project_context
                    and len(req.arguments.get('channel_ids', ())) == 1
                    and ((0, 'user') in missing or (0, 'password') in missing)):
                from src.services.chat_version_settings import source_login, source_reference
                messages = self.owner.store.chat_items(identifier)
                original = next((m['text'] for m in reversed(messages) if m.get('role') == 'user'), '')
                project_name = adapter.service.project_context.identity.name
                reference = source_reference(original, project_name)
                if not reference and not re.search(r'不是同一|并非同一|不同.*(?:样机|设备)', original):
                    # Earlier user statements must explicitly name both projects, including this DUT.
                    numbers = req.arguments.get('channel_ids', ())
                    history = []
                    if getattr(adapter, 'global_project', False):
                        access = self.owner.global_access
                        with access.lock:
                            turn = access.turns.get(identifier)
                            history.extend(turn.other_projects if turn else ())
                    history.extend((m.get('role'), m.get('text', '')) for m in messages[-24:])
                    for role, body in reversed(history):
                        if (role == 'user' and re.search(
                                r'《' + re.escape(project_name) + r'》\s*(?:的\s*)?DUT\s*0*'
                                + str(numbers[0]) + r'(?!\d)', body, re.I)):
                            reference = source_reference(body, project_name)
                            if reference or re.search(r'不是同一|并非同一|不同.*(?:样机|设备)', body):
                                break
                if reference:
                    try:
                        source_login(self.owner, req, reference)
                        req.reuse = reference
                    except (ValueError, OSError):
                        pass
            old = self.pending(req.root)
            if old and old is not req:
                raise CapabilityError('input_pending', '原业务正在等你补充；可先回复“取消”。')
            if old is None and req.root in self.requests:
                self._remove(self.requests[req.root])
            req.ready = False
            self.requests[req.root] = req
            with _directory_lock:
                _directory[req.token] = self
        raise WaitingForBusinessInput(req.prompt())

    def remote(self, token, platform, message, text, private):
        with self.lock:
            req = next((r for r in self.requests.values() if r.token == token), None)
            if not req or self.pending(req.root) is not req or req.ready:
                return
            if (req.source.get('kind'), req.source.get('robot'), req.source.get('corp'), req.source.get('sender')) != (
                    platform, message.robot, message.corp, message.sender):
                return
            group_control = (text in GROUP_CONTROLS and req.source.get('chat_type', 'group') == 'group'
                             and message.group == req.source.get('group'))
            if not (private or group_control) or not message.id or message.id in req.deliveries:
                return
            req.deliveries.add(message.id)
            self._answer(req, text)

    def local(self, root, text):
        with self.lock:
            req = self.pending(root)
            if req and req.source.get('kind', 'local') == 'local' and not text.startswith(PREFIX):
                control = reply_control(text)
                if control:
                    name, channels = control
                    if not channels:
                        if name == 'question':
                            self._pause(req)
                        elif name == 'replace':
                            self.discard(root)
                            self.owner.message(req.session, 'assistant', '已结束原补充请求，按新要求处理。', 'question')
                        return False
                    project = req.adapter.service.project_context
                    if (req.operation == 'device.version' and (not name or project and name == project.identity.name)
                            and channels == tuple(req.arguments.get('channel_ids', ()))):
                        notice = '资料已补齐，正在继续原查询。' if req.ready else req.prompt()
                        self.owner.message(req.session, 'assistant', notice, 'question')
                        return True
                    self.discard(req.root)
                    return False
            if text.startswith(PREFIX):
                parts = text.split(maxsplit=2)
                if not req or len(parts) != 3 or parts[1] != req.token:
                    return True
                text = parts[2]
            if not req or req.source.get('kind', 'local') != 'local':
                return False
            phrase = text.strip().rstrip('！!。')
            if _PAUSE.fullmatch(phrase):
                self._pause(req)
            elif req.paused and phrase not in _CANCEL + _RESUME + ('继续', '填好了', '已填好', '已补齐'):
                self.owner.message(req.session, 'assistant', '原请求已搁置。请回复“恢复原任务”后再补充，或回复“取消原任务”。', 'question')
            else:
                self._answer(req, text)
            return True

    def _pause(self, req):
        if req.paused or req.ready:
            return
        req.paused = True
        self.owner.message(req.session, 'assistant', '已搁置待补充的请求。回复“恢复原任务”可重新核对后继续。', 'question')

    def _answer(self, req, text):
        if req.ready:
            return
        def reply(message):
            self.owner.message(req.session, 'assistant', message, 'question')
        phrase = text.strip().rstrip('！!。')
        if phrase in _CANCEL:
            self._remove(req)
            self.owner.store.update_chat(req.session, status='可继续')
            reply('已取消这次待补充的请求。')
            return
        try:
            verify_project = getattr(self.owner, 'project_business_authorized', None)
            if req.source.get('kind') in ('feishu', 'dingtalk') and verify_project and not verify_project(
                    req.source, self.owner.store.chat(req.session)):
                raise CapabilityError('project_forbidden', '原项目访问授权已取消。')
            current_turn = self._turn(self.owner.store.chat(req.session))
            resuming = req.paused and req.authority.source == 'local'
            if current_turn != req.original_turn and not resuming:
                raise CapabilityError('request_changed', '原请求已被替换，请为当前任务重新补充。')
            _refresh_targets(self.owner, req)
            self.checking.request = req
            try:
                current = req.adapter.authority(req.session)
            finally:
                del self.checking.request
            if current != req.authority:
                raise CapabilityError('authorization_changed', '会话权限或目标已变化，请重新发起业务。')
            if resuming:
                if req.session in self.owner.running:
                    reply('请等待当前回复结束再恢复原任务。')
                    return
                req.missing = self._missing(req)
                req.original_turn, req.paused = current_turn, False
            if phrase not in _RESUME + ('填好了', '已填好', '已补齐', '继续'):
                self._parse(req, text)
            req.missing = self._missing(req)
            if req.missing:
                reply(req.prompt())
                return
            if req.remember:
                req.save_binding = self.owner.execution._binding()
            req.ready = True
            req.waiting_cleanup = req.session in self.owner.running
            if not req.waiting_cleanup:
                self._submit(req)
        except CapabilityError as exc:
            if exc.code in ('invalid_parameters', 'invalid_target'):
                reply(str(exc) + '。' + req.prompt())
            else:
                self.discard(req.root)
                reply(str(exc))
        except (ValueError, OSError, KeyError):
            reply('资料未通过校验，请核对字段和值。' + req.prompt())

    def _submit(self, req):
        try:
            self.owner.send(req.session, '已补齐本次业务资料', _batch_dispatch=True,
                            diagnosis_only=False, _business_continuation=req.token)
        except Exception:
            req.ready = False
            raise

    def finish_turn(self, identifier):
        with self.lock:
            for req in tuple(self.requests.values()):
                if req.session == identifier and req.waiting_cleanup and self.pending(req.root) is req:
                    req.waiting_cleanup = False
                    try:
                        self._submit(req)
                    except (OSError, RuntimeError, ValueError, CapabilityError):
                        self.owner.message(identifier, 'assistant', '本轮未能入队，可回复“继续”重试。', 'question')

    def _parse(self, req, text):
        # Parse locally. Values never pass through a language model or chat history.
        if text.startswith(PASSWORD_REPLY):
            value = json.loads(text[len(PASSWORD_REPLY):])
            if (not req.wants_password or not isinstance(value, str) or not 1 <= len(value) <= 512
                    or any(c in value for c in '\r\n\x00')):
                raise ValueError('password field')
            req.overrides[0, 'password'] = value
            req.reused_fields = tuple(k for k in req.reused_fields if k != 'password')
            return
        lines = [s.strip() for s in re.split(r'[\r\n]+', text.strip()) if s.strip()]
        remember = '记住到当前项目' in lines
        lines = [s for s in lines if s != '记住到当前项目']
        if remember and (req.operation != 'device.version' or not req.adapter.service.project_context
                         or not hasattr(self.owner, 'execution')):
            raise CapabilityError('invalid_parameters', '此入口只支持本次使用，请补充本次操作需要的字段')
        if req.operation == 'device.version' and lines:
            from src.services.chat_version_settings import source_login, source_reference
            project = req.adapter.service.project_context
            if req.reuse and lines[0].rstrip('。！!') in ('不沿用', '不用', '不是同一台', '不是同一台样机'):
                for key in req.reused_fields:
                    req.overrides.pop((0, key), None)
                req.reuse, req.reused_fields, req.reuse_binding = (), (), ''
                return
            reference = source_reference(' '.join(lines), project.identity.name if project else '')
            if reference:
                if not project or not hasattr(self.owner, 'execution') or len(req.arguments.get('channel_ids', ())) != 1:
                    raise ValueError('请逐台确认同一设备')
                source_login(self.owner, req, reference)
                if req.reuse != reference:
                    for key in req.reused_fields:
                        req.overrides.pop((0, key), None)
                    req.reused_fields = ()
                req.reuse = reference
                req.remember |= remember
                return
            if (len(lines) == 1 and lines[0].rstrip('。！!') in ('沿用', '确认沿用', '可以沿用', '可以')
                    and req.reuse and any((0, key) in req.missing for key in ('user', 'password'))):
                login = source_login(self.owner, req, req.reuse)
                reused = []
                for key in ('user', 'password'):
                    if (0, key) in req.missing:
                        req.overrides[0, key] = getattr(login, key)
                        reused.append(key)
                req.reused_fields = tuple(reused)
                req.remember |= remember
                return
        schema = req.adapter.service.registry.get(req.operation).input_schema
        allowed = dict(req.requested_fields)
        for pair in req.overrides:
            n, key = pair
            allowed[pair] = (f'DUT{n:02d} ' if n else '') + LABELS[key]
        args, values = dict(req.arguments), dict(req.overrides)
        if req.operation == 'device.version':
            names = sorted({*LABELS, *LABELS.values(), *ALIASES}, key=len, reverse=True)
            delimiter = r'[，,；; \t]+(?=(?:DUT\d+\s*)?(?:' + '|'.join(map(re.escape, names)) + r')\s*(?:[=：:]|是|为))'
            lines = [part for line in lines for part in re.split(delimiter, line, flags=re.I)]
        manual = set()
        for line in lines:
            match = re.fullmatch(r'(.+?)\s*([=：:]|是|为)\s*(.*)', line)
            if len(req.missing) == 1 and next(iter(req.missing))[1] in ('table_path', 'firmware_path') and re.match(
                    r'^[A-Za-z]:[\\/]', line):
                match = None
            if match:
                label, separator, value = match.groups()
                if separator in ('是', '为') and (value.endswith(('？', '?', '吗', '呢')) or
                                                re.match(r'什么|哪个|哪一|多少|怎么|否', value)):
                    raise ValueError('请明确字段值')
                label = re.sub(r'\s+', '', label).casefold()
                found = []
                for pair, title in allowed.items():
                    n, key = pair
                    names = [key, title, LABELS.get(key, key), *(a for a, k in ALIASES.items() if k == key)]
                    if n:
                        names.extend(f'DUT{n:02d}{a}' for a in tuple(names))
                    if any(re.sub(r'\s+', '', a).casefold() == label for a in names):
                        found.append(pair)
                if len(found) != 1:
                    raise ValueError('field')
                pair = found[0]
            elif len(req.missing) == 1 and len(lines) == 1:
                pair, value = next(iter(req.missing)), line
                key = pair[1]
                if (key not in ENDPOINTS and key != 'channel_ids'
                        and not (key in ('table_path', 'firmware_path') and re.match(r'^(?:[A-Za-z]:[\\/]|\\\\)', line))
                        and schema.get('properties', {}).get(key, {}).get('type', 'string') == 'string'):
                    raise ValueError('请明确字段名')
            else:
                raise ValueError('field')
            n, key = pair
            if key in LABELS and req.operation == 'device.version':
                if key in ENDPOINTS and not valid_ip(value):
                    raise ValueError('IP')
                if (not value and key != 'password') or len(value) > 512 or '\x00' in value:
                    raise ValueError('value')
                values[pair] = value
                manual.add(key)
            else:
                rule = schema['properties'][key]
                if key == 'channel_ids':
                    if not re.fullmatch(r'(?:DUT|CH)?\d+(?:[、,， ]+(?:DUT|CH)?\d+)*', value, re.I):
                        raise ValueError('DUT')
                    value = list(map(int, re.findall(r'\d+', value)))
                    req.authority.check(value)
                elif rule.get('type') != 'string':
                    value = json.loads(value)
                args[key] = value
        validate_schema(args, dict(schema, required=[]))
        req.arguments, req.overrides = args, values
        req.reused_fields = tuple(key for key in req.reused_fields if key not in manual)
        req.remember |= remember

    def save_if_requested(self, identifier, authority):
        with self.lock:
            req = self.executing.get(identifier)
        if req and self._missing(req):
            raise CapabilityError('configuration_changed', '连接资料已变化，请重新核对后查询。')
        if req and req.edited_targets:
            current = {t.channel: t for t in req.edited_targets.values()}
            if not all(self.owner.target_current(t) for t in current.values()):
                raise CapabilityError('target_changed', '补充后原 DUT 的连接资料再次变化。')
            authority = replace(authority, target_endpoints=tuple(
                (n, current[n].bind_ip, current[n].host, current[n].telnet_port) if n in current else (n, ip, host, port)
                for n, ip, host, port in authority.target_endpoints))
        if req and req.reused_fields:
            from src.services.chat_version_settings import source_login
            try:
                login = source_login(self.owner, req, req.reuse)
            except (ValueError, OSError):
                raise CapabilityError('configuration_changed', '原来源通道、授权或登录资料已变化。') from None
            if any(getattr(login, key) != req.overrides[0, key] for key in req.reused_fields):
                raise CapabilityError('configuration_changed', '来源项目的登录配置已变化，请重新核对。')
        if req and req.remember and req.overrides:
            from src.services.chat_version_settings import remember_inputs
            return remember_inputs(self.owner, req, authority)
        return authority

    def resume(self, identifier, stop, profile, key, token):
        session = self.owner.store.chat(identifier)
        with self.lock:
            req = self.pending(thread_id(session))
            if not req or not req.ready or req.session != identifier or req.token != token:
                raise InterruptedError('本次补充请求已取消或过期。')
            if self._turn(session) != req.original_turn:
                self._remove(req)
                raise InterruptedError('原对话请求已替换，请重新发起。')
            self._remove(req)
            self.executing[identifier] = req
        from src.services.ai_pc_conversation import PcConversationExecutor
        from src.models.ai_actions import ActionAssessment
        executor = PcConversationExecutor(stop, self.owner.emit)
        try:
            if req.direct_request:
                self.owner.direct_requests[identifier] = req.direct_request
            def review(action):
                if req.direct_request:
                    return ActionAssessment('dangerous', '核对目标项目和业务参数。')
                if hasattr(req.adapter, 'review_request'):
                    return req.adapter.review_request(identifier, action, stop)
                return self.owner._review_action(identifier, action, profile, key, stop)
            params = dict(capability_id=req.operation, arguments=req.arguments) if req.tool == 'execute_capability' else req.arguments
            result = req.adapter.execute(identifier, req.tool, params, stop, executor, review)
            if result.get('job_id') and session.get('qt_business_tool'):
                notice = ''  # The native adapter published the admission receipt.
            elif result.get('job_id') and req.operation == 'device.version':
                if getattr(req.adapter, 'global_project', False):
                    from src.services.qt_version_chat_receipts import version_submission
                    notice = version_submission(result, req.arguments['channel_ids'])
                else:
                    from src.services.ai_version_query_service import feishu_batch_version
                    versions = self.owner.version_queries
                    compact_reply = feishu_batch_version(session)
                    details = {'summary': 'skipped'} if compact_reply else {}
                    versions._record(identifier, job_id=result['job_id'], channels=req.arguments['channel_ids'],
                                     state='waiting', **details)
                    versions._observe(identifier, result['job_id'], req.adapter.authority(identifier))
                    notice = '' if compact_reply else '本次版本查询已结束。'
            elif result.get('job_id'):
                notice = req.adapter.service.registry.get(req.operation).name + '已提交，可在原会话查看任务进度。'
                if req.source.get('kind') in ('dingtalk', 'feishu'):
                    self.owner.store.update_chat(identifier, direct_job=result['job_id'])
            elif result.get('error') or result.get('notice'):
                notice = result.get('error') or result.get('notice')
            else:
                from src.utils.ai_redaction import scrub_device_credentials
                notice = self.owner.redactor.dumps(scrub_device_credentials(result, self.owner.redactor))
            if notice:
                self.owner.message(identifier, 'assistant', self.owner.redactor.text(notice), 'business_feedback')
            self.owner.store.update_chat(identifier, status='可继续')
        finally:
            if req.direct_request:
                self.owner.direct_requests.pop(identifier, None)
            executor.close()
            with self.lock:
                self.executing.pop(identifier, None)
        return True


def _refresh_targets(owner, req):
    """Allow a config-window answer only for fields that were actually requested."""
    refresh = getattr(owner, 'refresh_input_targets', None)
    if refresh and req.operation == 'device.version':
        refresh(req)
