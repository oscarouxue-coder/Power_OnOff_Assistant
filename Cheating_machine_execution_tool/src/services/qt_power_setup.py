"""Workspace-worker coordinator for guided power-test preparation."""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import re
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from src.models.capabilities import CapabilityAuthority, fingerprint, validate_schema
from src.services.capability_jobs import TERMINAL
from src.services.power_setup_plan import (DOMAINS, NOTICE_SCHEMA, STEPS, check_steps,
    environment_request, merge_settings, public_value)
from src.services.project_profile_store import read_project_profile
from src.utils.ai_redaction import DiagnosticRedactor


OPERATIONS = frozenset(('setup_open', 'setup_send', 'setup_poll', 'setup_read', 'setup_review', 'setup_confirm',
                        'setup_cancel_review', 'setup_reset', 'setup_retry', 'setup_stop', 'setup_revise'))
PROMPTS = {
    'project': '这次挂测想用哪个项目？请回复已有项目名称，或者回复“新建项目”。',
    'environment': '这批有几台样机？请逐台说明实际 VLAN / PC 网卡、样机串口 COM、程控电源 COM 和物理输出口，并提供样机管理 IP。没有调试串口也请明确说明。',
    'configuration': '请核对七个测试配置标签。重试时是否推送？最终失败时是否推送？请分别确认。',
    'steps': '请确认本批升级、写参、DUT 配置和 ONU 注册各自要执行、已经做过或跳过。不同 DUT 可分别选择。',
    'start': '请预览本批实际检查和指令，然后确认启动。',
    'running': '原挂测任务已受理。',
}
MODEL_REQUEST_FAILED = object()
STAGE_KEYS = {
    'project': {'create', 'open'}, 'environment': {'rows', 'device_ip', 'replace_selection'},
    'configuration': {'values', 'reviewed', 'notice'}, 'steps': {'steps', 'replace_steps'},
}
MODEL_RULES = """你只负责把操作员本轮明确给出的信息转成 JSON 草稿。仅输出 JSON 对象。
不要执行、确认、编造任何项目、设备接线、命令、期望、路径或参数。未明确的信息省略。
输入包含阶段、已收集草稿、本项目候选和历史。候选网卡和 COM 不代表实际接线。
project: create={name,directory} 或 open=候选项目ID；只在用户明确要求时返回对应字段。
新建项目允许只返回 name 或 directory，缺少的字段留给下一轮询问。仅要求新建时返回 create={}。
environment: device_ip；rows=[{number,enabled,vlan_name,serial_port,power_com,power_channel,label,target_firmware,adb_serial,other_devices}]。
明确没有调试串口时 serial_port 为 ""。只有用户明确替换参测集合才返回 replace_selection=true。
configuration: values={配置域:{字段:值}} 使用输入中显示的原字段结构，不返回密码、Webhook、加签密钥。
新增测试命令只使用用户逐字提供的命令；不从型号推测。reviewed=[用户明确确认的域名]，确认全部当前配置才返回全部已确认域名。
notice={retry:布尔,failure:布尔,destination:"webhook"或"feishu"}。两项是否通知必须来自操作员。
steps: steps=[{kind:"upgrade"|"parameters"|"dut"|"onu",state:"run"|"done"|"skip",
channels:[项目DUT编号],action:原能力ID,args:该能力参数}]。done/skip 不需要 action/args。
执行的能力必须来自输入中的目录，参数必须来自操作员。用户明确说四项都不需要时，可按全部目标返回四个 skip。
用户明确要求重排准备顺序时，按新顺序返回完整 steps 并设置 replace_steps=true，保留已明确的参数。
允许仅返回本轮部分信息。不要将未知视为完成、跳过、已同意。"""


class QtPowerSetup:
    def __init__(self, host):
        self.host = host
        self.workspace = host._service
        self.store = host._models().store(None)
        self.state = None
        self.review = None
        self.probe = None

    def execute(self, operation, args):
        if operation not in OPERATIONS:
            raise ValueError('未知挂测准备操作')
        if operation == 'setup_open':
            return self.open(args[0], args[1] if len(args) > 1 else False)
        if self.state is None or self.state['id'] != args[0]:
            raise ValueError('准备会话已改变，请重新打开')
        command = self.review_step if operation == 'setup_review' else getattr(self, operation.removeprefix('setup_'))
        command(*args[1:])
        return self.view()

    def _save(self):
        self.store.set_setting(self._key(self.state['project']), self.state)
        self.store.set_setting('power_setup_current', self.state['project'])

    @staticmethod
    def _key(project):
        return 'power_setup:' + project

    def _fresh(self, project):
        return dict(id=uuid4().hex, project=project, stage='environment' if project else 'project',
                    draft={}, steps=[], job='', start_pending=False, note='')

    def open(self, project, from_workspace=False):
        current = self.store.setting('power_setup_current', '')
        if not project and current in self.workspace.projects.opened and not from_workspace:
            project = current
        if self.probe is not None and self.state['project'] == project:
            self.poll()
            return self.view()
        if self.probe is not None:
            self.probe[1].set()
            self.probe = None
        self.review = None
        if project:
            self._check_type(self.host._context(project))
        self.state = self.store.setting(self._key(project), None) or self._fresh(project)
        self._save()
        self.poll()
        return self.view()

    @staticmethod
    def _check_type(context):
        profile = read_project_profile(context.config_dir)
        if not profile or profile['test_type'] != 'power_cycle':
            raise ValueError('请选择开关机挂测项目，或在工作台助手中新建开关机挂测项目')

    def _execution(self):
        key = self.state['project']
        if key in self.host._project_closes or self.host._closing.is_set():
            raise ValueError('项目正在关闭，准备请求暂停')
        return self.host._execution(self.host._context(key))

    def _log(self, line):
        if self.state['project']:
            self._execution()._log('[挂测准备] ' + line)
        else:
            self.host._emit('[挂测准备] ' + line)

    def read(self):
        if self.review or self.probe:
            raise ValueError('请先处理本轮预览或等待模型回复')
        known = self._inputs()
        if self.state['stage'] == 'environment':
            environment = known['environment']
            known['environment'] = dict(device_ip=environment['device_ip'],
                channels=[row for row in environment['channels'] if row['enabled']])
        if self.state['stage'] == 'steps':
            known.pop('actions', None)
        self.state['known'] = self._public_text(known)

    @contextmanager
    def _editor(self, domain):
        execution = self._execution()
        call = execution.channel_command if domain == 'environment' else execution.configuration_command
        draft = call('open', {})
        try:
            if draft.recovered_values is not None or draft.recovery_warning or draft.legacy_recovery:
                raise ValueError('请先在原配置窗口核对恢复草稿')
            yield call, draft
        finally:
            call('close', dict(token=draft.token))

    def _inputs(self):
        stage = self.state['stage']
        if stage == 'project':
            return dict(projects=[dict(id=r['project_id'], name=r['name']) for r in self.workspace.recent])
        execution = self._execution()
        if stage == 'environment':
            with self._editor(stage) as (_, draft):
                return dict(environment=draft.values, ports=list(self.host._inventory_ports),
                            adapters=list(self.host._inventory_adapters))
        if stage == 'configuration':
            with self._editor(stage) as (_, draft):
                return dict(fields=DOMAINS, saved=public_value(draft.values))
        if stage == 'steps':
            from src.services.power_setup_plan import COMMANDS
            registry = execution.instance_registry()
            with execution.capabilities.jobs.lock:
                receipts = execution.capabilities.jobs.db.execute(
                    "SELECT id,capability,state FROM jobs WHERE capability IN "
                    "('firmware.upgrade','parameters.write','onu.register','dut.wan.configure', "
                    "'dut.wifi_2g.configure','dut.wifi_5g.configure','dut.voice.configure','dut.tr069.configure') "
                    "ORDER BY created DESC LIMIT 16").fetchall()
            return dict(targets=self._targets(), steps=STEPS, recent_receipts=receipts,
                        pending_steps=[s for s in self.state['steps'] if s['status'] == 'ready'],
                        prior_batch_steps=self.state.get('prior_steps', []), actions={
                identifier: registry.get(identifier).input_schema
                for choices in COMMANDS.values() for identifier in choices})
        return {}

    def _targets(self):
        from line_check_assistant.config_store import ChannelConfigStore
        execution = self._execution()
        path = execution.context.saved_root / 'Auto_power_on_off_tool/config/network_card_ip.ini'
        return [int(c.section.split('_')[-1]) for c in ChannelConfigStore(path).load() if c.enabled]

    def _profile(self):
        profiles = self.store.profiles()
        selected = self.store.setting('selected_profile', '')
        return next((p for p in profiles if p.id == selected), profiles[0] if profiles else None)

    @staticmethod
    def _environment_identity(context):
        directory = context.saved_root / 'Auto_power_on_off_tool/config'
        profile = read_project_profile(directory) or {}
        return fingerprint([(directory / 'network_card_ip.ini').read_bytes().hex(), profile.get('duts', [])])

    def _require_configuration(self, execution, binding):
        if self.state.get('config_binding') == binding:
            return
        unchanged_environment = self.state.get('environment_binding') == self._environment_identity(execution.context)
        unresolved = any(step['status'] in ('running', 'unknown') for step in self.state['steps'])
        if unchanged_environment and not unresolved:
            if self.state['stage'] == 'steps' and not self.state.get('steps_committed'):
                self.state['step_draft'] = self.state['draft']
            self._change_stage('configuration')
            self.state['note'] = '测试配置版本已变化，请重新核对。已记录的准备步骤和任务回执保留。'
            self._save()
            return False
        raise ValueError('接线或目标可能已变化，请先核对原任务和实际接线')

    def model_context(self):
        return public_value(dict(stage=self.state['stage'], draft=self.state['draft'], known=self._inputs()))

    def apply_model_fields(self, text, fields):
        stage = self.state['stage']
        if (stage not in STAGE_KEYS or self.probe or self.review or
                (stage == 'steps' and self.state.get('steps_committed') and not self._editable_step())):
            raise ValueError('当前步骤等待预览、确认或任务回执。')
        if not isinstance(fields, dict) or set(fields) - STAGE_KEYS[stage] or public_value(fields) != fields:
            raise ValueError('本轮准备字段无效，请核对当前阶段。')
        if stage != 'project' or not self._project_input(text):
            self._merge(fields)

    def send(self, text):
        stage = self.state['stage']
        if stage not in STAGE_KEYS or self.probe or (stage == 'steps' and self.state.get('steps_committed')
                                                   and not self._editable_step()):
            raise ValueError('当前步骤等待预览、确认或任务回执')
        if not isinstance(text, str) or not text.strip() or len(text) > 24000:
            raise ValueError('请输入本轮准备信息')
        self.review = None
        # Keep a deterministic path for typed inputs and simulation. It produces the
        # same untrusted patch as the model and requires the same local review.
        if text.lstrip().startswith('{'):
            self._merge(json.loads(text))
            return
        if stage == 'project' and self._project_input(text):
            return
        from src.services.ai_store import profile_fingerprint
        from src.core.ai_client import DiagnosticModelClient
        profile = self._profile()
        if not profile or not profile.model:
            raise ValueError('请先通过工作台「AI 模型连接」配置模型')
        if re.search(r'https?://\S*(?:webhook|access_token=)|(?:密码|密钥|口令|password|secret|api[_-]?key)\s*(?:是|为|[:：=])', text, re.I):
            raise ValueError('登录和推送凭据请在原本机配置窗口输入')
        key = self.store.key(profile)
        redactor = DiagnosticRedactor((key,))
        from src.services.power_setup_plan import REDACTOR
        data = dict(self.model_context(), input=redactor.text(REDACTOR.text(text)))
        history = [dict(role='system', content=MODEL_RULES),
                   dict(role='user', content=json.dumps(public_value(data), ensure_ascii=False))]
        stop, reply = Event(), []

        def lookup():
            try:
                client = DiagnosticModelClient(profile, key, redactor)
                try:
                    answer = client.complete(history, stop=stop)
                    if answer.calls:
                        raise ValueError('本轮只接受配置草稿')
                    content = answer.text.strip()
                    if content.startswith('```'):
                        content = re.sub(r'^\`\`\`(?:json)?\s*|\s*\`\`\`$', '', content, flags=re.I)
                    reply.append(json.loads(content))
                finally:
                    client.session.close()
            except (ValueError, TypeError, AttributeError):
                reply.append(None)
            except Exception:
                reply.append(MODEL_REQUEST_FAILED)

        thread = Thread(target=lookup, name='qt-power-setup-model', daemon=True)
        self.probe = (thread, stop, reply, stage, self.state['id'], profile_fingerprint(profile))
        thread.start()
        self.state['note'] = '正在识别本轮准备信息'

    def _project_input(self, text):
        message = text.strip().rstrip('。！？!?')
        if message in ('从头准备开关机挂测', '准备开关机挂测', '开始准备开关机挂测'):
            self.state['note'] = ''
            self._save()
            return True
        if message in ('新建项目', '新建', '新建开关机挂测项目'):
            self._merge({'create': {}})
            return True
        choice = re.sub(r'^(?:使用|选择|打开)(?:已有项目|项目)?\s*', '', message)
        rows = [row for row in self.workspace.recent if message in (
            row['name'], row['project_id'], row['name'] + '（' + str(row['path']) + '）')]
        if not rows and choice != message:
            rows = [row for row in self.workspace.recent if choice in (
                row['name'], row['project_id'], row['name'] + '（' + str(row['path']) + '）')]
        if len(rows) == 1:
            self._merge({'open': rows[0]['project_id']})
            return True
        if rows:
            self.state['note'] = '有多个同名项目，请回复项目名称和括号中的保存位置。'
            self._save()
            return True
        if 'create' in self.state['draft']:
            for key, title in (('name', '项目名称'), ('directory', '保存位置')):
                match = re.fullmatch(title + r'\s*(?:是|为|[:：])\s*(.+)', message)
                if match:
                    self._merge({'create': {key: match[1]}})
                    return True
            if Path(message).is_absolute():
                self._merge({'create': {'directory': message}})
                return True
        return False

    def _merge(self, change):
        stage = self.state['stage']
        if (not isinstance(change, dict) or set(change) - STAGE_KEYS[stage]
                or public_value(change) != change):
            raise ValueError('草稿有不支持的字段或包含凭据，请重新提供本轮配置')
        saved = deepcopy(self.state['draft'])
        if stage == 'project':
            if 'create' in change and 'open' in change:
                raise ValueError('请明确本次新建还是打开已有项目')
            if not change:
                self.state['note'] = ''
                self._save()
                return
            if 'create' in change:
                values = change['create']
                if (not isinstance(values, dict) or set(values) - {'name', 'directory'}
                        or any(not isinstance(value, str) for value in values.values())):
                    raise ValueError('请提供项目名称和保存位置')
                change['create'] = dict(saved.get('create', {}), **values)
                saved.pop('open', None)
            elif 'open' in change:
                if not isinstance(change['open'], str):
                    raise ValueError('请选择已有项目名称')
                change['open'] = self._recent(change['open'])['project_id']
                saved.pop('create', None)
        if 'replace_selection' in change and change['replace_selection'] is not True:
            raise ValueError('替换参测范围必须明确确认')
        if stage == 'environment' and 'rows' in change:
            rows = change.pop('rows')
            incoming = {row['number']: row for row in rows}
            if len(incoming) != len(rows):
                raise ValueError('同一条消息内的 DUT 编号重复')
            indexed = {row['number']: row for row in saved.get('rows', [])}
            if change.get('replace_selection'):
                indexed.clear()
            for number, row in incoming.items():
                indexed[number] = dict(indexed.get(number, {}), **row)
            saved['rows'] = list(indexed.values())
        if stage == 'configuration':
            edits = change.pop('values', {})
            edits_by_domain = saved.setdefault('values', {})
            reviewed = set(saved.get('reviewed', ()))
            for domain, values in edits.items():
                if domain not in DOMAINS or not isinstance(values, dict):
                    raise ValueError('请核对测试配置标签')
                edits_by_domain.setdefault(domain, {}).update(values)
                reviewed.discard(domain)
            reviewed.update(change.pop('reviewed', []))
            if reviewed - DOMAINS.keys():
                raise ValueError('测试配置标签未识别')
            saved['reviewed'] = sorted(reviewed)
            if 'notice' in change:
                saved['notice'] = dict(saved.get('notice', {}), **change.pop('notice'))
        if stage == 'steps' and 'steps' in change:
            rows = change.pop('steps')
            check_steps(rows, self._targets())
            replace_steps = change.pop('replace_steps', False)
            if self.state.get('steps_committed'):
                current = self._editable_step()
                if (replace_steps or current is None or len(rows) != 1 or rows[0]['kind'] != current['kind']
                        or set(rows[0]['channels']) != set(current['channels']) or rows[0]['state'] != 'run'):
                    raise ValueError('请只补充当前待执行步骤的参数，调整范围请使用「修改参测范围或测试配置」')
                self._merge_step(current, rows[0])
                current.pop('onu_digest', None)
                current.pop('onu_plans', None)
                self._save()
                return
            prior = [] if replace_steps else saved.get('steps', [])
            for row in rows:
                same = next((old for old in prior if old['kind'] == row['kind']
                             and set(old['channels']) == set(row['channels'])
                             and not self._separate_dut_actions(old, row)), None)
                if same is not None:
                    self._merge_step(same, row)
                    continue
                # Replace exact rows or their unexecuted intersections while keeping row order.
                for old in prior:
                    if old['kind'] == row['kind'] and old != row and not self._separate_dut_actions(old, row):
                        old['channels'] = [n for n in old['channels'] if n not in row['channels']]
                prior = [old for old in prior if old['channels']]
                if row not in prior:
                    prior.append(row)
            saved['steps'] = prior
        saved.update(change)
        self.state['draft'] = saved
        self.state['note'] = '' if stage == 'project' else '已收集本轮信息，请核对草稿'
        self._save()

    @staticmethod
    def _merge_step(current, edit):
        args = current.get('args', {}) if edit.get('action', current.get('action')) == current.get('action') else {}
        args = dict(args, **edit.get('args', {}))
        current.update(edit, args=args)

    @staticmethod
    def _separate_dut_actions(first, second):
        return (second['kind'] == 'dut' and first['state'] == second['state'] == 'run'
                and first.get('action') and second.get('action') and first['action'] != second['action'])

    def _editable_step(self):
        for step in self.state['steps']:
            if step['status'] not in ('done', 'skip', 'succeeded'):
                return step if step['status'] == 'ready' else None
        return None

    def poll(self):
        if self.probe and not self.probe[0].is_alive():
            _, stop, replies, stage, session, binding = self.probe
            self.probe = None
            from src.services.ai_store import profile_fingerprint
            profile = self._profile()
            if (not stop.is_set() and session == self.state['id'] and stage == self.state['stage']
                    and profile is not None and profile_fingerprint(profile) == binding):
                if replies and replies[0] is MODEL_REQUEST_FAILED:
                    self.state['note'] = '模型请求失败，请重试或检查模型连接。'
                else:
                    try:
                        if not replies or replies[0] is None:
                            raise ValueError('模型回复格式不正确')
                        self._merge(replies[0])
                    except (ValueError, KeyError, AttributeError, TypeError):
                        self.state['note'] = '这轮信息未能识别，请按当前问题补充。'
            else:
                self.state['note'] = '模型连接或准备会话已变化，请重新发送本轮信息'
        if not self.state['project'] or self.state['project'] not in self.workspace.projects.opened:
            return
        self._collect()

    def _collect(self):
        execution = self._execution()
        if not self.state['job'] and not self.state['start_pending'] and not any(row.get('request_id')
                                             for row in self.state['steps']):
            return
        execution.instance_registry()
        jobs = execution.capabilities.jobs
        if self.state['start_pending'] and self.state.get('start_request'):
            authority = CapabilityAuthority('local-operator:' + self.state['project'], execution.session,
                self.state['start_request'], tuple(self.state['start_channels']), source='gui')
            recovered = jobs.find('pipeline.start', authority)
            if recovered:
                self.state.update(start_pending=False, job=recovered['job_id'], stage='running')
                self._save()
        for step in self.state['steps']:
            if step.get('status') == 'unknown' and not step.get('job') and step.get('request_id'):
                authority = CapabilityAuthority('local-operator:' + self.state['project'], execution.session,
                    step['request_id'], tuple(step['channels']), source='gui')
                recovered = jobs.find(step['request_action'], authority)
                if recovered:
                    step.update(job=recovered['job_id'], status='running')
                    self._save()
            if step.get('status') not in ('running', 'unknown') or not step.get('job'):
                continue
            with jobs.lock:
                result = jobs._row(step['job'])
            if result is None:
                step['status'] = 'unknown'
                self._save()
            elif result['state'] in TERMINAL and result['state'] != step['status']:
                step['status'] = result['state']
                step['receipt_stage'] = result.get('stage', '')
                if result['state'] == 'succeeded' and step.pop('preview_pending', False):
                    data = result.get('result') or {}
                    if data.get('preview_digest') and data.get('plans'):
                        step.update(status='ready', onu_digest=data['preview_digest'], onu_plans=data['plans'],
                                    preview_job=step['job'])
                    else:
                        step['status'] = 'unknown'
                self._save()
        if self.state['job']:
            with jobs.lock:
                result = jobs._row(self.state['job'])
                rows = jobs.db.execute(
                    "SELECT stage,message FROM job_events WHERE job_id=? "
                    "AND stage IN ('aging','history','notification','pipeline') ORDER BY id DESC LIMIT 18",
                    (self.state['job'],)).fetchall()
            if result:
                note = f"原任务 {self.state['job']} · {result['state']} · {result.get('stage', '')}"
                self.state['note'] = note
                self.state['active'] = result['state'] not in TERMINAL
                self.state['events'] = '\n'.join(f'{stage} · {line}' for stage, line in reversed(rows))

    def _review(self, kind, summary, **values):
        self.review = dict(token=uuid4().hex, kind=kind, summary=summary,
                           expires=monotonic() + 120, **values)

    def review_step(self):
        stage = self.state['stage']
        draft = self.state['draft']
        if stage == 'project':
            if 'create' in draft and 'open' in draft:
                raise ValueError('请明确本次新建还是打开已有项目')
            if 'create' in draft:
                values = draft['create']
                name, parent = values.get('name', '').strip(), Path(values.get('directory', ''))
                if not name or not parent.is_absolute() or not parent.is_dir():
                    raise ValueError('请提供项目名称和存在的本机绝对父目录')
                self._review(stage, f'新建开关机挂测项目 {name}\n保存父目录 {parent.resolve()}',
                             project_binding=(name, str(parent.resolve())))
            elif 'open' in draft:
                from src.services.chat_project_configuration import manifest
                target = self._recent(draft['open'])
                identity = manifest(Path(target['path']), target['project_id'])
                self._review(stage, '打开开关机挂测项目 ' + identity.name,
                             project_binding=(identity.project_id, identity.revision, target['path']))
            else:
                raise ValueError(PROMPTS[stage])
            return
        execution = self._execution()
        binding = execution._binding()
        if stage == 'environment':
            with self._editor(stage) as (call, values):
                args = environment_request(values, draft)
                outcome = call('preview', args)
            candidates = self._inventory_notice(args)
            self._review(stage, outcome['summary'] + candidates, binding=binding)
        elif stage == 'configuration':
            missing = DOMAINS.keys() - set(draft.get('reviewed', ()))
            if missing:
                raise ValueError('请确认这些测试配置标签：' + ' / '.join(DOMAINS[key] for key in DOMAINS if key in missing))
            notice = dict(destination='webhook')
            notice.update(draft.get('notice', {}))
            if not {'retry', 'failure'} <= notice.keys():
                raise ValueError('请分别明确「重试时是否推送」和「最终失败时是否推送」')
            validate_schema(notice, NOTICE_SCHEMA)
            with self._editor(stage) as (_, values):
                settings = self._settings(values)
                execution.configuration._capture(settings, execution.context.config_dir)
                self._validate_notice(notice, settings['push'])
                summary = self._public_text(dict(settings=public_value(settings), notice=notice))
            self._review(stage, summary, binding=binding, notice=notice)
        elif stage == 'steps':
            self._prepare_steps(execution, binding)
        elif stage == 'start':
            from src.services.power_setup_execution import run_preview
            if self.state['job'] or self.state['start_pending']:
                raise ValueError('已有启动回执或启动结果待核实')
            if self._require_configuration(execution, binding) is False:
                return
            if not self.host._parallel_test_allowed(execution.context, 'pipeline.start',
                    self.host._other_active(self.state['project'])):
                raise ValueError('其它项目有设备任务正在执行，请等待收尾')
            confirmation, summary = run_preview(execution, self.state['notice'])
            self._review(stage, summary, binding=binding, execution_token=confirmation.token)
        else:
            raise ValueError('本批已经提交，当前显示实际任务回执')

    def _settings(self, draft):
        values = merge_settings(draft.values, self.state['draft'].get('values', {}))
        if not values['project_info']['project_name'].strip():
            values['project_info']['project_name'] = draft.project_name
        return values

    def _inventory_notice(self, args):
        from line_check_assistant.network_ops import adapter_alias_from_display
        inventory = self.host._inventory_ports, self.host._inventory_adapters
        ports = {str(port).upper() for port in inventory[0]}
        adapters = {adapter_alias_from_display(row).casefold() for row in inventory[1]}
        missing = []
        for row in args['rows']:
            if not row['enabled']:
                continue
            fields = (('样机 COM', row['serial_port']), ('电源 COM', row.get('power_com') or args['power_serial_port']))
            missing.extend(f"DUT{row['number']:02d} {label} {value}" for label, value in fields
                           if value and ports and value.upper() not in ports)
            alias = adapter_alias_from_display(row['vlan_name']).casefold()
            if adapters and alias not in adapters:
                missing.append(f"DUT{row['number']:02d} 网卡 {row['vlan_name']}")
        if missing:
            return '\n本机候选中尚未发现：' + '、'.join(missing) + '。可刷新候选后再核对。'
        if not ports or not adapters:
            return '\n当前候选信息未齐，可刷新本机网卡和串口后再核对。'
        return '\n网卡和填写的 COM 均在本机候选中，请核对实际接线。'

    def _validate_notice(self, notice, saved):
        if not (notice['retry'] or notice['failure']):
            return
        if notice['destination'] == 'feishu':
            config = self.workspace.platform_config('feishu').load()
            if not all(config.get(key) for key in ('push_enabled', 'app_id', 'app_secret', 'group', 'corp')):
                raise ValueError('请通过原飞书配置启用挂测通知并绑定接收群')
        else:
            from src.core.webhook_target import detect_platform
            detect_platform(saved['webhook'])

    def _recent(self, key):
        rows = [r for r in self.workspace.recent if r['project_id'] == key or r['name'] == key]
        if len(rows) != 1:
            raise ValueError('请选择唯一的项目名称，同名时请核对保存位置')
        return rows[0]

    def _prepare_steps(self, execution, binding):
        if self._require_configuration(execution, binding) is False:
            return
        if not self.state.get('steps_committed'):
            rows = self.state['draft'].get('steps', [])
            missing = check_steps(rows, self._targets())
            if missing:
                raise ValueError('尚未确定：' + '、'.join(missing))
            self._review('steps', self._public_text(rows), binding=binding)
            return
        for index, item in enumerate(self.state['steps']):
            status = item.get('status')
            if status in ('succeeded', 'done', 'skip'):
                continue
            if status != 'ready':
                raise ValueError(f"{STEPS[item['kind']]} · {status}。整批等待处理，请先核对原任务回执")
            if not item.get('action'):
                raise ValueError('请补充' + STEPS[item['kind']] + '的实际操作及参数')
            from src.services.power_setup_execution import prepare_device_step
            preview = prepare_device_step(execution, item)
            self._review('device', preview.pop('summary'), binding=binding, index=index, **preview)
            return
        self.state['stage'] = 'start'
        self._save()
        self.review_step()

    def _change_stage(self, stage):
        self.state.update(stage=stage, draft={}, note='', known='')
        self._save()
        self._log(PROMPTS[stage])

    def confirm(self, token):
        review, self.review = self.review, None
        if not review or token != review['token'] or monotonic() > review['expires']:
            raise ValueError('本步确认已失效，请重新预览')
        kind = review['kind']
        if kind != 'project':
            execution = self._execution()
            if execution._binding() != review['binding']:
                raise ValueError('项目配置已变化，请重新预览')
        if kind == 'project':
            draft = self.state['draft']
            if 'create' in draft:
                values = draft['create']
                if (values['name'].strip(), str(Path(values['directory']).resolve())) != review['project_binding']:
                    raise ValueError('项目保存位置变化，请重新预览')
                key = self.host._execute('wizard_create', (Path(values['directory']), values['name'].strip(),
                                                          dict(test_type='power_cycle')))
            else:
                from src.services.chat_project_configuration import manifest
                row = self._recent(draft['open'])
                key = row['project_id']
                identity = manifest(Path(row['path']), key)
                if (key, identity.revision, row['path']) != review['project_binding']:
                    raise ValueError('候选项目已变化，请重新预览')
                if key not in self.workspace.projects.opened:
                    key = self.host._execute('open', (Path(row['path']),))
            self._check_type(self.host._context(key))
            self.store.set_setting(self._key(''), None)
            self.state['project'] = key
            self._change_stage('environment')
        elif kind == 'environment':
            with self._editor(kind) as (call, draft):
                preview = call('preview', environment_request(draft, self.state['draft']))
                call('save', dict(token=draft.token, confirmation=preview['confirmation']))
            self.state['environment_binding'] = self._environment_identity(execution.context)
            self._change_stage('configuration')
        elif kind == 'configuration':
            with self._editor(kind) as (call, draft):
                values = self._settings(draft)
                self._validate_notice(review['notice'], values['push'])
                call('save', dict(token=draft.token, revision=draft.revision, values=values))
            self.state['notice'] = review['notice']
            self.state['config_binding'] = execution._binding()
            self._change_stage('steps')
            if self.state.get('step_draft'):
                self.state['draft'] = self.state.pop('step_draft')
                self._save()
        elif kind == 'steps':
            self.state['steps'] = [dict(row, status='ready' if row['state'] == 'run' else row['state'])
                                   for row in self.state['draft']['steps']]
            self.state['steps_committed'] = True
            self._save()
            self._log('本批准备步骤已确认')
        elif kind == 'device':
            from src.services.power_setup_execution import dispatch_device_step
            row = self.state['steps'][review['index']]
            operation_id = uuid4().hex
            row.update(status='unknown', request_id=operation_id, request_action=review['action'],
                       job='', preview_pending=review['action'] == 'onu.preview')
            self._save()
            try:
                receipt = dispatch_device_step(execution, review, operation_id)
            except ValueError:
                row['status'] = 'ready'
                self._save()
                raise
            row.update(job=receipt['job_id'], status='running')
            self._save()
            self._log(STEPS[row['kind']] + '已受理，任务 ' + row['job'])
        elif kind == 'start':
            if not self.host._parallel_test_allowed(execution.context, 'pipeline.start',
                    self.host._other_active(self.state['project'])):
                raise ValueError('其它项目有设备任务正在执行，请等待收尾')
            self.state['start_pending'] = True
            self.state['start_request'] = review['execution_token']
            self.state['start_channels'] = self._targets()
            self._save()
            try:
                self.state['job'] = execution.confirm(review['execution_token'])
            except ValueError:
                self.state['start_pending'] = False
                self._save()
                raise
            self.state['start_pending'] = False
            self._change_stage('running')

    def cancel_review(self):
        if self.review and self.review['kind'] == 'start':
            self._execution().discard_confirmation(self.review['execution_token'])
        self.review = None

    def revise(self):
        if (not self.state['project'] or self.probe or self.state['start_pending'] or self.state['job']
                or any(s.get('status') in ('running', 'unknown') for s in self.state['steps'])):
            raise ValueError('当前会话正在运行或存在待核实的任务')
        self.cancel_review()
        self.state['prior_steps'] = self.state['steps']
        self.state['steps'] = []
        self.state['steps_committed'] = False
        self._change_stage('environment')

    def retry(self, index):
        if type(index) is not int or not 0 <= index < len(self.state['steps']):
            raise ValueError('请指定要重新准备的步骤序号')
        step = self.state['steps'][index]
        if step['status'] not in ('failed', 'stopped', 'skipped'):
            raise ValueError('仅可重新准备已有明确失败或停止回执的步骤')
        step['status'] = 'ready'
        step.pop('onu_digest', None)
        self.review = None
        self._save()

    def stop(self):
        execution = self._execution()
        if not self.state['job']:
            raise ValueError('尚无正式挂测任务')
        execution.stop(self.state['job'])

    def reset(self):
        if self.probe or self.state['start_pending'] or (self.state['job'] and self.state.get('active', True)) or any(
                row.get('status') in ('running', 'unknown') for row in self.state['steps']):
            raise ValueError('当前会话已有正式任务或待核实操作，请保留原回执')
        self.review = None
        self.state = self._fresh('')
        self._save()

    def close(self):
        if self.probe:
            self.probe[1].set()
            self.probe = None
        self.review = None

    @staticmethod
    def _public_text(value):
        return json.dumps(public_value(value), ensure_ascii=False, indent=2)

    def view(self):
        stage = self.state['stage']
        review = self.review if self.review and monotonic() <= self.review['expires'] else None
        prompt, project_material = PROMPTS[stage], None
        if stage == 'project':
            draft = self.state['draft']
            if 'create' in draft:
                values = draft['create']
                name, directory = values.get('name', ''), values.get('directory', '')
                if not name.strip():
                    prompt = '新项目叫什么名字？'
                elif not directory.strip():
                    prompt = '新项目保存在哪个文件夹？请提供已存在的本机父目录。'
                else:
                    prompt = '项目资料已收集，请点击“预览本步”核对。'
                project_material = '\n'.join(part for part in (
                    '项目名称：' + name if name else '', '保存位置：' + directory if directory else '') if part)
            elif 'open' in draft:
                try:
                    row = self._recent(draft['open'])
                    project_material = '已选项目：' + row['name'] + '\n保存位置：' + str(row['path'])
                    prompt = '请点击“预览本步”核对所选项目。'
                except ValueError:
                    prompt = '原候选项目已变化，请重新选择项目。'
            if project_material is None:
                rows = self.workspace.recent
                names = [row['name'] for row in rows]
                project_material = '\n'.join('• ' + row['name'] + (
                    '（' + str(row['path']) + '）' if names.count(row['name']) > 1 else '') for row in rows)
                if not rows:
                    prompt = '请告诉我新项目的名称和保存位置。'
                else:
                    project_material = '最近使用的项目：\n' + project_material
            project_material = DiagnosticRedactor().text(project_material)
        return dict(id=self.state['id'], project=self.state['project'], stage=stage, prompt=prompt,
                    project_material=project_material,
                    draft=self._public_text(self.state['draft']), steps=self._public_text(self.state['steps']),
                    note=self.state['note'], busy=bool(self.probe), job=self.state['job'],
                    committed=self.state.get('steps_committed', False),
                    editable_step=bool(self._editable_step()),
                    active=self.state.get('active', True),
                    events=DiagnosticRedactor().text(self.state.get('events', '')),
                    known=self.state.get('known') or ('\n'.join(DOMAINS.values()) if stage == 'configuration' else ''),
                    review={k: review[k] for k in ('token', 'summary')} if review else None)
