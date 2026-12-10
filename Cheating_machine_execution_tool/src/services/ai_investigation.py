"""Bounded, goal-directed Qt monitor investigation. No transport or permission grants."""
import json
import re
from datetime import datetime

from src.services.ai_diagnostic_task import DiagnosticTask, PLAN_TOOL, TASK_INSTRUCTIONS, outcome
from src.services.ai_evidence_analysis import excerpt_evidence


INSTRUCTIONS = "你是当前项目的自动监控诊断助手。只在已选通道和本次授权内执行只读检查。\n" + TASK_INSTRUCTIONS + """
目标是定位本轮测试失败的环节。复杂故障先列出要区分的可能性，选择能区分它们的检查。
每步写简短、可复核的检查目的；工具返回后引用证据编号说明支持、削弱哪个方向，必要时改变下一步。
已有快照可直接引用。配置期望、实际回显和业务错误信号分别解释。最终 power 标签不能证明供电故障。
没有同一时钟的时间戳，不把多个来源的告警写成确定因果。不用一次接口快照排除整个主机或网络。
源 IP 缺失先核对主机网卡；DUT 有回显就不能把该次匹配失败解释成发送失败。
说明定位到哪一层、尚缺什么、下一项最有用的检查。不要输出私下推理或猜测未经证实的根因。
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
        lines.append(f"{item['id']} {item['direction']} ｜ {item['tool']} {item['args']} ｜ {item['status']}\n"
                     + item['summary'])
    for decision in task.get('decisions', ()):
        lines.append('排查记录 · ' + decision)
    for finding in task.get('findings', ()):
        lines.append(f"方向判断（模型） · {finding['observation']} [{finding['evidence_id']}]")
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
    return '模型未能生成可核对的文字结论。已保留上方实际取证过程，根因待核实；可继续排查。'


def investigate(service, job, snapshot, client, history, tools, context, executor, stop, incident, records, evidence):
    """Use existing monitor dispatch for every live read. Local plan updates cannot execute actions."""
    goal = f"定位 DUT{job.target.channel:02d} 本轮测试失败的环节，给出证据和下一项检查"
    task = DiagnosticTask(goal)
    trace, notes, decisions = [], [], []
    snapshot['investigation_evidence'] = material = {}
    searchable = {}
    from src.models.ai_batch import READ_ONLY_TOOLS
    from src.services.ai_conversation_service import conversation_tools
    tools = [t for t in tools if t['name'] in READ_ONLY_TOOLS and t['name'] != 'read_test_evidence']
    search = next(t for t in conversation_tools(False, True) if t['name'] == 'read_test_evidence')
    allowed = {t['name'] for t in tools} | {search['name']}
    def persist(reason=''):
        if reason:
            task.memory.update(reason=reason, state='已收束')
        snapshot['diagnostic_task'] = dict(task.snapshot(), trace=list(trace), findings=list(notes), decisions=list(decisions))
        service.store.save_report(job.id, service.redactor.object(snapshot))

    def record(name, args, result, direction):
        eid = f"E{len(trace) + 1}"
        result = service.redactor.object(result)
        body = service.redactor.dumps(result)
        material[eid] = excerpt_evidence(body, goal, limit=6000)['text']
        if name != 'read_test_evidence':
            searchable[eid] = body[:150000]
        summary = excerpt_evidence(body, goal, limit=480)['text'][:600]
        status = outcome(result)
        task.record(name, args, result if status in ('已返回取证结果', '已有下发记录，结果已返回') else dict(result, error=status), eid)
        trace.append(dict(id=eid, direction=direction, tool=name, args=json.dumps(args, ensure_ascii=False)[:400],
                          status=status, summary=summary))
        service.emit(f"[AI诊断过程] DUT{job.target.channel:02d} {eid} {name} {status}")
        return eid

    for rec in records:
        # Keep source IDs for raw context and a compact index for the model and handoff.
        raw = {'evidence': rec['text'], 'timing': rec['timing']}
        if rec['source'] in ('read_pc_environment', 'read_serial_log'):
            try:
                raw = json.loads(rec['text'])
            except (TypeError, ValueError):
                pass
        record(rec['source'], {}, raw, '核对已有材料')
    if snapshot.get('check_facts'):
        record('挂测命令检查', {}, {'observations': facts_text(snapshot['check_facts']),
               'samples': snapshot['check_facts']}, '区分期望、实测与传输失败')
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
        retained = not service.run_active or bool(incident and incident.data().get('recovered'))
        if incident and not retained and not reason:
            count = incident.advance(snapshot, history, evidence, max(0, 12-task.calls),
                                     on_read=lambda step, cat, res: record('read_dut_state', {'category': cat}, res, step))
            task.calls += count
        exposed = ([PLAN_TOOL, search] + ([] if retained else tools)) if not reason else []
        if reason or retained:
            history.append(dict(role='user', content=reason or '现场已恢复或批次结束，仅分析留存材料。'))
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
            persist(reason or '模型已根据可用证据总结')
            answer = plain_conclusion(client, reply, history, snapshot, stop)
            if snapshot.get('summary_issue'):
                service.emit('[AI诊断过程] 模型结论格式异常，已尝试无工具总结一次，原取证回执保留')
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
                        elif not service.run_active or (incident and incident.data().get('recovered')):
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
                        result = dict(evidence_id=eid, result=material[eid])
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
            history.append(client.tool_result(call, service.redactor.object(result)))
            persist()
    raise RuntimeError('诊断未正常收束')
