"""Bounded incident evidence from the current monitor, independent of the test verdict."""
from dataclasses import asdict
from datetime import datetime
import re
import sqlite3
import time
from uuid import uuid4

from src.models.ai_diagnostics import DiagnosticEvent
from src.services.diagnostic_methods import ACTIVE_READS, SCENARIOS, TITLES, effective_steps, named_steps


CRASH = re.compile(r'\bKernel panic(?:\s*-\s*not syncing)?\s*:|\bOops:\s*[0-9a-f]+', re.I)
BOOT = re.compile(r'\bU-Boot\s+\d|\bLinux version\s+\d|\bStarting kernel\b|\b(?:boot|reset)[ _-]*(?:cause|reason)\s*[:=]', re.I)

WIRELESS = re.compile(r'\bra0\b|\bradio[0-9]\b|(?:wlan|wifi|wireless|80211|mt76)[^\n]{0,100}(?:init|firmware|fail|error|register)', re.I)


def timestamp(seconds):
    return datetime.fromtimestamp(seconds).isoformat(sep=' ', timespec='milliseconds')


def observation(row):
    if row['kind'] == 'serial':
        return row['text']
    if row['kind'] == 'power':
        return '已下发上电指令' if row['enabled'] else '已下发下电指令'
    if row['kind'] == 'business':
        return row['text']
    output = row['output']
    if output is None:
        return '命令执行失败，缺少回显'
    if row['matched']:
        return '本轮配置期望匹配成功'
    if re.search(r'no such device|device not found|does not exist', output, re.I):
        return '查询当时未找到 ra0'
    if re.search(r'(?:ifconfig:?\s*(?:command )?not found|command not found:\s*ifconfig)', output, re.I):
        return 'DUT 未提供 ifconfig 命令'
    if '00:00:00:00:00:00' in output:
        return '回显含全零 MAC'
    if re.search(r'(?m)^\s*ra0\s', output) and not re.search(r'\bUP\b', output):
        return '回显含 ra0，未观察到 UP 标志'
    if re.search(r'flags=\d+<[^>]*\bUP\b[^>]*\bBROADCAST\b', output) and 'UP BROADCAST' in row.get('expected', ''):
        return '可见 UP 和 BROADCAST 标志，回显格式与期望文本不一致'
    return '配置匹配失败，需核对接口标志和输出格式'


def render_steps(steps, rows):
    results = []
    for step in steps:
        kinds = {'接口回显': ('check',), '启动时序': ('power', 'check'), '串口现场': ('serial',),
                 '计划操作': ('power',)}.get(step, ())
        chosen = [r for r in rows if r['kind'] in kinds]
        if chosen:
            sample = chosen[:2] + (chosen[-1:] if len(chosen) > 2 else [])
            results.append(step + ' · ' + '；'.join(timestamp(r['time']) + ' ' + observation(r) for r in sample))
        else:
            results.append(step + (' · 需在安全点按当前授权读取' if not kinds else ' · 缺少对应观测'))
    return '\n'.join(results)


def matched_conditions(rows):
    conditions = set()
    failure = crash = None
    for row in rows:
        if row['kind'] == 'check':
            output = row['output'] or ''
            if not row['matched']:
                failure = row['time']
                if re.search('no such device|device not found|does not exist', output, re.I):
                    conditions.add('接口缺失')
                if '00:00:00:00:00:00' in output:
                    conditions.add('全零MAC')
            elif failure is not None and row['time'] >= failure:
                conditions.add('重试恢复')
        if row['kind'] == 'serial':
            if CRASH.search(row['text']):
                crash = row['time']
                conditions.add('内核崩溃')
            if crash is not None and row['time'] >= crash and re.search(r'U-Boot|Linux version|Starting kernel', row['text'], re.I):
                conditions.add('随后启动')
    return conditions


def evaluate(scenario, rows):
    """Classify observations without assigning a hardware or firmware root cause."""
    checks = [r for r in rows if r['kind'] == 'check']
    if scenario == 'ra0':
        failures = [r for r in checks if not r['matched']]
        if not failures:
            return '配置检查通过' if checks else '证据不足'
        first = failures[0]
        later = next((r for r in checks if r['matched'] and r['time'] >= first['time']), None)
        conclusion = observation(first)
        firmware = next((r for r in rows if r['kind'] == 'serial' and r['time'] <= first['time'] and
                         re.search(r'\bra0\b', r['text'], re.I) and
                         re.search(r'fail(?:ed|ure).*firmware|firmware.*(?:failed|error|not found)', r['text'], re.I)), None)
        if firmware:
            conclusion += '；相关串口原文记录固件加载错误：' + firmware['text'][:300]
        if later:
            conclusion += f"，{later['time'] - first['time']:.1f} 秒后配置检查通过"
        return conclusion
    serial = [r for r in rows if r['kind'] == 'serial']
    crash = next((r for r in serial if CRASH.search(r['text'])), None)
    boot = [r for r in serial if BOOT.search(r['text'])]
    if crash:
        later = any(r['time'] >= crash['time'] and re.search(r'U-Boot|Linux version|Starting kernel', r['text'], re.I)
                    for r in boot)
        return '观察到内核崩溃' + ('，随后观察到启动序列' if later else '，是否重启待核对')
    if boot and any(r['kind'] == 'power' and r['enabled'] and r['time'] <= boot[0]['time'] for r in rows):
        return '上电指令后观察到启动或复位信息，需核对本轮计划'
    return '观察到启动或复位线索，原因待核对' if serial else '证据不足'


def presentation(data):
    rows = data['rows']
    method = data.get('method')
    scope = data['scope'].get('software_platform') or '未填写平台'
    lines = [TITLES[data['scenario']] + ' · ' + scope, '事件 ' + data['id'] + ' · 第 ' + str(data['cycle']) + ' 轮']
    lines.append('已观察事实 · ' + evaluate(data['scenario'], rows))
    if method:
        conditions = matched_conditions(rows)
        matched_scope = '、'.join(str(v) for v in method.get('restrictions', {}).values())
        lines.append('采用同平台方法 ' + TITLES[data['scenario']] + ' v' + str(method['version'])
                     + ' · 命中 ' + scope + ('、' + matched_scope if matched_scope else ''))
        for rule in method.get('rules', ()):
            if rule['when'] in conditions:
                lines.append('本次命中 ' + rule['when'] + ' → ' + '、'.join(rule['then']))
    lines.append(render_steps(effective_steps(method, conditions) if method else SCENARIOS[data['scenario']], rows))
    if data.get('normal'):
        lines.append('正常或易混淆对照\n' + render_steps(SCENARIOS[data['scenario']], data['normal']))
    if data.get('recovered'):
        lines.append('后续业务已恢复。' if data.get('confirmed') else '后续业务已恢复，根因仍须核实。')
    lines.append('人工确认根因 · ' + (data.get('confirmed') or '尚未确认'))
    if data.get('notes'):
        lines.append('现场带教\n' + '\n'.join(data['notes']))
    for old in data.get('prior_analysis', ()):
        lines.append('此前诊断 · ' + old)
    if data.get('recovered') or data.get('notes'):
        suggestion = named_steps(' '.join(data['notes'])) or list((method or {}).get('steps') or SCENARIOS[data['scenario']])
        lines.append('建议方法草稿 · ' + ' → '.join(suggestion))
    lines.append('在「继续排查」中可纠正判断、补充只读步骤，或输入「整理排查方法」。')
    return '\n'.join(lines)


class IncidentAnalysis:
    """One queued job, using its existing monitor grant and operation lock."""
    def __init__(self, diagnostic, report_id, context, executor, stop):
        self.d = diagnostic
        self.report_id = report_id
        self.context_id = context
        self.executor = executor
        self.stop = stop
        self.last_notes = None

    def data(self):
        return self.d.store.report(self.report_id)['incident']

    def context(self):
        data = self.data()
        return dict(incident=presentation(data), event_records=data['rows'], method=data.get('method'),
                    reporting='列出已观察事实与引用、原因假设及反证。人工确认根因由操作员录入。')

    def read(self, name, arguments):
        data = self.data()
        if self.d.retained_reason(self.report_id) or data.get('recovered') or not self.d.run_active:
            return {'status': 'skipped', 'reason': '已恢复或批次已结束，使用留存材料'}
        monitor = self.d.monitor
        if (name == 'read_dut_state' and self.executor.transport is None and not data['notes']
                and monitor.status(self.context_id)['mode'] != 'full_access'):
            self.d.emit('[AI监控] 首次设备登录待人工接手，继续分析留存材料')
            return {'status': '待核对', 'reason': '首次登录需操作员，请在事件中接手'}
        try:
            return monitor.execute(self.context_id, name, arguments, self.stop, self.executor)
        except InterruptedError:
            raise
        except Exception as error:
            return {'error': self.d.redactor.text(str(error)), 'dispatched': False}

    def advance(self, snapshot, history, evidence, budget, on_read=None):
        data = self.data()
        snapshot['applied_notes'] = data.get('notes_version', 0)
        method = data.get('method') or {'steps': ()}
        steps = data.get('next_steps') or effective_steps(method, matched_conditions(data['rows']))
        checked = snapshot.setdefault('checked_steps', [])
        pending = [s for s in steps if s in ACTIVE_READS and s not in checked][:max(0, budget)]
        used = 0
        for step in pending:
            if self.stop.is_set():
                raise InterruptedError('诊断已取消')
            if self.d.retained_reason(self.report_id) or self.data().get('recovered') or not self.d.run_active:
                break
            result = self.read('read_dut_state', {'category': ACTIVE_READS[step]})
            if on_read:
                on_read(step, ACTIVE_READS[step], result)
            checked.append(step)
            used += 1
            evidence.append(result)
            history.append({'role': 'user', 'content': self.d.redactor.dumps({'只读步骤': step, '实际结果': result})})
        marker = (snapshot['applied_notes'], bool(data.get('recovered')), len(data['rows']), data['rows'][-1]['time'])
        if self.last_notes != marker:
            self.last_notes = marker
            history.append({'role': 'user', 'content': self.d.redactor.dumps({'现场带教': data['notes'],
                            '当前观测': evaluate(data['scenario'], data['rows']), '最后观测': data['rows'][-1]})})
        return used


class DiagnosticIncidents:
    def __init__(self, diagnostic, methods):
        self.d = diagnostic
        self.store = diagnostic.store
        self.methods = methods
        self.reset({})

    def reset(self, scope):
        self.scope = scope
        self.events = {}
        self.normal = {}
        self.power = {}
        self.boot = {}
        self.wireless = {}

    def begin_cycle(self, channel, restart):
        # Normal samples are explicit controls for other rounds. A resume invalidates them too.
        if restart:
            for key in [(channel, 'ra0'), (channel, 'reboot')]:
                self.events.pop(key, None)
                self.normal.pop(key, None)
        self.power.pop(channel, None)
        self.boot.pop(channel, None)
        self.wireless.pop(channel, None)

    def update(self, identifier, change):
        with self.store.lock:
            report = self.store.report(identifier)
            data = report['incident']
            change(data)
            self.store.set_incident(identifier, data)
        self.d.notify('incident', identifier)
        return data

    def record(self, scenario, channel, cycle, row):
        key = channel, scenario
        previous = self.events.get(key)
        same = previous and previous[0] == cycle
        if same and (scenario == 'ra0' and row['kind'] == 'check' and not row['matched'] or
                     scenario == 'reboot' and row['kind'] == 'serial' and CRASH.search(row['text'])):
            same = not self.store.report(previous[1])['incident'].get('recovered')
        if same:
            identifier = previous[1]
            def append(data):
                rows = data['rows']
                if row not in rows:
                    rows.append(row)
                    if len(rows) > 32:
                        del rows[12:-20]
                if row.get('matched'):
                    data['recovered'] = True
            self.update(identifier, append)
            if row.get('matched'):
                self.end_pending_reads(identifier)
            return identifier, False
        identifier = uuid4().hex
        scope = {k: v for k, v in self.scope.items() if k != 'dut_firmware'}
        firmware = self.scope.get('dut_firmware', {}).get(str(channel))
        if firmware:
            scope['software_version'] = firmware
        try:
            method = self.methods.matching(scope.get('software_platform', ''), scenario, scope)
        except (sqlite3.Error, OSError, ValueError) as error:
            self.d.emit('[AI监控] 同平台方法读取失败，继续本地留证：' + str(error))
            method = None
        rows = list(self.power.get(channel, ())) + [row]
        if scenario == 'ra0':
            rows.extend(r for r in self.wireless.get(channel, ()) if 0 <= row['time'] - r['time'] <= 120)
            rows.sort(key=lambda r: r['time'])
        data = dict(id=identifier, scenario=scenario, scope=scope, cycle=cycle, rows=rows,
                    attempt=self.d.adapter.attempts.get(channel, '0'),
                    normal=self.normal.get(key, []), notes=[], method=method)
        profile = self.d.profile
        recent = self.d.trigger.context(channel)
        payload = dict(job=identifier, run_id=self.d.run_id, channel=channel,
            provider=profile.provider if profile else '', model=profile.model if profile else '',
            question=TITLES[scenario], evidence=recent[-65536:], target=asdict(self.d.targets[channel]),
            status='已保存事件现场', report='', incident=data, automatic=True)
        self.store.save_report(identifier, self.d.redactor.object(payload))
        self.events[key] = (cycle, identifier)
        self.d.notify('report', (identifier, payload))
        self.d.emit(f'[AI监控] {TITLES[scenario]}首次留证 · 通道{channel} · {identifier}')
        return identifier, True

    def observe(self, msg):
        d = self.d
        channel = int(msg.get('channel') or 0)
        if not (d.run_active and d.trigger.enabled and channel in d.trigger.policy.channels and channel in d.targets):
            return
        kind = msg['type']
        now = msg.get('observed_at') or time.time()
        cycle = int(msg.get('cycle') or d.adapter.cycles.get(channel, 1))
        if kind == 'channel_started':
            self.begin_cycle(channel, True)
            return
        if kind == 'power_dispatch':
            row = dict(kind='power', time=now, enabled=msg['enabled'])
            self.power[channel] = (self.power.get(channel, []) + [row])[-2:]
            self.wireless.pop(channel, None)
            return
        if kind == 'ra0_check':
            if 'telnet' not in d.trigger.policy.features:
                return
            row = dict(kind='check', time=now, command=msg['command'], expected=msg['expected'],
                       check=msg['check'], matched=msg['matched'], output=msg['output'])
            row = d.redactor.object(row)
            key = channel, 'ra0'
            stage = ('command:ifconfig ra0', '', 'telnet')
            if not row['matched']:
                d.adapter.stages[channel] = stage
            elif d.adapter.stages.get(channel) == stage:
                d.adapter.stages.pop(channel)
            if row['matched'] and self.events.get(key, (None,))[0] != cycle:
                self.normal[key] = list(self.power.get(channel, ())) + [row]
                if key in self.events:
                    def add_normal(data):
                        if not data['normal']:
                            data['normal'] = self.normal[key]
                    self.update(self.events[key][1], add_normal)
            else:
                self.record('ra0', channel, cycle, row)
            if row['matched'] and getattr(d.monitor, 'goal_directed', False):
                # A keyword-triggered retry has its own job, separate from the incident report.
                return DiagnosticEvent(d.run_id, channel, stage[0], 'success', '', cycle, feature='telnet')
        if kind == 'serial_signal':
            line = msg['text']
            row = dict(kind='serial', time=now, text=line)
            if WIRELESS.search(line):
                self.wireless[channel] = (self.wireless.get(channel, []) + [row])[-8:]
                if self.events.get((channel, 'ra0'), (None,))[0] == cycle:
                    self.record('ra0', channel, cycle, row)
            if 'power' not in d.trigger.policy.features:
                return
            prior = self.boot.get(channel)
            cycle_power = self.power.get(channel, ())
            signature = cycle_power[-1]['time'] if cycle_power else None
            reset = re.search(r'(?:reset|boot)[ _-]*(?:cause|reason)\s*[:=]\s*(?:watchdog|wdt|panic)\b', line, re.I)
            boot_stage = re.search(r'\b(U-Boot|Linux version)\s+\d', line, re.I)
            repeated = False
            if boot_stage:
                marker = boot_stage[1].casefold()
                markers = prior[1] if prior and prior[0] == signature else {}
                repeated = marker in markers and now - markers[marker] > 10
                markers[marker] = now
                self.boot[channel] = signature, markers
            if CRASH.search(line) or reset or repeated:
                identifier, _ = self.record('reboot', channel, cycle, row)
                return DiagnosticEvent(d.run_id, channel, 'kernel_crash', 'error', line, cycle, attempt=identifier)
            elif self.events.get((channel, 'reboot'), (None,))[0] == cycle:
                self.record('reboot', channel, cycle, row)
            elif self.power.get(channel) and BOOT.search(line):
                self.normal[channel, 'reboot'] = self.power[channel] + [row]

    def active_reports(self):
        return {identifier for _, identifier in self.events.values()} if self.d.run_active and self.d.trigger.enabled else set()

    def related(self, event):
        for scenario in ('ra0', 'reboot'):
            current = self.events.get((event.channel, scenario))
            if current and current[0] == event.cycle and (
                    scenario == 'ra0' and event.stage.strip() == 'command:ifconfig ra0'
                    or scenario == 'reboot' and event.stage == 'kernel_crash'):
                return current[1]
        if event.status == 'failed' and event.attempt.endswith(':final'):
            current = self.events.get((event.channel, 'reboot'))
            if current and current[0] == event.cycle and not self.store.report(current[1])['incident'].get('recovered'):
                return current[1]
        return None

    def end_pending_reads(self, report_id, reason='后续业务已恢复，结束主动查询'):
        with self.d.lock:
            if getattr(self.d.monitor, 'goal_directed', False):
                self.d.retain_only(report_id, reason)
                return
            for context in tuple(self.d.monitor.running):
                if self.d.monitor.get(context).get('report_id') == report_id:
                    self.d.monitor.actions.invalidate(context, reason, revoke=False)

    def recovered(self, event, *, final=False):
        keep = set()
        for scenario in ('ra0', 'reboot'):
            current = self.events.get((event.channel, scenario))
            if current and current[0] == event.cycle:
                keep.add(current[1])
                if final:
                    self.update(current[1], lambda data: data.update(recovered=True))
                    self.end_pending_reads(current[1])
        return keep
