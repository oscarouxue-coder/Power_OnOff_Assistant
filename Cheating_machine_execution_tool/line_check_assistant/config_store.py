from __future__ import annotations

import configparser
from dataclasses import dataclass
from pathlib import Path
from typing import List
from contextlib import contextmanager
import threading
import uuid
from weakref import WeakValueDictionary
from src.core.host_resource_lock import HostResourceLock
from src.models.power_channel_mapping import resolve_power_bindings

_CONFIG_LOCKS = WeakValueDictionary()
_CONFIG_LOCK_GUARD = threading.RLock()


DEFAULT_SUBNET_MASK = "255.255.255.0"
# 未配置程控电源时保持空值：业务流程会跳过上下电，而不是擅自使用 COM101。
DEFAULT_POWER_SERIAL_PORT = ""
POWER_SUPPLY_SECTION = "power_supply"


@dataclass
class ChannelConfig:
    section: str
    vlan_name: str = ""
    adapter_alias: str = ""
    serial_port: str = ""
    network_card_ip: str = ""
    device_manage_ip: str = ""
    subnet_mask: str = DEFAULT_SUBNET_MASK
    # 样机进入工厂模式（ppctl set FACTORY_MODE=1 + firstboot -yr 重启之后），
    # 管理 IP 会切到另一网段（例如 192.168.29.1），PC 端 VLAN 网卡也需要切到该网段。
    # telnet 写参必须配置这两个字段；缺失则在启动批量写参时被预校验拒绝。
    factory_device_host: str = ""
    factory_bind_ip: str = ""
    enabled: bool = True
    # None denotes an old-format row; explicit empty strings mean no binding.
    power_com: str | None = None
    power_channel: str | None = None

    @property
    def label(self) -> str:
        return self.section.replace("channel_", "通道 ")


from src.models.project_task import ScopedConfigPath


class ChannelConfigStore:
    config_path = ScopedConfigPath()
    def __init__(self, config_path: Path):
        self.config_path = config_path

    def _read_parser(self, *, required=False):
        parser = configparser.ConfigParser()
        parser.optionxform = str
        if required:
            with self.config_path.open(encoding='utf-8') as source:
                parser.read_file(source)
        else:
            parser.read(self.config_path, encoding="utf-8")
        return parser

    @staticmethod
    def _explicit_mapping(parser):
        version = parser.get(POWER_SUPPLY_SECTION, 'mapping_version', fallback='')
        if version and version != '2':
            raise ValueError('无法识别的程控电源映射版本')
        return bool(version) or any(
            parser.has_option(section, 'power_com') or parser.has_option(section, 'power_channel')
            for section in parser.sections() if section.lower().startswith('channel_'))

    def load(self) -> List[ChannelConfig]:
        return self._load_channels(self._read_parser())

    @staticmethod
    def _load_channels(parser) -> List[ChannelConfig]:

        channels: List[ChannelConfig] = []
        for section in parser.sections():
            if not section.lower().startswith("channel_"):
                continue
            channels.append(
                ChannelConfig(
                    section=section,
                    vlan_name=parser.get(section, "vlan_name", fallback=""),
                    adapter_alias=parser.get(section, "adapter_alias", fallback=""),
                    serial_port=parser.get(section, "serial_port", fallback="").strip().upper(),
                    network_card_ip=parser.get(section, "network_card_ip", fallback=""),
                    device_manage_ip=parser.get(section, "device_manage_ip", fallback=""),
                    subnet_mask=parser.get(section, "subnet_mask", fallback=DEFAULT_SUBNET_MASK),
                    factory_device_host=parser.get(section, "factory_device_host", fallback=""),
                    factory_bind_ip=parser.get(section, "factory_bind_ip", fallback=""),
                    enabled=parser.getboolean(section, "enabled", fallback=True),
                    power_com=parser.get(section, 'power_com', fallback=None),
                    power_channel=parser.get(section, 'power_channel', fallback=None),
                )
            )

        return sorted(channels, key=_channel_sort_key)

    def load_power_serial_port(self) -> str:
        parser = self._read_parser()
        if self._explicit_mapping(parser):
            raise ValueError('此项目使用独立电源映射，禁止通过旧统一 COM 入口读取或执行')
        # 空值表示“不使用程控电源”，必须原样保留，不能在读取时又回填默认 COM101。
        return parser.get(POWER_SUPPLY_SECTION, "serial_port", fallback=DEFAULT_POWER_SERIAL_PORT).strip()

    def load_power_bindings(self):
        """Resolve legacy COM/same-number or explicit bindings without mutating INI."""
        return self.load_channels_with_power_bindings()[1]

    def load_channels_with_power_bindings(self, *, required=False):
        """Read channel selection, wiring and power mappings from one INI image."""
        parser = self._read_parser(required=required)
        channels = self._load_channels(parser)
        bindings = resolve_power_bindings(channels,
            parser.get(POWER_SUPPLY_SECTION, 'serial_port', fallback=''),
            explicit=self._explicit_mapping(parser))
        return channels, bindings

    def has_independent_power_mapping(self) -> bool:
        return self._explicit_mapping(self._read_parser())

    def save(self, channels: List[ChannelConfig], power_serial_port: str = DEFAULT_POWER_SERIAL_PORT) -> None:
        with self.transaction():
            if self._explicit_mapping(self._read_parser()) or any(
                    row.power_com is not None or row.power_channel is not None for row in channels):
                raise ValueError('独立电源映射不能通过旧统一 COM 保存入口覆盖')
            self._save_values(channels, power_serial_port)

    def save_power_mapping(self, channels: List[ChannelConfig]) -> None:
        """Explicit-format writer; validate entire project before atomic publication."""
        with self.transaction():
            self._explicit_mapping(self._read_parser())
            resolve_power_bindings(channels, explicit=True)
            self._save_values(channels, '', explicit=True)

    def save_selected_environment(self, channels: List[ChannelConfig], legacy_port: str) -> None:
        """Mapping-aware editor only; preserve format even when all channels are cleared."""
        explicit = self.has_independent_power_mapping() or any(
            row.power_com is not None or row.power_channel is not None for row in channels)
        selected = [row for row in channels if row.enabled]
        if explicit:
            if legacy_port:
                raise ValueError('独立电源映射不能混用统一 COM')
            self.save_power_mapping(selected)
        else:
            self.save(selected, legacy_port)

    @contextmanager
    def transaction(self):
        identity = str(self.config_path.resolve()).casefold()
        with _CONFIG_LOCK_GUARD:
            lock = _CONFIG_LOCKS.setdefault(identity, threading.RLock())
        with lock, HostResourceLock(['configuration:' + identity]):
            yield

    def _save_values(self, channels: List[ChannelConfig], power_serial_port: str, *, explicit=False) -> None:
        parser = configparser.ConfigParser()
        parser.optionxform = str
        parser[POWER_SUPPLY_SECTION] = {
            # 空值是有效配置：后续业务跳过程控电源操作。
            "serial_port": (power_serial_port or "").strip().upper(),
        }
        if explicit:
            parser[POWER_SUPPLY_SECTION]['mapping_version'] = '2'

        for channel in sorted(channels, key=lambda item: _channel_sort_key(item.section)):
            parser[channel.section] = {
                "vlan_name": channel.vlan_name,
                "adapter_alias": channel.adapter_alias,
                "serial_port": (channel.serial_port or "").strip().upper(),
                "network_card_ip": channel.network_card_ip,
                "device_manage_ip": channel.device_manage_ip,
                "subnet_mask": channel.subnet_mask or DEFAULT_SUBNET_MASK,
                "factory_device_host": channel.factory_device_host,
                "factory_bind_ip": channel.factory_bind_ip,
                "enabled": "1" if channel.enabled else "0",
            }
            if explicit:
                parser[channel.section]['power_com'] = (channel.power_com or '').strip().upper()
                parser[channel.section]['power_channel'] = str(channel.power_channel or '').strip()

        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.config_path.with_name(self.config_path.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            with temporary.open('w', encoding='utf-8') as file:
                parser.write(file)
            temporary.replace(self.config_path)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def _channel_sort_key(value: object) -> int:
    section = value.section if isinstance(value, ChannelConfig) else str(value)
    try:
        return int(section.lower().replace("channel_", ""))
    except ValueError:
        return 9999
