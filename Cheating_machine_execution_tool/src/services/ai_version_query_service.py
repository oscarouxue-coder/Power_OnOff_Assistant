"""Explicit version requests: trusted capability jobs, factual output, one summary.

The conversation worker observes an admitted job even after model cancellation.
It never transfers the dialogue stop event to the business job or replays a job.
"""
import json
import re
import threading
import time

from src.models.ai_batch import grouped_dut_labels
from src.models.ai_session_scope import DUT_PREFIX, dut_label, dut_labels, dut_mapping, DUT_DISPLAY_INSTRUCTIONS
from src.services.ai_chat_targets import checked_version, execution_channels, normalize_version_scope, selected_channels
from src.services.ai_pc_conversation import PcConversationExecutor
from src.services.capability_jobs import TERMINAL
from src.services.ai_context_budget import context_capacity
from src.services.ai_context_usage import request_usage, reply_usage
from src.models.capabilities import CapabilityError
from src.services.chat_business_inputs import WaitingForBusinessInput


_NUMBERS = dict(zip("一二三四五六七八九十", range(1, 11)), 两=2,
                十一=11, 十二=12, 十三=13, 十四=14, 十五=15, 十六=16)
_FILLERS = ("请", "帮我", "麻烦", "给我", "顺序", "依次", "逐台", "查询", "查", "读取", "查看", "核对", "检查",
            "一下", "当前", "现在", "全部", "所有", "已选", "已勾选", "勾选", "样机", "设备", "光猫", "路由器",
            "的", "各", "分别", "是", "多少", "什么", "为", "台")
_FILLER = re.compile("|".join(sorted(_FILLERS, key=len, reverse=True)))
_AMOUNT = re.compile(r"(?<!\d)(\d{1,2}|十[一二三四五六]?|[一二两三四五六七八九])台(?:DUT)?", re.I)


def version_available(owner):
    capability = getattr(owner, "capabilities", None)
    registry = getattr(getattr(capability, "service", None), "registry", None)
    if registry is None:
        return False
    try:
        registry.get("device.version")
    except CapabilityError:
        return False
    return True


def version_selection(text, current, targets):
    """Whitelist complete query expressions; unrelated/compound requests use AI."""
    compact = normalize_version_scope(text)
    if re.search("为什么|为何|是否|是不是|怎么|如何|不要|不能|上次|昨天|历史|日志|原因|假如|如果|然后|并且|同时|对比|分析", compact):
        return None
    remainder, count = re.subn(r"系统软件版本|内部软件版本|软件版本|软版本|系统版本|固件版本|版本信息|版本", "", compact)
    if not count:
        return None
    match = re.search(rf"{DUT_PREFIX}\d{{1,2}}(?:[、,，和及与](?:{DUT_PREFIX})?\d{{1,2}})*", remainder, re.I)
    explicit = [int(n) for n in re.findall(r"\d+", match[0])] if match else []
    if match:
        remainder = remainder[:match.start()] + remainder[match.end():]
    amount = _AMOUNT.search(remainder)
    wanted = None
    if amount:
        value = amount[1]
        wanted = int(value) if value.isdigit() else _NUMBERS[value]
        remainder = remainder[:amount.start()] + remainder[amount.end():]
    if wanted is not None or explicit:
        remainder = remainder.replace("都", "")
    if _FILLER.sub("", remainder):
        return None
    available = [t.channel for t in targets if 1 <= t.channel <= 16]
    selected = list(selected_channels(current)) if current is not None else []
    if '已选' in compact:
        # Only the sessionless helper treats the supplied targets as preselected.
        # In a conversation even “所有已选” and explicit IDs stay inside its selection.
        if current is not None:
            if not selected:
                return [], '当前未选择 DUT，请先选择目标，或明确要查询的设备。'
            available = [n for n in available if n in selected]
        channels = explicit or (selected if current is not None else available)
    elif explicit:
        channels = explicit
    elif wanted is not None or re.search("全部|所有", compact):
        channels = available
    else:
        channels = selected or (available if len(available) == 1 else [])
    clarification = ""
    if (not channels or len(channels) != len(set(channels)) or any(c not in available for c in channels)
            or wanted is not None and wanted != len(channels)):
        clarification = "请明确本次查询的通道。当前有效目标为" + (dut_labels(available) or "暂无")
        if wanted is not None:
            clarification += "。请重新发送版本查询，并写明要查的 DUT。"
    return channels, clarification


def version_route(text, current, targets, fresh=False):
    selection = None if fresh else version_selection(text, current, targets)
    if selection is None:
        return None
    channels, clarification = selection
    return dict(intent="clarify" if clarification else "switch", scope="general" if clarification else
                "batch" if len(channels) > 1 else "device", channel=channels[0] if len(channels) == 1 and not clarification else None,
                channels=channels if len(channels) > 1 and not clarification else [], question=text,
                clarification=clarification, workflow="business", version_query=True,
                version_restate=bool(clarification and _AMOUNT.search(normalize_version_scope(text))))


def feishu_batch_version(session):
    return (session.get("source", {}).get("kind") == "feishu"
            and len(execution_channels(session)) > 1)


def version_not_admitted(result):
    reason = result.get("error") or result.get("notice") or "未找到本次业务回执，请核对项目和查询授权。"
    return "版本查询未执行。\n" + reason


def feishu_version_result(items):
    labels = {"failed": "查询失败", "not_executed": "未执行", "unknown": "结果待核实"}
    versions = ("software_version", "internal_software_version", "onu_compile_time")
    groups = {}
    returned = []
    for item in items:
        status = item.get("status", "unknown")
        if status == "succeeded" and item.get("software_version"):
            detail = tuple(item.get(field) or "未返回" for field in versions)
            returned.append(item)
        else:
            status = status if status in labels else "unknown"
            detail = (item.get("error") or "未返回可确认的结果",)
        groups.setdefault((status, detail), []).append(item["channel"])
    lines = [f"**本次查到 {len(returned)}/{len(items)} 台 DUT 的软件版本。**"]
    for (status, detail), channels in groups.items():
        if status == "succeeded":
            version, internal, built = detail
            body = f"软件版本 {version}，内部版本 {internal}，ONU 编译时间 {built}"
        else:
            body = f"{labels[status]}（{detail[0]}）"
        lines.append(f"- {grouped_dut_labels(channels)}：{body}")
    if len(returned) > 1:
        for field, label in zip(versions[:2], ("软件版本", "内部版本")):
            values = [item.get(field) for item in returned]
            if all(values):
                match = "一致" if len(set(values)) == 1 else "存在差异"
                lines.append(f"已查到的 {len(returned)} 台，{label}{match}。")
    return "\n".join(lines)


def result_table(items):
    def cell(value):
        return str(value if value is not None else "未返回").replace("|", "\\|").replace("\n", " ").replace("\r", " ")
    lines = ["| DUT | 状态 | 软件版本 | 内部软件版本 | 编译时间 / 原因 |",
             "| --- | --- | --- | --- | --- |"]
    for item in items:
        success = item.get("status", "succeeded") == "succeeded"
        state = ("成功" if success else "未执行" if item.get("status") == "not_executed" else
                 "待核实" if item.get("status") == "unknown" else "失败")
        lines.append("| " + " | ".join(map(cell, (dut_label(item["channel"]), state,
            item.get("software_version", "未返回") if success else "—",
            item.get("internal_software_version", "未返回") if success else "—",
            item.get("onu_compile_time", "未返回") if success else item.get("error", "原因未返回")))) + " |")
    return "\n".join(lines)


class AiVersionQueryService:
    def __init__(self, owner):
        self.owner = owner
        self.restore_after = 0

    def _record(self, identifier, **changes):
        record = dict(self.owner.store.chat(identifier).get("version_query") or {})
        record.update(changes)
        self.owner.store.update_chat(identifier, version_query=record)
        return record

    def _message(self, identifier, job_id, suffix, text, *, feishu_text=""):
        kind = "version:" + job_id + ":" + suffix
        if not any(item.get("kind") == kind for item in self.owner.store.chat_items(identifier)):
            self.owner.message(identifier, "assistant", text, kind, feishu_text=feishu_text)

    def try_run(self, identifier, text, stop, profile, key):
        owner = self.owner
        capability = owner.capabilities_for(identifier)
        session = owner.store.chat(identifier)
        compact_reply = feishu_batch_version(session)
        if session.get("diagnosis_only") or session.get("batch_parent"):
            return False
        available = capability is not None and version_available(owner)
        if not available and not compact_reply:
            return False
        from src.services.ai_session_router import scoped_targets
        targets = scoped_targets(owner, session.get('source'))
        checked = checked_version(text)
        if checked:
            resolver = owner.router.chat_targets
            selection = resolver.checked_version_query(text, resolver.root(session), targets)
        else:
            selection = version_selection(text, session, targets)
        if selection is None:
            return False
        channels, clarification = selection
        if not available:
            return self._not_admitted(identifier, {"error": "请核对当前项目的版本查询权限。"})
        if clarification or tuple(channels) != execution_channels(session):
            if not checked and not compact_reply:
                return False
            # Direct sends may bypass routing. Never hand a mismatched selection to the model.
            owner.message(identifier, 'assistant', clarification or '请重新确认已选 DUT 后再查询版本。', 'question')
            owner.store.update_chat(identifier, status='可继续')
            owner.emit('已选版本查询范围待确认，未执行')
            return True
        arguments = dict(channel_ids=channels)
        operation = capability._operation(identifier, "device.version", arguments)
        # Save the trusted operation association before admission. Recovery only looks up this operation.
        self._record(identifier, job_id="", operation_id=operation, channels=channels, state="submitting",
                     summary="pending", turn=session.get("capability_turn", ""))
        owner.emit(f"会话{identifier[:8]}版本快捷查询：目标={dut_labels(channels)}；使用受控业务，不调用路由/执行模型")
        executor = PcConversationExecutor(stop, owner.diagnostic.emit)
        try:
            result = capability.execute(identifier, "query_device_version", arguments, stop, executor,
                lambda action: owner._review_action(identifier, action, profile, key, stop))
        except WaitingForBusinessInput:
            self._record(identifier, state="waiting_input")
            raise
        except CapabilityError as exc:
            if not compact_reply:
                self._record(identifier, state="lookup_required")
                raise
            return self._not_admitted(identifier, exc.result())
        except Exception:
            # A failed/uncertain admission is looked up by operation id, never retried.
            self._record(identifier, state="lookup_required")
            raise
        finally:
            executor.close()
        if not result.get("job_id"):
            authority = capability.authority(identifier, operation_id=operation)
            original = capability.service.jobs.find("device.version", authority)
            if original is None:
                return self._not_admitted(identifier, result)
            result = original
        job_id = result["job_id"]
        self._record(identifier, job_id=job_id, state="waiting")
        owner.message(identifier, "system", f"版本查询业务已提交；任务{job_id[:8]}，等待逐台真实结果",
                      "version_progress" if compact_reply else "progress")
        authority = capability.authority(identifier, operation_id=operation)
        status = self._observe(identifier, job_id, authority)
        if compact_reply:
            self._record(identifier, summary="skipped")
        elif not stop.is_set() and not owner.shutdown.is_set():
            self._summary(identifier, status, profile, key, stop)
        else:
            self._record(identifier, summary="skipped")
            owner.emit(f"会话{identifier[:8]}模型已停止；原版本任务{job_id[:8]}实际结果已保留，跳过AI说明")
        return True

    def _not_admitted(self, identifier, result):
        owner = self.owner
        self._record(identifier, state="not_admitted", summary="skipped")
        detail = "版本查询未准入：" + owner.redactor.dumps(result)
        if feishu_batch_version(owner.store.chat(identifier)):
            owner.emit(detail)
            owner.message(identifier, "assistant", version_not_admitted(result), "business_feedback")
        else:
            owner.message(identifier, "system", detail, "error")
        owner.store.update_chat(identifier, status="失败，可继续")
        return True

    def _observe(self, identifier, job_id, authority):
        owner = self.owner
        cursor = 0
        observed = {}
        while True:
            status = owner.capabilities.service.jobs.status(job_id, authority, cursor)
            for event in status.get("events", []):
                cursor = max(cursor, event["event_id"])
                if event["stage"] == "version_item":
                    item = json.loads(event["message"])
                    observed[item["channel"]] = item
                    self._message(identifier, job_id, "channel:" + item["channel"], result_table([item]))
            if status["state"] in TERMINAL and len(status.get("events", [])) < 200:
                break
            time.sleep(.1)
        result = status.get("result") or {}
        observed.update({item["channel"]: item for item in result.get("items", [])})
        rows = list(observed.values())
        session = owner.store.chat(identifier)
        compact_reply = feishu_batch_version(session)
        channels = (session.get("version_query") or {}).get("channels", [])
        present = {str(row["channel"]) for row in rows}
        for number in channels:
            if "channel_" + str(number) not in present:
                unknown = status["state"] == "unknown" or (compact_reply and result.get("dispatched") is not False)
                rows.append(dict(channel="channel_" + str(number), status="unknown" if unknown else "not_executed",
                                 error=result.get("error") or ("本次任务未返回该通道结果" if compact_reply
                                                               else "原任务未返回该通道结果；未重新执行")))
        order = {"channel_" + str(n): i for i, n in enumerate(channels)}
        rows.sort(key=lambda item: order.get(item["channel"], len(order)))
        final = f"版本查询结果（任务{job_id[:8]}，{status['state']}）\n\n" + result_table(rows)
        self._message(identifier, job_id, "result", final,
                      feishu_text=feishu_version_result(rows) if compact_reply else "")
        if not any(item["source"] == "版本查询/" + job_id for item in owner.store.chat_evidence(identifier)):
            owner.add_evidence(identifier, "版本查询/" + job_id, owner.redactor.dumps(dict(state=status["state"], items=rows)), "本次业务实际结果")
        self._record(identifier, state="completed")
        owner.store.update_chat(identifier, status="可继续" if status["state"] == "succeeded" else
                                "结果待核实" if status["state"] == "unknown" else "失败，可继续")
        owner.emit(f"会话{identifier[:8]}版本任务{job_id[:8]}结果投影完成：{status['state']}；通道={channels}")
        return dict(state=status["state"], items=rows)

    def _summary(self, identifier, result, profile, key, stop):
        owner = self.owner
        # Mark the attempt before the network request; restart cannot duplicate it.
        self._record(identifier, summary="attempted")
        client = None
        try:
            owner._profile(owner.store.chat(identifier))
            client = owner.diagnostic.client_factory(profile, key, owner.redactor)
            channels = (owner.store.chat(identifier).get("version_query") or {}).get("channels", [])
            messages = [dict(role="system", content="仅解释给定版本查询结果，简短比较软件/内部版本差异。失败或未执行项不能推测版本。不得给出已验证之外的结论，不调用工具。" + DUT_DISPLAY_INSTRUCTIONS),
                        dict(role="user", content=owner.redactor.dumps(dict(result, dut_mapping=dut_mapping(channels))))]
            usage = request_usage(profile, context_capacity(owner.store, profile),
                                  len(owner.redactor.dumps(messages).encode("utf-8")), 0)
            usage["request_kind"] = "version_summary"
            owner._save_usage(identifier, usage)
            owner.capabilities.service.metrics.model(identifier)
            owner.emit(f"会话{identifier[:8]}版本结果已显示；开始一次AI说明，仅发送本次结构化结果")
            reply = client.complete(messages, [], stop)
            usage = reply_usage(usage, reply.usage, profile.protocol, reply.history[len(messages):], owner.redactor.dumps)
            usage["request_kind"] = "version_summary"
            owner._save_usage(identifier, usage)
            if reply.calls:
                raise ValueError("版本说明不允许调用工具")
            if not stop.is_set() and reply.text:
                owner.message(identifier, "assistant", reply.text)
            self._record(identifier, summary="completed" if not stop.is_set() else "skipped")
        except Exception as exc:
            self._record(identifier, summary="failed")
            owner._fail_usage(identifier, "cancelled" if stop.is_set() else "failed")
            owner.message(identifier, "system", "版本查询真实结果已保留；AI说明未完成：" + owner.redactor.text(str(exc)), "error")
            owner.emit(f"会话{identifier[:8]}AI说明未完成；不重查设备、不改变真实查询结果")
        finally:
            if client is not None:
                client.close()

    def recover(self):
        """Read the original job after restart; never submit or regenerate explanations."""
        owner = self.owner
        if not getattr(owner, "capabilities", None) or time.monotonic() < self.restore_after or owner.shutdown.is_set():
            return
        self.restore_after = time.monotonic() + 1
        for session in owner.store.chats():
            record = session.get("version_query") or {}
            if record.get("state") not in ("submitting", "waiting", "lookup_required") or session["id"] in owner.running:
                continue
            identifier = session["id"]
            marker = threading.Event()
            with owner.lock:
                if identifier in owner.running:
                    continue
                owner.running[identifier] = marker
            try:
                authority = owner.capabilities.authority(identifier, operation_id=record["operation_id"])
                job = owner.capabilities.service.jobs.find("device.version", authority)
                if job is None:
                    self._record(identifier, state="not_found", summary="skipped")
                    owner.message(identifier, "system", "未找到原版本查询任务；没有重新执行，请核对原请求记录。", "error")
                else:
                    self._record(identifier, job_id=job["job_id"])
                    self._observe(identifier, job["job_id"], authority)
                    self._record(identifier, summary="skipped")
            except Exception as exc:
                self._record(identifier, state="recovery_unconfirmed", summary="skipped")
                owner.emit(f"会话{identifier[:8]}原版本任务状态未能确认；未重放：" + owner.redactor.text(str(exc)))
            finally:
                with owner.lock:
                    if owner.running.get(identifier) is marker:
                        owner.running.pop(identifier)
