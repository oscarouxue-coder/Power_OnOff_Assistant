"""Serialize project commands and controlled execution off the GUI thread.

This adapter supplies data and file-management commands, not a replacement
project database, scheduler, capability authority or device execution engine.
"""
from collections import deque
from configparser import Error as IniError
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
import json
import math
import os
import queue
import re
import sqlite3
import threading
import time
from typing import Optional

from src.core.host_resource_lock import HostResourceBusy, HostResourceLock
from src.models.ai_session_scope import dut_label
from src.models.workbench_presentation import (ChannelView, LogView, ProjectView, SavedChannelBinding,
    WorkspaceHealthView, WorkspaceResourceView, power_cycle_percentage, power_cycle_totals)
from src.models.qt_ai_chat import CHAT_OPERATIONS
from src.models.qt_ai_cases import CASE_OPERATIONS
from src.models.qt_ai_reports import REPORT_HANDOFF_OPERATIONS, REPORT_OPERATIONS
from src.models.qt_device_inventory import DeviceInventoryView, DeviceLeaseView
from src.models.project_review import InputRequired, ReviewRequired, ReviewTarget
from src.services.capability_jobs import TERMINAL
from src.services.qt_host_inventory import read_host_inventory
from src.services.qt_controlled_extensions import EXTENSION_OPERATIONS, QtControlledExtensions
from src.services.qt_project_wizard_service import QtProjectWizardService, WIZARD_COMMANDS, WIZARD_CREATION_COMMANDS
from src.services.project_store import WizardCreateError
from src.services.project_recycle import ProjectRecycle, move_to_recycle_bin, remove_recycled_project_references
from src.services.qt_power_setup import OPERATIONS as POWER_SETUP_OPERATIONS
from src.services.qt_workspace_chat import WORKSPACE_CHAT_OPERATIONS
from src.services.qt_version_tasks import advance as advance_version_tasks
from src.services.qt_window_state import (MODULE_WINDOW_NAMES, read_dut_window_state, read_module_window_sizes,
    read_window_placement, save_window_placement)


RECENT_CHANGES = WIZARD_CREATION_COMMANDS | frozenset(('create', 'open', 'import_legacy', 'save', 'rename', 'duplicate', 'forget_recent'))
ARCHIVE_READS = frozenset(('archive_workspace_log', 'archive_workspace_events', 'archive_serial_files', 'archive_serial_log',
                           'archive_project_files', 'archive_project_log', 'history_result_files',
                           'channel_history', 'history_legacy_runs'))
AGING_HISTORY = frozenset(('aging_history_runs', 'aging_history_page', 'aging_history_export'))
FEISHU_REPAIR_OPERATIONS = frozenset(('feishu_repair_start', 'feishu_repair_release'))
PLATFORM_CONFIG_OPERATIONS = {
    'platform_configuration_open': 'open',
    'platform_close_state': 'close_state',
    'platform_peer_edit': 'peer_edit',
    'platform_peer_save': 'peer_save',
    'platform_peer_check': 'peer_check',
    'platform_configuration_save': 'save',
    'platform_binding_start': 'start_binding',
    'platform_binding_state': 'binding_state',
    'platform_binding_confirm': 'confirm_binding',
    'platform_binding_cancel': 'cancel_binding',
    'platform_trial_start': 'start_trial',
    'platform_notifications_set': 'set_notifications',
    'platform_notification_network_open': 'network_open',
    'platform_notification_network_save': 'network_save',
    'platform_direct_set': 'set_direct',
    'platform_trial_state': 'trial_state',
}
MODEL_PROBES = frozenset(('ai_model_refresh', 'ai_model_test', 'ai_model_zcode_test'))
MODEL_OPERATIONS = MODEL_PROBES | {'ai_model_open', 'ai_model_save', 'ai_model_browse', 'ai_model_select', 'ai_model_provider',
    'ai_model_delete', 'ai_model_sources', 'ai_model_source_check', 'ai_model_zcode_path'}
AI_WORKSPACE_OPERATIONS = CHAT_OPERATIONS | CASE_OPERATIONS | REPORT_OPERATIONS | REPORT_HANDOFF_OPERATIONS


def _started_text(record, *, finished=False):
    value = record.get('finished_at' if finished else 'started_at')
    if finished and value is None:
        return ''
    prefix = '结束' if finished else '开始'
    if value is None:
        return '尚无开始时间'
    if type(value) not in (int, float):
        return prefix + '时间待核实'
    try:
        return datetime.fromtimestamp(value).strftime(prefix + '于 %Y-%m-%d %H:%M:%S')
    except (ValueError, OverflowError, OSError):
        return prefix + '时间待核实'


def _task_order(record):
    # Reviewing an older unknown job updates its timestamp but does not make
    # it the most recently admitted task. Early ledgers only have updated_at.
    created = record.get('created_at')
    updated = record.get('updated_at', 0)
    return (created if type(created) in (int, float) and math.isfinite(created) else updated, updated)


def _run_config_directory(context, record):
    run_id = record.get('run_id')
    if (record.get('project_id') != context.identity.project_id or not record.get('owner')
            or not isinstance(run_id, str) or not re.fullmatch('[0-9a-f]{32}', run_id)):
        return None
    run = context.runs / run_id
    manifest = run / 'run.json'
    directory = run / 'Auto_power_on_off_tool/config'
    if (record.get('_path') == manifest and manifest.resolve() == manifest and manifest.is_file()
            and directory.resolve() == directory and directory.is_dir()):
        return directory
    return None


def _saved_channel_bindings(context):
    from line_check_assistant.config_store import ChannelConfigStore
    source = context.saved_root / 'Auto_power_on_off_tool/config/network_card_ip.ini'
    try:
        channels, power = ChannelConfigStore(source).load_channels_with_power_bindings(required=True)
        outputs = {b.project_channel: f'{b.port} / CH{b.physical_channel}' for b in power}
        rows = []
        for channel in channels:
            number = int(channel.section.rsplit('_', 1)[1])
            if not 1 <= number <= 16:
                raise ValueError('项目通道编号超出范围')
            if channel.enabled or channel.vlan_name or channel.serial_port:
                rows.append(SavedChannelBinding(number, channel.enabled, channel.vlan_name,
                                                channel.serial_port, outputs.get(number, '')))
        return tuple(rows), tuple(c for c in channels if c.enabled)
    except (OSError, ValueError, IniError):
        return None, ()


def _monitor_config_summary(store, selected, frozen_dir, revision, history_count):
    from line_check_assistant.config_store import ChannelConfigStore
    version = ('项目版本', (('配置版本', revision[:12] or '未记录'), ('历史任务', str(history_count))))
    try:
        if frozen_dir is not None:
            original = frozen_dir / 'network_card_ip.ini'
            if original.resolve() != original or not original.is_file():
                raise ValueError('原批次通道配置缺失')
            if store.config_path != original:
                store = ChannelConfigStore(original)
                selected = [c for c in store.load() if c.enabled]
        if store.has_independent_power_mapping():
            bindings = store.load_power_bindings()
            outputs = {b.project_channel: f'{b.port}/CH{b.physical_channel}' for b in bindings}
            ports = '、'.join(sorted({b.port for b in bindings}))
        else:
            outputs = {}
            ports = store.load_power_serial_port()
        summary = (version,
                   ('基础参数', (('程控电源串口', ports or '未配置'),
                                ('样机管理IP', next((c.device_manage_ip for c in selected if c.device_manage_ip), '未配置')),
                                ('已选通道', str(len(selected))))),
                   ('VLAN / COM', tuple((dut_label(c.section), (c.vlan_name or '未配置') + ' / ' + (c.serial_port or '未配置'))
                                        for c in selected)))
        if outputs:
            summary += (('程控电源物理输出', tuple((f'DUT{n:02d}', out) for n, out in outputs.items())),)
        return summary, outputs
    except (OSError, ValueError, IniError):
        if frozen_dir is None:
            return (version, ('项目通道配置', (('读取状态', '程控电源配置待核对'),))), {}
        return (version, ('批次通道配置', (('读取状态', '无法读取原批次通道配置'),))), {}


@dataclass(frozen=True)
class ProjectCommandResult:
    identifier: int
    operation: str
    project_id: str = ''
    error: str = ''
    payload: object = None
    review: Optional[ReviewTarget] = None
    input_required: bool = False
    error_title: str = ''
    project_occupied: bool = False


def _open_project_error(error):
    if isinstance(error, HostResourceBusy):
        if error.external_key.startswith('project:'):
            return '项目已被占用', '该项目正在其他 DUTPilot 实例中打开。\n\n请先在其他实例中关闭该项目，然后重试。', True
        return '无法打开项目', '当前无法取得项目访问权限，请检查项目是否已被其他实例打开，或检查系统访问权限后重试。', False
    if isinstance(error, FileNotFoundError):
        return '', '找不到项目目录或文件，请检查项目位置后重试。', False
    if isinstance(error, PermissionError):
        return '', '没有权限访问项目文件，请检查目录和文件的访问权限后重试。', False
    if isinstance(error, (json.JSONDecodeError, UnicodeError, IniError)):
        return '', '项目文件或配置格式有误，请检查项目文件是否完整。', False
    from src.models.dependency_repair import MissingFeishuSdkError
    if isinstance(error, (ValueError, MissingFeishuSdkError)):
        return '', str(error), False
    return '', '无法打开项目，请检查项目目录和配置文件。', False


class QtWorkspaceAdapter:
    MAX_PENDING = 32
    SERIAL_INPUT = ('serial_preview_send', 'serial_send', 'serial_cancel')

    def __init__(self, source_root, *, directory=None, service_factory=None, display_log=None, start_remote_access=False):
        self.source_root = Path(source_root).resolve()
        self._start_remote_access = start_remote_access
        self.directory = Path(directory) if directory is not None else None
        self.service_factory = service_factory
        self._display_log = display_log
        self.commands = queue.Queue(maxsize=self.MAX_PENDING)
        self.results = queue.Queue(maxsize=self.MAX_PENDING + 2)
        self.capacity = threading.BoundedSemaphore(self.MAX_PENDING)
        self._serial_input_receipts = {}
        self.lock = threading.RLock()
        self._next_id = 0
        self._accepting = True
        self._snapshot = ()
        self._logs = deque(maxlen=500)
        self._log_chars = 0
        self._logs_omitted = 0
        self._log_write_failures = 0
        self._last_log_write = None
        self._last_task_log = None
        self._last_inventory_check = None
        self._last_worker_tick = None
        self._resource_sample = None
        self._device_inventory = DeviceInventoryView()
        self._device_leases = DeviceLeaseView()
        self._refresh_pending = False
        self._inventory_replies = None
        self._inventory_requests = []
        self._inventory_ports = ()
        self._inventory_adapters = ()
        self._archive_read = None
        self._remote_scope = None
        self._feishu_repair = None
        self._feishu_repair_status = ('', None)
        self._platform_configuration = None
        self._direct_platforms = None
        self._feishu_auto_blocked = False
        self._extensions = QtControlledExtensions()
        self._service_close_started = False
        # Admission is bounded by the same workspace command tickets as foreground operations.
        self._history_reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix='qt-job-history')
        self._history_reads = {}
        self._material_report_cache = {}
        self._model_settings = None
        self._model_test_progress = None
        self._power_setup = None
        self._workspace_chat = None
        self._ai_chats = {}
        self._executions = {}
        self._tools = {}
        self._tool_observations = {}
        self._active_tools = ()
        self._wizard = None
        self._historical_pretests = {}
        self._power_worker_checks = {}
        self._power_overviews = {}
        self._adapter_rename = None
        self._project_closes = {}
        self._recycle_receipts = {}
        self._chat_management = queue.Queue(maxsize=self.MAX_PENDING)
        self._chat_close_sessions = {}
        self._close_receipts = {}
        self._window_placements = {}
        self._module_window_sizes = {}
        from src.services.workspace_event_log import WorkspaceEventWriter, associate_run
        self._log_writer = WorkspaceEventWriter(self._report_log_write,
            associate=lambda entry: associate_run(entry, self._service.status.records))
        self._gui_thread = threading.current_thread()
        self._update_logs_pending = False
        self.watch_update_tasks = False
        self.update_blocker = '正在核对工作区任务'
        self.update_close_requested = False
        self.update_close_complete = False
        self._update_gate_held = False
        self.missing_projects = {}
        self._close_choices = {}
        self._selected_at_exit = ''
        self._session_at_exit = None
        self._closing = threading.Event()
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._worker, name='qt-workspace-files', daemon=False)
        self.thread.start()

    def submit(self, operation, *args, serial_input_receipt=None):
        if serial_input_receipt is not None and operation not in self.SERIAL_INPUT:
            raise ValueError('即时发送回执仅适用于串口输入')
        if operation not in ('create', 'open', 'import_legacy', 'migrate_project_layout', 'save', 'rename', 'duplicate', 'close', 'delete_project', 'refresh', 'refresh_inventory', 'export_logs',
                             'history_jobs', 'history_events', 'history_power_batches', 'open_power_log',
                             'open_history_result', 'open_history_result_directory', 'open_project_directory',
                             'single_power_options', 'tool_read', 'tool_import', 'tool_apply', 'tool_login', 'forget_recent', 'remote_scope_read', 'remote_scope_save',
                             'imported_connection_choices', 'imported_connection_select',
                             *WIZARD_COMMANDS,
                             'service_aging_record', 'channel_evidence', 'history_material_summary', 'history_material_batch_summary',
                             'history_material_report_save', 'history_material_reports',
                             *FEISHU_REPAIR_OPERATIONS,
                             *PLATFORM_CONFIG_OPERATIONS,
                             *EXTENSION_OPERATIONS,
                             'job_stop_active', 'review_interruption',
                             *MODEL_OPERATIONS,
                             *POWER_SETUP_OPERATIONS,
                             *WORKSPACE_CHAT_OPERATIONS,
                             *AI_WORKSPACE_OPERATIONS,
                             *ARCHIVE_READS,
                             *AGING_HISTORY,
                             'prepare_execution', 'confirm_execution', 'cancel_confirmation', 'stop_execution', 'stop_and_close',
                             'pipeline_status',
                             'configuration_open', 'configuration_reload', 'configuration_close', 'configuration_checkpoint', 'configuration_save', 'configuration_defaults',
                             'configuration_check_defaults_load', 'configuration_check_defaults_save',
                             'configuration_property_history', 'configuration_property_export',
                             'configuration_property_capture', 'configuration_property_stop', 'configuration_property_confirm',
                             'configuration_pretest_preview', 'configuration_pretest_execute', 'configuration_pretest_cancel',
                             'configuration_pretest_stop',
                             'configuration_version_preview', 'configuration_version_execute', 'configuration_version_cancel',
                             'configuration_push_preview', 'configuration_push_execute', 'configuration_push_cancel',
                             'configuration_wifi_interfaces', 'channels_editor_open', 'channels_editor_reload', 'channels_editor_close',
                             'channels_editor_resources', 'channels_editor_preview', 'channels_editor_save', 'channels_editor_cancel',
                             'channels_editor_rename_preview', 'channels_editor_rename_confirm', 'channels_editor_rename_cancel',
                             'serial_show', 'serial_poll', 'serial_diagnostics', 'serial_open_all', 'serial_stop_all', 'serial_detach',
                             'serial_close_tab', 'serial_preview_send', 'serial_send', 'serial_cancel', 'serial_directory', 'serial_folder',
                             'dut_show', 'dut_poll', 'dut_preview', 'dut_execute', 'dut_cancel', 'dut_stop', 'dut_detach',
                             'upgrade_show', 'upgrade_poll', 'upgrade_preview', 'upgrade_execute', 'upgrade_cancel',
                             'upgrade_stop', 'upgrade_detach', 'upgrade_save', 'upgrade_logs',
                             'parameter_show', 'parameter_poll', 'parameter_preflight', 'parameter_select_table', 'parameter_preview',
                             'parameter_execute', 'parameter_cancel', 'parameter_save', 'parameter_generate',
                             'parameter_stop', 'parameter_detach', 'parameter_logs',
                             'onu_show', 'onu_poll', 'onu_preview', 'onu_execute', 'onu_cancel',
                             'onu_stop', 'onu_detach', 'onu_save_profile',
                             'onu_save_business', 'onu_prepare_registration', 'onu_register',
                             'onu_prepare_delete', 'onu_delete', 'onu_save_olt', 'onu_prepare_cleanup'):
            raise ValueError('不支持的项目操作')
        command_args = deepcopy(args) if operation in WIZARD_COMMANDS or operation in MODEL_OPERATIONS or operation in PLATFORM_CONFIG_OPERATIONS or operation == 'prepare_execution' or operation.startswith(
            ('tool_', 'configuration_', 'channels_editor_', 'serial_', 'dut_', 'upgrade_', 'parameter_', 'onu_', 'service_aging_')) else args
        with self.lock:
            if not self._accepting:
                raise RuntimeError('工作区正在关闭，不再接受项目操作')
            if operation == 'refresh' and self._refresh_pending:
                return None
            if not self.capacity.acquire(blocking=False):
                raise RuntimeError('项目操作正在处理中，请稍后重试')
            self._next_id += 1
            identifier = self._next_id
            if serial_input_receipt is not None:
                self._serial_input_receipts[identifier] = serial_input_receipt
            self.commands.put_nowait((identifier, operation, command_args))
            if operation == 'refresh':
                self._refresh_pending = True
            return identifier

    def take_updates(self):
        results = []
        while True:
            try:
                result = self.results.get_nowait()
            except queue.Empty:
                break
            results.append(result)
            if result.identifier:
                self.capacity.release()
        # An open/ready receipt must always see at least the snapshot it announced.
        with self.lock:
            projects = self._snapshot
            # Progress shares a request ID with its final receipt, not another command ticket.
            if self._model_test_progress is not None:
                results.insert(0, self._model_test_progress)
                self._model_test_progress = None
            logs = tuple(self._logs)
            self._logs.clear()
            self._log_chars = 0
        return projects, logs, tuple(results)

    def health_snapshot(self):
        """Read this workspace's in-memory observations without touching a device or file."""
        with self.lock:
            return WorkspaceHealthView(self._last_worker_tick, self.commands.qsize(), self.MAX_PENDING,
                self._logs_omitted, self._log_write_failures, self._last_log_write,
                self._last_task_log, self._last_inventory_check, self._resource_sample,
                *self._log_writer.pending_snapshot())

    def active_tool_names(self):
        with self.lock:
            return self._active_tools

    def tool_observations(self):
        with self.lock:
            return self._tool_observations.copy()

    def device_inventory_snapshot(self):
        with self.lock:
            return self._device_inventory, self._device_leases

    def feishu_repair_status(self):
        with self.lock:
            return self._feishu_repair_status

    def _direct_access(self):
        if self._direct_platforms is None:
            from src.services.qt_direct_platforms import QtDirectPlatforms
            self._direct_platforms = QtDirectPlatforms(self._service, self._project_chat,
                lambda key: self._closing.is_set() or key in self._project_closes)
        return self._direct_platforms

    def _change_direct_platform_access(self, context, kind, channel, enabled):
        self._direct_access().change(context, kind, channel, enabled)

    def _set_feishu_notifications_blocked(self, blocked):
        self._feishu_auto_blocked = blocked
        for execution in self._executions.values():
            execution.feishu_notifications.set_auto_blocked(blocked)

    def _update_busy_reason(self):
        for key, execution in self._executions.items():
            if not execution.ready_to_close or execution.pending or (execution.terminal and execution.terminal.tabs):
                context = self._service.projects.opened.get(key)
                return (context.identity.name if context else key) + ' 有设备任务、待确认操作或串口会话'
        if (self._service.maintenance.active and not self._update_gate_held) or self._service.maintenance.operations:
            return '其他维护或业务操作正在进行'
        if (self._project_closes or self._inventory_requests or self._archive_read or self._history_reads
                or self._platform_configuration and self._platform_configuration.trials
                or self._model_settings and self._model_settings.probe
                or any(chat.maintenance_busy for chat in self._ai_chats.values())):
            return '项目后台操作正在进行，请等待收尾'
        return ''

    def _exit_snapshot(self):
        session = self._service.session_snapshot(self._selected_at_exit)
        session['projects'].extend(dict(project_id=key, path=path) for key, path in self.missing_projects.items()
                                   if key not in self._service.projects.opened)
        return session

    def _admit_update_close(self):
        reason = self._update_busy_reason()
        if reason:
            raise ValueError(reason)
        self._service.maintenance.begin()
        self._update_gate_held = True
        reason = self._update_busy_reason()
        if reason:
            raise ValueError(reason)
        if set(self._service.projects.opened) != set(self._close_choices):
            raise ValueError('打开的项目已变化，请重新确认更新')
        for identifier, context in self._service.projects.opened.items():
            self._settle_close_draft(context, self._close_choices[identifier])
        # Persist the session before releasing any project or asking a service to close.
        self._session_at_exit = self._exit_snapshot()
        self._service.write_session(self._session_at_exit)
        self._closing.set()

    def _feishu_repair_busy(self):
        return (self._closing.is_set() or self._service.peer_runtime is not None or not self._service.idle
                or self._project_closes or self._inventory_requests
                or (self._platform_configuration is not None and self._platform_configuration.trials)
                or self._archive_read is not None or self._history_reads
                or (self._model_settings is not None and self._model_settings.probe is not None)
                or any(chat.maintenance_busy for chat in self._ai_chats.values())
                or any(not execution.ready_to_close or execution.editor_open or execution.pending
                       or (execution.terminal and execution.terminal.tabs)
                       for execution in self._executions.values()))

    def _change_feishu_repair(self, operation):
        if operation == 'feishu_repair_start':
            from src.services.qt_feishu_repair import QtFeishuRepair
            if self._feishu_repair is None:
                self._feishu_repair = QtFeishuRepair(self.source_root, self._service.maintenance, self._emit)
            self._emit('[飞书依赖] 操作员已确认，开始安装预检')
            try:
                self._feishu_repair.start(self._feishu_repair_busy)
            except (RuntimeError, ValueError, OSError) as error:
                self._emit('[飞书依赖] 未开始安装：' + str(error), 'WARN')
                raise ValueError(str(error)) from None
        elif self._feishu_repair is not None:
            self._feishu_repair.release()
        if self._feishu_repair is not None:
            with self.lock:
                self._feishu_repair_status = self._feishu_repair.status

    def _sample_resources(self, now):
        resources = self._service.resources
        if not resources.lock.acquire(blocking=False):
            return
        try:
            keys = {key for _, held in resources.owners.values() for key in held}
            aliases = {key.removeprefix('adapter:') for key in keys if key.startswith('adapter:')}
            adapters = {resources.aliases.get(alias, alias) for alias in aliases}
            serial = sum(key.startswith('serial:') for key in keys)
            other = sum(not key.startswith(('serial:', 'adapter:')) for key in keys)
            sample = WorkspaceResourceView(now, serial, len(adapters), other, bool(resources.hardware_error))
            try:
                entries = resources.lease_entries()
            except sqlite3.Error:
                # Preserve the last verified details and their actual timestamp.
                with self.lock:
                    self._device_leases = replace(self._device_leases, read_failed=True)
                return
            owners = {}
            for owner, (project_id, held) in resources.owners.items():
                for key in held:
                    if key.startswith(('serial:', 'power:', 'adapter:')):
                        owners.setdefault(key, set()).add(resources.labels.get(owner, project_id))
            from src.core.host_resource_lock import HostResourceLock
            power_ports = {entry.resource_key.split(':')[1] for entry in entries
                           if entry.resource_key.startswith('power-channel:')}
            busy_ports = []
            for port in sorted(power_ports):
                try:
                    with HostResourceLock(['power:' + port], namespace='power-frame-v1', reentrant=False):
                        pass
                except HostResourceBusy:
                    busy_ports.append('serial:' + port)
            leases = DeviceLeaseView(tuple((key, tuple(sorted(names))) for key, names in sorted(owners.items())),
                                     datetime.now(), sample.protection_unavailable, entries,
                                     power_frame_ports=tuple(busy_ports))
        finally:
            resources.lock.release()
        with self.lock:
            self._resource_sample = sample
            self._device_leases = leases

    def begin_close(self, choices=None, *, update_logs_pending=False, selected_project='', for_update=False):
        with self.lock:
            self._accepting = False
            self._update_logs_pending = update_logs_pending
            self._close_choices = dict(choices or {})
            self._selected_at_exit = selected_project
            self.update_close_requested = for_update
            if not for_update:
                self._closing.set()

    def wait_closed(self, timeout=5):
        self.thread.join(timeout)
        return not self.thread.is_alive()

    def finish_log_close(self):
        """The GUI polls after the separate update worker finishes its final cancellation log."""
        finished = self._log_writer.begin_close()
        if finished and self.closed.is_set():
            self._release_closed_callbacks()
        return finished

    def _release_closed_callbacks(self):
        service = getattr(self, '_service', None)
        if service is not None and self._log_writer.release_closed_callbacks():
            service.release_closed_callbacks()

    def _emit(self, message, level='INFO'):
        # Original project management emits names/operations, not credential
        # fields. Do not introduce raw configuration or exception dumps here.
        text = str(message)
        entry = LogView(datetime.now().strftime('%H:%M:%S'), level, '', '项目管理', text)
        self._record(entry)

    def record_update_log(self, message):
        self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', '', '软件更新', message))

    def record_workspace_activation(self, project_requested):
        message = '收到重复启动请求，已唤起现有工作台'
        if project_requested:
            message += '，已提交项目打开请求'
        self._emit('[项目管理] ' + message)

    def record_review(self, identifier, message, level):
        self._record_project_message(identifier, '[前往确认] ' + message, level)

    def record_binding_copy(self, identifier, platform, copied):
        status = '已复制绑定消息' if copied else '复制绑定消息失败'
        self._record_project_message(identifier, f'[{platform}接入] {status}', 'INFO' if copied else 'ERROR')

    def record_platform_close(self, identifier, platform, status, level='INFO'):
        self._record_project_message(identifier, f'[{platform}接入] {status}', level)

    def _record_project_message(self, identifier, message, level):
        with self.lock:
            name = next((project.name for project in self._snapshot if project.project_id == identifier), '')
        self._record(LogView(datetime.now().strftime('%H:%M:%S'), level, identifier, name or '工作区', message))

    def record_serial_window_state(self, project_id, project_name, state):
        self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', project_id, project_name,
                             '[串口日志] ' + state))

    def record_ai_window_state(self, state):
        self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', '', 'AI 助手',
                             '[AI 助手] ' + state))

    def record_ai_receipt_error(self, identifier, operation, error_type):
        message = f'[AI 助手] 回执显示失败 · 请求 #{identifier} · {operation} · {error_type}'
        self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'ERROR', '', 'AI 助手', message))

    def remember_window_placement(self, project_id, window, placement=None, *, status_heights=None):
        with self.lock:
            if self._accepting:
                if window in MODULE_WINDOW_NAMES:
                    sizes = self._module_window_sizes.get(project_id)
                    if sizes is None or placement is None:
                        return
                    sizes[window] = placement
                pending = self._window_placements.setdefault((project_id, window), {})
                if placement is not None:
                    pending['placement'] = placement
                if status_heights is not None:
                    pending.setdefault('status_heights', {}).update(status_heights)

    def module_window_placement(self, project_id, window):
        with self.lock:
            return self._module_window_sizes.get(project_id, {}).get(window)

    def _flush_window_placements(self):
        with self.lock:
            pending, self._window_placements = self._window_placements, {}
        for (identifier, window), preferences in pending.items():
            context = self._service.projects.opened.get(identifier) or self._tools.get(identifier)
            if context is None:
                continue
            module = MODULE_WINDOW_NAMES.get(window, '串口终端' if window == 'serial' else 'DUT 配置')
            try:
                save_window_placement(context, window, **preferences)
            except (OSError, ValueError, TypeError):
                detail, level = '窗口状态保存失败，关闭仍可继续', 'WARN'
            else:
                detail, level = '已保存窗口状态', 'INFO'
            self._record(LogView(datetime.now().strftime('%H:%M:%S'), level,
                identifier, context.identity.name, '[' + module + '] ' + detail))

    def _record(self, entry):
        from src.services.independent_tools import IDS, TOOLS
        if entry.project_id in IDS:
            from dataclasses import replace
            name = TOOLS[IDS[entry.project_id]] + ' · 独立模式'
            entry = replace(entry, project_name=name)
        display = self._display_log(entry) if self._display_log is not None else entry
        if entry.message.startswith('[ZCode 阶段]'):
            display = None
        with self.lock:
            if display is not None:
                self._append_display_log(display)
            if entry.run_id or entry.job_id:
                self._last_task_log = datetime.now()
        # Only the UI and the workspace command thread may consume the reserve.
        # A full queue on another producer must never hold the UI state lock.
        control = threading.current_thread() in (self._gui_thread, self.thread)
        if not self._log_writer.offer(entry, control=control):
            self._report_log_write(entry, '写入队列已满或已关闭', 1, 0)

    def _report_log_write(self, entry, problem, count, dropped):
        with self.lock:
            previous = self._last_log_write
            self._last_log_write = (datetime.now(), not (problem or dropped))
            if problem:
                self._log_write_failures += count
                if previous is None or previous[1]:
                    self._append_display_log(LogView(entry.time, 'ERROR', entry.project_id, entry.project_name,
                        '工作区日志写盘失败：' + problem + '，不能确认本次记录完整落盘'))
            if dropped:
                self._append_display_log(entry)

    def _append_display_log(self, entry):
        # Call with self.lock held. The counters measure only this UI handoff buffer.
        if len(self._logs) == self._logs.maxlen:
            self._log_chars -= len(self._logs.popleft().message)
            self._logs_omitted += 1
        self._logs.append(entry)
        self._log_chars += len(entry.message)
        while self._logs and self._log_chars > 128 * 1024:
            self._log_chars -= len(self._logs.popleft().message)
            self._logs_omitted += 1

    def _remember(self, context):
        self._service.remember(context)
        self._load_project_state(context)
        if self._start_remote_access:
            self._open_peer_project(context)
        return context.identity.project_id

    def _load_project_state(self, context):
        self._service.status.attach(context)
        identifier = context.identity.project_id
        try:
            self._service.resources.recover_stale(identifier)
        except (OSError, sqlite3.Error):
            self._emit('[资源保护] 暂时无法读取或释放旧占用，设备操作时重新检查', 'WARN')
        with self.lock:
            missing_sizes = identifier not in self._module_window_sizes
        if missing_sizes:
            sizes = read_module_window_sizes(context)
            with self.lock:
                self._module_window_sizes[identifier] = sizes

    def _restore_session(self):
        service = self._service
        try:
            entries, selected = service.read_session()
        except (OSError, ValueError, RecursionError):
            self._emit('上次工作区会话无法读取，请从项目菜单打开项目', 'WARN')
            return ''
        rows = []
        if entries:
            self._emit(f'正在恢复上次打开的 {len(entries)} 个项目')
        for entry in entries:
            context = None
            path = entry.get('path') if isinstance(entry, dict) else None
            try:
                if not isinstance(path, str) or not Path(path).is_absolute():
                    raise ValueError('项目目录无效')
                key = entry.get('project_id')
                if not isinstance(key, str) or not key:
                    raise ValueError('缺少项目身份')
                if key in service.projects.opened:
                    raise ValueError('重复项目记录')
                context = service.projects.open(path, expected_project_id=key)
                self._load_project_state(context)
                project, = self._project_rows((context,))
                if self._start_remote_access:
                    self._open_peer_project(context)
                rows.append(project)
            except Exception as error:
                if context is not None:
                    service.projects.close(context)
                if isinstance(error, FileNotFoundError):
                    reason = '项目目录或文件缺失'
                    if isinstance(entry.get('project_id'), str):
                        self.missing_projects[entry['project_id']] = path
                elif isinstance(error, PermissionError):
                    reason = '没有读取权限'
                elif isinstance(error, (ValueError, HostResourceBusy)):
                    reason = str(error)
                else:
                    reason = type(error).__name__
                self._emit(f'跳过工作区项目 {path or "（无目录）"}：{reason}', 'WARN')
        with self.lock:
            self._snapshot = tuple(rows)
        if entries:
            self._emit(f'已恢复 {len(rows)}/{len(entries)} 个项目')
        return selected if isinstance(selected, str) and selected in service.projects.opened else ''

    def _recent_projects(self):
        return tuple((item.get('name') or item['path'], item['path'])
            for item in self._service.recent if isinstance(item['path'], str) and item['path'])

    def _project_chat(self, context):
        key = context.identity.project_id
        if key not in self._ai_chats:
            from src.services.qt_ai_chat import QtAiChat
            def emit(line):
                self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', key, context.identity.name, line))
            execution = self._execution(context)
            chat = QtAiChat(self._models().store(context), self._service, emit, context, execution,
                            model_store=self._models().store(None))
            self._ai_chats[key] = chat
            execution.attach_ai_observer(chat.diagnostic.observe)
        return self._ai_chats[key]

    def _open_peer_project(self, context):
        service = self._service
        if service.peer_runtime is None:
            return
        key = context.identity.project_id
        service.peer_runtime.bridge.open_project_controls(context)
        if key in service.remote_projects:
            try:
                chat = self._project_chat(context)
                chat.enable_project_peer(self._execution(context))
                service.peer_runtime.bridge.attach(chat, context)
                service.controllers[key] = chat
            except Exception as error:
                self._emit('[项目路由] 项目业务尚未就绪 ' + key + ' · ' + type(error).__name__, 'WARN')

    def _context(self, identifier):
        context = self._service.projects.opened.get(identifier)
        if context is None:
            raise ValueError('项目未打开')
        return context

    def _settle_close_draft(self, context, choice):
        if self._service.projects.dirty(context):
            if choice == 'save':
                self._service.projects.save(context)
            elif choice == 'discard':
                self._service.projects.discard(context)
            else:
                raise ValueError('项目草稿未保存，需要本机操作员明确保存或放弃')

    def _prepare_project_recycle(self, context, directory, name, revision):
        service = self._service
        project = context.identity.project_id
        execution = self._executions.get(project)
        chat = self._ai_chats.get(project)
        if self._closing.is_set() or self.update_close_requested or project in self._project_closes:
            raise ValueError('工作区或项目正在关闭，未移入回收站')
        if execution is not None and execution.editor_open:
            raise ValueError('请先关闭本项目配置编辑器，再删除项目')
        status = service.status.snapshot(context)
        if status.active_task_count or (execution is not None and
                (not execution.ready_to_close or execution.pending or execution.resume.pending
                 or (execution.terminal and execution.terminal.tabs))):
            raise ValueError('项目仍有任务、待确认操作或串口会话，请等待结束后再删除')
        if status.unknown_task_count or service.resources.unknown_for(project):
            raise ValueError('项目仍有待核实任务，请先核实原任务')
        from src.services.power_worker_lifetime import guard_power_worker_review
        guard_power_worker_review(context)
        if ((chat is not None and (chat.maintenance_busy or chat.conversation.running or chat.conversation.executors))
                or (self._archive_read is not None and self._archive_read[2] == project)
                or any(owner is not None and owner.project_id == project
                       for _, owner, _, _ in self._history_reads.values())
                or (self._model_settings and self._model_settings.probe and self._model_settings.probe[1] is context)
                or (self._platform_configuration and project in self._platform_configuration.trials)):
            raise ValueError('项目有后台操作正在进行，请等待结束后再删除')
        lease = service.projects.leases.get(project)
        if lease is None or not lease.acquired:
            raise ValueError('无法核实项目独占保护，未移入回收站')
        return ProjectRecycle.prepare(service, context, directory, name, revision)

    def _close_project(self, context, choice, *, recycle=None):
        project_id = context.identity.project_id
        controller = self._service.controllers.get(project_id)
        if controller is not None and controller is not self._ai_chats.get(project_id):
            raise ValueError('项目仍由其他业务控制器管理，不能关闭')
        execution = self._executions.get(context.identity.project_id)
        if execution is not None and execution.editor_open:
            raise ValueError('请先关闭本项目配置编辑器，再关闭项目')
        if execution is not None and not execution.ready_to_close:
            raise ValueError('测试业务仍在安全收尾，项目未关闭')
        if recycle is not None:
            if not self._service.prepare_project_close(context, idle_only=True):
                raise ValueError('项目远程请求仍在收尾，请等待结束后再删除')
            if self._direct_platforms is not None and not self._direct_platforms.prepare_project_recycle(project_id):
                raise ValueError('项目平台消息或审批仍在处理，请等待结束后再删除')
        else:
            self._settle_close_draft(context, choice)
        if execution is not None and execution.feishu_notifications.service is not None:
            if not execution.closing:
                execution.begin_close()
            if execution.feishu_notifications.busy:
                self._project_closes[project_id] = choice
                return
        if recycle is None and (not self._service.prepare_project_close(context) or self._cancel_history(project_id)):
            self._project_closes[project_id] = choice
            return
        self._material_report_cache.pop(project_id, None)
        if self._platform_configuration is not None:
            self._platform_configuration.close_bindings(project_id)
            if not self._platform_configuration.close_trials(project_id):
                self._project_closes[project_id] = choice
                return
        if self._direct_platforms is not None and not self._direct_platforms.close_project(project_id):
            self._project_closes[project_id] = choice
            return
        chat = self._ai_chats.get(project_id)
        if chat is not None:
            if not chat.begin_close():
                self._project_closes[project_id] = choice
                return
            self._ai_chats.pop(project_id)
        self._extensions.discard(project_id)
        self._service.detach_controller(context)
        if execution is not None:
            execution.close()
            self._executions.pop(context.identity.project_id)
        if self._model_settings is not None:
            self._model_settings.close_project(context)
        # Retain an extra reference to the project's OS lock while close releases its own.
        lease = HostResourceLock(['project:' + project_id]) if recycle is not None else nullcontext()
        with lease:
            self._service.projects.close(context)
            self._historical_pretests.pop(project_id, None)
            self._power_overviews.pop(project_id, None)
            with self.lock:
                self._module_window_sizes.pop(project_id, None)
                self._power_worker_checks.pop(project_id, None)
            if recycle is not None:
                return self._recycle_closed_project(recycle)

    def _recycle_closed_project(self, target):
        service = self._service
        key = target.identity.project_id
        try:
            target.verify(service.projects)
            self._emit(f'[删除项目] 请求 Windows 移入回收站：{target.root}')
            move_to_recycle_bin(target.root)
        except (OSError, ValueError) as error:
            reason = str(error) if isinstance(error, ValueError) else '目录无法访问或已变化'
            recovery = ('项目已关闭，可通过「打开项目…」重新打开原目录。' if target.root.is_dir() else
                        '项目已关闭，请在 Windows 中核对原路径和回收站。')
            raise ValueError(f'{reason}。{recovery}') from error
        problems = remove_recycled_project_references(service, target)
        if self.missing_projects.get(key) == str(target.root):
            self.missing_projects.pop(key, None)
        self._emit(f'[删除项目] 已移入回收站：{target.identity.name} · {target.root}')
        warning = '未能保存' + '、'.join(problems) if problems else ''
        if warning:
            self._emit(f'[删除项目] {warning}：{target.root}', 'WARN')
        return self._recent_projects(), warning

    def _refresh_monitor_models(self):
        for chat in self._ai_chats.values():
            chat.diagnostic.monitor.refresh_selection()

    def _models(self):
        if self._model_settings is None:
            from src.services.qt_model_settings import QtModelSettings
            self._model_settings = QtModelSettings(self._service, self._emit, self._publish_model_test_progress)
        return self._model_settings

    def _publish_model_test_progress(self, request, project, rows):
        with self.lock:
            self._model_test_progress = ProjectCommandResult(request, 'ai_model_test_progress', project, payload=rows)

    def _other_active(self, identifier):
        return [item for key, item in tuple(self._executions.items()) if key != identifier and not item.idle]

    def _unverified_device_peer(self, others):
        # Compare live jobs with their own published reservations. A waiting
        # continuation will acquire its resources when it actually starts.
        resources = self._service.resources
        for peer in others:
            reason = f'项目“{peer.context.identity.name}”任务资源待核实'
            if peer.capabilities is None:
                return reason
            jobs = peer.capabilities.jobs
            with jobs.lock:
                live = [jobs._row(key) for key, thread in jobs.threads.items() if thread.is_alive()]
            if not resources.lock.acquire(blocking=False):
                return '正在核对资源占用，请稍候'
            try:
                for job in live:
                    if job['state'] in TERMINAL:
                        continue  # Any resources still held are checked by their leases.
                    expected = set(resources.keys(job['request']['resources']))
                    project, held = resources.owners.get(job['job_id'], (None, ()))
                    missing = expected.difference(held)
                    if expected and (project != peer.context.identity.project_id or missing):
                        return reason + '：' + '、'.join(sorted(missing or expected))
            finally:
                resources.lock.release()
        return ''

    def _execution(self, context):
        from src.services.qt_execution_adapter import QtExecutionAdapter
        from src.services.qt_adapter_rename import QtAdapterRename
        if self._adapter_rename is None:
            self._adapter_rename = QtAdapterRename(self._service, self._guard_adapter_rename, self._publish_adapter_rename)
        identifier = context.identity.project_id
        if identifier not in self._executions:
            self._executions[identifier] = QtExecutionAdapter(self._service, context, self._record,
                other_jobs_active=lambda: bool(self._other_active(identifier)),
                peer_resource_blocker=lambda: self._unverified_device_peer(self._other_active(identifier)),
                workspace_close_requested=self._closing.is_set, adapter_rename=self._adapter_rename)
            self._executions[identifier].feishu_notifications.set_auto_blocked(self._feishu_auto_blocked)
            if identifier not in self._tools:
                self._executions[identifier].chat_workspace_command = partial(self._chat_workspace_command, identifier)
        return self._executions[identifier]

    def _chat_workspace_command(self, project, operation, args, authority):
        binding = self._executions[project]._binding()
        def execute():
            if self._closing.is_set() or project in self._project_closes or project not in self._service.projects.opened:
                raise ValueError('工作区或项目正在关闭。')
            if authority.source != 'local':
                chat = self._ai_chats.get(project)
                source = chat.store.chat(authority.session_id)['source'] if chat else {}
                if not chat or not chat.conversation.project_business_authorized(source):
                    raise ValueError('远程项目授权已失效。')
            if self._executions[project]._binding() != binding:
                raise ValueError('工作区排队期间项目版本已变化，请重新核对。')
            if operation == 'close':
                context = self._context(project)
                execution = self._execution(context)
                if not execution.idle or execution.editor_open:
                    raise ValueError('请等待任务结束并关闭编辑器后再关闭项目。')
                if self._service.projects.dirty(context) and not args[1]:
                    raise ValueError('请明确保存或放弃当前磁盘草稿。')
                self._project_closes[project] = args[1]
                self._chat_close_sessions[project] = authority.session_id
                return dict(状态='已请求关闭，工作区正在收尾', 项目ID=project)
            changed = self._execute(operation, args)
            self._publish()
            return dict(状态='已完成', 项目ID=changed)

        if threading.current_thread() is self.thread:
            return execute()
        future = Future()
        self._chat_management.put_nowait((future, execute))
        try:
            return future.result(timeout=30)
        except FutureTimeout:
            if future.cancel():
                raise ValueError('工作区未受理本次请求。') from None
            return future.result()

    def _poll_chat_management(self):
        try:
            future, execute = self._chat_management.get_nowait()
        except queue.Empty:
            return
        if future.set_running_or_notify_cancel():
            try:
                future.set_result(execute())
            except Exception as error:
                future.set_exception(error)

    def _guard_adapter_rename(self, editor, affected=(), keys=()):
        from src.models.capabilities import CapabilityError
        project = editor.context.identity.project_id
        affected = set(affected) | {project}
        if self._closing.is_set() or affected.intersection(self._project_closes) or self._service.maintenance.active:
            raise CapabilityError('rename_unavailable', '工作区正在退出、关闭项目或维护，未改名')
        for identifier in affected:
            execution = self._executions.get(identifier)
            if identifier != project and execution is not None and execution.editor_open:
                raise CapabilityError('editor_open', f'请先处理项目“{execution.context.identity.name}”的配置窗口')
        if keys:
            from src.services.line_check_resources import check_resource_conflicts
            reason = self._unverified_device_peer(self._other_active(project))
            if reason:
                raise CapabilityError('inventory_pending', reason)
            check_resource_conflicts(editor.context, self._service.resources, keys)

    def _publish_adapter_rename(self, adapters, old, new, guid):
        resources = self._service.resources
        resources.register_adapter(old, guid)
        resources.register_adapter(new, guid)
        self._inventory_adapters = tuple(row.alias for row in adapters)
        with self.lock:
            self._device_inventory = replace(self._device_inventory, adapters=tuple(adapters),
                adapters_at=datetime.now(), adapters_failed=False)

    def _request_inventory(self, identifier, operation, args):
        if self._closing.is_set():
            raise ValueError('工作区正在退出，已取消资源刷新')
        project_id = ''
        if operation == 'channels_editor_resources':
            self._execute(operation, args)  # Validate the existing local editor token.
            project_id = args[0]
        if self._inventory_replies is None:
            resources = self._service.resources
            with resources.lock:
                self._inventory_binding = (dict(resources.aliases), resources.inventory_ready)
            replies = queue.SimpleQueue()
            self._emit('[串口/网卡] 开始只读刷新')
            # The reader owns only its reply mailbox. Discarding that mailbox
            # on exit cannot leave a callback into a closed project or GUI.
            threading.Thread(target=lambda: replies.put(read_host_inventory()),
                name='qt-host-inventory', daemon=True).start()
            self._inventory_replies = replies
        self._inventory_requests.append((identifier, operation, project_id))

    def _complete_inventory(self, reading=None):
        requests, self._inventory_requests = self._inventory_requests, []
        self._inventory_replies = None
        if not requests:
            return
        if reading is None or self._closing.is_set():
            message = '工作区正在退出，已跳过候选更新'
            self._emit('[串口/网卡] ' + message)
            for identifier, operation, project_id in requests:
                if identifier is not None:
                    self.results.put_nowait(ProjectCommandResult(identifier, operation, project_id, error=message))
            return
        errors = []
        if reading.ports is None:
            errors.append('串口枚举失败，保留上次候选')
        else:
            self._inventory_ports = reading.ports
        if reading.adapters is None:
            errors.append('网卡枚举失败，保留上次候选')
        else:
            self._inventory_adapters = tuple(item.alias for item in reading.adapters)
        checked_at = datetime.now()
        with self.lock:
            self._last_inventory_check = (checked_at, not errors)
            previous = self._device_inventory
            self._device_inventory = DeviceInventoryView(
                self._inventory_ports, previous.adapters if reading.adapters is None else reading.adapters,
                previous.ports_at if reading.ports is None else checked_at,
                previous.adapters_at if reading.adapters is None else checked_at,
                reading.ports is None, reading.adapters is None)
        resources = self._service.resources
        resources.recover_released_power_projects()
        idle = all(execution.idle for execution in self._executions.values())
        with resources.lock:
            # Serial-session leases contain no adapter keys; publishing verified
            # NIC identity does not modify their ownership or open/close ports.
            serial_only = all(owner.startswith('serial-session:') and
                              all(key.startswith('serial:') for key in keys)
                              for owner, (_, keys) in resources.owners.items())
            register = (idle and serial_only
                        and (resources.aliases, resources.inventory_ready) == self._inventory_binding)
            if register:
                if reading.adapters is not None:
                    for item in reading.adapters:
                        resources.register_adapter(item.alias, item.interface_guid)
                resources.inventory_ready = reading.adapters is not None
        message = (f'[串口/网卡] 只读刷新完成，串口候选 {len(self._inventory_ports)} 个，'
                   f'网卡候选 {len(self._inventory_adapters)} 个')
        if errors:
            message += '；' + '；'.join(errors)
        if not register:
            message += '；任务占用或准入信息已更新，本次仅刷新候选'
        self._emit(message, level='WARN' if errors else 'INFO')
        for identifier, operation, project_id in requests:
            if identifier is None:
                continue
            payload = dict(adapters=list(self._inventory_adapters), ports=list(self._inventory_ports), errors=list(errors))
            if errors:
                # A retained list may come from a previous scan. Report only freshly read candidates.
                payload['updated'] = tuple(key for key in ('ports', 'adapters') if getattr(reading, key) is not None)
            self.results.put_nowait(ProjectCommandResult(identifier, operation, project_id, payload=payload))

    def _poll_inventory(self):
        if self._inventory_replies is not None:
            try:
                reading = self._inventory_replies.get_nowait()
            except queue.Empty:
                return
            self._complete_inventory(reading)

    def _history_result_record(self, job):
        with self._service.status.lock:
            return dict(self._service.status.records.get(job, {}))

    def _active_history_jobs(self, project_id):
        execution = self._executions.get(project_id)
        jobs = execution.capabilities.jobs if execution and execution.capabilities else None
        if jobs is None:
            return frozenset()
        with jobs.lock:
            return frozenset(jobs.controls)

    def _request_history(self, identifier, operation, args):
        from src.services.qt_log_history import read_log_history, read_power_batches
        project_id, *options = args
        if self._closing.is_set() or project_id in self._project_closes:
            raise ValueError('项目或工作区正在关闭，已取消任务历史读取')
        context = replace(self._context(project_id))
        cancel = threading.Event()
        if operation == 'channel_evidence':
            from src.services.qt_channel_evidence import (read_channel_evidence, read_chat_channel_evidence,
                                                          read_historical_chat_channel_evidence)
            target, cancel, *chat = options
            record = self._history_result_record(target.job_id)
            if len(chat) in (3, 4):
                from src.services.qt_incident_review import read_reference, run_review, start_review
                session, targets, resume, *reference = chat
                owner = self._ai_chats.get(project_id)
                if (not owner or owner.selected != session or not targets or targets[0] != target
                        or owner.conversation.local_mode(owner.store.chat(session)) != 'general'):
                    raise ValueError('仅当前项目的本地普通会话可读取该排查任务')
                query_range = reference.pop() if reference and isinstance(reference[0], dict) else None
                chat = owner.store.chat(session)
                previous = (chat.get('qt_incident_review') or {}).get('range', {}) if resume else {}
                guard = None
                if previous.get('compare') or (query_range or {}).get('compare'):
                    revision = previous.get('permission_revision', '') if resume else owner.access.permission_revision
                    peer_channels = {t.channel for t in targets[1:]}
                    def guard():
                        if ((chat.get('profile') or {}).get('protocol') == 'zcode'
                                or owner.access.permission_revision != revision
                                or (peer_channels and not peer_channels.issubset(owner.incident_peer_channels(chat)))):
                            raise ValueError('对照通道授权已变化，请重新发起掉线排查。')
                    guard()
                    if not resume:
                        query_range['permission_revision'] = revision
                state = start_review(owner.store, session, targets, resume, query_range)
                owner.conversation.notify(session)
                if reference:
                    future = self._history_reader.submit(read_reference, context, record, targets, cancel,
                        state, reference[0], time.time, guard)
                else:
                    future = self._history_reader.submit(run_review, context, record, targets, cancel,
                        owner.store, session, state, time.time, guard)
            else:
                reader = (read_historical_chat_channel_evidence if chat == ['history'] else
                          read_chat_channel_evidence if chat == [True] else read_channel_evidence)
                future = self._history_reader.submit(reader, context, record, target, cancel)
            self._history_reads[identifier] = (operation, context.identity, cancel, future)
            return
        if operation in ('history_material_summary', 'history_material_batch_summary'):
            from src.services.qt_power_logs import summarize_history_materials, summarize_history_materials_batch
            target, cancel = options
            record = self._history_result_record(target.job_id)
            self._material_report_cache[project_id] = (identifier, target, None)
            batch = operation == 'history_material_batch_summary'
            scope = f'{len(target.channels)} 个选定通道' if batch else dut_label(target.channel)
            self._emit(f'[留存资料汇总] 请求 #{identifier} · {context.identity.name} · {scope} · 开始只读核对')
            reader = summarize_history_materials_batch if batch else summarize_history_materials
            future = self._history_reader.submit(reader, context, record, target, cancel)
            self._history_reads[identifier] = (operation, context.identity, cancel, future)
            return
        if operation in ('history_material_report_save', 'history_material_reports'):
            from src.services.qt_power_logs import read_material_reports, save_material_report
            if operation == 'history_material_report_save':
                original, target, cancel = options
                cached = self._material_report_cache.get(project_id)
                if cached is None or cached[:2] != (original, target) or cached[2] is None:
                    raise ValueError('没有匹配的已生成历史报告，未保存')
                snapshot = cached[2]
                future = self._history_reader.submit(save_material_report, context,
                    self._history_result_record(snapshot.job_id), snapshot, cancel)
            else:
                job, cancel = options
                future = self._history_reader.submit(read_material_reports, context,
                    self._history_result_record(job), job, cancel)
            self._emit(f'[留存报告] 请求 #{identifier} · {context.identity.name} · 已受理')
            self._history_reads[identifier] = (operation, context.identity, cancel, future)
            return
        title = '挂测历史' if operation == 'history_power_batches' else '任务历史'
        self._emit(f'[{title}] 开始读取：{context.identity.name}')
        if operation == 'history_power_batches':
            future = self._history_reader.submit(read_power_batches, context, self._service.status, *options,
                active_jobs=self._active_history_jobs(project_id), closing_event=cancel)
        elif operation in AGING_HISTORY:
            from src.services.service_aging import ServiceAging
            service = ServiceAging(context)
            if operation == 'aging_history_runs':
                before, limit = options
                future = self._history_reader.submit(service.list_runs, before_id=before, limit=limit)
            elif operation == 'aging_history_page':
                job, before, kind, limit = options
                future = self._history_reader.submit(service.history_page, job, before_id=before, kind=kind, limit=limit)
            else:
                job, path = options
                future = self._history_reader.submit(service.export_history, job, path)
        else:
            target = options.pop() if operation == 'history_jobs' and len(options) == 2 else None
            lookup = {'target_job': target} if target else {}
            future = self._history_reader.submit(read_log_history, context, *options, closing_event=cancel, **lookup)
        self._history_reads[identifier] = (operation, context.identity, cancel, future)

    def _cancel_history(self, project_id=None):
        pending = False
        for _, project, cancel, future in self._history_reads.values():
            if project_id is None or (project is not None and project_id == project.project_id):
                cancel.set()
                future.cancel()
                pending = True
        return pending

    def _poll_history(self):
        if self._closing.is_set():
            self._cancel_history()
        for identifier, (operation, project, cancel, future) in tuple(self._history_reads.items()):
            if not future.done():
                continue
            del self._history_reads[identifier]
            error = ''
            page = None
            if cancel.is_set() and (operation not in ('aging_history_export', 'history_material_batch_summary',
                                                       'history_material_report_save', 'migrate_project_layout') or future.cancelled()):
                error = ('工作区正在关闭，已取消目录整理' if operation == 'migrate_project_layout' else
                         '项目或工作区正在关闭，已取消任务历史读取')
            else:
                try:
                    page = future.result()
                    if operation == 'history_jobs':
                        active = self._active_history_jobs(project.project_id)
                        page = replace(page, entries=tuple(
                            replace(row, state='unknown') if row.state in ('running', 'queued', 'stop_requested')
                            and row.job_id not in active else row for row in page.entries))
                except InterruptedError:
                    error = '本次本地历史操作已取消'
                except ValueError as problem:
                    error = str(problem)
                except Exception:
                    error = ('目录整理未完成，请核对项目目录后重试' if operation == 'migrate_project_layout' else
                             '保存报告失败，请核对项目存储目录后重试' if operation == 'history_material_report_save' else
                             '项目历史暂时无法读取，请核对数据库后重试')
            if operation in ('channel_evidence', 'platform_peer_check', 'platform_notification_network_open', 'migrate_project_layout'):
                if operation == 'platform_peer_check' and error:
                    self._emit('[项目路由] ' + error, 'WARN')
                if operation == 'migrate_project_layout' and error:
                    self._emit('[项目目录整理] ' + error, 'WARN')
                self.results.put_nowait(ProjectCommandResult(identifier, operation, project.project_id if project else '', error, page))
                continue
            if operation == 'history_material_summary':
                from src.models.qt_log_history import HistoryMaterialSummary
                if not error and not isinstance(page, HistoryMaterialSummary):
                    error = '本地汇总缺少有效结果回执'
                    page = None
                detail = ('已取消' if cancel.is_set() else '未完成' if error else
                          f'已汇总：读取 {page.read_count} 份，缺失 {page.missing_count} 份，无法读取 {page.failed_count} 份')
                self._emit(f'[留存资料汇总] 请求 #{identifier} · {project.name} · {detail}', 'WARN' if error else 'INFO')
                if not error and not cancel.is_set():
                    self._cache_material_report(identifier, project.project_id, page)
                self.results.put_nowait(ProjectCommandResult(identifier, operation, project.project_id, error, page))
                continue
            if operation == 'history_material_batch_summary':
                from src.models.qt_log_history import HistoryMaterialBatchSummary
                if not error and (not isinstance(page, HistoryMaterialBatchSummary) or not page.matches(page.target)):
                    error = '本地多通道汇总缺少有效结果回执'
                    page = None
                detail = ('已取消' if error and cancel.is_set() else '未完成' if error else
                          f'已核对 {page.completed_count} 个，无法核对 {page.failed_count} 个，已取消 {page.cancelled_count} 个')
                self._emit(f'[留存资料汇总] 请求 #{identifier} · {project.name} · {detail}', 'WARN' if error else 'INFO')
                if not error and not cancel.is_set():
                    self._cache_material_report(identifier, project.project_id, page)
                self.results.put_nowait(ProjectCommandResult(identifier, operation, project.project_id, error, page))
                continue
            if operation in ('history_material_report_save', 'history_material_reports'):
                detail = ('未完成：' + error if error else
                          '已保存生成报告' if operation == 'history_material_report_save' else
                          f'已读取 {len(page.reports)} 份已保存报告，{page.invalid_count} 份无法读取')
                self._emit(f'[留存报告] 请求 #{identifier} · {project.name} · {detail}', 'WARN' if error else 'INFO')
                self.results.put_nowait(ProjectCommandResult(identifier, operation, project.project_id, error, page))
                continue
            title = '挂测历史' if operation == 'history_power_batches' else '任务历史'
            if error:
                self._emit(f'[{title}] {project.name}：{error}', 'WARN')
            elif operation in AGING_HISTORY:
                count = page if operation == 'aging_history_export' else len(page['rows'])
                self._emit(f'[业务老化历史] {project.name} · {operation} 完成，共 {count} 条')
            else:
                self._emit(f'[{title}] 已读取 {len(page.entries)} 条：{project.name}')
            self.results.put_nowait(ProjectCommandResult(identifier, operation, project.project_id, error, page))

    def _cache_material_report(self, identifier, project_id, summary):
        from src.services.qt_power_logs import material_report_snapshot
        cached = self._material_report_cache.get(project_id)
        if cached is None or cached[:2] != (identifier, summary.target):
            return
        try:
            snapshot = material_report_snapshot(self._context(project_id),
                self._history_result_record(summary.target.job_id), summary)
        except (OSError, ValueError, RuntimeError, TypeError):
            return  # original read result remains available
        self._material_report_cache[project_id] = (identifier, summary.target, snapshot)

    def _request_archive(self, identifier, operation, args):
        from src.services.qt_archived_logs import read_serial_log, read_workspace_log, serial_log_files
        if self._closing.is_set():
            raise ValueError('工作区正在退出，已取消归档读取')
        if self._archive_read is not None:
            raise ValueError('已有归档正在读取，请稍后重试')
        project_id, *options = args
        if operation == 'archive_workspace_log':
            read = partial(read_workspace_log, self._service.directory, *options)
        elif operation == 'archive_workspace_events':
            from src.services.workspace_event_log import read_workspace_events
            filters, cursor = options
            if not isinstance(filters, dict) or set(filters) - {'project_id', 'dut_id', 'channel', 'level'}:
                raise ValueError('结构化日志筛选条件无效')
            if project_id:
                self._context(project_id)
            read = partial(read_workspace_events, self._service.directory, before=cursor, limit=101, **filters)
        elif operation in ('archive_project_files', 'archive_project_log'):
            from src.services.qt_archived_logs import project_log_files, read_project_log
            context = replace(self._context(project_id))
            self._emit('[归档日志] 开始读取项目主日志：' + context.identity.name)
            read = partial(project_log_files if operation == 'archive_project_files' else read_project_log, context, *options)
        elif operation == 'history_legacy_runs':
            from src.services.qt_log_history import read_legacy_runs
            context = self._context(project_id)
            self._emit('[运行记录] 开始读取旧工作台运行记录：' + context.identity.name)
            read = partial(read_legacy_runs, self._service.status, project_id, *options)
        elif operation == 'history_result_files':
            from src.services.qt_power_logs import history_result_files
            context = replace(self._context(project_id))
            job, = options
            self._emit(f'[批次结果] 开始核对结果文件：{context.identity.name} · {job}')
            read = partial(history_result_files, context, job, self._history_result_record(job))
        elif operation == 'channel_history':
            from src.services.qt_log_history import read_channel_history
            context = replace(self._context(project_id))
            job, number, before = options
            execution = self._executions.get(project_id)
            if execution is None or project_id in self._project_closes:
                raise ValueError('当前项目没有可读取的开关机批次')
            execution.validate_channel_history(job, number)
            read = partial(read_channel_history, context, job, number, before)
        else:
            context = replace(self._context(project_id))
            read = partial(serial_log_files if operation == 'archive_serial_files' else read_serial_log, context, *options)
        replies = queue.SimpleQueue()

        def fetch():
            try:
                if operation in ('archive_workspace_log', 'archive_workspace_events') and not self._log_writer.flush():
                    raise ValueError('日志仍在后台写入，请稍后重新读取归档')
                replies.put((read(), ''))
            except ValueError as error:
                replies.put((None, str(error)))
            except Exception:
                replies.put((None, '归档无法读取，请核对日志文件或目录后重试'))

        threading.Thread(target=fetch, name='qt-archive-reader', daemon=True).start()
        self._archive_read = (identifier, operation, project_id, replies)

    def _poll_archive(self, *, cancel=False):
        if self._archive_read is None:
            return
        identifier, operation, project_id, replies = self._archive_read
        if cancel:
            payload, error = None, '工作区正在退出，已取消归档读取'
        else:
            try:
                payload, error = replies.get_nowait()
            except queue.Empty:
                return
        self._archive_read = None
        if operation == 'archive_workspace_events':
            if error:
                self._emit('[归档日志] ' + error, 'WARN')
            else:
                self._emit(f'[归档日志] 已查询结构化事件，本页 {min(len(payload), 100)} 条')
        if operation in ('archive_project_files', 'archive_project_log'):
            if error:
                self._emit('[归档日志] ' + error, 'WARN')
            else:
                detail = f'{len(payload)} 个文件' if operation == 'archive_project_files' else f'{len(payload.entries)} 行原文'
                self._emit(f'[归档日志] 项目 {project_id} 已读取 {detail}')
        if operation == 'history_legacy_runs':
            if error:
                self._emit('[运行记录] ' + error, 'WARN')
            else:
                self._emit(f'[运行记录] 已读取 {len(payload.entries)} 条旧工作台记录 · {project_id}')
        if operation == 'history_result_files':
            detail = error or f'已核对 {len(payload)} 份结果文件'
            self._emit('[批次结果] ' + detail, 'WARN' if error else 'INFO')
        self.results.put_nowait(ProjectCommandResult(identifier, operation, project_id, error, payload))

    def _platform_settings(self):
        if self._platform_configuration is None:
            from src.services.qt_platform_configuration import QtPlatformConfiguration
            self._platform_configuration = QtPlatformConfiguration(self._service,
                lambda record: self._project_chat(record).conversation, self._set_feishu_notifications_blocked,
                self._change_direct_platform_access)
        return self._platform_configuration

    def _start_project_peers(self, peer_file):
        if self._service.remote_access_error or os.environ.get('LINECHECK_DISABLE_CAPABILITIES') == '1':
            raise ValueError('启动模式冲突或本机已停用接入')
        from src.services.project_peer_runtime import ProjectPeerRuntime
        self._service.peer_runtime = ProjectPeerRuntime(self._service, peer_file)

    def _tool_command(self, operation, identifier, *args):
        from src.services.independent_tools import IDS, ToolContext, ToolPreferences, import_saved
        if self._closing.is_set() or identifier not in IDS:
            raise ValueError('工具不可用或工作区正在关闭')
        kind = IDS[identifier]
        service = self._service
        current = self._executions.get(identifier)
        if operation == 'tool_login':
            if kind != 'dut' or not current or current.dut.token != args[0]:
                raise ValueError('DUT 窗口已变化，请重新核对')
            current._prepare_guard()
            current.context.save_settings(dict(parameter_initial_username=args[1],
                                               parameter_initial_password=args[2]), args[3])
            return None
        if current and (not current.ready_to_close or current.pending or
                        any(getattr(item, 'pending', None) for item in
                            (current.dut, current.parameter_writer, current.upgrade, current.onu))):
            if operation == 'tool_read' and kind != 'power' and not current.ready_to_close:
                return dict(resume=True)
            raise ValueError('当前工具还有任务或待确认操作，不能更换目标')
        if operation == 'tool_read':
            return ToolPreferences(service.directory, kind).read()
        if operation == 'tool_import':
            path, expected = args
            if not expected:
                expected = next((item.get('project_id') for item in service.recent
                                 if item.get('path') == path), None)
            return import_saved(service.projects, kind, path, expected)
        if operation != 'tool_apply':
            raise ValueError('未知独立工具操作')
        data, persist = args
        if current and current.terminal and current.terminal.tabs:
            raise ValueError('串口仍在使用或收尾，无法更换目标')
        scope = ToolContext(service, kind, data)
        if current:
            current.begin_close()
            current.close()
            self._executions.pop(identifier)
        if persist:
            scope.save_settings({})
        self._tools[identifier] = scope
        self._load_project_state(scope)
        execution = self._execution(scope)
        execution._ensure_runtime()
        execution._log('[独立工具] ' + ('已保存并载入目标' if persist else '本次临时载入目标') + '，未连接设备')
        return None

    def _execute(self, operation, args):
        store = self._service.projects
        if operation.startswith('tool_'):
            return self._tool_command(operation, *args)
        if operation in PLATFORM_CONFIG_OPERATIONS:
            project_id, kind = args[:2]
            if self._closing.is_set() or project_id in self._project_closes:
                raise ValueError('项目正在关闭，请重新打开后再编辑远程配置。')
            workspace_only = operation in ('platform_configuration_open', 'platform_peer_edit', 'platform_peer_check',
                                           'platform_peer_save', 'platform_notification_network_open',
                                           'platform_notification_network_save')
            context = None if not project_id and workspace_only else self._context(project_id)
            execution = self._executions.get(project_id)
            if operation in ('platform_configuration_save', 'platform_binding_start', 'platform_trial_start') and (
                    execution is not None and
                    (not execution.ready_to_close or execution.editor_open)):
                raise ValueError('请等待项目任务或配置窗口收尾后再保存。')
            handler = getattr(self._platform_settings(), PLATFORM_CONFIG_OPERATIONS[operation])
            result = handler(context, kind, *args[2:])
            if operation == 'platform_configuration_save':
                self._publish()
            return result
        if operation in WIZARD_COMMANDS:
            if self._closing.is_set():
                raise ValueError('工作区正在关闭')
            if self._wizard is None:
                self._wizard = QtProjectWizardService(self._service, self._emit)
            if operation == 'create_typed':
                return self._remember(self._wizard.create(*args))
            if operation == 'wizard_create':
                return self._remember(self._wizard.create_in_parent(*args))
            if operation == 'wizard_draft_presets':
                return self._wizard.with_presets({})
            if operation == 'wizard_draft_get':
                return self._wizard.draft()
            if operation == 'wizard_draft_validate':
                return self._wizard.validate_step(*args)
            if operation == 'wizard_draft_save':
                return self._wizard.drafts.write(*args)
            context = self._context(args[0])
            if args[0] in self._project_closes:
                raise ValueError('项目正在关闭')
            if operation == 'wizard_profile_get':
                return self._wizard.profile(context)
            if operation == 'wizard_preset_save':
                return self._wizard.save_preset(context, *args[1:])
            execution = self._executions.get(args[0])
            if operation == 'wizard_profile_save':
                if execution is not None and (not execution.idle or execution.editor_open):
                    raise ValueError('请等待项目任务结束并关闭配置编辑器后再修改档案')
                result = self._wizard.save_profile(context, *args[1:])
                if len(args) > 4 and args[4]:
                    self._remember(context)
                    result['recent_projects'] = self._recent_projects()
                return result
        if operation in ('remote_scope_read', 'remote_scope_save'):
            from src.services.qt_remote_project_scope import QtRemoteProjectScope
            if self._closing.is_set() or operation == 'remote_scope_save' and self._project_closes:
                raise ValueError('工作区或项目正在关闭，请在收尾后重新核对远程项目范围')
            if self._remote_scope is None:
                self._remote_scope = QtRemoteProjectScope(self._service)
            if operation == 'remote_scope_save':
                self._emit('[远程项目范围] 正在复核本机操作员确认的授权变更')
                review = self._remote_scope.save(*args)
                if self._start_remote_access:
                    for project_id, _, allowed in review.rows:
                        if allowed and project_id in store.opened:
                            self._open_peer_project(store.opened[project_id])
                return review
            self._emit('[远程项目范围] 开始读取本机保存的授权范围')
            review = self._remote_scope.read()
            self._emit(f'[远程项目范围] 读取完成，已打开 {len(store.opened)} 个，已授权 {len(self._service.remote_projects)} 个')
            return review
        if operation == 'export_logs':
            from src.services.qt_log_export import export_log_snapshot
            handover = len(args) == 4 and args[-1] == '交接摘要'
            self._emit('[交接] 开始导出摘要' if handover else '[日志] 开始导出当前筛选记录')
            count = export_log_snapshot(*args)
            self._emit('[交接] 已导出交接摘要' if handover else f'[日志] 已导出 {count} 项筛选记录')
            return count
        if operation == 'create':
            path, name = args
            return self._remember(store.create(path, name))
        if operation == 'open':
            already_open = set(store.opened)
            context = store.open(args[0], expected_project_id=args[1]) if len(args) > 1 else store.open(args[0])
            key = context.identity.project_id
            if key in self._project_closes:
                raise ValueError('项目正在关闭，请在关闭完成后重新打开')
            self.missing_projects.pop(key, None)
            if key in already_open:
                self._service.remember(context)
                return key
            return self._remember(context)
        if operation in ('imported_connection_choices', 'imported_connection_select'):
            from src.services.qt_imported_connections import QtImportedConnections
            if self._closing.is_set():
                raise ValueError('工作区正在退出，接入配置未更换')
            connections = QtImportedConnections(self._service)
            return connections.choices() if operation == 'imported_connection_choices' else connections.select(args[0])
        if operation == 'import_legacy':
            from src.services.project_import_service import legacy_root
            source, destination, name = args
            legacy = legacy_root(source).resolve()
            destination = Path(destination).resolve()
            if destination.is_relative_to(legacy) or legacy.is_relative_to(destination):
                raise ValueError('旧程序与新项目目录须独立，不能包含彼此')
            return self._remember(self._service.import_project(source, destination, name))
        if operation == 'refresh':
            return ''
        context = self._tools.get(args[0])
        if context is None:
            context = self._context(args[0])
        elif context.kind == 'power':
            if (operation not in ('single_power_options', 'prepare_execution', 'confirm_execution', 'cancel_confirmation')
                    or operation == 'prepare_execution' and args[1] != 'power.qt_single'):
                raise ValueError('独立电源窗口只允许单次上/下电')
        elif not operation.startswith(context.kind + '_'):
            raise ValueError('独立工具与操作范围不一致')
        if args[0] in self._tools and operation in ('upgrade_save', 'parameter_save', 'onu_save_profile', 'onu_save_business') and len(args) == 3:
            context.remember_on_save = bool(args[2])
        if operation == 'review_interruption':
            from src.services.interrupted_task_review import save_task_review
            _, target, note = args
            if self._closing.is_set() or args[0] in self._project_closes:
                raise ValueError('项目正在关闭，请重新打开后核对')
            current, = self._project_rows((context,))
            if (current.reviewed_interruption != target and
                    not any(row.review_target == target for row in current.attention_records or ())):
                raise ValueError('原任务已变化，请重新打开当前异常详情')
            record = self._history_result_record(target.job_id)
            changed = save_task_review(context, record, target, note)
            message = '现场核对已保存' if changed else '该中断记录已核对'
            self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', args[0], context.identity.name,
                                 f'[当前异常] {message} · 原结果未知', run_id=target.run_id, job_id=target.job_id))
            return args[0]
        if operation == 'service_aging_record':
            if self._closing.is_set() or args[0] in self._project_closes:
                raise ValueError('项目正在关闭')
            self._execution(context).aging_monitor().record(args[1])
            return args[0]
        if operation == 'open_project_directory':
            root = context.root
            if self._closing.is_set() or args[0] in self._project_closes or not root.is_dir() or root.resolve() != root:
                raise ValueError('项目正在关闭或目录已变化，请重新核对项目位置')
            title = '项目目录'
            if len(args) > 1:
                job, run, revision = args[1:]
                record = self._history_result_record(job)
                directory = _run_config_directory(context, record)
                if directory is None or (record['run_id'], record.get('revision')) != (run, revision):
                    raise ValueError('原批次身份或配置目录已变化')
                manifest = json.loads(record['_path'].read_text(encoding='utf-8'))
                if any(manifest.get(key) != record.get(key) for key in ('project_id', 'owner', 'run_id', 'revision')):
                    raise ValueError('原批次身份或配置版本已变化')
                root = directory
                title = '原批次完整配置目录'
            try:
                os.startfile(str(root), 'explore')
            except OSError as error:
                raise ValueError('Windows 无法打开项目目录，请检查目录是否可访问') from error
            message = f'已请求 Windows 打开{title}：{root}'
            self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', args[0], context.identity.name, message))
            return message
        if operation == 'open_power_log':
            return self._execution(context).open_power_log(*args[1:])
        if operation in ('open_history_result', 'open_history_result_directory'):
            from src.services.qt_power_logs import open_history_result_directory, open_history_result_file
            job, *selection = args[1:]
            self._emit(f'[批次结果] 核对所选批次：{context.identity.name} · {job}')
            try:
                if self._closing.is_set() or args[0] in self._project_closes:
                    raise ValueError('项目或工作区正在关闭，未打开批次结果')
                record = self._history_result_record(job)
                channel = None
                if operation == 'open_history_result_directory':
                    path = open_history_result_directory(context, job, record)
                    detail = f'已请求 Windows 打开批次结果目录：{path}'
                else:
                    path, = selection
                    channel = open_history_result_file(context, job, record, path)
                    detail = f'已打开 {dut_label(channel)} 的批次文件'
            except (OSError, ValueError) as error:
                detail = str(error) if isinstance(error, ValueError) else '批次文件无法读取，请核对归档位置'
                self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'WARN', context.identity.project_id,
                                     context.identity.name, '[批次结果] ' + detail, job))
                raise ValueError(detail) from error
            message = detail if channel is None else f'{detail}：{path.name}'
            self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', context.identity.project_id,
                                 context.identity.name, '[批次结果] ' + message, job, channel))
            return detail
        if operation == 'job_stop_active':
            return self._execution(context).job_control.stop_active(args[1])
        if operation == 'forget_recent':
            self._service.forget(context.root)
            return context.identity.project_id
        if operation.startswith('upgrade_'):
            execution = self._execution(context)
            if execution.closing or self._closing.is_set():
                raise ValueError('工作区正在退出，升级操作未执行')
            return execution.upgrade_command(operation[len('upgrade_'):], args[1])
        if operation.startswith('parameter_'):
            return self._execution(context).parameter_command(operation[len('parameter_'):], args[1])
        if operation.startswith('onu_'):
            return self._execution(context).onu_command(operation[len('onu_'):], args[1])
        if operation.startswith('dut_'):
            execution = self._execution(context)
            if execution.closing or self._closing.is_set():
                raise ValueError('工作区正在退出，DUT操作未执行')
            payload = execution.dut_command(operation[len('dut_'):], args[1] if len(args) > 1 else {})
            if operation == 'dut_show':
                payload.update(read_dut_window_state(context))
            return payload
        if operation.startswith('serial_'):
            execution = self._execution(context)
            if execution.closing or self._closing.is_set():
                raise ValueError('工作区正在退出，串口操作未执行')
            payload = execution.serial_command(operation[len('serial_'):], args[1] if len(args) > 1 else {})
            if operation == 'serial_show':
                payload['placement'] = read_window_placement(context, 'serial')
                if args[2:] == ('live_display',):
                    payload['display'] = execution.terminal.attach_display()
            return payload
        if operation.startswith('channels_editor_'):
            execution = self._execution(context)
            if execution.closing:
                raise ValueError('项目正在收尾，通道配置操作未执行')
            return execution.channel_command(operation[len('channels_editor_'):], args[1] if len(args) > 1 else {})
        if operation.startswith('configuration_'):
            execution = self._execution(context)
            if execution.closing:
                raise ValueError('项目正在收尾，配置操作未执行')
            return execution.configuration_command(operation[len('configuration_'):], args[1] if len(args) > 1 else {})
        if operation == 'pipeline_status':
            return self._execution(context).pipeline_status()
        if operation == 'single_power_options':
            return self._execution(context).single_power.selection(self._inventory_ports)
        if operation == 'prepare_execution':
            return self._execution(context).prepare(*args[1:], detected_ports=self._inventory_ports)
        if operation == 'confirm_execution':
            if self._closing.is_set():
                raise ValueError('工作区正在退出，本次测试未启动')
            job_id = self._execution(context).confirm(args[1])
            return context.identity.project_id, job_id
        if operation == 'cancel_confirmation':
            self._execution(context).discard_confirmation(args[1])
            return context.identity.project_id
        if operation == 'stop_execution':
            self._execution(context).stop(args[1])
            return context.identity.project_id
        if operation == 'stop_and_close':
            choice = args[1] if len(args) > 1 else ''
            if store.dirty(context) and choice not in ('save', 'discard'):
                raise ReviewRequired('unsaved_configuration', '关闭前须明确保存或放弃草稿', 'project', 'save')
            execution = self._executions.get(context.identity.project_id)
            if execution is not None:
                execution.begin_close()
            self._project_closes[context.identity.project_id] = choice
            self._cancel_history(context.identity.project_id)
            return context.identity.project_id
        execution = self._executions.get(context.identity.project_id)
        if execution is not None and execution.editor_open and operation in ('save', 'rename', 'duplicate', 'close'):
            raise ReviewRequired('editor_open', '请先保存或关闭本项目配置编辑器', 'editor', 'close')
        if execution is not None and not execution.idle and operation in ('save', 'rename', 'duplicate', 'close'):
            raise ReviewRequired('resource_busy', '项目任务仍在执行或收尾，请先停止并等待；配置和项目保留',
                                 'project', 'task')
        if operation == 'save':
            store.save(context)
            return self._remember(context)
        if operation == 'rename':
            store.rename(context, args[1])
            return self._remember(context)
        if operation == 'duplicate':
            if store.dirty(context):
                if len(args) < 3 or args[2] != 'save':
                    raise ReviewRequired('unsaved_configuration', '复制前请明确保存当前项目', 'project', 'save')
                store.save(context)
            return self._remember(store.duplicate(context, args[1]))
        if operation == 'close':
            self._close_project(context, args[1] if len(args) > 1 else '')
            return context.identity.project_id
        raise ValueError('不支持的项目操作')

    def _pretest_overview(self, project, latest, execution):
        from src.services.qt_log_history import pretest_overview_result, read_pretest_overview
        owner, state = latest['owner'], latest['state']
        job = (execution.jobs.get(owner, {}).get('status') or {}) if execution is not None else {}
        result = job.get('result')
        if job.get('state') == state and job.get('capability_id') == 'pretest.start' and isinstance(result, dict):
            counts = result.get('result')
            counts = counts if isinstance(counts, dict) else {}
            outcome = pretest_overview_result(state, result.get('outcome'), counts.get('unchecked'), counts.get('passed'))
        else:
            cached = self._historical_pretests.get(project.project_id)
            if cached is None or cached[:2] != (owner, state):
                context = self._service.projects.opened[project.project_id]
                cached = (owner, state, read_pretest_overview(context, owner, state))
                self._historical_pretests[project.project_id] = cached
            outcome = cached[2]
        return outcome or ('skipped' if state == 'skipped' else 'unknown')

    def _overview_state(self, project, latest, runtime_jobs, execution):
        """Project-scoped, read-only summary of admitted work and its last result."""
        states = {job['job_id']: job['state'] for job in runtime_jobs}
        if execution is not None:
            for identifier in (execution.latest, execution.resume.recovery_job):
                item = execution.jobs.get(identifier)
                if item:
                    job = item.get('status') or {}
                    states[identifier] = job.get('state', states.get(identifier, 'queued'))
        for active, name in (('stop_requested', 'stopping'), ('stopping', 'stopping'),
                             ('running', 'running'), ('queued', 'queued')):
            if active in states.values():
                return name
        if execution is not None and execution.resume.has_waiting:
            return 'queued'
        state = latest.get('state')
        if execution is not None and not execution.jobs_idle:
            return 'stopping' if state == 'stopped' else 'finishing'
        if project.unresolved_tasks:
            return 'unknown'
        if (project.reviewed_interruption and project.reviewed_interruption.job_id == latest.get('owner')
                and state == 'unknown'):
            return 'reviewed_unknown'
        if state == 'unknown' and latest.get('reconciled') is True:
            return 'reviewed_unknown'
        if state in ('succeeded', 'skipped') and latest.get('operation') == 'pretest.start':
            return self._pretest_overview(project, latest, execution)
        if state in ('prepared', 'queued', 'running', 'stopping'):
            return 'unknown'
        if state == 'succeeded':
            return 'completed'
        return state or project.state

    def _typed_project(self, project, context, records, latest):
        from src.models.project_profile import TEST_TYPES
        from src.services.project_profile_store import active_project_duts, read_project_profile
        directory = context.saved_root / 'Auto_power_on_off_tool/config'
        profile = read_project_profile(directory)
        if profile is not None:
            kind = profile['test_type']
            if kind == 'power_cycle':
                from src.services.power_run_overview import PowerRunOverview
                key = context.identity.project_id
                if key not in self._power_overviews:
                    self._power_overviews[key] = PowerRunOverview()
                overview = self._power_overviews[key]
                candidates = (item for item in records if item.get('operation') in ('aging.start', 'pipeline.start'))
                record = overview.latest_record(context, sorted(candidates, key=_task_order, reverse=True))
                details = overview.snapshot(context, record, profile)
                if (details.get('job_id') and record.get('owner') == latest.get('owner')
                        and record['state'] in ('succeeded', 'failed', 'stopped', 'skipped')
                        and not project.unresolved_tasks and project.elapsed == '—'):
                    rows, target = details['rows'], details['target']
                    totals = power_cycle_totals(rows, target)
                    percentage = power_cycle_percentage(rows, target)
                    text = '本批次轮次回执尚不完整'
                    if totals is not None and percentage is not None:
                        text = f'已完成 {totals[0]} / {totals[1]} 轮'
                    elapsed = project.elapsed
                    start, end = record.get('started_at'), record.get('finished_at')
                    if all(type(t) in (int, float) and 0 <= t < 1e12 for t in (start, end)) and end >= start:
                        minutes, seconds = divmod(int(end - start), 60)
                        hours, minutes = divmod(minutes, 60)
                        elapsed = f'{hours:02d}:{minutes:02d}:{seconds:02d}'
                    project = replace(project, progress=percentage, progress_text=text, elapsed=elapsed,
                                      channel_text=f'{len(rows)} 台 DUT · 本批次运行快照')
            else:
                from src.services.service_aging import ServiceAging
                details = ServiceAging(context).snapshot()
                admitted = next((r for r in records if r.get('project_id') == context.identity.project_id
                                 and r.get('owner') == details.get('job_id') and r.get('run_id')
                                 and r.get('operation') == 'service_aging.start'
                                 and r.get('revision') == details.get('revision')
                                 and project.run_id in (r.get('owner'), r.get('run_id'))), None)
                if admitted:
                    from src.services.qt_channel_evidence import display_channels
                    details['evidence_run_id'] = admitted['run_id']
                    details['evidence_channels'] = display_channels(context, admitted)
                if not latest or latest.get('operation') == 'service_aging.start':
                    abnormal = {row['dut_id'] for row in details.get('rows', ()) if row['state'] == 'abnormal'}
                    abnormal.update(row['dut_id'] for row in details.get('dut_presence', ()) if row['state'] == 'offline')
                    elapsed = details.get('elapsed_seconds')
                    progress = '尚无监测批次' if elapsed is None else f'监测 {int(elapsed) // 3600} 时 {int(elapsed) // 60 % 60} 分'
                    if details.get('state') == 'target_reached':
                        progress += ' · 达到计划时长，待验收'
                    project = replace(project, progress=None, progress_text=progress,
                                      attention_count=max(project.attention_count, len(abnormal)),
                                      channel_text=f"{len(active_project_duts(profile, directory))} 台 DUT · 持续供电监测")
            project = replace(project, project_type=kind, test_type=TEST_TYPES[kind],
                              dut=profile['model'] or '—', test_overview=details,
                              mapped_channels=tuple(d['channel'] for d in profile['duts'] if d.get('channel'))
                              if profile.get('environment_channels') else None)
        return project

    def _publish(self):
        from src.services.independent_tools import TOOLS
        observations, active = {}, []
        for key in self._tools:
            execution = self._executions.get(key)
            if execution is not None and not execution.closed:
                execution.poll()
                if not execution.idle:
                    active.append(TOOLS[execution.context.kind] + ' · 独立模式')
                kind, batch = execution.serial_observation()
                if batch:
                    observations[key] = kind, batch
        rows = self._project_rows(tuple(self._service.projects.opened.values()))
        previous = {row.project_id: row.line_check_blocker for row in self._snapshot}
        for row in rows:
            if row.line_check_blocker and row.line_check_blocker != previous.get(row.project_id):
                self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'WARN', row.project_id, row.name,
                                     '[环境检查] ' + row.line_check_blocker))
        with self.lock:
            self._active_tools = tuple(active)
            self._tool_observations = observations
            self._snapshot = tuple(rows)

    def _project_rows(self, contexts):
        from line_check_assistant.config_store import ChannelConfigStore
        from src.services.workbench_status_service import TASK_NAMES
        rows = []
        for context in contexts:
            self._service.refresh_status(context)
            execution = self._executions.get(context.identity.project_id)
            if execution is not None:
                # The job writes its finish time before publishing its terminal state.
                # Poll once before reading the ledger so a stopped row includes that receipt.
                execution.poll()
            if execution is not None and execution.capabilities is not None:
                self._service.status.set_activity(context.identity.project_id, jobs=execution.capabilities.jobs.runtime_states(),
                    unknown_owners=self._service.resources.unknown_for(context.identity.project_id))
            status = self._service.status.snapshot(context)
            with self._service.status.lock:
                records = [dict(r) for r in self._service.status.records.values() if r['project_id'] == context.identity.project_id]
                runtime_jobs, _ = self._service.status.external.get(context.identity.project_id, ((), ()))
            latest = max(records, key=_task_order, default={})
            # Persisted nonterminal records alone cannot establish a live worker.
            historical_active = any(r['state'] in ('prepared', 'queued', 'running', 'stopping') for r in records)
            attached_jobs = {job['job_id'] for job in runtime_jobs}
            unowned_active = historical_active and any(r['state'] in ('prepared', 'queued', 'running', 'stopping')
                                                       and r['owner'] not in attached_jobs for r in records)
            state = 'unknown' if historical_active else status.state
            state_text = '历史任务结果未知' if unowned_active else status.label
            notice = ''
            if state == 'unknown' and (execution is None or execution.idle):
                from src.services.power_worker_lifetime import POWER_JOB_IDS, power_worker_notice
                identifier = context.identity.project_id
                checked, notice = self._power_worker_checks.get(identifier, (0., ''))
                now = time.monotonic()
                if now - checked >= 3:
                    unresolved = [r for r in records if r['state'] in ('unknown', 'prepared', 'queued', 'running', 'stopping')]
                    power_possible = any(r.get('operation') in POWER_JOB_IDS or r.get('operation') == '_on_start'
                                         for r in unresolved)
                    unknown_owners = self._service.resources.unknown_for(identifier)
                    missing_record = set(unknown_owners).difference(r.get('owner') for r in records)
                    notice = power_worker_notice(context) if power_possible or missing_record else ''
                    self._power_worker_checks[identifier] = (now, notice)
                if notice:
                    state_text = notice
            config_dir = execution.configuration_dir if execution is not None else context.config_dir
            store = ChannelConfigStore(config_dir / 'network_card_ip.ini')
            from line_check_assistant.config_store import ChannelConfig
            from src.services.qt_channel_configuration import channel_slots
            if execution is not None and execution.channel_editor is not None and not execution.latest:
                channels = [ChannelConfig(**c) for c in execution.channel_editor.snapshot()['channels']]
            else:
                channels = channel_slots(store.load())
            selected = [c for c in channels if c.enabled]
            snapshot_sections = {c.section for c in selected}
            configured_sections = snapshot_sections
            if config_dir != context.config_dir and execution.idle and execution.channel_editor is not None:
                # The completed run keeps its bindings and reported results. The next run's
                # selection can already have changed through the channel editor.
                configured_sections = {row['section'] for row in execution.channel_editor.snapshot()['channels']
                                       if row['enabled']}
            run_record = latest
            if execution is not None and execution.latest:
                run_record = next((r for r in records if r.get('owner') == execution.latest), {})
            frozen_dir = _run_config_directory(context, run_record)
            config_identity = ((run_record['owner'], run_record['run_id'], run_record.get('revision', ''))
                               if frozen_dir else ())
            revision = config_identity[2] if config_identity else context.identity.revision
            config, monitor_outputs = _monitor_config_summary(store, selected, frozen_dir, revision, len(records))
            display = tuple(ChannelView(int(c.section.rsplit('_', 1)[1]),
                                        'unknown' if c.section in configured_sections else 'disabled',
                                        vlan=c.vlan_name, port=c.serial_port, selected=c.section in configured_sections,
                                        power_output=(monitor_outputs.get(int(c.section.rsplit('_', 1)[1]), '')
                                                      if not latest or frozen_dir == config_dir else ''))
                            for c in channels)
            chat = self._ai_chats.get(context.identity.project_id)
            monitor_enabled, pause_reason = chat.diagnostic.monitor_indicator if chat is not None else (False, '')
            saved_bindings, saved_channels = _saved_channel_bindings(context)
            project = ProjectView(context.identity.project_id, context.identity.name,
                TASK_NAMES.get(latest.get('operation'), '尚无已知测试类型'), '—', state, state_text,
                '结果未知' if state == 'unknown' else '—', '尚无实时轮次数据', None,
                f'已选 {len(selected)} 通道 · 尚无执行快照', int(status.last_result == 'failed'),
                run_id=latest.get('run_id', ''), channels=display, configuration=config, configuration_identity=config_identity,
                active_task_count=0, dirty=self._service.projects.dirty(context), can_start=not notice and not status.active_task_count and state != 'stopping',
                unresolved_tasks=bool(status.unknown_task_count or unowned_active), saved_revision=context.identity.revision,
                saved_channel_bindings=saved_bindings,
                ai_monitor_enabled=monitor_enabled, ai_monitor_pause_reason=pause_reason,
                directory=str(context.root))
            if execution is not None:
                project = execution.present_polled(project)
                if configured_sections != snapshot_sections:
                    project = replace(project, channel_text=f'已选 {len(configured_sections)} 通道 · 上次任务快照')
                if execution.push_trial is not None:
                    project = replace(project, push_trial=execution.push_trial.snapshot())
            overview_error = False
            try:
                project = self._typed_project(project, context, records, latest)
            except (OSError, ValueError, sqlite3.DatabaseError):
                overview_error = True
                project = replace(project, can_start=False, state='unknown', state_text='项目档案或历史读取失败',
                                  progress_text='请核对本项目的配置版本和历史文件', attention_count=max(1, project.attention_count))
            if project.run_id:
                # The historical view uses a run directory ID. Live jobs (including
                # a post-run resume) use the owner ID from the same project ledger.
                record = (next((row for row in records if row.get('owner') == project.run_id), {})
                          if execution and project.run_id in execution.jobs else latest)
                project = replace(project, started_text=_started_text(record),
                                  task_operation=record.get('operation', '') if project.run_id in
                                  (record.get('owner'), record.get('run_id')) else '',
                                  finished_text=_started_text(record, finished=True),
                                  history_job=record.get('owner', '') if project.run_id in
                                  (record.get('owner'), record.get('run_id')) else '')
                if project.project_type != 'service_aging':
                    from src.services.power_run_overview import PowerRunOverview, project_power_attention, with_round_totals
                    fallback = None
                    power_record = record
                    if record.get('operation') == 'aging.resume' and project.resume_detail:
                        power_record = next((row for row in records if row.get('owner') == project.power_history_job), {})
                    if not project.project_type and power_record.get('operation') in ('aging.start', 'pipeline.start'):
                        # Older projects may have original channel receipts but no typed DUT profile.
                        if project.project_id not in self._power_overviews:
                            self._power_overviews[project.project_id] = PowerRunOverview()
                        overview = self._power_overviews[project.project_id]
                        try:
                            fallback = overview.snapshot(context, power_record, None, attention_only=True)
                        except (OSError, ValueError, sqlite3.DatabaseError):
                            pass  # The task-level detail still reports readable original receipts.
                    project = project_power_attention(with_round_totals(project), context, record, fallback)
                    if project.reviewed_interruption:
                        remaining = self._service.status.snapshot(context, reviewed_owner=record['owner'])
                        pending = bool(remaining.unknown_task_count or unowned_active or notice or overview_error)
                        text = project.state_text
                        if not pending:
                            text = '仍有通道异常' if project.attention_count else '已核对 · 结果未知'
                        project = replace(project, unresolved_tasks=pending, state_text=text)
            active_jobs = sum(job['state'] in ('queued', 'running', 'stop_requested', 'stopping')
                              for job in runtime_jobs)
            project = replace(project, overview_state=self._overview_state(project, latest, runtime_jobs, execution),
                              observed_active_task_count=active_jobs)
            opened = bool(execution and execution.editor_open)
            kind = ('channels' if execution and execution.channel_editor and execution.channel_editor.opened else
                'configuration' if opened else '')
            project = replace(project, can_configure=execution is None or (execution.idle and not execution.closing),
                editor_open=opened, editor_kind=kind, can_start=project.can_start and not opened)
            others = self._other_active(context.identity.project_id)
            if project.can_start and (others or self._device_leases.entries):
                from src.services.line_check_resources import line_check_blocker
                reason = self._unverified_device_peer(others)
                if not reason and (self._device_leases.read_failed or self._device_leases.protection_unavailable):
                    reason = '资源占用信息暂不可用，请等待刷新'
                if not reason and saved_bindings is None:
                    reason = '无法读取已保存的环境配置'
                if not reason:
                    reason = line_check_blocker(context, saved_channels, self._service.resources.aliases,
                                                self._device_leases.entries)
                project = replace(project, line_check_blocker=reason)
            rows.append(project)
        return rows

    def _shutdown(self):
        if self._feishu_repair is not None and self._feishu_repair.service.busy:
            return False
        contexts = tuple(self._service.projects.opened.values())
        if not self._service_close_started:
            if any(controller is not self._ai_chats.get(key) for key, controller in self._service.controllers.items()):
                raise RuntimeError('仍有其他业务控制器在运行，不能释放项目')
            for context in contexts:
                if self._service.projects.dirty(context) and self._close_choices.get(context.identity.project_id) not in ('save', 'discard'):
                    raise ValueError('有未确认的配置草稿，关闭已取消')
        for execution in self._executions.values():
            execution.begin_close()
        if self._platform_configuration is not None and not self._platform_configuration.close_trials():
            return False
        if not self._service_close_started:
            if self._platform_configuration is not None:
                self._platform_configuration.close_bindings()
            self._service.begin_close()
            self._service_close_started = True
        if not self._service.idle or any(not execution.ready_to_close for execution in self._executions.values()):
            self._publish()
            return False
        if self._direct_platforms is not None and not self._direct_platforms.close_project():
            return False
        chats_closed = all([chat.begin_close() for chat in self._ai_chats.values()])
        workspace_chat_closed = self._workspace_chat is None or self._workspace_chat.begin_close()
        models_closed = self._model_settings is None or self._model_settings.begin_close()
        if not chats_closed or not workspace_chat_closed or not models_closed or self._history_reads or self._close_receipts or self._project_closes:
            return False
        if self._session_at_exit is None:
            self._session_at_exit = self._exit_snapshot()
        for context in contexts:
            self._close_project(context, self._close_choices.get(context.identity.project_id, ''))
        for key in self._tools:
            if key in self._executions:
                self._executions[key].close()
        if self._service.projects.opened:
            return False
        self._complete_inventory()
        self._poll_archive(cancel=True)
        if self._power_setup is not None:
            self._power_setup.close()
        if self._model_settings is not None:
            self._model_settings.close_workspace_store()
        self._service.close(defer_callback_release=True)
        try:
            self._service.write_session(self._session_at_exit)
        except OSError as error:
            self._emit('工作区会话保存失败：' + type(error).__name__ + '，下次启动沿用原记录', 'WARN')
        else:
            self._emit(f'已保存工作区会话，共 {len(self._session_at_exit["projects"])} 个打开的项目')
        return True

    def _finish_project_closes(self):
        for identifier, choice in tuple(self._project_closes.items()):
            sid = self._chat_close_sessions.get(identifier)
            if sid:
                chat = self._ai_chats.get(identifier)
                if chat and sid in chat.conversation.running:
                    continue
                self._chat_close_sessions.pop(identifier)
            execution = self._executions.get(identifier)
            if execution is None or execution.ready_to_close:
                self._project_closes.pop(identifier)
                error_text = ''
                recycling = self._recycle_receipts.get(identifier)
                payload = None
                try:
                    context = self._context(identifier)
                    payload = self._close_project(context, choice, recycle=recycling[1] if recycling else None)
                    if identifier in self._project_closes:
                        continue
                    self._publish()
                except Exception as error:
                    if recycling:
                        error_text = self._project_recycle_error(identifier, error)
                    else:
                        error_text = type(error).__name__ + '：项目未关闭，请核对草稿和收尾状态'
                        self._emit(error_text, 'ERROR')
                if recycling:
                    request, _ = self._recycle_receipts.pop(identifier)
                    self.results.put_nowait(ProjectCommandResult(request, 'delete_project', identifier, error_text, payload))
                receipts = self._close_receipts.pop(identifier, ())
                if receipts and not error_text:
                    self._emit('[Qt项目管理] 项目关闭完成：' + identifier)
                for request in receipts:
                    self.results.put_nowait(ProjectCommandResult(request, 'close', identifier, error_text))

    def _project_recycle_error(self, project_id, error):
        from src.models.capabilities import CapabilityError

        detail = (str(error) if isinstance(error, (ValueError, CapabilityError)) else
                  '无法完成项目删除，请核对原目录和执行日志')
        self._emit('[删除项目] 未完成：' + detail, 'WARN')
        if project_id not in self._service.projects.opened:
            self._publish()
        return detail

    def _worker(self):
        try:
            if self.service_factory is None:
                from src.services.workspace_service import WorkspaceService
                factory = WorkspaceService
            else:
                factory = self.service_factory
            # Buffer constructor events until the service exposes its path.
            initial = []
            self._service = factory(self.source_root, directory=self.directory, emit=initial.append)
            self._service.enable_automatic_resource_recovery()
            self._log_writer.start(self._service.directory)
            self._service.emit = self._emit
            self._service.projects.emit = self._emit
            self._service.status.emit = self._emit
            if self._start_remote_access:
                try:
                    from src.services.qt_peer_settings import startup_settings
                    peer_file, source = startup_settings(self._service)
                    self._service.peer_settings_source = source
                    if peer_file:
                        self._start_project_peers(peer_file)
                except Exception as error:
                    self._service.remote_access_error = '项目路由未启动，请核对模式、实例配置和群绑定'
                    detail = str(error) if isinstance(error, ValueError) else type(error).__name__
                    self._emit('[项目路由] ' + self._service.remote_access_error + ' · ' + detail, 'ERROR')
            for message in initial:
                self._emit(message)
            if self._service.recent_error:
                self._emit(self._service.recent_error, 'WARN')
            selected = self._restore_session()
            if (self.directory is None and not self._closing.is_set()
                    and not self._service.resources.inventory_ready):
                # Startup inventory is an OS-only read, with the same publication
                # guard as an operator refresh. No device connection is opened.
                self._request_inventory(None, 'refresh_inventory', ())
            self.results.put_nowait(ProjectCommandResult(0, 'ready', project_id=selected,
                payload=(self._recent_projects(), self._service.recent_error)))
            next_sample = 0.0
            next_platform = 0.0
            platform_error = None
            while True:
                now = time.monotonic()
                with self.lock:
                    self._last_worker_tick = now
                if now >= next_sample:
                    self._sample_resources(now)
                    if self.watch_update_tasks:
                        self.update_blocker = self._update_busy_reason()
                    next_sample = now + 1
                if (now >= next_platform and not self._closing.is_set() and
                        (self._direct_platforms is not None or self._start_remote_access)):
                    next_platform = now + 1
                    try:
                        self._direct_access().refresh()
                        platform_error = None
                    except Exception as error:
                        if platform_error != type(error).__name__:
                            platform_error = type(error).__name__
                            self._emit('[平台接入] 直连状态刷新失败：' + platform_error, 'WARN')
                self._poll_inventory()
                self._poll_archive()
                self._poll_history()
                self._poll_chat_management()
                if self._feishu_repair is not None:
                    repair_status = self._feishu_repair.poll()
                    with self.lock:
                        self._feishu_repair_status = repair_status
                for project_id, chat in self._ai_chats.items():
                    if not self._closing.is_set() and project_id not in self._project_closes:
                        chat.finish_intent()
                        advance_version_tasks(chat)
                if self._workspace_chat is not None and not self._closing.is_set():
                    self._workspace_chat.poll()
                if self._model_settings is not None:
                    model_result = self._model_settings.take_result()
                    if model_result is not None:
                        request, action, project, view, problem = model_result
                        self._refresh_monitor_models()
                        self.results.put_nowait(ProjectCommandResult(request, action, project, problem, view))
                try:
                    identifier, operation, args = self.commands.get(timeout=.1)
                except queue.Empty:
                    self._flush_window_placements()
                    self._finish_project_closes()
                    if not self._closing.is_set() and not self.update_close_requested:
                        continue
                    try:
                        if self.update_close_requested and not self._update_gate_held:
                            self._admit_update_close()
                        finished = self._shutdown()
                    except Exception as error:
                        self._session_at_exit = None
                        message = type(error).__name__ + '：关闭未完成，请核对草稿与活动任务'
                        if self.update_close_requested:
                            message = f'更新已推迟：{error}'
                            self._emit('[检查更新] ' + message, 'WARN')
                        if self._update_gate_held:
                            self._service.maintenance.end()
                            self._update_gate_held = False
                        self.update_close_requested = False
                        self.results.put_nowait(ProjectCommandResult(0, 'close_rejected', error=message))
                        with self.lock:
                            self._accepting = True
                            self._closing.clear()
                        self._publish()
                        continue
                    if not finished:
                        continue
                    self.update_close_complete = self.update_close_requested
                    break
                project_id = ''
                error_text = error_title = ''
                project_occupied = False
                payload = None
                review = None
                input_required = False
                deferred = False
                if args and isinstance(args[0], str) and (args[0] in self._tools or operation.startswith('tool_')):
                    project_id = args[0]
                previous_ids = set(self._service.projects.opened)
                try:
                    if args and isinstance(args[0], str) and args[0] in self._recycle_receipts:
                        raise ValueError('项目正在为移入回收站收尾，请等待操作结果')
                    if operation in ('channel_evidence', 'history_material_summary', 'history_material_batch_summary',
                                     'history_material_report_save', 'history_material_reports'):
                        project_id = args[0]
                        try:
                            self._request_history(identifier, operation, args)
                            deferred = True
                        except ValueError as error:
                            error_text = str(error)
                        except Exception:
                            error_text = ('本地历史操作未能受理，请核对项目状态后重试'
                                          if operation in ('history_material_report_save', 'history_material_reports')
                                          else '本地只读查询未能受理，请核对项目状态后重试')
                        if operation in ('history_material_summary', 'history_material_batch_summary') and error_text:
                            self._emit(f'[留存资料汇总] 请求 #{identifier} · 未受理', 'WARN')
                        if operation in ('history_material_report_save', 'history_material_reports') and error_text:
                            self._emit(f'[留存报告] 请求 #{identifier} · 未受理', 'WARN')
                        continue
                    self._flush_window_placements()
                    if operation == 'migrate_project_layout':
                        from src.services.project_layout_migration import migrate_project_layout
                        if self._closing.is_set():
                            raise ValueError('工作区正在关闭，已取消目录整理')
                        future = self._history_reader.submit(migrate_project_layout, self._service.projects, args[0])
                        self._history_reads[identifier] = (operation, None, threading.Event(), future)
                        deferred = True
                        continue
                    if operation in FEISHU_REPAIR_OPERATIONS:
                        self._change_feishu_repair(operation)
                        continue
                    if self._service.maintenance.active and operation != 'refresh':
                        raise ValueError('飞书 SDK 正在安装或等待重启，本次操作未开始。')
                    if operation in EXTENSION_OPERATIONS:
                        project_id = args[0]
                        if self._closing.is_set() or project_id in self._project_closes:
                            raise ValueError('项目正在关闭，本次受控扩展操作已取消。')
                        payload = self._extensions.execute(self._execution(self._context(project_id)), operation, args[1:])
                        continue
                    if operation in PLATFORM_CONFIG_OPERATIONS:
                        project_id = args[0]
                        if operation in ('platform_peer_check', 'platform_notification_network_open'):
                            context = self._context(project_id) if project_id else None
                            if project_id in self._project_closes or self._closing.is_set():
                                raise ValueError('项目正在关闭，请稍后检查连接')
                            handler = getattr(self._platform_settings(), PLATFORM_CONFIG_OPERATIONS[operation])
                            future = self._history_reader.submit(handler, context, args[1])
                            self._history_reads[identifier] = (operation, context.identity if context else None, threading.Event(), future)
                            deferred = True
                            continue
                        payload = self._execute(operation, args)
                        continue
                    if operation in WORKSPACE_CHAT_OPERATIONS:
                        if self._closing.is_set():
                            raise ValueError('工作区正在退出，AI 会话操作已取消')
                        if self._workspace_chat is None:
                            from src.services.qt_workspace_chat import WorkspaceChat
                            self._workspace_chat = WorkspaceChat(self)
                        payload = self._workspace_chat.execute(operation, args)
                        continue
                    if operation in AI_WORKSPACE_OPERATIONS:
                        project_id = args[0]
                        context = self._context(project_id)
                        chat = self._ai_chats.get(project_id)
                        if self._closing.is_set() or project_id in self._project_closes:
                            raise ValueError('项目正在关闭，AI 会话操作已取消')
                        if chat is None:
                            if operation != 'ai_chat_open':
                                raise ValueError('请先在本机选中项目，再从工作台顶栏打开「Ai助手」')
                            chat = self._project_chat(context)
                        if operation in ('ai_chat_new', 'ai_chat_new_pc') and args[-1] == 'workspace-model':
                            payload = chat.execute(operation, args[1:-1])
                        else:
                            payload = chat.execute(operation, args[1:])
                        if operation == 'ai_chat_send' and self._workspace_chat is not None and args[1]:
                            self._workspace_chat.record_cli_model(project_id, args[1], chat.store.chat(args[1]).get('profile'))
                        if operation == 'ai_chat_targets' and self._workspace_chat is not None:
                            self._workspace_chat.selected_project_duts(project_id, args[1])
                        continue
                    if operation in POWER_SETUP_OPERATIONS:
                        if self._closing.is_set() or self._service.maintenance.active:
                            raise ValueError('当前工作区正在退出或维护，准备操作已暂停')
                        if self._power_setup is None:
                            from src.services.qt_power_setup import QtPowerSetup
                            self._power_setup = QtPowerSetup(self)
                        payload = self._power_setup.execute(operation, args)
                        project_id = payload['project']
                        if operation == 'setup_confirm':
                            self._publish()
                        continue
                    if operation in MODEL_OPERATIONS:
                        project_id = args[0]
                        if self._closing.is_set():
                            raise ValueError('工作区正在退出，模型配置操作已取消')
                        context = self._context(project_id) if project_id else None
                        models = self._models()
                        if operation in MODEL_PROBES:
                            payload = models.start_probe(identifier, context, operation, args[1:])
                            deferred = payload is None
                        else:
                            payload = models.execute(context, operation, args[1:])
                        if operation in ('ai_model_select', 'ai_model_save', 'ai_model_delete', 'ai_model_test', 'ai_model_refresh'):
                            self._refresh_monitor_models()
                        continue
                    if operation in ARCHIVE_READS:
                        project_id = args[0]
                        self._request_archive(identifier, operation, args)
                        deferred = True
                        continue
                    if operation in ('refresh_inventory', 'channels_editor_resources'):
                        self._request_inventory(identifier, operation, args)
                        deferred = True
                        continue
                    if operation in ('history_jobs', 'history_events', 'history_power_batches') or operation in AGING_HISTORY:
                        project_id = args[0]
                        self._request_history(identifier, operation, args)
                        deferred = True
                        continue
                    if operation in ('open_power_log', 'open_history_result', 'open_history_result_directory',
                                     'open_project_directory', 'remote_scope_read', 'remote_scope_save'):
                        project_id = args[0] if args and operation != 'remote_scope_save' else ''
                        payload = self._execute(operation, args)
                        continue
                    if operation == 'delete_project':
                        project_id, directory, name, revision = args
                        context = self._context(project_id)
                        self._emit(f'[删除项目] 开始核对：{name} · {directory}')
                        target = self._prepare_project_recycle(context, directory, name, revision)
                        payload = self._close_project(context, '', recycle=target)
                        if project_id in self._project_closes:
                            self._recycle_receipts[project_id] = (identifier, target)
                            deferred = True
                        else:
                            self._publish()
                        continue
                    if operation not in ('refresh', 'configuration_checkpoint', 'serial_poll', 'dut_poll', 'upgrade_poll', 'upgrade_logs', 'parameter_poll', 'parameter_logs', 'onu_poll'):
                        self._emit('[Qt项目管理] 开始项目操作：' + operation)
                    if operation == 'close' and args[0] in self._project_closes:
                        value = args[0]  # Join the accepted close and report only after the lease is released.
                    else:
                        value = self._execute(operation, args)
                    if operation == 'close' and value in self._project_closes:
                        self._close_receipts.setdefault(value, []).append(identifier)
                        deferred = True
                        continue
                    if operation in WIZARD_COMMANDS and operation not in WIZARD_CREATION_COMMANDS:
                        project_id = '' if operation.startswith('wizard_draft_') else args[0]
                        payload = value
                    elif operation in ('export_logs', 'imported_connection_choices', 'imported_connection_select'):
                        payload = value
                    elif operation == 'prepare_execution':
                        payload, project_id = value, value.project_id
                    elif operation == 'confirm_execution':
                        project_id, payload = value
                    elif operation == 'job_stop_active':
                        payload, project_id = value, args[0]
                    elif operation in ('pipeline_status', 'single_power_options') or operation.startswith(('tool_', 'configuration_', 'channels_editor_', 'serial_', 'dut_', 'upgrade_', 'parameter_', 'onu_')):
                        payload, project_id = value, args[0]
                    else:
                        project_id = value
                        if operation in RECENT_CHANGES:
                            payload = self._recent_projects()
                    if operation not in (*self.SERIAL_INPUT, 'configuration_checkpoint', 'serial_poll', 'dut_poll',
                                         'upgrade_poll', 'upgrade_logs', 'parameter_poll', 'parameter_logs', 'onu_poll'):
                        self._publish()
                    if operation not in ('refresh', 'configuration_checkpoint', 'serial_poll', 'dut_poll', 'upgrade_poll', 'upgrade_logs', 'parameter_poll', 'parameter_logs', 'onu_poll'):
                        context = self._service.projects.opened.get(project_id)
                        if operation.startswith('tool_'):
                            detail = dict(tool_read='已读取独立工具设置', tool_import='已临时加载项目已保存配置，未修改原项目',
                                          tool_apply='已核对独立工具目标', tool_login='已保存独立 DUT 登录设置')[operation]
                            if operation == 'tool_import':
                                detail += '，已重置密码留存选择' if project_id not in ('independent-power', 'independent-serial') else ''
                            elif operation == 'tool_apply':
                                detail += '，已保存为默认设置' if args[2] else '，仅本次使用'
                        else:
                            detail = ('独立工具操作已完成：' if project_id in self._tools else '项目操作已完成：') + operation
                        self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', project_id,
                            context.identity.name if context is not None else '项目管理', detail))
                except Exception as error:
                    if not project_id and args and isinstance(args[0], str) and args[0] in previous_ids:
                        project_id = args[0]
                    if operation == 'delete_project':
                        error_text = self._project_recycle_error(project_id, error)
                        continue
                    input_required = isinstance(error, InputRequired) or getattr(error, 'code', '') in (
                        'invalid_parameters', 'invalid_target', 'configuration_incomplete', 'invalid_output'
                    ) or isinstance(error, WizardCreateError) and error.review is not None
                    if isinstance(error, (ReviewRequired, WizardCreateError)):
                        review = error.review
                    # Match the original window admission: an opened project
                    # whose view data cannot load must not retain a hidden
                    # write lease. Leave its files intact for inspection.
                    newly_opened = set(self._service.projects.opened) - previous_ids
                    for identifier_to_close in newly_opened:
                        self._service.projects.close(self._service.projects.opened[identifier_to_close])
                    from src.models.capabilities import CapabilityError
                    from src.models.dependency_repair import MissingFeishuSdkError
                    detail = type(error).__name__
                    if operation == 'open':
                        error_title, error_text, project_occupied = _open_project_error(error)
                    elif operation == 'wizard_create':
                        if newly_opened:
                            detail = '项目目录已创建，工作区载入失败，请从项目菜单打开最终路径'
                        elif isinstance(error, WizardCreateError):
                            detail = str(error)
                        elif isinstance(error, PermissionError):
                            detail = '无法访问保存位置，请检查父目录的访问权限'
                        else:
                            detail = '创建未完成，请核对执行日志中的最后一步和最终路径'
                        error_text = detail
                    else:
                        error_text = (str(error) if isinstance(error, (CapabilityError, InputRequired, MissingFeishuSdkError)) or
                            isinstance(error, ValueError) and not operation.startswith(('configuration_', 'channels_editor_', 'dut_', 'upgrade_', 'parameter_', 'onu_')) else
                            type(error).__name__ + '：项目操作未完成，原文件和当前草稿保留，请核对输入与目录')
                    if operation == 'ai_chat_send' and isinstance(error, ValueError):
                        detail = error_text
                    context = self._service.projects.opened.get(project_id) or self._tools.get(project_id)
                    if operation in ('prepare_execution', 'confirm_execution') and isinstance(error, CapabilityError):
                        detail = error_text
                    if operation == 'open':
                        # Validation errors can contain config values. Only persist mapped messages.
                        if not isinstance(error, (ValueError, MissingFeishuSdkError)) or isinstance(error, (json.JSONDecodeError, UnicodeError)):
                            detail = ' '.join(error_text.split())
                        self._emit('[项目管理] 打开项目失败：' + detail, level='ERROR')
                    elif operation == 'onu_prepare_registration':
                        from src.services.qt_onu_registration import registration_preview_error
                        family = args[1].get('family') if len(args) > 1 and isinstance(args[1], dict) else None
                        error_text = registration_preview_error(error, family)
                        self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'ERROR', project_id,
                                             context.identity.name if context else '项目管理', error_text))
                    elif project_id in self._tools or operation.startswith('tool_'):
                        self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'ERROR', project_id,
                                             '独立模式', '独立工具操作失败 · ' + error_text))
                    elif context is None:
                        self._emit('[项目管理] ' + operation + '失败：' + detail, level='ERROR')
                    else:
                        self._record(LogView(datetime.now().strftime('%H:%M:%S'), 'ERROR', project_id,
                                             context.identity.name, ('[当前异常] 现场核对失败：' + error_text
                                             if operation == 'review_interruption' else '[项目管理] ' + operation + '失败：' + detail)))
                finally:
                    if isinstance(project_id, str) and project_id in self._tools:
                        self._tools[project_id].remember_on_save = None
                    if operation == 'refresh':
                        with self.lock:
                            self._refresh_pending = False
                    if not deferred:
                        result = ProjectCommandResult(identifier, operation, project_id, error_text, payload, review,
                                                      input_required, error_title=error_title,
                                                      project_occupied=project_occupied)
                        notify = None
                        if operation in self.SERIAL_INPUT:
                            with self.lock:
                                notify = self._serial_input_receipts.pop(identifier, None)
                        if notify is None:
                            self.results.put_nowait(result)
                        else:
                            try:
                                notify(result)
                            except RuntimeError:  # Qt receiver already destroyed during shutdown.
                                self.results.put_nowait(result)
                            else:
                                self.capacity.release()
        except Exception as error:
            self.results.put_nowait(ProjectCommandResult(0, 'initialization_failed', error=type(error).__name__ + '：项目服务不可用'))
            if self._platform_configuration is not None:
                self._platform_configuration.close_bindings()
                while not self._platform_configuration.close_trials():
                    time.sleep(.05)
            if self._direct_platforms is not None:
                while not self._direct_platforms.close_project():
                    time.sleep(.05)
            peer = getattr(getattr(self, '_service', None), 'peer_runtime', None)
            if peer is not None:
                peer.close()
            # Fail closed without claiming that jobs stopped when a file/UI
            # adapter fails. Keep this owner thread alive until safe cleanup.
            for execution in self._executions.values():
                execution.begin_close()
            while any(not execution.ready_to_close for execution in self._executions.values()):
                time.sleep(.05)
            for execution in self._executions.values():
                execution.close()
        finally:
            if self._feishu_repair is not None:
                if self._feishu_repair.service.thread is not None:
                    self._feishu_repair.service.thread.join()
                self._feishu_repair.release()
            self._cancel_history()
            self._history_reader.shutdown(wait=True, cancel_futures=True)
            self._poll_history()
            for project_id, receipts in self._close_receipts.items():
                for request in receipts:
                    self.results.put_nowait(ProjectCommandResult(request, 'close', project_id, '工作区已退出，未确认项目关闭完成'))
            if not self._update_logs_pending:
                self._log_writer.close()
                self._release_closed_callbacks()
            self.closed.set()
