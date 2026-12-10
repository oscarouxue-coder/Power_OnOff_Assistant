"""Local operator acknowledgements stored separately from original job receipts."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import sqlite3

from src.services.power_worker_lifetime import POWER_JOB_IDS, guard_power_worker_review
from src.services.project_store import atomic_json


def _review_path(context, job, updated):
    key = hashlib.sha256(json.dumps([job, float(updated)]).encode('utf-8')).hexdigest()
    path = context.history / 'attention_reviews' / (key + '.json')
    if path.resolve() != path:
        raise ValueError('核对记录目录已被重定向')
    return path


def read_task_review(context, job, updated, *, run_id=None):
    path = _review_path(context, job, updated)
    try:
        row = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return ''
    if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ('reviewed_at', 'note', 'run_id')):
        raise ValueError('任务核对记录无法读取')
    if (row.get('project_id'), row.get('job_id'), row.get('interrupted_at')) != (
            context.identity.project_id, job, updated):
        return ''
    if run_id is not None and row['run_id'] != run_id:
        return ''
    return ' · '.join(filter(None, ('现场已核对', row['reviewed_at'], row['note'])))


def save_task_review(context, record, target, note):
    """Run on the workspace writer after validating the displayed run."""
    from src.services.qt_log_history import job_database_path

    identity = (record.get('project_id'), record.get('owner'), record.get('run_id'))
    if (identity != (target.project_id, target.job_id, target.run_id)
            or context.identity.project_id != target.project_id or record.get('state') != 'unknown'):
        raise ValueError('原任务已变化，请重新打开当前异常详情')
    if not isinstance(note, str) or len(note) > 500:
        raise ValueError('核对备注最多 500 字')
    if record.get('operation') in POWER_JOB_IDS:
        guard_power_worker_review(context)
    database = job_database_path(context)
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=.25)) as db:
            db.execute('BEGIN')
            job = db.execute('SELECT state,stage,updated FROM jobs WHERE id=? AND capability=?',
                             (target.job_id, record['operation'])).fetchone()
            if job != ('unknown', 'process_interrupted', target.interrupted_at):
                raise ValueError('原任务回执已变化，请重新查看当前异常')
            if read_task_review(context, target.job_id, target.interrupted_at, run_id=target.run_id):
                return False
            atomic_json(_review_path(context, target.job_id, target.interrupted_at), dict(
                project_id=target.project_id, job_id=target.job_id, run_id=target.run_id,
                interrupted_at=target.interrupted_at, reviewed_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                note=note.strip()))
    except (OSError, sqlite3.Error) as exc:
        raise ValueError('无法读取回执或保存核对记录，请检查项目目录后重试') from exc
    return True
