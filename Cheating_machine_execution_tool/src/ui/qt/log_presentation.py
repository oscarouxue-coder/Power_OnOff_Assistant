"""Present operator log summaries and project DUT labels in the Qt live log."""
from dataclasses import replace
import re

from src.ui.main_log_filter import ai_main_log_tag, format_main_log_message, is_ai_log_message


AI_LEVELS = {'warning': 'WARN', 'error': 'ERROR', 'success': 'SUCCESS'}

# Match operator-generated labels, not arbitrary CH tokens in serial output,
# commands, filenames or WiFi credentials. A physical COM/CH is never a DUT.
_NUMBER = r'(?:0?[1-9]|1[0-6])'
_ENVELOPE = re.compile(r'^(?:\[[^\]\r\n]+\][ \t]*)*')
_LEGACY_DUT = re.compile(
    r'^(?P<lead>\*+[ \t]*|\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?:[ \t]*|'
    r'(?:初始化|请求|连接|获取|独立恢复结果：[ \t]*)?)'
    r'通道[ \t]*(?:【(?P<bracket>' + _NUMBER + r')】|(?P<number>' + _NUMBER + r')(?![0-9]))')
_COMMAND_ERROR_DUT = re.compile(r'在通道[ \t]*(?P<number>' + _NUMBER + r')(?![0-9])(?=[ \t]*[:：][ \t]*执行错误时发生异常)')
_PROJECT_DUT = re.compile(r'^(?P<lead>下发程控电源指令：|拒绝未登记)?项目(?:通道)?[ \t]+CH(?P<number>' + _NUMBER + r')(?![0-9A-Za-z_])')
_MAPPING_DUT = re.compile(r'(?P<lead>^|[、，=：][ \t]*)(?:项目[ \t]+)?CH(?P<number>' + _NUMBER + r')(?=[ \t]*→[ \t]*COM\d+/CH\d+)')
_MAPPING_HEADER = re.compile(r'^(?:启动旧 Start All 无GUI业务：|程控电源映射[ ：]|升级电源映射：|调用单次[^：\r\n]+服务：|程控电源已(?:上电|下电)：)')
_OPERATOR_CH = re.compile(r'^(?P<lead>(?:已打开|已确认|等待本机确认|已提交|已核对当前草稿和)[ \t]+)?CH(?P<number>' + _NUMBER + r')(?![0-9A-Za-z_])')
_OPERATOR_MODULES = ('[Qt通道续跑]', '[开关机运行日志]', '[本次 WiFi 连接日志]',
                     '[Qt项目信息]', '[批次结果]', '[aging_resume]')
_LEGACY_MODULES = ('[旧工具Logs]', '[执行开关机测试]', '[通道续跑]', '[WiFi测试]', '[WiFi日志]', '[pipeline]')
_NUMBER_LIST = r'\[(?P<numbers>' + _NUMBER + r'(?:, *' + _NUMBER + r')*)\]'
_DUT_LIST = re.compile(r'^(?P<lead>(?:初始化仅断电已勾选|开始启动已勾选|失败)通道：)' + _NUMBER_LIST)
_START_DUT_LIST = re.compile(r'(?P<lead>，通道=)' + _NUMBER_LIST + r'(?=，循环=\d+次$)')


def _dut_label(match):
    return f"DUT{int(match.group('number')):02d}"


def _format_dut_message(message):
    """Translate only known project-channel positions in the live presentation."""
    end = _ENVELOPE.match(message).end()
    prefix, body = message[:end], message[end:]
    header = _MAPPING_HEADER.match(body)
    if header:
        body = body[:header.end()] + _MAPPING_DUT.sub(
            lambda m: m.group('lead') + _dut_label(m), body[header.end():])
        if body.startswith('启动旧 Start All 无GUI业务：'):
            body = _START_DUT_LIST.sub(_format_dut_list, body, count=1)
    else:
        body, count = _PROJECT_DUT.subn(lambda m: (m.group('lead') or '') + _dut_label(m), body, count=1)
        if not count and any(module in prefix for module in _OPERATOR_MODULES):
            body, count = _OPERATOR_CH.subn(lambda m: (m.group('lead') or '') + _dut_label(m), body, count=1)
        if not count and any(module in prefix for module in _LEGACY_MODULES):
            body = _DUT_LIST.sub(_format_dut_list, body, count=1)
            match = _LEGACY_DUT.match(body)
            if match:
                number = int(match.group('bracket') or match.group('number'))
                lead = match.group('lead')
                if lead.startswith('*'):
                    lead = lead.rstrip() + ' '
                suffix = body[match.end():]
                if suffix and not suffix[0].isspace() and suffix[0] not in '：:，,。；;、/】)':
                    suffix = ' ' + suffix
                body = lead + f'DUT{number:02d}' + suffix
                if lead.startswith('*') and body.endswith('*******'):
                    body = body[:-7].rstrip() + ' *******'
            elif '[旧工具Logs]' in prefix:
                # Old command exception has the target after the actual command.
                body = _COMMAND_ERROR_DUT.sub(lambda m: '在' + _dut_label(m), body, count=1)
    return prefix + body


def _format_dut_list(match):
    return match.group('lead') + '、'.join(f'DUT{int(n):02d}' for n in match.group('numbers').split(','))


def project_live_log(entry):
    """Pure, thread-safe display projection. The caller persists the original."""
    if entry.raw:
        return entry
    if not is_ai_log_message(entry.message):
        message = _format_dut_message(entry.message)
        return replace(entry, message=message) if message != entry.message else entry
    try:
        message = format_main_log_message(entry.message)
    except (RecursionError, OverflowError):
        return entry
    if message is None:
        # A producer's explicit severity takes precedence over a known routine pattern.
        return entry if entry.level in ('WARN', 'ERROR') else None
    level = AI_LEVELS.get(ai_main_log_tag(message), entry.level)
    if entry.level == 'ERROR' or entry.level == 'WARN' and level != 'ERROR':
        level = entry.level
    return replace(entry, message=_format_dut_message(message), level=level)
