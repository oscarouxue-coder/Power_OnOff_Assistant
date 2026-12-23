"""Trusted session/permission bridge. Model arguments never carry identity or grants."""
from copy import deepcopy
from dataclasses import replace, asdict
import re

from src.models.ai_actions import ActionAssessment, action_fingerprint
from src.models.ai_permissions import ASK, FULL
from src.models.ai_session_scope import source_identity, business_source_identity
from src.models.capabilities import CapabilityAuthority, CapabilityError, fingerprint, object_schema


FAST_CAPABILITIES = {"start_firmware_upgrade": ("firmware.upgrade", ("升级", "固件", "firmware", "tftp")),
    "start_aging_test": ("aging.start", ("老化", "挂测", "开关机测试")),
    "start_test_pipeline": ("pipeline.start", ("全流程", "检查并执行")),
    "read_power_rounds": ("power.rounds.read", ("轮", "开关机", "挂测", "离线", "重试")),
    "power_on": ("power.on", ("上电", "开启电源")),
    "power_off": ("power.off", ("下电", "断电", "关闭电源")),
    "query_device_version": ("device.version", ("版本", "刷后")),
    "start_pretest": ("pretest.start", ("预备测试",)),
    "write_sample_parameters": ("parameters.write", ("写参", "写入参数", "写样机参数")),
    "query_registered_onus": ("onu.registered", ("已注册",)),
    "query_unregistered_onus": ("onu.unregistered", ("未注册",)),
    "register_onus": ("onu.register", ("注册onu", "onu注册", "注册光猫")),
    "delete_onus": ("onu.delete", ("删除onu", "删除已注册")),
    "query_wan": ("dut.wan.query", ("wan",)),
    "configure_wan": ("dut.wan.configure", ("wan",))}
CAPABILITY_TOOLS = frozenset(("list_capabilities", "describe_capability", "validate_capability",
    "execute_capability", "get_job_status", "get_job_result", "cancel_job")) | frozenset(FAST_CAPABILITIES)


def diagnostic_read_denial(access, channel):
    """Explain an already denied read; never grant access on a second check."""
    target = next((t for t in access.targets if t.channel == channel), None)
    if target is None:
        return f'DUT{channel:02d} 超出当前诊断授权范围，请核对聊天诊断授权中的样机。'
    reason = getattr(access, 'inactive_reason', None)
    return (reason and reason(target)) or '诊断授权或目标已变化，请重新核对聊天诊断授权。'


def capability_tools(service, text=""):
    identifier = dict(type="string", minLength=1)
    request = object_schema({"capability_id": identifier, "arguments": {"type": "object", "additionalProperties": True}},
                            ("capability_id", "arguments"))
    tools = [dict(name="list_capabilities", description="按模块/关键词查询当前已接入业务；常见任务可直接execute，不要求先查询。",
                  parameters=object_schema({"module": dict(type="string"), "query": dict(type="string")})),
             dict(name="describe_capability", description="按需读取能力参数；定义有版本缓存，不必每轮查询。",
                  parameters=object_schema({"capability_id": identifier}, ("capability_id",))),
             dict(name="validate_capability", description="仅在需要单独预检时调用；execute已自动校验。", parameters=request),
             dict(name="execute_capability", description="直接调用已注册业务；内部完成校验/授权/资源预检，长任务返回job_id。", parameters=request)]
    for name, description in (("get_job_status", "读取独立业务任务的状态及增量事件，不能以模型超时重启任务。"),
                              ("get_job_result", "读取原业务任务结果；查询不会重发操作。"),
                              ("cancel_job", "仅在用户明确要求停止业务时请求安全取消；停止对话不会取消业务。")):
        tools.append(dict(name=name, description=description,
                          parameters=object_schema({"job_id": identifier, "after_event": dict(type="integer", minimum=0)}, ("job_id",))))
    for name, (capability, words) in FAST_CAPABILITIES.items():
        if any(word in text.casefold() for word in words):
            try:
                tools.append(service.registry.tool_schema(capability, name))
            except CapabilityError:
                pass  # A module in the coverage matrix may not be installed yet.
    return tools


class AiCapabilityAdapter:
    def __init__(self, conversation, service):
        self.owner, self.service = conversation, service

    def authority(self, identifier, operation_id="query", approved=False):
        session = self.owner.store.chat(identifier)
        source = session.get("source") or {}
        kind = source.get("kind", "local")
        if kind in ("dingtalk", "feishu") and any(not source.get(k) for k in ("robot", "corp", "sender", "group")):
            raise CapabilityError("identity_required", "远程业务缺少经过入口校验的真实身份")
        targets = session.get("batch_targets") or ([session["target"]] if session.get("target") else [])
        permission = self.owner.permissions.status(identifier)
        if source.get("gateway_instance_id"):
            gateway = getattr(self.owner, "gateway", None)
            if gateway is None or not gateway.authorized_source(source, session):
                raise CapabilityError("relay_identity_required", "统一接入实例未验证当前来源及范围")
        direct = ''
        peer = None
        if source.get('gateway_instance_id') and getattr(self.owner, 'project_peer_enabled', False):
            if not self.owner.project_business_authorized(source, session):
                raise CapabilityError('project_forbidden', '项目对等来源或项目授权已变化')
            direct = self.service.project_context.identity.project_id
            peer = self.owner.gateway
        if (kind in ('dingtalk', 'feishu') and not source.get('gateway_instance_id')
                and getattr(self.owner, 'direct_authority', None)):
            if not self.owner.direct_authority(source):
                raise CapabilityError('project_forbidden', '直连平台身份或项目范围已变化')
            direct = self.service.project_context.identity.project_id
        if direct:
            resolver = getattr(peer, 'member_permission', None) if peer else getattr(self.owner, 'direct_business_permission', None)
            if resolver:
                permission = resolver(source, session.get('platform_conversation_id', '')) or permission
        return CapabilityAuthority(fingerprint(business_source_identity(source)), identifier, operation_id,
            tuple(int(t["channel"]) for t in targets), kind, permission["mode"], permission.get("grant_id", ""), approved,
            tuple((int(t["channel"]), t["bind_ip"], t["host"], int(t.get("telnet_port", 23))) for t in targets),
            remote_project_id=direct, peer_capabilities=tuple(sorted(peer.capability_ids)) if peer else (),
            peer_channels=tuple(peer.channel_ids) if peer else ())

    def accept_confirmation(self, identifier, text):
        match = re.fullmatch(r"确认固件适配\s+([0-9a-f]{8})", text.strip())
        if match:
            self.owner.actions._eligible(identifier)
            self.service.upgrades.confirm(self.authority(identifier).principal, match[1])
            return True
        return False

    def execute(self, identifier, name, params, stop, executor, review):
        from src.models.capabilities import validate_schema
        schemas = {t["name"]: t["parameters"] for t in capability_tools(self.service,
            " ".join(word for _, words in FAST_CAPABILITIES.values() for word in words))}
        if name not in schemas:
            raise CapabilityError("unsupported_capability", "能力工具未开放")
        # Let the host ask for omitted business arguments before strict execution validation.
        validate_schema(params, dict(schemas[name], required=[]) if name in FAST_CAPABILITIES else schemas[name])
        session = self.owner.store.chat(identifier)
        if (session.get("source") or {}).get("gateway_instance_id"):
            gateway = getattr(self.owner, "gateway", None)
            if gateway is None:
                raise CapabilityError("relay_identity_required", "统一接入服务未初始化")
            gateway.check_capability(session, name, params)
        self.owner.actions._eligible(identifier, stop)
        authority = self.authority(identifier)
        if name == "list_capabilities":
            from src.services.capability_catalog import business_catalog
            module, query = params.get("module", ""), params.get("query", "")
            pending = [r for r in business_catalog() if r["status"] in ("pending", "partial", "manual_control")
                       and (getattr(self.service, "require_job_review", True) or r["feature_id"] != "projects.resolve_unknown")
                       and (not module or r["feature_id"].split(".")[0] == module)
                       and (not query or query.casefold() in (r["feature_id"] + r["name"]).casefold())]
            records = self.service.registry.list(module, query)
            if authority.remote_project_id:
                records = [row for row in records if authority.source in self.service.registry.get(row['capability_id']).sources
                           and (not authority.peer_capabilities or row['capability_id'] in authority.peer_capabilities)]
            return dict(capabilities=records, pending_or_manual=pending,
                        enabled_modules=sorted(self.service.enabled_modules),
                        revision=self.service.registry.revision, notice="未接入项见Capability Coverage Matrix；登记不等于可执行")
        if name == "describe_capability":
            if authority.peer_capabilities and params["capability_id"] not in authority.peer_capabilities:
                raise CapabilityError('relay_capability_forbidden', '该项目对等入口未开放此业务。')
            return self.service.registry.describe(params["capability_id"])
        if name in ("get_job_status", "get_job_result"):
            return self.service.jobs.status(params["job_id"], authority, params.get("after_event", 0))
        capability = FAST_CAPABILITIES[name][0] if name in FAST_CAPABILITIES else params.get("capability_id")
        arguments = params if name in FAST_CAPABILITIES else params.get("arguments", {})
        # Approval cards for device operations include their submitted arguments.
        # A 6 GHz update can retain the on-device key without putting it in chat.
        if capability == "dut.wifi_6g.configure" and isinstance(arguments.get("settings"), dict):
            if arguments["settings"].get("password"):
                raise CapabilityError("private_input_required",
                    "修改 6G WiFi 密码请在本机「DUT 配置 → 6G WiFi」中输入。沿用设备原密码时请省略密码字段。")
        if name == "validate_capability":
            if authority.peer_capabilities and capability not in authority.peer_capabilities:
                raise CapabilityError('relay_capability_forbidden', '该项目对等入口未开放此业务。')
            return self.service.validate(capability, arguments, authority)
        if authority.remote_project_id and capability == 'onu.register':
            request = getattr(self.owner, 'direct_requests', {}).get(identifier)
            if not request or request[0] != 'onu.register' or not arguments.get('preview_digest'):
                raise CapabilityError('preview_required', '请从项目对话发送“ONU注册”，核对本次预览后办理。')
        if name != "cancel_job" and getattr(self.owner, 'business_inputs', None):
            authority = self.owner.business_inputs.check(self, identifier, name, capability, arguments, authority)
        spec = None if name == "cancel_job" else self.service.registry.validate(capability, arguments)
        risk = "dangerous" if spec is None else spec.risk
        scope = spec.resource_scope(arguments) if spec is not None and spec.resource_scope is not None else None
        needs_scope = scope is not None and not self.service.scopes.allowed(authority.principal, scope)
        unknown = (self.service.jobs.unknown_retries(capability, arguments.get("channel_ids", ()))
                   if spec and spec.execution_mode == 'job' and authority.source == 'local'
                   and not getattr(self.service, 'require_job_review', True) else ())
        if spec is not None and authority.source not in spec.sources:
            raise CapabilityError("source_forbidden", "当前来源不能执行此控制面操作")
        if risk == "read" and not needs_scope and not unknown:
            if capability == 'power.rounds.read' or (capability == 'logs.power' and authority.source == 'local'
                                                    and getattr(self.service, 'project_context', None) is not None):
                from src.models.ai_diagnostics import ProviderProfile
                from src.services.ai_store import same_model_connection
                from src.services.power_round_evidence import RoundReadAuthority
                local = getattr(self.owner, 'access', None)
                revision = getattr(local, 'permission_revision', '')
                def check_read():
                    if self.authority(identifier) != authority or getattr(local, 'permission_revision', '') != revision:
                        raise CapabilityError('authorization_changed', '读取期间会话授权或目标已变化')
                    if revision:
                        current = self.owner.store.chat(identifier)
                        if not same_model_connection(local.profile, ProviderProfile(**current['profile'])):
                            raise CapabilityError('authorization_changed', '当前模型与诊断授权不匹配')
                        active = {t.channel for t in local.targets if local.active(t)}
                        for channel in arguments['channel_ids']:
                            if channel not in active:
                                raise CapabilityError('target_out_of_scope', diagnostic_read_denial(local, channel))
                context = getattr(self.owner, 'context', None)
                bound = RoundReadAuthority(**vars(authority), read_guard=check_read, read_stop=stop,
                    diagnostic_batch=context.diagnostic_batch() if hasattr(context, 'diagnostic_batch') else ())
                check_read()
                result = self.service.execute(capability, arguments, bound)
                check_read()
                return result
            return self.service.execute(capability, arguments, replace(authority,
                operation_id=self._operation(identifier, capability, arguments)))
        bind_project = authority.remote_project_id or getattr(self, 'global_project', False) is True
        project_binding = self.owner.execution._binding() if bind_project else None
        # Close only this conversation's transport before a job preflight checks COM
        # ownership. ASK/AUTO must be able to hand off a connection just like FULL.
        if spec is not None and spec.execution_mode == 'job':
            executor.close()
            if hasattr(executor, 'transport'):
                executor.transport = None
        # Preflight errors/compatibility requests must be resolved before asking to approve execution.
        if name != "cancel_job" and authority.mode != FULL:
            self.service.validate(capability, arguments, authority, check_scope=False)
        approval_params = params
        if capability in ("dut.wifi_2g.configure", "dut.wifi_5g.configure") and arguments.get("settings", {}).get("password"):
            # Keep the original bound input private and detached from the action
            # record. Preserve the API-key guard before masking the approval copy.
            if self.owner.redactor.object(params) != params:
                raise ValueError("操作参数包含模型API密钥，未记录或执行")
            arguments = deepcopy(arguments)
            masked = dict(arguments["settings"], password="<已隐藏>")
            approval_params = dict(params, arguments=dict(arguments, settings=masked))
        action = self.owner.actions._prepare(identifier, name, approval_params)
        action.update(permission_mode=authority.mode, authorization_id=authority.grant_id,
                      authorization_source=authority.source, principal=authority.principal)
        from src.services.chat_project_management import LOCAL_REVIEW
        local_location = bool(authority.remote_project_id and capability in
                              {'project.manage.' + op for op in LOCAL_REVIEW})
        manual_handoff = bool(authority.remote_project_id and capability == 'product.business.handoff')
        if manual_handoff:
            action['local_only'] = True
        if needs_scope or local_location:
            action.update(local_only=True, scope_extension=scope)
        action["fingerprint"] = action_fingerprint(action)
        self.owner.store.change_action(action["id"], ("reviewing",), "reviewing", **{
            k: action[k] for k in ("permission_mode", "authorization_id", "authorization_source", "principal", "fingerprint", "local_only", "scope_extension") if k in action})
        approved = False
        explicit_review = bool(authority.remote_project_id and capability and
                               (capability.startswith('project.manage.') or capability == 'onu.register' or manual_handoff))
        if authority.mode != FULL or needs_scope or unknown or explicit_review:
            if needs_scope:
                assessment = ActionAssessment("dangerous", "本地负责人审阅新增资源范围：" + str(scope))
            elif risk == "dangerous" or (unknown and authority.mode == FULL):
                assessment = ActionAssessment("dangerous", "受控业务操作：" + (spec.name if spec else "停止业务任务"))
            else:
                try:
                    assessment = review(action)
                except InterruptedError:
                    raise
                except Exception:
                    assessment = ActionAssessment("unknown", "本次独立风险审查未完成，需要操作员核对具体操作")
            if unknown:
                assessment = ActionAssessment("blocked" if assessment.risk == "blocked" else "dangerous",
                    assessment.reason + "；先前任务结果待核实，请确认是否重试：" + "、".join(unknown))
            action["assessment"] = asdict(assessment)
            self.owner.store.change_action(action["id"], ("reviewing",), "reviewing", assessment=action["assessment"])
            if authority.mode == ASK or assessment.risk != "ordinary":
                if assessment.risk == "blocked" or not self.owner.actions._wait_approval(action, stop):
                    return self.owner.actions._finish(action, "blocked", dict(dispatched=False, notice="未获得具体业务批准"))
            approved = True
        self.owner.actions._eligible(identifier, stop)
        current = self.authority(identifier, action["id"], approved)
        if project_binding is not None and self.owner.execution._binding() != project_binding:
            raise CapabilityError('configuration_changed', '批准期间项目配置发生变化，请重新核对。')
        if (current.mode, current.grant_id, current.channels, current.principal, current.target_endpoints) != (
                authority.mode, authority.grant_id, authority.channels, authority.principal, authority.target_endpoints):
            raise CapabilityError("authorization_changed", "批准期间授权或目标已变化，未执行")
        if needs_scope or local_location:
            decided = self.owner.store.action(action["id"])
            if decided.get("approval_source") not in ("operator", "local"):
                raise CapabilityError("local_scope_approval_required", "缺少真实本地资源审阅记录")
            if spec.resource_scope(arguments) != scope:
                raise CapabilityError("target_changed", "审阅期间资源配置已变化，未执行")
            self.service.scopes.grant(current.principal, scope, decided.get("operator_identity") or "local-operator")
        # A verified diagnostic connection may own the COM. Release this conversation's transport before handoff.
        expected = ("approved",) if approved and self.owner.store.action(action["id"])["state"] == "approved" else ("reviewing",)
        self.owner.store.change_action(action["id"], expected, "executing")
        try:
            # Use the host turn identity + immutable request for retries, not a model-created id.
            operation = self._operation(identifier, capability, arguments)
            current = replace(current, operation_id=operation, reviewed_unknown_jobs=unknown)
            if capability == 'device.version' and getattr(self.owner, 'business_inputs', None):
                current = replace(current, version_inputs=authority.version_inputs)
                current = self.owner.business_inputs.save_if_requested(identifier, current)
            result = self.service.jobs.cancel(params["job_id"], current) if name == "cancel_job" else self.service.execute(capability, arguments, current)
            return self.owner.actions._finish(action, "succeeded", dict(result, dispatched=True))
        except CapabilityError as exc:
            return self.owner.actions._finish(action, "failed", dict(exc.result(), dispatched=False))

    def _operation(self, identifier, capability, arguments):
        context = self.owner.store.chat(identifier)
        # The native entry supplies the turn identity. A future gateway must supply
        # its request association through the same trusted session boundary.
        turn = context.get('gateway_request_id') if (context.get('source') or {}).get('gateway_instance_id') else context.get('capability_turn', '')
        if capability == 'firmware.upgrade':
            from src.services.firmware_upgrade_service import normalized_upgrade_arguments
            arguments = normalized_upgrade_arguments(arguments)
        return fingerprint((identifier, turn, capability, arguments))
