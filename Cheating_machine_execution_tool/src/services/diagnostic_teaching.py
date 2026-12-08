"""Operator-only commands in a project incident conversation."""
import re
from dataclasses import asdict
from uuid import uuid4

from src.models.ai_diagnostics import DiagnosticEvent
from src.models.capabilities import CapabilityAuthority, CapabilitySpec, fingerprint, object_schema
from src.models.ai_session_scope import source_identity
from src.services.diagnostic_incidents import evaluate, matched_conditions, presentation, render_steps
from src.services.diagnostic_methods import CONDITIONS, SCENARIOS, STEPS, TITLES, effective_steps, named_steps


GUIDE = '可发送「修订步骤 接口回显、启动时序」「如果接口缺失，先看串口现场」「适用范围 本型号」「回放排查方法」「确认启用方法」「停用方法」或「恢复上一版方法」。'


CORRECTION = re.compile(r'^(?:纠正|补充|现场检查)|先看|先查|先核对|先比较|优先检查|先别猜|你判断错了')
METHOD_COMMANDS = {'查看现场', '整理排查方法', '查看排查方法', '回放排查方法', '确认启用方法', '停用方法', '恢复上一版方法'}


def replay(data, draft):
    pair = [data['rows'], data.get('normal', ())]
    if not all(pair):
        raise ValueError('已保留方法草稿，缺少正常或易混淆对照。可在同项目使用「对照事件 事件编号」指定独立材料。')
    return '\n\n'.join(title + ' · ' + evaluate(draft['scenario'], sample) + '\n' + render_steps(effective_steps(draft, matched_conditions(sample)), sample)
        for title, sample in zip(('异常现场', '独立对照'), pair))


class IncidentTeaching:
    def __init__(self, incidents):
        self.incidents = incidents
        self.store = incidents.store
        self.methods = incidents.methods
        self.registered = False

    def operator_input(self, execution, session, text):
        text = text.strip()
        if not session.get('source_report_id') or not (
                text in METHOD_COMMANDS or text.startswith(('对照事件 ', '修订步骤 ', '适用范围 '))
                or (session.get('incident_method_draft') and text.startswith('如果')) or CORRECTION.search(text)):
            return None
        try:
            incident = self.store.report(session['source_report_id']).get('incident')
        except ValueError:
            return None
        if not incident:
            return None
        registry = execution.instance_registry()
        name = 'diagnostics.qt.incident_teaching'
        if not self.registered:
            schema = object_schema({'report': {'type': 'string', 'minLength': 1, 'maxLength': 100},
                                    'text': {'type': 'string', 'minLength': 1, 'maxLength': 10000}}, ('report', 'text'))
            registry.register(CapabilitySpec(name, '现场带教', '核对本机当前报告会话；回放及确认同平台只读方法。',
                schema, self._authorized, risk='modify', sources=('gui',)))
            self.registered = True
        auth = CapabilityAuthority('local-operator:' + execution.context.identity.project_id,
            session['id'], uuid4().hex, (session['target']['channel'],), source='gui', approved=True)
        return execution.capabilities.execute(name, {'report': session['source_report_id'], 'text': text}, auth)

    def _authorized(self, arguments, authority):
        session = self.store.chat(authority.session_id)
        if (session.get('source_report_id') != arguments['report'] or
                source_identity(session.get('source')) != source_identity(None)):
            raise ValueError('带教须绑定本机操作员的报告会话')
        authority.check((session['target']['channel'],), 'modify')
        return self.handle(session, arguments['text'])

    def suggest(self, data):
        current = self.methods.matching(data['scope'].get('software_platform', ''), data['scenario'], data['scope']) or {}
        return named_steps(' '.join(data['notes'])) or list(current.get('steps') or SCENARIOS[data['scenario']])

    def handle(self, session, text):
        rid = session.get('source_report_id')
        if not rid:
            return None
        try:
            report = self.store.report(rid)
        except ValueError:
            return None
        data = report.get('incident')
        if not data:
            return None
        text = text.strip()
        sid = session['id']
        scenario = data['scenario']
        platform = data['scope'].get('software_platform', '')
        draft = session.get('incident_method_draft')
        if text == '查看现场':
            return presentation(data)
        if text.startswith('对照事件 '):
            other_id = text.split(maxsplit=1)[1]
            other_report = self.store.report(other_id)
            other = other_report.get('incident')
            if (not other or other_id == rid or report['channel'] != other_report.get('channel') or
                    scenario != other['scenario'] or
                    other['scope'].get('software_platform', '').casefold() != platform.casefold()):
                raise ValueError('请选择同平台、同场景的另一份项目事件')
            self.incidents.update(rid, lambda row: row.update(normal=other['rows'], normal_id=other_id))
            return '已关联独立对照材料，请重新回放。'
        if text in ('整理排查方法', '查看排查方法'):
            current = self.methods.matching(platform, scenario, data['scope'], include_inactive=True) or {}
            latest = self.methods.latest(platform, scenario) or {}
            if text == '查看排查方法':
                return ('当前平台方法 v' + str(current['version']) + (' 已启用' if current['active'] else ' 已停用')
                        + '\n' + ' → '.join(current['steps']) if current else '本平台没有已保存的该场景方法。') + '\n' + GUIDE
            if not platform:
                raise ValueError('此批次没有软件平台；可保留案例，请在项目向导补录后用新批次带教。')
            steps = self.suggest(data)
            draft = dict(platform=platform, scenario=scenario, steps=steps, source=rid,
                         active=True, restrictions=dict(current.get('restrictions', {})), rules=list(current.get('rules', [])),
                         expected=latest.get('version', 0))
            self.store.update_chat(sid, incident_method_draft=draft, incident_replay='')
            return '排查方法草稿 · ' + platform + ' · ' + TITLES[scenario] + '\n' + ' → '.join(steps) + '\n' + GUIDE
        if text.startswith('如果') and draft:
            parts = re.split(r'[，,]|就先|就查', text[2:], maxsplit=1)
            condition = parts[0].strip()
            steps = named_steps(parts[1]) if len(parts) == 2 else []
            if condition not in CONDITIONS or CONDITIONS[condition][0] != scenario or not steps:
                options = '、'.join(k for k, v in CONDITIONS.items() if v[0] == scenario)
                raise ValueError('请用「如果条件，先看步骤」；本场景条件：' + options + '。可选步骤：' + '、'.join(STEPS))
            draft['rules'] = [rule for rule in draft['rules'] if rule['when'] != condition] + [dict(when=condition, then=steps)]
            self.store.update_chat(sid, incident_method_draft=draft, incident_replay='')
            return '已加入判断分支：' + condition + ' → ' + '、'.join(steps) + '。请重新回放。'
        if text.startswith('修订步骤 ') or text.startswith('适用范围 '):
            if not draft:
                raise ValueError('请先整理排查方法')
            if text.startswith('修订步骤 '):
                steps = re.split(r'[、，,→\s]+', text.split(maxsplit=1)[1])
                if not steps or not all(name in STEPS for name in steps):
                    raise ValueError('可选只读步骤：' + '、'.join(STEPS))
                draft['steps'] = list(dict.fromkeys(steps))
            else:
                key = {'本型号': 'model', '本固件': 'software_version', '本测试类型': 'test_type',
                       '同平台': ''}.get(text.split(maxsplit=1)[1])
                if key is None or (key and not data['scope'].get(key)):
                    raise ValueError('请指定同平台、本型号、本固件或本测试类型，并核对批次资料')
                if key:
                    draft['restrictions'][key] = data['scope'][key]
                else:
                    draft['restrictions'] = {}
            self.store.update_chat(sid, incident_method_draft=draft, incident_replay='')
            return '已更新草稿。步骤 ' + ' → '.join(draft['steps']) + '；范围 ' + str(draft['restrictions'] or platform)
        if text in ('回放排查方法', '确认启用方法'):
            if not draft:
                raise ValueError('请先整理排查方法')
            preview = replay(data, draft)
            stamp = fingerprint([draft, data['rows'], data['normal']])
            if text == '回放排查方法':
                self.store.update_chat(sid, incident_replay=stamp)
                return preview + '\n核对后可发送「确认启用方法」，同平台项目可直接使用。'
            if stamp != session.get('incident_replay'):
                raise ValueError('尚未回放或证据已变化，请重新回放')
            record = dict(draft)
            expected = record.pop('expected')
            value = self.methods.publish(record, expected)
            self.store.update_chat(sid, incident_method_draft=None, incident_replay='')
            return f'已启用 {platform} · {TITLES[scenario]} v{value["version"]}'
        if text in ('停用方法', '恢复上一版方法'):
            current = self.methods.matching(platform, scenario, data['scope'], include_inactive=True)
            if not current:
                raise ValueError('本平台暂无已保存方法')
            record = self.methods.change_state(current, text == '恢复上一版方法')
            return '平台方法已更新为 v' + str(record['version']) + ('，已启用。' if record['active'] else '，已停用。')
        if CORRECTION.search(text):
            note = self.incidents.d.redactor.text(text[:1500])
            steps = named_steps(note)
            def correct(event):
                event['notes'] = (event['notes'] + [note])[-24:]
                event['next_steps'] = steps
                event['notes_version'] = event.get('notes_version', 0) + 1
            data = self.incidents.update(rid, correct)
            reply = '已记录本次带教。\n' + render_steps(steps or SCENARIOS[scenario], data['rows'])
            d = self.incidents.d
            with d.lock:
                target = d.targets.get(report['channel'])
                if (d.run_active and d.trigger.enabled and report['run_id'] == d.run_id and target
                        and target.channel in d.trigger.policy.channels and asdict(target) == report['target']
                        and not data.get('recovered') and not d.monitor.pause_reason):
                    if rid not in d.monitor_jobs:
                        event = DiagnosticEvent(d.run_id, target.channel, scenario, 'error', TITLES[scenario], data['cycle'])
                        d.submit(note, target.channel, 'deep', event, automatic=True, incident_id=rid)
                    return reply + '\n已将指示交给本事件的监控队列。'
            return reply + '\n当前仅分析留存材料。'
        return None
