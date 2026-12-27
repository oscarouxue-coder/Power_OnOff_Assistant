"""Immutable display snapshots; no widgets, transport or verdict computation."""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple

from src.models.qt_configuration import PushTrialView, VersionQueryView


def power_cycle_totals(rows, target=None):
    """Return aggregated completed and target rounds for the participating DUTs."""
    if not rows:
        return None
    completed_total = 0
    target_total = 0
    for row in rows:
        completed = row.get('completed')
        per_dut_target = row.get('total')
        if per_dut_target is None:
            per_dut_target = target
        if (type(completed) is not int or completed < 0 or
                type(per_dut_target) is not int or per_dut_target <= 0):
            return None
        completed_total += completed
        target_total += per_dut_target
    return completed_total, target_total


def power_cycle_percentage(rows, target=None):
    """Show an aggregate percentage only when every participating DUT has a receipt."""
    totals = power_cycle_totals(rows, target)
    if totals is None:
        return None
    completed, target_total = totals
    return min(100, completed * 100 // target_total)


@dataclass(frozen=True)
class ChannelView:
    number: int
    state: str = 'disabled'
    cycle: Optional[int] = None
    total: Optional[int] = None
    vlan: str = ''
    port: str = ''
    can_resume: bool = False
    detail: str = ''
    stage: str = ''
    selected: bool = False
    power_output: str = ''


@dataclass(frozen=True)
class SavedChannelBinding:
    number: int
    enabled: bool
    vlan: str
    port: str
    power_output: str


@dataclass(frozen=True)
class InterruptedTaskTarget:
    project_id: str
    job_id: str
    run_id: str
    interrupted_at: float


@dataclass(frozen=True)
class AttentionView:
    label: str
    channel: Optional[int]
    time: str
    event: str
    reason: str
    stage: str = ''
    cycle: Optional[int] = None
    related_events: Tuple[str, ...] = ()
    reason_recorded: bool = True
    review_target: Optional[InterruptedTaskTarget] = None
    receipt_read_error: str = ''


@dataclass(frozen=True)
class ProjectView:
    project_id: str
    name: str
    test_type: str
    dut: str
    state: str
    state_text: str
    elapsed: str
    progress_text: str
    progress: Optional[int]
    channel_text: str
    attention_count: int = 0
    success_count: Optional[int] = None
    failure_count: Optional[int] = None
    run_id: str = ''
    channels: Tuple[ChannelView, ...] = ()
    configuration: Tuple[Tuple[str, Tuple[Tuple[str, str], ...]], ...] = ()
    active_task_count: int = 0
    dirty: bool = False
    can_start: bool = False
    can_stop: bool = False
    task_stage: str = ''
    can_configure: bool = False
    editor_open: bool = False
    editor_kind: str = ''
    channel_snapshot_label: str = ''
    serial_observation: tuple[str, str] = ('', '')
    pipeline_serial_run: str = ''
    pipeline_detail: str = ''
    pretest_run: tuple[str, str, bool, str] = ('', '', False, '')
    version_query: Optional[VersionQueryView] = None
    property_capture: Optional[dict] = None
    push_trial: Optional[PushTrialView] = None
    resume_detail: str = ''
    resume_waiting: tuple[int, ...] = ()
    power_history_job: str = ''
    power_history_events: tuple[tuple[int, int], ...] = ()
    started_text: str = ''
    parallel_power_available: bool = False
    overview_state: str = ''
    unresolved_tasks: bool = False
    saved_revision: str = ''
    count_unit: str = ''
    observed_active_task_count: int = 0
    project_type: str = ''
    test_overview: Optional[dict] = None
    attention_records: Optional[Tuple[AttentionView, ...]] = None
    configuration_identity: Tuple[str, str, str] = ()  # original job, run directory, saved revision
    attention_recovered: bool = False
    reviewed_interruption: Optional[InterruptedTaskTarget] = None
    saved_channel_bindings: Optional[Tuple[SavedChannelBinding, ...]] = ()  # None on read failure
    ai_monitor_enabled: bool = False
    directory: str = ''
    display_name: str = ''
    other_project_busy: bool = False
    history_job: str = ''
    mapped_channels: Optional[Tuple[int, ...]] = None
    finished_text: str = ''
    task_operation: str = ''  # displayed job, independent of the project's configured test type

    line_check_blocker: str = ''
    parallel_line_check_available: bool = False
    ai_monitor_pause_reason: str = ''
    parallel_single_power_available: bool = False

    @property
    def can_use_single_power(self):
        return self.project_type != 'service_aging' and (self.can_start or self.parallel_single_power_available)

    @property
    def can_check_environment(self):
        return not self.line_check_blocker and (self.can_start or self.parallel_line_check_available)

    @property
    def caption(self):
        return self.display_name or self.name

    @property
    def overview_task_count(self):
        # Managed tasks and the runtime job registry can describe the same job.
        return max(self.active_task_count, self.observed_active_task_count)

    @property
    def success_text(self):
        return '—' if self.success_count is None else f'{self.success_count} {self.count_unit}'.rstrip()

    @property
    def failure_text(self):
        return '—' if self.failure_count is None else f'{self.failure_count} {self.count_unit}'.rstrip()

    @property
    def attention_text(self):
        if self.attention_count or self.attention_recovered or self.reviewed_interruption or self.failure_count == 0:
            return str(self.attention_count)
        return '—'


_OVERVIEW_STATES = frozenset(('idle', 'running', 'queued', 'stopping', 'finishing', 'completed', 'unchecked',
                              'failed', 'unknown', 'reviewed_unknown', 'recovery_required', 'stopped', 'skipped', 'pending'))


def matches_project_filter(project, key):
    """Count or filter an opened project without reinterpreting its display text."""
    state = project.overview_state or project.state
    if state not in _OVERVIEW_STATES:
        state = 'unknown'
    if not key:
        return True
    if key == 'active':
        return (project.overview_task_count > 0
                or project.overview_state in ('running', 'queued', 'stopping', 'finishing'))
    if key == 'unknown':
        return project.unresolved_tasks or state in ('unknown', 'recovery_required')
    if key == 'attention':
        return (project.attention_count > 0 or project.unresolved_tasks
                or state in ('failed', 'unchecked', 'unknown', 'recovery_required'))
    return state == key


@dataclass(frozen=True)
class LogView:
    time: str
    level: str
    project_id: str
    project_name: str
    message: str
    run_id: str = ''
    channel: Optional[int] = None
    raw: bool = False
    dut_id: str = ''
    step: str = ''
    job_id: str = ''
    batch_id: str = ''


@dataclass(frozen=True)
class WorkspaceResourceView:
    sampled_at: float
    serial: int
    adapters: int
    other: int
    protection_unavailable: bool


@dataclass(frozen=True)
class WorkspaceHealthView:
    worker_tick: Optional[float]
    commands_pending: int
    command_limit: int
    logs_omitted: int
    log_write_failures: int
    log_write: Optional[Tuple[datetime, bool]]
    task_log_at: Optional[datetime]
    inventory_check: Optional[Tuple[datetime, bool]]
    resources: Optional[WorkspaceResourceView]
    pending_log_writes: int = 0
    log_write_age: float = 0.
