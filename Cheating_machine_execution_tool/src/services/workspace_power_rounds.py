"""Local workspace handoff for read-only power evidence and confirmed investigation methods."""
import re
from uuid import uuid4
from src.models.ai_session_scope import DUT_REFERENCE
from src.models.capabilities import CapabilityError, fingerprint, object_schema, validate_schema
from src.services.ai_capability_adapter import diagnostic_read_denial
from src.services.ai_chat_targets import selected_channels
from src.services.native_skill_catalog import history, save_revision
from src.services.power_round_evidence import CAPABILITY, OPTIONS, RoundReadAuthority, aligned_serial, describe


METHOD = 'power-round-review'
TITLE = '循环开关机轮次排查'
SECTIONS = ('轮次结果', '过程异常', '证据来源')
QUERY_SCHEMA = object_schema(dict(OPTIONS, previous_rounds=dict(type='boolean'),
                                 target=dict(type='string', maxLength=12)))
METHOD_SCHEMA = object_schema(dict(operation=dict(type='string', enum=['draft', 'revise', 'disable', 'restore', 'which']),
    shared=dict(type='boolean'), first=dict(type='string', enum=list(SECTIONS)),
    version=dict(type='integer', minimum=1)), ('operation',))


def query_options(fields):
    # Some OpenAI-compatible models serialize a numeric tool argument as text.
    values = dict(fields)
    if 'round' in values and 'cycle' not in values:
        values['cycle'] = values.pop('round')
    for name in ('cycle', 'before_cycle', 'count'):
        if isinstance(values.get(name), str) and re.fullmatch(r'[0-9]{1,10}', values[name]):
            values[name] = int(values[name])
    validate_schema(values, QUERY_SCHEMA)
    return values


def analysis_from_text(project, text):
    """Recover a pasted or edited workbench question only when its scope is unambiguous."""
    if not project or project.project_type != 'power_cycle' or not text.startswith('请只读分析当前项目的 DUT'):
        return None
    if '任务或批次' not in text:
        return None
    heading = re.match(r'请只读分析当前项目的 DUT(\d{2})\s*(?:·|。)', text)
    batches = re.findall(r'任务或批次\s+([\w-]+)\s*。', text)
    cycles = {int(n) for n in re.findall(r'第\s*(\d+)\s*轮', text)}
    if (not heading or len(batches) != 1 or batches[0] not in (project.run_id, project.history_job)
            or len(cycles) > 1 or len(set(re.findall(DUT_REFERENCE, text, re.I))) != 1):
        raise ValueError('排查文本中的目标、轮次或批次不明确，请从原任务重新准备 AI 分析。')
    from src.models.qt_ai_chat import PowerAnalysisRequest
    return PowerAnalysisRequest(project.project_id, project.saved_revision, project.run_id, project.history_job,
                                int(heading[1]), next(iter(cycles), None), text)


def validate_analysis(request, project, text):
    from src.models.qt_ai_chat import PowerAnalysisRequest
    if (not isinstance(request, PowerAnalysisRequest) or project is None or project.project_type != 'power_cycle'
            or (request.project_id, request.revision, request.run_id, request.job_id, request.question) !=
               (project.project_id, project.saved_revision, project.run_id, project.history_job, text)):
        raise ValueError('排查问题、项目、版本或任务已变化，请重新选择原异常。')
    if not (request.job_id or request.run_id):
        raise ValueError('未记录原任务或批次，请先核对任务历史。')
    if not text.startswith(f'请只读分析当前项目的 DUT{request.channel:02d}'):
        raise ValueError('排查目标已变化，请重新选择原异常。')


def analysis_fields(request, fields):
    options = query_options(fields)
    target = f'DUT{request.channel:02d}'
    batch = 'job:' + request.job_id if request.job_id else request.run_id
    if (('target' in options and mentioned(options['target']) != [request.channel])
            or options.get('batch', batch) not in (batch, request.run_id, request.job_id, 'run:' + request.run_id)
            or options.get('cycle', request.cycle) != request.cycle or options.get('previous_rounds')
            or 'before_cycle' in options or options.get('count', 1) != 1):
        raise ValueError('模型给出的 DUT、批次或轮次与原异常不一致，未读取证据。请核对原任务。')
    result = dict(target=target, batch=batch)
    if request.cycle is not None:
        result['cycle'] = request.cycle
    return result


def mentioned(text):
    # Only the heading of a workbench incident selects a DUT; the rest is evidence.
    heading = re.match(r'^请只读分析当前项目的\s*DUT\s*(\d+)\s*(?:·|。)', text, re.I)
    if heading:
        return [int(heading[1])]
    clean = re.sub(r'[“「《"].*?[”」》"]', '', text)
    return list(dict.fromkeys(int(n) for n in re.findall(r'(?<![a-z0-9_])' + DUT_REFERENCE + r'(?![a-z0-9_])', clean, re.I)))


def note_question(chat, row, question):
    named = chat.skills.named_projects(question, chat.projects())
    previous = row.get('round_evidence') or {}
    project = named[0].project_id if len(named) == 1 else (
        row.get('project', '') if re.search(r'当前项目|本项目|默认项目|绑定项目', question)
        else previous.get('project') or row.get('project', ''))
    numbers = mentioned(question)
    if not numbers or len(named) > 1 or row.get('public_target'):
        return
    item = dict(project=project, channels=numbers, question=question[:300])
    changes = dict(round_mention=item)
    if previous and (project != previous['project'] or numbers != [previous['channel']]):
        changes.update(round_evidence=None, round_method_draft=None)
    chat.store.update_chat(row['id'], **changes)


def active_method(skills, project):
    for scope, store in skills.stores(project):
        versions = history(store, METHOD)
        if versions:
            return (dict(versions[-1], version=len(versions), scope=scope) if versions[-1]['enabled'] else None)
    return None


def method_action(chat, row, fields):
    validate_schema(fields, METHOD_SCHEMA)
    op = fields['operation']
    previous = row.get('round_evidence') or {}
    draft = row.get('round_method_draft') or {}
    if op == 'which':
        return previous.get('method') or '最近一次查询使用项目开关机轮次记录，未使用已入库方法。'
    project = previous.get('project') or row.get('project', '')
    if row.get('public_target') or not project or project not in chat.host._service.projects.opened:
        raise ValueError('先在项目会话核对开关机记录。')
    scope = '本机通用' if fields.get('shared', draft.get('scope') == '本机通用') else '本项目'
    active = active_method(chat.skills, project)
    if op in ('revise', 'disable', 'restore') and not draft and active and 'shared' not in fields:
        scope = active['scope']
    store = dict(chat.skills.stores(project)).get(scope)
    if store is None:
        raise ValueError('原项目已关闭')
    versions = history(store, METHOD)
    if op == 'draft':
        if not previous.get('refs'):
            raise ValueError('当前还没有带事件引用的开关机查询可供提炼。')
        data = dict(enabled=True, first='轮次结果', applies_to='循环开关机离线或重试',
                    requires=['当前项目和 DUT 映射', '当前项目读权限', CAPABILITY],
                    stop_when='缺少可归属的批次或轮次证据时停止归因，列出缺失项',
                    steps=['定位批次', '核对逐轮结果和过程异常',
                    '核对同批可归属的日志', '有同批同通道串口记录时核对时标'],
                    basis=dict(tool=CAPABILITY, event_refs_verified=True,
                               reference_count=len(previous['refs']),
                               proof=fingerprint((previous['project'], previous['batch'], previous['channel'], previous['refs'])),
                               archive_verified=bool(previous.get('archive_verified')),
                               retries_verified=bool(previous.get('retries_verified')),
                               serial_verified=bool(previous.get('serial_verified'))))
    elif op == 'restore' and fields.get('version'):
        version = fields['version']
        if version > len(versions):
            raise ValueError('该范围没有指定的已确认版本。')
        data = dict(versions[version - 1])
    elif op == 'restore' and len(versions) >= 2:
        data = dict(next((v for v in reversed(versions[:-1]) if v['enabled']), versions[-2]))
    elif op == 'revise' and draft and draft['project'] == project:
        data = dict(draft['data'])
    elif versions and op in ('revise', 'disable'):
        data = dict(versions[-1], enabled=op != 'disable')
    else:
        raise ValueError('该范围没有可用的已确认版本。')
    if fields.get('first'):
        data['first'] = fields['first']
    chat.store.update_chat(row['id'], round_method_draft=dict(project=project, default=row.get('project', ''),
        scope=scope, expected=len(versions), data=dict(data, confirmation=uuid4().hex)), skill_draft=None)
    return (f'{TITLE} · {scope} · 修订草稿 {len(versions)+1} · ' + ('启用' if data['enabled'] else '停用') +
            '\n适用：排查循环开关机中的离线或重试。前置：重新核对项目、目标映射和读权限。'
            '\n步骤：' + ' → '.join(data['steps']) + '。先呈现' + data['first'] +
            '。无匹配证据时停止归因，指出缺失项。回复“确认入库”或“取消草稿”。')


def confirm_method(chat, row, text):
    phrase = text.strip(' 。！!')
    draft = row.get('round_method_draft')
    if not draft and phrase == '确认入库':
        return row.get('round_saved_notice') or '当前没有待确认的开关机方法草稿。'
    if not draft or phrase not in ('确认入库', '确认保存技能', '确认技能', '取消草稿', '取消技能草稿'):
        return None
    sid = row['id']
    if phrase.startswith('取消'):
        chat.store.update_chat(sid, round_method_draft=None)
        return '已取消本次开关机方法草稿。'
    if row.get('project', '') != draft['default'] or row.get('public_target'):
        raise ValueError('本次草稿的项目已变化，请重新核对。')
    store = dict(chat.skills.stores(draft['project'])).get(draft['scope'])
    if not store or draft['project'] not in chat.host._service.projects.opened:
        raise ValueError('原项目已关闭。')
    revisions = history(store, METHOD)
    if not (len(revisions) == draft['expected'] + 1 and revisions[-1] == draft['data']):
        save_revision(store, METHOD, draft['expected'], draft['data'])
    notice = f"已保存{draft['scope']}方法「{TITLE}」修订 {draft['expected']+1}。"
    chat.store.update_chat(sid, round_method_draft=None, round_saved_notice=notice)
    return notice


def start_query(chat, row, project, text, request_id, fields, *, use_method=False, generation=None, analysis=None):
    fields = query_options(fields)
    sid, pid = row['id'], project.project_id
    if project.project_type not in ('power_cycle', ''):
        raise ValueError('该查询适用于循环开关机项目。')
    method = active_method(chat.skills, pid)
    unconfirmed_method = use_method and not method
    if pid not in (row.get('links') or {}):
        chat._link(sid, pid, remember=False)
        row = chat._row(sid)
    child = row['links'][pid]
    context = chat.host._context(pid)
    owner = chat.host._project_chat(context)
    conversation = owner.conversation
    root = conversation.router.chat_targets.root(owner.store.chat(child))
    selected = selected_channels(root)
    previous = row.get('round_evidence') or {}
    note = row.get('round_mention') or {}
    requested = [analysis.channel] if analysis else mentioned(text)
    if not requested and row.get('round_choice') and text.strip().isdigit():
        requested = [int(text.strip())]
    prior = [previous['channel']] if previous.get('project') == pid else []
    hints = note.get('channels') if note.get('project') in ('', pid) else []
    selection_changed = (previous.get('project') == pid and 'selected' in previous
                         and previous['selected'] != list(selected))
    numbers = requested or (selected if selection_changed else ()) or hints or prior or selected
    targets = owner.handoff.configured_targets()
    if not numbers:
        eligible = (owner.incident_peer_channels(owner.store.chat(child)) if owner.access.permission_revision
                    else tuple(t.channel for t in targets))
        if len(eligible) == 1:
            numbers = eligible
    if len(numbers or ()) != 1:
        chat.store.update_chat(sid, round_choice=dict(project=pid, fields=fields, use_method=use_method))
        chat._message(sid, 'assistant', '要查哪一台 DUT？可直接回复通道号。', 'workspace_local', operation_state='waiting_input')
        return chat.snapshot()
    number, = numbers
    fields = dict(fields)
    expected = fields.pop('target', None)
    if expected and mentioned(expected) != [number]:
        raise ValueError('模型返回的 DUT 与本轮核定目标不一致，请明确目标。')
    mapping = conversation.router.chat_targets.validate((number,), targets)
    grant = conversation.global_access.permission(owner.store.chat(child))
    revision = owner.access.permission_revision
    if not grant or grant[0] != sid or not grant[2]:
        raise ValueError('当前会话缺少项目读权限。')
    if revision:
        session = owner.store.chat(child)
        if not owner.incident_model_matches(session):
            raise ValueError('当前会话模型与诊断授权不匹配，请核对会话模型和聊天诊断授权。')
        if number not in owner.incident_peer_channels(session):
            raise ValueError(diagnostic_read_denial(owner.access, number))
    if str(number) in (root.get('dut_selection') or {}) and root['dut_selection'][str(number)] != mapping[str(number)]:
        raise ValueError('已选 DUT 映射已变化，请重新选择。')
    same = previous.get('project') == pid and previous.get('channel') == number and previous.get('mapping') == mapping
    args = dict(channel_ids=[number], **fields)
    if args.pop('previous_rounds', False):
        if not same or not previous.get('anchor'):
            raise ValueError('请先指定用来比较的基准轮次。')
        args.setdefault('before_cycle', previous.get('oldest') or previous['anchor'])
        args.setdefault('count', 3)
    followup = 'before_cycle' in args or re.search(r'刚才|上次查|同一批|同批|那一?[轮批]|此前|只对照|接着|继续', text)
    if same and followup and not analysis and 'batch' not in args:
        if not any(k in args for k in ('count', 'cycle', 'before_cycle')):
            args.update(previous.get('range', {}))
        args['batch'] = previous['batch']
        args.setdefault('check', previous['check'])
    service = conversation.global_capabilities.service
    try:
        service.registry.validate(CAPABILITY, args)
    except CapabilityError as exc:
        if exc.code != 'unsupported_capability':
            raise
        raise ValueError(f'{project.name} · DUT{number:02d} 的映射和读权限已核对。项目未提供轮次查询接口，无法核实本批结果。') from exc
    pipeline = conversation.execution.pipeline_serial
    serial_binding = pipeline.observed_logs.get(number)
    if serial_binding and any(n != number and item[3] is serial_binding[3] for n, item in pipeline.observed_logs.copy().items()):
        serial_binding = None
    original_selection = root.get('dut_selection')
    def guard():
        if analysis:
            validate_analysis(analysis, next((p for p in chat.projects() if p.project_id == pid), None), text)
        current = owner.store.chat(child)
        if (chat.host._closing.is_set() or pid in chat.host._project_closes
                or chat.host._service.projects.opened.get(pid) is not context
                or conversation.global_access.permission(current) != grant or owner.access.permission_revision != revision
                or conversation.router.chat_targets.root(current).get('dut_selection') != original_selection
                or revision and number not in owner.incident_peer_channels(current)
                or conversation.router.chat_targets.validate((number,), owner.handoff.configured_targets()) != mapping):
            raise ValueError('项目、权限或目标已变化，请重新查询。')
    receipt = {}
    tag = TITLE + ' · ' + method['scope'] + ' v' + str(method['version']) if method else '开关机轮次查询'
    def read(stop, identifier):
        authority = RoundReadAuthority(fingerprint(('local', sid, pid)), child, request_id, (number,),
                                       mode=grant[1], grant_id=grant[2], read_guard=guard, read_stop=stop,
                                       diagnostic_batch=conversation.context.diagnostic_batch())
        result = service.execute(CAPABILITY, args, authority)
        rows = result['rows']
        receipt.update(project=pid, channel=number, mapping=mapping, batch=result['batch'], job=result['job'],
                       anchor=rows[0]['cycle'] if rows else None, oldest=rows[-1]['cycle'] if rows else None,
                       range={k: args[k] for k in ('cycle', 'count', 'before_cycle') if k in args}, check=result['check'],
                       refs=[e for r in rows for e in r['events']][:12], method=tag if method else '',
                       question=text[:300], request=request_id, selected=list(selected),
                       archive_verified=bool(result['log_refs']), retries_verified=any(r['retry'] for r in rows))
        output = describe(result)
        if unconfirmed_method:
            output += '\n当前范围没有已确认且启用的开关机方法，以上为本次只读查询结果。'
        serial = aligned_serial(context, result, serial_binding, guard) if (
            serial_binding and pipeline.last_run == result['job'] and pipeline.observed_logs.get(number) == serial_binding) else None
        if pipeline.last_run != result['job'] or pipeline.observed_logs.get(number) != serial_binding:
            serial = None
        receipt['serial_verified'] = bool(serial)
        sources = ['任务事件' if receipt['refs'] else '缺少轮次事件']
        if receipt['archive_verified']:
            sources.append('批次日志')
        if serial:
            sources.append('同期串口')
        cycles = '、'.join(str(r['cycle']) for r in rows)
        receipt['detail'] = chat.redactor.text(
            f"{result['project']} · DUT{number:02d} · 批次 {result['batch']} · "
            + (f'第{cycles}轮' if cycles else '无匹配轮次') + ' · ' + '、'.join(sources))
        if method:
            if method['first'] == '过程异常':
                output = '有过程异常的轮次：' + ('、'.join(str(r['cycle']) for r in rows if r['exceptions']) or '未见记录') + '\n' + output
            if method['first'] == '证据来源':
                output = '任务事件：' + ('、'.join('#'+str(e) for e in receipt['refs']) or '无记录') + '\n' + output

            target = next(t for t in targets if t.channel == number)
            reason = '缺少可核实的同批串口时间引用。' if target.port else '该 DUT 未配置调试串口。'
            output += '\n' + tag + '。' + (serial or '串口时间未对齐：' + reason)
        elif serial:
            output += '\n' + serial
        return output
    chat.store.update_chat(sid, round_choice=None)
    chat.skills._read(row, text, request_id, tag, pid, read, guard, generation=generation)
    chat.pending[sid].round_receipt = receipt
