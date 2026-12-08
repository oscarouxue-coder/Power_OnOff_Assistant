"""Native workspace and project conversations share this local skill dispatcher."""
import re
import sqlite3
from threading import Event, Thread

from src.models.ai_session_scope import DUT_REFERENCE
from src.models.capabilities import CapabilitySpec, object_schema
from src.services.capability_registry import CapabilityRegistry
from src.services.native_skill_catalog import (SKILL_IDS, catalog, classify, draft_from, effective, history,
                                              night_followup, normal, presentation, save_revision, teaching)
from src.services.native_skill_evidence import night_reader, readiness, upgrade_receipts, upgrade_report
from src.services.workspace_model_turn import Decision


_SCOPE = re.compile(r'本机通用|本机各项目|所有项目通用|全部项目通用')
_MANAGE = re.compile(r'^(查看技能|回放技能|修订技能|停用技能|恢复上一版(?:技能)?|恢复技能上一版)\s*[：:]?\s*(.*)$')
_VERSION = re.compile(r'目标(?:软件)?版本\s*(?:是|为|[：:])?\s*([A-Za-z0-9][\w.+-]{0,99})')
_MISSING_TRIGGER = re.compile(r'(?:请)?(?:以后|今后)(?:我问[，,：:]\s*|都)?(先(?:报|列|看)(?:掉线次数|观测不足|参测目标|配置缺项|逐台版本).*)')
_TRIGGER_REPLY = re.compile(r'(?:触发)?问法(?:是|为|[：:])\s*(.+?)(?:[，,。]\s*(' + _SCOPE.pattern + r'))?[。]?')
_SESSION_RECALL = re.compile(r'(?:那|如果)?(?:下次|下回)?(?:重新|再)?(?:新开|换个?|换一个|开个|开一个)?'
                             r'新?(?:会话|对话|聊天)(?:时|之后|以后|后)?[，,]?\s*(?:你)?还(?:会|能)?记(?:住|得)(?:这条教法)?[吗么呢?？][？?。]?')


def teaching_question(text):
    """Recognize questions about teaching preferences, separately from instructions to save one."""
    text = re.sub(r'[「“《"][^」”》"\n]*[」”》"]', '', text)
    if not re.search(r'[?？]|[吗么呢][。！!]?\s*$|能不能|可不可以|会不会|怎么|如何|是否', text):
        return False
    return bool(re.search(r'(?:记录|记住|保存|学习|记得|记下).{0,15}(?:技能|教法|习惯|偏好|我的问法)'
                          r'|(?:技能|教法|习惯|偏好).{0,15}(?:记住|保存|教给|跨会话|复用)'
                          r'|(?:我(?:能|可以|该|怎么|如何|能不能|可不可以)|怎么才能)教你(?:[吗呢么?？。！!]|$)', text))


def project_skill_message(text, aliases, has_review, has_version):
    """Route a linked device/business conversation only when this is a skill turn."""
    return bool(classify(text, catalog().values()) or normal(text) in aliases or teaching(text) or teaching_question(text)
                or _SESSION_RECALL.fullmatch(text.strip()) or _MISSING_TRIGGER.fullmatch(text.strip())
                or _TRIGGER_REPLY.fullmatch(text.strip())
                or _MANAGE.fullmatch(text.strip()) or text.strip() in
                ('技能列表', '我的技能', '确认保存技能', '确认技能', '取消技能草稿')
                or has_version and _VERSION.fullmatch(text.strip(' 。'))
                or has_review and night_followup(text))


class WorkspaceSkills:
    def __init__(self, chat):
        self.chat = chat
        self.registry = CapabilityRegistry()
        self.registry.register(CapabilitySpec('native.skills.use', '使用原生助手技能', '按已登记的只读工作流核对当前项目。',
            object_schema({'skill': dict(type='string', enum=list(SKILL_IDS))}, ('skill',)),
            self._execute, sources=('local',)))

    def stores(self, project):
        host = self.chat.host
        stores = []
        if project and project in host._service.projects.opened and project not in host._project_closes:
            stores.append(('本项目', host._models().store(host._context(project))))
        stores.append(('本机通用', self.chat.store))
        return stores

    def skills(self, project):
        stores = self.stores(project)
        return tuple(effective(name, stores) for name in SKILL_IDS)

    def scope_for(self, row, text):
        named = self.named_projects(text, self.chat.projects())
        return named[0].project_id if len(named) == 1 else '' if named or row.get('public_target') else row.get('project', '')

    @staticmethod
    def named_projects(text, projects):
        from src.services.qt_workspace_chat import project_match
        quoted = re.findall(r'《([^《》]+)》', text)
        if quoted:
            return tuple(p for p in projects if p.name in quoted or p.project_id in quoted)
        qualified = re.sub(r'当前项目|本项目|这个项目|该项目', '', text)
        return tuple(p for p in project_match(text, projects)[1]
                     if not re.fullmatch(DUT_REFERENCE, p.name, re.I) or any(mark in qualified for mark in
                        ('项目' + p.name, p.name + '项目')))

    def context(self, row, text):
        return [dict(skill=s.name, title=s.title, description=s.description, examples=list(s.examples[:6]))
                for s in self.skills(self.scope_for(row, text))]

    def teaching_guide(self, row):
        project = row.get('project') if not row.get('public_target') else ''
        host = self.chat.host
        if project in host._service.projects.opened and project not in host._project_closes:
            scope = '默认保存在当前项目，教法末尾加“本机通用”可供本机其他项目使用。'
        else:
            scope = '当前未选项目，可以先选项目，或在教法末尾加“本机通用”。'
        return ('可以保存已有技能的新问法、输出顺序和同批对照偏好。你核对草稿并回复“确认保存技能”后，'
                '新会话也能复用。只说“这次”的要求仅本轮生效。' + scope)

    def aliases(self, row):
        if not row or not row.get('active_link') or row.get('engine') != 'native' or row.get('public_target'):
            return ()
        return tuple(normal(a) for s in self.skills(row['active_link']) for a in s.examples)

    def recognize(self, row, text):
        project = self.scope_for(row, text)
        pending = row.get('skill_version_query') or {}
        if _VERSION.fullmatch(text.strip(' 。')) and pending:
            return 'upgrade-check'
        if row.get('qt_incident_review') and night_followup(text):
            return 'night-review'
        return classify(text, self.skills(project))

    def followup_project(self, row, text):
        project = ''
        if _VERSION.fullmatch(text.strip(' 。')) and row.get('skill_version_query'):
            saved = row['skill_version_query']
            if row.get('project', '') != saved.get('default_project'):
                raise ValueError('默认项目已变化，请重新发起升级核对。')
            project = saved['project']
        elif night_followup(text):
            binding = (row.get('qt_incident_review') or {}).get('binding') or []
            if binding:
                project = binding[0]['project_id']
                if row.get('skill_night_default') != row.get('project', ''):
                    raise ValueError('默认项目已变化，请重新发起夜间复盘。')
        if project:
            target = next((p for p in self.chat.projects() if p.project_id == project), None)
            if target is None:
                raise ValueError('原项目已关闭，请重新选择。')
            return target

    def management(self, row, text):
        if teaching_question(text):
            return self.teaching_guide(row)
        if _SESSION_RECALL.fullmatch(text):
            last = self.chat._recent_messages(row['id'], limit=1)
            if last and last[0].get('skill_management'):
                return self.teaching_guide(row)
        project = '' if row.get('public_target') else row.get('project', '')
        sid = row['id']
        missing = _MISSING_TRIGGER.fullmatch(text)
        if missing and not re.search(r'[？?]|[吗呢][。！!]?$', text):
            rules = self.chat.redactor.text(missing[1])
            self.chat.store.update_chat(sid, skill_trigger_request=dict(project=project, rules=rules), skill_draft=None)
            return '以后用哪句问法触发这条教法？请回复“问法是……”并填入你想用的说法。'
        trigger_request = row.get('skill_trigger_request')
        reply = _TRIGGER_REPLY.fullmatch(text) if trigger_request else None
        if reply and trigger_request['project'] != project:
            return '项目已切换，请回到原项目补充问法，或重新描述教法。'
        match = teaching(text)
        teach = match.groups() if match else None
        if reply:
            teach = (reply[1], trigger_request['rules'] + (reply[2] or ''))
        command = _MANAGE.fullmatch(text.strip())
        confirm = text.strip() in ('确认保存技能', '确认技能', '取消技能草稿')
        if not teach and re.match(r'^(?:请)?(?:以后|下次|今后)(?:当)?我(?:问|说)', text.strip()):
            return '请按“以后我问「通用问法」，先……再……”描述教法。'
        if not (teach or command or confirm or text.strip() in ('技能列表', '我的技能', '查看技能列表')):
            return None
        stores = self.stores(project)
        skills = self.skills(project)
        pending = row.get('skill_draft')
        if confirm:
            if trigger_request and not pending:
                if text.strip() == '取消技能草稿':
                    self.chat.store.update_chat(sid, skill_trigger_request=None)
                    return '已取消本次教法。'
                return '还缺少触发问法，请回复“问法是……”后核对草稿。'
            if not pending:
                return '当前会话没有待确认的技能草稿。'
            if text.strip() == '取消技能草稿':
                self.chat.store.update_chat(sid, skill_draft=None)
                return '已取消本次技能草稿。'
            if pending['project'] != project:
                return '项目已切换，请回到原项目核对技能草稿。'
            destination = dict(stores).get(pending['scope'])
            if destination is None:
                return '原项目已关闭，请重新打开后核对草稿。'
            save_revision(destination, pending['name'], pending['expected'], pending['data'])
            self.chat.store.update_chat(sid, skill_draft=None)
            return f"已保存{pending['scope']}技能「{catalog()[pending['name']].title}」修订 {pending['expected'] + 1}。"
        scope = '本机通用' if _SCOPE.search(teach[1] if teach else text) else '本项目'
        from src.services import workspace_power_rounds as rounds
        if command:
            operand = _SCOPE.sub('', command[2]).strip(' ：:')
            if operand in (rounds.METHOD, rounds.TITLE):
                ops = {'修订技能': 'revise', '停用技能': 'disable', '恢复上一版': 'restore',
                       '恢复上一版技能': 'restore', '恢复技能上一版': 'restore'}
                if command[1] in ops:
                    return rounds.method_action(self.chat, row, dict(operation=ops[command[1]], shared=scope == '本机通用'))
                revisions = history(dict(stores)[scope], rounds.METHOD) if scope in dict(stores) else []
                if not revisions:
                    return '该范围没有已确认的开关机方法。'
                version = revisions[-1]
                return f'{rounds.TITLE} · {scope} v{len(revisions)} · ' + ('启用' if version['enabled'] else '停用') + '\n' + ' → '.join(version['steps'])
            skill = next((s for s in skills if operand in (s.title, s.name, *s.examples)), None)
            if not skill and (operand or command[1] != '查看技能'):
                return '请指定技能名称：' + '、'.join(s.title for s in skills)
            if skill:
                if command[1] == '回放技能':
                    active = self.skills('') if _SCOPE.search(command[2]) else skills
                    skill = next(s for s in active if s.name == skill.name)
                    store = dict(stores).get(skill.scope)
                    if not store:
                        return '当前采用内置技能；请先确认一条教法，再回放它的触发问法。'
                    replay = history(store, skill.name)[-1].get('replay')
                    if not replay:
                        return '该修订没有保存回放样例。'
                    hit = classify(replay['question'], active) == replay['skill']
                    order = list(skill.sections) == replay['sections']
                    return ('教法回放 · ' + ('通过' if hit and order else '需要核对') + '\n原问法：' + replay['question'] +
                            '\n技能匹配：' + ('通过' if hit else '不同') + ' · 输出顺序：' + ('通过' if order else '不同') +
                            '\n实际查询时需核对：' + replay['evidence'] + '。本次只回放问法和顺序。')
                if command[1] == '查看技能':
                    if _SCOPE.search(command[2]):
                        skill = effective(skill.name, self.stores(''))
                    return (f'{skill.title} · {skill.scope} v{skill.version}\n' + skill.instructions +
                            '\n触发问法：' + '、'.join(skill.examples) + '\n输出顺序：' + ' → '.join(skill.sections))
                if command[1] == '修订技能':
                    return f'发送“以后我问「{skill.examples[0]}」，先……”，核对草稿后回复“确认保存技能”。'
                destination = dict(stores).get(scope)
                revisions = history(destination, skill.name) if destination else []
                if not revisions:
                    return '该范围没有已保存的自定义教法。'
                if command[1] == '停用技能':
                    data = dict(revisions[-1], enabled=False)
                elif len(revisions) >= 2:
                    data = dict(revisions[-2])
                else:
                    return '本项只有初版，可发送“停用技能 ' + skill.title + '”回到默认教法。'
                return self._preview(row, project, scope, skill.name, revisions, data)
        if teach:
            destination = dict(stores).get(scope)
            if destination is None:
                return '请先选择要保存教法的项目，或在教法末尾明确写“本机通用”。'
            # A shared rule must never inherit aliases or preferences from a private project.
            source = skills if scope == '本项目' else self.skills('')
            name, data = draft_from(*teach, source)
            for other in source:
                if other.name != name and any(normal(a) == normal(data['aliases'][0]) for a in other.examples):
                    raise ValueError('该触发问法已用于另一项技能，请换一个问法。')
            return self._preview(row, project, scope, name, history(destination, name), data)
        labels = [f'{s.title} · {s.scope} v{s.version}' for s in skills]
        method = rounds.active_method(self, project)
        if method:
            labels.append(f"{rounds.TITLE} · {method['scope']} v{method['version']}")
        return '可用技能\n' + '\n'.join(labels)

    def _preview(self, row, project, scope, name, revisions, data):
        skill = catalog()[name]
        self.chat.store.update_chat(row['id'], skill_trigger_request=None, round_method_draft=None,
                                    skill_draft=dict(project=project, scope=scope, name=name,
                                    expected=len(revisions), data=data))
        samples = {'掉线次数': 'DUT03 已核实 2 次掉线', '观测不足': 'DUT04 时段覆盖不足',
                   '证据明细': '离线观测 #12', '配置缺项': '缺少已保存的供电映射',
                   '参测目标': 'DUT01、DUT02', '当前任务': '当前空闲', '逐台版本': 'DUT01 实读 V2，与预期一致',
                   '原任务': '原升级任务编号', '回执依据': '后续版本查询编号'}
        return (f'技能草稿 · {skill.title} · {scope} · ' + ('启用' if data['enabled'] else '停用') +
                '\n触发问法：' + '、'.join(data['aliases']) + '\n查询步骤：' + skill.instructions +
                ('点名单台时追加同批授权 DUT 对照。' if data.get('compare_peers') else '') +
                '\n输出顺序：' + ' → '.join(data['sections']) + ('（摘要）' if data['concise'] else '（含明细）') +
                '\n示例（模拟数据）：' + '；'.join(samples[s] for s in data['sections']) +
                '\n回复“确认保存技能”生效，或回复“取消技能草稿”。')

    def execute(self, row, project, name, text, request_id):
        if row.get('engine') != 'native' or not self.chat.permission(row['id'])[1]:
            raise ValueError('技能需要当前本机原生会话。')
        arguments = dict(skill=name)
        spec = self.registry.validate('native.skills.use', arguments)
        try:
            return spec.handler(arguments, (row, project, text, request_id))
        except (ValueError, OSError, sqlite3.Error) as error:
            skill = catalog()[name]
            notice = f'{skill.title}未完成 · {error}'
            self.chat._message(row['id'], 'assistant', notice, 'workspace_local', model_project=project.project_id,
                               operation_state='not_started')
            self.chat._updated_transcripts.add(row['id'])
            self.chat.host._emit('[AI助手技能] ' + notice, 'WARN')
            return self.chat.snapshot()

    def _execute(self, arguments, binding):
        row, project, text, request_id = binding
        name = arguments['skill']
        chat, host = self.chat, self.chat.host
        sid = row['id']
        skill = effective(name, self.stores(project.project_id))
        operands = text
        if not re.fullmatch(DUT_REFERENCE, project.name, re.I):
            operands = text.replace(project.name, '')
        else:
            for qualifier in ('《' + project.name + '》', '项目' + project.name, project.name + '项目'):
                operands = operands.replace(qualifier, '')
        requested = tuple(dict.fromkeys(int(n) for n in re.findall(DUT_REFERENCE, operands, re.I)))
        if re.search(r'这次|本次|这回|先报|先看|先列|展开|只看摘要|只查这台|不用对照', text):
            skill = presentation(skill, text)
        tag = f'{skill.title} · {skill.scope} v{skill.version} · {project.name}'
        host._emit('[AI助手技能] 开始 · ' + tag)
        if name == 'night-review':
            if project.project_type != 'service_aging':
                raise ValueError('夜间掉线复盘需要持续供电老化项目的运行批次。')
            linked = (row.get('links') or {}).get(project.project_id)
            if not linked:
                chat._link(sid, project.project_id, remember=False)
                row = chat._row(sid)
            reader, guard = night_reader(chat, row, project, skill, operands)
            chat.store.update_chat(sid, skill_night_default=row.get('project', ''))
            return self._read(row, text, request_id, tag, project.project_id, reader, guard)
        if name == 'run-readiness':
            answer = readiness(host._execution(host._context(project.project_id)), project, skill, requested)
        else:
            linked = (row.get('links') or {}).get(project.project_id)
            owner = host._project_chat(host._context(project.project_id)) if linked else None
            rows = upgrade_receipts(owner, sid, linked) if linked else ()
            pending = row.get('skill_version_query') or {}
            supplied = _VERSION.search(text)
            follow = _VERSION.fullmatch(text.strip(' 。')) and pending
            if follow and pending['project'] != project.project_id:
                raise ValueError('项目已变化，请重新核对该项目的原升级任务。')
            job = re.search(r'(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])', text, re.I)
            channels = pending.get('channels', ()) if follow else requested
            size = re.search(r'(\d{1,2}|一|两|二|三|四|五|六|七|八|九|十)\s*台', operands)
            count = 0
            if size and not channels:
                value = size[1].replace('两', '二')
                count = int(value) if value.isdigit() else '零一二三四五六七八九十'.index(value)
            expected = supplied[1] if supplied else ''
            answer, matched = upgrade_report(rows, skill, expected,
                pending['job'] if follow else job[1].lower() if job else '', channels, count)
            if matched and not expected and pending.get('project') == project.project_id and pending.get('job') == matched:
                expected = pending.get('expected', '')
                if expected:
                    answer, _ = upgrade_report(rows, skill, expected, matched, channels)
            chat.store.update_chat(sid, skill_version_query=dict(project=project.project_id, job=matched,
                default_project=row.get('project', ''), expected=expected, channels=list(channels)) if matched else None)
        chat._message(sid, 'assistant', answer, 'workspace_local', model_project=project.project_id,
                      operation_state='completed', native_skill=tag)
        chat._updated_transcripts.add(sid)
        host._emit('[AI助手技能] ' + tag + ' · ' + answer.replace('\n', ' · ')[:360])
        return chat.snapshot()

    def _read(self, row, text, request_id, tag, project, reader, guard, *, generation=None):
        from src.services.qt_workspace_chat import PendingTurn
        chat, sid = self.chat, row['id']
        original = chat.applying[1] if chat.applying else None
        profile = original.profile if original else chat._profile()
        if not profile:
            raise ValueError('原会话模型连接已变化，请重新核对。')
        usage = original.usage if original else {}
        if original:
            generation = getattr(original, 'generation', None)
        result, stop = [], Event()

        def query():
            try:
                result.append((Decision(text=reader(stop, request_id)), usage, ''))
            except InterruptedError:
                stop.set()
                result.append((None, usage, '复盘读取已取消。'))
            except (ValueError, RuntimeError, OSError, sqlite3.Error) as error:
                result.append((None, usage, str(error)))
        thread = Thread(target=query, name='qt-native-night-review', daemon=True)
        turn = PendingTurn(thread, stop, result, profile, request_id, usage, text,
            generation, chat._binding(row, text), (), skill_tag=tag, skill_project=project,
            skill_guard=guard)
        chat.pending[sid] = turn
        thread.start()
        chat.host._emit('[AI助手技能] 已开始只读查询 · ' + tag)
