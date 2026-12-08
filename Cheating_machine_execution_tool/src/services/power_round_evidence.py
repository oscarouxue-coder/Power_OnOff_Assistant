"""Read one project's recorded power-cycle events. No device or task control entry points."""
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from hashlib import sha256
from time import monotonic, time
import re

from src.models.capabilities import CapabilityAuthority, CapabilityError, CapabilitySpec, object_schema
from src.services.power_run_overview import ROUND_STAGE, PowerRunOverview
from src.services.qt_log_history import channel_event_page, job_database_path
from src.services.qt_power_logs import _history_directories, _history_file_type, _material_observation, check_summary_database
from src.services.qt_archived_logs import _read_page, read_serial_log


CAPABILITY = 'power.rounds.read'
OPTIONS = {
    'batch': dict(type='string', maxLength=100),
    'cycle': dict(type='integer', minimum=1, maximum=1000000000),
    'before_cycle': dict(type='integer', minimum=1, maximum=1000000000),
    'count': dict(type='integer', minimum=1, maximum=20),
    'check': dict(type='string', enum=['all', 'login', 'ping', 'wifi', 'pon']),
}
CHECKS = {'login': '登录', 'ping': 'Ping', 'wifi': 'WiFi', 'pon': 'PON'}
CHECK_WORDS = {'login': r'登录|登陆|login', 'ping': 'ping', 'wifi': 'wifi|无线', 'pon': 'pon|注册'}
ACTIVE = {'running', 'stopping', 'queued', 'prepared'}
_DESCRIPTION = ('仅读取原始循环开关机事件与同批归档。channel_ids 只选本次获准的一台。batch 为 current、latest、previous '
                '或已知任务/归档编号。也可用 job:、run: 或 diagnostic: 限定编号类型，诊断编号需已有任务关联。'
                'cycle 指定轮，before_cycle 之前的已结束轮，count 最多 20。缺记录返回未知。')


@dataclass(frozen=True)
class RoundReadAuthority(CapabilityAuthority):
    read_guard: object = field(default=None, repr=False, compare=False)
    read_stop: object = field(default=None, repr=False, compare=False)
    diagnostic_batch: tuple = ()


def register(service):
    properties = dict(OPTIONS, channel_ids=dict(type='array', minItems=1, maxItems=1,
                      items=dict(type='integer', minimum=1, maximum=16)))
    service.registry.register(CapabilitySpec(CAPABILITY, '查看 DUT 开关机轮次', _DESCRIPTION,
        object_schema(properties, ('channel_ids',)), lambda args, authority: read_rounds(
            service.project_context, service.jobs.project_status, args, authority,
            guard=getattr(authority, 'read_guard', None), stop=getattr(authority, 'read_stop', None)), sources=('local',)))


def _record(context, ledger, selector, number, guard):
    with ledger.lock:
        candidates = [r.copy() for r in ledger.records.values()
                      if r.get('project_id') == context.identity.project_id and r.get('operation') in ('aging.start', 'pipeline.start')]
    candidates.sort(key=lambda r: r.get('created_at', 0), reverse=True)
    lookup = selector not in (None, 'current', 'latest', 'previous')
    if lookup:
        namespace, separator, value = selector.partition(':')
        field_name = {'job': 'owner', 'run': 'run_id'}.get(namespace) if separator else None
        if field_name:
            candidates = [r for r in candidates if value == r.get(field_name)]
        else:
            candidates = [r for r in candidates if selector in (r['owner'], r['run_id'])]
    if lookup and len(candidates) > 1:
        raise ValueError('该编号对应多个任务或归档，请指定唯一的任务编号。')
    check_summary_database(job_database_path(context))
    overview = PowerRunOverview()
    def participates(record):
        guard()
        definition = overview._definition(context, record)
        if not definition or not definition[0]:
            if lookup:
                raise ValueError('该批次缺少可核对的开关机任务记录')
            return False
        if number not in definition[1]:
            if lookup:
                raise ValueError('该 DUT 未参测指定批次')
            return False
        return True

    def recent(records, index=0):
        matches = []
        for item in records:
            if len(matches) > index and matches[index].get('created_at') != item.get('created_at'):
                break
            if participates(item):
                matches.append(item)
        if len(matches) <= index:
            return None
        stamp = matches[index].get('created_at')
        tied = [r for r in matches if r.get('created_at') == stamp]
        if len(tied) > 1:
            raise ValueError('该 DUT 有多个批次的记录时间相同，请指定归档批次：' + '、'.join(r['run_id'] for r in tied[:3]))
        return matches[index]

    if lookup or selector == 'latest':
        record = recent(candidates)
    else:
        active = [r for r in candidates if r['state'] in ACTIVE and participates(r)]
        if len(active) > 1 and selector != 'previous':
            raise ValueError('该 DUT 有多个进行中的批次，请指定归档批次：' + '、'.join(r['run_id'] for r in active[:3]))
        if active and selector != 'previous':
            record = active[0]
        else:
            history = (r for r in candidates if r['state'] not in ACTIVE)
            record = recent(history, int(selector == 'previous' and not active))
    if record is None:
        raise ValueError('该项目和 DUT 没有符合范围的开关机批次记录')
    directories = _history_directories(context, record['owner'], record, summary=True)
    folder = next((d for d, channel in directories.items() if channel == number), None)
    if folder is None:
        raise ValueError('该 DUT 未参测指定批次')
    return record, folder


def _observation(row, channel):
    identifier, at, source, cycle, status, detail, stage = row
    try:
        at = float(at)
        datetime.fromtimestamp(at)
    except (ValueError, TypeError, OverflowError, OSError):
        at = None
    detail = detail if isinstance(detail, str) else ''
    round_stage = ''
    if source == 'aging':
        match = ROUND_STAGE.fullmatch(stage or detail)
        if match:
            cycle = int(match[1])
            round_stage = match[2]
            status = 'running' if round_stage == '执行中' else 'success'
        elif re.fullmatch(r'等待第[1-9]\d*轮', stage or detail):
            cycle = int((stage or detail)[3:-1])
            status = 'waiting'
        elif type(cycle) is not int:
            return None  # A batch or channel status alone does not identify a round.
    elif status in ('success', 'failed'):
        # History also contains individual command/WiFi outcomes and transient Ping errors.
        if not detail.startswith(('续跑成功：', '续跑失败：')):
            status = 'check_success' if status == 'success' else 'check_failed'
    if type(cycle) is not int or cycle < 1 or status not in (
            'waiting', 'running', 'success', 'failed', 'retry', 'resume', 'error', 'check_success', 'check_failed'):
        return None
    # Free-form details may quote credentials or neighbouring DUTs. Export typed facts only.
    foreign = any(int(n) != channel for n in re.findall(r'(?:DUT|通道|CH)\s*[【#]?\s*(\d+)', detail, re.I))
    if foreign:
        return None  # The text attributes this observation to a different target.
    checks = [name for name, pattern in CHECK_WORDS.items() if re.search(pattern, detail, re.I)]
    return cycle, dict(id=identifier, at=at, status=status, round_stage=round_stage, checks=checks)


def _log_refs(folder, channel, guard):
    if not folder.is_dir() or folder.resolve() != folder:
        return []
    found = {}
    # No recency fallback. Multiple files of a kind need an exact attempt binding.
    for path in folder.iterdir():
        guard()
        kind = _history_file_type(path.name, channel)
        if kind:
            found[kind] = None if kind in found else path
    refs = []
    for kind, path in found.items():
        if path is None or path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            continue
        page = _read_page(path, None)
        offset = page.next_cursor.offset if page.next_cursor else 0
        for i, entry in enumerate(page.entries, 1):
            if '跨页长行片段' in page.note or i == len(page.entries) and '最后一行可能仍在写入' in page.note:
                continue
            observed = _material_observation(kind, entry.message, channel)
            if observed:
                # Synthetic or legacy filenames may contain unrelated operands. Use a stable file key.
                key = sha256(path.name.encode('utf-8')).hexdigest()[:12]
                refs.append(dict(source=f'{kind}[{key}]@{offset}:{i}', observed=observed[1], time=observed[0]))
    return refs[-4:]


def project_log_summary(context, ledger, jobs, number, authority):
    """Serve the existing log tool using the project-owned run and bounded material reader."""
    authority.check((number,))
    if ledger is None:
        return dict(channel=number, state='missing', notice='项目运行台账不可用。')
    deadline = monotonic() + 8
    stop = getattr(authority, 'read_stop', None)
    guard = getattr(authority, 'read_guard', None)
    def check():
        if (stop and stop.is_set()) or monotonic() >= deadline:
            raise InterruptedError('读取归档已取消或超时')
        if guard is not None:
            guard()
    try:
        record, folder = _record(context, ledger, None, number, check)
        if authority.source != 'local':
            jobs.status(record['owner'], authority)
        refs = _log_refs(folder, number, check)
        check()
    except (OSError, ValueError) as exc:
        if isinstance(exc, (CapabilityError, InterruptedError)):
            raise
        return dict(channel=number, state='missing', notice=str(exc))
    if not refs:
        return dict(channel=number, batch=record['run_id'], state='missing', notice='该批次没有可归属的通道日志片段。')
    return dict(channel=number, batch=record['run_id'], observations=refs, state='recorded',
                content='\n'.join(r['source'] + ' · ' + r['observed'] for r in refs), truncated=True)


def aligned_serial(context, evidence, binding, guard):
    """Expose only the timestamp of an RX record in the same second as a cited event."""
    if not binding or binding[0] != evidence['job']:
        return None
    _, vlan, port, session, original_path, since = binding
    path = Path(original_path)
    if session.log_path != path or not path.name.lower().startswith(f'{vlan}_{port}_'.lower()):
        return None
    times = {datetime.fromtimestamp(r['at']).strftime('%Y-%m-%d_%H:%M:%S'): r['cycle']
             for r in evidence['rows'] if r.get('at')}
    try:
        guard()
        if not path.is_file() or path.stat().st_nlink != 1:
            return None
        page = read_serial_log(context, path, None, since=since)
        offset = page.next_cursor.offset if page.next_cursor else 0
        for i, entry in enumerate(page.entries, 1):
            stamp, _, rest = entry.message.partition(' ')
            if stamp in times and rest.startswith('RX ') and not (i == len(page.entries) and page.note):
                return f'第{times[stamp]}轮事件与同批串口 RX 记录同秒 · {stamp} · {path.name}@{offset}:{i}'
    except (OSError, ValueError):
        return None
    return None


def read_rounds(context, ledger, args, authority, *, guard=None, stop=None):
    number, = args['channel_ids']
    authority.check((number,))
    if authority.source != 'local' or not context or not ledger:
        raise CapabilityError('source_forbidden', '需要本机已授权项目和目标')
    deadline = monotonic() + 8
    def cancelled():
        return bool(stop and stop.is_set()) or monotonic() >= deadline
    def check():
        if cancelled():
            raise InterruptedError('开关机证据读取已取消或超时')
        if guard is not None:
            guard()
    check()
    selector = args.get('batch')
    if selector and selector.startswith('diagnostic:'):
        binding = getattr(authority, 'diagnostic_batch', ())
        if len(binding) != 2 or not binding[1] or selector[11:] != binding[0]:
            raise ValueError('该 AI 诊断批次缺少与开关机任务的可验证关联。')
        selector = 'job:' + binding[1]
    record, folder = _record(context, ledger, selector, number, check)
    job = record['owner']
    events = {}
    cursor = None
    # Descending immutable event IDs pin the first page. Older pages cannot acquire newer rows.
    for _ in range(64):
        check()
        page, cursor = channel_event_page(context, job, number, cursor, rounds=True, cancelled=cancelled)
        for raw in page:
            parsed = _observation(raw, number)
            if parsed:
                cycle, event = parsed
                events.setdefault(cycle, []).append(event)
        if cursor is None:
            break
    anchor = args.get('cycle')
    before = args.get('before_cycle')
    count = args.get('count', 1)
    def verdict(rows):
        return next((r['status'] for r in rows if r['status'] not in ('error', 'check_success', 'check_failed')), None)
    cycles = sorted(events, reverse=True)
    if anchor:
        cycles = [anchor]
    elif before:
        cycles = [n for n in cycles if n < before and verdict(events[n]) in ('success', 'failed')]
    check_type = args.get('check', 'all')
    result = []
    for n in cycles[:count]:
        rows = events.get(n, [])
        last = next(iter(rows), {})
        status = verdict(rows)
        current = status in ('waiting', 'running', 'retry', 'resume') and n == max(events) and record['state'] in ACTIVE
        final = {'success': '成功', 'failed': '失败'}.get(status, '执行中' if current else '未知')
        anomalies = [r for r in rows if r['status'] in ('retry', 'failed', 'check_failed', 'error')]
        relevant = [r for r in rows if check_type in r['checks']]
        if check_type != 'all':
            anomalies = [r for r in anomalies if check_type in r['checks']]
        outcome = next((r for r in rows if r['status'] == status), None)
        refs = list(dict.fromkeys(r['id'] for r in [*([outcome] if outcome else []), *relevant[:2], *anomalies[:2]]))
        if not refs and rows:
            refs = [rows[0]['id']]
        at = (outcome or last).get('at')
        duration = None
        if not cursor and outcome and outcome['round_stage'] in ('完成', '测试正常') and at is not None:
            starts = [r for r in rows if r['round_stage'] == '执行中']
            if (len(starts) == 1 and sum(r['round_stage'] in ('完成', '测试正常') for r in rows) == 1
                    and starts[0]['id'] < outcome['id'] and starts[0]['at'] is not None
                    and starts[0]['at'] <= at and not any(r['status'] == 'resume' for r in rows)):
                duration = at - starts[0]['at']
                refs.append(starts[0]['id'])
        result.append(dict(cycle=n, result=final, at=at, duration_seconds=duration,
            stage='等待本轮开始' if status == 'waiting' else '',
            retry=any(r['status'] == 'retry' for r in rows),
            checks=sorted({k for r in anomalies for k in r['checks'] if check_type in ('all', k)}), exceptions=bool(anomalies),
            check_observed=bool(relevant), events=refs, incomplete=not rows or bool(cursor),
            stale=bool(status not in ('failed', 'success') and at and time()-at > 300)))
    try:
        logs = _log_refs(folder, number, check)
    except (OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, InterruptedError):
            raise
        logs = []
    check()
    return dict(project=context.identity.name, project_id=context.identity.project_id, channel=number,
                batch=record['run_id'], job=job, rows=result, check=check_type, log_refs=logs,
                truncated=bool(cursor), last_cycle=max(events, default=None), batch_state=record['state'],
                missing=[n for n in range(before-1, max(0, before-1-count), -1) if n not in events] if before else [],
                historical_fallback=selector in (None, 'current') and record['state'] not in ACTIVE)


def describe(result):
    header = f"{result['project']} · DUT{result['channel']:02d} · 批次 {result['batch']}"
    lines = []
    for row in result['rows']:
        notes = [row['result']]
        if row['stage']:
            notes.append(row['stage'])
        if row['retry']:
            notes.append('有重试')
        if row.get('duration_seconds') is not None:
            notes.append(f"已记录的轮次起止间隔 {row['duration_seconds']:.2f} 秒")
        if row['exceptions']:
            notes.append('过程异常' + ('（' + '、'.join(CHECKS[k] for k in row['checks']) + '）' if row['checks'] else ''))
        if result['check'] != 'all' and not row['check_observed']:
            notes.append('缺少' + CHECKS[result['check']] + '检测记录')
        if row['result'] in ('执行中', '未知'):
            notes.append('缺少轮次结束记录，离线原因待核实')
        if row['stale']:
            notes.append('最近发布时间已超过 5 分钟，当前状态待核实')
        if row['at'] is not None:
            notes.append(datetime.fromtimestamp(row['at']).strftime('%Y-%m-%d %H:%M:%S'))
        elif row['events']:
            notes.append('发布时间未知')
        if row['events']:
            notes.append('事件 ' + '、'.join('#'+str(i) for i in row['events']))
        lines.append(f"第{row['cycle']}轮 " + ' · '.join(notes))
    if not lines:
        lines.append('此范围没有已记录的轮次。')
    if result['missing']:
        lines.append('基准轮之前缺少记录的轮号：' + '、'.join(map(str, result['missing'])))
    if result['truncated']:
        lines.append('已达读取上限，更早记录未核对。')
    if result['historical_fallback']:
        lines.insert(0, '该 DUT 没有进行中的批次。以下为最近一次归档。')
    materials = ['批次日志 ' + r['source'] + ' · ' + r['observed'] for r in result['log_refs']]
    return '\n'.join([*lines, header, *(materials or ['该批缺少可归属到此 DUT 的日志片段。'])])
