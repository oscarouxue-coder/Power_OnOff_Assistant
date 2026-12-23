"""Report projections for the project-bound Qt viewer."""
from dataclasses import dataclass
from typing import Optional, Tuple


REPORT_OPERATIONS = frozenset(('ai_report_open', 'ai_report_select', 'ai_report_rename', 'ai_report_delete', 'ai_report_poll'))
REPORT_HANDOFF_OPERATIONS = frozenset(('ai_report_handoff', 'ai_report_handoff_finish'))


@dataclass(frozen=True)
class ReportRow:
    identifier: str
    title: str
    created: str
    channel: str
    provider: str
    model: str
    status: str
    busy: bool  # Deletion protection, not an indication of a running job.
    stage: str = ''
    recovered_only: bool = False
    cycle: int = 0

    @property
    def display_status(self):
        return {'queued': '排队中', 'running': '诊断中', 'cleaning': '收尾中'}.get(self.stage, self.status)


@dataclass(frozen=True)
class ReportReading:
    title: str
    summary: Tuple[str, ...]
    body: str
    records: str
    recovery: str
    status: str
    confirmed: str = ''
    recovered: bool = False


@dataclass(frozen=True)
class ReportDetail:
    identifier: str
    analysis: str
    evidence: str
    revision: str
    incident: bool = False
    reading: Optional[ReportReading] = None


@dataclass(frozen=True)
class ReportView:
    rows: Tuple[ReportRow, ...]
    detail: Optional[ReportDetail]
    deleted: Optional[int] = None
    version: tuple = ()


@dataclass(frozen=True)
class ReportHandoffPreview:
    token: str
    report_id: str
    channel: int
    target: str
