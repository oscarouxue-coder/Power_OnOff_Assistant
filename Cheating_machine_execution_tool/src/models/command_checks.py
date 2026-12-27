"""Saved business command checks and their shared reply matcher."""
import re


FILE_NAME = 'command_checks.json'
RULES = {'contains': '包含', 'not_contains': '不包含', 'equal': '等于'}
MAX_ITEMS = 100
MAX_CONDITIONS = 20
MAX_EXPECTED_LENGTH = 4096
_PROMPT = re.compile(r'^(?:[^\s@]+@[^\s]+(?::[^\r\n]*)?|[^\s#$>]+:[^\r\n]*)?[#$>]\s*$')
_DUT_ID = re.compile(r'[A-Za-z0-9_.:-]{1,80}\Z')
_ITEM_FIELDS = {'name', 'enabled', 'command', 'attempts', 'conditions'}


def defaults():
    return {'schema_version': 1, 'items': []}


def has_dut_expectations(item):
    return 'expected_by_dut' in item


def valid_dut_expectation(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_EXPECTED_LENGTH


def validate_item(value, *, allow_unconfigured=False):
    if not isinstance(value, dict) or set(value) - {'dut_ids', 'expected_by_dut'} != _ITEM_FIELDS:
        raise ValueError('命令检测项字段无效')
    name, command = value['name'], value['command']
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError('请填写检测名称（最多 100 字）')
    if (not isinstance(command, str) or not 1 <= len(command.strip()) <= 4096
            or any(ord(char) < 32 and char != '\t' for char in command)):
        raise ValueError('请填写单行检测命令（最多 4096 字）')
    if type(value['enabled']) is not bool or type(value['attempts']) is not int or not 1 <= value['attempts'] <= 99:
        raise ValueError('命令检测的总尝试次数须在 1～99 之间')
    conditions = value['conditions']
    if not isinstance(conditions, list) or not 1 <= len(conditions) <= MAX_CONDITIONS:
        raise ValueError('每条命令须填写 1～20 个判断条件')
    per_dut = has_dut_expectations(value)
    condition_fields = {'rule'} if per_dut else {'rule', 'expected'}
    for condition in conditions:
        if (not isinstance(condition, dict) or set(condition) != condition_fields
                or not isinstance(condition['rule'], str) or condition['rule'] not in RULES):
            raise ValueError('请为每个判断条件选择有效判据')
        if not per_dut and (not isinstance(condition['expected'], str)
                            or not 1 <= len(condition['expected'].strip()) <= MAX_EXPECTED_LENGTH):
            raise ValueError('请为每个判断条件填写判据和期望值（最多 4096 字）')
    dut_ids = value.get('dut_ids', [])
    if (not isinstance(dut_ids, list) or len(dut_ids) > 32
            or any(not isinstance(key, str) or not _DUT_ID.fullmatch(key) for key in dut_ids)):
        raise ValueError('命令检测的适用 DUT 无效')
    result = dict(name=name.strip(), command=command.strip(), enabled=value['enabled'], attempts=value['attempts'],
                  conditions=[dict(row) for row in conditions])
    if dut_ids:
        result['dut_ids'] = list(dict.fromkeys(dut_ids))
    if per_dut:
        expected = value['expected_by_dut']
        if not isinstance(expected, dict) or set(expected) != set(dut_ids):
            raise ValueError(f'命令检测「{result["name"]}」的逐 DUT 期望值与适用 DUT 不一致')
        if not dut_ids and not allow_unconfigured:
            raise ValueError(f'请为命令检测「{result["name"]}」选择适用 DUT 并填写逐台期望值')
        for values in expected.values():
            if (not isinstance(values, list) or len(values) != len(conditions)
                    or not all(valid_dut_expectation(text) for text in values)):
                raise ValueError(f'请补全命令检测「{result["name"]}」的逐 DUT 期望值（每项最多 4096 字）')
        result['expected_by_dut'] = {key: list(expected[key]) for key in result.get('dut_ids', ())}
    return result


def checks_for_channel(items, channel, dut_channels):
    applicable = []
    for item in items:
        keys = item.get('dut_ids', ())
        if has_dut_expectations(item):
            if not keys:
                raise ValueError(f'命令检测「{item["name"]}」缺少逐 DUT 期望值')
            for key in keys:
                if dut_channels.get(key) == channel:
                    resolved = {field: value for field, value in item.items() if field != 'expected_by_dut'}
                    resolved['conditions'] = [dict(row, expected=expected) for row, expected in zip(
                        item['conditions'], item['expected_by_dut'][key])]
                    applicable.append(resolved)
                    break
        elif not keys or any(dut_channels.get(key) == channel for key in keys):
            applicable.append(item)
    return tuple(applicable)


def validate(value, *, allow_unconfigured=False):
    if (not isinstance(value, dict) or set(value) != {'schema_version', 'items'}
            or type(value['schema_version']) is not int or value['schema_version'] != 1
            or not isinstance(value['items'], list) or len(value['items']) > MAX_ITEMS):
        raise ValueError('命令检测配置版本或检测项数量无效')
    return dict(schema_version=1, items=[validate_item(row, allow_unconfigured=allow_unconfigured)
                                         for row in value['items']])


def describe(item):
    if has_dut_expectations(item):
        rules = ' 且 '.join(RULES[row['rule']] for row in item['conditions'])
        return f'逐 DUT 期望值 · {rules}'
    return ' 且 '.join(f"{RULES[row['rule']]} {row['expected']!r}" for row in item['conditions'])


def is_prompt(line, prompt=''):
    return bool(_PROMPT.fullmatch(line.strip()) or (
        prompt.strip() and len(prompt.strip()) > 1 and line.strip() == prompt.strip()))


def output_value(reply, command, prompt=''):
    lines = reply.strip().splitlines()
    if lines:
        first = lines[0].strip()
        if first == command or first.endswith(command) and is_prompt(first[:-len(command)], prompt):
            lines.pop(0)
    if lines and is_prompt(lines[-1], prompt):
        lines.pop()
    return '\n'.join(lines).strip()


def matches(reply, item, prompt=''):
    actual = output_value(reply, item['command'], prompt)
    if not actual:
        return None
    for row in item['conditions']:
        rule, expected = row['rule'], row['expected']
        if rule == 'contains' and expected not in actual:
            return False
        if rule == 'not_contains' and expected in actual:
            return False
        if rule == 'equal' and actual != expected.strip():
            return False
    return True
