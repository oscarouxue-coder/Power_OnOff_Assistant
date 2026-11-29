"""Optional configuration inputs for a project that has no project directory yet."""
from src.models.qt_configuration import ConfigurationDraft
from src.services.qt_channel_configuration import channel_environment
from .channel_configuration_dialog import ChannelConfigurationDialog


def environment_editor(parent):
    return ChannelConfigurationDialog(ConfigurationDraft('', '', '', '', channel_environment()), parent, embedded=True)


def environment_inputs(editor):
    channels = editor._input()
    assignments = {row['dut_id']: row['number'] for row in channels.pop('assignments', ())}
    return dict(channels=channels, assignments=assignments,
                visible_rows=[row.number for row in editor.rows],
                details=[dict(number=number, **fields) for number, fields in editor.dut_edits.items()])


def restore_environment(editor, kind, request, duts):
    values = channel_environment()
    request = request or {}
    channels = request.get('channels', {})
    values.update(device_ip=channels.get('device_ip', ''), power_serial_port=channels.get('power_serial_port', ''),
                  service_aging=kind == 'service_aging',
                  unbound_duts=[dut for dut in duts if dut.get('channel') is None],
                  dut_details={dut['channel']: dut for dut in duts if dut.get('channel') is not None})
    for row in channels.get('rows', ()):
        number = row['number']
        if type(number) is not int or not 1 <= number <= len(values['channels']):
            raise ValueError('向导草稿的通道编号无效')
        slot = values['channels'][number - 1]
        slot.update({key: row[key] for key in ('enabled', 'vlan_name', 'serial_port', 'power_com', 'power_channel')
                     if key in row})
    if 'visible_rows' in request:
        values['configured_channel_numbers'] = request['visible_rows']
    editor.set_draft(ConfigurationDraft('', '', '', '', values))
    editor.dut_edits = {row['number']: {k: v for k, v in row.items() if k != 'number'}
                        for row in request.get('details', channels.get('dut_details', ()))}
    for key, number in request.get('assignments', {}).items():
        if key in editor.assignments:
            box = editor.assignments[key]
            box.setCurrentIndex(max(0, box.findData(number)))


def environment_summary(request, *, aging):
    channels = request['channels'] if request else {}
    selected = [row for row in channels.get('rows', ()) if row['enabled']]
    if not selected:
        return ['启用通道：无']
    lines = ['管理 IP：' + (channels.get('device_ip') or '未填写'), f'启用通道：{len(selected)}']
    for row in selected:
        fields = [f"DUT{row['number']:02d}", row['vlan_name'] or '未配置 VLAN',
                  row['serial_port'] or '按 VLAN 映射串口']
        if not aging:
            port = row.get('power_com', channels.get('power_serial_port'))
            output = row.get('power_channel', row['number'])
            fields.append(f'电源 {port}/CH{output}' if port and output else '未配置程控电源')
        lines.append(' · '.join(fields))
    return lines
