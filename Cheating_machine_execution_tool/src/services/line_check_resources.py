"""Network reservations shared by the job issuer and Qt line-check preview."""
from ipaddress import IPv4Address, ip_address
import sqlite3

from line_check_assistant.network_ops import adapter_alias_from_display, factory_bind_ip_for
from src.core.host_resource_lock import physical_key
from src.core.serial_transport import vlan_to_serial_port
from src.core.wireless_ip import adapters_ipv4
from src.models.project_profile import dut_resource_keys
from src.models.project_review import ReviewRequired
from src.models.wifi_test_models import WifiEnvironmentError
from src.services.project_profile_store import read_project_profile


def source_keys(*addresses):
    """Remote management addresses are deliberately not host resources."""
    return tuple(sorted({'source-ip:' + str(ip_address(value.strip()))
                         for value in addresses if value and value.strip()}))


def channel_source_keys(channels, *, factory=False, overrides=None):
    supplied = {number: value for number, key, value in getattr(overrides, 'values', ()) if key == 'bind_ip'}
    addresses = [supplied.get(int(c.section.rsplit('_', 1)[1]), c.network_card_ip) for c in channels]
    if factory:
        addresses.extend(c.factory_bind_ip or factory_bind_ip_for(c.network_card_ip) for c in channels)
    return source_keys(*addresses)


def project_dut_keys(project, numbers, profile=None):
    if profile is None and project is None:
        return ()
    if profile is None:
        profile = read_project_profile(project.saved_root / 'Auto_power_on_off_tool/config')
    return dut_resource_keys(profile['duts'], numbers) if profile else ()


def channel_port(channel):
    try:
        return channel.serial_port or vlan_to_serial_port(
            adapter_alias_from_display(channel.vlan_name or channel.adapter_alias).lower())
    except ValueError:
        return ''


def _alias(channel):
    return adapter_alias_from_display(channel.adapter_alias or channel.vlan_name).casefold()


def _requested(project, channels, aliases, interfaces):
    """Describe the complete batch, including addresses overwritten by a static IP change."""
    keys = {}
    seen_adapters, seen_sources = set(), set()
    numbers = []
    for row in channels:
        number = int(row.section.rsplit('_', 1)[1])
        numbers.append(number)
        alias = _alias(row)
        if not alias or not row.network_card_ip:
            raise ValueError(f'DUT{number:02d} 未配置网卡或本机源 IP')
        guid = aliases.get(alias, '').strip('{}').casefold()
        source = IPv4Address(row.network_card_ip.strip())
        if source.is_unspecified or source.is_loopback or source.is_multicast or int(source) == 0xffffffff:
            raise ValueError(f'DUT{number:02d} 本机源 IP 无效')
        if (guid or alias) in seen_adapters or source in seen_sources:
            raise ValueError(f'DUT{number:02d} 与本批其他通道重复使用网卡或本机源 IP')
        seen_adapters.add(guid or alias)
        seen_sources.add(source)
        label = '网卡 ' + adapter_alias_from_display(row.adapter_alias or row.vlan_name)
        keys['adapter:' + alias] = label
        if guid:
            keys['adapter:' + guid] = label
        keys['source-ip:' + str(source)] = '本机源 IP ' + str(source)
        port = channel_port(row)
        if port:
            keys[physical_key('serial:' + port)] = '样机串口 ' + port.upper()
        for nic in interfaces:
            name = nic['name'].casefold()
            identity = nic['guid'].casefold().strip('{}')
            if guid and (name == alias) != (identity == guid):
                raise ValueError(label + ' 身份已变化，请刷新网卡后重试')
            for address, _ in nic['addresses']:
                if name == alias:
                    keys['source-ip:' + address] = '本机源 IP ' + address
                elif address == str(source):
                    raise ValueError(f'本机源 IP {source} 已配置在另一张网卡 {nic["name"]} 上')
    for key in project_dut_keys(project, numbers):
        keys[physical_key(key)] = '所选样机'
    return keys


def _conflict(keys, entries, project_id):
    held = {entry.resource_key: entry for entry in entries
            if entry.project_id != project_id or entry.state == 'unresolved'}
    for key, label in keys.items():
        entry = held.get(key)
        if not entry and key.startswith('serial:'):
            prefix = 'power-channel:' + key.partition(':')[2] + ':'
            entry = next((v for k, v in held.items() if k.startswith(prefix)), None)
        if entry:
            owner = f'项目“{entry.project_name}”' if entry.project_name else '其他任务'
            if entry.state == 'unresolved':
                return f'{label} 受{owner}保护，请核实任务状态'
            return f'{label} 正由{owner}使用，请等待资源释放'
    return ''


def line_check_blocker(project, channels, aliases, entries):
    """Project known conflicts without polling hardware on each refresh."""
    try:
        return _conflict(_requested(project, channels, aliases, ()), entries, project.identity.project_id)
    except (ValueError, OSError) as error:
        return '无法核实环境检查资源：' + str(error)


def verify_line_check(project, channels, coordinator, aliases):
    """Refresh source ownership at preview, confirmation and inside the acquired lease."""
    return verify_network_resources(project, channels, coordinator, aliases, '环境检查')


def verify_network_resources(project, channels, coordinator, aliases, operation):
    """Check the intended static IP and the addresses a network operation can replace."""
    try:
        entries = coordinator.lease_entries()
        keys = _requested(project, channels, aliases, ())
        reason = _conflict(keys, entries, project.identity.project_id)
        if not reason:
            keys = _requested(project, channels, aliases, adapters_ipv4())
            reason = _conflict(keys, entries, project.identity.project_id)
    except (OSError, ValueError, WifiEnvironmentError, sqlite3.Error) as error:
        raise ReviewRequired('inventory_pending', '无法核实' + operation + '资源：' + str(error), 'inventory') from error
    if reason:
        raise ReviewRequired('resource_busy', reason, 'inventory')
    return tuple(keys)
