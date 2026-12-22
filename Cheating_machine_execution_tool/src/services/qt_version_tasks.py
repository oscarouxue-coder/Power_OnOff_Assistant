"""Native version work. A plan references authorised jobs, never credentials or model-supplied results."""
from dataclasses import dataclass
import json
import re
from time import monotonic

from src.models.ai_session_scope import DUT_REFERENCE, dut_label, dut_labels
from src.models.capabilities import CapabilityAuthority, CapabilityError, fingerprint
from src.services.ai_chat_targets import fingerprint as target_digest, selected_channels, thread_id
from src.services.ai_version_query_service import version_selection
from src.services.capability_jobs import TERMINAL
from src.services.qt_business_intent import respond
from src.services.qt_version_chat_receipts import version_result


@dataclass(frozen=True)
class VersionIntent:
    channels: tuple
    retry: str = ''
    parent: str = ''


_VERSION = r'(?:(?:软件|系统|固件)?版本(?:查询|读取|核对)?|(?:查询|读取|核对)(?:软件|系统|固件)?版本)'
_FAILED = (rf'(?:上次|刚才|本次)?(?:{_VERSION}|查询)?(失败|超时)的?'
           rf'(?:那些|那几台|这几台)?(?:设备|样机|通道|DUT)?(?:的?{_VERSION})?')
_RETRY = re.compile(rf'(?:请|帮我|麻烦|再|只|仅|就)*(?:重试|重查|重新查询|再查)(?:一下)?{_FAILED}(?:一次)?', re.I)
_RETRY_AFTER = re.compile(rf'(?:请)?(?:帮我)?把{_FAILED}(?:重试|再查|重查)(?:一下|一次)?', re.I)
_LATER = re.compile(r'[，,。；;]\s*(?:只|仅)?(失败|超时)(?:的|设备|样机)*(?:再试|再查|重试|重查)(?:一次|1次)$')
_COMPARE = re.compile(r'[，,。；;]\s*(?:并)?(?:看看|看下|核对|比较|检查)(?:一下)?(?:版本)?(?:有没有不一致的?|是否一致|有无差异|版本差异)$')
_OMIT = re.compile(r'(?:先|暂时|后续)?(?:跳过|排除|不查|别查|不用查|先不查)\s*DUT\s*(\d{1,2})|DUT\s*(\d{1,2})\s*(?:暂时|先)?(?:不用查|别查|不查|不用管|跳过)(?:了)?', re.I)
_PROGRESS = ('版本查询进度', '查看版本查询进度', '版本查到哪了', '版本查询结果', '汇总版本')
_EXPECTED = re.compile(r'(?:版本)?(?:查完后)?(?:核对|对比|比对)目标版本[：: ]+([A-Za-z0-9][A-Za-z0-9._+-]{0,79})')
_PAUSE = ('暂停后续规划', '暂停版本重试', '先别重试', '暂停后续步骤')
_CONTINUE = ('继续版本查询', '继续后续规划', '继续版本重试', '继续后续步骤')


def control(text):
    phrase = text.strip().rstrip('。！!？?')
    phrase = re.sub(r'^排队[：: ]*', '', phrase)
    if phrase in _PROGRESS + _PAUSE + _CONTINUE or _OMIT.fullmatch(phrase) or _EXPECTED.fullmatch(phrase):
        return phrase
    phrase = re.sub(r'[ \t]+', '', phrase)
    match = _RETRY.fullmatch(phrase) or _RETRY_AFTER.fullmatch(phrase) or _LATER.fullmatch('，' + phrase)
    if match:
        return match[1]
    # A qualified retry must never lose its restrictions. Match only a version
    # query or a bare failed-device request, not e.g. a failed upgrade or ping.
    if (re.search(rf'(?:重试|重查|再查|重新查询)(?:一下)?(?:上次|刚才|本次)?{_VERSION}(?:失败|超时)', phrase)
            or re.search(rf'(?:重试|重查|再查|重新查询)(?:一下)?(?:上次|刚才|本次)?(?:失败|超时)的{_VERSION}', phrase)
            or re.search(rf'{_VERSION}(?:失败|超时).{{0,12}}(?:重试|重查|再查|再试)', phrase)
            or re.match(r'^(?:请|只|仅|就|再|先别|不要|帮我|麻烦)*(?:重试|重查|再查|重新查询)(?:一下)?'
                        r'(?:上次|刚才|本次)?(?:失败|超时)的?(?:设备|通道|样机|那几台)?'
                        r'(?=$|[，,。；;]|DUT|CH|通道\d|[0-9一二两三四五六七八九十])', phrase, re.I)
            or re.match(r'^(?:请|只|仅|就|把|帮我|刚才|上次|本次)*(?:失败|超时)的(?:设备|通道|样机|那几台)?'
                        r'(?:再|重新|只|仅|就)*(?:重试|重查|再查)', phrase)):
        return '核对重试范围'
    return ''


def adjusts_next_step(text):
    """Apply corrections before publishing a terminal job can trigger its queued retry."""
    phrase = control(text)
    return phrase in _PAUSE or bool(_OMIT.fullmatch(phrase) or _EXPECTED.fullmatch(phrase))


def batch_request(text):
    """Only explicit requests in the current project, without extra actions."""
    phrase = text.strip().rstrip('。！!？?')
    retry = _LATER.search(phrase)
    phrase = _COMPARE.sub('', _LATER.sub('', phrase))
    if not re.match(r'^(?:请|帮我|麻烦|给我|顺序|逐台|依次)*(?:查|读取|查看|核对)', phrase):
        return None
    phrase = re.sub(r'这(?:个)?项目|当前项目|本项目', '当前', phrase)
    phrase = re.sub(r'(?:已选择|已选中|选中|已选|已勾选|勾选)(?:的?通道(?!\s*\d))?', '已选', phrase)
    if ('版本' in phrase and version_selection(phrase, None, ()) is not None
            and (retry or _COMPARE.search(text.rstrip('。！!？?')) or
                 re.search(r'全部|所有|台|已选', phrase) or not re.search(r'\d', phrase))):
        return phrase, retry[1] if retry else ''
    return None


def _key(targets, channels):
    return {str(t.channel): target_digest(t) for t in targets if t.channel in channels}


def _scope(chat, session):
    access = chat.conversation.global_access
    permission = access.permission(session)
    project = chat.conversation.global_capabilities.service.project_context.identity.project_id
    return permission, project


def admitted(owner, session, turn, job, channels):
    """Called under the store lock only after the capability returned a real job id."""
    access = owner.global_access
    prior = session.get('version_task') or {}
    if prior.get('job') == job:
        return prior
    intent = turn.version_intent
    parent = intent and intent.parent
    resume = parent and parent == prior.get('job')
    scope = (turn.root, turn.mode, turn.revision)
    project = owner.global_capabilities.service.project_context.identity.project_id
    root = owner.store.chat(thread_id(session))
    plan = dict(schema=1, project=project, thread=thread_id(session), run=turn.run,
                selection=fingerprint(root.get('dut_selection')),
                grant=fingerprint(scope), job=job, turn=session.get('capability_turn'),
                channels=list(channels), scope=_key(turn.targets, channels),
                pending=intent.retry if intent else '', paused=False, omit=[], state='已提交',
                steps=['核对目标与资料', '逐台查询版本', '核验回执并汇总'])
    if resume:
        plan.update(scope=prior['scope'], channels=prior['channels'], parent=parent,
                    sources=prior.get('sources', {}), omit=prior['omit'], expected=prior.get('expected', ''))
    if plan['pending']:
        plan['steps'].insert(2, '按要求重试' + plan['pending'] + '的设备一次')
    # This is deliberately process-local. A restart can observe but cannot replay a request.
    access.version_watch[session['id']] = job
    access.version_progress.pop(session['id'], None)
    owner.emit('[AI版本任务] 已关联原会话 · ' + dut_labels(channels) + ' · ' + job)
    return plan


def _items(row):
    records = {}
    channels = set(row['request']['arguments']['channel_ids'])
    for item in (row.get('result') or {}).get('items', ()):
        match = re.fullmatch(r'(?:channel_)?(\d+)', str(item.get('channel', '')))
        if match and int(match[1]) in channels:
            number = int(match[1])
            records[number] = item if number not in records else {}
    return records


def _read(chat, session, plan, job):
    permission, project = _scope(chat, session)
    if (not permission or not permission[2] or fingerprint(permission) != plan['grant']
            or project != plan['project'] or plan['thread'] != thread_id(session)
            or plan['run'] != chat.conversation.context.run_id or session['run_id'] != plan['run']):
        raise ValueError('版本任务的项目、批次或授权已变化，请明确重新查询。')
    principal = fingerprint(('local', permission[0], project))
    auth = CapabilityAuthority(principal, session['id'], 'version-evidence', tuple(plan['channels']))
    row = chat.conversation.execution.capabilities.jobs.status(job, auth)
    if row['capability_id'] != 'device.version' or row['session_id'] != session['id']:
        raise ValueError('原版本任务与会话不一致，请核对设备。')
    return row


def summary(chat, session, plan, row):
    """Merge the latest per-channel receipts without replacing a previous attempt."""
    references = dict(plan.get('sources', {}))
    for number in row['request']['arguments']['channel_ids']:
        references[str(number)] = row['job_id']
    receipts = {row['job_id']: _items(row)}
    for job in set(references.values()) - receipts.keys():
        receipts[job] = _items(_read(chat, session, plan, job))
    items, versions = [], {}
    for channel in plan['channels']:
        item = receipts.get(references.get(str(channel)), {}).get(channel) or dict(channel=channel, status='unknown')
        items.append(item)
        if item.get('status') == 'succeeded' and item.get('software_version'):
            versions.setdefault(item['software_version'], []).append(channel)
    total = len(items)
    count = sum(map(len, versions.values()))
    diff = ('版本不一致' if len(versions) > 1 else '版本一致' if count == total else '仍有设备待核实')
    title = ('重试后汇总' if plan.get('parent') else '版本汇总') + f' · 已核实 {count}/{total} 台 · {diff}'
    groups = [str(value) + '　' + dut_labels(numbers) for value, numbers in versions.items()]
    expected = plan.get('expected')
    if expected:
        different = sorted(n for value, numbers in versions.items() if value != expected for n in numbers)
        groups.insert(0, f'目标版本 {expected} · 符合 {len(versions.get(expected, ()))} 台'
                      + f' · 不符 {len(different)} 台 · 待核实 {total - count} 台'
                      + ('\n版本不符　' + dut_labels(different) if different else ''))
    detail = version_result(dict(row, result=dict(items=items)))
    return '\n'.join([title, *groups, detail]), references


def completed(chat, session, row, default):
    plan = session.get('version_task')
    if not plan or row['job_id'] != plan['job']:
        return default, {}
    plan = dict(plan, state=row['state'])
    if (len(plan['channels']) > 1 or plan.get('expected')) and row['state'] in ('succeeded', 'failed'):
        try:
            default, plan['sources'] = summary(chat, session, plan, row)
        except (ValueError, CapabilityError):
            default += '\n原任务范围已变化，合并结果待核实。'
    chat.diagnostic.emit('[AI版本任务] 收到逐台回执 · ' + row['state'])
    return default, dict(version_task=plan)


def _progress(row, plan):
    if row['state'] in TERMINAL:
        return version_result(row)
    done = set()
    for event in row.get('events', ()):
        if event['stage'] == 'version_item':
            try:
                done.add(json.loads(event['message'])['channel'])
            except (ValueError, KeyError, TypeError):
                continue
    count = len(row['request']['arguments']['channel_ids'])
    return (f'已核对目标与资料，查询已提交。已收到 {len(done)}/{count} 台回执。'
            + ('后续步骤已暂停。' if plan['paused'] else '结束后按实际回执汇总。'))


def activity(access, session, root):
    from src.models.qt_ai_chat import ChatActivityView
    plan = session.get('version_task') or {}
    if (not plan or plan['job'] not in session.get('qt_operator_jobs', {})
            or plan['job'] != (session.get('last_product_job') or {}).get('job')):
        return None
    permission = access.permission(session)
    if not permission or fingerprint(permission) != plan['grant']:
        return None
    status = access.version_progress.get(session['id'], '已核对目标与资料，等待逐台回执。')
    notes = [dut_labels(plan['channels']), *plan['steps']]
    if plan['omit']:
        notes.append('重试排除 ' + dut_labels(plan['omit']))
    if plan['paused']:
        notes.append('已暂停后续步骤')
    if plan.get('expected'):
        notes.append('按回执核对目标版本 ' + plan['expected'])
    return ChatActivityView(root, 'conversation', '', 'running', '\n'.join(notes), '版本任务 · ' + status)


def _retry_channels(row, plan, kind):
    if row['state'] != 'failed':
        return ()
    return tuple(n for n, item in _items(row).items()
                 if item.get('status') == 'failed' and n not in plan['omit']
                 and (kind == '失败' or item.get('failure_kind') == 'timeout'))


def _followup(chat, session, phrase, targets):
    plan = session.get('version_task')
    if not plan or plan['job'] != (session.get('last_product_job') or {}).get('job'):
        return '本会话没有可核对的最近版本任务，请明确要查询的设备。'
    row = _read(chat, session, plan, plan['job'])
    if phrase == '核对重试范围':
        return '请核对版本任务范围。可回复“只重试失败的”或“只重试超时的”，本次未提交。'
    expected = _EXPECTED.fullmatch(phrase)
    if expected:
        if row['state'] in TERMINAL and row['state'] not in ('succeeded', 'failed'):
            return '原查询没有可核对的完整回执，未追加目标版本比对。'
        plan['expected'] = expected[1]
        chat.store.update_chat(session['id'], version_task=plan)
        chat.diagnostic.emit('[AI版本任务] 已追加目标版本比对，仅使用本次回执。')
        if row['state'] not in TERMINAL:
            return '已排队。查询结束后按回执核对目标版本 ' + expected[1] + '，不会重复访问设备。'
        return summary(chat, session, plan, row)[0]
    if phrase in _PROGRESS:
        if row['state'] in ('succeeded', 'failed') and (len(plan['channels']) > 1 or plan.get('expected')):
            return summary(chat, session, plan, row)[0]
        return _progress(row, plan)
    omitted = _OMIT.fullmatch(phrase)
    if omitted:
        number = int(omitted[1] or omitted[2])
        if number not in plan['channels']:
            return '该设备不在本次版本任务中。'
        plan['omit'] = sorted(set(plan['omit']) | {number})
        notice = f'后续重试将跳过 {dut_label(number)}。已提交的查询保持不变。'
    elif phrase in _PAUSE:
        plan['paused'] = True
        notice = '后续版本重试已暂停。已提交的查询继续执行并保留回执。'
    else:
        if phrase in _CONTINUE:
            plan['paused'] = False
            phrase = plan['pending']
        if not phrase:
            notice = '已恢复后续步骤，当前没有待重试的设备。'
        elif row['state'] not in TERMINAL:
            plan['pending'] = phrase
            chat.conversation.global_access.version_watch[session['id']] = row['job_id']
            notice = '将在本次查询结束后只重试' + phrase + '的设备一次。'
        elif plan['paused']:
            plan['pending'] = phrase
            notice = '后续重试已暂停，请先继续后续规划。'
        else:
            numbers = _retry_channels(row, plan, phrase)
            if plan.get('parent') and row['state'] in ('succeeded', 'failed'):
                # A timeout-only retry must not erase a different device's login failure.
                failed = set(numbers)
                sources = plan.get('sources', {})
                for prior in set(sources.values()) - {row['job_id']}:
                    original = _read(chat, session, plan, prior)
                    failed.update(n for n in _retry_channels(original, plan, phrase) if sources.get(str(n)) == prior)
                numbers = tuple(n for n in plan['channels'] if n in failed)
            plan['pending'] = ''
            chat.store.update_chat(session['id'], version_task=plan)
            if not numbers:
                return '没有符合条件的明确' + phrase + '设备，未发起重试。'
            root = chat.store.chat(thread_id(session))
            if (plan['selection'] != fingerprint(root.get('dut_selection'))
                    or _key(targets, plan['channels']) != plan['scope']
                    or session.get('capability_turn') != plan['turn']):
                return '原任务目标、配置或会话已变化，请重新指定版本查询范围。'
            return VersionIntent(numbers, parent=plan['job'])
    chat.store.update_chat(session['id'], version_task=plan)
    chat.diagnostic.emit('[AI版本任务] ' + notice)
    return notice


def resolve(chat, session, text, targets):
    """Resolve the user's goal before offering model-selected tools."""
    phrase = control(text)
    if phrase:
        try:
            result = _followup(chat, session, phrase, targets)
        except (ValueError, CapabilityError) as error:
            result = str(error)
        if isinstance(result, VersionIntent):
            return result
        respond(chat, session, text, result)
        return True
    choice = session.get('version_choice')
    if choice:
        chat.store.update_chat(session['id'], version_choice=None)
        if re.fullmatch(r'(?:DUT|通道|CH)?\s*\d{1,2}(?:[、,，]\s*(?:DUT|通道|CH)?\s*\d{1,2})*', text.strip(), re.I):
            numbers = tuple(map(int, re.findall(r'\d+', text)))
            root = chat.conversation.router.chat_targets.root(session)
            if (choice['scope'] != _key(targets, [t.channel for t in targets])
                    or choice.get('selection') != fingerprint(root.get('dut_selection'))
                    or choice['auth'] != fingerprint(_scope(chat, session))
                    or choice['run'] != chat.conversation.context.run_id
                    or not set(numbers) <= set(choice.get('candidates', ())) or len(set(numbers)) != len(numbers)):
                respond(chat, session, text, '候选目标或权限已变化，请重新发起版本查询。')
                return True
            return VersionIntent(numbers, choice['retry'])
    query = batch_request(text)
    if not query:
        return None
    normalized, retry = query
    selection = chat.conversation.router.chat_targets
    root = selection.root(session)
    selected = selected_channels(root)
    checked = '已选' in normalized
    implicit = not (re.search(DUT_REFERENCE, normalized, re.I)
                    or re.search(r'全部|所有|[0-9一二两三四五六七八九十]\s*台', normalized))
    candidates = targets
    if checked and not selected:
        respond(chat, session, text, '当前未选择 DUT，请先选择目标，或明确要查询的设备。')
        return True
    if selected and (checked or implicit):
        # Resolving a default into an explicit query must not skip the checks
        # for stale bindings or widen a chat selection to the full project.
        try:
            selection.validate_default(root, selected, targets)
        except ValueError as error:
            respond(chat, session, text, str(error))
            return True
        candidates = tuple(t for t in targets if t.channel in selected)
    current = dict(scope='batch', batch_targets=[dict(channel=n) for n in selected]) if selected else None
    channels, question = version_selection(normalized, current, candidates)
    if question:
        chat.store.update_chat(session['id'], version_choice=dict(scope=_key(targets, [t.channel for t in targets]),
            selection=fingerprint(root.get('dut_selection')), candidates=[t.channel for t in candidates],
            auth=fingerprint(_scope(chat, session)), run=chat.conversation.context.run_id, retry=retry))
        respond(chat, session, text, question)
        return True
    return VersionIntent(tuple(channels), retry)


def advance(chat):
    """Reconcile admissions independently of which Qt view happens to be displayed."""
    access = getattr(getattr(chat, 'conversation', None), 'global_access', None)
    if not access:
        return
    now = monotonic()
    if not access.version_watch or now < getattr(access, 'next_check', 0):
        return
    access.next_check = now + .5
    for sid, job in tuple(access.version_watch.items()):
        if sid in chat.conversation.running or sid in chat.conversation.executors:
            continue
        try:
            session = chat.store.chat(sid)
            plan = session.get('version_task') or {}
            if plan.get('job') != job or job not in session.get('qt_operator_jobs', {}):
                access.version_watch.pop(sid, None)
                access.version_progress.pop(sid, None)
                continue
            if chat.operator_actions.publish_jobs(sid, session):
                chat.conversation.notify(sid)
            else:
                progress = _progress(_read(chat, session, plan, job), plan)
                if access.version_progress.get(sid) != progress:
                    access.version_progress[sid] = progress
                    chat.conversation.notify(sid)
        except (RuntimeError, ValueError, CapabilityError) as exc:
            access.version_watch.pop(sid, None)
            access.version_progress.pop(sid, None)
            chat.diagnostic.emit('[AI版本任务] 原会话已变化，停止后台跟踪 · ' + type(exc).__name__)


def follow_after_receipt(chat, sid, job):
    access = chat.conversation.global_access
    if access.version_watch.get(sid) != job:
        return
    del access.version_watch[sid]
    access.version_progress.pop(sid, None)
    session = chat.store.chat(sid)
    plan = session['version_task']
    if not plan['pending'] or plan['paused']:
        return
    if (chat.selected != sid or chat._intent or chat._is_running() or chat.closing
            or chat.conversation.business_inputs.pending(thread_id(session))
            or chat.operator_actions.current_review(sid)
            or (session.get('last_product_job') or {}).get('job') != job):
        chat.conversation.message(sid, 'assistant', '已保留回执，当前无法继续，请在原会话回复“继续版本重试”。', 'business_feedback')
        return
    try:
        targets = chat.handoff.configured_targets()
        intent = _followup(chat, session, plan['pending'], targets)
        if isinstance(intent, str):
            chat.conversation.message(sid, 'assistant', intent, 'business_feedback')
            return
        send_retry(chat, session, targets, intent, '按原要求重试' + dut_labels(intent.channels) + '的版本查询')
    except (RuntimeError, ValueError, CapabilityError, OSError) as exc:
        chat.conversation.message(sid, 'assistant', '自动续办未完成，请核对原回执。' + str(exc), 'business_feedback')


def send_retry(chat, session, targets, intent, text):
    """Re-enter the normal business pipeline. Never reuse a one-shot credential or approval."""
    chosen = tuple(t for t in targets if t.channel in intent.channels)
    chat.conversation.router.chat_targets.validate(intent.channels, targets)
    access = chat.conversation.global_access
    access.freeze(session, chosen, text, fixed=('device.version', dict(channel_ids=list(intent.channels))),
                  version_intent=intent)
    chat.conversation.send(session['id'], text, diagnosis_only=False, _batch_dispatch=True)
    chat.diagnostic.emit('[AI版本任务] 已请求重查 ' + dut_labels(intent.channels) + '，等待原流程核验。')
