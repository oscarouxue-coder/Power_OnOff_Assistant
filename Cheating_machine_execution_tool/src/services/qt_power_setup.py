"""Workspace-worker coordinator for guided power-test preparation."""
from contextlib import contextmanager
from configparser import Error as ConfigError
from copy import deepcopy
import json
from pathlib import Path
import re
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from src.models.project_review import InputRequired
from src.services.ai_store import selected_profile
from src.models.capabilities import CapabilityAuthority, fingerprint, validate_schema
from src.services.capability_jobs import TERMINAL
from src.services.power_setup_plan import (DOMAINS, ENVIRONMENT_FIELDS, NOTICE_SCHEMA, STEPS, check_steps,
    environment_request, merge_settings, public_value, validate_draft_patch, wiring_material)
from src.services.power_setup_questions import NOTICE, PUSH_ANSWERS, configuration_summary, next_question, questions
from src.services.project_profile_store import read_project_profile
from src.utils.ai_redaction import DiagnosticRedactor


OPERATIONS = frozenset(('setup_open', 'setup_send', 'setup_poll', 'setup_read', 'setup_review', 'setup_confirm',
                        'setup_cancel_review', 'setup_reset', 'setup_retry', 'setup_stop', 'setup_revise'))
PROMPTS = {
    'project': '这次挂测想用哪个项目？请回复已有项目名称，或者回复“新建项目”。',
    'environment': '这批有几台样机？请逐台说明实际 VLAN / PC 网卡、样机串口 COM、程控电源 COM 和物理输出口，并提供样机管理 IP。没有调试串口也请明确说明。',
    'configuration': '请核对本批测试配置。',
    'steps': '请确认本批升级、写参、DUT 配置和 ONU 注册各自要执行、已经做过或跳过。不同 DUT 可分别选择。',
    'start': '请预览本批实际检查和指令，然后确认启动。',
    'running': '原挂测任务已受理。',
}
MODEL_REQUEST_FAILED = object()
STAGE_KEYS = {
    'project': {'create', 'open'}, 'environment': ENVIRONMENT_FIELDS,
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
新增测试命令只使用用户逐字提供的命令。按 current_question 理解简短回答，只返回本轮明确的字段，可一次多项。
沿用一个字段就将该字段的已有值放入 values；只有明确整组沿用或全部配置沿用才使用 reviewed。未回答的推送开关必须省略。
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
        self.environment_snapshot = None
        self.environment_revision = None
        self.config_snapshot = None
        self.config_revision = None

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
            raise InputRequired('请选择开关机挂测项目，或在工作台助手中新建开关机挂测项目')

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
        if self.probe:
            raise ValueError('请等待本轮准备信息处理完成')
        if self.state['stage'] == 'configuration':
            self.state['known'] = configuration_summary(self._config_values(), self.state['draft'])
            return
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
            if domain == 'environment':
                self.environment_snapshot = draft.values
                self.environment_revision = (self.state['project'], execution.context.identity.revision)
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
                return dict(fields=DOMAINS, saved=self._public_config(draft.values))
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
        return selected_profile(self.store)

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
            self.state['note_state'] = 'warning'
            self.state['note'] = '测试配置版本已变化，请重新核对。已记录的准备步骤和任务回执保留。'
            self._save()
            return False
        raise ValueError('接线或目标可能已变化，请先核对原任务和实际接线')

    def _config_values(self):
        context = self.workspace.projects.opened.get(self.state['project'])
        if not context:
            raise ValueError('请重新打开原项目后继续核对配置。')
        files = (context.config_dir / name for name in ('test_project_config.ini', 'config.ini',
                 'property_consistency.json', 'command_checks.json'))
        stamps = tuple(path.stat().st_mtime_ns if path.is_file() else None for path in files)
        revision = (context.identity.project_id, context.identity.revision, stamps)
        if revision != self.config_revision:
            with self._editor('configuration') as (_, editor):
                self.config_snapshot = self._public_config(editor.values)
                if not self.config_snapshot['project_info']['project_name'].strip():
                    self.config_snapshot['project_info']['project_name'] = editor.project_name
            self.config_revision = revision
        values = merge_settings(self.config_snapshot, self._configuration_edits())
        if not values['project_info']['project_name'].strip():
            values['project_info']['project_name'] = context.identity.name
        return values

    def current_question(self):
        return next_question(self._config_values(), self.state['draft'])

    def answer_current(self, phrase):
        item = self.current_question()
        if not item:
            return '请核对配置预览后回复「确认本步」。'
        if item.needs_value:
            return '这一项还需要填写。'
        if item.domain == 'notice':
            if item.key == 'destination':
                return self._merge({'notice': {'destination': 'webhook'}})
            if phrase not in PUSH_ANSWERS:
                return '这一项还没有选择，请回复「推送」或「不推送」。'
            return self._merge({'notice': {item.key: PUSH_ANSWERS[phrase]}})
        self.state['draft'].setdefault('checked', {})[item.id] = item.display
        self.state['note'] = ''
        self._save()
        self._log('已核对' + item.label)
        return '已确认' + item.label + '。'

    def model_context(self):
        data = dict(stage=self.state['stage'], draft=self.state['draft'], known=self._inputs())
        if self.state['stage'] == 'configuration':
            item = self.current_question()
            data['current_question'] = item.id if item else ''
        return public_value(data)

    def apply_model_fields(self, text, fields):
        stage = self.state['stage']
        if (stage not in STAGE_KEYS or self.probe or self.review or
                (stage == 'steps' and self.state.get('steps_committed') and not self._editable_step())):
            raise ValueError('当前步骤等待预览、确认或任务回执。')
        if stage == 'environment' and isinstance(fields, dict):
            return self._merge(fields)
        if not isinstance(fields, dict) or set(fields) - STAGE_KEYS[stage] or public_value(fields) != fields:
            raise ValueError('本轮准备字段无效，请核对当前阶段。')
        if stage == 'project' and self._project_input(text):
            return
        if stage == 'configuration' and fields.get('notice'):
            validate_draft_patch(stage, fields)
            notice = dict(fields['notice'])
            if {'retry', 'failure'} <= notice.keys():
                item = self.current_question()
                retry = bool(re.search(r'重试|重跑|重测|再试', text))
                failure = bool(re.search(r'最终|最后|彻底|失败', text))
                both = re.search(r'两[项种个者]|都.{0,3}(推送|通知|发消息)', text)
                if not both and not (retry and failure):
                    key = item.key if item and item.domain == 'notice' else ''
                    if retry or failure:
                        key = 'retry' if retry else 'failure'
                    notice = {k: v for k, v in notice.items() if k == key or k == 'destination'}
            fields = dict(fields, notice=notice)
        if stage == 'configuration' and fields.get('reviewed'):
            # A single field answer cannot confirm its entire configuration page.
            bulk = re.search(r'全部|整[组页项]|所有|整套|都|七[个项]', text)
            all_pages = re.search(r'全部配置|所有配置|七[个项]|配置全[部都]', text)
            validate_draft_patch(stage, fields)
            names = [d for d in fields['reviewed'] if d in DOMAINS and
                     (all_pages or DOMAINS[d].split('：')[0].lower() in text.lower())]
            fields = dict(fields, reviewed=names if bulk else [])
        return self._merge(fields)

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
        from src.core.ai_client import DiagnosticModelClient
        profile = self._profile()
        if not profile or not profile.model:
            raise ValueError('请先打开「Ai助手 → 模型连接…」配置模型')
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
        self.probe = (thread, stop, reply, stage, self.state['id'], profile)
        thread.start()
        self.state['note_state'] = 'running'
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
        if self.select_recent_project(message):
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

    def recent_project_list(self, name=None):
        rows = self.workspace.recent
        if name is not None:
            rows = [row for row in rows if row['name'] == name]
        if not rows:
            return self.workspace.recent_error or '暂无最近使用的项目。'
        names = [row['name'] for row in rows]
        return '最近使用的项目：\n' + '\n'.join('• ' + row['name'] + (
            '（' + str(row['path']) + '）' if names.count(row['name']) > 1 else '') for row in rows)

    def show_recent_projects(self):
        self.state['show_recent'] = True
        self._save()
        return self.recent_project_list()

    def select_recent_project(self, message):
        choice = re.sub(r'^(?:请)?(?:使用|选择|打开|切换到|切换)(?:已有项目|项目)?\s*', '', message)
        for value in dict.fromkeys((message, choice)):
            rows = [row for row in self.workspace.recent if value in (
                row['name'], row['project_id'], row['name'] + '（' + str(row['path']) + '）')]
            if rows:
                break
        if not rows:
            return False
        self.cancel_review()
        if len(rows) == 1:
            self._merge({'open': rows[0]['project_id']})
        else:
            self.state['ambiguous_project'] = rows[0]['name']
            self.state['note_state'] = 'required'
            self.state['note'] = '有多个同名项目，请回复项目名称和括号中的保存位置。'
            self._save()
        return True

    def _merge(self, change):
        stage = self.state['stage']
        if (not isinstance(change, dict) or stage != 'environment' and
                (set(change) - STAGE_KEYS[stage] or public_value(change) != change)):
            raise ValueError('草稿有不支持的字段或包含凭据，请重新提供本轮配置')
        change = deepcopy(change)
        validate_draft_patch(stage, change)
        if stage == 'configuration' and 'values' in change:
            change['values'] = {domain: values for domain, values in change['values'].items() if values}
        if stage != 'project':
            change = {key: value for key, value in change.items() if value not in ({}, [])}
        if not change:
            self.state['note_state'] = 'info'
            self.state['note'] = '本轮尚未提取到新的准备信息。'
            self._save()
            return '本轮没有更新挂测草稿。'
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
                    raise InputRequired('请选择已有项目名称')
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
                indexed = {number: row for number, row in indexed.items() if number in incoming}
            for number, row in incoming.items():
                indexed[number] = dict(indexed.get(number, {}), **row)
            saved['rows'] = list(indexed.values())
        if stage == 'configuration':
            edits = change.pop('values', {})
            if edits:
                if 'command_checks' in edits or 'items' in edits.get('order', {}):
                    raise ValueError('请在「测试项配置 → 测试项」添加或修改命令检测项')
                from src.services.qt_configuration_service import editor_values_schema
                schemas = editor_values_schema()['properties']
                with self._editor(stage) as (_, draft):
                    merged = merge_settings(self._settings(draft), edits)
                    for domain in edits:
                        validate_schema(merged[domain], schemas[domain], domain)
                    if 'property_consistency' in edits:
                        from src.models.property_consistency import validate
                        properties = edits['property_consistency']
                        if 'enabled' in properties:
                            raise ValueError('请在「测试项配置 → 测试项」按检测项设置启用状态')
                        normalized = validate(merged['property_consistency'])
                        if 'items' in properties:
                            properties['items'] = normalized['items']
            edits_by_domain = saved.setdefault('values', {})
            reviewed = set(saved.get('reviewed', ()))
            if reviewed.intersection(edits):
                checked = saved.setdefault('checked', {})
                for item in questions(self._config_values(), saved):
                    if item.domain in reviewed.intersection(edits):
                        checked[item.id] = item.display
            for domain, values in edits.items():
                edits_by_domain.setdefault(domain, {}).update(values)
                reviewed.discard(domain)
            reviewed.update(change.pop('reviewed', []))
            if reviewed - DOMAINS.keys():
                raise ValueError('测试配置标签未识别')
            saved['reviewed'] = sorted(reviewed)
            notice_changes = change.get('notice', {})
            if notice_changes:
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
        if stage == 'project':
            self.state.pop('show_recent', None)
            self.state.pop('ambiguous_project', None)
        self.state['draft'] = saved
        self.state['note_state'] = 'warning'
        self.state['note'] = '' if stage in ('project', 'configuration') else '已收集本轮信息，请核对草稿'
        self._save()
        if stage == 'configuration':
            updates = [NOTICE[key] + ('推送' if notice_changes[key] else '不推送')
                       for key in ('retry', 'failure') if key in notice_changes]
            receipt = '已记下，' + '，'.join(updates) + '。' if updates else '已更新本批配置草稿。'
            self._log(receipt)
            return receipt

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
            from src.services.ai_store import current_profile, same_model_connection
            profile = current_profile(self.store, binding)
            if (not stop.is_set() and session == self.state['id'] and stage == self.state['stage']
                    and same_model_connection(profile, binding)):
                if replies and replies[0] is MODEL_REQUEST_FAILED:
                    self.state['note_state'] = 'error'
                    self.state['note'] = '模型请求失败，请重试或检查模型连接。'
                else:
                    try:
                        if not replies or replies[0] is None:
                            raise ValueError('模型回复格式不正确')
                        self._merge(replies[0])
                    except (ValueError, KeyError, AttributeError, TypeError):
                        self.state['note_state'] = 'required'
                        self.state['note'] = '这轮信息未能识别，请按当前问题补充。'
            else:
                self.state['note_state'] = 'warning'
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
                self.state['note_state'] = result['state']
                self.state['note'] = note
                self.state['active'] = result['state'] not in TERMINAL
                self.state['events'] = '\n'.join(f'{stage} · {line}' for stage, line in reversed(rows))

    def _review(self, kind, summary, **values):
        self.review = dict(token=uuid4().hex, kind=kind, summary=summary,
                           expires=monotonic() + 120, **values)

    def preview_collected(self):
        stage, draft = self.state['stage'], self.state['draft']
        if stage == 'project' and self.state.get('ambiguous_project'):
            return
        if self.review or self.probe or stage == 'running' or self.state.get('start_pending'):
            return
        if stage == 'environment' and not self.view().get('wiring'):
            return
        if stage == 'configuration' and not draft:
            return
        if stage == 'project' and 'open' not in draft:
            creation = draft.get('create', {})
            if not creation.get('name') or not creation.get('directory'):
                return
        if stage == 'steps' and any(row['status'] in ('running', 'unknown') for row in self.state['steps']):
            return
        try:
            if stage == 'configuration' and self.current_question():
                return
            self.review_step()
        except ValueError as error:
            # A partial draft stays editable. Keep the specific missing fields or validation failure.
            self.state['note_state'] = 'error'
            self.state['note'] = str(error)
        else:
            if self.review:
                self.state['note'] = ''

    def review_stop(self, project_name):
        job = self.state['job']
        if not job or not self.state.get('active', True):
            raise ValueError('当前没有运行中的挂测任务。')
        self._review('stop', f'安全停止「{project_name}」的挂测任务 {job}，等待原任务收尾。',
                     job=job, project=self.state['project'])

    def review_step(self):
        stage = self.state['stage']
        draft = self.state['draft']
        if stage == 'project':
            if self.state.get('ambiguous_project'):
                raise ValueError('有多个同名项目，请先选择保存位置。')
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
                target = self._recent(draft['open'])
                identity = self._recent_identity(target)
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
            table = [execution.context.identity.name, '共享管理 IP：' + outcome['device_ip'],
                     'DUT\tVLAN / 网卡\t调试串口\t电源 COM\t物理输出\tPC 源 IP']
            for dut, vlan, serial, source, power in outcome['mappings']:
                port, _, channel = power.partition(' / ')
                table.append('\t'.join((dut, vlan, serial or '按原VLAN映射', port or '无', channel or '无', source)))
            self._review(stage, outcome['summary'] + candidates, binding=binding,
                         wiring_summary='\n'.join(table) + outcome['notes'] + candidates)
        elif stage == 'configuration':
            item = self.current_question()
            if item:
                raise ValueError(item.prompt)
            notice = dict(destination='webhook')
            notice.update(draft.get('notice', {}))
            if not {'retry', 'failure'} <= notice.keys():
                raise ValueError('请分别明确「重试时是否推送」和「最终失败时是否推送」')
            validate_schema(notice, NOTICE_SCHEMA)
            with self._editor(stage) as (_, values):
                settings = self._settings(values)
                public = self._public_config(settings)
                item = next_question(public, draft)
                if item:
                    self.config_revision = None
                    raise ValueError(item.prompt)
                if 'property_consistency' in settings:
                    from src.models.property_consistency import validate
                    validate(settings['property_consistency'], require_credentials=True, telnet=settings['telnet'])
                execution.configuration._capture(settings, execution.context.config_dir)
                self._validate_notice(notice, settings['push'])
                summary = configuration_summary(public, draft)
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
        values = merge_settings(draft.values, self._configuration_edits())
        if 'property_consistency' in values:
            from src.models.property_consistency import validate
            values['property_consistency'] = validate(values['property_consistency'])
        if not values['project_info']['project_name'].strip():
            values['project_info']['project_name'] = draft.project_name
        return values

    def _configuration_edits(self):
        edits = deepcopy(self.state['draft'].get('values', {}))
        if 'order' in edits:
            edits['order'].pop('items', None)
        edits.pop('command_checks', None)
        edits.get('property_consistency', {}).pop('enabled', None)
        return edits

    @staticmethod
    def _public_config(values):
        visible = public_value(values)
        visible['order'].pop('items', None)
        checks = visible.pop('command_checks', {}).get('items', ())
        visible['order']['enabled_command_checks'] = sum(bool(row['enabled']) for row in checks)
        return visible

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
            raise InputRequired('请选择唯一的项目名称，同名时请核对保存位置')
        return rows[0]

    @staticmethod
    def _recent_identity(row):
        from src.services.chat_project_configuration import manifest
        try:
            return manifest(Path(row['path']), row['project_id'])
        except FileNotFoundError:
            raise ValueError(f"找不到「{row['name']}」的项目文件，请核对保存位置或重新选择项目。") from None
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ValueError(f"无法读取「{row['name']}」的项目资料：{error}。请重新选择项目。") from error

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
        self.config_revision = None
        self.state.update(stage=stage, draft={}, note='', known='')
        self._save()
        self._log(PROMPTS[stage])

    def confirm(self, token):
        review, self.review = self.review, None
        if not review or token != review['token'] or monotonic() > review['expires']:
            raise ValueError('本步确认已失效，请重新预览')
        kind = review['kind']
        if kind == 'stop':
            if (review['project'] != self.state['project'] or review['job'] != self.state['job']
                    or not self.state.get('active', True)):
                raise ValueError('挂测任务已变化，请核对当前任务。')
            self.stop()
            return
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
                row = self._recent(draft['open'])
                key = row['project_id']
                identity = self._recent_identity(row)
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
            if self.state.get('ambiguous_project'):
                prompt = '请选择同名项目的保存位置。'
                project_material = self.recent_project_list(self.state['ambiguous_project'])
            elif self.state.get('show_recent') and not self.review:
                prompt = PROMPTS['project'] if self.workspace.recent else '请告诉我新项目的名称和保存位置。'
                project_material = ''
            elif 'create' in draft:
                values = draft['create']
                name, directory = values.get('name', ''), values.get('directory', '')
                if not name.strip():
                    prompt = '新项目叫什么名字？'
                elif not directory.strip():
                    prompt = '新项目保存在哪个文件夹？请提供已存在的本机父目录。'
                else:
                    prompt = '项目资料已收集。'
                project_material = '\n'.join(part for part in (
                    '项目名称：' + name if name else '', '保存位置：' + directory if directory else '') if part)
            elif 'open' in draft:
                try:
                    row = self._recent(draft['open'])
                    project_material = '已选项目：' + row['name'] + '\n保存位置：' + str(row['path'])
                    prompt = '请重新选择项目。' if self.state['note'] else '请核对所选项目。'
                except ValueError:
                    prompt = '原候选项目已变化，请重新选择项目。'
            if project_material is None:
                project_material = self.recent_project_list()
                if not self.workspace.recent:
                    prompt = '请告诉我新项目的名称和保存位置。'
            project_material = DiagnosticRedactor().text(project_material)
        question_id = ''
        if stage == 'configuration':
            try:
                item = self.current_question()
                question_id = fingerprint((self.state['id'], item.id, item.display)) if item else ''
                prompt = item.prompt if item else self.state['note'] or '配置已核对，请回复「预览本步」。'
            except (ValueError, OSError, ConfigError) as error:
                prompt = str(error)
        wiring = None
        if stage == 'environment':
            context = self.workspace.projects.opened.get(self.state['project'])
            revision = (self.state['project'], context.identity.revision) if context else None
            if revision != self.environment_revision:
                from src.services.qt_channel_configuration import channel_environment
                try:
                    self.environment_snapshot = channel_environment(context.config_dir) if context else None
                except (ValueError, OSError, ConfigError):
                    self.environment_snapshot = None
                self.environment_revision = revision
            saved = self.environment_snapshot or {}
            if self.state['draft'] or any(row['enabled'] for row in saved.get('channels', ())):
                wiring, prompt = wiring_material(self.state['draft'], self.environment_snapshot)
        return dict(id=self.state['id'], project=self.state['project'], stage=stage, prompt=prompt, wiring=wiring,
                    project_material=project_material, question_id=question_id,
                    draft=self._public_text(self.state['draft']), steps=self._public_text(self.state['steps']),
                    note=self.state['note'], note_state=self.state.get('note_state', 'info'), busy=bool(self.probe), job=self.state['job'],
                    committed=self.state.get('steps_committed', False),
                    editable_step=bool(self._editable_step()),
                    active=self.state.get('active', True),
                    events=DiagnosticRedactor().text(self.state.get('events', '')),
                    known='' if stage == 'configuration' and self.state.get('known', '').lstrip().startswith('{')
                    else self.state.get('known', ''),
                    review={k: review[k] for k in ('token', 'summary', 'wiring_summary') if k in review} if review else None)
