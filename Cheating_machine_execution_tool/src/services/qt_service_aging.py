"""Local, confirmed admission of continuous monitoring through the project Job store."""
import getpass
import uuid
from src.models.capabilities import CapabilityAuthority, CapabilityError, CapabilitySpec, object_schema
from src.services.capability_device_services import CHANNEL_PROPERTIES


START = 'service_aging.start'


class QtServiceAging:
    def __init__(self, execution):
        self.execution = execution
        from src.services.service_aging import ServiceAging
        self.service = ServiceAging(execution.context, emit_event=execution._log,
            property_notify=lambda event: execution.feishu_notifications.observe(event))
        self.approval = None

    def register(self):
        self.execution.capabilities.registry.register(CapabilitySpec(START, '持续供电业务老化',
            '按保存的 DUT 和业务计划持续观察、记录证据并安全停止。',
            object_schema({'token': dict(type='string', minLength=32, maxLength=32)}, ['token']),
            self._execute, risk='dangerous', execution_mode='job',
            resource_requirements=('device-business',), sources=('gui',)))
        text = {'type': 'string', 'minLength': 1, 'maxLength': 1000}
        params = {key: text for key in ('job_id','dut_id','collector','kind','outcome','evidence')}
        self.execution.capabilities.registry.register(CapabilitySpec('service_aging.record', '记录本地业务检查',
            '关联本项目老化任务、DUT 和采集项，保留本机操作人及结果。', object_schema(params, params.keys()),
            self._record, risk='write', sources=('gui',)))
        self.execution.capabilities.registry.register(CapabilitySpec('service_aging.monitor', '启动持续供电业务老化',
            '按当前已保存的完整批次、目标时长及采集项启动持续观察。',
            object_schema(CHANNEL_PROPERTIES, ('channel_ids',)), self._start_chat,
            risk='dangerous', execution_mode='job', resource_requirements=('device-business',),
            resource_scope=self._chat_scope, sources=('local', 'feishu', 'dingtalk')))
        self.execution.capabilities.registry.register(CapabilitySpec('service_aging.history.read', '查看持续供电老化记录',
            '列出本项目批次，或按完整任务编号分页查看业务观测。',
            object_schema(dict(job_id=dict(type='string', minLength=1, maxLength=100),
                               before_id=dict(type='integer', minimum=1), limit=dict(type='integer', minimum=1, maximum=100))),
            self._history, sources=('local',)))

    def _history(self, args, authority):
        page = {key: args[key] for key in ('before_id', 'limit') if key in args}
        if args.get('job_id'):
            return self.service.history.history_page(args['job_id'], **page)
        return self.service.history.list_runs(**page)

    def _chat_scope(self, arguments):
        plan = self.plan()
        if sorted(arguments['channel_ids']) != plan['channel_ids'] or any(d['channel'] is None for d in plan['duts']):
            raise CapabilityError('target_changed', '请在环境配置中绑定所有 DUT，并明确选择本批全部通道。')
        scope = dict(id='service-aging:' + plan['binding'], 项目=self.execution.context.identity.name,
                     通道=plan['channel_ids'], 目标小时=plan['target_hours'], 采集项=plan['collectors'])
        if plan.get('property_summary'):
            scope['属性检测'] = plan['property_summary']
        return scope

    def _start_chat(self, arguments, authority):
        scope = self._chat_scope(arguments)
        self.execution.capabilities.scopes.require(authority, scope)
        return self._start(scope['id'].split(':', 1)[1], authority, 'service_aging.monitor')

    def record(self, values):
        authority = CapabilityAuthority('local-operator:' + self.execution.context.identity.project_id,
            self.execution.session, uuid.uuid4().hex, (), source='gui', approved=True)
        return self.execution.capabilities.execute('service_aging.record', values, authority)

    def _record(self, args, authority):
        self.service.record(args['job_id'], args['dut_id'], args['collector'], args['outcome'],
                            args['evidence'], getpass.getuser(), kind=args['kind'])
        return {'ok': True}

    def plan(self):
        self.execution._prepare_guard()
        return self.service.prepare(require_legacy_identity=True)

    def dispatch(self, confirmation, authority):
        self.approval = (confirmation, authority)
        try:
            return self.execution.capabilities.execute(START, {'token': confirmation.token}, authority)
        finally:
            self.approval = None

    def _execute(self, arguments, authority):
        if not self.approval or self.approval[1] != authority or self.approval[0].token != arguments['token']:
            raise CapabilityError('approval_required', '请先确认本项目的业务老化计划')
        return self._start(self.approval[0].aging_binding, authority)

    def _start(self, confirmed_binding, authority, operation=START):
        plan = self.plan()
        if plan['binding'] != confirmed_binding:
            raise CapabilityError('configuration_changed', '项目或老化采集资源已变化，请重新确认')

        def recheck():
            if self.execution.workspace_close_requested() or self.plan()['binding'] != plan['binding']:
                raise CapabilityError('configuration_changed', '项目或老化采集资源已变化，请重新确认')

        return self.execution.capabilities.jobs.start(operation, dict(channel_ids=list(plan['channel_ids']),
            binding=plan['binding'], revision=plan['revision']), authority, plan['resources'],
            lambda job: self.service.run(job, plan), recheck=recheck)
