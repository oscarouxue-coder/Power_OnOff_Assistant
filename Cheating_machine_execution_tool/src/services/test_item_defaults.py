"""Store reusable check definitions separately from project configuration and results."""
import json
import uuid

from src.models.command_checks import (defaults as command_defaults, has_dut_expectations,
    validate as validate_commands, validate_item as validate_command)
from src.models.property_consistency import (capture_item, defaults as property_defaults, template_item,
    validate as validate_properties, validate_item as validate_property)
from src.services.project_store import atomic_json


FILE_NAME = 'test-item-defaults.json'
ITEM_GROUPS = ('command_items', 'property_items')
PROPERTY_FIELDS = ('label', 'template', 'selector', 'on_mismatch')


def _property_draft(fields):
    if not isinstance(fields, dict) or set(fields) != set(PROPERTY_FIELDS):
        raise ValueError('默认属性检查项格式无效')
    if not isinstance(fields['template'], str):
        raise ValueError('默认属性检查项模板无效')
    return validate_property(capture_item(dict(template_item(fields['template'], uuid.uuid4().hex),
        **fields, enabled=True)))


def _draft_items(value):
    if not isinstance(value, dict) or set(value) != {'schema_version', *ITEM_GROUPS}:
        raise ValueError('默认检查项模板格式无效')
    if type(value['schema_version']) is not int or value['schema_version'] != 1:
        raise ValueError('默认检查项模板版本不受支持')
    commands, properties = (value[group] for group in ITEM_GROUPS)
    if not isinstance(commands, list) or not isinstance(properties, list) or not (commands or properties):
        raise ValueError('默认检查项模板为空或格式无效')
    command_items = validate_commands(dict(command_defaults(), items=commands), allow_unconfigured=True)['items']
    if any(not item['enabled'] or item.get('dut_ids') or item.get('expected_by_dut') for item in command_items):
        raise ValueError('默认命令检查项的状态或适用 DUT 无效')
    property_items = validate_properties(dict(property_defaults(include_templates=False), enabled=bool(properties),
        items=[_property_draft(fields) for fields in properties]))['items']
    return dict(command_items=command_items, property_items=property_items)


def load_defaults(directory):
    with (directory / FILE_NAME).open(encoding='utf-8') as stream:
        return _draft_items(json.load(stream))


def save_defaults(directory, command_items, property_items):
    commands = []
    for row in command_items:
        if row['enabled'] is True:
            item = validate_command(row, allow_unconfigured=True)
            item.pop('dut_ids', None)
            if has_dut_expectations(item):
                item['expected_by_dut'] = {}
            commands.append(item)
    properties = [{key: row[key] for key in PROPERTY_FIELDS} for row in property_items if row['enabled'] is True]
    value = dict(schema_version=1, command_items=commands, property_items=properties)
    _draft_items(value)
    atomic_json(directory / FILE_NAME, value)
    return len(commands) + len(properties)
