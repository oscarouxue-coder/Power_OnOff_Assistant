"""Local operator tools. No project registration, draft writes or project selection."""
from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import re
import uuid

from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
from line_check_assistant.onu_registration_store import OnuRegistrationConfig, OnuRegistrationStore
from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettings, SampleUpgradeSettingsStore
from src.core.ai_credentials import WindowsCredentialCipher
from src.models.power_channel_mapping import resolve_power_bindings
from src.models.project import ProjectContext, ProjectIdentity
from src.services.project_store import atomic_json

TOOLS = dict(power='自动上/下电', upgrade='样机升级', parameter='写样机参数',
             onu='ONU注册', serial='串口日志', dut='DUT配置')
IDS = {'independent-' + key: key for key in TOOLS}
NETWORK = ('vlan_name', 'adapter_alias', 'network_card_ip', 'device_manage_ip', 'subnet_mask')
POWER = ('power_com', 'power_channel')
FIELDS = dict(power=POWER, serial=('serial_port',), dut=NETWORK, onu=(),
              upgrade=NETWORK + ('serial_port',) + POWER,
              parameter=NETWORK + ('serial_port', 'factory_device_host', 'factory_bind_ip'))


def defaults(kind):
    return dict(rows=[], settings={}, remember=False,
                serial=dict(baudrate=115200, bytesize=8, parity='N', stopbits=1))


def _settings(kind, directory):
    if kind == 'onu':
        return asdict(OnuRegistrationStore(directory / 'onu_registration.ini').load())
    if kind in ('power', 'serial'):
        return {}
    values = asdict(SampleUpgradeSettingsStore(directory / 'sample_upgrade_settings.ini').load())
    if kind == 'dut':
        return {key: values[key] for key in ('parameter_initial_username', 'parameter_initial_password')}
    return {key: value for key, value in values.items()
            if key.startswith('parameter_') == (kind == 'parameter') and key != 'power_operation'}


def import_saved(store, kind, path, expected=None):
    context = store.read_saved_context(path, expected_project_id=expected)
    directory = context.saved_root / 'Auto_power_on_off_tool/config'
    if not directory.is_dir():
        raise ValueError('项目已保存版本缺失，未加载配置')
    for name in ('network_card_ip.ini', 'sample_upgrade_settings.ini', 'onu_registration.ini'):
        if (directory / name).resolve() != directory / name:
            raise ValueError('项目配置文件不能通过链接重定向')
    if kind == 'onu' and not (directory / 'onu_registration.ini').is_file():
        raise ValueError('项目已保存版本中没有 ONU 配置')
    data = defaults(kind)
    data['import_source'] = f'{context.identity.name} · 版本 {context.identity.revision}'
    data['settings'] = _settings(kind, directory)
    if kind != 'onu':
        source = ChannelConfigStore(directory / 'network_card_ip.ini')
        rows = [c for c in source.load() if c.enabled]
        if not rows:
            raise ValueError('该项目没有已保存的启用通道')
        bindings = {}
        if kind in ('power', 'upgrade'):
            bindings = {b.project_channel: b for b in source.load_power_bindings()}
        for row in rows:
            number = int(row.section.split('_')[-1])
            values = {key: getattr(row, key) or '' for key in FIELDS[kind]}
            if number in bindings:
                values.update(power_com=bindings[number].port, power_channel=str(bindings[number].physical_channel))
            if kind == 'serial' and not values['serial_port']:
                from src.core.serial_transport import vlan_to_serial_port
                values['serial_port'] = vlan_to_serial_port(row.vlan_name)
            data['rows'].append(dict(values, number=number))
    return data


def validate_serial(serial):
    if (not isinstance(serial, dict) or set(serial) != {'baudrate', 'bytesize', 'parity', 'stopbits'}
            or serial['baudrate'] not in (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)
            or serial['bytesize'] not in (5, 6, 7, 8) or serial['parity'] not in ('N', 'E', 'O', 'M', 'S')
            or serial['stopbits'] not in (1, 1.5, 2)):
        raise ValueError('串口通信参数无效')


def channels(kind, rows):
    if kind == 'onu':
        return []
    if not 1 <= len(rows) <= 16:
        raise ValueError('请选择 1 至 16 个目标')
    result, numbers, ports = [], set(), set()
    for row in rows:
        number = int(row['number'])
        if not 1 <= number <= 16 or number in numbers:
            raise ValueError('目标编号须在 1 至 16 之间且不能重复')
        numbers.add(number)
        fields = {name: str(row.get(name, '')).strip() for name in FIELDS[kind]}
        c = ChannelConfig('channel_' + str(number), **fields)
        c.serial_port = c.serial_port.upper()
        if c.serial_port or kind == 'serial':
            if not re.fullmatch('COM[1-9][0-9]*', c.serial_port) or c.serial_port in ports:
                raise ValueError('请填写有效且不重复的样机串口，例如 COM101')
            ports.add(c.serial_port)
        if kind == 'serial':
            c.vlan_name = 'dut' + str(number).zfill(2)
        elif kind != 'power':
            c.vlan_name = c.vlan_name or c.adapter_alias
            c.adapter_alias = c.adapter_alias or c.vlan_name
            if not c.adapter_alias:
                raise ValueError('请选择目标网卡')
        result.append(c)
    bindings = resolve_power_bindings(result)
    if kind == 'power' and not bindings:
        raise ValueError('请选择电源串口和物理通道')
    if any(b.port.upper() in ports for b in bindings):
        raise ValueError('电源串口与样机串口不能相同')
    return result


class ToolPreferences:
    def __init__(self, directory, kind, cipher=None):
        self.kind = kind
        parent = Path(directory).resolve() / 'independent_tools' / TOOLS[kind].replace('/', '')
        if parent.resolve() != parent:
            raise ValueError('独立工具目录不能通过链接重定向')
        self.directory = parent
        self.path = parent / 'config/settings.json'
        if self.path.resolve() != self.path or (parent / 'logs').resolve() != parent / 'logs':
            raise ValueError('独立配置和日志目录不能通过链接重定向')
        self.cipher = cipher or WindowsCredentialCipher()

    def read(self):
        if not self.path.exists():
            return defaults(self.kind)
        try:
            values = json.loads(self.path.read_text(encoding='utf-8'))
            settings = values['settings']
            if not isinstance(settings, dict) or type(values['remember']) is not bool:
                raise ValueError
            if any('password' in key.lower() for key in settings):
                raise ValueError
            for key, value in values.pop('protected', {}).items():
                if not values['remember'] or 'password' not in key.lower():
                    raise ValueError
                settings[key] = self.cipher.decrypt(base64.b64decode(value, validate=True), self.kind + '/' + key)
            schema = asdict(OnuRegistrationConfig() if self.kind == 'onu' else SampleUpgradeSettings())
            if any(key not in schema or type(value) is not type(schema[key]) for key, value in settings.items()):
                raise ValueError
            rows = values['rows']
            if not isinstance(rows, list) or any(type(row['number']) is not int or
                    any(not isinstance(row.get(name, ''), str) for name in FIELDS[self.kind]) for row in rows):
                raise ValueError
            channels(self.kind, rows)
            if self.kind == 'serial':
                validate_serial(values['serial'])
            return values
        except (AttributeError, KeyError, OSError, TypeError, ValueError, RuntimeError):
            data = defaults(self.kind)
            data['warning'] = '本机配置或凭据无法读取，请重新填写。原记录保留至下次主动保存'
            return data

    def save(self, data):
        values = deepcopy(data)
        values.pop('import_source', None)  # Session provenance never belongs to the next launch.
        protected = {}
        for key in tuple(values['settings']):
            if 'password' in key.lower():
                value = values['settings'].pop(key)
                if values['remember'] and value:
                    encrypted = self.cipher.encrypt(value, self.kind + '/' + key)
                    protected[key] = base64.b64encode(encrypted).decode('ascii')
        atomic_json(self.path, dict(values, protected=protected))


class ToolContext(ProjectContext):
    """Scope for existing task services, with only non-secret channel data on disk."""
    def __init__(self, workspace, kind, data):
        self.kind = kind
        self.preferences = ToolPreferences(workspace.directory, kind)
        self.data = deepcopy(data)
        rows = channels(kind, data['rows'])
        if kind == 'serial':
            validate_serial(data['serial'])
        elif kind == 'onu':
            self.onu_settings()
        else:
            SampleUpgradeSettings(**data['settings'])
        now = datetime.now()
        session = uuid.uuid4().hex
        root = self.preferences.directory / 'logs' / now.strftime('%Y-%m-%d') / (now.strftime('%H%M%S-') + session[:10])
        super().__init__(root, ProjectIdentity('independent-' + kind, '独立模式', session), workspace.projects.source_root)
        if self.config_dir.resolve() != self.config_dir:
            raise ValueError('独立运行目录不可用')
        self.config_dir.mkdir(parents=True)
        self.history.mkdir()
        if rows:
            ChannelConfigStore(self.config_dir / 'network_card_ip.ini').save_selected_environment(rows, '')
        self.version = 0
        self.remember_on_save = None

    @property
    def saved_root(self):
        return self.working_root

    @property
    def upgrade_settings(self):
        return asdict(SampleUpgradeSettings(**self.data['settings'])) if self.kind in (
            'upgrade', 'dut', 'parameter') else asdict(SampleUpgradeSettings())

    def onu_settings(self):
        return OnuRegistrationConfig(**self.data['settings'])

    def save_settings(self, changes, remember=None):
        candidate = deepcopy(self.data)
        candidate['settings'].update(changes)
        if remember is None:
            remember = self.remember_on_save
        if remember is not None:
            candidate['remember'] = remember
        self.preferences.save(candidate)
        self.data = candidate
        self.version += 1


def archive_events(directory, batch):
    # Called by the existing bounded writer, never by the UI or serial readers.
    from collections import defaultdict
    output = defaultdict(list)
    for stamp, entry in batch:
        kind = IDS.get(entry.project_id)
        if kind:
            day = stamp[:10]
            output[(kind, day)].append(f'{stamp} [{entry.level}] {entry.job_id} {entry.message}\n')
    for (kind, day), lines in output.items():
        target = ToolPreferences(directory, kind).directory / 'logs' / day / 'execution.log'
        if target.resolve() != target:
            raise ValueError('工具日志目录不能通过链接重定向')
        target.parent.mkdir(exist_ok=True, parents=True)
        with target.open('a', encoding='utf-8') as stream:
            stream.writelines(lines)


class ToolResources:
    """Register physical outputs for the lifetime of an actual device lease only."""
    def __init__(self, workspace, context):
        self.shared = workspace.resources
        self.context = context
        self.registrations = {}

    @property
    def automatic_recovery(self):
        return self.shared.automatic_recovery

    def acquire(self, owner, project_id, label, keys):
        from src.services.workspace_resources import power_registration_owner, power_binding_keys

        outputs = {key for key in keys if key.startswith('power-channel:')}
        if outputs:
            store = ChannelConfigStore(self.context.config_dir / 'network_card_ip.ini')
            if not outputs.issubset(power_binding_keys(store.load_power_bindings())):
                raise ValueError('电源映射已变化，请重新核对')
            for key in sorted(outputs):
                registration = power_registration_owner(project_id, key)
                self.shared.acquire(registration, project_id, TOOLS[self.context.kind] + ' · ' + label, (key,))
                self.registrations.setdefault(owner, set()).add(registration)
        self.shared.acquire(owner, project_id, TOOLS[self.context.kind] + ' · ' + label, keys)

    def release(self, owner, uncertain=False):
        self.shared.release(owner, uncertain)
        for registration in self.registrations.pop(owner, ()):
            self.shared.release(registration)

    def resolve(self, owner):
        self.shared.resolve(owner)

    def extend_adapter_owner(self, owner, bindings):
        return self.shared.extend_adapter_owner(owner, bindings)
