from __future__ import annotations

from dataclasses import replace
import re
import threading
import time
from typing import Callable, Iterable, Optional, Sequence, Type

from src.core.zte_c300_onu import ZteC300OnuDriver
from src.core.zte_c600_onu import MAX_ONU_ID as C600_MAX_ONU_ID
from src.core.zte_c600_onu import ZteC600OnuDriver
from src.core.zte_olt_registered_query import RegisteredOnuQuerySession
from src.core.zte_olt_telnet import (
    CLI_ERROR_RE,
    OltCommandError,
    OltTelnetError,
    OperationCancelled,
    ZteOltTelnetSession,
)
from src.models.onu_registration_models import (
    C300CleanupCandidate,
    OLT_FAMILY_C300,
    OLT_FAMILY_C600,
    OltConnection,
    OnuCommandPlan,
    OnuDiscoveryScope,
    OnuOperationResult,
    OnuProvisionRequest,
    RegisteredOnu,
)
from src.services.onu_command_edit_service import OnuCommandEditService


DRIVER_TYPES = {
    OLT_FAMILY_C300: ZteC300OnuDriver,
    OLT_FAMILY_C600: ZteC600OnuDriver,
}


def driver_for_family(family: str):
    try:
        return DRIVER_TYPES[family]()
    except KeyError as exc:
        raise ValueError(f"不支持的 OLT 型号：{family}") from exc


def _preview_id_occupant(driver, session, request, number):
    pon = request.onu.pon_interface
    command = f"show gpon onu baseinfo {pon} {number}"
    output = session.execute(command, timeout=30, fail_on_cli_error=False)
    identities = driver.parse_baseinfo(output)
    expected = f"{pon.casefold().replace('olt', 'onu')}:{number}"
    if len(identities) == 1 and identities[0]['interface'].casefold() == expected and not CLI_ERROR_RE.search(output):
        return identities[0]
    # A known empty-record response must stand alone apart from the echo and prompt.
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    replies = [line for line in lines if line != command and not line.endswith(("#" + command, ">" + command)) and not re.fullmatch(r"[^\s#>]+[#>]", line)]
    if len(replies) == 1 and driver.deleted_if_baseinfo_empty(replies[0]) and re.fullmatch(
            r"(?:%(?:Error|Code)\s+[\w-]+\s*:\s*)?(?:ONU data is null|No related information to show)\.?",
            replies[0], re.I):
        return None
    detail = " ".join(replies)[-240:] or "空回显"
    raise ValueError(f"{pon} / {request.onu.serial_number}：无法确认 ONU ID {number} 是否空闲，OLT 回显：{detail}")


class OnuRegistrationService:
    def __init__(
        self,
        logger: Optional[Callable[[str], None]] = None,
        session_type: Type[ZteOltTelnetSession] = ZteOltTelnetSession,
        readiness_timeout: float = 60.0,
        readiness_interval: float = 3.0,
    ) -> None:
        self.logger = logger or (lambda _message: None)
        self.session_type = session_type
        self.readiness_timeout = max(0.0, readiness_timeout)
        self.readiness_interval = max(0.1, readiness_interval)

    def _log(self, family: str, message: str) -> None:
        self.logger(f"[ONU注册][{family}] {message}")

    def resolve_preview_ids(self, connection, requests, starting_id, cancel_event):
        """Resolve explicit and automatic IDs in one read-only OLT session."""
        if not requests:
            raise ValueError("请先选择要注册的 ONU")
        family = requests[0].family
        driver = driver_for_family(family)
        reserved = {(r.onu.pon_interface.casefold(), r.onu_id) for r in requests if r.onu_id is not None}
        if len(reserved) != sum(request.onu_id is not None for request in requests):
            raise ValueError("同一 PON 内的手填 ONU ID 重复")
        next_id = {}
        resolved = []

        def check_stop():
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelled("已停止查询 ONU ID")

        for request in requests:
            candidate = replace(request, onu_id=starting_id) if request.onu_id is None else request
            errors = driver.validate_request(candidate)
            if family == OLT_FAMILY_C300 and candidate.onu.onu_interface.split(":")[0].casefold() != (
                    candidate.onu.pon_interface.casefold().replace("gpon-olt_", "gpon-onu_")):
                errors.append("C300 ONU 接口与所选 PON 不一致")
            if errors:
                raise ValueError(f"{request.onu.pon_interface} / {request.onu.serial_number}：" + "；".join(errors))
        check_stop()
        self._log(family, "开始只读核对注册预览的 ONU ID")
        session_type = RegisteredOnuQuerySession if self.session_type is ZteOltTelnetSession else self.session_type
        try:
            with session_type(connection, logger=lambda line: self._log(family, line), cancel_event=cancel_event) as session:
                for request in requests:
                    pon = request.onu.pon_interface
                    key = pon.casefold()
                    serial = request.onu.serial_number
                    auto = request.onu_id is None
                    number = next_id.get(key, starting_id) if auto else request.onu_id
                    while True:
                        check_stop()
                        if auto and family == OLT_FAMILY_C600 and number > C600_MAX_ONU_ID:
                            raise ValueError(f"{pon} / {serial}：从起始 ONU ID {starting_id} 到 {C600_MAX_ONU_ID} 已无可分配空号")
                        if auto and (key, number) in reserved:
                            number += 1
                            continue
                        item = _preview_id_occupant(driver, session, request, number)
                        check_stop()
                        if item:
                            occupied = f"{pon} / ONU ID {number} 已存在：type {item['type']} sn {item['serial_number']}"
                            if not auto:
                                raise ValueError(f"{serial} 手填编号冲突，{occupied}")
                            self._log(family, "自动分配跳过 " + occupied)
                            number += 1
                            continue
                        break
                    if auto:
                        next_id[key] = number + 1
                    resolved.append(replace(request, onu_id=number))
                    self._log(family, f"预览编号：{serial} · {pon} · ONU ID {number}")
            check_stop()
        except Exception as error:
            self._log(family, f"预览查号未完成：{error}")
            raise
        return tuple(resolved)

    def test_connection(
        self,
        family: str,
        connection: OltConnection,
        cancel_event: Optional[threading.Event] = None,
    ) -> OnuOperationResult:
        try:
            driver_for_family(family)
            self._log(family, "开始 OLT 登录测试")
            with self.session_type(connection, logger=lambda text: self._log(family, text), cancel_event=cancel_event):
                pass
            self._log(family, "OLT 登录测试成功")
            return OnuOperationResult(True, "OLT Telnet 登录成功")
        except OperationCancelled as exc:
            self._log(family, str(exc))
            return OnuOperationResult(False, str(exc))
        except Exception as exc:
            self._log(family, f"OLT 登录测试失败：{exc}")
            return OnuOperationResult(False, f"OLT 登录失败：{exc}")

    def query_unregistered(
        self,
        family: str,
        connection: OltConnection,
        scope: Optional[OnuDiscoveryScope] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> OnuOperationResult:
        driver = driver_for_family(family)
        query_scope = scope or OnuDiscoveryScope()
        scope_errors = query_scope.validate()
        if scope_errors:
            message = "；".join(scope_errors)
            self._log(family, message)
            return OnuOperationResult(False, message)
        try:
            command = driver.build_discovery_command(query_scope)
            self._log(family, "开始查询未注册 ONU")
            with self.session_type(
                connection,
                logger=lambda text: self._log(family, text),
                cancel_event=cancel_event,
            ) as session:
                if family == OLT_FAMILY_C300:
                    session.execute("terminal length 0")
                output = session.execute(command, timeout=30)
            onus = tuple(driver.parse_discovery(output))
            if family == OLT_FAMILY_C300 and scope is not None and not query_scope.is_all_olt:
                target_pon = f"gpon-olt_{query_scope.shelf}/{query_scope.slot}/{query_scope.pon}"
                onus = tuple(item for item in onus if item.pon_interface.lower() == target_pon.lower())
                self._log(family, f"全局查询完成，已按目标 PON {target_pon} 筛选")
            message = f"查询到 {len(onus)} 个未注册 ONU" if onus else "未查询到未注册 ONU"
            self._log(family, message)
            return OnuOperationResult(True, message, output=output, onus=onus, commands=(command,))
        except OperationCancelled as exc:
            self._log(family, str(exc))
            return OnuOperationResult(False, str(exc))
        except Exception as exc:
            self._log(family, f"查询失败：{exc}")
            return OnuOperationResult(False, f"查询未注册 ONU 失败：{exc}")

    def query_templates(
        self,
        family: str,
        connection: OltConnection,
        kind: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> OnuOperationResult:
        driver = driver_for_family(family)
        try:
            kinds = ("onu_type", "dba") if kind == "both" else (kind,)
            commands = tuple(driver.build_template_query_command(item) for item in kinds)
            outputs, templates, messages = [], [], []
            with self.session_type(
                connection,
                logger=lambda text: self._log(family, text),
                cancel_event=cancel_event,
            ) as session:
                session.execute("terminal length 0")
                for item, command in zip(kinds, commands):
                    if cancel_event is not None and cancel_event.is_set():
                        raise OperationCancelled("模板查询已停止")
                    kind_name = "ONU 类型模板" if item == "onu_type" else "DBA 带宽模板"
                    self._log(family, f"开始查询{kind_name}")
                    output = session.execute(command, timeout=30)
                    rows = tuple(driver.parse_templates(item, output))
                    outputs.append(output)
                    templates.extend(rows)
                    message = f"查询到 {len(rows)} 个{kind_name}" if rows else f"未查询到{kind_name}"
                    self._log(family, message)
                    messages.append(message)
            return OnuOperationResult(True, "；".join(messages), output="\n".join(outputs),
                                      templates=tuple(templates), commands=commands)
        except OperationCancelled as exc:
            self._log(family, str(exc))
            return OnuOperationResult(False, str(exc))
        except Exception as exc:
            self._log(family, f"模板查询失败：{exc}")
            return OnuOperationResult(False, f"模板查询失败：{exc}")

    def build_preview(self, requests: Iterable[OnuProvisionRequest]) -> tuple[str, ...]:
        preview: list[str] = []
        for request in requests:
            driver = driver_for_family(request.family)
            errors = driver.validate_request(request)
            if errors:
                raise ValueError("；".join(errors))
            preview.extend(driver.build_provision_commands(request))
        return tuple(preview)

    def query_c300_cleanup_candidates(
        self,
        connection: OltConnection,
        request: OnuProvisionRequest,
        cancel_event: Optional[threading.Event] = None,
    ) -> OnuOperationResult:
        driver = ZteC300OnuDriver()
        errors = driver.validate_request(request)
        if errors:
            return OnuOperationResult(False, "；".join(errors))
        commands = ["terminal length 0", "show gpon onu state"]
        outputs: list[str] = []
        try:
            self._log(OLT_FAMILY_C300, "查询目标 PON 的离线 ONU 清理候选")
            with self.session_type(
                connection,
                logger=lambda text: self._log(OLT_FAMILY_C300, text),
                cancel_event=cancel_event,
            ) as session:
                outputs = session.execute_many(commands, timeout=30)
                candidates = driver.cleanup_candidates(request, outputs[1])
                enriched = []
                for candidate in candidates:
                    command = (
                        f"show gpon onu baseinfo {candidate.pon_interface} {candidate.onu_id}"
                    )
                    output = session.execute(command, timeout=20, fail_on_cli_error=False)
                    commands.append(command)
                    outputs.append(output)
                    enriched.append(driver.with_cleanup_identity(candidate, output))
            message = (
                f"查询到 {len(enriched)} 个同 PON 离线候选，请明确选择一台"
                if enriched
                else "目标 PON 未查询到可选的离线 ONU；不会执行删除"
            )
            self._log(OLT_FAMILY_C300, message)
            return OnuOperationResult(
                True,
                message,
                output="\n\n".join(outputs),
                cleanup_candidates=tuple(enriched),
                commands=tuple(commands),
            )
        except OperationCancelled as exc:
            return OnuOperationResult(False, str(exc), output="\n\n".join(outputs), commands=tuple(commands))
        except Exception as exc:
            self._log(OLT_FAMILY_C300, f"离线候选查询失败：{exc}")
            return OnuOperationResult(
                False,
                f"C300 离线候选查询失败：{exc}",
                output="\n\n".join(outputs),
                commands=tuple(commands),
            )

    @staticmethod
    def _execute_precheck(session, driver, commands: Iterable[str]) -> list[str]:
        outputs: list[str] = []
        allow_error = getattr(driver, "precheck_allows_cli_error", lambda _command: False)
        for command in commands:
            outputs.append(
                session.execute(
                    command,
                    timeout=30,
                    fail_on_cli_error=not allow_error(command),
                )
            )
        return outputs

    @staticmethod
    def _target_label(request: OnuProvisionRequest) -> str:
        number = request.onu_id if request.onu_id is not None else request.onu.suggested_onu_id
        if number is None:
            return f"{request.onu.serial_number} · {request.onu.onu_interface}"
        return f"{request.onu.serial_number} · {request.onu.pon_interface} · ONU ID {number}"

    def _wait_until_ready(
        self,
        family: str,
        driver,
        items: Sequence[OnuProvisionRequest],
        session,
        cancel_event: threading.Event,
        commands: list[str],
        outputs: list[str],
    ) -> dict[int, Optional[str]]:
        """按预览下标保留未上线目标的最后状态，避免跨 PON 的相同 ID 相互覆盖。"""
        deadline = time.monotonic() + self.readiness_timeout
        queries = [driver.build_readiness_command(item) for item in items]
        pending: dict[int, Optional[str]] = dict.fromkeys(range(len(items)))
        batch = len(items) > 1
        attempt = 0
        while pending:
            attempt += 1
            for index in tuple(pending):
                if cancel_event.is_set():
                    raise OperationCancelled("操作已停止")
                timeout = 30.0
                # 计入同一轮中前面目标的查询耗时。零等待模式仍查一轮。
                if batch and self.readiness_timeout > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return pending
                    timeout = min(timeout, remaining)
                command = queries[index]
                output = session.execute(command, timeout=timeout, fail_on_cli_error=False)
                commands.append(command)
                outputs.append(output)
                if CLI_ERROR_RE.search(output) and not any(
                    marker in output.lower()
                    for marker in ("onu data is null", "no related information to show")
                ):
                    raise OltCommandError(command, output)
                request = items[index]
                ready, state = driver.readiness_state(request, output)
                self._log(family, f"ONU 上线检查第 {attempt} 次：{self._target_label(request)} {state}")
                if ready:
                    del pending[index]
                else:
                    pending[index] = state
            if not pending:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if cancel_event.wait(min(self.readiness_interval, remaining)):
                raise OperationCancelled("操作已停止")
        return pending

    @staticmethod
    def _verify_target(driver, request, session, stop, commands, outputs) -> list[str]:
        start = len(outputs)
        for command in driver.build_verify_commands(request):
            if stop.is_set():
                raise OperationCancelled("操作已停止")
            commands.append(command)
            try:
                outputs.append(session.execute(command, timeout=35))
            except OltCommandError as exc:
                outputs.append(exc.output)
                return [str(exc)]
        return driver.validate_verification(request, outputs[start:])

    def register(
        self,
        connection: OltConnection,
        requests: Iterable[OnuProvisionRequest],
        c300_cleanup_candidate: Optional[C300CleanupCandidate] = None,
        cancel_event: Optional[threading.Event] = None,
        *,
        command_plans: Optional[Sequence[OnuCommandPlan]] = None,
    ) -> OnuOperationResult:
        items = tuple(requests)
        if not items:
            return OnuOperationResult(False, "未选择要注册的 ONU")
        families = {item.family for item in items}
        if len(families) != 1:
            return OnuOperationResult(False, "一次操作不能混合 C300 和 C600 ONU")
        family = next(iter(families))
        if len(items) > 1 and c300_cleanup_candidate is not None:
            return OnuOperationResult(
                False, "批量注册不允许 C300 离线 ONU 清理重试，请改为单台处理"
            )
        driver = driver_for_family(family)
        all_commands: list[str] = []
        all_outputs: list[str] = []
        stop = cancel_event or threading.Event()
        session = self.session_type(
            connection,
            logger=lambda text: self._log(family, text),
            cancel_event=stop,
        )
        try:
            plans = tuple(command_plans) if command_plans is not None else None
            if plans is not None:
                if len(plans) != len(items):
                    raise ValueError("待下发命令计划数量与目标 ONU 数量不一致")
                validated_plans: list[OnuCommandPlan] = []
                editor = OnuCommandEditService()
                for request, plan in zip(items, plans):
                    if not isinstance(plan, OnuCommandPlan):
                        raise ValueError("待下发命令计划类型无效")
                    if (
                        plan.request.family != request.family
                        or plan.request.onu != request.onu
                        or plan.request.onu_id != request.onu_id
                    ):
                        raise ValueError("待下发命令计划目标与所选 ONU 不一致")
                    validated = editor.prepare(request, "\n".join(plan.commands))
                    if validated.request != plan.request or validated.commands != plan.commands:
                        raise ValueError("待下发命令与业务参数不一致，请重新生成命令预览")
                    validated_plans.append(validated)
                plans = tuple(validated_plans)
                items = tuple(plan.request for plan in plans)
            seen_serials: set[str] = set()
            seen_pon_ids: set[tuple[str, int]] = set()
            for request in items:
                errors = driver.validate_request(request)
                if errors:
                    raise ValueError("；".join(errors))
                serial = request.onu.serial_number.strip().upper()
                target_key = (request.onu.pon_interface.lower(), int(request.onu_id or 0))
                if serial in seen_serials:
                    raise ValueError(f"批量目标 SN 重复：{serial}")
                if target_key in seen_pon_ids:
                    raise ValueError(
                        f"批量目标 ONU ID 重复：{request.onu.pon_interface} / {request.onu_id}"
                    )
                seen_serials.add(serial)
                seen_pon_ids.add(target_key)
            session.connect()

            # 全部目标先完成只读预检，任一冲突时还没有下发配置命令。
            for index, request in enumerate(items, 1):
                target = request.onu.onu_interface or request.onu.pon_interface
                self._log(family, f"阶段 1/3：下发前检查 {index}/{len(items)} {target}")
                precheck_commands = driver.build_precheck_commands(request)
                precheck_outputs = self._execute_precheck(session, driver, precheck_commands)
                all_commands.extend(precheck_commands)
                all_outputs.extend(precheck_outputs)
                precheck_errors = driver.validate_precheck(request, precheck_outputs)
                if precheck_errors:
                    self._log(family, "注册预检未通过：" + "；".join(precheck_errors))
                    return OnuOperationResult(False, "注册预检未通过，请重新生成命令预览：" + "；".join(precheck_errors),
                                              commands=tuple(all_commands), output="\n\n".join(all_outputs),
                                              error_kind="precheck")

            # 所有配置按确认顺序连续下发，任何一台失败都不再启动后续配置。
            for index, request in enumerate(items, 1):
                if stop.is_set():
                    raise OperationCancelled("操作已停止")
                target = self._target_label(request)
                plan = plans[index - 1] if plans is not None else None
                provision_commands = (
                    plan.commands if plan is not None else driver.build_provision_commands(request)
                )
                self._log(family, f"阶段 2/3：注册与业务配置 {index}/{len(items)} {target}")
                if family == OLT_FAMILY_C600:
                    for item in request.services:
                        if item.vlan != item.effective_network_vlan:
                            self._log(
                                family,
                                f"VLAN 转换业务 {item.service_id}：ONU侧 VLAN{item.vlan} ↔ "
                                f"网络侧 VLAN{item.effective_network_vlan}，待下发并回读验证",
                            )
                            if item.effective_network_vlan == 600:
                                self._log(family, f"组播转换：目标 VPort 3 下发 mvlan-translate 600 to {item.vlan}；ONU MVLAN {item.vlan}，OLT MVLAN 600")
                self._log(
                    family,
                    f"待下发命令：{'已编辑' if plan is not None and plan.edited else '生成命令'}，"
                    f"实际 {len(provision_commands)} 条",
                )
                try:
                    provision_outputs = session.execute_many(provision_commands, timeout=25)
                except OltCommandError:
                    if family != OLT_FAMILY_C300 or c300_cleanup_candidate is None:
                        raise
                    self._log(
                        family,
                        "C300 配置失败，已授权重新确认并只删除指定离线 ONU："
                        f"{c300_cleanup_candidate.onu_interface}",
                    )
                    session.best_effort_end()
                    session.execute("terminal length 0")
                    state_output = session.execute("show gpon onu state", timeout=30)
                    identity_command = (
                        f"show gpon onu baseinfo {c300_cleanup_candidate.pon_interface} "
                        f"{c300_cleanup_candidate.onu_id}"
                    )
                    identity_output = session.execute(
                        identity_command,
                        timeout=20,
                        fail_on_cli_error=False,
                    )
                    all_commands.extend(
                        ["terminal length 0", "show gpon onu state", identity_command]
                    )
                    all_outputs.extend([state_output, identity_output])
                    identities = driver.parse_baseinfo(identity_output)
                    current_identity = identities[0] if identities else None
                    if (
                        not c300_cleanup_candidate.serial_number
                        or current_identity is None
                        or current_identity["interface"].lower()
                        != c300_cleanup_candidate.onu_interface.lower()
                        or current_identity["serial_number"].upper()
                        != c300_cleanup_candidate.serial_number.upper()
                    ):
                        raise RuntimeError(
                            "指定 C300 离线 ONU 的 SN 已变化或无法确认，拒绝删除和重试"
                        )
                    cleanup_commands = driver.build_cleanup_commands(
                        request,
                        state_output,
                        c300_cleanup_candidate.onu_interface,
                    )
                    if not cleanup_commands:
                        raise RuntimeError(
                            "指定 C300 ONU 已不在目标 PON 离线候选中，拒绝删除和重试"
                        )
                    cleanup_outputs = session.execute_many(cleanup_commands, timeout=25)
                    all_commands.extend(cleanup_commands)
                    all_outputs.extend(cleanup_outputs)
                    self._log(family, "C300 离线 ONU 删除完成，重新执行原注册命令")
                    provision_outputs = session.execute_many(provision_commands, timeout=25)
                all_commands.extend(provision_commands)
                all_outputs.extend(provision_outputs)

                self._log(family, f"配置下发完成 {index}/{len(items)} {target}")

            batch = len(items) > 1
            self._log(
                family,
                f"阶段 3/3：{len(items)} 台配置已下发，等待 ONU 上线并执行只读验证"
                f"（上线等待共 {self.readiness_timeout:.0f} 秒）",
            )
            pending = self._wait_until_ready(family, driver, items, session, stop, all_commands, all_outputs)
            if pending and not batch:
                raise RuntimeError(f"配置已下发，但 ONU 未在 {self.readiness_timeout:.0f} 秒内上线：{pending[0]}")

            failed = 0
            unchecked = 0
            for index, request in enumerate(items):
                if stop.is_set():
                    raise OperationCancelled("操作已停止")
                target = self._target_label(request)
                if index in pending:
                    if pending[index] is None:
                        unchecked += 1
                        self._log(family, f"上线检查超时，未查询该目标，跳过回读：{target}")
                    else:
                        self._log(family, f"超时未上线，跳过回读：{target}，最后状态：{pending[index]}")
                    continue
                self._log(family, f"只读验证 {index + 1}/{len(items)} {target}")
                verify_errors = self._verify_target(driver, request, session, stop, all_commands, all_outputs)
                if verify_errors:
                    reason = "；".join(verify_errors)
                    if not batch:
                        raise RuntimeError(reason)
                    failed += 1
                    self._log(family, f"回读失败：{target}，{reason}")
                    continue
                if family == OLT_FAMILY_C600:
                    for item in request.services:
                        if item.vlan != item.effective_network_vlan:
                            self._log(family, f"VLAN 转换回读成功：业务 {item.service_id}，ONU侧 VLAN{item.vlan} ↔ 网络侧 VLAN{item.effective_network_vlan}")
                self._log(family, f"ONU 注册与验证成功：{target}")
            if stop.is_set():
                raise OperationCancelled("操作已停止")
            if batch:
                verified = len(items) - len(pending) - failed
                missing = f"，未查询 {unchecked} 台" if unchecked else ""
                message = (
                    f"{family} 批量注册结果：配置下发成功 {len(items)} 台，验证成功 {verified} 台，"
                    f"回读失败 {failed} 台，超时未上线 {len(pending) - unchecked} 台{missing}（未执行 write）"
                )
                self._log(family, message)
            else:
                message = f"已完成 {len(items)} 个 {family} ONU 注册配置和只读验证（未执行 write）"
            return OnuOperationResult(
                not pending and not failed,
                message,
                output="\n\n".join(all_outputs),
                commands=tuple(all_commands),
            )
        except OperationCancelled as exc:
            session.best_effort_end()
            self._log(family, str(exc))
            return OnuOperationResult(False, str(exc), output="\n\n".join(all_outputs), commands=tuple(all_commands))
        except Exception as exc:
            session.best_effort_end()
            self._log(family, f"注册失败：{exc}")
            return OnuOperationResult(
                False,
                f"ONU 注册失败：{exc}",
                output="\n\n".join(all_outputs),
                commands=tuple(all_commands),
            )
        finally:
            session.close()

    def save_configuration(
        self,
        family: str,
        connection: OltConnection,
        cancel_event: Optional[threading.Event] = None,
    ) -> OnuOperationResult:
        driver = driver_for_family(family)
        if not driver.supports_write:
            return OnuOperationResult(False, f"{family} 路径不提供自动 write，请由操作员现场决定")
        try:
            self._log(family, "开始执行独立 write 保存")
            with self.session_type(
                connection,
                logger=lambda text: self._log(family, text),
                cancel_event=cancel_event,
            ) as session:
                # save_configuration 使用全新 exec 会话，登录后已位于 ZXAN#，无需发送
                # 在该模式下会被 C600 拒绝的 end。C600 write 实机保存会持续输出进度点，
                # 30 秒不足以等到最终提示符，预留 120 秒等待完整结果。
                output = session.execute("write", timeout=120)
            self._log(family, "OLT 最新配置已写入启动配置")
            return OnuOperationResult(True, "OLT 最新配置已写入启动配置", output=output, commands=("write",))
        except OperationCancelled as exc:
            self._log(family, str(exc))
            return OnuOperationResult(False, str(exc))
        except Exception as exc:
            self._log(family, f"保存失败：{exc}")
            return OnuOperationResult(False, f"OLT 配置保存失败：{exc}")

    def query_registered_candidates(
        self,
        family: str,
        connection: OltConnection,
        pon_interface: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> OnuOperationResult:
        """只读查询目标 PON 口下已注册 ONU（不区分状态）。"""
        driver = driver_for_family(family)
        commands: list[str] = []
        outputs: list[str] = []
        started_at = time.monotonic()

        def check_cancelled() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelled("操作已停止")

        try:
            check_cancelled()
            self._log(family, f"开始查询目标 PON 口已注册 ONU：{pon_interface}")
            query_session_type = (
                RegisteredOnuQuerySession
                if self.session_type is ZteOltTelnetSession else self.session_type
            )
            with query_session_type(
                connection,
                logger=lambda text: self._log(family, text),
                cancel_event=cancel_event,
            ) as session:
                def execute(command: str, timeout: float = 30, *, fail_on_cli_error: bool = True) -> str:
                    check_cancelled()
                    commands.append(command)
                    try:
                        output = session.execute(
                            command, timeout=timeout, fail_on_cli_error=fail_on_cli_error
                        )
                    except OltCommandError as exc:
                        outputs.append(exc.output)
                        raise
                    outputs.append(output)
                    check_cancelled()
                    return output

                if family == OLT_FAMILY_C300:
                    execute("terminal length 0", timeout=20)
                    query_command = driver.build_registered_query_command(pon_interface)
                    state_output = execute(query_command)
                    candidates = driver.parse_registered_candidates(pon_interface, state_output)
                    identities = {}
                    if candidates:
                        identity_command = driver.build_registered_baseinfo_query_command(pon_interface)
                        try:
                            identity_output = execute(identity_command)
                        except OltCommandError:
                            self._log(family, "批量身份查询被 OLT 拒绝，回退逐台只读查询")
                        else:
                            identities = driver.parse_registered_baseinfo(pon_interface, identity_output)
                        missing = sum(
                            candidate.onu_interface.lower() not in identities for candidate in candidates
                        )
                        if missing:
                            self._log(family, f"批量身份信息缺少 {missing} 项，逐台补查 SN 和类型模板")
                    enriched: list[RegisteredOnu] = []
                    for candidate in candidates:
                        check_cancelled()
                        interface = candidate.onu_interface.lower()
                        item = identities.get(interface)
                        if item is None:
                            identity_command = driver.build_delete_identity_command(candidate)
                            identity_output = execute(
                                identity_command, timeout=20, fail_on_cli_error=False
                            )
                            item = driver.parse_registered_baseinfo(pon_interface, identity_output).get(interface)
                        enriched.append(
                            RegisteredOnu(
                                family=candidate.family,
                                pon_interface=candidate.pon_interface,
                                onu_interface=candidate.onu_interface,
                                onu_id=candidate.onu_id,
                                state=candidate.state,
                                serial_number=item["serial_number"] if item else "",
                                onu_type=item["type"] if item else "",
                            )
                        )
                else:
                    query_command = driver.build_registered_query_command(pon_interface)
                    config_output = execute(query_command)
                    location = pon_interface.split("-", 1)[1]
                    definitions = driver.parse_registered_onu_defs(config_output)
                    states = {}
                    if definitions:
                        state_command = driver.build_registered_state_query_command(pon_interface)
                        try:
                            state_output = execute(state_command)
                        except OltCommandError:
                            self._log(family, "批量状态查询被 OLT 拒绝，回退逐台只读查询")
                        else:
                            states = driver.parse_registered_states(pon_interface, state_output)
                        missing = sum(onu_id not in states for onu_id, _type, _sn in definitions)
                        if missing:
                            self._log(family, f"批量状态信息缺少 {missing} 项，逐台补查状态")
                    enriched = []
                    for onu_id, onu_type, serial_number in definitions:
                        check_cancelled()
                        state_label = states.get(onu_id)
                        if state_label is None:
                            state_command = driver.build_onu_state_command(pon_interface, onu_id)
                            state_output = execute(state_command, fail_on_cli_error=False)
                            state_label = driver.parse_registered_states(pon_interface, state_output).get(
                                onu_id, "未查询到状态"
                            )
                        enriched.append(
                            RegisteredOnu(
                                family=family,
                                pon_interface=pon_interface,
                                onu_interface=f"gpon_onu-{location}:{onu_id}",
                                onu_id=onu_id,
                                state=state_label,
                                serial_number=serial_number,
                                onu_type=onu_type,
                            )
                        )
            check_cancelled()
            message = (
                f"查询到 {len(enriched)} 个已注册 ONU，请勾选要删除的目标"
                if enriched
                else "目标 PON 口未查询到已注册 ONU"
            )
            self._log(family, message)
            self._log(
                family,
                f"已注册 ONU 查询完成：候选 {len(enriched)} 个，命令 {len(commands)} 条，"
                f"耗时 {time.monotonic() - started_at:.2f} 秒",
            )
            return OnuOperationResult(
                True,
                message,
                output="\n\n".join(outputs),
                registered_onus=tuple(enriched),
                commands=tuple(commands),
            )
        except OperationCancelled as exc:
            self._log(family, str(exc))
            return OnuOperationResult(False, str(exc), output="\n\n".join(outputs), commands=tuple(commands))
        except Exception as exc:
            self._log(family, f"已注册 ONU 查询失败：{exc}")
            return OnuOperationResult(
                False,
                f"已注册 ONU 查询失败：{exc}",
                output="\n\n".join(outputs),
                commands=tuple(commands),
            )

    def delete_registered_onu(
        self,
        family: str,
        connection: OltConnection,
        candidate: RegisteredOnu,
        cancel_event: Optional[threading.Event] = None,
    ) -> OnuOperationResult:
        """删除明确指定的一台已注册 ONU（任意状态）：删除前身份复核、只删这一台、删除后回读验证。"""
        driver = driver_for_family(family)
        if candidate.family != family:
            return OnuOperationResult(False, f"删除目标型号不匹配：{candidate.family} != {family}", error_kind="target")
        all_commands: list[str] = []
        all_outputs: list[str] = []
        session = self.session_type(
            connection,
            logger=lambda text: self._log(family, text),
            cancel_event=cancel_event,
        )
        deletion_attempted = False
        connected = False
        try:
            session.connect()
            connected = True
            if family == OLT_FAMILY_C300:
                terminal = session.execute("terminal length 0")
                all_commands.append("terminal length 0")
                all_outputs.append(terminal)
            self._log(family, f"删除前复核目标 ONU 身份：{candidate.onu_interface}")

            identity_command = driver.build_delete_identity_command(candidate)
            identity_output = session.execute(identity_command, timeout=20, fail_on_cli_error=False)
            all_commands.append(identity_command)
            all_outputs.append(identity_output)
            baseinfo = driver.parse_baseinfo(identity_output)
            current = baseinfo[0] if baseinfo else None
            if current is None:
                raise RuntimeError("删除前无法确认目标 ONU 身份，拒绝删除")
            if current["interface"].lower() != candidate.onu_interface.lower():
                raise RuntimeError("目标 ONU 接口已变化，拒绝删除")
            if candidate.serial_number and current["serial_number"].upper() != candidate.serial_number.upper():
                raise RuntimeError("目标 ONU SN 已变化，拒绝删除")

            self._log(family, f"删除目标 ONU：{candidate.onu_interface}（SN {current['serial_number']}）")
            delete_commands = driver.build_delete_commands(candidate)
            for command in delete_commands:
                if cancel_event is not None and cancel_event.is_set():
                    raise OperationCancelled("操作已停止")
                all_commands.append(command)
                if command.startswith("no onu "):
                    deletion_attempted = True
                all_outputs.append(session.execute(command, timeout=25))

            verify_command = driver.build_delete_identity_command(candidate)
            verify_output = session.execute(verify_command, timeout=20, fail_on_cli_error=False)
            all_commands.append(verify_command)
            all_outputs.append(verify_output)
            if not driver.deleted_if_baseinfo_empty(verify_output):
                raise RuntimeError("删除后回读仍能查询到该 ONU，删除可能未生效")

            self._log(family, f"ONU 删除与回读验证成功：{candidate.onu_interface}")
            return OnuOperationResult(
                True,
                f"已删除 {candidate.onu_interface} 并确认其重新回到未注册状态（未执行 write）",
                output="\n\n".join(all_outputs),
                commands=tuple(all_commands),
            )
        except OperationCancelled as exc:
            session.best_effort_end()
            self._log(family, str(exc))
            return OnuOperationResult(False, str(exc), output="\n\n".join(all_outputs), commands=tuple(all_commands),
                                      error_kind="cancelled", outcome_uncertain=deletion_attempted)
        except Exception as exc:
            session.best_effort_end()
            self._log(family, f"ONU 删除失败：{exc}")
            if isinstance(exc, OltCommandError):
                error_kind = "target"
            elif isinstance(exc, (OltTelnetError, OSError)) or not connected:
                error_kind = "transport"
            elif isinstance(exc, RuntimeError):
                error_kind = "target"
            else:
                error_kind = "unexpected"
            return OnuOperationResult(
                False,
                f"ONU 删除失败：{exc}",
                output="\n\n".join(all_outputs),
                commands=tuple(all_commands),
                error_kind=error_kind,
                outcome_uncertain=deletion_attempted,
            )
        finally:
            session.close()
