"""Read-only operator guidance from an already published workbench snapshot."""
from collections import Counter
from dataclasses import replace
from pathlib import PureWindowsPath

from src.models.project_profile import COLLECTOR_LABELS


def named_paths(rows):
    """Append just enough of each path to distinguish equal names."""
    rows = tuple(rows)
    counts = Counter(name.casefold() for name, _ in rows)
    for name, directory in rows:
        if counts[name.casefold()] == 1 or not directory:
            yield name, directory
            continue
        path = PureWindowsPath(directory)
        peers = [PureWindowsPath(other) for title, other in rows
                 if title.casefold() == name.casefold() and other and other != directory]
        suffix = path
        for length in range(1, len(path.parts) + 1):
            suffix = PureWindowsPath(*path.parts[-length:])
            if all(suffix != PureWindowsPath(*peer.parts[-length:]) for peer in peers):
                break
        yield f'{name}（{suffix}）', directory


def project_captions(projects):
    projects = tuple(projects)
    captions = named_paths((p.name, p.directory) for p in projects)
    for project, (caption, _) in zip(projects, captions):
        display = caption if caption != project.name else ''
        yield project if display == project.display_name else replace(project, display_name=display)


def start_reason(project):
    if project.editor_open:
        return '请先保存或关闭当前配置窗口'
    if project.unresolved_tasks:
        return '历史任务状态待核实，请查看任务历史'
    if project.state in ('stopping', 'finishing'):
        return '正在收尾，请等待资源释放'
    if project.overview_task_count:
        return '当前项目有活动任务，请查看任务历史'
    if project.other_project_busy:
        return '其他项目有活动任务，请核对资源占用和并行条件'
    return project.state_text + '，请核对项目配置和任务记录'


def preparation(project):
    """Describe saved fields only. Never promote them to a hardware check."""
    if project.overview_task_count or project.can_stop or project.state in ('stopping', 'finishing'):
        return ''
    if project.unresolved_tasks:
        return '历史任务状态待核实'
    if project.dirty or project.editor_open:
        return '存在项目草稿或打开的配置窗口，请核对已保存版本'
    if project.saved_channel_bindings is None:
        return '无法读取已保存的通道配置'
    rows = [row for row in project.saved_channel_bindings if row.enabled]
    if not rows:
        return '已保存配置中没有启用的通道，请核对环境或旧项目目标'
    fields = [('网卡', 'vlan'), ('样机串口', 'port')]
    if project.project_type == 'power_cycle':
        fields.append(('电源映射', 'power_output'))
    missing = []
    if project.mapped_channels is not None:
        absent = [f'DUT{r.number:02d}' for r in rows if r.number not in project.mapped_channels]
        if absent:
            missing.append('未绑定样机 ' + '、'.join(absent))
    for name, field in fields:
        absent = [f'DUT{r.number:02d}' for r in rows if not getattr(r, field)]
        if absent:
            missing.append(f'{name}未填写 ' + '、'.join(absent))
    if missing:
        return f'已启用 {len(rows)} 个通道 · ' + ' · '.join(missing) + '（按需核对，未检测硬件）'
    return ''


def setup_summary(project):
    """A saved configuration says nothing about physical readiness."""
    if project.state != 'idle' or project.run_id or project.overview_task_count or project.attention_count:
        return ''
    if not project.directory:
        return project.progress_text
    if preparation(project):
        return '待核对项目配置' if not project.unresolved_tasks else '待核对历史任务'
    count = sum(row.enabled for row in project.saved_channel_bindings or ())
    return f'已配置 {count} 个通道 · 现场环境待检查'


def power_alert(project):
    """Use the same task-scoped evidence as the anomaly dialog, including older snapshots."""
    records = project.attention_records
    if records is None and project.project_type == 'power_cycle' and project.run_id and project.attention_count:
        from src.services.power_run_overview import power_attention_records
        records = power_attention_records(project)
    if not records:
        return ''
    record = records[0]
    channel = f'DUT{record.channel:02d}' if record.channel is not None else ''
    name = '' if channel and record.label.replace('-', '') == channel else record.label
    return ' · '.join(dict.fromkeys(filter(None, (name, channel, record.event, record.reason, record.time))))


def power_activity(project):
    if not project.overview_task_count and not project.can_stop:
        return project.finished_text
    states = Counter(row.state for row in project.channels if row.selected)
    return ' · '.join(f'{caption} {states[key]} 台' for key, caption in
                      (('running', '运行中'), ('retry', '正在重试'), ('success', '正常'))
                      if states[key])


def snapshot_summary(project):
    identity = project.configuration_identity
    if not identity:
        return '原批次完整配置目录不可用'
    revision = identity[2]
    if not revision or not project.saved_revision:
        return '配置版本待核实'
    state = '与已保存版本一致' if revision == project.saved_revision else '与已保存版本不同'
    return state + (' · 另有草稿' if project.dirty else '')


def review_channels(project):
    for row in project.saved_channel_bindings or ():
        if row.enabled and project.mapped_channels is not None and row.number not in project.mapped_channels:
            yield row.number
    for row in project.saved_channel_bindings or ():
        if row.enabled and (not row.vlan or not row.port or
                            project.project_type == 'power_cycle' and not row.power_output):
            yield row.number


def handover(project, timestamp):
    data = project.test_overview or {}
    lines = [f'项目：{project.caption} · {project.test_type}', f'快照时间：{timestamp}',
             '任务状态：' + project.state_text, '任务或批次：' + (project.run_id or '—')]
    if project.project_type == 'service_aging':
        if not project.run_id or project.run_id not in (data.get('job_id'), data.get('evidence_run_id')):
            lines.append('没有可核对的同批次观测')
        else:
            if data.get('target_hours'):
                lines.append(f"计划时长：{data['target_hours']} 小时")
            if data.get('elapsed_seconds') is not None:
                lines.append(f"监测时长：{data['elapsed_seconds']:.0f} 秒")
            if not data.get('rows'):
                lines.append('尚无业务观测记录')
            for row in data.get('rows', ()):
                state = {'healthy': '健康', 'abnormal': '异常', 'unknown': '未知'}.get(row.get('state'), '未知')
                if row.get('source') == 'unavailable':
                    state = '未接入'
                duration = f"{row['abnormal_seconds']:.0f} 秒" if row.get('checks') else '—'
                business = COLLECTOR_LABELS.get(row['collector'], row['collector'])
                lines.append(f"{row['label']} · {business} · {state} · 有效观测 {row['observed_seconds']:.0f} 秒 · 异常 {duration}")
            for row in data.get('dut_presence', ()):
                state = {'online': '在线', 'offline': '离线', 'unavailable': '未接入'}.get(row.get('state'), '未知')
                if not row.get('subscribed'):
                    state = '未接入'
                lines.append(f"{row.get('label') or row.get('dut_id', '—')} · 设备{state}")
    else:
        lines.extend(('进度：' + project.progress_text, '运行时长：' + project.elapsed,
                      f'累计成功：{project.success_text} · 历史失败：{project.failure_text} · 当前异常：{project.attention_text}'))
        if project.run_id:
            selected = [c for c in project.channels if c.selected]
            if selected and not project.channel_snapshot_label:
                lines.append(f'当前已选通道：{len(selected)} 个')
            retrying = [c for c in selected if c.state == 'retry']
            if retrying:
                lines.append('正在重试：' + '、'.join(f'DUT{c.number:02d}' for c in retrying))
        lines.extend(f'DUT{c.number:02d} · 已完成 {c.cycle} / {c.total if c.total is not None else "—"} 轮 · {c.stage}'
                     for c in project.channels if c.selected and c.cycle is not None)
        lines.extend(f'{r.time} {r.label} {r.event} {r.reason}' for r in project.attention_records or ())
    return '\n'.join(lines)
