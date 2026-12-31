"""Expand voice account assignments by DUT number before device execution."""
import re

from src.models.ai_session_scope import dut_label
from src.models.capabilities import CapabilityError, object_schema
from src.services.dut_management_patch import VOICE_FIELDS, has_value, masked_password


SEQUENCE_FIELDS = ('display_name', 'auth_username')
ACCOUNT_FIELDS = (*SEQUENCE_FIELDS, 'auth_password')
_TEXT = dict(type='string', maxLength=4096)
_RULE = object_schema(dict(template=_TEXT, start=dict(type='integer', minimum=0, maximum=4095),
    length=dict(type='integer', minimum=1, maximum=4096),
    step=dict(type='integer', minimum=1, maximum=2147483647)), ('template', 'start', 'length', 'step'))
VOICE_BATCH_SCHEMA = object_schema(dict(
    rules=object_schema({field: _RULE for field in SEQUENCE_FIELDS}),
    assignments=dict(type='array', minItems=1, maxItems=16,
        items=object_schema(dict(number=dict(type='integer', minimum=1, maximum=16),
                                 **{field: _TEXT for field in ACCOUNT_FIELDS}), ('number',))),
), ('rules', 'assignments'))


def voice_sequence_value(rule, number):
    template, start, length, step = (rule[key] for key in ('template', 'start', 'length', 'step'))
    end = start + length
    digits = template[start:end]
    if end > len(template) or not re.fullmatch(r'[0-9]+', digits):
        raise ValueError('请选择连续数字作为递增位置')
    value = str(int(digits) + (number - 1) * step)
    if len(value) > length:
        raise ValueError('递增结果超出所选数字位宽')
    return template[:start] + value.zfill(length) + template[end:]


def voice_account_values(common, rules, assignment):
    """Missing overrides inherit. An explicit empty string skips that field."""
    number = assignment['number']
    values = {}
    for field in ACCOUNT_FIELDS:
        try:
            generated = voice_sequence_value(rules[field], number) if field in rules else common.get(field, '')
        except ValueError as error:
            raise CapabilityError('invalid_parameters', f'{dut_label(number)} · {VOICE_FIELDS[field]}：{error}') from None
        value = assignment.get(field, generated)
        if value and (not has_value(value) or (field == 'auth_password' and masked_password(value))):
            raise CapabilityError('invalid_parameters', f'{dut_label(number)} · 请填写有效的{VOICE_FIELDS[field]}')
        if value:
            values[field] = value
    return values


def voice_batch_settings(common, batch, numbers):
    rows = {row['number']: row for row in batch['assignments']}
    if set(rows) != set(numbers) or len(rows) != len(batch['assignments']):
        raise CapabilityError('target_changed', '语音分配须与本次选中的 DUT 一一对应')
    shared = {key: value for key, value in common.items() if key not in ACCOUNT_FIELDS}
    return tuple(dict(shared, **voice_account_values(common, batch['rules'], rows[number])) for number in numbers)
