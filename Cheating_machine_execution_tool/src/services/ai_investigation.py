"""Bounded, goal-directed Qt monitor investigation. No transport or permission grants."""
import json
import re
from datetime import datetime

from src.services.ai_diagnostic_task import DiagnosticTask, PLAN_TOOL, TASK_INSTRUCTIONS, outcome
from src.services.ai_evidence_analysis import diagnosis_query, excerpt_evidence, prepare_evidence
from src.services.ai_investigation_review import assess, needs_review, normalize_summary, reviewed_answer, support_kind


INSTRUCTIONS = "你是当前项目的自动监控诊断助手。只在已选通道和本次授权内执行只读检查。\n" + TASK_INSTRUCTIONS + """
目标是尽量缩小故障范围。先区分测试动作、配置期望、链路和被测功能的实际表现，沿最后正常与首次异常的边界取证。
不要停在测试项失败、超时等表象。能区分原因且获准的检查现在就做，不把可做的事留给用户。先选信息量最大的独立来源。
复杂故障列出要区分的可能性。关键假设至少考虑一个反例或替代解释，找独立观测排除或保留它。
优先交叉验证不同来源。首次检查选最能区分原因的两项以内，等待结果再决定后续动作，不要一轮扫遍同类子项。
网络失联时尽早核对已有串口记录，若材料中没有，优先用 read_serial_log 被动查询，区分设备是否仍在活动与网络是否可达。
每步写简短、可复核的检查目的；工具返回后引用证据编号说明支持、削弱哪个方向，必要时改变下一步。
已有快照可直接引用。配置期望、实际回显和业务错误信号分别解释。最终 power 标签不能证明供电故障。
没有同一时钟的时间戳，不把多个来源的告警写成确定因果。不用一次接口快照排除整个主机或网络。
源 IP 缺失先核对主机网卡；DUT 有回显就不能把该次匹配失败解释成发送失败。
设备答复报错仍是有效回显。分别说明请求是否到达、有无返回、返回反映的业务状态以及期望值与原文差异。
没有判定规则或平台规范，不能断言测试脚本的匹配方式、配置是否合理，或从文字相近推出业务一致。
无时间戳的告警只能作为线索，不能说正在发生或故障时发生。离散采样不能证明持续状态。
最后一条可见记录是采集边界。缺少连续覆盖和独立状态时，不推断设备停在该处，不把按计划启动当成异常重启。
能够定位失败环节时直接报告，即使更深原因仍未确认。取证受阻不抹去已有的定位结果，不为证明根因反复调用无关工具。
说明定位到哪一层、尚缺什么、下一项最有用的检查。不要输出私下推理或猜测未经证实的根因。
最终摘要依次写三行，之后空行展开正文。只使用本报告分配的 E 编号。
诊断结论：从「已定位故障环节」「高度疑似」「证据不足」「无法继续检查」中选一项开头，直接说明最具体的部位和现象。
关键依据：用 [E1]「逐字引用的原文短句」格式引用实际观测，保留大小写，不改写引文，再解释支持或削弱哪个方向。
只有可在本次实际观测中核对关键引文、考虑过替代解释，才可定位故障环节。未下发、缺测、历史对照、检索命中本身不能证实故障。
优先检查：写一个仍待做且最能区分原因的检查及怎样判读；若现场已恢复说明如何复核留存记录。
在正文单列一行「反证与缺口：」，注明反例的证据编号或说明哪些替代原因仍无法排除。禁止把恢复、相关性或重复日志当成已验证因果。
"""


def add_check(rows, message):
    row = {key: message.get(key) for key in
           ('command', 'expected', 'output', 'check', 'matched', 'observed_at', 'cycle')}
    row['omitted_before'] = 0
    rows.append(row)
    if len(rows) > 32:
        # Prefer redundant middle samples. Never discard the first/last sample
        # or the first failure. Preserve state changes while space allows.
        first_failure = next((i for i, item in enumerate(rows) if not item['matched']), 0)
        def signature(item):
            state = re.search(r'^\s*ONU State\s*:\s*(O\d+)\b', item['output'] or '', re.I | re.M)
            return item['command'], item['matched'], state[1] if state else bool(item['output'])
        candidates = [i for i in range(1, len(rows)-1) if i != first_failure]
        drop = next((i for i in candidates if signature(rows[i-1]) == signature(rows[i]) ==
                     signature(rows[i+1])), candidates[0])
        rows[drop+1]['omitted_before'] += 1 + rows[drop].get('omitted_before', 0)
        del rows[drop]


def facts_text(rows):
    lines = []
    for row in rows:
        if row.get('omitted_before'):
            lines.append(f"省略 {row['omitted_before']} 次中间采样，完整回显请看逐台命令日志")
        output = row['output']
        when = datetime.fromtimestamp(row['observed_at']).strftime('%H:%M:%S') if row['observed_at'] else '时间未记录'
        cmd = row['command']
        if cmd.split() in (['/userfs/bin/ponmgr', 'gpon', 'get', 'info'], ['ponmgr', 'gpon', 'get', 'info']):
            state = re.search(r'^\s*ONU State\s*:\s*(O\d+)\b', output or '', re.I | re.M)
            actual = '实测 ' + state[1].upper() if state else ('回显中未解析到 ONU 状态' if output else '无可用回显')
        else:
            actual = '有设备回显' if output else '无可用回显'
        lines.append(f"{when} 第{row['cycle']}轮第{row['check']}次 {cmd}，期望 {row['expected']}，"
                     + actual + ('，原检查通过' if row['matched'] else '，原检查失败'))
    return '挂测检查记录（按采样列出）\n' + '\n'.join(lines) if rows else ''


def check_purpose(name, args):
    purposes = {
        'read_pc_environment': '核对本机网卡与源地址是否满足测试条件',
        'read_network_state': '核对目标接口对应的网络状态',
        'probe_connectivity': '验证从选定出口到测试目标的连通性',
        'read_serial_log': '从已打开串口查找故障现场的独立证据',
        'read_dut_state': '经授权核对样机当前状态',
        'read_test_evidence': '检索本报告已有材料',
    }
    return purposes.get(name, '核对目标现场') + (f"（{args['category']}）" if 'category' in args else '')


def process_text(task):
    lines = ['排查目标 · ' + task['goal'], '排查过程']
    for item in task.get('trace', ()):
        detail = (item['kind'] + ' · ' + item['timing'] + '\n') if item.get('kind') else ''
        lines.append(f"{item['id']} {item['direction']} ｜ {item['tool']} {item['args']} ｜ {item['status']}\n"
                     + detail + item['summary'])
    for decision in task.get('decisions', ()):
        lines.append('排查记录 · ' + decision)
    for finding in task.get('findings', ()):
        lines.append(f"方向判断（模型） · {finding['observation']} [{finding['evidence_id']}]")
    review = task.get('assessment')
    if review:
        lines.append('定位等级（模型分析） · ' + review['level'])
        if review.get('evidence_ids'):
            lines.append('可回查的观测 · ' + '、'.join(review['evidence_ids']))
        if review.get('counterevidence'):
            lines.append('反证与缺口 · ' + review['counterevidence'])
        lines.extend('取证限制 · ' + issue for issue in review.get('limitations', ()))
    if any(item['tool'] in ('read_network_state', 'probe_connectivity') for item in task.get('trace', ())):
        lines.append('本项目设备连接须使用所选网卡的源地址。请核对绑定配置，不得清空源地址或改用任意出口。')
    if task.get('reason'):
        lines.append('停止原因 · ' + task['reason'])
    return '\n'.join(lines)


def plain_conclusion(client, reply, history, snapshot, stop):
    """Some providers print tool protocol as prose on a no-tools turn. Never dispatch it."""
    protocol = re.compile(r'<\s*/?\s*(?:[｜|]+DSML[｜|]+|tool_call(?:s)?\b|function_call\b)', re.I)
    def usable(value):
        return bool(value.text.strip()) and not value.calls and not protocol.search(value.text)
    if usable(reply):
        return reply.text
    snapshot['summary_issue'] = '模型未给出可展示的纯文字结论，未执行其正文中的任何请求'
    if stop.is_set():
        raise InterruptedError('诊断已取消')
    try:
        # Use the program's retained receipts, not malformed assistant protocol.
        corrected = client.complete([history[0], dict(role='user', content=json.dumps({
            '任务': '取证已结束。只用中文正文总结事实、假设、缺口和下一步；不生成工具请求或标记。',
            '证据': snapshot['investigation_evidence']}, ensure_ascii=False))], [], stop)
        if stop.is_set():
            raise InterruptedError('诊断已取消')
        if usable(corrected):
            return corrected.text
    except InterruptedError:
        raise
    except Exception:
        pass  # The report still contains the actual checks even when summarization fails.
    return '模型未能生成可核对的文字结论。已保留实际取证过程，根因待核实，可继续排查。'


def investigate(service, job, snapshot, client, history, tools, context, executor, stop, incident, records, evidence):
    """Use existing monitor dispatch for every live read. Local plan updates cannot execute actions."""
    goal = f"定位 DUT{job.target.channel:02d} 本轮测试失败的环节，给出证据和下一项检查"
    task = DiagnosticTask(goal)
    trace, notes, decisions = [], [], []
    snapshot['investigation_evidence'] = material = {}
    searchable, indexed, actual_outputs = {}, [], {}
    run_id = getattr(job, 'run_id', snapshot.get('run_id', ''))
    channel = job.target.channel
    query = diagnosis_query(goal, getattr(job, 'event', None), snapshot.get('check_facts'))
    reconsidered = False
    from src.models.ai_batch import READ_ONLY_TOOLS
    from src.services.ai_conversation_service import conversation_tools
    tools = [t for t in tools if t['name'] in READ_ONLY_TOOLS and t['name'] != 'read_test_evidence']
    search = next(t for t in conversation_tools(False, True) if t['name'] == 'read_test_evidence')
    allowed = {t['name'] for t in tools} | {search['name']}
    def retained_reason():
        reason = (getattr(service, 'retained_reason', lambda _: '')(job.id)
                  or snapshot.get('retained_reason') or ('批次已结束' if not service.run_active else '')
                  or ('该事件已恢复' if incident and incident.data().get('recovered') else ''))
        if reason:
            snapshot['retained_reason'] = reason
        return reason

    def refresh_index():
        analysis = prepare_evidence(indexed, query, run_id, channel)
        snapshot['dut_analysis'] = analysis['dut_analysis']
        snapshot['evidence_selection'] = analysis['selection']

    def persist(reason=''):
        if reason:
            task.memory.update(reason=reason, state='已收束')
        snapshot['diagnostic_task'] = dict(task.snapshot(), trace=list(trace), findings=list(notes), decisions=list(decisions))
        service.store.save_report(job.id, service.redactor.object(snapshot))

    def record(name, args, result, direction, timing='本轮当前查询，不能反推故障时状态'):
        eid = f"E{len(trace) + 1}"
        result = service.redactor.object(result)
        body = service.redactor.dumps(result)
        excerpt = excerpt_evidence(body, query, limit=6000)
        material[eid] = excerpt['text']
        status = outcome(result)
        kind = support_kind(name, result, status, timing)
        if name != 'read_test_evidence':
            searchable[eid] = body[:150000]
        if kind == '观测':
            indexed.append(dict(id=eid, text=body, source=name, timing=timing, run_id=run_id, channel=channel))
        summary = excerpt_evidence(body, query, limit=480)['text'][:600]
        task.record(name, args, result if status in ('已返回取证结果', '已有下发记录，结果已返回') else dict(result, error=status), eid)
        trace.append(dict(id=eid, direction=direction, tool=name, args=json.dumps(args, ensure_ascii=False)[:400],
                          status=status, summary=summary, kind=kind, timing=timing, truncated=excerpt['truncated']))
        service.emit(f"[AI诊断过程] DUT{job.target.channel:02d} {eid} {name} {status}")
        return eid

    for rec in records:
        if rec.get('run_id', run_id) != run_id or rec.get('channel', channel) != channel:
            continue
        # Keep source IDs for raw context and a compact index for the model and handoff.
        raw = {'evidence': rec['text'], 'timing': rec['timing']}
        if rec['source'] in ('read_pc_environment', 'read_serial_log'):
            try:
                raw = json.loads(rec['text'])
            except (TypeError, ValueError):
                pass
        record(rec['source'], {}, raw, '核对已有材料', rec['timing'])
    if snapshot.get('check_facts'):
        check_id = record('挂测命令检查', {}, {'observations': facts_text(snapshot['check_facts']),
                          'samples': snapshot['check_facts']}, '区分期望、实测与传输失败', '本轮原始检查')
        actual_outputs[check_id] = [str(row.get('output') or '') for row in snapshot['check_facts']]
    refresh_index()
    history[0] = dict(role='system', content=INSTRUCTIONS + '\n' + history[0]['content'])
    history.append(dict(role='user', content=service.redactor.dumps({'goal': goal, '已有材料索引': trace})))
    persist()
    for turn in range(13):
        if stop.is_set():
            raise InterruptedError('诊断已取消')
        state = service.monitor.collection_status(context)
        if not state['enabled']:
            raise InterruptedError(state['reason'])
        reason = task.limit_reason() or ('达到自动诊断12轮或12次调用预算' if turn >= 12 or task.calls >= 12 else '')
        retained = retained_reason()
        if incident and not retained and not reason:
            count = incident.advance(snapshot, history, evidence, max(0, 12-task.calls),
                                     on_read=lambda step, cat, res: record('read_dut_state', {'category': cat}, res, step))
            task.calls += count
            if count:
                refresh_index()
                history.append(dict(role='user', content=service.redactor.dumps({'新增材料索引': trace[-count:]})))
                persist()
            retained = retained_reason()
        exposed = ([PLAN_TOOL, search] + ([] if retained else tools)) if not reason else []
        if reason or retained:
            history.append(dict(role='user', content=reason or (retained + '，仅分析留存材料。')))
        reply = client.complete(history, exposed, stop)
        task.rounds += 1
        history = reply.history
        ids = [c.get('id') for c in reply.calls]
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            raise ValueError('本组调用编号无效，整组未执行')
        if stop.is_set():
            raise InterruptedError('诊断已取消')
        if not reply.calls or reason:
            if not reason and incident and incident.data().get('notes_version', 0) > snapshot.get('applied_notes', 0) and not retained:
                continue
            answer = plain_conclusion(client, reply, history, snapshot, stop)
            if snapshot.get('summary_issue'):
                service.emit('[AI诊断过程] 模型结论格式异常，已尝试无工具总结一次，原取证回执保留')
            retained = retained_reason()
            answer = normalize_summary(answer)
            review = assess(answer, trace, retained, material, actual_outputs)
            if (not reason and not retained and not reconsidered and tools and not snapshot.get('summary_issue')
                    and not task.limit_reason() and turn < 11 and task.calls < 12 and needs_review(review)):
                reconsidered = True
                decisions.append('当前判断尚需核对，寻找能够区分原因的独立证据')
                history.append(dict(role='user', content=service.redactor.dumps({
                    '复核要求': '优先换方向核查可能推翻当前判断的反例。已有证据足够或无可用检查时直接收束，明确限制。不要重复检查。',
                    '引用限制': review['limitations'], '已有检查': [item['tool'] for item in trace]})))
                persist()
                continue
            task.memory['assessment'] = snapshot['diagnostic_assessment'] = review
            answer = reviewed_answer(answer, review)
            persist(reason or retained or (review['level'] + '，模型已根据可用证据总结'))
            return answer
        if len(reply.calls) > 32:
            raise ValueError('单轮工具调用过多，整组未执行')
        for call in reply.calls:
            name = call.get('name')
            if not isinstance(call.get('id'), str) or not call['id']:
                raise ValueError('工具调用缺少关联编号')
            args = {}
            try:
                args = call.get('arguments')
                args = json.loads(args) if isinstance(args, str) else args
                if not isinstance(args, dict):
                    raise ValueError('工具参数无效')
                if task.calls >= 12 or task.limit_reason():
                    result = dict(status='skipped', dispatched=False, reason='达到取证停止条件')
                elif name == PLAN_TOOL['name']:
                    task.calls += 1
                    result = task.update_plan(args, set(material))
                    for note in task.memory['findings']:
                        if note not in notes:
                            notes.append(note)
                elif name not in allowed:
                    result = dict(error='当前任务未开放此工具', dispatched=False)
                    task.stalled += 1
                else:
                    task.calls += 1
                    cached = task.cached(name, args)
                    if cached:
                        result = cached
                    else:
                        direction = next((s['text'] for s in task.memory['steps'] if s['status']=='in_progress'),
                                         check_purpose(name, args))
                        if name == 'read_test_evidence':
                            query = args.get('query')
                            if set(args) != {'query'} or not isinstance(query, str) or not 1 <= len(query.strip()) <= 500:
                                raise ValueError('请输入本报告的材料编号或关键词')
                            hits = [(key, val) for key, val in searchable.items()
                                    if key == query or query.casefold() in val.casefold()][:4]
                            result = dict(matched=len(hits), history=[dict(id=k, text=excerpt_evidence(
                                v, query, limit=900, prefer_query=True)['text']) for k,v in hits])
                        elif retained_reason():
                            result = dict(status='skipped', dispatched=False, reason='仅分析留存现场')
                        else:
                            try:
                                result = (incident.read(name, args) if incident else
                                          service.monitor.execute(context, name, args, stop, executor))
                            except InterruptedError:
                                raise
                            except Exception as exc:
                                result = dict(error=str(exc), status='unknown')
                        if name == 'read_dut_state':
                            from src.services.ai_debug_service import READ_COMMANDS
                            result = dict(result, configured_read_command=READ_COMMANDS.get(args.get('category'), ''))
                        eid = record(name, args, result, direction)
                        result = dict(evidence_id=eid, result=material[eid], status=trace[-1]['status'],
                                      kind=trace[-1]['kind'], timing=trace[-1]['timing'])
                        if name != 'read_test_evidence':
                            evidence.append(service.redactor.object(dict(source=name, evidence_id=eid, result=material[eid])))
                            refresh_index()
                            result['线索'] = [hit for hit in snapshot['dut_analysis']['timeline']
                                               if hit.get('evidence_id') == eid]
            except (TypeError, KeyError, ValueError) as exc:
                result = dict(error=str(exc), dispatched=False)
                task.stalled += 1
            if name == PLAN_TOOL['name'] and isinstance(args, dict) and 'steps' in args and result.get('status') == '诊断计划已更新':
                directions = [s['text'] for s in args['steps'] if s['status'] == 'in_progress']
                if directions:
                    decisions.append('第%d轮检查方向 · ' % task.rounds + '、'.join(directions))
            elif result.get('dispatched') is False or result.get('previous') or result.get('error'):
                decisions.append(f"第{task.rounds}轮 {name} · " + str(result.get('reason') or result.get('error')
                                 or result.get('status'))[:300])
            decisions[:] = decisions[-32:]
            if task.stalled and not retained and not task.limit_reason():
                fresh = sorted(allowed - {x['tool'] for x in trace} - {'read_test_evidence'})
                if fresh:
                    result = dict(result, 复核提示='本方向未获新证据，若有助于区分原因，换独立来源。未核对的工具：' + '、'.join(fresh))
            history.append(client.tool_result(call, service.redactor.object(result)))
            persist()
    raise RuntimeError('诊断未正常收束')
