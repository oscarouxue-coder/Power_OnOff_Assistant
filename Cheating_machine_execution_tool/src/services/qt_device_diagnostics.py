"""Project-local Qt diagnostic scope, tool selection and monitor policy."""
from dataclasses import asdict
from functools import partial
from time import monotonic
from uuid import uuid4

from src.models.ai_session_scope import dut_labels
from line_check_assistant.config_store import ChannelConfigStore
from src.core.ai_network_probe import probe_connectivity
from src.core.serial_inventory import normalize_com_port
from src.models.ai_diagnostics import DebugTriggerPolicy, MONITOR_FEATURES
from src.models.project_review import ReviewRequired
from src.models.ai_permissions import ASK, AUTO, FULL, PERMISSION_LABELS
from src.models.capabilities import CapabilityAuthority, CapabilityError, CapabilitySpec, object_schema
from src.services.ai_batch_service import BatchSharedFailure
from src.models.serial_models import SerialSettings
from src.services.ai_debug_service import DiagnosticToolExecutor
from src.services.ai_monitor_service import AiMonitorService
from src.services.ai_permission_service import AiPermissionService
from src.services.ai_store import current_profile, profile_fingerprint, same_model_connection
from src.services.project_diagnostic_transport import ProjectDiagnosticTransport
from src.services.line_check_resources import diagnostic_resource_keys


DIAGNOSTIC_TOOLS = frozenset(('ask_user', 'read_test_evidence', 'read_pc_environment',
    'read_network_state', 'read_serial_log', 'read_dut_state', 'probe_connectivity'))
CONFIGURE = 'diagnostics.qt.configure'
SERIAL_SYSTEM_TOOL = dict(name='read_serial_system', description='通过当前已授权通道的串口读取固定系统版本及运行时间；仅在串口空闲时登录。',
                          parameters=dict(type='object', properties={}, additionalProperties=False))
TELNET_CONNECT_TOOL = dict(name='connect_dut_telnet', description='通过选定样机的已配置网卡和凭据建立 Telnet 登录，仅在本轮复用。',
                           parameters=dict(type='object', properties={}, additionalProperties=False))


class QtDiagnosticToolExecutor(DiagnosticToolExecutor):
    def execute(self, name, arguments, deep=False):
        if name == TELNET_CONNECT_TOOL['name']:
            if arguments != {}:
                raise ValueError('项目 Telnet 连接使用本轮已有的目标配置')
            if self.transport is not None and self.transport.kind != 'Telnet':
                raise ValueError('当前设备连接使用串口，请重新请求 Telnet 连接')
            if self.transport is None and any(
                    (r.get('channel'), r.get('host'), r.get('port')) ==
                    (self.target.channel, self.target.host, self.target.port) for _, r in self.store.pending_recovery()):
                raise ValueError('目标有待核实的临时诊断操作，请先办理恢复再连接')
            self.transport_factory = partial(self.transport_factory, telnet_only=True)
            connection = self._connection()
            return dict(state='connected', transport=connection.kind, channel=self.target.channel,
                        source_ip=self.target.bind_ip, host=self.target.host, port=self.target.telnet_port)
        if name != SERIAL_SYSTEM_TOOL['name']:
            return super().execute(name, arguments, deep)
        if arguments != {}:
            raise ValueError('固定串口系统查询不接受命令或目标参数')
        if getattr(self, 'telnet_requested', False):
            raise ValueError('本轮明确指定 Telnet，串口主动查询未执行')
        if self.transport is not None and self.transport.kind != '串口':
            raise ValueError('本轮正在使用其他连接，请另起一轮明确使用串口。')
        original = self.transport_factory
        try:
            self.transport_factory = partial(original, serial_only=True)
            return super().execute('read_dut_state', {'category': 'system'}, deep)
        finally:
            self.transport_factory = original


class QtDiagnosticMonitor(AiMonitorService):
    goal_directed = True

    def __init__(self, diagnostic, selected_profile):
        super().__init__(diagnostic)
        self.selected_profile = selected_profile

    def refresh_selection(self):
        with self.lock:
            profile = self.selected_profile()
            model = profile.model if profile else ''
            if not self.diagnostic.trigger.enabled:
                self.pause_reason, self.selected_model = '', model
                return None
            reason = ''
            if not profile or not profile.model:
                reason = '请在 AI 模型连接保存并选择模型'
            elif profile.capability != '可自动诊断' or profile.tested_fingerprint != profile_fingerprint(profile):
                reason = profile.model + ' 尚未通过工具能力验证'
            if (reason, model) != (self.pause_reason, self.selected_model):
                self.pause_reason, self.selected_model = reason, model
                self.emit(('新异常暂停自动诊断：' + reason) if reason else '新异常将使用全局模型 ' + model)
            return profile if not reason else None

    def active_on_channel(self, channel):
        with self.lock:
            return any(self.get(key)['target']['channel'] == channel and self.collection_status(key)['enabled']
                       for key in self.running)

    def _require_live_event(self, identifier):
        report_id = self.get(identifier)['report_id']
        incident = self.store.report(report_id).get('incident')
        reason = self.diagnostic.retained_reason(report_id)
        if reason or not self.diagnostic.run_active or (incident and incident.get('recovered')):
            raise ValueError((reason or '事件随后已恢复或批次已结束') + '，继续分析留存材料')

    def execute(self, identifier, name, arguments, stop, executor):
        self._require_live_event(identifier)  # Network/PC queries do not pass through action review.
        return super().execute(identifier, name, arguments, stop, executor)

    def before_dispatch(self, identifier, name, target, stop):
        super().before_dispatch(identifier, name, target, stop)
        self._require_live_event(identifier)

    def admission_profile(self):
        profile = self.refresh_selection()
        if profile is None:
            raise ValueError(self.pause_reason or '监控已关闭')
        return profile

    def pending(self):
        with self.lock:
            running = tuple(self.running.items())
        for identifier, stop in running:
            if not stop.is_set() and self.collection_status(identifier)['enabled']:
                action = next(iter(self.store.actions(identifier, ('waiting_approval',))), None)
                if action:
                    return action
        return None

    def start(self, job, stop, executor):
        identifier = super().start(job, stop, executor)
        try:
            state = self.collection_status(identifier)
            if not state['enabled']:
                raise ValueError(state['reason'])
            return identifier
        except BaseException:
            self.finish(identifier)
            raise

    def runtime(self, identifier):
        state = super().runtime(identifier)
        state.update(goal='读取指定通道异常的诊断证据并报告结果',
                     approval='仅开放预定义诊断查询，首次登录沿用本次监控权限')
        return state

    def tools(self):
        return [tool for tool in super().tools() if tool['name'] in DIAGNOSTIC_TOOLS]


class QtDevicePermissions(AiPermissionService):
    """Use the operator's project selection for locally bound DUT turns only."""

    def project_access(self, session):
        if session.get('batch_parent'):
            session = self.store.chat(session['batch_parent'])
        if self.owner.local_mode(session) in ('channel', 'batch', 'business'):
            return self.owner.access
        return None

    def _binding(self, session):
        binding = super()._binding(session)
        access = self.project_access(session)
        return binding + access.permission_revision if access else binding

    def activate(self, identifier):
        session = self.store.chat(identifier)
        global_access = getattr(self.owner, 'global_access', None)
        if global_access and global_access.permission(session):
            return
        access = self.project_access(session)
        if access:
            if not access.permission_revision or not self.owner.collection_status(identifier)['enabled']:
                return
            with self.owner.lock:
                if identifier in self.owner.running or identifier in self.owner.executors:
                    return
                mode = access.permission_mode
                if session.get('permission_mode') != mode:
                    self.forget(identifier)
                    self.store.update_chat(identifier, permission_mode=mode)
        super().activate(identifier)

    def status(self, identifier):
        global_access = getattr(self.owner, 'global_access', None)
        session = self.store.chat(identifier)
        bound = global_access.permission(session) if global_access else None
        if bound:
            _, mode, revision = bound
            enabled = self.owner.collection_status(identifier)['enabled']
            return dict(mode=mode, preferred_mode=mode, label=PERMISSION_LABELS[mode], enabled=enabled,
                        grant_id=revision if enabled and mode == FULL else '')
        status = super().status(identifier)
        access = self.project_access(self.store.chat(identifier))
        if access:
            preferred = access.permission_mode
            if not access.permission_revision or not status['enabled']:
                mode = ASK
            elif preferred == FULL:
                mode = status['mode'] if status['grant_id'] else ASK
            else:
                mode = preferred
            status.update(mode=mode, preferred_mode=preferred, label=PERMISSION_LABELS[mode])
            if mode != FULL:
                status['grant_id'] = ''
        return status


class QtDeviceDiagnostics:
    def __init__(self, execution, store):
        self.execution = execution
        self.store = store
        self.pending = None
        self.registered = False
        self.permission_revision = ''
        self.targets = ()
        self.profile = None
        self.engine = 'native'
        self.chat_engine = 'native'
        self.permission_mode = AUTO
        self.run_id = None
        self.tool_factory = partial(QtDiagnosticToolExecutor, transport_factory=partial(
            ProjectDiagnosticTransport, resources=execution.workspace.resources,
            project_context=execution.context, recovery_store=store, plan_resources=execution._plan_job_resources))

    def bind(self, chat):
        self.chat = chat
        chat.diagnostic.probe_connectivity = self.probe
        chat.diagnostic.target_current = chat.conversation.target_current
        chat.conversation.batch.host_busy = self.host_busy

    def _binding(self, engine=None):
        selected = engine or self.chat_engine
        profile = self.chat._profile() if selected == 'native' else self.chat._engine_profile(selected)
        return profile, self.chat.handoff.configured_targets(), self.chat.conversation.context.run_id

    def bound_profile(self, frozen):
        current = current_profile(self.store, frozen) if frozen else None
        if same_model_connection(current, frozen):
            return frozen
        return None

    def current_profile(self):
        if self.profile is not None:
            return self.bound_profile(self.profile)
        return self._binding(self.chat_engine)[0]

    def inactive_reason(self, target, *, current_target=None):
        if target not in self.targets:
            return '诊断授权已变化，请重新核对聊天诊断授权。'
        if self.profile != self.current_profile():
            return '诊断模型连接已变化，请重新核对聊天诊断授权。'
        if self.run_id != self.chat.conversation.context.run_id:
            return '项目批次已变化，请重新核对本批次的聊天诊断授权。'
        if not self.chat.conversation.target_current(current_target or target):
            return f'DUT{target.channel:02d} 映射已变化，请核对项目通道和聊天诊断授权。'
        return ''

    def active(self, target, *, current_target=None):
        return not self.inactive_reason(target, current_target=current_target)

    def host_busy(self):
        e = self.execution
        return (e.closed or e.closing or e.workspace_close_requested() or e.workspace.maintenance.active
                or e.editor_open or not e.idle or e.other_jobs_active())

    def busy(self, target):
        return bool(self.busy_reason(target))

    def busy_reason(self, target, *, operator_target=None):
        e = self.execution
        if e.closed or e.closing or e.workspace_close_requested():
            return '项目正在关闭，主动查询未执行'
        if e.workspace.maintenance.active:
            return '工作区正在维护，主动查询未执行'
        if e.editor_open:
            return '项目配置正在编辑，主动查询未执行'
        if target is None:
            return '当前会话没有有效设备目标'
        conversation = self.chat.conversation
        access = getattr(conversation, 'global_access', None)
        sid = getattr(access.worker, 'identifier', None) if access else None
        global_target = operator_target is not None and operator_target == target
        if sid:
            session = self.store.chat(sid)
            if access.permission(session):
                turn = access.valid(session)
                if not turn or target not in turn.targets:
                    return '当前会话权限或本次设备目标已变化'
                global_target = True
        try:
            keys = diagnostic_resource_keys(e.context, target)
            e.check_peer_resources(keys)
        except (CapabilityError, OSError, ValueError) as error:
            return str(error)
        reason = e.workspace.resources.block_reason_for(e.context.identity.project_id, keys)
        if reason:
            return reason
        if e.manager:
            state = e.manager.diagnostic_state(target.port)
            if state['control_owner'].startswith('qt-diagnostic:') and self.power_port_conflict(target):
                return '目标串口与程控电源映射冲突'
            if state['closing_in_program']:
                return '目标串口正在关闭，等待原会话收尾'
            if state['control_owner'] and not state['control_owner'].startswith('qt-diagnostic:'):
                return '目标串口存在独占控制操作，主动查询未执行'
        if not e.idle:
            session = e.resume.log_session(e.power_log_job)
            if not session or not e.has_only_power_tasks() or session.run_id != self.chat.diagnostic.run_id:
                return '当前项目存在活动业务，诊断准入保护未放行'
            with session.lock:
                if target.channel not in session.ready or target.channel in session.active_started:
                    return '目标通道正在执行挂测或尚未到达诊断安全点'
        # Monitoring may be armed before a new run. Its own bound run is
        # revalidated by AiMonitorService for each tool.
        monitor = self.chat.diagnostic
        monitored = (monitor.trigger.enabled and monitor.run_active and monitor.targets.get(target.channel) == target
                     and target.channel in monitor.trigger.policy.channels
                     and monitor.profile is not None
                     and (same_model_connection(monitor.profile, current_profile(self.store, monitor.profile))
                          or monitor.monitor.active_on_channel(target.channel))
                     and self.chat.conversation.target_current(target))
        return '' if global_target or monitored or self.active(target) else '目标或诊断授权已变化，主动查询未执行'

    def shared_busy(self, target):
        e = self.execution
        return not e.idle or self.busy(target) or e.workspace.resources.busy_for(e.context.identity.project_id, ('wifi:host',))

    def probe(self, target, settings, path, stop, emit, busy):
        e = self.execution
        if busy(target) or stop.is_set():
            raise ValueError('目标或共享资源正在使用，跳过 Ping')
        adapter = settings.get('wifi_wireless_card_name') if path == 'wireless' else target.vlan
        keys = ['adapter:' + adapter.casefold()] if adapter else []
        if path == 'wireless':
            keys.append('wifi:host')
        else:
            keys = diagnostic_resource_keys(e.context, target)
        owner = 'qt-diagnostic-ping:' + uuid4().hex
        try:
            keys, verify = e._plan_job_resources('diagnostic.ping', {}, keys)
            e.workspace.resources.acquire(owner, e.context.identity.project_id, e.context.identity.name, keys)
        except CapabilityError as error:
            if path == 'wireless':
                raise BatchSharedFailure('共享无线资源不可用：' + str(error)) from error
            raise
        try:
            if verify:
                verify()
            return probe_connectivity(target, settings, path, stop, emit, busy)
        finally:
            e.workspace.resources.release(owner)

    def power_port_conflict(self, target):
        store = ChannelConfigStore(self.execution.context.config_dir / 'network_card_ip.ini')
        if not store.has_independent_power_mapping():
            return normalize_com_port(target.port) == normalize_com_port(store.load_power_serial_port())
        return normalize_com_port(target.port) in {binding.port for binding in store.load_power_bindings()}

    def acquire_serial(self, target, stop):
        port = normalize_com_port(target.port)
        if not port or self.power_port_conflict(target):
            raise ValueError('目标串口无效或与程控电源串口冲突')
        if self.busy(target) or stop.is_set():
            raise ValueError('目标或串口已变化、被占用或已取消')
        owner = 'qt-diagnostic:' + uuid4().hex
        manager = self.execution.manager
        session = manager.acquire_control(owner, SerialSettings(port))
        def release():
            manager.release(owner, port, wait=True)
        try:
            invalid = self.busy(target) or stop.is_set()
        except BaseException:
            release()
            raise
        if invalid:
            release()
            raise ValueError('取得串口后目标已失效，本次跳过')
        return session, release, stop

    def view(self, *, chat_scope=False, requested_engine=None, session_profile=None):
        engine = requested_engine or (self.chat_engine if chat_scope else self.engine)

        if session_profile is not None:
            # An authorization request is pinned to one session and cannot switch engines.
            native = session_profile if engine == 'native' else None
            cli = session_profile if engine == 'zcode' else None
        else:
            native = self.chat._profile()
            try:
                cli = self.chat._engine_profile('zcode') if chat_scope else None
            except (OSError, ValueError, ReviewRequired):
                cli = None
        profile = cli if engine == 'zcode' else native
        targets = self.chat.handoff.configured_targets()
        run = self.chat.conversation.context.run_id
        token = uuid4().hex
        self.pending = (token, monotonic() + 300, native, targets, run, cli, chat_scope, session_profile)
        d = self.chat.diagnostic
        if not chat_scope:
            d.monitor.refresh_selection()
        policy = self.store.setting('trigger_policy', {}) or asdict(d.trigger.policy)
        policy.pop('threshold', None)  # 旧配置的连续异常次数已停用。
        return dict(token=token, engine=engine, chat_scope=chat_scope, zcode_model=cli.model if cli else '',
            native_model=native.model if native else '',
            model=profile.model if profile else '', provider=profile.base_url if profile else '',
            targets=[(t.channel, f'DUT{t.channel:02d} · {t.vlan} · {t.port} · {t.bind_ip} → {t.host}:{t.telnet_port}') for t in targets],
            policy=policy, active=([t.channel for t in targets if self.active(t)] if chat_scope else
                                  [t.channel for t in targets if d.trigger.enabled and
                                   t.channel in d.trigger.policy.channels and d.targets.get(t.channel) == t]),
            permission=self.permission_mode if chat_scope else d.monitor.mode, status=asdict(d.monitor_status()))

    def change_permission(self, revision, mode):
        if mode not in PERMISSION_LABELS or revision != self.permission_revision:
            raise ValueError('通道授权已变化，请刷新后重新选择权限')
        conversation = self.chat.conversation
        with conversation.lock:
            active_sessions = set(conversation.running) | set(conversation.executors)
        if self.chat._intent or any(conversation.permissions.project_access(self.store.chat(sid))
                                    for sid in active_sessions):
            raise ValueError('本地设备对话仍在处理，请停止本轮或等待结束后应用权限')
        view = self.view(chat_scope=True)
        if not revision or mode == FULL or mode == self.permission_mode:
            return dict(view, permission=mode)
        channels = tuple(target.channel for target in self.targets)
        if (not channels or set(view['active']) != set(channels)
                or not same_model_connection(self._binding(self.chat_engine)[0], self.profile)):
            return dict(view, permission=mode)
        policy = self.chat.diagnostic.trigger.policy
        self.confirm(view['token'], channels, policy.features, policy.cooldown, policy.keywords,
                     policy.error_codes, False, mode, self.chat_engine)
        return None

    def disable(self):
        self.pending = None
        self.chat.diagnostic.enable_monitor(False)
        if self.execution.terminal is not None:
            self.execution.terminal.set_diagnostic_receiver(None)
        self.chat.diagnostic.emit('[Ai助手] 已关闭本项目自动监控，聊天授权保持不变')

    @staticmethod
    def _serial_observer(receiver, targets):
        ports = {(t.vlan.casefold(), t.port.upper()): t for t in targets}
        def receive(vlan, event):
            with receiver.lock:
                target = ports.get((vlan.casefold(), event.port.upper()))
                if (target and receiver.trigger.enabled and target.channel in receiver.trigger.policy.channels
                        and receiver.targets.get(target.channel) == target):
                    receiver(vlan, event)
        return receive

    def confirm(self, token, channels, features, cooldown, keywords, codes, monitor, permission, engine='native'):
        registry = self.execution.instance_registry()
        if not self.registered:
            words = dict(type='array', items=dict(type='string', minLength=1, maxLength=256), maxItems=64)
            fields = dict(token=dict(type='string', minLength=32, maxLength=32),
                channel_ids=dict(type='array', items=dict(type='integer', minimum=1, maximum=16),
                                 minItems=1, maxItems=16, uniqueItems=True),
                features=dict(type='array', items=dict(type='string', enum=list(MONITOR_FEATURES)), uniqueItems=True),
                cooldown=dict(type='integer', minimum=1, maximum=3600),
                keywords=words, codes=words, monitor=dict(type='boolean'),
                permission=dict(type='string', enum=list(PERMISSION_LABELS)), engine=dict(type='string', enum=['native','zcode']))
            registry.register(CapabilitySpec(CONFIGURE, '确认项目诊断通道', '应用本机确认的诊断范围与监控策略',
                object_schema(fields, tuple(key for key in fields if key != 'engine')), self._apply, risk='modify', sources=('gui',)))
            self.registered = True
        args = dict(token=token, channel_ids=list(channels), features=list(features),
                    cooldown=cooldown, keywords=list(keywords), codes=list(codes), monitor=monitor, permission=permission, engine=engine)
        operator = CapabilityAuthority('local-operator:' + self.execution.context.identity.project_id,
            self.execution.session, uuid4().hex, tuple(channels), source='gui', approved=True)
        self.execution.capabilities.execute(CONFIGURE, args, operator)

    def _apply(self, args, authority):
        token, channels, features = args['token'], args['channel_ids'], args['features']
        cooldown = args['cooldown']
        keywords, codes, monitor, permission = args['keywords'], args['codes'], args['monitor'], args['permission']
        pending, self.pending = self.pending, None
        engine = args.get('engine', 'native')
        if not pending or token != pending[0] or monotonic() > pending[1]:
            raise ValueError('诊断设置已失效，请重新打开')
        if not pending[6] and engine != 'native':
            raise ValueError('自动监控使用全局选择的原生模型')
        if pending[7] is not None:
            profile = self.bound_profile(pending[7])
            targets, run = self.chat.handoff.configured_targets(), self.chat.conversation.context.run_id
        else:
            profile, targets, run = self._binding(engine)
        expected = pending[2] if engine == 'native' else pending[5]
        if ((targets, run) != (pending[3], pending[4]) or
                (profile != expected and not same_model_connection(profile, expected))):
            raise ValueError('确认期间项目通道、模型或批次已变化，请重新打开设置')
        if not profile or not profile.model.strip():
            raise ValueError('请先配置所选引擎的模型')
        if not pending[6] and (profile.capability != '可自动诊断' or
                               profile.tested_fingerprint != profile_fingerprint(profile)):
            raise ValueError('请先选择已通过工具验证的模型')
        if not set(channels) <= {t.channel for t in targets} or (monitor and not features):
            raise ValueError('请核对诊断通道、监控条件和冷却时间')
        chat_scope = pending[6]
        if chat_scope and monitor:
            raise ValueError('聊天授权不能启用自动监控')
        policy = DebugTriggerPolicy(tuple(channels), tuple(features), cooldown=cooldown,
                                    keywords=tuple(keywords), error_codes=tuple(codes))
        d = self.chat.diagnostic
        conversation = self.chat.conversation
        with conversation.lock:
            active_sessions = set(conversation.running) | set(conversation.executors)
        if self.chat._intent or any(conversation.permissions.project_access(self.store.chat(sid))
                                    for sid in active_sessions):
            raise ValueError('本地设备对话仍在处理，请停止本轮或等待结束后应用权限')
        if chat_scope:
            with d.lock:
                if not (d.trigger.enabled or d.monitor_jobs or d.monitor.running or d.monitor.executors):
                    d.configure(profile, targets)
                self.chat_engine = engine
                self.targets = tuple(t for t in targets if t.channel in channels)
                self.profile, self.run_id = profile, run
                self.permission_mode = permission
                self.permission_revision = uuid4().hex
            d.emit('[Ai助手] 已确认聊天诊断授权，样机 ' + dut_labels(channels) +
                   '，聊天权限为' + PERMISSION_LABELS[permission])
            return
        with d.lock:
            d.monitor.apply(profile, targets, policy, permission, monitor, confirmed=True)
            d.monitor.refresh_selection()
            monitor_targets = tuple(t for t in targets if t.channel in channels)
            d.serial_receiver.pending.clear()
            self.execution.terminal.set_diagnostic_receiver(self._serial_observer(d.serial_receiver, monitor_targets) if monitor else None)
        d.emit('[Ai助手] 已确认监控设置，样机 ' + dut_labels(channels) +
               '，监控权限为' + PERMISSION_LABELS[permission])
