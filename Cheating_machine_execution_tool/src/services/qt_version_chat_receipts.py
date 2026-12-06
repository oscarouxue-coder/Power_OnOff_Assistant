"""Operator-facing replies for Qt version queries and their retained job history."""
from contextlib import closing
import json
import re
import sqlite3

from src.models.ai_session_scope import dut_label, dut_labels
from src.services.capability_jobs import TERMINAL


def version_submission(receipt, channels):
    targets = dut_labels(channels) or '所选样机'
    if not receipt.get('job_id'):
        reason = receipt.get('error') or receipt.get('notice')
        if receipt.get('status') == 'rejected_or_cancelled':
            reason = '操作已被拒绝或取消。'
        return f'{targets} 的软件版本查询未能提交。' + (reason or '请查看执行日志。')
    state = receipt.get('state')
    if state == 'queued':
        if receipt.get('reused'):
            return f'{targets} 的软件版本查询仍在排队，沿用上一次查询。'
        return f'已提交 {targets} 的软件版本查询，正在排队。'
    if state == 'running':
        if receipt.get('reused'):
            return f'还在查 {targets} 的软件版本，用的是刚才那次查询。结果会显示在这里。'
        return f'正在查询 {targets} 的软件版本，结果会显示在这里。'
    if state == 'stop_requested':
        return f'{targets} 的软件版本查询正在停止。'
    if state in TERMINAL:
        return f'{targets} 的这次查询已经结束，具体结果见本次查询的回复。'
    return f'已收到 {targets} 的软件版本查询，请查看后续进度。'


def _failure_reason(item):
    error = item.get('error') or '任务没有记录具体原因。'
    if 'Telnet 连接失败' in error:
        missing = [label for key, label in (('device_host', '样机管理 IP'), ('bind_ip', '电脑网卡 IP'))
                   if key in item and not (item[key] or '').strip()]
        if missing:
            what = ' 和'.join(missing) + (' 都没填' if len(missing) > 1 else ' 没填')
            return '这个通道的' + what + '，请补齐后再查。'
        if item.get('bind_ip') and item['bind_ip'] == item.get('device_host'):
            return '电脑网卡 IP 和样机管理 IP 填成了同一个地址，请核对后再查。'
        if '10061' in error or '拒绝' in error:
            return 'Telnet 连接被拒绝，请检查样机的 Telnet 服务和端口。'
    return error


def version_result(row):
    result = row.get('result') or {}
    lines = []
    for item in result.get('items', ()):
        target = dut_label(item['channel'])
        status = item.get('status')
        if status == 'succeeded' or (status is None and item.get('software_version') and not item.get('error')):
            value = item.get('software_version')
            line = f'{target} 的软件版本是 {value}。' if value else f'{target} 没有返回软件版本。'
            details = [label + ' ' + item[key] for label, key in
                       (('内部软件版本', 'internal_software_version'), ('编译时间', 'onu_compile_time')) if item.get(key)]
            if details:
                line += '\n' + '，'.join(details) + '。'
        elif status == 'failed':
            line = f'没查到 {target} 的软件版本。' + _failure_reason(item)
        else:
            outcome = '未执行' if status == 'not_executed' else '结果待核实'
            line = f'{target} 的软件版本查询{outcome}。' + (item.get('error') or '')
        lines.append(line)
    if not lines or row['state'] in ('unknown', 'stopped', 'skipped'):
        targets = dut_labels(row['request']['arguments'].get('channel_ids', ())) or '所选样机'
        summary = {'unknown': '结果待核实', 'stopped': '已停止', 'skipped': '已跳过',
                   'failed': '失败'}.get(row['state'], '没有返回版本数据')
        lines.append(f'{targets} 的软件版本查询{summary}。' + (result.get('error') or ''))
    return '\n'.join(lines)


def _legacy_receipt(message):
    if message.get('role') != 'assistant':
        return None
    kind, text = message.get('kind', ''), message['text']
    if kind in ('business_feedback', 'operator_receipt') and text.startswith('{'):
        try:
            receipt = json.loads(text)
        except ValueError:
            return None
        if (isinstance(receipt, dict) and type(receipt.get('reused')) is bool
                and isinstance(receipt.get('state'), str) and isinstance(receipt.get('job_id'), str)):
            return receipt['job_id'], receipt
    if kind.startswith(('operator_job:', 'native_job:')):
        job_id = kind.partition(':')[2]
        if any(line.startswith('原任务 ' + job_id + ' · ') for line in text.split('\n', 2)[:2]):
            return job_id, None
    return None


def present_version_history(ai_directory, messages, redactor):
    """Format decoded display copies using only version jobs owned by the message's session."""
    candidates = {}
    for session, message in messages:
        legacy = _legacy_receipt(message)
        if legacy and re.fullmatch('[0-9a-f]{32}', legacy[0]):
            candidates.setdefault((session, legacy[0]), []).append((message, legacy[1]))
    if not candidates:
        return
    identifiers = tuple({job for _, job in candidates})
    placeholders = ','.join('?' for _ in identifiers)
    try:
        database = ai_directory / 'business' / 'capability_jobs.sqlite3'
        if database.resolve() != database or not database.is_file():
            return
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
            rows = db.execute(f"SELECT session_id,id,state,payload,result FROM jobs WHERE capability='device.version' "
                              f"AND id IN ({placeholders})", identifiers)
            for session, job, state, request, result in rows:
                matched = candidates.get((session, job))
                if not matched:
                    continue
                request = json.loads(request)
                for message, submission in matched:
                    if submission is not None:
                        text = version_submission(submission, request['arguments']['channel_ids'])
                    elif state in TERMINAL:
                        text = version_result(dict(state=state, request=request, result=json.loads(result)))
                    else:
                        continue
                    message['text'] = redactor.text(text)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        # An unavailable original job must not prevent reading the saved transcript.
        return
