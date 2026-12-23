"""Read and manage reports through the current project's diagnostic service."""
from src.models.capabilities import fingerprint
from src.models.ai_session_scope import dut_label
from src.models.qt_ai_reports import ReportDetail, ReportReading, ReportRow, ReportView
from src.utils.ai_output import format_diagnostic_evidence


def _summary(text):
    """Only consume an explicit, complete model preamble. Never mine logs for a diagnosis."""
    lines = text.splitlines(keepends=True)
    values = []
    for index, label in enumerate(('诊断结论', '关键依据', '优先检查')):
        if index >= len(lines):
            return (), text
        prefix, _, value = lines[index].partition('：')
        if prefix != label or not value.strip():
            return (), text
        values.append(value.strip())
    return tuple(values), ''.join(lines[3:]).lstrip('\r\n')


def report_reading(payload, incident_text=''):
    """Project the stored envelope without changing the report used for handoff or cases."""
    text = str(payload.get('report', ''))
    status = str(payload.get('status', ''))
    if not payload.get('channel'):
        return None
    title = dut_label(payload['channel']) + ' · 诊断报告'
    body = text
    recovery = payload.get('recovery', '')
    if status == '完成':
        if not text.startswith(title + '\n\n'):
            return None
        body = text[len(title) + 2:]
        content, separator, tail = body.rpartition('\n\n本地恢复状态：')
        if separator and tail and '\n' not in tail and (not recovery or tail == recovery):
            body, recovery = content, tail
    elif status not in ('失败', '已取消'):
        return None

    incident = payload.get('incident') or {}
    note = '模型分析 · 原因假设待核实\n'
    has_note = payload.get('incident_job') and body.startswith(note)
    if has_note:
        body = body[len(note):]
    records = []
    if incident_text:
        records.append(incident_text)
    task = payload.get('diagnostic_task')
    if task:
        # Match the entire program-generated prefix, including its actual samples.
        # A section name inside a command or a log is never a split point.
        from src.services.ai_investigation import facts_text, process_text
        try:
            facts = facts_text(payload.get('check_facts', ()))
            process = process_text(task)
        except (AttributeError, KeyError, TypeError, ValueError, OSError, OverflowError):
            return None
        prefix = '\n\n'.join(filter(None, (facts, process))) + '\n\n'
        if status == '完成':
            prefix += '模型分析与建议\n'
        if body.startswith(prefix):
            body = body[len(prefix):]
            records.extend(filter(None, (process, facts)))
    summary, body = _summary(body) if status == '完成' else ((), body)
    if has_note:
        body = note + body
    return ReportReading(title, summary, body, '\n\n'.join(records), recovery, status,
                         incident.get('confirmed') or '', bool(incident.get('recovered')))


class QtAiReports:
    def __init__(self, diagnostic, titles):
        self.diagnostic = diagnostic
        self.store = diagnostic.store
        self.titles = titles

    def _detail(self, identifier):
        payload = self.store.report(identifier)
        analysis = str(payload.get('report', ''))
        evidence = format_diagnostic_evidence(payload.get('evidence', ''))
        incident_text = ''
        if payload.get('incident'):
            from src.services.diagnostic_incidents import presentation
            data = payload['incident']
            incident_text = presentation(data)
            analysis = incident_text + '\n\n' + analysis
            evidence = self.diagnostic.redactor.dumps({'事件原始观测': data['rows'], '对照': data['normal']}) + '\n' + evidence
        return ReportDetail(identifier, analysis, evidence, fingerprint(payload), bool(payload.get('incident')),
                            report_reading(payload, incident_text))

    def execute(self, operation, args):
        if operation == 'ai_report_select':
            return self._detail(args[0])
        selected = args[0]
        deleted = None
        if operation == 'ai_report_rename':
            self.titles.rename('report', selected, self.diagnostic.redactor.text(args[1]))
        elif operation == 'ai_report_delete':
            deleted = self.diagnostic.delete_reports(args[1])
        busy, stages = self.diagnostic.report_activity()
        version = (self.store.report_revision, frozenset(busy), frozenset(stages.items()))
        if operation == 'ai_report_poll' and args[1] == version:
            return None
        index = self.store.report_index()
        entries = self.titles.report_entries(index)
        rows = []
        for entry, (_, _, payload) in zip(entries, index):
            identifier = entry['id']
            stage = stages.get(identifier, '')
            recovered_only = (not stage and entry['status'] == '已恢复 · 留证完成'
                              and bool(payload['recovered_only']))
            rows.append(ReportRow(identifier, entry['title'], entry['created'], str(entry['channel']),
                                  entry['provider'], entry['model'], entry['status'], identifier in busy,
                                  stage, recovered_only, entry['cycle'] or 0))
        if not any(row.identifier == selected for row in rows):
            selected = next((row.identifier for row in rows if not row.recovered_only), '')
        return ReportView(tuple(rows), self._detail(selected) if selected else None, deleted, version)
