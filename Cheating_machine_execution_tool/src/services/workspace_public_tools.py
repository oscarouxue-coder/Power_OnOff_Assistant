"""Operator-addressed connections and inventory, independent of an open project."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from functools import partial
import hashlib
from ipaddress import IPv4Address, IPv4Network
import re
from threading import Event
from time import monotonic
from uuid import uuid4

from src.core.serial_inventory import list_serial_port_names, normalize_com_port
from src.core.serial_transport import SerialSessionManager
from src.core.telnet_transport import open_bound_telnet_socket
from src.core.wireless_ip import adapters_ipv4
from src.core.zte_olt_telnet import clean_terminal_text
from src.core.ai_client import DiagnosticModelClient
from src.models.ai_actions import ActionAssessment
from src.models.ai_diagnostics import ProviderProfile
from src.models.ai_permissions import ASK, AUTO
from src.models.capabilities import CapabilitySpec, object_schema
from src.models.serial_models import SerialSettings
from src.services.ai_action_service import REVIEW_INSTRUCTIONS
from src.services.ai_pc_conversation import PcConversationExecutor
from src.services.ai_store import current_profile, same_model_connection
from src.services.capability_registry import CapabilityRegistry
from src.services import workspace_serial_handoff as handoff


@dataclass(frozen=True)
class PublicRequest:
    action: str
    target: str = ''
    source: str = ''
    computer: str = ''


_IP = r'[0-9]{1,3}(?:\.[0-9]{1,3}){3}'
_INVENTORY = r'(?:查看|列出|查询|显示)(?:本机|电脑)?(?:的)?网卡(?:和|与|及)串口'
_TELNET = r'(?:用\s*)?telnet\s*(?:连接|连到|连)?\s*(?:临时样机\s*)?'
PUBLIC_OPERATIONS = {
    'web.open': ('web_open', '读取公开网页、动态正文或公开 API', ('target',), ('target',), 'read'),
    'web.time': ('web_time', '查询当前网络时间', (), (), 'read'),
    'web.search': ('web_search', '检索公开互联网资料', ('query',), ('query',), 'read'),
    'host.inventory': ('inventory', '枚举本机网卡与串口', (), (), 'read'),
    'host.environment': ('environment', '读取本机 Windows 地址、路由与无线状态', (), (), 'read'),
    'file.read_result': ('read_file', '读取操作员指定的本地测试日志或报告', ('target',), ('target',), 'read'),
    'report.save_result': ('save_file', '将上一条结果保存为工作区的新报告文件', ('target',), ('target',), 'modify'),
    'peer.inventory': ('peer_inventory', '查看机主开放的对等电脑网卡与串口', ('target',), ('target',), 'read'),
    'peer.serial.observe': ('peer_serial', '读取机主开放的指定临时串口', ('computer', 'target'), ('computer', 'target'), 'active_read'),
    'peer.telnet.check': ('peer_telnet', '由指定电脑核对单台样机的 Telnet 连接', ('computer', 'target', 'source'), ('computer', 'target', 'source'), 'active_read'),
    'telnet.connect': ('telnet_open', '按源 IP 连接一台指定样机的 Telnet 端口', ('target', 'source'), ('target',), 'active_read'),
    'serial.observe': ('serial_open', '打开或复用指定 COM 口的接收日志', ('target',), ('target',), 'active_read'),
    'serial.after_stop': ('stop_open', '按操作员原话安全停止占用该串口的挂测，再打开被动日志', ('target',), ('target',), 'dangerous'),
    'connection.read': ('read', '读取本会话当前临时连接的输出', (), (), 'read'),
    'connection.close': ('close', '释放本会话的临时连接', (), (), 'modify'),
}


def public_request(text):
    """Only a complete operator instruction can acquire or close a connection."""
    words = re.sub(r'^(?:请帮我|帮我|请)\s*', '', text.strip()).rstrip('。！!').strip()
    if re.fullmatch(_INVENTORY, words):
        return PublicRequest('inventory')
    if re.fullmatch(r'(?:查看|检查|查询|读取)(?:本机|本机电脑|本台电脑)(?:的)?(?:网络环境|网络状态|系统环境)', words):
        return PublicRequest('environment')
    file = re.fullmatch(r'(?:读取|查看)(?:测试日志|日志文件|报告文件)\s+(.{1,1024})', words)
    if file:
        return PublicRequest('read_file', file[1].strip('"“”'))
    report = re.fullmatch(r'(?:将|把)?(?:上一条|上条|刚才的)(?:回复|结果|回执)(?:保存为|另存为)\s*(.{1,110})', words)
    if report:
        return PublicRequest('save_file', report[1].strip('"“”'))
    halt = re.fullmatch(r'(?:先)?(?:安全)?(?:停止|停掉)\s*占用\s*(COM[1-9]\d{0,3})\s*的挂测[，, ]*再打开(?:串口)?', words, re.I)
    if halt:
        return PublicRequest('stop_open', halt[1].upper())
    if re.fullmatch(r'(?:先)?(?:安全)?(?:停止|停掉)(?:那个|这个|原来的)挂测[，, ]*再打开(?:串口)?', words):
        return PublicRequest('stop_open')
    peer = re.fullmatch(r'电脑\s+(.{1,96}?)\s+' + _INVENTORY, words)
    if peer:
        return PublicRequest('peer_inventory', peer[1].strip())
    peer = re.fullmatch(r'电脑\s+(.{1,96}?)\s+读取临时串口\s*(COM[0-9]{1,5})', words, re.I)
    if peer:
        return PublicRequest('peer_serial', peer[2].upper(), computer=peer[1])
    peer = re.fullmatch(r'电脑\s+(.{1,96}?)\s+检查\s*Telnet\s+(' + _IP + r')\s+源\s*IP\s+(' + _IP + ')', words, re.I)
    if peer:
        return PublicRequest('peer_telnet', peer[2], peer[3], peer[1])
    serial = re.fullmatch(r'(?:打开|连接|监听)\s*(?:临时样机的?|目标样机的?)?\s*(?:串口\s*)?(COM[0-9]{1,5})(?:\s*串口)?', words, re.I)
    if serial:
        return PublicRequest('serial_open', serial[1].upper())
    target = re.fullmatch(_TELNET + '(' + _IP + r')(?:[\s，,]+(?:源\s*IP|从|通过|绑定)\s*[:：=]?\s*(' + _IP + '))?', words, re.I)
    if target:
        return PublicRequest('telnet_open', target[1], target[2] or '')
    if re.fullmatch(r'(?:关闭|断开)(?:当前|临时|本次)*(?:串口连接|Telnet连接|临时连接|连接)', words, re.I):
        return PublicRequest('close')
    if re.fullmatch(r'(?:查看|读取)(?:当前|临时|本次)+(?:连接输出|串口输出|Telnet输出)', words, re.I):
        return PublicRequest('read')
    decision = re.fullmatch(r'(批准|拒绝)(?:连接|保存)\s+([a-f0-9]{12})', words)
    if decision:
        return PublicRequest('approve' if decision[1] == '批准' else 'reject', decision[2])
    return None


def host_inventory():
    interfaces = adapters_ipv4()
    rows = [f"{nic['name']}（{'已启用' if nic['up'] else '未启用'}） " +
            '、'.join(ip for ip, prefix in nic['addresses']) for nic in interfaces]
    return '网卡\n' + ('\n'.join(rows) or '未发现') + '\n串口\n' + ('、'.join(list_serial_port_names()) or '未发现')


def _binding(request, *, directly_attached=False):
    target = IPv4Address(request.target)
    if target.is_multicast or target.is_unspecified or target.is_loopback or int(target) == 2**32 - 1:
        raise ValueError('请提供一台样机的管理 IPv4 地址。')
    source = str(IPv4Address(request.source)) if request.source else ''
    matches = []
    interfaces = adapters_ipv4()
    if any(str(target) == ip for nic in interfaces for ip, _ in nic['addresses']):
        raise ValueError('目标地址属于本机，请核对样机管理 IPv4。')
    for nic in interfaces:
        for ip, prefix in nic['addresses']:
            network = IPv4Network((ip, prefix), strict=False)
            if (nic['up'] and nic['name'] and nic['guid'] and (not directly_attached or target in network) and
                    ((source and ip == source) or (not source and target in network))):
                if target in network and prefix < 31 and target in (network.network_address, network.broadcast_address):
                    raise ValueError('目标为网段或广播地址，请指定单台样机。')
                matches.append((ip, nic['name'], nic['guid']))
    if len(matches) != 1:
        raise ValueError('请明确唯一的本机出口，例如“Telnet 连接 192.168.1.1 源IP 192.168.1.20”。')
    return matches[0]


@dataclass
class Connection:
    endpoint: tuple
    label: str
    tail: object
    release: object


@dataclass
class ConnectionApproval:
    request: PublicRequest
    binding: tuple
    permission: tuple
    reason: str
    report: str = ''


@dataclass
class EndpointResult:
    message: str
    target: dict
    connection: object = None


@dataclass(frozen=True)
class SerialConflict:
    owner: handoff.PortOwner
    message: str


def _open_telnet(resources, identifier, request, token, check, binding, endpoint, *, directly_attached=False):
    source, alias, guid = binding
    owner = 'public-telnet:' + identifier + ':' + token
    resources.acquire(owner, 'public-chat-' + identifier, 'AI 临时 Telnet 连接',
                      ('adapter:' + alias, 'adapter:' + guid))
    try:
        check()
        if _binding(request, directly_attached=directly_attached) != (source, alias, guid):
            raise ValueError('网卡或源 IP 已变化，请重新连接。')
        sock = open_bound_telnet_socket(source, request.target, 23, 5)
    except BaseException:
        resources.release(owner)
        raise

    def tail():
        try:
            sock.setblocking(False)
            data = sock.recv(4096)
        except BlockingIOError:
            return ''
        return data.decode('utf-8', errors='replace') if data else '对端已断开'

    def release():
        try:
            sock.close()
        except OSError:
            resources.release(owner, uncertain=True)
            raise
        resources.release(owner)
    return Connection(endpoint, f'Telnet 已连接 {source} → {request.target}:23（TCP）', tail, release)


def _open_serial(resources, managers, identifier, request, token, check, endpoint):
    port = normalize_com_port(request.target)
    if not port:
        raise ValueError('串口编号无效。')
    settings = SerialSettings(port)
    for manager in managers:
        session = manager.passive_session(port) if manager else None
        if session is not None:
            check()
            def tail():
                if manager.passive_session(port) is not session:
                    raise ValueError('原串口会话已关闭，请重新打开。')
                return session.peek_since(max(0, session.cursor() - 4096))
            return Connection(endpoint, f'{port} 已复用原串口接收日志', tail, lambda: None)
    if port not in list_serial_port_names():
        raise ValueError(port + ' 未出现在本机串口清单中，请核对端口。')
    # A separate owner prevents an independent temporary connection from
    # inheriting any project writer or stopping a test on release.
    manager = SerialSessionManager(resource_coordinator=resources,
                                   project_id='public-chat-' + identifier + '-' + token,
                                   project_name='AI 临时串口')
    check()
    session = manager.acquire_monitor(token, settings)
    def tail():
        cursor = session.cursor()
        if cursor == 0:
            return session.read_rx_chunk(0, .4)[:4096].decode('utf-8', errors='replace')
        return session.peek_since(max(0, cursor - 4096))
    return Connection(endpoint, f'{port} 已打开，{settings.baudrate} 8N1，被动接收',
                      tail, lambda: manager.release(token, port))


def _terminal_output(connection):
    from src.services.workspace_chat_files import sanitize_report_text
    return sanitize_report_text(clean_terminal_text(connection.tail()[:4096]))


def read_temporary_endpoint(workspace, request, authorized_callback):
    """Take one passive snapshot on the receiver; no remote interactive handle."""
    def check():
        if authorized_callback() is not True or workspace.maintenance.active:
            raise ValueError('机主授权已撤回或工作区正在维护。')
    check()
    identifier, token = uuid4().hex, uuid4().hex[:12]
    resources = workspace.resources
    if request.action == 'serial_open' and normalize_com_port(request.target) and not request.source:
        conn = _open_serial(resources, resources.serial_managers(), identifier, request, token, check, ())
    elif request.action == 'telnet_open' and request.source:
        binding = _binding(request, directly_attached=True)
        conn = _open_telnet(resources, identifier, request, token, check, binding, (), directly_attached=True)
    else:
        raise ValueError('请指定单个已开放的 COM 口，或目标 IPv4 和本机源 IPv4。')
    try:
        check()
        message = conn.label
        if request.action == 'serial_open':
            message += '\n' + (_terminal_output(conn) or '观测期间未收到串口数据')
    finally:
        conn.release()
    check()
    return message

class WorkspacePublicTools:
    def __init__(self, chat):
        self.chat = chat
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='workspace-connection')
        self.active = {}
        self.pending = {}
        self.connections = {}
        self.waiting = {}
        self.blocked_ports = {}
        self.next_wait_check = 0
        self.target_versions = {}
        self.closing = False
        self.stop = Event()
        self.registry = CapabilityRegistry()
        for key, (action, label, names, required, risk) in PUBLIC_OPERATIONS.items():
            fields = {name: dict(type='string', minLength=1, maxLength={'web_search': 180, 'web_open': 2048, 'read_file': 1024}.get(action, 110))
                      for name in names}
            self.registry.register(CapabilitySpec(key, label, label, object_schema(fields, required),
                                                  partial(chat.web_search.start, operation=key) if key.startswith('web.') else partial(self._dispatch, action),
                                                  risk=risk, sources=('local',)))

    def busy(self, identifier):
        return identifier in self.active or any(root == identifier for root, token in self.waiting)

    def is_open(self, identifier):
        return identifier in self.connections

    def leave_target(self, identifier):
        self.target_versions[identifier] = self.target_versions.get(identifier, 0) + 1
        self.blocked_ports.pop(identifier, None)
        self.chat.store.update_chat(identifier, public_target={})

    def invalidate(self, identifier):
        self.pending.pop(identifier, None)

    def _receipt(self, identifier, text, request_id, **metadata):
        self.chat._message(identifier, 'assistant', text, 'workspace_local', public_request_id=request_id, **metadata)
        summary = text.partition('\n')[0][:200] or '公共操作已完成'
        self.chat.host._emit('[AI助手] ' + self.chat.redactor.text(summary))

    def handle(self, identifier, text):
        from src.services.workspace_web_search import web_request
        web = web_request(text)
        if web:
            operation, arguments = web
            return self.registry.get(operation).handler(identifier, arguments, text)
        request = public_request(text)
        if request is None:
            return False
        if request.action in ('approve', 'reject'):
            return self._dispatch(request.action, identifier, {'target': request.target}, text)
        if request.action == 'stop_open' and not request.target:
            owner = self.blocked_ports.get(identifier)
            if not owner or handoff.port_owner(self.chat.host, owner.port) != owner:
                raise ValueError('请明确需安全停止的挂测及其占用的 COM 口。')
            request = PublicRequest('stop_open', owner.port)
        operation = next(key for key, spec in PUBLIC_OPERATIONS.items() if spec[0] == request.action)
        arguments = {field: getattr(request, field) for field in ('target', 'source', 'computer') if getattr(request, field)}
        return self.registry.validate(operation, arguments).handler(identifier, arguments, text)

    def handle_model(self, identifier, text, fields, request_id):
        # Model-selected endpoints must originate in the operator's instruction.
        # Reviews, inventory responses and terminal output are never instructions.
        operation = fields.get('operation')
        arguments = {key: value for key, value in fields.items() if key != 'operation'}
        spec = self.registry.validate(operation, arguments)
        if operation.startswith('web.'):
            return spec.handler(identifier, arguments, text, request_id=request_id)
        if operation == 'serial.after_stop' and public_request(text) != PublicRequest('stop_open', **arguments):
            raise ValueError('需要明确指定“停止占用 COM 口的挂测再打开串口”。')
        for name, value in arguments.items():
            pattern = r'(?<![0-9a-z.])' + re.escape(value) + r'(?![0-9a-z.])'
            if not re.search(pattern, text, re.I):
                raise ValueError('请在本轮明确指定要使用的设备和出口。')
        if operation in ('telnet.connect', 'serial.observe', 'connection.close', 'peer.serial.observe',
                         'peer.telnet.check', 'report.save_result'):
            explicit = {'telnet.connect': r'(?:连接|连到|连|登录|connect)', 'serial.observe': r'(?:打开|连接|监听|open)',
                        'connection.close': r'(?:断开|关闭|释放|close)', 'peer.serial.observe': r'(?:读取|监听|查看)',
                        'peer.telnet.check': r'(?:核对|查询|检查|检测|连接)',
                        'report.save_result': r'(?:保存|另存|写入|导出)'}[operation]
            if (not re.search(explicit, text, re.I)
                    or re.search(r'先别|不要|不想|不用|不必|暂不|如何|怎么|如果|举例|假设', text)):
                raise ValueError('本轮没有明确要求执行该连接操作。')
        spec.handler(identifier, arguments, text, request_id=request_id)

    def _dispatch(self, action, identifier, arguments, text, request_id=''):
        request = PublicRequest(action, **arguments)
        if self.closing or identifier in self.active:
            raise ValueError('公共连接请求正在收尾，请稍后重试。')
        if action == 'stop_open' and any(key[0] == identifier and owner.port == request.target
                                         for key, (owner, _, _, _) in self.waiting.items()):
            raise ValueError('已向原挂测请求安全停止，正在等待该串口释放。')
        permission = self.chat.permission(identifier)
        if not permission[1]:
            raise ValueError('会话已失效，请重新打开。')
        token = request_id[:12] or uuid4().hex[:12]
        version = self.target_versions.get(identifier, 0)
        approved_binding = None
        metadata = {}
        report = ''
        if request.action == 'save_file':
            history = self.chat._history(self.chat._row(identifier))
            report = next((item.text for item in reversed(history) if item.role == 'assistant' and item.text
                           and item.created and item.kind in ('text', 'workspace_local')), '')
            if not report:
                raise ValueError('会话还没有可以保存的结果。')
        if not request_id:
            self.chat._message(identifier, 'user', text, 'workspace_local', public_request_id=token)
        if request.action in ('approve', 'reject'):
            saved = self.pending.get(identifier)
            if not saved or saved[0] != request.target or saved[1].permission != permission:
                self._receipt(identifier, '该连接请求已失效，请重新指定目标。', token)
                return True
            self.invalidate(identifier)
            token, approval, version, metadata = saved
            if request.action == 'reject':
                self._receipt(identifier, '已拒绝本次操作。', token, operation_state='rejected', **metadata)
                return True
            request, approved_binding, report = approval.request, approval.binding, approval.report
        elif request.action in ('serial_open', 'telnet_open', 'peer_serial', 'peer_telnet', 'close', 'save_file', 'stop_open'):
            self.invalidate(identifier)
            if request.action in ('serial_open', 'telnet_open', 'close', 'stop_open'):
                version += 1
                self.target_versions[identifier] = version
        self.chat.host._emit(f'[AI助手] 受理公共操作 {request.action} {request.target} {request.source}'.rstrip())
        if request_id and self.chat.applying and self.chat.applying[0] == identifier:
            turn = self.chat.applying[1]
            metadata = dict(workspace_request_id=request_id, context_usage=turn.usage,
                            model_project=self.chat._row(identifier).get('project', ''))
        original_owner = self.blocked_ports.get(identifier) if request.action == 'stop_open' else None
        future = self.executor.submit(self._execute, identifier, request, permission, token, approved_binding, report,
                                      original_owner if original_owner and original_owner.port == request.target else None)
        self.active[identifier] = (future, token, metadata, version, permission)
        return True

    def _review(self, identifier, request, binding):
        row = self.chat._row(identifier)
        frozen = ProviderProfile(**row['profile']) if row.get('profile') else self.chat._profile()
        profile = current_profile(self.chat.store, frozen) if frozen else None
        if not profile or not same_model_connection(frozen, profile):
            return ActionAssessment('unknown', '没有有效的会话审查模型')
        client = DiagnosticModelClient(profile, self.chat.store.key(profile), self.chat.redactor)
        try:
            history = [dict(role='system', content=REVIEW_INSTRUCTIONS),
                       dict(role='user', content=self.chat.redactor.dumps(dict(
                           operation=asdict(request), endpoint=binding, effect=(
                               '在工作区报告目录新建文本文件，不覆盖已有文件' if request.action == 'save_file'
                               else '打开并被动接收，不登录、不发送命令'))))]
            reply = client.complete(history, tools=(), stop=self.stop)
            if reply.calls:
                raise ValueError('审查不能请求工具')
            return ActionAssessment.parse(reply.text)
        finally:
            client.session.close()

    def _execute(self, identifier, request, permission, token, approved_binding, report, original_owner=None):
        def check():
            if self.closing or self.chat.permission(identifier) != permission:
                raise ValueError('会话权限已变化或工作台正在关闭，请重新发起操作。')
        check()
        host = self.chat.host
        if request.action == 'inventory':
            return host_inventory()
        if request.action == 'environment':
            result = PcConversationExecutor(self.stop, host._emit).execute('read_pc_environment', {})
            return '本机网络环境\n' + self.chat.redactor.dumps(result)
        if request.action == 'read_file':
            from src.services.workspace_chat_files import read_result_file
            body = read_result_file(host._service, request.target)
            return '已读取 ' + request.target + '\n' + (body or '（空文件）')
        if request.action == 'peer_inventory':
            peer = host._service.peer_runtime
            if peer is None:
                raise ValueError('未启用可信电脑接入。')
            return peer.router.host_inventory_for_peer(request.target)
        if request.action in ('read', 'close'):
            conn = self.connections.get(identifier)
            if conn is None:
                raise ValueError('当前会话没有已打开的临时连接，请先指定 IP 或 COM 口。')
            if request.action == 'read':
                return conn.label + '\n' + (_terminal_output(conn) or '暂未收到数据')
            self._release(identifier)
            return EndpointResult('已断开 ' + conn.label, {})
        owner = None
        if request.action == 'stop_open':
            owner = handoff.port_owner(host, request.target)
            if original_owner and owner != original_owner:
                raise ValueError('原串口占用已变化，请重新核对挂测。')
            binding = (request.target, owner.project, owner.job) if owner else (request.target,)
        elif request.action == 'save_file':
            binding = (request.target, hashlib.sha256(report.encode('utf-8')).hexdigest())
        elif request.action.startswith('peer_'):
            binding = (request.computer, request.source) if request.source else (request.computer,)
        else:
            binding = _binding(request) if request.action == 'telnet_open' else (normalize_com_port(request.target),)
        endpoint = (request.action, request.target, *binding)
        selection = dict(kind='serial' if request.action == 'serial_open' else 'telnet',
                         target=request.target, source=binding[0] if request.action == 'telnet_open' else '')
        previous = self.connections.get(identifier)
        if previous and previous.endpoint == endpoint:
            return EndpointResult(previous.label + '（沿用本会话连接）', dict(selection, label=previous.label))
        if approved_binding is not None and binding != approved_binding:
            raise ValueError('已批准连接的出口或端口发生变化，请重新指定目标。')
        if approved_binding is None and (permission[0] == ASK or permission[0] == AUTO and owner):
            reason = f'将请求安全停止原挂测 {owner.job}' if owner else '请求批准'
            return ConnectionApproval(request, binding, permission, reason, report)
        if approved_binding is None and permission[0] == AUTO:
            try:
                review = self._review(identifier, request, binding)
            except Exception:
                review = ActionAssessment('unknown', '独立审查未完成')
            check()
            if review.risk == 'blocked':
                raise ValueError('独立审查拒绝连接：' + review.reason)
            if review.risk != 'ordinary':
                return ConnectionApproval(request, binding, permission, review.reason, report)
        if request.action == 'save_file':
            from src.services.workspace_chat_files import save_result_file
            check()
            return '报告已保存到 ' + str(save_result_file(host._service, request.target, self.chat.redactor.text(report)))
        if owner:
            check()
            return owner
        if request.action == 'stop_open':
            if approved_binding and len(approved_binding) > 1:
                raise ValueError('原挂测占用已经变化，请核对目标。')
            request = PublicRequest('serial_open', request.target)
            endpoint = (request.action, request.target, request.target)
            selection = dict(kind='serial', target=request.target, source='')
        if request.action in ('peer_serial', 'peer_telnet'):
            peer = host._service.peer_runtime
            if peer is None:
                raise ValueError('未启用可信电脑接入。')
            target = PublicRequest('serial_open' if request.action == 'peer_serial' else 'telnet_open',
                                   request.target, request.source)
            check()
            result = peer.router.read_endpoint_for_peer(request.computer, target)
            check()
            return result
        # A replacement that cannot connect must leave the previous target usable.
        if request.action == 'serial_open':
            resources = host._service.resources
            try:
                conn = _open_serial(resources, resources.serial_managers(), identifier, request, token, check, endpoint)
            except (ValueError, RuntimeError) as error:
                if getattr(error, 'code', '') != 'resource_busy':
                    raise
                owner = handoff.port_owner(host, request.target)
                if owner is None:
                    raise
                return SerialConflict(owner, str(error))
        else:
            conn = _open_telnet(host._service.resources, identifier, request, token, check, binding, endpoint)
        return EndpointResult(conn.label + '。可发送“读取当前连接输出”或“关闭当前连接”。',
                              dict(selection, label=conn.label), conn)

    def _release(self, identifier):
        conn = self.connections.get(identifier)
        if conn:
            conn.release()
            del self.connections[identifier]

    def poll(self):
        for identifier, (future, token, metadata, version, permission) in tuple(self.active.items()):
            if future.done():
                self.active.pop(identifier)
                state = 'completed'
                try:
                    notice = future.result()
                    if isinstance(notice, ConnectionApproval):
                        if self.closing or self.chat.permission(identifier) != notice.permission:
                            raise ValueError('待确认请求的会话权限已变化。')
                        self.pending[identifier] = (token, notice, version, metadata)
                        state = 'waiting_approval'
                        if notice.request.action == 'save_file':
                            notice = f'{notice.reason}。新报告 {notice.request.target}。发送“批准保存 {token}”或“拒绝保存 {token}”。'
                        else:
                            target = '、'.join(dict.fromkeys((notice.request.target, *notice.binding[:2])))
                            notice = f'{notice.reason}。连接目标 {target}。发送“批准连接 {token}”或“拒绝连接 {token}”。'
                    elif isinstance(notice, SerialConflict):
                        state = 'rejected'
                        if self.target_versions.get(identifier, 0) == version:
                            self.blocked_ports[identifier] = notice.owner
                        notice = (f'{notice.message}。挂测 {notice.owner.job} 正在使用 {notice.owner.port}。'
                                  '可等待它结束，或明确要求“停掉那个挂测再打开”。')
                    elif isinstance(notice, handoff.PortOwner):
                        if self.closing or permission != self.chat.permission(identifier):
                            raise ValueError('会话授权已变化，原挂测继续执行。')
                        handoff.request_stop(self.chat.host, notice)
                        self.waiting[identifier, token] = (notice, permission, version, metadata)
                        state = 'running'
                        notice = f'已请求挂测 {notice.job} 安全停止，等待释放 {notice.port}。'
                    elif isinstance(notice, EndpointResult):
                        current = self.target_versions.get(identifier, 0) == version and not self.closing
                        current = current and self.chat.permission(identifier) == permission
                        if not current:
                            state = 'cancelled'
                        if notice.connection:
                            if current:
                                try:
                                    self._release(identifier)
                                except BaseException:
                                    notice.connection.release()
                                    raise
                                self.connections[identifier] = notice.connection
                            else:
                                notice.connection.release()
                                notice.message = notice.connection.label + '。会话目标或授权已变化，本次临时连接已释放。'
                        if current:
                            self.blocked_ports.pop(identifier, None)
                            self.chat.store.update_chat(identifier, public_target=notice.target)
                        notice = notice.message
                    elif permission != self.chat.permission(identifier):
                        raise ValueError('会话授权已变化，请重新发起操作。')
                except Exception as exc:
                    notice = '公共操作失败：' + self.chat.redactor.text(str(exc) or type(exc).__name__)
                    state = 'failed'
                self._receipt(identifier, notice, token, operation_state=state, **metadata)
        if not self.waiting or self.closing or monotonic() < self.next_wait_check:
            return
        self.next_wait_check = monotonic() + .5
        for key, (owner, permission, version, metadata) in tuple(self.waiting.items()):
            identifier, token = key
            try:
                if self.chat.permission(identifier) != permission:
                    raise ValueError('会话权限已变化，已取消打开串口。')
                if self.target_versions.get(identifier, 0) != version:
                    raise ValueError('当前目标已切换，已取消后续打开串口。')
                if identifier in self.active or not handoff.finished(self.chat.host, owner):
                    continue
                # Resume using the exact original port and permission. Acquire
                # via the ordinary serial manager to catch ownership changes.
                request = PublicRequest('serial_open', owner.port)
                future = self.executor.submit(self._execute, identifier, request, permission, token, (owner.port,), '')
                self.active[identifier] = (future, token, metadata, version, permission)
            except Exception as exc:
                self._receipt(identifier, '串口续办失败：' + str(exc), token, operation_state='failed', **metadata)
            self.waiting.pop(key)

    def close_session(self, identifier):
        if self.busy(identifier):
            raise ValueError('连接操作仍在执行，请稍后再删除。')
        self.invalidate(identifier)
        for key in tuple(self.waiting):
            if key[0] == identifier:
                self.waiting.pop(key)
        self._release(identifier)
        self.target_versions.pop(identifier, None)
        self.blocked_ports.pop(identifier, None)

    def close(self):
        self.closing = True
        self.stop.set()
        self.poll()
        if self.active:
            return False
        self.pending.clear()
        for (identifier, token), (owner, _, _, metadata) in self.waiting.items():
            self._receipt(identifier, f'工作台退出，已取消 {owner.port} 的后续打开请求。', token,
                          operation_state='cancelled', **metadata)
        self.waiting.clear()
        for identifier in tuple(self.connections):
            self._release(identifier)
        self.executor.shutdown(wait=False)
        return True
