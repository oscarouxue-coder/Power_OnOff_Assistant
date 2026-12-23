"""Execution of a native, local conversation turn against one project."""
from dataclasses import dataclass, replace
from functools import partial
import json
import re
from threading import RLock, local

from src.models.ai_permissions import PERMISSION_LABELS
from src.models.ai_session_scope import DUT_PREFIX, DUT_REFERENCE, source_identity
from src.models.capabilities import CapabilityError, fingerprint
from src.services.ai_capability_adapter import AiCapabilityAdapter, FAST_CAPABILITIES, capability_tools
from src.services.ai_chat_targets import thread_id
from src.services.ai_pc_conversation import PcConversationExecutor
from src.services.chat_business_catalog import routed_products
from src.services.qt_version_chat_receipts import version_submission
from src.utils.ai_redaction import scrub_device_credentials


_TARGET_LIST = rf'{DUT_PREFIX}\s*\d+(?:\s*[、，,与和及]\s*{DUT_PREFIX}\s*\d+)*'
_TARGET_REQUEST = re.compile(
    rf'^(?:请|帮我|麻烦|现在|接下来|再|给|对|将|把|在|通过|使用|用|Telnet|串口|直接|打开|连接到|连接|登录|选择|切换到|查看|读取|检查|查询|监控|分析|启动|停止|测一下|\s)*'
    rf'(?P<targets>{_TARGET_LIST})(?![a-z0-9_])', re.I)
_TELNET_REQUEST = re.compile(r'(?:通过|使用|用|指定)\s*telnet|telnet\s*(?:登录|登陆|连|到|DUT|CH|样机|光猫|通道)|(?:登录|连接)\s*telnet', re.I)
_QUERY_LEAD = re.compile(
    r'^(?:可以\s*)?(?:(?:请|帮我|麻烦|给我)\s*)*(?:再|继续)?\s*'
    r'(?:(?P<once>这次|本次|本条|本轮|这一轮)\s*(?:只|仅)\s*)?'
    r'(?P<verb>查询|查看|核对|读取|检查|排查|分析|查|看|读)(?:一下)?\s*')


_BEFORE_DUT = rf'\s*(?:中|内|里)?\s*的?\s*(?=(?i:{DUT_PREFIX})\s*\d)'
_QUOTED_PROJECT = re.compile(r'(?:项目\s*)?《([^《》\r\n]+)》\s*(?:项目)?' + _BEFORE_DUT)
_LABELED_PROJECT = re.compile(r'([^《》\r\n、，,。！？]+?)项目' + _BEFORE_DUT)


@dataclass(frozen=True)
class ProjectDutQuestion:
    text: str
    temporary: bool = False
    project_name: str = ''


def project_dut_question(text, project_names):
    """Read only the project and DUT operands following an operator's query verb."""
    # A workbench heading is a one-turn target, not a change to the chat selection.
    incident = re.match(r'^请只读分析当前项目的\s*(DUT\s*\d+)(?=\s*(?:·|。|，|$))', text, re.I)
    if incident:
        return ProjectDutQuestion('分析' + text[incident.start(1):], temporary=True)
    # A separate identity statement supplies context for this query, not a second DUT operation.
    from src.services.chat_version_settings import source_reference
    parts = re.split(r'[，,。；;\n]', text, maxsplit=1)
    if (len(parts) == 2 and '版本' in parts[0] and source_reference(parts[1])
            and re.fullmatch(r'(?:这台(?:设备|样机)?|它|两台设备|两台样机)?\s*(?:跟|和|与)?\s*'
                             r'《[^》\n]+》\s*(?:的\s*)?DUT\s*\d+\s*(?:实际|确实)?(?:是|为)同一台(?:样机|设备)?[。！! ]*',
                             parts[1].strip(), re.I)):
        text = parts[0].strip()
    lead = _QUERY_LEAD.match(text)
    if not lead:
        return ProjectDutQuestion(text)
    operand = text[lead.end():]
    qualifier = _QUOTED_PROJECT.match(operand)
    project_name = ''
    if qualifier:
        project_name = qualifier[1]
    else:
        for name in sorted({n for n in project_names if n and n in operand}, key=len, reverse=True):
            marker = r'(?=项目|[中内里]?的)' if re.fullmatch(DUT_REFERENCE, name, re.I) else ''
            qualifier = re.match(rf'(?:项目\s*)?{re.escape(name)}\s*' + marker + r'(?:项目)?' + _BEFORE_DUT, operand)
            if qualifier:
                project_name = name
                break
        if not qualifier and not re.match(DUT_REFERENCE, operand, re.I):
            qualifier = _LABELED_PROJECT.match(operand)
            if qualifier:
                project_name = qualifier[1].strip()
    if qualifier:
        operand = operand[qualifier.end():]
    if not re.match(rf'{DUT_PREFIX}\s*\d', operand, re.I):
        return ProjectDutQuestion(text)
    # Use this form only for local recognition. History and model input keep the operator's words.
    verb = {'看': '查看', '读': '读取'}.get(lead['verb'], lead['verb'])
    return ProjectDutQuestion(verb + operand, bool(lead['once']), project_name)


def requested_project_duts(text):
    value = re.sub(r'^(?:这次|本次|本条)\s*只(?:查询|检查|排查|查)\s*', '', text.strip())
    match = _TARGET_REQUEST.match(value)
    return tuple(int(n) for n in re.findall(DUT_REFERENCE, match['targets'], re.I)) if match else ()


@dataclass(frozen=True)
class GlobalProjectTurn:
    root: str
    mode: str
    revision: str
    run: str
    targets: tuple
    telnet_requested: bool
    fixed: tuple = ()
    other_projects: tuple = ()
    read_scope: str = ''
    version_intent: object = None


class GlobalProjectAccess:
    def __init__(self, conversation):
        self.chat = conversation
        self.bindings = {}
        self.turns = {}
        self.next_history = {}
        self.version_watch = {}
        self.version_progress = {}
        self.lock = RLock()
        self.worker = local()

    def bind(self, session, root, provider):
        if (not root or not callable(provider) or session.get('batch_parent') or
                source_identity(session.get('source')) != source_identity(None) or
                (session.get('profile') or {}).get('protocol') == 'zcode'):
            raise ValueError('全局项目执行仅接受本机原生会话')
        with self.lock:
            key = thread_id(session)
            current = self.bindings.get(key)
            if current and current[0] != root:
                raise ValueError('项目执行记录已有所属会话')
            self.bindings[key] = (root, provider)

    def permission(self, session):
        if (source_identity(session.get('source')) != source_identity(None)
                or (session.get('profile') or {}).get('protocol') == 'zcode'):
            return None
        with self.lock:
            bound = self.bindings.get(thread_id(session))
        if bound:
            mode, revision = bound[1]()
            if mode not in PERMISSION_LABELS or not isinstance(revision, str):
                raise ValueError('全局会话权限已失效')
            return bound[0], mode, revision
        return None

    def freeze(self, session, targets, request, *, fixed=(), read_scope='', origin=None, version_intent=None):
        source = origin or session
        root, mode, revision = self.permission(source)
        if not revision:
            raise ValueError('全局会话授权已撤回')
        with self.lock:
            expected, history = self.next_history.pop(thread_id(source), ('', ()))
            if expected and expected != request:
                history = ()
            self.turns[session['id']] = GlobalProjectTurn(root, mode, revision, self.chat.context.run_id, tuple(targets),
                                                         bool(_TELNET_REQUEST.search(request)), fixed, history, read_scope, version_intent)

    def read_scope(self, identifier):
        # Revocation must not turn a restricted request into a general project request.
        with self.lock:
            turn = self.turns.get(identifier)
            return turn.read_scope if turn else ''

    def set_history(self, session, messages, *, request_text=''):
        if not self.permission(session):
            raise ValueError('历史上下文需要本机关联的全局会话')
        if (not isinstance(messages, tuple) or len(messages) > 24 or
                any(not isinstance(item, tuple) or len(item) != 2 or item[0] not in ('user', 'assistant')
                    or not isinstance(item[1], str) for item in messages) or
                sum(len(text) for _, text in messages) > 12288):
            raise ValueError('其他项目的历史消息超出本轮范围')
        with self.lock:
            self.next_history[thread_id(session)] = (request_text, tuple(
                (role, self.chat.redactor.text(text)) for role, text in messages))

    def valid(self, session):
        with self.lock:
            turn = self.turns.get(session['id'])
        if turn is None:
            return None
        if ((turn.root, turn.mode, turn.revision) != self.permission(session)
                or turn.run != self.chat.context.run_id or self.chat.shutdown.is_set()
                or self.chat.execution.closing or self.chat.execution.workspace_close_requested()
                or self.chat.execution.workspace.maintenance.active
                or not all(self.chat.target_current(t) for t in turn.targets)):
            return None
        return turn


class GlobalProjectCapabilities(AiCapabilityAdapter):
    """Only product operations with a registered local handler can be dispatched."""
    global_project = True

    def for_model(self, identifier, value):
        access = self.owner.global_access
        with access.lock:
            turn = access.turns.get(identifier)
        credentials = [dict(username=t.username, password=t.password) for t in turn.targets] if turn else []
        return scrub_device_credentials(dict(credentials=credentials, material=value), self.owner.redactor)['material']

    def fixed_request(self, session, stop, profile, key):
        identifier = session['id']
        access = self.owner.global_access
        with access.lock:
            turn = access.turns.get(identifier)
        if not turn or not turn.fixed:
            return False
        operation, arguments = turn.fixed
        executor = PcConversationExecutor(stop, self.owner.emit)
        try:
            self.execute(identifier, 'execute_capability', dict(capability_id=operation, arguments=arguments),
                         stop, executor, lambda action: self.owner._review_action(identifier, action, profile, key, stop),
                         fixed_reply=True)
        finally:
            executor.close()
        self.owner.store.update_chat(identifier, status='可继续')
        return True

    def configure_executor(self, identifier, executor):
        turn = self.owner.global_access.valid(self.owner.store.chat(identifier))
        if turn and turn.telnet_requested and hasattr(executor, 'transport_factory'):
            executor.telnet_requested = True
            executor.transport_factory = partial(executor.transport_factory, telnet_only=True)

    def history(self, session):
        root = thread_id(session)
        with self.owner.store.lock:
            rows = self.owner.store.db.execute(
                """SELECT g.payload FROM chat_groups g JOIN chat_sessions s ON s.id=g.session_id
                   WHERE (s.id=? OR json_extract(s.payload,'$.thread_root')=?)
                   AND COALESCE(json_extract(s.payload,'$.batch_parent'),'')='' ORDER BY g.id DESC LIMIT 100""",
                (root, root))
            groups, length = [], 0
            for payload, in rows:
                length += len(payload)
                if length > 2 * 1024 * 1024:
                    break
                groups.append(json.loads(payload))
        return list(reversed(groups))

    def _products(self):
        # Power launches use the workspace's saved-plan preview and content-bound admission.
        # Freeform command configuration stays in its existing operator editing flow.
        return {s.capability_id for s, _ in routed_products(self.service.registry)
                if s.capability_id not in ('aging.start', 'configuration.telnet.patch', 'configuration.order.patch')}

    def authority(self, identifier, operation_id='query', approved=False):
        turn = self.owner.global_access.valid(self.owner.store.chat(identifier))
        if not turn or turn.read_scope:
            raise CapabilityError('authorization_changed', '操作前会话授权、取证范围、目标或项目状态已变化')
        authority = super().authority(identifier, operation_id, approved)
        return replace(authority, principal=fingerprint(('local', turn.root, self.service.project_context.identity.project_id)),
                       channels=tuple(t.channel for t in turn.targets),
                       target_endpoints=tuple((t.channel, t.bind_ip, t.host, t.telnet_port) for t in turn.targets))

    def tools_for(self, identifier, text):
        products = self._products()
        return [t for t in capability_tools(self.service, text) if t['name'] not in FAST_CAPABILITIES
                or FAST_CAPABILITIES[t['name']][0] in products]

    def execute(self, identifier, name, params, stop, executor, review, *, fixed_reply=False):
        products = self._products()
        operation = FAST_CAPABILITIES[name][0] if name in FAST_CAPABILITIES else params.get('capability_id')
        if operation and operation not in products:
            raise CapabilityError('source_forbidden', '此操作没有供全局会话调用的本机业务接口')
        with self.owner.global_access.lock:
            turn = self.owner.global_access.turns.get(identifier)
        if turn and turn.version_intent:
            intent = turn.version_intent
            if (operation != 'device.version'
                    or tuple(params.get('arguments', params).get('channel_ids', ())) != intent.channels):
                raise CapabilityError('target_out_of_scope', '本次只允许核对原版本任务范围。')
        result = super().execute(identifier, name, params, stop, executor, review)
        if name == 'list_capabilities':
            result['capabilities'] = [row for row in result['capabilities'] if row['capability_id'] in products]
        if fixed_reply:
            # Publish admission before a fast job becomes visible to the completion poll.
            safe = self.for_model(identifier, result)
            reply = (version_submission(safe, params['arguments']['channel_ids']) if operation == 'device.version'
                     else self.owner.redactor.dumps(safe))
            self.owner.message(identifier, 'assistant', reply, 'business_feedback')
        if operation and result.get('job_id'):
            with self.owner.store.lock:
                session = self.owner.store.chat(identifier)
                jobs = dict(session.get('qt_operator_jobs', {}))
                jobs[result['job_id']] = '查询版本' if operation == 'device.version' else self.service.registry.get(operation).name
                channels = list(params.get('arguments', params).get('channel_ids', ()))
                extra = {}
                if operation == 'device.version' and turn:
                    from src.services.qt_version_tasks import admitted
                    extra['version_task'] = admitted(self.owner, session, turn, result['job_id'], channels)
                self.owner.store.update_chat(identifier, qt_operator_jobs=jobs, qt_global_job_root=turn.root,
                    last_product_job=dict(job=result['job_id'], capability=operation, channels=channels), **extra)
        return result
