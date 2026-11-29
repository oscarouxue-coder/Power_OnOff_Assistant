"""Read historical disconnect episodes within one authenticated aging snapshot."""
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import re
import time
from uuid import uuid4

from src.models.project_profile import COLLECTOR_LABELS
from src.models.ai_session_scope import DUT_PREFIX


_CHANNEL = rf'(?:{DUT_PREFIX}\s*[0-9]+|[0-9]+\s*号通道)'
_GOAL = re.compile(
    r'^(?:请|麻烦)?\s*(?:帮我)?\s*(?:查一下|查查|查|看看|核对|比较|对比|分析|排查)?\s*'
    r'(?:(?P<project>[^\n，。；,;]{1,80}?)\s*项目\s*)?'
    rf'(?P<channels>{_CHANNEL}(?:\s*(?:和|与|、|及|,|，)\s*{_CHANNEL})*)?\s*'
    r'(?:的)?(?:(?:最近|近|最后)\s*(?P<count>[0-9]+|[零一二两三四五六七八九十]+)\s*次\s*掉线'
    r'|(?P<night>昨晚)\s*(?:的?掉线(?:了几次|次数)?|掉了几次(?:线)?|有几次掉线))'
    r'(?:情况|记录|原因|有没有共同原因|是否有共同原因|有无共同原因)?[？?。.]?'
    r'(?:[，,。；;\s]*(?:挂测继续跑|保持挂测|不要停止挂测|查完告诉我依据|给出依据|列出证据))*[。.!！]?$', re.I)
RESUME = '继续掉线排查'
HISTORY_TOOL = dict(name='read_disconnect_history', description='核对当前授权通道持续老化批次最近三次离线区间及同时段业务观测。返回历史证据编号，实时查询不能反推历史根因。',
                    parameters=dict(type='object', properties={}, additionalProperties=False))


def bound_channel_report(execution, channel, stop):
    from src.services.qt_channel_evidence import EvidenceTarget, display_channels, incident_channel
    context = execution.context
    ledger = execution.workspace.status
    with ledger.lock:
        matches = [dict(r) for r in ledger.records.values()
                   if r.get('operation') == 'service_aging.start' and r.get('state') == 'running'
                   and r.get('project_id') == context.identity.project_id and r.get('revision') == context.identity.revision]
    if len(matches) != 1:
        raise ValueError('当前项目没有唯一、运行中且版本匹配的持续老化任务。')
    record, = matches
    duts = [dut for dut, number in display_channels(context, record) if number == channel]
    if len(duts) != 1:
        raise ValueError('运行快照没有该通道的唯一 DUT。')
    target = EvidenceTarget(context.identity.project_id, record['owner'], record['run_id'], record['revision'], duts[0], channel)
    data = incident_channel(context, record, target, stop, time.time)
    return dict(target=asdict(target), history=channel_report(channel, data))


def _match_question(text):
    channels = rf'{_CHANNEL}(?:\s*(?:和|与|、|及|,|，)\s*{_CHANNEL})*'
    question = re.sub(rf'昨晚\s*({channels})', r'\1 昨晚', text.strip(), flags=re.I)
    return _GOAL.fullmatch(question)


def incident_range(text):
    match = _match_question(text.partition('\n')[0])
    if not match:
        return {}
    if match['night']:
        return {'night': True}
    value = match['count'].replace('两', '二')
    digits = '零一二三四五六七八九'
    if value.isascii() and len(value) <= 3:
        count = int(value)
    elif value in digits and len(value) == 1:
        count = digits.index(value)
    elif re.fullmatch('[一二三四五六七八九]?十[一二三四五六七八九]?', value):
        tens, ones = value.split('十')
        count = (digits.index(tens) if tens else 1) * 10 + (digits.index(ones) if ones else 0)
    else:
        raise ValueError('请使用 1 至 999 的掉线次数。')
    if count < 1:
        raise ValueError('掉线次数必须大于零。')
    return {'count': count}


def incident_goal(text, project_name):
    match = _match_question(text)
    if match is None:
        return None
    incident_range(text)
    name = (match['project'] or '').strip()
    if name and name not in ('当前', '本') and project_name not in (name, name + '项目', name + ' 项目'):
        raise ValueError('指定项目与当前聊天项目不一致，请打开目标项目后重试。')
    channels = tuple(dict.fromkeys(int(n) for n in re.findall(r'\d+', match['channels'] or '')))
    if any(not 1 <= n <= 16 for n in channels):
        raise ValueError('目标无效：DUT 必须在 DUT01 到 DUT16 之间。')
    return channels


def clarified_channels(text):
    answer = text.strip()
    if re.fullmatch(r'[0-9]{1,2}', answer):
        answer = '通道' + answer
    if re.fullmatch(rf'{_CHANNEL}(?:\s*(?:和|与|、|及|,|，)\s*{_CHANNEL})*', answer, re.I):
        return incident_goal(answer + '最近三次掉线', '')
    return None


def observation_reference(text):
    match = re.fullmatch(r'查看观测\s*[#＃]\s*([1-9]\d{0,17})', text.strip())
    return int(match[1]) if match else None


def saved_channels(session):
    checkpoint = session.get('qt_incident_review')
    rows = checkpoint.get('binding') if isinstance(checkpoint, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
        return ()
    channels = tuple(row.get('channel') for row in rows if isinstance(row, dict))
    if len(channels) != len(rows) or any(type(n) is not int or not 1 <= n <= 16 for n in channels):
        return ()
    return channels if len(set(channels)) == len(channels) else ()


def _stamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec='milliseconds')


def read_episodes(db, query, job, dut, run, now, snapshot=None):
    """The caller owns the read-only transaction, cancellation and query budget."""
    snapshot = dict(snapshot or {})
    if 'through' not in snapshot:
        snapshot['through'] = db.execute('SELECT coalesce(max(id),0) FROM observations').fetchone()[0]
    snapshot.setdefault('at', now)
    start = snapshot.get('start', run['started'])
    requested_end = snapshot['at']
    data = dict(events=[], snapshot=snapshot, coverage=None, start=start, end=requested_end)
    base = query + ' AND o.dut=? AND o.kind=\'sample\' AND o.at BETWEEN ? AND ? AND o.id<=?'
    args = (job, dut, max(start, run['started']), requested_end, snapshot['through'])
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='feed_receipts'").fetchone():
        return data
    presence = base + " AND o.collector='dut_presence' AND s.source='jsonl' AND f.event_id IS NOT NULL"

    def heartbeat(outcome, *, before=None, after=None, earliest=False):
        # Seek by outcome. Thousands of normal samples after an outage must
        # not push that outage outside the history visible to the operator.
        sql = presence + ' AND o.outcome=?'
        values = [*args, outcome]
        if before is not None:
            sql += ' AND o.at<?'
            values.append(before)
        if after is not None:
            sql += ' AND o.at>?'
            values.append(after)
        sql += """ AND NOT EXISTS (SELECT 1 FROM observations other JOIN feed_receipts proof
            ON proof.observation_id=other.id WHERE other.job=o.job AND other.dut=o.dut
            AND other.collector=o.collector AND other.kind='sample' AND other.at=o.at
            AND other.outcome<>o.outcome AND other.id<=?)"""
        order = 'ASC' if earliest else 'DESC'
        row = db.execute(sql + f' ORDER BY o.at {order},o.id {order} LIMIT 1',
                         (*values, snapshot['through'])).fetchone()
        if row is None:
            return None
        point = dict(id=row['id'], at=row['at'], boot=None)
        if outcome == 'healthy':
            boot = db.execute('SELECT min(boot_id),min(id),count(DISTINCT boot_id) FROM (' + presence +
                ' AND o.at=?) WHERE boot_id IS NOT NULL',
                (*args, row['at'])).fetchone()
            if boot[2] == 1:
                point.update(boot=boot[0], id=boot[1])
        return point

    events = []
    before = None
    while snapshot.get('night') or len(events) < snapshot.get('count', 3):
        last = heartbeat('abnormal', before=before)
        if last is None:
            break
        prior = heartbeat('healthy', before=last['at'])
        first = heartbeat('abnormal', after=prior['at'] if prior else None, earliest=True)
        online = heartbeat('healthy', after=last['at'], earliest=True)
        end = online['at'] if online else last['at']
        evidence = []
        # Keep one real observation per collector and outcome, retaining counterevidence.
        related = db.execute('SELECT collector,outcome,source,MAX(id) AS ref FROM (' + base +
            " AND o.collector!='dut_presence') WHERE at BETWEEN ? AND ? "
            "AND (source='icmp' OR (source='jsonl' AND event_id IS NOT NULL)) "
            'GROUP BY collector,outcome,source ORDER BY collector,outcome', (*args, first['at'], end))
        for row in related:
            evidence.append(dict(row))
        boot_changed = None
        if prior and online and prior['boot'] and online['boot']:
            boot_changed = prior['boot'] != online['boot']
        events.append(dict(at=first['at'], first=first['id'], last=last['id'],
            recovery=online['id'] if online else None, recovered_at=online['at'] if online else None,
            prior=prior['id'] if prior else None, boot_changed=boot_changed, evidence=evidence))
        if prior is None:
            break
        before = prior['at']
    data['events'] = events
    if events and not snapshot.get('night'):
        # A last-N query can seek past weeks of normal heartbeats. Keep its
        # coverage summary bounded as well, without claiming continuous coverage.
        first = [heartbeat(state, earliest=True) for state in ('abnormal', 'healthy')]
        last = [heartbeat(state) for state in ('abnormal', 'healthy')]
        data['coverage'] = dict(first=min(p['at'] for p in first if p), last=max(p['at'] for p in last if p),
                                complete=None)
        return data

    points = db.execute('SELECT at,min(outcome),max(outcome) FROM (' + presence +
                        ') GROUP BY at ORDER BY at', args)
    first_at = previous = None
    complete = True
    for at, low, high in points:
        if low != high or low not in ('healthy', 'abnormal'):
            complete = False
            continue
        if first_at is None:
            first_at = at
        if at - (previous if previous is not None else start) > (run['freshness'] or 0):
            complete = False
        previous = at
    if first_at is not None:
        data['coverage'] = dict(first=first_at, last=previous, complete=complete and
                                requested_end - previous <= (run['freshness'] or 0) and start >= run['started'])
    return data


def channel_report(channel, data):
    events = data['events']
    snapshot = data.get('snapshot', {})
    count = str(len(events)) if snapshot.get('night') else f"{len(events)}/{snapshot.get('count', 3)}"
    lines = [f'DUT{channel:02d} · 核实 {count} 次离线区间（UTC）']
    if 'start' in data:
        if not events and not (data['coverage'] or {}).get('complete'):
            lines[0] = f'DUT{channel:02d} · 观测不足，无法核定掉线次数'
        lines.append(f"查询时段（本机时间） {datetime.fromtimestamp(data['start']):%Y-%m-%d %H:%M:%S} 至 "
                     f"{datetime.fromtimestamp(data['end']):%Y-%m-%d %H:%M:%S}")
        coverage = data['coverage']
        if coverage:
            lines.append(f"有效观测（UTC） {_stamp(coverage['first'])} 至 {_stamp(coverage['last'])}")
        if coverage and coverage['complete'] is None:
            lines.append('按有效记录列出最近离线区间，观测起止之间的连续性未核实。')
        elif not coverage or not coverage['complete']:
            lines.append('观测不足，未覆盖或存在观测间断；实际掉线次数仍待核实。')
        elif not events:
            lines.append('有有效观测，查询时段内未发现掉线。')
    common = None
    for event in events:
        line = f"{_stamp(event['at'])} 离线 #{event['first']}，末次离线 #{event['last']}"
        if snapshot.get('night') and not event['prior']:
            line += '（时段内首次可见，实际起点可能更早）'
        if event['recovery']:
            line += f"，恢复心跳 #{event['recovery']}（{_stamp(event['recovered_at'])}）"
        else:
            line += '，尚无后续恢复心跳'
        lines.append(line)
        if event['boot_changed'] is not None:
            relation = '不同' if event['boot_changed'] else '一致'
            lines.append(f"  离线前后心跳 #{event['prior']}、#{event['recovery']} 的启动标识{relation}。")
        markers = set()
        for row in event['evidence']:
            label = COLLECTOR_LABELS.get(row['collector'], row['collector'])
            state = {'abnormal': '异常', 'healthy': '正常'}.get(row['outcome'], '未知')
            lines.append(f"  {label} · {state} · {row['source']} · 观测 #{row['ref']}")
            markers.add((label, state))
        if not markers:
            lines.append('  缺少同通道、同时段的业务观测。')
        common = markers if common is None else common & markers
    if len(events) > 1:
        lines.append('共同观测：' + ('、'.join(k + v for k, v in sorted(common)) or '无可核实的共同业务观测'))
    if events and all(e['boot_changed'] is True for e in events):
        lines.append('每个已核实区间前后的设备启动标识均有变化，均有重启证据；重启触发原因未知。')
    else:
        lines.append('共同原因未知。')
    return '\n'.join(lines)


@dataclass(frozen=True)
class IncidentReviewResult:
    targets: tuple
    observations: tuple
    original: str = ''

    @property
    def target(self):
        return self.targets[0]

    @property
    def outcome(self):
        if self.original:
            return '已核对原批次的引用观测'
        return '核对 ' + '、'.join(f'DUT{t.channel:02d}' for t in self.targets) + ' 历史离线区间'

    def render(self, identifier):
        t = self.target
        parts = [f'本地查询 #{identifier} · 已完成\n项目 {t.project_id} · 任务 {t.job_id}\n批次 {t.run_id} · 版本 {t.revision}']
        if self.original:
            return '\n\n'.join([*parts, self.original])
        times = {}
        for target, data in zip(self.targets, self.observations):
            parts.append(channel_report(target.channel, data) + f'\n设备记录 ID {target.dut_id}')
            for event in data['events']:
                times.setdefault(event['at'], []).append(f"DUT{target.channel:02d} #{event['first']}")
        if len(self.targets) > 1:
            overlap = [f'{_stamp(at)} · ' + '、'.join(refs) for at, refs in sorted(times.items()) if len(refs) > 1]
            parts.append('跨通道核对 · ' + ('同一测量时间记录离线：\n' + '\n'.join(overlap)
                         if overlap else '各通道引用的离线起始观测没有相同测量时间。') + '\n无法据此确认共同根因。')
        parts.append('可发送“查看观测 #编号”核对本会话引用的原记录。')
        return '\n\n'.join(parts)


def start_review(store, session, targets, resume, query_range=None):
    binding = [asdict(t) for t in targets]
    with store.lock:
        saved = store.chat(session).get('qt_incident_review') or {}
        if resume and (not isinstance(saved, dict) or saved.get('binding') != binding
                       or not isinstance(saved.get('observations'), list) or len(saved['observations']) > len(targets)):
            raise ValueError('原排查的项目、批次或通道已变化，请发起新的排查。')
        state = dict(token=uuid4().hex, binding=binding, observations=saved['observations'] if resume else [])
        if resume:
            state['range'] = saved.get('range', {})
        else:
            selected = dict(query_range or {})
            now = selected.get('at', time.time())
            if selected.get('night'):
                today = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
                selected['start'] = (today - timedelta(hours=6)).timestamp()
                now = min(now, (today + timedelta(hours=6)).timestamp())
            state['range'] = dict(selected, at=now)
        store.update_chat(session, qt_incident_review=state)
        return state


def read_reference(context, record, targets, stop, checkpoint, reference, clock):
    from src.services.qt_channel_evidence import _verify_binding
    from src.services.service_aging_history import ServiceAgingHistory
    for target, data in zip(targets, checkpoint['observations']):
        for event in data['events']:
            ids = {event['first'], event['last'], event['prior'], event['recovery']}
            ids.update(r['ref'] for r in event['evidence'])
            if reference in ids:
                _verify_binding(target, context, record)
                history = ServiceAgingHistory(context, clock)
                row, _ = history.channel_observations(target.job_id, target.revision, target.dut_id, stop,
                    current_only=True, reference=reference)
                if row is None:
                    raise ValueError('原观测已无法读取。')
                original = (f"DUT{target.channel:02d} · 设备记录 ID {target.dut_id}\n观测 #{reference} · {_stamp(row['at'])} · "
                            f"{row['collector']} · {row['source']} · {row['outcome']}\n原文（最多 512 字符）：\n{row['evidence']}")
                return IncidentReviewResult(targets, (), original)
    raise ValueError('该编号不在本会话已核实的引用中。')


def run_review(context, record, targets, stop, store, session, checkpoint, clock):
    from src.services.qt_channel_evidence import incident_channel
    observations = list(checkpoint['observations'])
    for index, target in enumerate(targets):
        if stop.is_set():
            raise InterruptedError()
        # Recheck even completed sections against the current run on resume.
        snapshot = observations[0]['snapshot'] if observations else checkpoint.get('range')
        rows = incident_channel(context, record, target, stop, clock, verify_only=index < len(observations), snapshot=snapshot)
        if index >= len(observations):
            observations.append(rows)
        with store.lock:
            saved = store.chat(session).get('qt_incident_review') or {}
            if stop.is_set() or saved.get('token') != checkpoint['token']:
                raise InterruptedError()
            store.update_chat(session, qt_incident_review=dict(checkpoint, observations=list(observations)))
    return IncidentReviewResult(targets, tuple(observations))
