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
_COMPARE = re.compile(
    r'^(?P<goal>.+?)[，,。；;]\s*(?:请)?(?:帮我)?(?:查一下|看看|查查|判断|确认|核对|对比)'
    r'(?:一下)?(?:是(?:不是|否)(?:它|这台)(?:自己|本身)的问题|(?:同批(?:次)?(?:其他)?(?:DUT|样机|通道))'
    r'(?:是否|有没有|有无)(?:也|同时|一起|同期)?(?:掉线|离线))[？?。！!]?$', re.I)
_NIGHT_COUNT = re.compile(r'昨晚\s*掉线(?:了)?(?:[0-9]+|[零一二两三四五六七八九十]+)\s*次')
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


def comparison_goal(text):
    match = _COMPARE.fullmatch(text.partition('\n')[0].strip())
    if not match:
        return None
    goal = _NIGHT_COUNT.sub('昨晚掉线', match['goal'])
    return goal if _match_question(goal) else None


def incident_range(text, *, compare=False):
    goal = comparison_goal(text) if compare else text.partition('\n')[0]
    match = _match_question(goal) if goal is not None else None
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
        events.append(dict(at=first['at'], first=first['id'], last=last['id'], last_at=last['at'],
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

    points = db.execute('SELECT at,min(outcome),max(outcome),min(id) FROM (' + presence +
                        ') GROUP BY at ORDER BY at', args)
    first_at = first_ref = previous = last_ref = None
    complete = True
    for at, low, high, ref in points:
        if low != high or low not in ('healthy', 'abnormal'):
            complete = False
            continue
        if first_at is None:
            first_at, first_ref = at, ref
        if at - (previous if previous is not None else start) > (run['freshness'] or 0):
            complete = False
        previous, last_ref = at, ref
    if first_at is not None:
        data['coverage'] = dict(first=first_at, last=previous, refs=list(dict.fromkeys((first_ref, last_ref))), complete=complete and
                                requested_end - previous <= (run['freshness'] or 0) and start >= run['started'])
    return data


def compare_episodes(db, query, job, dut, run, snapshot):
    """Match actual peer samples to frozen target episodes under the reader's budget."""
    freshness = run['freshness'] or 0
    comparison = []
    for interval in snapshot['compare_windows']:
        start, end = interval['at'], interval['recovered_at'] or interval['last_at']
        rows = db.execute('SELECT at,MIN(outcome) AS low,MAX(outcome) AS high,MIN(id) AS ref FROM (' + query +
            ") WHERE dut_id=? AND kind='sample' AND collector='dut_presence' AND source='jsonl' "
            'AND event_id IS NOT NULL AND id<=? AND at BETWEEN ? AND ? GROUP BY at ORDER BY at',
            (job, dut, snapshot['through'], start - freshness, end + freshness))
        prior, first_online, following, abnormal = None, None, None, None
        for point in rows:
            stamp = point['at']
            healthy = point['low'] == point['high'] == 'healthy'
            if stamp < start:
                prior = point if healthy else None
                first_online = prior
            elif stamp > end:
                if healthy and prior is not None and stamp - prior['at'] <= freshness:
                    following = point
                break
            else:
                if point['low'] == point['high'] == 'abnormal':
                    abnormal = point
                    break
                if healthy and (stamp == start or (prior is not None and stamp - prior['at'] <= freshness)):
                    prior = point
                    first_online = first_online or point
                    if stamp == end:
                        following = point
                else:
                    prior = None
        if abnormal is not None:
            state, refs = '有同期离线观测', [abnormal['ref']]
        elif following is not None:
            state, refs = '有效在线观测覆盖该区间', list(dict.fromkeys((first_online['ref'], following['ref'])))
        else:
            state, refs = '观测不足', []
        comparison.append(dict(target_ref=interval['first'], state=state, refs=refs))
    return dict(comparison=comparison)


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
            if coverage.get('refs'):
                lines.append('时段边界观测 ' + '、'.join(f'#{ref}' for ref in coverage['refs']))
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
    cases: tuple = ()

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
            if 'comparison' in data:
                lines = [f'DUT{target.channel:02d} · 同批对照']
                for row in data['comparison']:
                    refs = ' · ' + '、'.join(f'观测 #{ref}' for ref in row['refs']) if row['refs'] else ''
                    lines.append(f"目标离线观测 #{row['target_ref']} · {row['state']}{refs}")
                parts.append('\n'.join(lines))
                continue
            parts.append(channel_report(target.channel, data) + f'\n设备记录 ID {target.dut_id}')
            for event in data['events']:
                times.setdefault(event['at'], []).append(f"DUT{target.channel:02d} #{event['first']}")
        if self.observations and self.observations[0]['snapshot'].get('compare'):
            primary = self.observations[0]
            comparisons = [data['comparison'] for data in self.observations[1:]]
            states = {row['state'] for peer in comparisons for row in peer}
            if len(self.targets) == 1:
                parts.append('无符合当前授权范围的同批对照 DUT。')
            elif not primary['events']:
                parts.append('缺少已核实的离线区间，无法按区间对照。')
            elif states == {'有效在线观测覆盖该区间'}:
                parts.append('有覆盖的同批对照 DUT 在上述区间保持在线；现有证据支持掉线集中于目标 DUT。')
            elif '有同期离线观测' in states:
                parts.append('至少一个已核实区间有同批 DUT 同期离线，应结合共享链路和各 DUT 证据继续核对。')
            else:
                parts.append('同批对照观测不足，无法判断影响是否仅限目标 DUT。')
            if len(primary['events']) > 48 and comparisons:
                parts.append('本次按最近 48 个离线区间完成同批对照。')
            parts.append('故障根因仍需结合其他证据核实。')
        elif len(self.targets) > 1:
            overlap = [f'{_stamp(at)} · ' + '、'.join(refs) for at, refs in sorted(times.items()) if len(refs) > 1]
            parts.append('跨通道核对 · ' + ('同一测量时间记录离线：\n' + '\n'.join(overlap)
                         if overlap else '各通道引用的离线起始观测没有相同测量时间。') + '\n无法据此确认共同根因。')
        if self.cases:
            parts.append('已确认案例参考 · 本次仍需按上方证据核实\n' + '\n'.join(
                f"案例 {case['id']} · {case['title']}\n适用范围：{case['scope']}\n案例复测记录：{case['verification']}"
                for case in self.cases))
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


def read_reference(context, record, targets, stop, checkpoint, reference, clock, guard=None):
    from src.services.qt_channel_evidence import _verify_binding
    from src.services.service_aging_history import ServiceAgingHistory
    if guard is not None:
        guard()
    for target, data in zip(targets, checkpoint['observations']):
        ids = {ref for row in data.get('comparison', ()) for ref in row['refs']}
        ids.update((data.get('coverage') or {}).get('refs', ()))
        for event in data.get('events', ()):
            ids.update((event['first'], event['last'], event['prior'], event['recovery']))
            ids.update(r['ref'] for r in event['evidence'])
        if reference in ids:
            _verify_binding(target, context, record)
            history = ServiceAgingHistory(context, clock)
            row, _ = history.channel_observations(target.job_id, target.revision, target.dut_id, stop,
                current_only=True, reference=reference)
            if row is None:
                raise ValueError('原观测已无法读取。')
            if guard is not None:
                guard()
            original = (f"DUT{target.channel:02d} · 设备记录 ID {target.dut_id}\n观测 #{reference} · {_stamp(row['at'])} · "
                        f"{row['collector']} · {row['source']} · {row['outcome']}\n原文（最多 512 字符）：\n{row['evidence']}")
            return IncidentReviewResult(targets, (), original)
    raise ValueError('该编号不在本会话已核实的引用中。')


def run_review(context, record, targets, stop, store, session, checkpoint, clock, guard=None):
    from src.services.ai_case_store import related_incident_cases
    from src.services.qt_channel_evidence import incident_case_scope, incident_channel
    observations = list(checkpoint['observations'])
    for index, target in enumerate(targets):
        if stop.is_set():
            raise InterruptedError()
        if guard is not None:
            guard()
        # Recheck even completed sections against the current run on resume.
        snapshot = observations[0]['snapshot'] if observations else checkpoint.get('range')
        if index and snapshot.get('compare'):
            events = observations[0]['events'][:48]
            snapshot = dict(snapshot, compare_windows=events)
        rows = incident_channel(context, record, target, stop, clock, verify_only=index < len(observations), snapshot=snapshot)
        if index >= len(observations):
            observations.append(rows)
        if guard is not None:
            guard()
        with store.lock:
            saved = store.chat(session).get('qt_incident_review') or {}
            if stop.is_set() or saved.get('token') != checkpoint['token']:
                raise InterruptedError()
            store.update_chat(session, qt_incident_review=dict(checkpoint, observations=list(observations)))
    cases = ()
    if observations and observations[0]['snapshot'].get('compare') and observations[0]['events']:
        events = observations[0]['events']
        symptoms = '掉线 离线' + (' 重启' if any(event['boot_changed'] is True for event in events) else '')
        scope = incident_case_scope(context, record, targets[0])
        cases = tuple({key: str(row[key])[:limit] for key, limit in
                       (('id', 64), ('title', 120), ('scope', 180), ('verification', 400))}
                      for row in related_incident_cases(store.cases(), symptoms, scope))
    if stop.is_set():
        raise InterruptedError()
    if guard is not None:
        guard()
    return IncidentReviewResult(targets, tuple(observations), cases=cases)
