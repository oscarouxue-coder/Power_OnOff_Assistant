"""Bounded side work inside an admitted power or continuous monitoring run."""
from contextlib import closing
from dataclasses import dataclass, field
import json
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


def _cycle_item_detail(item, row):
    def display(value):
        return '未取得' if value is None else json.dumps(value, ensure_ascii=False)

    if row is None:
        state, reason, expected, actual = 'UNKNOWN', 'history_write_failed', None, None
    else:
        state, reason, expected, actual = row['state'], row['reason'], row['expected'], row['actual']
    selector = f" · 查询对象={item['selector']}" if item['selector'] else ''
    comparison = item['comparison']
    if comparison == 'tolerance':
        comparison += f"（容差={item['tolerance']}）"
    result = {'PASS': '一致', 'MISMATCH': '不一致', 'BASELINE_CAPTURED': '已建立基准',
              'PENDING_BASELINE': '待基准', 'UNKNOWN': '未知', 'CANCELLED': '已取消'}.get(state, state)
    return (f"{item['label']}{selector} · 判据={comparison} · 基准值={display(expected)} · 实际值={display(actual)}"
            f' · 结果={result} ({state})' + (f' · 原因={reason}' if reason else ''))


def baseline_scope(project_id, target, item, channel, reference=None):
    identity = [target.get('hardware_id'), target.get('target_firmware'), target['channel']]
    if channel:
        identity.extend((channel.adapter_alias, channel.vlan_name, channel.network_card_ip, channel.device_manage_ip))
    return fingerprint([project_id, target['dut_id'], identity,
        {key: item[key] for key in ('template', 'selector', 'value_type', 'comparison',
            'baseline_source', 'unit', 'tolerance')}, item['expected'].get(target['dut_id']),
        reference if item['baseline_source'] == 'reference' else None])


def pretest_pairs(config_dir, channel_ids=None, *, current_rules=False):
    """Resolve saved, enabled DUT/item pairs for the selected run channels."""
    settings = load_property_settings(config_dir, current_rules=current_rules)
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


def check_pretest_baselines(project_id, history_dir, config_dir, channel_ids=None, *, current_rules=False):
    """Check the selected login and every enabled property's startup baseline."""
    settings = load_property_settings(config_dir, current_rules=current_rules)
    telnet = load_property_login(config_dir, settings)
    if not settings['enabled']:
        return property_login_summary(settings, telnet)
    items = [item for item in settings['items'] if item['enabled']]
    if not items:
        raise ValueError('请至少启用一个属性检测项')
    profile = read_project_profile(config_dir)
    if not profile:
        raise ValueError('属性一致性检测缺少已保存的 DUT 映射')
    targets = active_project_duts(profile, config_dir)
    if not targets:
        raise ValueError('属性一致性检测缺少已保存的 DUT 映射')
    available_channels = {target['channel'] for target in targets if target['channel'] is not None}
    selected = available_channels if channel_ids is None else set(channel_ids)
    if selected - available_channels:
        raise ValueError('属性一致性检测缺少所选通道的已保存 DUT 映射')
    channels = {int(row.section.rsplit('_', 1)[-1]): row
                for row in ChannelConfigStore(Path(config_dir) / 'network_card_ip.ini').load()
                if row.enabled and row.section.rsplit('_', 1)[-1].isdigit()}
    reference = None
    if any(item['baseline_source'] == 'reference' for item in items):
        try:
            reference = TestItemConfigStore(Path(config_dir) / 'test_project_config.ini').load().project_info
        except (OSError, ValueError, RuntimeError) as error:
            raise ValueError('属性一致性检测无法读取项目参考基准设置') from error
    store = PropertyHistory(project_id, history_dir)
    missing = []
    pretest_missing = []
    for target in targets:
        channel_id = target['channel']
        if channel_id not in selected:
            continue
        for item in items:
            if item['dut_ids'] and target['dut_id'] not in item['dut_ids']:
                continue
            channel = channels.get(channel_id)
            if channel is None:
                destination = pretest_missing if item['baseline_source'] == 'pretest_capture' else missing
                destination.append(f"{target['label']} · {item['label']} · 缺少已保存的启用通道")
                continue
            if item['template'] == 'wifi_bssid' and item['selector'].startswith('6G/'):
                missing.append(f"{target['label']} · {item['label']} · 当前不支持该 Wi-Fi 查询")
                continue
            reference_value = None
            if item['template'] == 'serial_number':
                reference_value = target.get('hardware_id')
            elif item['template'] == 'software_version':
                reference_value = getattr(reference, 'software_version', None)
            scope = baseline_scope(project_id, target, item, channel, reference_value)
            try:
                if item['baseline_source'] == 'pretest_capture':
                    available = store.capture_matches(item['history_run'], target, item, scope)
                elif item['history_run']:
                    available = _historical_baseline_matches(store, item['history_run'], target, item, scope)
                elif item['baseline_source'] == 'manual':
                    expected = item['expected'].get(target['dut_id'])
                    available = expected is not None and normalize_property(expected, item) == expected
                elif item['baseline_source'] == 'reference':
                    available = reference_value is not None and normalize_property(reference_value, item) == reference_value
                else:
                    available = True
            except (OSError, ValueError, sqlite3.Error):
                available = False
            if not available:
                destination = pretest_missing if item['baseline_source'] == 'pretest_capture' else missing
                destination.append(f"{target['label']} · {item['label']} · 基准缺失或失效")
    if pretest_missing:
        raise ValueError('挂测前手动基准缺失或失效，请重新获取并保存：' + '、'.join(pretest_missing))
    if missing:
        raise ValueError('属性一致性检测启动前校验未通过：' + '、'.join(missing))
    return property_login_summary(settings, telnet)


def _historical_baseline_matches(store, batch, target, item, scope):
    """Validate a selected historical value before the DUT query is dispatched."""
    try:
        db = store._connect()
    except (OSError, sqlite3.Error):
        return False
    if db is None:
        return False
    key = (store.project_id, batch, target['dut_id'], item['id'])
    try:
        with closing(db):
            row = store._baseline(db, key)
            if not row or row[0] != scope or row[1] != item['baseline_source']:
                return False
            value = json.loads(row[3])
            if item['template'] == 'serial_number' or item['value_type'] == 'mac':
                display, digest = value['display'], value['digest']
                return (isinstance(display, str) and normalize_property(display, item) == display
                        and isinstance(digest, str) and len(digest) == 64
                        and all(char in '0123456789abcdef' for char in digest))
            expected = value['value']
            return normalize_property(expected, item) == expected
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        try:
            db.close()
        except sqlite3.Error:
            pass
        return False


def capture_baseline_rows(project_id, config_dir, channel_ids, stop, emit, *, current_rules=False,
                          query=query_properties, inventory=adapters_ipv4, expected_adapters=None):
    """One bounded capture with the same property adapters as the running checker."""
    from src.services.service_aging import _interface_binding
    from src.services.property_consistency_history import timestamp
    settings, pairs = pretest_pairs(config_dir, channel_ids, current_rules=current_rules)
    groups = {}
    for target, item, channel in pairs:
        groups.setdefault(target['dut_id'], (target, channel, []))[2].append(item)
    admitted = {}
    if expected_adapters is not None and not stop.is_set():
        interfaces = inventory()
        for dut_id, (target, channel, _) in groups.items():
            try:
                binding = _interface_binding(target, channel, interfaces)
                guid = expected_adapters.get(binding['name'].casefold(), '').strip('{}').casefold()
                if binding['guid'] != guid:
                    raise ValueError('网卡身份与已锁定资源不一致')
            except ValueError as error:
                raise ValueError(f"{target['label']}：{error}，未下发属性查询") from None
            admitted[dut_id] = binding
    rows = []
    for target, channel, items in groups.values():
        values, reason = {}, 'stop_requested'
        started = time.monotonic()
        supported = [item for item in items if not (item['template'] == 'wifi_bssid' and item['selector'].startswith('6G/'))]
        if not stop.is_set() and supported:
            try:
                binding = _interface_binding(target, channel, inventory())
                if admitted and admitted[target['dut_id']] != binding:
                    reason = 'binding_changed'
                else:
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
    current_rules: bool = False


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
            settings = load_property_settings(config_dir, current_rules=source.current_rules)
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

    def _cycle_notice(self, channel, cycle, status, detail):
        if self.notify is None:
            return
        try:
            self.notify(dict(type='property_history', channel=channel, cycle=cycle,
                             status=status, detail=detail))
        except Exception:
            self._log(f'CH{channel:02d} · cycle:{cycle} · 属性结果通知未能交付')

    def check_cycle(self, channel, cycle, retry_times=None, retry_interval=0, *, write_detail=None):
        """Gate one DUT cycle and optionally stream its details to the caller's log."""
        attempts = 1 if retry_times is None else retry_times
        if type(attempts) is not int or attempts < 1:
            raise ValueError('属性检测总尝试次数须为正整数')
        if (isinstance(retry_interval, bool) or not isinstance(retry_interval, (int, float))
                or not 0 <= retry_interval < float('inf')):
            raise ValueError('属性检测重试间隔须为非负有限数')

        prefix = f'通道{channel} 第{cycle}轮'
        attempt = None

        def trace(message):
            nonlocal write_detail
            if write_detail is None:
                return
            counter = f' · 第{attempt}/{attempts}次尝试' if attempt is not None else ''
            line = f'[属性一致性] {prefix}{counter} · {message}'
            try:
                write_detail(line.replace('\r', r'\r').replace('\n', r'\n'))
            except (OSError, ValueError):
                write_detail = None
                self._log(f'通道{channel} 第{cycle}轮 · 属性一致性明细写入失败')

        def stopped():
            if self.stop.is_set() or self.done.is_set():
                trace('属性检测已停止')
                return True
            return False

        targets = [target for target in self.targets.values() if target['channel'] == channel]
        if len(targets) != 1:
            reason = 'dut_mapping_missing' if not targets else 'dut_mapping_ambiguous'
            trace(f'无法确定 DUT · 原因={reason}')
            self._log(f'CH{channel:02d} · cycle:{cycle} · UNKNOWN · {reason}')
            self._cycle_notice(channel, cycle, 'failed', reason)
            return False
        target = targets[0]
        prefix += f" · DUT {target['label']}"
        pending = [item for item in self.items if not item['dut_ids'] or target['dut_id'] in item['dut_ids']]
        if not pending:
            trace('跳过属性检测 · 无适用检测项')
            self._log(f"{target['label']} · cycle:{cycle} · 属性检测无适用项目")
            return True

        def query_log(message):
            self._log(f"{target['label']} · {slot} · {message}")
            trace(message)

        for attempt in range(1, attempts + 1):
            if stopped():
                return None
            trace('待检查项目：' + '、'.join(item['label'] for item in pending))
            started = self.monotonic()
            trigger = self.clock()
            slot = f'cycle:{cycle}:gate:{attempt}'
            values, reason, attempted = {}, '', False
            deadline = started + self.settings['timeout_seconds']
            query_started = False
            try:
                binding = self._target_binding(target)
                if stopped():
                    return None
                if self.monotonic() >= deadline:
                    reason = 'timeout'
                else:
                    self._log(f"{target['label']} · {slot} · 开始只读采集")
                    method = 'Telnet' if self.settings.get('login_method') == 'telnet' else 'UBUS'
                    trace(f"开始只读采集 · 登录方式={method} · 源 IP={binding['source']} · DUT 地址={binding['target']}")
                    query_started = True
                    values, reason, attempted = self.query(self.config_dir, binding, pending, deadline,
                        lambda: self.stop.is_set() or self.done.is_set(), query_log)
            except Exception as error:
                if stopped():
                    return None
                message = str(error)
                reason = message if message in ('binding_missing', 'lease_missing', 'binding_changed') else (
                    'query_failed' if query_started else 'binding_unverified')
                attempted = query_started
            if stopped():
                return None
            if query_started and self.monotonic() >= deadline:
                values, reason = {}, 'timeout'

            request = Observation((target,), slot, trigger, cycle)
            failed = []
            next_pending = []
            for item in pending:
                if stopped():
                    return None
                values_for_item = values if item['id'] in values else {}
                item_state = None if item['id'] in values else 'UNKNOWN'
                item_reason = '' if item['id'] in values else (reason or 'field_missing')
                row = self._save(target, item, request, started, item_state, item_reason,
                                 values_for_item, attempted, False)
                if write_detail is not None:
                    trace(_cycle_item_detail(item, row))
                if row is not None and row['state'] in ('PASS', 'BASELINE_CAPTURED'):
                    continue
                next_pending.append(item)
                state = row['state'] if row is not None else 'UNKNOWN'
                detail = row['reason'] if row is not None else 'history_write_failed'
                failed.append(f"{item['label']} · {state}" + (f' · {detail}' if detail else ''))

            if not next_pending:
                trace('全部适用属性检查通过')
                self._log(f"{target['label']} · cycle:{cycle} · 属性一致性门禁通过")
                if attempt > 1:
                    self._cycle_notice(channel, cycle, 'success', '重试后全部适用属性通过')
                return True

            status = 'retry' if attempt < attempts else 'failed'
            detail = '；'.join(failed)
            if status == 'retry':
                trace(f'本次检查未通过，等待 {retry_interval} 秒后重试未通过项')
            else:
                trace('已达到尝试次数，属性检查未通过')
            self._cycle_notice(channel, cycle, status, detail)
            self._log(f"{target['label']} · cycle:{cycle} · 属性一致性门禁 {status} · {detail}")
            if attempt >= attempts:
                return False
            pending = next_pending
            wait_until = self.monotonic() + retry_interval
            while retry_interval and self.monotonic() < wait_until:
                if self.stop.wait(min(.05, wait_until - self.monotonic())) or self.done.is_set():
                    trace('属性检测已停止')
                    return None
        return False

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
        return row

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
