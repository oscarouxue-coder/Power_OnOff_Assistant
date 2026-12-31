"""Bounded, read-only access to the selected project's original job database."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from heapq import nlargest
import json
import sqlite3

from src.models.qt_log_history import (ChannelHistoryEvent, HistoryEventFilter, HistoryJob, HistoryPage, LegacyRun,
    PowerBatch, PowerBatchFilter, job_event_channel, job_event_level, job_event_message, job_event_view)
from src.services.project_store import ProjectStore
from src.services.interrupted_task_review import read_task_review


JOBS_PER_PAGE = 50
EVENTS_PER_PAGE = 60
MAX_MESSAGE_CHARS = 8192
POWER_HISTORY_CAPABILITIES = frozenset(('aging.start', 'pipeline.start'))
ACTIVE_JOB_STATES = frozenset(('queued', 'running', 'stop_requested'))
POWER_HISTORY_STATES = ACTIVE_JOB_STATES | frozenset(('succeeded', 'failed', 'stopped', 'skipped', 'unknown'))

_LEGACY_STATES = {'succeeded': '成功', 'failed': '失败', 'skipped': '未执行', 'stopped': '已停止',
                  'unchecked': '已执行，未配置结果校验', 'unknown': '结果未知',
                  'running': '历史运行记录，结果未知', 'prepared': '历史准备记录，结果未知',
                  'queued': '历史排队记录，结果未知', 'stopping': '历史停止请求，结果未知'}


def _valid_time(value):
    # Unix timestamps representable between years 1 and 9999.
    return type(value) in (int, float) and -62135596800 <= value <= 253402300799


def _legacy_time(value):
    if _valid_time(value):
        try:
            return datetime.fromtimestamp(value).strftime('%Y-%m-%d %H:%M:%S')
        except (ValueError, OverflowError, OSError):
            pass
    return '—'


def read_legacy_runs(status, project_id, before=None):
    """Page the original GUI ledger by immutable creation time and owner."""
    prefix = 'gui:' + project_id + ':'
    if before is not None and not (isinstance(before, tuple) and len(before) == 2 and _valid_time(before[0])
                                   and isinstance(before[1], str) and before[1].startswith(prefix)):
        raise ValueError('运行记录分页位置无效，请重新读取最新记录')
    # The lock protects the service dictionary and mutable state fields. Search the
    # shallow snapshot outside the lock, then copy just the selected records.
    with status.lock:
        records = status.records.copy()

    def keys():
        for owner, record in records.items():
            if owner.startswith(prefix) and record.get('project_id') == project_id:
                created = record.get('created_at')
                key = (created if _valid_time(created) else 0, owner)
                if before is None or key < before:
                    yield key

    positions = nlargest(JOBS_PER_PAGE + 1, keys())
    with status.lock:
        page = [records[owner].copy() for _, owner in positions[:JOBS_PER_PAGE]]
    entries = []
    for row in page:
        state = _LEGACY_STATES.get(row['state'], '状态未知')
        if row['state'] == 'unknown' and row.get('reconciled') is True:
            state = '已核实（原结果未知）'
        entries.append(LegacyRun(str(row.get('run_id') or '—'), str(row.get('operation') or '—'), state,
                                 str(row.get('revision') or '—'), _legacy_time(row.get('started_at')),
                                 _legacy_time(row.get('finished_at'))))
    return HistoryPage(tuple(entries), positions[JOBS_PER_PAGE - 1] if len(positions) > JOBS_PER_PAGE else None)


def _cursor(before):
    if before is None:
        return 2**63 - 1
    if type(before) is not int or not 0 < before < 2**63:
        raise ValueError('历史页边界无效，请重新打开任务历史')
    return before


def job_database_path(context):
    ProjectStore._validate_paths(context)
    database = context.history / 'ai/business/capability_jobs.sqlite3'
    if database.resolve() != database:
        raise ValueError('任务历史数据库路径指向项目外或重定向位置')
    return database


def power_history_channels(capability, payload):
    """Return the saved channel selection; None excludes tasks outside power history."""
    if capability not in POWER_HISTORY_CAPABILITIES:
        return None
    try:
        arguments = json.loads(payload)['arguments']
        tasks = arguments.get('tasks')
        channels = arguments.get('channel_ids')
    except (ValueError, TypeError, KeyError, AttributeError):
        return () if capability == 'aging.start' else None
    if capability == 'pipeline.start' and (not isinstance(tasks, list) or 'legacy_power_test' not in tasks):
        return None
    if not isinstance(channels, list) or any(type(number) is not int or not 1 <= number <= 16 for number in channels):
        return ()
    return tuple(sorted(set(channels)))


def read_power_batches(context, status, before, filters, *, active_jobs=(), closing_event=None):
    """Filter the project job ledger before paging, using original run timestamps when recorded."""
    if not isinstance(filters, PowerBatchFilter) or filters.state not in POWER_HISTORY_STATES | {''}:
        raise ValueError('挂测历史状态筛选无效')
    try:
        first, last = (date.fromisoformat(value).isoformat() if value else ''
                       for value in (filters.first_day, filters.last_day))
        if (first, last) != (filters.first_day, filters.last_day):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError('日期请使用 YYYY-MM-DD 格式') from None
    if first and last and first > last:
        raise ValueError('起始日期不能晚于截止日期')
    if before is not None and not (isinstance(before, tuple) and len(before) == 2
                                   and _valid_time(before[0]) and type(before[1]) is int and before[1] > 0):
        raise ValueError('挂测历史分页位置无效，请重新查询')

    def check_cancelled():
        if closing_event is not None and closing_event.is_set():
            raise InterruptedError

    check_cancelled()
    database = job_database_path(context)
    if not database.is_file():
        return HistoryPage((), None)
    project_id = context.identity.project_id
    with status.lock:
        records = {owner: record.copy() for owner, record in status.records.items()
                   if record.get('project_id') == project_id and record.get('operation') in POWER_HISTORY_CAPABILITIES}

    def matching_rows(rows):
        for rowid, job, capability, state, created, payload in rows:
            check_cancelled()
            if state not in POWER_HISTORY_STATES or (state in ACTIVE_JOB_STATES and job not in active_jobs):
                state = 'unknown'
            if filters.state and state != filters.state:
                continue
            record = records.get(job, {})
            if record.get('operation') != capability or record.get('owner') != job:
                record = {}
            started = record.get('started_at')
            started_text = _legacy_time(started)
            submitted = _legacy_time(created)
            timestamp = started if started_text != '—' else created if _valid_time(created) else 0
            key = (timestamp, rowid)
            day = (started_text if started_text != '—' else submitted)[:10]
            if ((before is not None and key >= before) or ((first or last) and day == '—')
                    or (first and day < first) or (last and day > last)):
                continue
            channels = power_history_channels(capability, payload)
            if channels is None:
                continue
            if started is None and state in ('queued', 'failed', 'stopped', 'skipped'):
                started_text = '未启动'
            yield key, PowerBatch(job, capability, state, started_text,
                                  _legacy_time(record.get('finished_at')), submitted, channels)

    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=.25)) as connection:
            if closing_event is not None:
                connection.set_progress_handler(closing_event.is_set, 1000)
            rows = connection.execute("SELECT rowid,id,capability,state,created,payload FROM jobs "
                                      "WHERE capability IN ('aging.start','pipeline.start')")
            page = nlargest(JOBS_PER_PAGE + 1, matching_rows(rows), key=lambda item: item[0])
    except sqlite3.Error as error:
        check_cancelled()
        raise ValueError('暂时无法读取挂测历史，请稍后重试') from error
    check_cancelled()
    return HistoryPage(tuple(entry for _, entry in page[:JOBS_PER_PAGE]),
                       page[JOBS_PER_PAGE - 1][0] if len(page) > JOBS_PER_PAGE else None)


def read_pretest_overview(context, job_id, state):
    """Obtain only the recorded verification outcome for this project's exact job."""
    try:
        database = job_database_path(context)
        if not database.is_file():
            return None
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=.1)) as connection:
            row = connection.execute("""
                SELECT json_extract(result, '$.outcome'), json_extract(result, '$.result.unchecked'),
                       json_extract(result, '$.result.passed')
                FROM jobs WHERE id=? AND capability='pretest.start' AND state=? AND json_valid(result)
            """, (job_id, state)).fetchone()
            return pretest_overview_result(state, *row) if row else None
    except (OSError, ValueError, sqlite3.Error):
        return None


def pretest_overview_result(state, outcome, unchecked, passed):
    if outcome == 'unchecked' or type(unchecked) is int and unchecked > 0:
        return 'unchecked'
    checks_passed = type(unchecked) is int and unchecked == 0 and type(passed) is int and passed > 0
    if state == 'succeeded' and (outcome == 'succeeded' or checks_passed):
        return 'completed'
    return None


def _event_preview(message, keyword):
    if len(message) <= MAX_MESSAGE_CHARS:
        return message
    head = message[:MAX_MESSAGE_CHARS]
    if keyword and keyword not in head.casefold():
        folded = message.casefold()
        offset = folded.find(keyword)
        if offset >= 0:
            # Unicode folding can expand one source character into several.
            if len(folded) != len(message):
                folded_index = 0
                for index, character in enumerate(message):
                    folded_index += len(character.casefold())
                    if folded_index > offset:
                        offset = index
                        break
            start = max(0, offset - min(100, max(0, MAX_MESSAGE_CHARS - len(keyword))))
            return '…' + message[start:start + MAX_MESSAGE_CHARS] + '\n[命中位置节选，原数据库保留原文]'
    return head + '\n[记录过长，本页仅显示前 8192 个字符，原数据库保留原文]'


def _history_review(context, job, updated):
    try:
        return read_task_review(context, job, updated)
    except (OSError, ValueError, TypeError):
        return '现场核对记录暂时无法读取'


def read_log_history(context, before, job_id=None, filters=HistoryEventFilter(), *, closing_event=None, target_job=None):
    def check_cancelled():
        if closing_event is not None and closing_event.is_set():
            raise ValueError('已取消任务历史读取')

    check_cancelled()
    boundary = _cursor(before)
    database = job_database_path(context)
    if not database.is_file():
        check_cancelled()
        return HistoryPage((), None)
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=.25)) as connection:
            check_cancelled()
            if closing_event is not None:
                connection.set_progress_handler(closing_event.is_set, 1000)
            if job_id is None:
                if target_job:
                    cursor = connection.execute('SELECT rowid FROM jobs WHERE id = ?', (target_job,)).fetchone()
                    if not cursor:
                        raise ValueError('此任务不属于当前项目的历史库')
                    boundary = cursor[0] + 1
                rows = connection.execute('SELECT rowid,id,capability,state,created,stage,updated FROM jobs '
                    'WHERE rowid < ? ORDER BY rowid DESC LIMIT ?', (boundary, JOBS_PER_PAGE + 1)).fetchall()
                entries = tuple(HistoryJob(identifier, capability, state,
                    datetime.fromtimestamp(created).strftime('%Y-%m-%d %H:%M:%S'),
                    _history_review(context, identifier, updated)
                    if state == 'unknown' and stage == 'process_interrupted' else '')
                    for _, identifier, capability, state, created, stage, updated in rows[:JOBS_PER_PAGE])
                check_cancelled()
                return HistoryPage(entries, rows[JOBS_PER_PAGE - 1][0] if len(rows) > JOBS_PER_PAGE else None)
            job = connection.execute('SELECT 1 FROM jobs WHERE id = ?', (job_id,)).fetchone()
            check_cancelled()
            if job is None:
                raise ValueError('此任务不属于当前项目的历史库')
            keyword = filters.keyword.casefold()
            project_name = context.identity.name

            def matches(stage, message):
                return ((not filters.level or job_event_level(stage) == filters.level) and
                        (filters.channel is None or job_event_channel(stage, message) == filters.channel) and
                        (not keyword or keyword in (job_event_message(job_id, stage, message) + project_name).casefold()))

            if filters.near and before is None:
                try:
                    stamp = datetime.strptime(filters.near, '%Y-%m-%d %H:%M:%S').timestamp()
                except (ValueError, OverflowError, OSError):
                    raise ValueError('异常时间不完整，无法定位日志') from None
                # Start just after the event and allow ordinary paging towards earlier records.
                marker = connection.execute('SELECT MAX(id) FROM job_events WHERE job_id = ? AND created < ?',
                                            (job_id, stamp + 31)).fetchone()[0]
                boundary = (marker or 0) + 1
            condition = ''
            if keyword or filters.level or filters.channel is not None:
                connection.create_function('matches_history_event', 2, matches)
                condition = 'AND matches_history_event(stage, message) '
            rows = connection.execute('SELECT id,created,stage,message '
                'FROM job_events WHERE job_id = ? AND id < ? AND message != ? '
                + condition + 'ORDER BY id DESC LIMIT ?', (job_id, boundary, '', EVENTS_PER_PAGE + 1))
            entries = []
            last_id = next_cursor = None
            for identifier, created, stage, message in rows:
                if len(entries) == EVENTS_PER_PAGE:
                    next_cursor = last_id
                    break
                entry = job_event_view(context.identity.project_id, project_name, job_id, created, stage,
                                       message, historical=True)
                if len(message) > MAX_MESSAGE_CHARS:
                    preview = _event_preview(message, keyword)
                    entry = replace(entry, message=job_event_message(job_id, stage, preview))
                entries.append(entry)
                last_id = identifier
    except sqlite3.Error as error:
        if closing_event is not None and closing_event.is_set():
            raise ValueError('已取消任务历史读取') from error
        raise ValueError('项目历史暂时无法读取，请核对数据库后重试') from error
    check_cancelled()
    return HistoryPage(tuple(reversed(entries)), next_cursor)


def channel_event_page(context, job_id, number, before, *, rounds=False, cancelled=lambda: False):
    """Read a bounded page for one job and channel, retaining the original event keys."""
    boundary = _cursor(before)
    database = job_database_path(context)
    if not database.is_file():
        raise ValueError('当前项目没有可读取的开关机批次任务库')
    stages = "stage IN ('history','aging')" if rounds else "stage = 'history'"
    valid_history = """json_type(body, '$.cycle') = 'integer' AND json_type(body, '$.status') = 'text'
                       AND json_type(body, '$.detail') = 'text'"""
    conditions = f"(stage = 'aging' OR ({valid_history}))" if rounds else valid_history
    if cancelled():
        raise InterruptedError('已停止读取通道历史')
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=.25)) as connection:
            connection.set_progress_handler(cancelled, 1000)
            if connection.execute('SELECT 1 FROM jobs WHERE id = ?', (job_id,)).fetchone() is None:
                raise ValueError('此批次不属于当前项目的历史库')
            # Older channel archives can still be paged without a wall-clock timestamp.
            available = {column[1] for column in connection.execute('PRAGMA table_info(job_events)')}
            created = 'created' if 'created' in available else 'NULL AS created'
            rows = connection.execute(f"""
                WITH history AS (
                    SELECT id, {created}, stage, CASE WHEN json_valid(message) THEN message END AS body
                    FROM job_events WHERE job_id = ? AND id < ? AND {stages}
                )
                SELECT id, created, stage, json_extract(body, '$.cycle'), json_extract(body, '$.status'),
                       substr(json_extract(body, '$.detail'), 1, ?), substr(json_extract(body, '$.stage'), 1, 128)
                FROM history WHERE json_type(body, '$.channel') = 'integer'
                    AND json_extract(body, '$.channel') = ? AND {conditions}
                ORDER BY id DESC LIMIT ?
                """, (job_id, boundary, MAX_MESSAGE_CHARS + 1, number, EVENTS_PER_PAGE + 1)).fetchall()
    except sqlite3.Error as error:
        if cancelled():
            raise InterruptedError('已停止读取通道历史') from error
        raise ValueError('通道历史暂时无法读取，请稍后重试') from error
    return rows[:EVENTS_PER_PAGE], rows[EVENTS_PER_PAGE - 1][0] if len(rows) > EVENTS_PER_PAGE else None


def read_channel_history(context, job_id, number, before):
    rows, cursor = channel_event_page(context, job_id, number, before)
    entries = tuple(ChannelHistoryEvent(cycle, status,
        detail[:MAX_MESSAGE_CHARS] + ('…（完整内容见任务日志）' if len(detail) > MAX_MESSAGE_CHARS else ''))
        for _, _, _, cycle, status, detail, _ in reversed(rows))
    return HistoryPage(entries, cursor)
