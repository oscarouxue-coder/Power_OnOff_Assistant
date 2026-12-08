"""Operator feedback for one interrupted model request, independent of device admission."""
from src.core.ai_client import ContextLengthError, ModelRequestTimeout, ModelServiceError
from src.models.ai_session_scope import dut_labels


_REASONS = {
    'request_timeout': ('模型请求超时', '请查看请求详情和执行日志。'),
    'read_timeout': ('模型回复超时', '可在「模型连接」中调整请求超时。'),
    'connect_timeout': ('连接模型网关超时', '请检查网关地址和网络连接。'),
    'connection': ('模型连接失败，无法连接网关', '请检查网关地址和网络连接。'),
    'stream_interrupted': ('模型回复流中断', '请检查网络和网关状态。'),
    'transport': ('模型回复传输异常', '请检查网络和网关状态。'),
    'context_limit': ('模型上下文超限', '请缩短输入或新建会话。'),
    'output_limit': ('模型回复达到输出上限', '可要求精简回复，或调整最大输出 Token。'),
    'content_filter': ('模型服务因内容过滤结束回复', '请调整问题。'),
    'invalid_response': ('模型回复格式异常', '请核对模型连接使用的接口协议。'),
    'service_error': ('模型服务返回错误', '请查看模型服务状态。'),
    'incomplete': ('模型服务提前结束回复', '可在请求详情中查看原因。'),
    'cancelled': ('已按操作停止模型回复', ''),
    'unknown': ('模型回复意外中断', '请查看请求详情和执行日志。'),
}


def model_failure(error, redactor, timeout=None):
    reason = getattr(error, 'reason', None)
    status = getattr(error, 'status_code', None)
    if isinstance(error, InterruptedError):
        reason = 'cancelled'
    elif isinstance(error, ContextLengthError):
        reason = 'context_limit'
    elif isinstance(error, ModelRequestTimeout):
        reason = reason or 'request_timeout'
    elif isinstance(error, ConnectionError):
        reason = 'connection'
    if isinstance(status, int) and 400 <= status <= 599:
        reason = 'http'
        title, advice = {
            401: ('模型认证失败', '请核对模型密钥。'),
            403: ('模型访问权限不足', '请核对当前密钥的模型权限。'),
            404: ('模型接口或模型不存在', '请核对接口地址和模型 ID。'),
            429: ('模型服务限流或额度不足', '请查看配额和限流状态。'),
        }.get(status, ('模型服务端错误', '请查看网关及上游服务状态。') if status >= 500
              else ('模型服务拒绝请求', '请核对请求配置。'))
        title += f'（HTTP {status}）'
    else:
        reason = reason if isinstance(reason, str) and reason in _REASONS else 'unknown'
        title, advice = _REASONS[reason]
        if reason in ('read_timeout', 'connect_timeout'):
            seconds = getattr(error, 'timeout', None) or timeout
            if seconds:
                title += f'（{seconds} 秒）'
    # Arbitrary parser/SDK exceptions can contain the provider's raw response.
    detail = redactor.text(str(error)) if isinstance(error, (ModelServiceError, InterruptedError)) else type(error).__name__
    return dict(reason=reason, title=title, advice=advice, technical=detail[:1000])


def device_receipts(actions, earlier_ids, upgrade_requested, channels, previous_job=False):
    """Correlate durable action receipts with this user turn. Never submit or poll a device."""
    receipts = []
    prior_write = previous_job
    for action in actions:
        params = action.get('params') or {}
        name = action['name']
        capability = params.get('capability_id') if name == 'execute_capability' else ''
        upgrade = name == 'start_firmware_upgrade' or capability == 'firmware.upgrade'
        result = action.get('result') or {}
        if not (upgrade or result.get('job_id') or name in ('execute_capability', 'run_dut_command', 'run_local_command')):
            continue
        if action['id'] in earlier_ids:
            prior_write |= result.get('dispatched') is not False
            continue
        label = '升级' if upgrade else '设备任务'
        arguments = params.get('arguments', params)
        targets = dut_labels(arguments.get('channel_ids') or channels)
        label = ' '.join(filter(None, (targets, label)))
        job = result.get('job_id')
        if job:
            receipts.append(dict(label=label, job=job, state='submitted'))
        elif result.get('dispatched') is False:
            receipts.append(dict(label=label, state='not_started'))
        else:
            receipts.append(dict(label=label, state='unconfirmed'))
    if not receipts and upgrade_requested:
        receipts.append(dict(label=' '.join(filter(None, (dut_labels(channels), '升级'))),
                             state='unconfirmed' if prior_write else 'not_started'))
    return receipts
