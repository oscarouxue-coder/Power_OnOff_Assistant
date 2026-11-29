"""Operator-entered commands shared by both local conversation engines."""
from dataclasses import replace
from contextlib import contextmanager
import json
import re
from time import monotonic
from uuid import uuid4

from src.models.ai_session_scope import source_identity, DUT_REFERENCE, dut_labels
from src.models.capabilities import CapabilityAuthority
from src.models.qt_ai_chat import ChatOperationReview
from src.utils.ai_redaction import scrub_device_credentials
from src.services.capability_jobs import TERMINAL
from src.services.ai_capability_adapter import FAST_CAPABILITIES
from src.services.qt_native_business import job_label, QtNativeBusinessAdapter, BUSINESS_OPERATIONS


COMMANDS = frozenset(('/串口', '/串口目录', '/任务列表', '/任务状态', '/停止任务',
                      '/业务目录', '/业务参数', '/执行业务', '/配置重载', '/配置保存'))


def is_operator_command(text):
    words = text.split(maxsplit=1)
    return bool(words and words[0] in COMMANDS)


class QtChatOperations:
    def __init__(self, chat, execution):
        self.chat, self.execution = chat, execution
        self.pending = None

    def current_review(self, sid):
        if self.pending:
            review, _, _, _, created, run = self.pending
            if monotonic() - created > 120 or self.chat.conversation.context.run_id != run:
                self.pending = None
            elif review.session == sid:
                return review
        return None

    def _local(self, sid):
        row = self.chat._selected_session(sid)
        if (self.chat.closing or self.execution.closing or self.execution.workspace_close_requested()
                or self.chat._is_running() or source_identity(row.get('source')) != source_identity(None)
                or self.chat.conversation.local_mode(row) not in ('general', 'pc', 'pc_regular', 'channel', 'business')):
            raise ValueError('请选择当前项目中的空闲本机会话')
        return row

    def _target(self, row, number):
        targets = self.chat.handoff.configured_targets()
        target = next((t for t in targets if t.channel == number), None)
        bound = row.get('batch_targets') or ([row['target']] if row.get('target') else [])
        if (target is None or bound and number not in {t['channel'] for t in bound}
                or not self.chat.access.active(target) or self.chat.access.profile != self.chat._session_profile(row)):
            raise ValueError('请先通过聊天权限入口确认本引擎和目标通道')
        return target

    def _business(self, name):
        # Only registered product operations. GUI grants, arbitrary extensions,
        # host shell and permission controls are not callable through this entry.
        if name.split('.')[0] not in ('channels', 'dut', 'device', 'power', 'aging', 'pipeline',
                                     'pretest', 'firmware', 'parameters', 'onu', 'network', 'serial',
                                     'logs', 'resources'):
            raise ValueError('请选择业务目录中的操作')
        spec = self.execution.capabilities.registry.get(name)
        if 'local' not in spec.sources:
            raise ValueError('此操作需要通过原本机控制面执行')
        return spec

    @contextmanager
    def _configuration(self):
        submit = self.execution.configuration_command
        draft = submit('open', {})
        try:
            if draft.recovered_values is not None or draft.recovery_warning or draft.legacy_recovery:
                raise ValueError('有待处理的编辑器恢复草稿，请先在配置窗口核对')
            yield draft
        finally:
            submit('close', dict(token=draft.token))

    def _prepare_business(self, sid, row, value):
        name, _, raw = value.partition(' ')
        args = json.loads(raw or '{}')
        spec = self._business(name)
        service = self.execution.capabilities
        service.registry.validate(name, args)
        targets = tuple(self._target(row, n) for n in args.get('channel_ids', ()))
        authority = CapabilityAuthority('chat-operator:' + self.execution.context.identity.project_id,
            sid, uuid4().hex, tuple(t.channel for t in targets), source='local',
            target_endpoints=tuple((t.channel, t.bind_ip, t.host, t.telnet_port) for t in targets))
        service.validate(name, args, authority, check_scope=False)
        scope = spec.resource_scope(args) if spec.resource_scope else None
        return name, args, targets, authority, scope, self.execution._binding()

    def suggestions(self, sid):
        row = self._local(sid)
        registry = self.execution.instance_registry()
        bound = row.get('batch_targets') or ([row['target']] if row.get('target') else [])
        numbers = [target['channel'] for target in bound]
        channels = dut_labels(numbers) or '<DUT>'
        single = channels if len(numbers) == 1 else '<DUT>'
        arguments = {'/串口': single + ' <文本>', '/串口目录': '<绝对路径>', '/任务状态': '<任务编号>',
                     '/停止任务': '<任务编号>', '/业务参数': '<能力ID>', '/执行业务': '<能力ID> <JSON参数>',
                     '/配置保存': '<修改字段JSON>'}
        profile = self.chat._session_profile(row)
        active = {t.channel for t in self.chat.handoff.configured_targets()
                  if profile and profile == self.chat.access.profile and self.chat.access.active(t)}
        can_target = bool(active and (not numbers or set(numbers) <= active))
        result = [(command, (command + ' ' + arguments.get(command, '')).rstrip()) for command in sorted(COMMANDS)
                  if command != '/串口' or can_target]
        mode = self.chat.conversation.local_mode(row)
        by_capability = {FAST_CAPABILITIES.get(tool, (tool,))[0]: name for name, tool in BUSINESS_OPERATIONS.items()}
        for item in registry.list():
            cap = item['capability_id']
            try:
                spec = self._business(cap)
            except ValueError:
                continue
            if 'channel_ids' in spec.input_schema.get('required', ()) and not can_target:
                continue
            name = by_capability.get(cap)
            if name and mode in ('general', 'business'):
                template = f'/业务 {name} {channels}'
                for key in spec.input_schema.get('required', ()):
                    if key != 'channel_ids':
                        template += f' <{key}>'
            else:
                fields = {key: (numbers or ['<通道号>']) if key == 'channel_ids' else '<填写>'
                          for key in spec.input_schema.get('required', ())}
                template = f'/执行业务 {cap} ' + json.dumps(fields, ensure_ascii=False)
            result.append((item['name'] + (' · ' + name if name else ''), template))
        return tuple(result)

    def handle(self, sid, text):
        row = self._local(sid)
        self.pending = None
        self.execution.instance_registry()
        project = self.execution.context.identity.name
        words = text.split(maxsplit=1)
        command, value = words[0], words[1] if len(words) > 1 else ''
        if command == '/业务目录' and not value:
            names = []
            for item in self.execution.capabilities.registry.list():
                try:
                    spec = self._business(item['capability_id'])
                except ValueError:
                    continue
                names.append(spec.capability_id + ' · ' + spec.name)
            self._record(sid, text, '\n'.join(names))
            return None
        if command == '/业务参数':
            self._record(sid, text, json.dumps(self._business(value).input_schema, ensure_ascii=False))
            return None
        if command == '/任务列表' and not value:
            jobs = self.execution.capabilities.jobs.operator_summaries()
            names = {s['capability_id']: s['name'] for s in self.execution.capabilities.registry.list()}
            result = '\n'.join(job + ' · ' + job_label(names.get(cap, cap), channels, state)
                               for job, cap, state, channels in jobs) or '当前项目没有任务记录'
            self._record(sid, text, result)
            return None
        if command == '/任务状态':
            jobs = self.execution.capabilities.jobs
            with jobs.lock:
                record = jobs._row(value)
                result = {key: record[key] for key in ('job_id', 'capability_id', 'stage', 'state')}
            self._record(sid, text, json.dumps(result, ensure_ascii=False))
            return None
        if command == '/配置重载' and not value:
            with self._configuration() as draft:
                self._record(sid, text, '已从磁盘加载项目配置 · ' + draft.revision[:12] +
                    '\n配置域：' + '、'.join(draft.values))
            return None
        if command == '/配置保存':
            changes = json.loads(value)
            if not isinstance(changes, dict) or not changes:
                raise ValueError('请提供配置域、字段和新值')
            with self._configuration() as draft:
                for domain, fields in changes.items():
                    if (domain not in draft.values or not isinstance(fields, dict) or not fields
                            or fields.keys() - draft.values[domain].keys()):
                        raise ValueError('未知配置域、字段或空修改')
                binding = draft.revision, changes
            summary = project + '\n保存项目配置（以下为本机核对的新值）\n' + json.dumps(changes, ensure_ascii=False, indent=2)
            text = '/配置保存 ' + '、'.join(f'{d}.{k}' for d, fields in changes.items() for k in fields)
        elif command == '/执行业务':
            binding = self._prepare_business(sid, row, value)
            name, args, targets, authority, scope, revision = binding
            service = self.execution.capabilities
            scoped = (targets and self.chat.access.permission_revision and
                      self.chat.access.permission_mode == 'full_access')
            if scoped:
                unknown = service.jobs.unknown_retries(name, authority.channels)
                authority = replace(authority, mode='full_access', grant_id=self.chat.access.permission_revision,
                                    reviewed_unknown_jobs=unknown)
                binding = name, args, targets, authority, scope, revision
            summary = '\n'.join((project, self._business(name).name, name,
                '、'.join(f'DUT{t.channel:02d} · {t.vlan}/{t.port}' for t in targets),
                json.dumps(args, ensure_ascii=False, indent=2)))
            if scope:
                summary += '\n资源范围 ' + json.dumps(scope, ensure_ascii=False)
            text = f'/执行业务 {name}（已在本机核对参数）'
            if scoped and not unknown and (not scope or service.scopes.allowed(authority.principal, scope)):
                self.chat.diagnostic.emit('[Ai助手] 已按本地完全访问授权提交业务 · ' + name)
                result = self._execute_business(sid, row, binding, approved=False)
                self._record_result(sid, text, result)
                return None
            if scoped and unknown:
                summary += '\n先前任务结果待核实，请确认是否重试：' + '、'.join(unknown)
        elif command == '/串口':
            match = re.fullmatch(rf'/串口\s+{DUT_REFERENCE}(?: ([^\r\n\x00-\x1f\x7f]{{0,4096}}))?', text, re.I)
            if not match:
                raise ValueError('请输入 /串口 DUT03 文本，单独输入 /串口 DUT03 会发送一个回车')
            target = self._target(row, int(match[1]))
            if self.chat.access.power_port_conflict(target):
                raise ValueError('目标串口与程控电源串口冲突')
            payload = match[2] or ''
            summary = f'{project} · DUT{target.channel:02d} · {target.vlan} / {target.port}\n发送文本 {payload!r} 并追加回车'
            binding = (target, payload)
            text = f'/串口 DUT{target.channel:02d}（{len(payload)} 字符，原文见本机串口执行日志）'
        elif command == '/串口目录' and value:
            from pathlib import Path
            if not Path(value).is_absolute():
                raise ValueError('请选择串口日志目录的绝对路径')
            summary = project + '\n新打开的串口监控将使用此目录下的项目目录\n' + value
            binding = value
        elif command == '/停止任务' and re.fullmatch('[0-9a-f]{32}', value):
            job = next((r for r in self.execution.capabilities.jobs.runtime_states() if r['job_id'] == value), None)
            if not job:
                raise ValueError('当前项目没有此任务')
            summary = f"{project}\n向原任务请求安全停止：{value} · {job['state']}"
            binding = value
        else:
            raise ValueError('请核对业务命令及其参数')
        review = ChatOperationReview(sid, uuid4().hex, summary)
        self.pending = (review, command, binding, text, monotonic(), self.chat.conversation.context.run_id)
        self.chat.diagnostic.emit('[Ai助手] 已准备操作，等待本机确认 · ' + command)
        return review

    def finish(self, sid, token, approved):
        saved = self.pending
        row = self._local(sid)
        if not saved or type(approved) is not bool:
            raise ValueError('操作确认已失效')
        review, command, binding, text, created, run = saved
        if (review.token != token or review.session != sid or monotonic() - created > 120
                or self.chat.conversation.context.run_id != run):
            raise ValueError('会话、批次或确认时限已变化，请重新核对')
        self.pending = None
        if not approved:
            self._record(sid, text, '操作员已取消，本次未下发')
            return
        try:
            if command == '/停止任务':
                result = self.execution.job_control.stop_active(binding)
            elif command == '/配置保存':
                revision, changes = binding
                with self._configuration() as draft:
                    if draft.revision != revision:
                        raise ValueError('确认期间配置已变化，请重新核对')
                    values = dict(draft.values)
                    for domain, fields in changes.items():
                        values[domain] = dict(values[domain], **fields)
                    updated = self.execution.configuration_command('save', dict(token=draft.token,
                        revision=revision, values=values))
                result = dict(revision=updated.revision, notice='已保存项目配置')
            elif command == '/执行业务':
                result = self._execute_business(sid, row, binding, approved=True)
            elif command == '/串口目录':
                terminal = self.execution.terminal
                terminal._ensure_window()
                result = self.execution.serial_command('directory', dict(token=terminal.token, path=binding))
            else:
                target, payload = binding
                if (self._target(row, target.channel) != target or self.chat.access.busy(target)
                        or self.chat.access.power_port_conflict(target)):
                    raise ValueError('目标已变化或端口被占用')
                result = self.execution.terminal.send_operator_line(target, payload, self.execution.serial_command)
        except Exception as error:
            self._record(sid, text, '操作未完成，请核对执行日志：' + str(error))
            raise
        self._record_result(sid, text, result)

    def _record_result(self, sid, text, result):
        rendered = json.dumps(result, ensure_ascii=False)
        self._record(sid, text, rendered if len(rendered) <= 12000 else rendered[:12000] + '\n（回执较长，显示前 12000 字符）')

    def _execute_business(self, sid, row, binding, approved):
        name, args, targets, authority, scope, revision = binding
        if self.execution._binding() != revision or tuple(self._target(row, t.channel) for t in targets) != targets:
            raise ValueError('确认期间配置或目标已变化')
        if authority.grant_id and self.chat.access.permission_revision != authority.grant_id:
            raise ValueError('本地权限已变化，请重新提交业务')
        service = self.execution.capabilities
        spec = self._business(name)
        if (spec.resource_scope(args) if spec.resource_scope else None) != scope:
            raise ValueError('确认期间业务资源范围已变化')
        if approved and scope:
            service.scopes.grant(authority.principal, scope, 'local-operator')
        receipt = service.execute(name, args, replace(authority, approved=approved))
        if receipt.get('job_id'):
            tracked = dict(row.get('qt_operator_jobs', {}))
            tracked[receipt['job_id']] = spec.name
            self.chat.store.update_chat(sid, qt_operator_jobs=tracked)
        return scrub_device_credentials(receipt, self.chat.diagnostic.redactor)

    def publish_jobs(self, sid, session):
        self.execution.instance_registry()
        jobs = self.execution.capabilities.jobs
        remaining = dict(session['qt_operator_jobs'])
        changed = False
        for identifier, name in session['qt_operator_jobs'].items():
            with jobs.lock:
                row = jobs._row(identifier)
            if (row['session_id'] != sid or row['principal'] != 'chat-operator:' + self.execution.context.identity.project_id
                    or row['state'] not in TERMINAL):
                continue
            kind = 'operator_job:' + identifier
            if not any(m.get('kind') == kind for m in self.chat.store.chat_items(sid)):
                self.chat.conversation.message(sid, 'assistant', QtNativeBusinessAdapter.format_receipt(row), kind)
            del remaining[identifier]
            label = job_label(name, row['request']['arguments'].get('channel_ids', ()), row['state'])
            self.chat.store.update_chat(sid, qt_operator_jobs=remaining, qt_job_label=label)
            changed = True
        return changed

    def _record(self, sid, request, result):
        self.chat.conversation.message(sid, 'user', request)
        self.chat.conversation.message(sid, 'assistant', result, 'operator_receipt')
        self.chat.diagnostic.emit('[Ai助手] ' + request.split(maxsplit=1)[0] + ' · ' + result[:300])
