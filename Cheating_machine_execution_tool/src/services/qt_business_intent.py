"""Local conversation preparation. Only the host can bind targets and admit a job."""
import re
from src.services.chat_business_catalog import module_help, routed_products
from src.services.chat_project_configuration import READ_CONFIG

from src.models.ai_session_scope import DUT_REFERENCE, dut_labels
from src.models.capabilities import validate_schema
from src.services.ai_capability_adapter import FAST_CAPABILITIES
from src.services.ai_chat_targets import execution_channels, same_thread, selected_channels
from src.services.qt_native_business import BUSINESS_OPERATIONS


ROUTE_GUIDE = """
Qt 本地设备业务：结合当前原话、selected_duts 和 business_draft，明确操作才返回 workflow=business，
business_action 为 start（新业务）、supplement（回答当前业务问题）、status（读取已有任务）、
cancel（仅取消尚在准备的请求）、consult（询问方法、条件、假设，不操作）或 unsupported（本入口未开放）。
operation 只能取 business_operations 中对应的工具名。咨询用 clarification 回答方法，不声称已执行。
从正在准备的业务转做另一业务用 start；回答参数用 supplement，不创建第二个任务。参数齐全时 clarification 为空。
arguments 只返回本条明确提供的参数，不含 channel_ids，不编造路径、配置、默认值或确认；
固件用 firmware_path、upgrade_type（页面升级/全包升级），配置用 settings，WAN 操作用
operation（add/modify/delete）、connection_index、vlan_id 等，参数表用 table_path。
语义不完整、条件执行、复合指令、多个可能对象用 clarification 追问，不擅自略去条件。
项目信息、环境/接线和测试配置查询使用 project.configuration.read。project 只填用户点名的真实名称或 ID，
“当前项目”省略 project，同名时沿用上文已明确的 test_type。项目和 OLT 操作使用 general，channel=null。
ONU 注册上线是已配置的 OLT 业务，使用 onu.register，未知 SN 留空由原业务查询候选。
只询问能否登录时返回 consult，明确要求登录才返回 onu.connection。OLT 型号可由项目配置提供。
询问助手可办理的业务或人工步骤时用 product.business.help，query 可以是模块或功能名。
用户明确请本机操作员接手时，使用 product.business.handoff 并填写原请求和业务目录的功能 ID。
进度问题可用 operation 筛选；绝不能因查询进度重新提交。普通诊断仍按原协议。
"""


def capability_id(operation):
    return FAST_CAPABILITIES[operation][0] if operation in FAST_CAPABILITIES else operation


def business_targets(text, decision, root, targets, service, draft):
    explicit = tuple(dict.fromkeys(int(n) for n in re.findall(DUT_REFERENCE, text, re.I)))
    reported = tuple(decision.get('channels') or (
        [decision['channel']] if decision.get('channel') is not None else []))
    if explicit:
        if reported and set(explicit) != set(reported):
            raise ValueError('请明确本次实际操作的 DUT，识别结果与消息中的设备不一致。')
        numbers = explicit
    elif draft and draft.get('targets'):
        numbers = tuple(int(n) for n in draft['targets'])
    elif draft and not re.search(r'全部|所有|都|这[两二三四五六七八九十0-9]+台', text):
        # A parameter-only reply cannot resolve an outstanding target question.
        return ()
    else:
        numbers = selected_channels(root)
        if not numbers and re.search(r'(?:所有|全部)(?:已配置的?|可用的?)?(?:设备|样机|通道|DUT)', text, re.I):
            numbers = tuple(t.channel for t in targets)
        elif numbers:
            service.validate_default(root, numbers, targets)
        if len(numbers) > 1 and re.search('它(?!们)|那台|这台|该台|这只', text):
            return ()
    count = re.search(r'(?:这|那|选中的?|当前的?|共|给|让)([一二两三四五六七八九十0-9]+)台', text)
    if count and numbers:
        counts = '一 二 三 四 五 六 七 八 九 十 十一 十二 十三 十四 十五 十六'.split()
        value = count[1].replace('两', '二')
        if len(numbers) > len(counts) or value != (str(len(numbers)) if value.isdigit() else counts[len(numbers) - 1]):
            return ()
    if reported and numbers and set(reported) != set(numbers):
        raise ValueError('请明确本次操作的 DUT，识别结果与当前目标不一致。')
    if numbers:
        snapshot = service.validate(numbers, targets)
        if draft and draft.get('targets') and snapshot != draft['targets']:
            raise ValueError('待补充业务的目标已变化，请重新提出本次业务请求。')
    return numbers


def business_input(operation, text, decision):
    """Keep only paths quoted from this turn; filenames are not target selections."""
    supplied = dict(decision.get('arguments', {}))
    target_text = text
    for field in ('firmware_path', 'table_path'):
        if field in supplied and (not isinstance(supplied[field], str) or supplied[field] not in text):
            supplied.pop(field)
        if supplied.get(field):
            target_text = target_text.replace(supplied[field], '')
    if capability_id(operation) == 'firmware.upgrade' and 'upgrade_type' in supplied:
        modes = {'页面升级': r'页面|UBUS', '全包升级': r'全包|TFTP|Web\s*网关'}
        mode = supplied['upgrade_type']
        if isinstance(mode, str) and mode in modes and not re.search(modes[mode], target_text, re.I):
            supplied.pop('upgrade_type')
    return supplied, target_text


def prepare_arguments(operation, schema, previous, supplied):
    if not isinstance(supplied, dict) or supplied.keys() & {'channel_ids', 'preserve_existing', 'preview_digest'}:
        raise ValueError('业务参数格式无效，请重新说明操作。')
    arguments = dict(previous, **supplied)
    if isinstance(supplied.get('settings'), dict):
        arguments['settings'] = dict(previous.get('settings', {}), **supplied['settings'])
    validate_schema(arguments, dict(schema, required=[]))
    labels = {'firmware_path': '固件的本机路径', 'upgrade_type': '升级方式（页面升级或全包升级）',
              'settings': '要修改的配置和值', 'table_path': '参数表路径', 'tasks': '要执行的测试项'}
    missing = [labels.get(k, k) for k in schema.get('required', ())
               if k != 'channel_ids' and k not in arguments]
    if operation == 'configure_wan':
        settings = arguments.get('settings', {})
        action = settings.get('operation')
        if action not in ('add', 'modify', 'delete'):
            missing.append('WAN 操作（新增、修改或删除）')
        if action in ('delete', 'modify') and not settings.get('connection_index'):
            missing.append('WAN 连接编号')
        if action in ('add', 'modify') and not settings.keys() - {'operation', 'connection_index'}:
            missing.append('要设置的 WAN 字段和值')
    return arguments, ('请提供' + '、'.join(missing) + '。' if missing else '')


def receipt_ids(text):
    # A typo in a labelled ID must not silently turn into an unfiltered lookup.
    named = re.findall(r'(?<![0-9a-z])[0-9a-f]{32}(?![0-9a-z])', text, re.I)
    named += re.findall(r'(?:任务(?:编号|号|ID)|job_id)\s*[:：#]?\s*([0-9a-z_-]+)', text, re.I)
    return {value.lower() for value in named}


def receipt_choices(store, root, operation, text):
    numbers = set(int(n) for n in re.findall(DUT_REFERENCE, text, re.I))
    named = receipt_ids(text)
    return [r for r in store.chats() if same_thread(r, root) and r.get('native_dispatch')
            and (not operation or r.get('qt_business_tool') == operation)
            and (not numbers or numbers <= set(execution_channels(r)))
            and (not named or r.get('native_job_id') in named)]


def receipt_label(row):
    label = next((k for k, v in BUSINESS_OPERATIONS.items() if v == row['qt_business_tool']), '业务')
    return f"{dut_labels(execution_channels(row))} {label} · {row.get('native_job_id') or row['id'][:8]}"


def receipt_notice(chat, root, operation, text):
    named = receipt_ids(text)
    if len(named) > 1:
        return '请一次指定一个任务编号。'
    choices = receipt_choices(chat.store, root, operation, text)
    typed = root.get('last_product_job') or {}
    if typed and (not operation or typed['capability'] == capability_id(operation)):
        channels = {int(n) for n in re.findall(DUT_REFERENCE, text, re.I)}
        if ((not named or typed['job'] in named) and channels <= set(typed['channels'])
                and (not choices or named or operation)):
            jobs = chat.conversation.execution.capabilities.jobs
            with jobs.lock:
                row = jobs._row(typed['job'])
            if row['session_id'] == root['id'] and row['capability_id'] == typed['capability']:
                from src.services.qt_native_business import QtNativeBusinessAdapter
                return QtNativeBusinessAdapter.format_receipt(row)
    if len(choices) == 1:
        return chat._local_business_adapter().status_text(choices[0]['id'])
    if not choices:
        return '本会话没有匹配的业务回执，请核对任务名称或 DUT。'
    chat.store.update_chat(root['id'], qt_receipt_choices=[r['id'] for r in choices])
    return '要查看哪项任务？请回复序号。\n' + '\n'.join(
        f'{i}. {receipt_label(row)}' for i, row in enumerate(choices, 1))


def available_operations(registry, source='local'):
    registered = {row['capability_id'] for row in registry.list()}
    def fields(schema):
        if schema['type'] == 'object':
            return {key: fields(value) for key, value in schema.get('properties', {}).items()
                    if key not in ('channel_ids', 'preserve_existing', 'preview_digest')}
        if schema['type'] == 'array':
            return [fields(schema['items'])]
        return schema.get('enum', schema['type'])
    operations = {name: {'label': label, 'fields': fields(registry.get(capability_id(name)).input_schema)}
            for label, name in BUSINESS_OPERATIONS.items() if capability_id(name) in registered
            and source in registry.get(capability_id(name)).sources}
    native_ids = {capability_id(name) for name in operations}
    for spec, label in routed_products(registry, source):
        if spec.capability_id not in native_ids:
            operations[spec.capability_id] = dict(label=label, fields=fields(spec.input_schema),
                target='DUT' if 'channel_ids' in spec.input_schema['properties'] else
                       'OLT/PON' if spec.capability_id.startswith('onu.') else '项目')
    return operations


def respond(chat, session, text, notice):
    chat.conversation.message(session['id'], 'user', text)
    chat.conversation.message(session['id'], 'assistant', notice, 'business_feedback')
    chat.diagnostic.emit('[Ai助手] ' + chat.diagnostic.redactor.text(notice.splitlines()[0]))


def finish_business(chat, pending, decision):
    service = chat.conversation.router.chat_targets
    session = chat.store.chat(pending.origin)
    root = service.root(session)
    if (root.get('dut_selection') != pending.selection_root.get('dut_selection')
            or root.get('business_draft') != pending.selection_root.get('business_draft')
            or root['run_id'] != pending.run_id):
        raise ValueError('识别期间当前目标或待补充业务已变化，请重新发送。')
    action = decision.get('business_action')
    operation = decision.get('operation')
    text = pending.text.strip()
    draft = root.get('business_draft') or {}
    def reply(message):
        respond(chat, session, text, message)
    if action == 'status':
        reply(receipt_notice(chat, root, operation, text))
        return
    if action == 'consult':
        reply(decision['clarification'].strip() or '请说明希望了解哪一步操作。')
        return
    legacy = session.get('qt_business_tool') if session.get('pending') and not session.get('native_dispatch') else None
    if action == 'cancel':
        if legacy:
            chat.store.update_chat(session['id'], pending=None, status='可继续')
        chat.store.update_chat(root['id'], business_draft=None)
        reply('已取消待补充的业务请求。' if draft or legacy else '当前没有待补充的请求。已启动任务可在原任务入口安全停止。')
        return
    if action == 'supplement':
        if not draft and legacy and operation in (None, '', legacy):
            if not chat.conversation.local_business_active(session):
                raise ValueError('原业务的授权或目标已变化，请重新提出请求。')
            chat.conversation.send(session['id'], text, _batch_dispatch=True)
            return
        if not draft or operation and operation != draft['operation']:
            reply('请明确要办理的业务，当前补充与原请求不匹配。')
            return
        operation = draft['operation']
    else:
        draft = {}
    if action == 'unsupported' or operation and operation not in pending.selection_root.get('business_operations', {}):
        reply(module_help(text, {capability_id(key) for key in pending.selection_root.get('business_operations', {})}))
        return
    if action not in ('start', 'supplement') or not operation:
        reply('请说明这次要办理的具体业务，例如查询 WAN 或给设备上电。')
        return
    configured = pending.targets
    schema = chat.conversation.execution.instance_registry().get(capability_id(operation)).input_schema
    supplied, target_text = business_input(operation, text, decision)
    native = operation in BUSINESS_OPERATIONS.values()
    needs_duts = native or 'channel_ids' in schema['properties']
    numbers = business_targets(target_text, decision, root, configured, service, draft) if needs_duts else ()
    if operation.startswith('onu.') and 'family' in schema['properties'] and 'family' not in supplied:
        supplied['family'] = draft.get('arguments', {}).get('family') or chat.conversation.execution._onu_configuration()['olt_family']
    args, missing = prepare_arguments(operation, schema, draft.get('arguments', {}), supplied)
    question = decision['clarification'].strip() or missing
    if operation == 'onu.register' and not args.get('serial_numbers') and not args.get('cleanup_onu_interface'):
        question = ''
    if action == 'start' and (not target_text.strip() or re.fullmatch(
            r'(?:好[的吧]?|确认|批准|同意|可以|继续|是的?|再试试|[0-9]+|确认固件适配\s+\w+)[。！! ]*', text)):
        reply('请明确要办理的业务。若要查看上次执行结果，可问“刚才的任务怎么样了”。')
        return
    if action == 'start' and re.search(r'怎么|如何|为什么|是否|^(?:请)?(?:不要|不用执行|先别)|如果.+(?:就|再)|执行完.+再', target_text):
        reply('请明确你要了解操作方法，还是要现在办理一项具体业务。')
        return
    if action == 'start' and re.search(r'(?:怎么样了|完成了吗|好了吗|进度如何|结果如何|什么进度)[？?。 ]*$', text):
        reply('请说明要查询哪项任务的进度。')
        return
    if action == 'start' and legacy:
        chat.store.update_chat(session['id'], pending=None, status='可继续')
    if needs_duts and not numbers:
        question = '请明确本次操作哪台 DUT。' if len(selected_channels(root)) <= 1 else (
            '当前选中了 ' + dut_labels(selected_channels(root)) + '，请明确这次操作哪台或哪几台。')
    if decision['intent'] == 'clarify' and not question:
        question = '请明确本次要执行的操作。'
    if question:
        preparation = dict(operation=operation, targets=service.validate(numbers, configured), arguments=args,
                           request=draft.get('request') or chat.diagnostic.redactor.text(text), question=question)
        chat.store.update_chat(root['id'], business_draft=preparation)
        reply(question)
        return
    if operation == 'configure_wan' and args['settings']['operation'] == 'modify':
        args['preserve_existing'] = True
    if session['id'] in chat.conversation.running or session['id'] in chat.conversation.executors:
        raise ValueError('本轮仍在执行，请等待回执。')
    if not native:
        if needs_duts:
            args['channel_ids'] = list(numbers)
        if operation == 'onu.register':
            review = chat.operator_actions.prepare_registration(session['id'], text, args)
        else:
            review = chat.operator_actions.prepare_natural(session['id'], text, operation, args)
        chat.store.update_chat(root['id'], business_draft=None)
        return review
    return chat._admit_business(session, text, text, (operation, numbers), pending.authorization_review,
                                arguments=args)
