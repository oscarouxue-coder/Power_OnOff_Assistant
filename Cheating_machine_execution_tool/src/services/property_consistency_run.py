"""Bounded side work inside an admitted power or continuous monitoring run."""
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
from threading import Event, Lock, Thread
import time

from line_check_assistant.config_store import ChannelConfigStore
from line_check_assistant.network_ops import adapter_alias_from_display
from line_check_assistant.test_item_config_store import TestItemConfigStore
from src.core.wireless_ip import adapters_ipv4
from src.models.property_consistency import normalize as normalize_property, property_login_summary
from src.services.project_profile_store import active_project_duts, read_project_profile
from src.services.property_consistency_config import load_property_login, load_property_settings
from src.services.property_consistency_history import PropertyHistory, fingerprint
from src.services.property_consistency_query import query_properties


def baseline_scope(project_id, target, item, channel, reference=None):
    identity = [target.get('hardware_id'), target.get('target_firmware'), target['channel']]
    if channel:
        identity.extend((channel.adapter_alias, channel.vlan_name, channel.network_card_ip, channel.device_manage_ip))
    return fingerprint([project_id, target['dut_id'], identity,
        {key: item[key] for key in ('template', 'selector', 'value_type', 'comparison',
            'baseline_source', 'unit', 'tolerance')}, item['expected'].get(target['dut_id']),
        reference if item['baseline_source'] == 'reference' else None])


def pretest_pairs(config_dir, channel_ids=None):
    """Resolve saved, enabled DUT/item pairs for the selected run channels."""
    settings = load_property_settings(config_dir)
    items = [row for row in settings['items'] if row['enabled'] and row['baseline_source'] == 'pretest_capture']
    if not settings['enabled'] or not items:
        return settings, []
    profile = read_project_profile(config_dir) or {}
    targets = active_project_duts(profile, config_dir) if profile else []
    channels = {int(row.section.rsplit('_', 1)[-1]): row
                for row in ChannelConfigStore(config_dir / 'network_card_ip.ini').load()
                if row.enabled and row.section.rsplit('_', 1)[-1].isdigit()}
    selected = set(channels) if channel_ids is None else set(channel_ids)
    if selected - {target['channel'] for target in targets} or not targets:
        raise ValueError('手动基准缺少已保存的 DUT 映射')
    if any(target['channel'] is None and any(not item['dut_ids'] or target['dut_id'] in item['dut_ids']
            for item in items) for target in targets):
        raise ValueError('挂测前手动基准的适用 DUT 必须绑定已保存的通道')
    pairs = []
    for target in targets:
        if target['channel'] not in selected:
            continue
        for item in items:
            if not item['dut_ids'] or target['dut_id'] in item['dut_ids']:
                if target['channel'] not in channels:
                    raise ValueError(f"{target['label']} 缺少已保存的启用通道")
                pairs.append((target, item, channels[target['channel']]))
    return settings, pairs


def check_pretest_baselines(project_id, history_dir, config_dir, channel_ids=None):
    """Check the saved login and baseline scope and return the credential-free confirmation text."""
    settings, pairs = pretest_pairs(config_dir, channel_ids)
    telnet = load_property_login(config_dir, settings)
    store = PropertyHistory(project_id, history_dir)
    missing = [f"{target['label']} · {item['label']}" for target, item, channel in pairs
               if not store.capture_matches(item['history_run'], target, item,
                   baseline_scope(project_id, target, item, channel))]
    if missing:
        raise ValueError('挂测前手动基准缺失或失效，请重新获取并保存：' + '、'.join(missing))
    return property_login_summary(settings, telnet)


def capture_baseline_rows(project_id, config_dir, channel_ids, stop, emit, *,
                          query=query_properties, inventory=adapters_ipv4):
    """One bounded capture with the same property adapters as the running checker."""
    from src.services.service_aging import _interface_binding
    from src.services.property_consistency_history import timestamp
    settings, pairs = pretest_pairs(config_dir, channel_ids)
    groups = {}
    for target, item, channel in pairs:
        groups.setdefault(target['dut_id'], (target, channel, []))[2].append(item)
    rows = []
    for target, channel, items in groups.values():
        values, reason = {}, 'stop_requested'
        started = time.monotonic()
        supported = [item for item in items if not (item['template'] == 'wifi_bssid' and item['selector'].startswith('6G/'))]
        if not stop.is_set() and supported:
            try:
                binding = _interface_binding(target, channel, inventory())
                emit(f"{target['label']} · 开始基准采集")
                values, reason, _ = query(config_dir, binding, supported,
                    started + settings['timeout_seconds'], stop.is_set,
                    lambda message: emit(f"{target['label']} · {message}"))
                if _interface_binding(target, channel, inventory()) != binding:
                    values, reason = {}, 'binding_changed'
            except (OSError, RuntimeError, ValueError):
                values, reason = {}, 'binding_unverified'
        for item in items:
            scope = baseline_scope(project_id, target, item, channel)
            protected = None
            state, detail = 'UNKNOWN', reason or 'field_missing'
            if stop.is_set():
                state, detail = 'CANCELLED', 'stop_requested'
            elif item not in supported:
                detail = 'unsupported'
            elif time.monotonic() >= started + settings['timeout_seconds']:
                detail = 'timeout'
            elif item['id'] in values:
                try:
                    protected = PropertyHistory._protected(normalize_property(values[item['id']], item), item, scope)
                    state, detail = 'BASELINE_CAPTURED', ''
                except ValueError:
                    detail = 'invalid_value'
            row = dict(dut_id=target['dut_id'], dut=target['label'], item_id=item['id'], label=item['label'],
                scope=scope, protected=protected, actual=protected['display'] if protected else None,
                state=state, reason=detail, finished_at=timestamp(time.time()), comparison=item['comparison'])
            rows.append(row)
            emit(f"{target['label']} · {item['label']} · {state}" + (f' · {detail}' if detail else ''))
    return rows


@dataclass(frozen=True)
class PropertyRunSource:
    project_id: str
    run_id: str
    history_dir: Path
    adapter_keys: tuple


@dataclass
class Observation:
    targets: tuple
    slot: str
    trigger: float
    cycle: int = None
    deadline: float = None
    skip: str = ''
    cached: dict = field(default_factory=dict)
    cancelled: Event = field(default_factory=Event)


class PropertyRun:
    """One worker, one active query batch and up to 32 queued observations."""
    MAX_PENDING = 32
    WINDOW_GUARD = .25
    SHUTDOWN_WRITE_BUDGET = .75

    @classmethod
    def open(cls, source, config_dir, stop, emit, notify=None, **dependencies):
        if source is None:
            return None
        try:
            settings = load_property_settings(config_dir)
            if not settings['enabled']:
                return None
            profile = read_project_profile(config_dir) or {}
            targets = active_project_duts(profile, config_dir) if profile else []
            if not targets:
                emit('UNKNOWN · dut_mapping_missing')
                return None
            return cls(source, config_dir, settings, targets, stop, emit, notify, **dependencies)
        except Exception as error:
            try:
                emit('UNKNOWN · configuration_unavailable · ' + type(error).__name__)
            except Exception:
                pass
            return None

    def __init__(self, source, config_dir, settings, targets, stop, emit, notify=None, *,
                 monotonic=time.monotonic, clock=time.time, query=query_properties, inventory=adapters_ipv4):
        self.source, self.config_dir, self.settings = source, config_dir, settings
        self.stop, self.emit, self.notify = stop, emit, notify
        self.monotonic, self.clock, self.query, self.inventory = monotonic, clock, query, inventory
        self.history = PropertyHistory(source.project_id, source.history_dir, clock)
        self.started = self.monotonic()
        self.due = self.started
        self.sequence = 0
        self.items = [item for item in settings['items'] if item['enabled']]
        self.targets = {row['dut_id']: row for row in targets}
        self.channels = {int(row.section.rsplit('_', 1)[-1]): row
                         for row in ChannelConfigStore(config_dir / 'network_card_ip.ini').load()
                         if row.section.rsplit('_', 1)[-1].isdigit() and row.enabled}
        self.frozen_nics = {}
        self.reference = TestItemConfigStore(config_dir / 'test_project_config.ini').load().project_info
        self.pending = Queue(maxsize=self.MAX_PENDING)
        self.gate = Lock()
        self.active = False
        self.done = Event()
        self.shutdown_deadline = None
        self.unwritten = 0
        self.worker = Thread(target=self._work, name='property-observation-' + source.run_id[:8], daemon=True)
        self.worker.start()
        self._log('正在等待检测窗口')

    def _log(self, message):
        try:
            self.emit(message)
        except Exception:
            pass

    def cancelled(self, request):
        return self.stop.is_set() or self.done.is_set() or request.cancelled.is_set()

    def offer(self, request):
        if self.done.is_set() or not request.targets:
            return
        query = False
        with self.gate:
            if not request.skip:
                if self.active:
                    request.skip = 'resource_busy'
                else:
                    self.active = query = True
            try:
                self.pending.put_nowait((request, query))
            except Full:
                if query:
                    self.active = False
                request.skip = 'queue_full'
        if request.skip == 'queue_full':
            self._log(f'{request.slot} · SKIPPED · queue_full')

    def power_window(self, channel, cycle, seconds, reason='', ready_host='', reuse=None):
        """Called from the existing channel worker without waiting for I/O."""
        now = self.monotonic()
        targets = tuple(row for row in self.targets.values() if row['channel'] == channel)
        if not targets:
            self._log(f'CH{channel:02d} · cycle:{cycle} · SKIPPED · dut_mapping_missing')
        binding = self.channels.get(channel)
        if ready_host and binding and binding.device_manage_ip.strip() != str(ready_host).strip():
            reason = 'management_target_mismatch'
            reuse = None
        if seconds <= self.WINDOW_GUARD + .5 and not reason:
            reason = 'window_too_short'
        request = Observation(targets, f'cycle:{cycle}', self.clock(), cycle,
                              now + seconds - self.WINDOW_GUARD, reason, dict(reuse or {}))
        try:
            self.offer(request)
        except Exception:
            self._log(f'{request.slot} · UNKNOWN · scheduling_failed')
        return request.cancelled.set

    @staticmethod
    def keep_verified_read(values, command, output):
        from src.services.device_project_info_service import DEVICEINFO_COMMAND, _option_value
        if command == DEVICEINFO_COMMAND and isinstance(output, str) and len(output) <= 65536:
            try:
                values['software_version'] = _option_value(output, 'software_version')
            except RuntimeError:
                values.pop('software_version', None)

    def poll_aging(self):
        now = self.monotonic()
        if now < self.due:
            return
        self.sequence += 1
        interval = self.settings['aging_interval_seconds']
        scheduled = self.clock() - max(0, now - self.due)
        targets = tuple(self.targets.values())
        if now >= self.due + interval:
            self.offer(Observation(targets, f'aging:{self.sequence}:gap', scheduled, skip='schedule_gap'))
            scheduled = self.clock()
        self.due = now + interval
        slot = f'aging:{self.sequence}'
        self.offer(Observation(targets, slot, scheduled))

    def _work(self):
        while not self.done.is_set() or not self.pending.empty():
            try:
                request, query = self.pending.get(timeout=.05)
            except Empty:
                continue
            try:
                for target in request.targets:
                    self._observe(target, request)
            except Exception as error:
                self._log(f'{request.slot} · UNKNOWN · {type(error).__name__}')
            finally:
                if query:
                    with self.gate:
                        self.active = False
                self.pending.task_done()

    def _target_binding(self, target):
        from src.services.service_aging import _interface_binding
        channel = self.channels.get(target['channel'])
        if channel is None:
            raise ValueError('binding_missing')
        alias = adapter_alias_from_display(channel.adapter_alias or channel.vlan_name)
        if not alias or 'adapter:' + alias.casefold() not in self.source.adapter_keys:
            raise ValueError('lease_missing')
        binding = _interface_binding(target, channel, self.inventory())
        key = target['dut_id']
        frozen = self.frozen_nics.setdefault(key, binding)
        if binding != frozen:
            raise ValueError('binding_changed')
        return binding

    def _observe(self, target, request):
        items = [item for item in self.items if not item['dut_ids'] or target['dut_id'] in item['dut_ids']]
        if not items:
            return
        started = self.monotonic()
        reason, values, attempted, state = request.skip, {}, False, None
        cached = {item['id']: request.cached[item['template']] for item in items
                  if item['template'] in request.cached}
        unsupported = {item['id'] for item in items if item['template'] == 'wifi_bssid'
                       and item['selector'].startswith('6G/')}
        missing = [item for item in items if item['id'] not in cached and item['id'] not in unsupported]
        deadline = started + self.settings['timeout_seconds']
        if request.deadline is not None:
            deadline = min(deadline, request.deadline)
        if reason or deadline <= started:
            state, reason = 'SKIPPED', reason or 'window_expired'
        elif self.cancelled(request):
            state, reason = 'CANCELLED', 'window_closed' if request.cancelled.is_set() else 'stop_requested'
        elif missing:
            try:
                binding = self._target_binding(target)
                if self.cancelled(request) or self.monotonic() >= deadline:
                    state, reason = 'SKIPPED', 'window_expired'
                else:
                    self._log(f"{target['label']} · {request.slot} · 开始只读采集")
                    values, reason, attempted = self.query(self.config_dir, binding, missing, deadline,
                        lambda: self.cancelled(request), lambda line: self._log(f"{target['label']} · {request.slot} · {line}"))
            except (OSError, RuntimeError, ValueError) as error:
                reason = str(error) if str(error) in ('binding_missing', 'lease_missing', 'binding_changed') else 'binding_unverified'
                state = 'SKIPPED'
            if self.cancelled(request) or (request.deadline is not None and self.monotonic() >= request.deadline):
                state, reason = 'CANCELLED', 'window_closed' if request.cycle is not None else 'stop_requested'
            elif state is None and self.monotonic() >= deadline:
                state, reason = 'UNKNOWN', 'timeout'
        for item in items:
            reused = item['id'] in cached and not self.stop.is_set()
            if reused:
                self._save(target, item, request, started, None, '', cached, True, True)
            elif item['id'] in unsupported and state is None:
                self._save(target, item, request, started, 'UNKNOWN', 'unsupported', {}, False, False)
            else:
                self._save(target, item, request, started, state, reason, values, attempted, False)

    def _save(self, target, item, request, started, state, reason, values, attempted, reused):
        if self.shutdown_deadline is not None and time.monotonic() >= self.shutdown_deadline:
            self.unwritten += 1
            return
        finished = self.monotonic()
        if state is None:
            if not reused and (self.cancelled(request) or (request.deadline is not None and finished >= request.deadline)):
                state, reason = 'CANCELLED', 'window_closed' if request.cycle is not None else 'stop_requested'
            elif item['id'] not in values:
                state = 'UNKNOWN'
            else:
                reason = ''
        channel = self.channels.get(target['channel'])
        reference = None
        if item['template'] == 'serial_number':
            reference = target.get('hardware_id')
        elif item['template'] == 'software_version':
            reference = self.reference.software_version
        scope = baseline_scope(self.source.project_id, target, item, channel, reference)
        try:
            row = self.history.record(self.source.run_id, target, item, request.slot, request.cycle,
                scope, request.trigger, finished - self.started, finished - started,
                raw=values.get(item['id']), reference=reference, state=state, reason=reason, attempted=attempted,
                reused=reused)
        except (OSError, ValueError, sqlite3.Error):
            self._log(f"{target['label']} · {request.slot} · {item['label']} · UNKNOWN · persistence_failed")
            return
        if row:
            self._log(f"{row['dut']} · {request.slot} · {row['label']} · {row['state']}"
                      + (f" · {row['reason']}" if row['reason'] else ''))
            if self.notify and row.get('alert'):
                try:
                    self.notify(dict(type='test_notification', kind='property', id=f"{row['incident_id']}:{row['alert']}",
                                     normal=row['alert'] == 'recovered', channel=target['channel']))
                except Exception:
                    self._log('属性告警未能交付')

    def cancel(self):
        if not self.done.is_set():
            self.shutdown_deadline = time.monotonic() + self.SHUTDOWN_WRITE_BUDGET
            self.done.set()

    def close(self):
        self.cancel()
        self.worker.join()
        if self.unwritten:
            self._log(f'CANCELLED · shutdown_budget · {self.unwritten} 项未能写入历史')
        self._log('采集线程和待处理队列已回收')
