"""Fixed project requests for an authenticated direct platform conversation."""
import json
import re
from dataclasses import asdict

from src.models.ai_actions import ActionAssessment
from src.services.ai_pc_conversation import PcConversationExecutor
from src.services.capability_jobs import TERMINAL
from src.utils.ai_redaction import scrub_device_credentials


_PROGRESS = re.compile(r'进度|回执|怎么样了|完成了吗|好了吗|结果如何|任务状态|任务结果')


def check_remote_turn(owner, source, stop, guard):
    if stop.is_set():
        raise InterruptedError('用户已停止本次对话，已受理的业务任务继续运行。')
    if guard and not guard():
        raise InterruptedError('远程入口已停用或不可用，本次请求已取消。')
    if not owner.project_business_authorized(source):
        raise ValueError('远程来源或项目授权已变化，本次请求已取消。')


def _remote_receipt(owner, current, source, operations, decision, text):
    from src.models.ai_session_scope import DUT_REFERENCE, dut_labels, source_identity
    from src.services.ai_chat_targets import same_thread
    from src.services.qt_business_intent import capability_id, receipt_ids
    from src.services.qt_native_business import QtNativeBusinessAdapter

    missing = '本项目当前会话没有匹配的业务回执，请核对任务编号、业务和 DUT。'
    if not current or source_identity(current.get('source')) != source_identity(source):
        return missing
    named = receipt_ids(text)
    if len(named) > 1:
        return '请一次指定一个任务编号。'
    channels = {int(n) for n in re.findall(DUT_REFERENCE, text, re.I)}
    reported = set(decision.get('channels') or ())
    if decision.get('channel') is not None:
        reported.add(decision['channel'])
    if channels and reported and channels != reported:
        return '识别目标与指定的 DUT 不一致，请明确任务编号和目标。'
    channels = channels or reported
    operation = decision.get('operation')
    allowed = {capability_id(key) for key in operations}
    if operation:
        allowed.intersection_update({capability_id(operation)})
    project = owner.execution.context.identity
    requested = decision.get('arguments', {}).get('project')
    if requested and requested not in (project.project_id, project.name):
        return missing

    # Each admission has a distinct execution session. Only a trusted platform
    # conversation can link those sessions; never group by sender alone.
    platform = current.get('platform_conversation_id')
    adapter = owner.capabilities_for(current['id'])
    if adapter is None or not owner.project_business_authorized(source, current):
        raise ValueError('原会话的项目授权已变化。')
    viewer = adapter.authority(current['id'])
    if viewer.remote_project_id != project.project_id or viewer.session_id != current['id']:
        raise ValueError('原任务的项目或会话授权已变化。')
    viewer.check()
    jobs = adapter.service.jobs
    # direct_job is only the last admission. Enumerate IDs once, then read each
    # matching receipt through the original session's live authority, not SQL.
    query = 'SELECT id, session_id, capability FROM jobs WHERE principal=?'
    params = [viewer.principal]
    if named:
        query += ' AND id=?'
        params.extend(named)
    with jobs.lock:
        candidates = jobs.db.execute(query + ' ORDER BY created DESC', params).fetchall()
    sessions = {s['id']: s for s in owner.store.chats()}
    matches = []
    for identifier, sid, capability in candidates:
        if capability not in allowed or (named and identifier not in named):
            continue
        session = sessions.get(sid)
        if (not session or session.get('run_id') != current['run_id'] or session.get('profile') != current['profile']
                or source_identity(session.get('source')) != source_identity(source)
                or session.get('platform_conversation_id') != platform
                or (not platform and not same_thread(session, current))
                or not owner.project_business_authorized(source, session)):
            continue
        original = owner.capabilities_for(sid)
        if original is None or original.service.jobs is not jobs:
            raise ValueError('原任务的项目授权已变化。')
        authority = original.authority(sid)
        if (authority.remote_project_id != project.project_id or authority.session_id != sid
                or authority.principal != viewer.principal):
            raise ValueError('原任务的项目或会话授权已变化。')
        row = jobs.status(identifier, authority)
        targets = row['request']['arguments'].get('channel_ids', ())
        if (row['session_id'] == sid and row['capability_id'] == capability and row['job_id'] == identifier
                and channels.issubset(targets)):
            matches.append(row)
            if len(matches) == 8:
                break  # Show only the most recent candidates; an exact ID searches all jobs.
    if not matches:
        return missing
    if len(matches) == 1:
        return QtNativeBusinessAdapter.format_receipt(matches[0])
    return '匹配到多项任务，请指定任务编号。\n' + '\n'.join(
        f"{row['job_id']} · {row['capability_id']} · {dut_labels(row['request']['arguments'].get('channel_ids', ()))}"
        for row in matches)


def route_product(router, text, current, targets, profile, stop, source, fresh, guard, on_selected=None):
    """Prepare a single typed operation. Authority and targets come from the live direct host."""
    if not current or fresh:
        draft = {}
    else:
        draft = current.get('direct_draft') or {}
    from src.services.qt_business_intent import (available_operations, business_input, business_targets,
                                                 capability_id, prepare_arguments, receipt_ids)
    if not draft and not _PROGRESS.search(text) and not receipt_ids(text) and not re.search(
            r'OLT|ONU|注册上线|项目|配置|参数表|业务模板|任务|业务目录|固件|页面升级|全包升级|挂测|'
            r'老化|上下电|上电|下电|写参|预检|预备测试|串口|网卡|通道|'
            r'推送|通知|版本更新|诊断报告|案例|运行日志|全流程|接手|人工办理', text, re.I):
        return None
    owner = router.owner
    check_remote_turn(owner, source, stop, guard)
    if not draft:
        from src.services.ai_version_query_service import version_available, version_route
        if version_available(owner) and version_route(text, current, targets, fresh):
            return None
    registry = owner.execution.instance_registry()
    operations = available_operations(registry, source['kind'])
    if source.get('gateway_instance_id'):
        operations = {key: value for key, value in operations.items() if capability_id(key) in owner.gateway.capability_ids}
    root = dict(router.chat_targets.root(current)) if current and not fresh else {}
    root.update(business_operations=operations, business_draft=draft)
    decision = router._resolve(text, current if not fresh else None, targets, profile, stop, fresh,
                               selection_root=root, local_pc_modes=True)
    check_remote_turn(owner, source, stop, guard)
    if decision.get('workflow') != 'business' or not decision.get('business_action'):
        return None
    sid = current['id'] if current and not fresh and current['run_id'] == owner.context.run_id and current['profile'] == asdict(profile) else ''
    original = current if sid else None
    if not sid:
        sid = owner.create_session(None, profile, scope='general', source=source,
                                   default_permission='ask' if source.get('gateway_instance_id') else None)
    def reply(message):
        if on_selected:
            on_selected(sid)
        owner.message(sid, 'user', text)
        owner.message(sid, 'assistant', message, 'business_feedback')
        router.select(sid, source)
        return dict(identifier=sid, notice=message, submitted=False)
    action = decision['business_action']
    operation = decision.get('operation') or (draft.get('operation') if action == 'supplement' else '')
    supplied, target_text = business_input(operation, text, decision)
    if action == 'status' or (action in ('start', 'supplement') and (
            receipt_ids(target_text) or _PROGRESS.search(target_text))):
        notice = _remote_receipt(owner, original, source, operations, decision, target_text)
        check_remote_turn(owner, source, stop, guard)
        return reply(notice)
    if action == 'cancel':
        owner.store.update_chat(sid, direct_draft=None)
        return reply('已结束当前请求的参数准备。')
    if action == 'consult':
        return reply(decision['clarification'] or '请说明要了解哪项业务。')
    if action not in ('start', 'supplement') or operation not in operations:
        from src.services.chat_business_catalog import module_help
        return reply(module_help(text, {capability_id(key) for key in operations}))
    if action == 'supplement' and (not draft or draft.get('operation') != operation):
        return reply('请重新说明要办理的业务，当前待补充请求已变化。')
    draft = draft if action == 'supplement' else {}
    cap = capability_id(operation)
    schema = registry.get(cap).input_schema
    if action == 'start' and not target_text.strip():
        return reply('请明确要办理的业务和目标。')
    if action == 'start' and re.search(r'怎么|如何|为什么|是否|不要|不用执行|先别|如果.+(?:就|再)|执行完.+再', target_text):
        return reply('请明确是了解操作方法，还是现在办理一项具体业务。')
    if cap == 'onu.register' and 'cleanup_onu_interface' in supplied:
        return reply('请在 ONU 注册模块按离线清理流程单独核对候选接口。')
    if cap.startswith('onu.') and 'family' in schema['properties']:
        supplied.setdefault('family', (draft.get('arguments') or {}).get('family') or owner.execution._onu_configuration()['olt_family'])
    args, missing = prepare_arguments(operation, schema, draft.get('arguments', {}), supplied)
    question = decision['clarification'] or missing
    numbers = ()
    if 'channel_ids' in schema['properties']:
        numbers = business_targets(target_text, decision, root, targets, router.chat_targets, draft)
        if not numbers:
            question = '请明确要办理这项业务的 DUT。'
    if cap == 'onu.register' and not args.get('serial_numbers') and not args.get('cleanup_onu_interface'):
        question = ''
    if question or decision['intent'] == 'clarify':
        if not question:
            question = '请明确本次要操作的对象。'
        owner.store.update_chat(sid, direct_draft=dict(operation=operation, arguments=args, question=question,
            targets=router.chat_targets.validate(numbers, targets)))
        return reply(question)
    if numbers:
        args['channel_ids'] = list(numbers)
    if operation == 'configure_wan' and args.get('settings', {}).get('operation') == 'modify':
        args['preserve_existing'] = True
    owner.store.update_chat(sid, direct_draft=None)
    return submit_direct(router, source, profile, text, (cap, args), targets, guard, on_selected)


def submit_direct(router, source, profile, text, request, targets, guard, on_selected=None):
    owner = router.owner
    operation, arguments = request
    registry = owner.execution.instance_registry()
    if operation not in ('get_job_status', 'cancel_job'):
        from src.services.chat_business_catalog import product_operations
        if operation not in product_operations() or source['kind'] not in registry.get(operation).sources:
            raise ValueError('当前入口没有可办理的这项产品业务。')
        if operation == 'onu.register' and arguments.keys() & {'cleanup_onu_interface', 'preview_digest'}:
            raise ValueError('请在 ONU 注册模块单独核对离线清理；本次预览由原注册服务生成。')
        schema = registry.get(operation).input_schema
        if operation.startswith('onu.') and 'family' in schema['properties']:
            arguments = dict(arguments)
            arguments.setdefault('family', owner.execution._onu_configuration()['olt_family'])
            request = operation, arguments
        from src.models.capabilities import validate_schema
        if operation == 'onu.register' and 'serial_numbers' not in arguments:
            schema = dict(schema, required=[key for key in schema['required'] if key != 'serial_numbers'])
        validate_schema(arguments, schema)
    numbers = request[1].get('channel_ids', ())
    bound = [t for t in targets if t.channel in numbers]
    if set(numbers) != {t.channel for t in bound} or any(not owner.target_current(t) for t in bound):
        raise ValueError('当前项目的 DUT 身份已变化。')
    peer = source.get('gateway_instance_id')
    if peer and request[0] not in ('get_job_status', 'cancel_job'):
        required = {request[0]}
        if request[0] == 'onu.register':
            required.add('onu.preview')
            if not request[1].get('serial_numbers'):
                required.add('onu.unregistered')
        if not required <= owner.gateway.capability_ids:
            raise ValueError('本项目对等入口未授权：' + '、'.join(sorted(required - owner.gateway.capability_ids)))
    sid = owner.create_session(None, profile, scope='batch' if bound else 'general', source=source,
                               default_permission='ask' if peer else None,
                               batch_targets=[asdict(t) for t in bound] if bound else None)
    if on_selected:
        on_selected(sid)
    router.select(sid, source)
    owner.direct_requests[sid] = request
    try:
        owner.send(sid, text, diagnosis_only=False, _batch_dispatch=True, _submit_guard=guard)
    except BaseException:
        owner.direct_requests.pop(sid, None)
        raise
    return dict(identifier=sid, notice='已接收，正在核对项目业务。', submitted=True)


def discovery_choices(rows, family):
    choices = []
    for row in rows:
        port = row.get('pon_interface', '')
        match = re.fullmatch(r'gpon-olt_(\d+)/(\d+)/(\d+)' if family == 'C300' else
                             r'gpon_olt-(\d+)/(\d+)/(\d+)', port, re.I)
        if row.get('family') != family or not row.get('serial_number') or not match:
            raise ValueError('发现记录的 OLT 型号、PON 或 SN 不完整，请核对发现结果。')
        choices.append(dict(sn=row['serial_number'].upper(), port=port,
                            target=dict(zip(('shelf', 'slot', 'pon'), map(int, match.groups())))))
    return choices


def selection(text, choices):
    match = re.fullmatch(r'(?:选择|注册)?\s*(?:第\s*)?(\d{1,3})(?:台|个)?[。]?', text.strip())
    if match:
        index = int(match[1]) - 1
        if not 0 <= index < len(choices):
            raise ValueError('请选择候选列表内的序号。')
        return choices[index]
    matches = [row for row in choices if row['sn'] == text.strip().upper()]
    if len(matches) > 1:
        raise ValueError('多个 PON 发现同一 SN，请回复对应序号。')
    return matches[0] if matches else None


def choice_text(choices):
    return '请选择要注册的 ONU，回复序号或 SN。\n' + '\n'.join(
        f"{i}. {row['sn']} · {row['port']}" for i, row in enumerate(choices, 1))


def onu_receipt(result):
    return {k: v for k, v in result.items() if k in (
        'ok', 'state', 'message', 'error', 'onus', 'registered_onus', 'templates', 'plans', 'cleanup_candidates')}


def explicit_request(text, pending=None):
    """Only complete, affirmative requests bypass the diagnostic intent router."""
    value = re.sub(r'^(?:(?:请|你|麻烦|帮我|给我|那|现在)\s*)+', '', text.strip()).strip(' 。！!？?')
    match = re.fullmatch(r'/执行业务\s+([a-z][a-z0-9_.]+)(?:\s+(.+))?', text.strip(), re.S)
    if match:
        args = json.loads(match[2] or '{}')
        if not isinstance(args, dict):
            raise ValueError('业务参数应为 JSON 对象。')
        return match[1], args
    match = re.fullmatch(r'/业务目录(?:\s+(.{1,128}))?', value)
    if match:
        return 'product.business.help', dict(query=match[1] or '')
    match = re.fullmatch(r'/业务参数\s+([a-z][a-z0-9_.]+)', value)
    if match:
        return 'product.business.help', dict(capability=match[1])
    if pending:
        if value in ('取消', '取消注册'):
            return 'cancel_selection', {}
        choice = selection(value, pending.get('candidates', ()))
        if choice:
            return 'onu.register', dict(choice['target'], family=pending['family'], serial_numbers=[choice['sn']])
    if re.fullmatch(r'(?:可以|能|能否|是否可以)登录\s*OLT(?:吗)?', value, re.I):
        return 'consult', {}
    if re.fullmatch(r'(?:测试|检查|尝试)?(?:登录|连接)\s*OLT(?:连接)?', value, re.I):
        return 'onu.connection', {}
    if re.fullmatch(r'(?:(?:登录|连接)\s*OLT\s*(?:然后|再|并且|并)?\s*(?:帮我)?(?:完成)?)?'
                    r'(?:注册(?:这台|该台)?(?:样机|光猫|ONU)|(?:样机|光猫|ONU)\s*注册)(?:上线)?', value, re.I):
        return 'onu.register', {}
    if re.fullmatch(r'(?:查(?:询|看)?|列出)(?:一下)?(?:当前)?未注册(?:的)?\s*(?:ONU|光猫|样机)', value, re.I):
        return 'onu.unregistered', {}
    if re.fullmatch(r'保存(?:当前|这个|本)?项目(?:的)?(?:草稿|配置)?', value):
        return 'project.manage.save', {}
    match = re.fullmatch(r'(停止|查询|查看)(?:原)?任务(?:状态|进度)?\s*([0-9a-f]{32})', value)
    if match:
        return ('cancel_job' if match[1] == '停止' else 'get_job_status'), dict(job_id=match[2])
    if re.fullmatch(r'(?:查询|查看|列出)?(?:当前)?(?:可用)?业务目录|(?:DUTPilot|助手)(?:可以|能)做什么', value, re.I):
        return 'product.business.help', {}
    match = re.fullmatch(r'(?:把|将)?(?:当前|本|这个)项目(?:重命名|改名)为\s*(.{1,160})', value)
    if match:
        return 'project.manage.rename', dict(name=match[1])
    return None


def run_request(owner, sid, request, stop):
    operation, args = request
    if operation in ('get_job_status', 'cancel_job'):
        args = {'job_id': args['job_id']}
    adapter = owner.capabilities_for(sid)
    if adapter is None:
        raise ValueError('项目直连授权已失效。')
    executor = PcConversationExecutor(stop, owner.emit)
    binding = owner.execution._binding() if operation == 'onu.register' else None

    def submit(name, params):
        if binding is not None and binding != owner.execution._binding():
            raise ValueError('注册准备期间项目版本已变化，请重新发起 ONU 注册。')
        args = dict(capability_id=name, arguments=params)
        tool = name if name in ('get_job_status', 'cancel_job') else 'execute_capability'
        receipt = adapter.execute(sid, tool, params if tool == name else args, stop, executor,
                                  lambda _: ActionAssessment('dangerous', '核对目标项目和业务参数。'))
        if name == 'get_job_status':
            from src.services.qt_native_business import QtNativeBusinessAdapter
            return dict(回执=QtNativeBusinessAdapter.format_receipt(receipt))
        job = receipt.get('job_id')
        if not job:
            if receipt.get('error') or receipt.get('action_state') in ('blocked', 'failed', 'rejected', 'cancelled'):
                raise ValueError(receipt.get('error') or receipt.get('notice') or '操作未获批准。')
            return receipt
        owner.message(sid, 'system', f'{name} 已受理 · {job}', 'progress')
        owner.store.update_chat(sid, direct_job=job)
        if not name.startswith('onu.'):
            return receipt
        while not stop.is_set():
            if not owner.collection_status(sid)['enabled']:
                raise ValueError('直连授权已变化，已停止读取回执。')
            row = adapter.service.jobs.status(job, adapter.authority(sid))
            if row['state'] in TERMINAL:
                result = row.get('result') or {}
                if row['state'] != 'succeeded':
                    raise ValueError(f"任务 {job} · {row['state']} · " + str(result.get('error') or result.get('message', '')))
                return result
            stop.wait(.25)
        raise InterruptedError('已停止等待，已受理任务继续运行。')

    try:
        from src.services.chat_project_configuration import READ_CONFIG
        if operation == READ_CONFIG:
            from src.services.ai_session_router import scoped_targets
            session = owner.store.chat(sid)
            message = owner.remote_configuration_reply(session, args, scoped_targets(owner, session['source']))
            owner.message(sid, 'assistant', message, 'business_feedback')
            owner.store.update_chat(sid, status='可继续')
            return
        if operation.startswith('onu.'):
            args = dict(args)
            args.setdefault('family', owner.execution._onu_configuration()['olt_family'])
        if operation == 'onu.register':
            if not args.get('serial_numbers'):
                discovery = {k: v for k, v in args.items() if k in ('family', 'shelf', 'slot', 'pon')}
                discovered = submit('onu.unregistered', discovery)
                choices = discovery_choices(discovered.get('onus', ()), args['family'])
                if len(choices) != 1:
                    owner.store.update_chat(sid, direct_onu_choice=dict(candidates=choices, family=args['family'],
                        binding=owner.execution._binding(), run=owner.context.run_id) if choices else None)
                    message = choice_text(choices) if choices else '没有发现未注册 ONU。'
                    owner.message(sid, 'assistant', message, 'business_feedback')
                    return
                args.update(choices[0]['target'], serial_numbers=[choices[0]['sn']])
            preview = submit('onu.preview', args)
            commands = '\n'.join(p['serial_number'] + ' · ' + p['pon'] + '\n' + '\n'.join(p['commands'])
                                 for p in preview['plans'])
            owner.message(sid, 'assistant', '本次 ONU 注册预览\n' + commands, 'business_feedback')
            args['preview_digest'] = preview['preview_digest']
        result = submit(operation, args)
        safe = scrub_device_credentials(result, owner.redactor)
        if operation.startswith('onu.'):
            safe = onu_receipt(safe)
        owner.message(sid, 'assistant', json.dumps(safe, ensure_ascii=False, indent=2), 'business_feedback')
        owner.store.update_chat(sid, status='可继续')
    finally:
        executor.close()
