"""Read-only evidence used by the three local native skills."""
from datetime import datetime
from bisect import bisect_left
import re
from time import time

from src.models.ai_session_scope import DUT_REFERENCE, dut_labels, source_identity
from src.models.capabilities import fingerprint as principal_key
from src.models.ai_diagnostics import DiagnosticTarget
from src.services.ai_chat_targets import fingerprint, selected_channels, thread_id
from src.services.capability_jobs import TERMINAL
from src.services.native_skill_catalog import night_followup, render_sections
from src.services.qt_channel_evidence import EvidenceTarget, display_channels
from src.services.qt_incident_review import read_reference, run_review, start_review
from src.services.qt_native_business import JOB_STATES


def readiness(execution, project, skill, requested=()):
    channels = [c.number for c in project.saved_channel_bindings or () if c.enabled]
    state = project.state_text
    if project.run_id:
        state += ' · 批次 ' + project.run_id
    try:
        if project.project_type == 'service_aging':
            if execution.editor_open or execution.workspace.projects.dirty(execution.context):
                detail = '请先保存项目配置并关闭配置编辑器。'
            else:
                plan = execution.aging_monitor().service.prepare(require_legacy_identity=True)
                channels = plan['channel_ids']
                detail = f"已核对保存计划 · 目标 {plan['target_hours']} 小时 · 采集项 " + '、'.join(plan['collectors'])
                if any(d.get('channel') is None for d in plan['duts']):
                    detail = '请在环境配置中为全部参测 DUT 保存对应通道。'
        else:
            detail = execution.power_configuration_status()
    except (ValueError, OSError) as error:
        detail = str(error)
    detail = detail.replace('\\n', '\n')
    if skill.concise and detail.startswith('已核对保存的挂测配置'):
        detail = detail.splitlines()[0]
    targets = '保存的参测目标 · ' + (dut_labels(channels) or '未保存有效通道')
    if requested and set(requested) != set(channels):
        targets += '\n本次点名 ' + dut_labels(requested) + ' 与保存的整批范围不同。'
    return render_sections(skill, {'配置缺项': '保存配置核对\n' + detail, '参测目标': targets, '当前任务': '当前任务 · ' + state})


def shared_outage_samples(result):
    """Cite an actual peer offline sample inside a measured incident window."""
    windows = [(target.channel, data['events'][:48]) for target, data in zip(result.targets, result.observations)
               if data.get('events')]
    matches = []
    for index, (channel, events) in enumerate(windows):
        for other, peers in windows[index + 1:]:
            for first, episodes, second, candidates in ((channel, events, other, peers), (other, peers, channel, events)):
                points = sorted((event['at'], event['first']) for event in candidates)
                for event in episodes:
                    pos = bisect_left(points, (event['at'],))
                    end = event['recovered_at'] or event['last_at']
                    if pos < len(points) and points[pos][0] <= end:
                        matches.append(f"DUT{first:02d} #{event['first']} 与 DUT{second:02d} #{points[pos][1]}")
                        break
                else:
                    continue
                break
    return matches


def night_summary(result, skill, identifier):
    if result.original:
        return result.render(identifier)
    first = result.observations[0]
    window = first['snapshot']
    local = lambda stamp: datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M')
    scope = (f'批次 {result.target.run_id} · {dut_labels([t.channel for t in result.targets])}\n'
             f"本机时间 {local(window['start'])} 至 {local(window['at'])}")
    counts, gaps, refs = [], [], []
    for target, data in zip(result.targets, result.observations):
        label = f'DUT{target.channel:02d}'
        if 'comparison' in data:
            for row in data['comparison']:
                line = f"{label} · 目标离线 #{row['target_ref']} · {row['state']}"
                if row['refs']:
                    line += ' · ' + '、'.join(f'#{ref}' for ref in row['refs'])
                (gaps if row['state'] == '观测不足' else counts).append(line)
            if not data['comparison']:
                gaps.append(label + ' · 缺少目标离线区间，无法对照')
            continue
        events = data['events']
        complete = (data.get('coverage') or {}).get('complete')
        if events:
            counts.append(f'{label} · 已核实 {len(events)} 次掉线' + ('（覆盖不足）' if not complete else ''))
            refs.extend(f"#{event['first']}" for event in events[:3])
        elif complete:
            counts.append(label + ' · 时段内未发现掉线')
        if not events:
            refs.extend(f'#{ref}' for ref in (data.get('coverage') or {}).get('refs', ()))
        if not complete:
            gaps.append(label + ' · 时段覆盖不足，实际次数待核实')
    if window.get('compare') and len(result.targets) == 1:
        gaps.append('无其他已授权且属于同批次的 DUT 可供对照。')
    if window.get('compare') and len(first['events']) > 48:
        counts.append('同批对照取目标最近 48 个离线区间。')
    if len(result.targets) > 1 and not window.get('compare'):
        matches = shared_outage_samples(result)
        if matches:
            counts.append('同期离线观测（每台最近 48 个区间） · ' + '；'.join(matches))
    evidence = ('可回查观测 ' + '、'.join(refs) + '。' if refs else '') + '发送“展开复盘明细”查看本次冻结记录。'
    return scope + '\n' + render_sections(skill, {
        '掉线次数': '核实结果\n' + '\n'.join(counts) if counts else '',
        '观测不足': '观测不足\n' + '\n'.join(gaps) if gaps else '',
        '证据明细': evidence if skill.concise else result.render(identifier)})


def night_reader(chat, row, project, skill, text):
    """Freeze on the workspace thread. Recheck real batch and authorization during each read."""
    host, sid = chat.host, row['id']
    context = host._context(project.project_id)
    owner = host._project_chat(context)
    child = (row.get('links') or {}).get(project.project_id)
    if not child:
        raise ValueError('请先选择此项目并在项目会话核对诊断授权通道。')
    child_row = owner.store.chat(child)
    granted = set(owner.incident_peer_channels(child_row))
    ledger = host._service.status
    with ledger.lock:
        records = [dict(r) for r in ledger.records.values() if r.get('operation') == 'service_aging.start'
                   and r.get('state') == 'running' and r.get('project_id') == project.project_id
                   and r.get('revision') == context.identity.revision]
    if len(records) != 1:
        raise ValueError('请核对该项目唯一运行中的持续供电老化批次。')
    record, = records
    mapping = {n: dut for dut, n in display_channels(context, record)}
    explicit = tuple(dict.fromkeys(int(n) for n in re.findall(DUT_REFERENCE, text, re.I)))
    previous = row.get('qt_incident_review') or {}
    reference = re.fullmatch(r'查看观测\s*[#＃](\d+)[。]?', text.strip())
    resume = night_followup(text)
    compare = False
    if resume:
        channels = tuple(t['channel'] for t in previous.get('binding', ()))
        if not channels:
            raise ValueError('原会话还没有可回查的技能复盘。')
    else:
        chosen = selected_channels(child_row) if not re.search(r'整批|全部|所有', text) else ()
        channels = explicit or chosen or tuple(sorted(granted.intersection(mapping)))
        compare = len(channels) == 1 and (skill.compare_peers or bool(re.search(r'同批|单独|只有|自己的问题|其他|其它|一起', text)))
        if re.search(r'只(?:查|看)(?:目标|这台|这一台)|不(?:用)?(?:对照|对比)', text):
            compare = False
        if compare:
            channels += tuple(sorted(granted.intersection(mapping).difference(channels)))
    if not channels or not set(channels) <= granted.intersection(mapping):
        raise ValueError('请核对当前批次和本机诊断授权范围，所选 DUT 需同时在两者之内。')
    targets = tuple(EvidenceTarget(project.project_id, record['owner'], record['run_id'],
                    record['revision'], mapping[n], n) for n in channels)
    revision = owner.access.permission_revision
    if resume and previous.get('range', {}).get('permission_revision') != revision:
        raise ValueError('原查询授权已变化，请重新发起夜间复盘。')
    state = start_review(chat.store, sid, targets, resume, dict(night=True, compare=compare, permission_revision=revision))
    grant = chat.permission(sid)

    def guard():
        with ledger.lock:
            current = ledger.records.get(record['owner'], {})
            live = all(current.get(k) == record.get(k) for k in ('run_id', 'project_id', 'revision', 'state'))
        if (not live or host._closing.is_set() or project.project_id in host._project_closes or
                host._service.projects.opened.get(project.project_id) is not context or
                context.identity.revision != record['revision'] or
                chat.permission(sid) != grant or owner.access.permission_revision != revision or
                not set(channels) <= set(owner.incident_peer_channels(owner.store.chat(child)))):
            raise ValueError('授权或运行批次已变化，请重新发起复盘。')

    def read(stop, identifier):
        guard()
        if reference:
            result = read_reference(context, record, targets, stop, state, int(reference[1]), time, guard)
        else:
            result = run_review(context, record, targets, stop, chat.store, sid, state, time, guard)
        guard()
        return night_summary(result, skill, identifier)
    return read, guard


def upgrade_receipts(owner, root, sid):
    """Collect only jobs owned by this native thread; retain original per-channel identities."""
    adapter = owner._local_business_adapter()
    jobs = adapter.service.jobs
    rows = []
    principal = principal_key(('local', root, owner.conversation.execution.context.identity.project_id))
    owner_thread = thread_id(owner.store.chat(sid))
    with owner.store.lock:
        sessions = [owner.store.chat(key) for key, in owner.store.db.execute(
            "SELECT id FROM chat_sessions WHERE id=? OR json_extract(payload,'$.thread_root')=?",
            (owner_thread, owner_thread))]
    for session in sessions:
        if (source_identity(session.get('source')) != source_identity(None) or
                (session.get('profile') or {}).get('protocol') == 'zcode'):
            continue
        if (session.get('native_dispatch') or {}).get('capability') in ('device.version', 'firmware.upgrade'):
            receipt = adapter.receipt(session['id'])
            if receipt:
                targets = [DiagnosticTarget(**t) for t in session.get('batch_targets', ())]
                bindings = receipt['request'].get('readback_targets') or {str(t.channel): fingerprint(t) for t in targets}
                rows.append((receipt, bindings))
        for receipt in jobs.version_readback_history(principal, session['id']):
            rows.append((receipt, receipt['request'].get('readback_targets', {})))
    return rows


def upgrade_report(rows, skill, expected='', job='', channels=(), count=0):
    originals = [r for r in rows if r[0]['capability_id'] == 'firmware.upgrade'
                 and (not job or r[0]['job_id'] == job)
                 and (not count or len(r[0]['request']['arguments']['channel_ids']) == count)
                 and set(channels) <= set(r[0]['request']['arguments']['channel_ids'])]
    if not originals:
        return '本会话没有匹配的原升级任务，请核对项目、会话和任务编号。', ''
    original, bindings = max(originals, key=lambda item: item[0]['created'])
    job = original['job_id']
    outcomes, sources = [], []
    for n in channels or original['request']['arguments']['channel_ids']:
        key = str(n)
        matching = [r for r, targets in rows if r['capability_id'] == 'device.version'
                    and original['state'] in TERMINAL and r['created'] >= original['updated']
                    and bindings.get(key) and targets.get(key) == bindings[key]
                    and n in r['request']['arguments']['channel_ids']]
        read = max(matching, key=lambda r: r['created']) if matching else None
        value = ''
        if read:
            sources.append(read['job_id'])
            items = [i for i in (read.get('result') or {}).get('items', ())
                     if str(i.get('channel', '')).rsplit('_', 1)[-1].lstrip('0') == str(n)]
            if len(items) == 1 and read['state'] in ('succeeded', 'failed') and (
                    items[0].get('status') == 'succeeded' or read['state'] == 'succeeded'
                    and items[0].get('status') is None and not items[0].get('error')):
                value = items[0].get('software_version') or ''
        note = '待核实 · 尚无原任务结束后、目标一致的有效版本读值'
        if not bindings.get(key):
            note = '待核实 · 原任务缺少可核对的目标映射'
        if value:
            note = (('一致' if value == expected else '不一致') + f' · 实读 {value}' + ('' if skill.concise else f' · 预期 {expected}')
                    if expected else '待核实 · 实读 ' + value)
        outcomes.append(f'DUT{n:02d} · {note}')
    sections = {'逐台版本': '\n'.join(outcomes), '原任务': f'原升级任务 {job} · {JOB_STATES[original["state"]]}',
                '回执依据': '读回依据 · ' + ('、'.join(dict.fromkeys(sources)) or '尚无可核对回执')}
    return render_sections(skill, sections) + ('' if expected else '\n请回复“目标版本 V…”补充预期软件版本。'), job
