"""Compare draft property checks against saved baselines inside an admitted pretest."""
from dataclasses import dataclass, field
import sqlite3
import time

from line_check_assistant.network_ops import prepare_network_for_sample
from src.core.wireless_ip import adapters_ipv4
from src.models.ai_session_scope import dut_label
from src.models.property_consistency import defaults, simplify_rules, validate
from src.models.wifi_test_models import WifiEnvironmentError
from src.services.project_profile_store import active_project_duts, read_project_profile
from src.services.property_consistency_config import load_property_login, load_property_settings
from src.services.property_consistency_history import PropertyHistory
from src.services.property_consistency_query import query_with_login
from src.services.property_consistency_run import baseline_scope
from src.services.service_aging import _interface_binding
from src.services.test_item_pretest_service import PretestCancelled


@dataclass(frozen=True)
class PropertyCheck:
    item: dict
    scope: str = ''
    baseline: dict = field(default=None, repr=False)
    blocker: str = ''

    def problem(self):
        return f"「{self.item['label']}」{self.blocker}"


@dataclass(frozen=True)
class PropertyTarget:
    dut: dict
    checks: tuple

    def blockers(self):
        return tuple(check.problem() for check in self.checks if check.blocker)


def draft_property_items(payload):
    if payload is None:
        return ()
    settings = dict(defaults(include_templates=False), **payload)
    return tuple(item for item in simplify_rules(validate(settings))['items'] if item['enabled'])


def resolve_property_checks(project, directory, channels, items):
    """Pair the draft checks with the project's saved DUT identities and baseline batches."""
    if not items:
        return {}
    profile = read_project_profile(directory)
    duts = active_project_duts(profile, directory) if profile else ()
    saved_items = {item['id']: item for item in load_property_settings(directory, current_rules=True)['items']}
    history = PropertyHistory(project.identity.project_id, project.history)
    targets = {}
    for channel in channels:
        number = int(channel.section.rsplit('_', 1)[1])
        candidates = [dut for dut in duts if dut['channel'] == number]
        if len(candidates) != 1:
            targets[channel.section] = PropertyTarget({'label': dut_label(number)}, tuple(
                PropertyCheck(item, blocker='缺少唯一的已保存 DUT 通道映射') for item in items))
            continue
        dut = candidates[0]
        checks = tuple(_resolve_check(history, dut, channel, item, saved_items.get(item['id']))
                       for item in items if not item['dut_ids'] or dut['dut_id'] in item['dut_ids'])
        if checks:
            targets[channel.section] = PropertyTarget(dut, checks)
    return targets


def _resolve_check(history, dut, channel, item, saved):
    scope = baseline_scope(history.project_id, dut, item, channel)
    batch = item['history_run']
    if not batch or not saved or batch != saved['history_run']:
        return PropertyCheck(item, scope, blocker='缺少已确认并保存的基准')
    try:
        capture = history.protected_capture(batch, dut, item, scope)
    except (OSError, ValueError, sqlite3.Error):
        return PropertyCheck(item, scope, blocker='无法读取已保存的基准')
    if capture is None:
        return PropertyCheck(item, scope, blocker='缺少有效基准')
    return PropertyCheck(item, scope, capture[0])


def require_property_baselines(targets):
    problems = [f"{target.dut['label']} · {problem}" for target in targets.values() for problem in target.blockers()]
    if problems:
        raise ValueError('属性检测基准未就绪，请核对 DUT 映射或获取并保存基准：' + '；'.join(problems))


def saved_property_login(directory):
    settings = load_property_settings(directory, current_rules=True)
    # The draft decides which items run. The saved settings supply only the login and timeout.
    return settings, load_property_login(directory, dict(settings, enabled=True))


@dataclass
class PropertyPretestResult:
    total: int
    passed: int = 0
    failed: int = 0

    @property
    def unexecuted(self):
        return self.total - self.passed - self.failed

    def summary(self):
        return f'属性检测 {self.total} 项，通过 {self.passed}，失败 {self.failed}，未完成 {self.unexecuted}。'


QUERY_FAILURES = {
    'connection_failed': '连接失败',
    'protocol_error': '登录或协议响应异常',
    'timeout': '查询超时',
    'field_missing': '设备未返回字段',
    'telnet_login_failed': 'Telnet 登录失败',
    'telnet_permission_denied': 'Telnet 查询权限不足',
    'telnet_service_missing': 'DUT 缺少属性查询服务',
    'telnet_command_failed': 'Telnet 只读查询失败',
}


def run_property_checks(channels, targets, login, aliases, cancel, emit):
    result = PropertyPretestResult(sum(len(target.checks) for target in targets.values()))
    if not targets:
        return result
    settings, telnet = login

    def sleep(seconds):
        if cancel.wait(seconds):
            raise PretestCancelled()

    for channel in channels:
        if cancel.is_set():
            break
        target = targets.get(channel.section)
        if target is None:
            continue

        def log(message, tag=''):
            emit(f"[预备测试][属性检测][{target.dut['label']}] {message}", tag,
                 channel=target.dut['channel'], dut_id=target.dut['dut_id'], step='property_consistency')

        try:
            values, reason = _read_properties(channel, target, settings, telnet, aliases, cancel, log, sleep)
        except PretestCancelled:
            break
        for check in target.checks:
            if cancel.is_set():
                log('已停止，剩余属性未完成校验', 'warning')
                break
            item = check.item
            failure = reason
            if item['template'] == 'wifi_bssid' and item['selector'].startswith('6G/'):
                failure = '当前不支持该 Wi-Fi 查询'
            elif item['id'] in values:
                try:
                    matched = PropertyHistory.compare_capture(check.baseline, values[item['id']], item, check.scope)
                    failure = '' if matched else '与已保存基准不一致'
                except (TypeError, ValueError):
                    failure = '设备返回的属性值无效'
            if failure:
                result.failed += 1
                log(f"「{item['label']}」失败：{failure}", 'error')
            else:
                result.passed += 1
                log(f"「{item['label']}」通过：与已保存基准一致", 'success')
    emit('[预备测试] ' + result.summary(), 'error' if result.failed else 'warning' if result.unexecuted else 'success')
    return result


def _read_properties(channel, target, settings, telnet, aliases, cancel, log, sleep):
    items = [check.item for check in target.checks
             if not (check.item['template'] == 'wifi_bssid' and check.item['selector'].startswith('6G/'))]
    if not items:
        return {}, '查询未支持'
    try:
        sleep(0)
        log('准备网络')
        net = prepare_network_for_sample(channel.adapter_alias, channel.network_card_ip, channel.subnet_mask,
                                         on_output=log, sleep_fn=sleep, reuse_if_ready=True)
        if not net.ok:
            return {}, '网络准备失败'
        sleep(0)
        binding = _interface_binding(target.dut, channel, adapters_ipv4())
        guid = aliases.get(binding['name'].casefold(), '').strip('{}').casefold()
        if binding['guid'] != guid:
            return {}, '网卡身份与确认时不一致'
        log('开始只读查询')
        deadline = time.monotonic() + settings['timeout_seconds']
        values, reason, _ = query_with_login(settings, telnet, binding, items, deadline, cancel.is_set, log)
        if not cancel.is_set() and _interface_binding(target.dut, channel, adapters_ipv4()) != binding:
            return {}, '查询期间网卡绑定发生变化'
    except (OSError, RuntimeError, ValueError, WifiEnvironmentError):
        return {}, '网络准备或属性查询异常，无法核实结果'
    return values, QUERY_FAILURES.get(reason, '设备未返回可校验的结果')
