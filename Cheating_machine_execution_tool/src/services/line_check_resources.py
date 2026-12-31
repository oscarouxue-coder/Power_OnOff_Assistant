"""Network reservations shared by the job issuer and Qt line-check preview."""
from ipaddress import IPv4Address, ip_address
import sqlite3

from line_check_assistant.network_ops import adapter_alias_from_display, factory_bind_ip_for
from src.core.host_resource_lock import physical_key
from src.core.serial_transport import vlan_to_serial_port
from src.core.wireless_ip import adapters_ipv4, adapters_ipv6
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


def channel_resource_keys(project, channels, *, profile=None, serial_only=False, factory=False, overrides=None):
    numbers = tuple(int(channel.section.rsplit('_', 1)[1]) for channel in channels)
    keys = list(project_dut_keys(project, numbers, profile))
    if not serial_only:
        keys.extend(channel_source_keys(channels, factory=factory, overrides=overrides))
    for channel in channels:
        if not serial_only and _alias(channel):
            keys.append('adapter:' + _alias(channel))
        port = channel_port(channel)
        if port:
            keys.append('serial:' + port.upper())
        elif serial_only:
            raise ReviewRequired('invalid_target', '串口日志所选通道缺少样机串口', 'channels', 'port')
    return tuple(keys)


def power_resource_keys(project, coordinator, snapshot, numbers):
    from line_check_assistant.config_store import ChannelConfig
    from src.models.power_channel_mapping import resolve_power_bindings
    from src.services.workspace_resources import power_binding_keys, power_registration_enabled
    try:
        mappings = tuple(binding for binding in resolve_power_bindings(
            [ChannelConfig(**row) for row in snapshot['channels']], snapshot.get('power_serial_port', ''))
            if binding.project_channel in numbers)
    except ValueError as error:
        raise ReviewRequired('invalid_target', str(error), 'channels', 'power') from error
    if (coordinator is not None and coordinator.automatic_recovery and project is not None
            and power_registration_enabled(project.saved_root / 'Auto_power_on_off_tool/config')):
        return power_binding_keys(mappings)
    return tuple('power:' + binding.port for binding in mappings)


def olt_resource_keys(scopes):
    keys = list(source_keys(*(scope['source_ip'] for scope in scopes)))
    for scope in scopes:
        keys.append('olt:' + scope['host'])
        if scope['target'] != 'OLT':
            keys.append('pon:' + scope['host'] + ':' + scope['target'])
    return tuple(dict.fromkeys(keys))


def diagnostic_resource_keys(project, target, *, serial_only=False):
    keys = list(project_dut_keys(project, (target.channel,)))
    if target.vlan:
        keys.append('adapter:' + target.vlan)
    if target.port:
        keys.append('serial:' + target.port)
    if not serial_only:
        keys.extend(source_keys(target.bind_ip))
    return keys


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
        if not entry and key.startswith('power-channel:'):
            entry = held.get('serial:' + key.split(':')[1])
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


def check_resource_conflicts(project, coordinator, keys):
    """Explain known conflicts before the coordinator atomically acquires the keys."""
    try:
        labels = {key: key for key in coordinator.keys(keys)}
        reason = _conflict(labels, coordinator.lease_entries(), project.identity.project_id)
    except (OSError, ValueError, sqlite3.Error) as error:
        raise ReviewRequired('inventory_pending', '无法核对资源占用：' + str(error), 'inventory') from error
    if reason:
        raise ReviewRequired('resource_busy', reason, 'inventory')


def capture_network_resources(keys, aliases, *, configuring=False, bind_sources=False, required=False):
    """Resolve the adapters and addresses a job actually binds or can reconfigure."""
    adapter_names = {key.partition(':')[2].strip('{}').casefold() for key in keys if key.startswith('adapter:')}
    sources = {key.partition(':')[2] for key in keys if key.startswith('source-ip:')}
    if not adapter_names and not (bind_sources and sources):
        return (), ()
    try:
        ipv6_only = bool(bind_sources and sources and all(':' in source for source in sources))
        interfaces = adapters_ipv6() if ipv6_only else adapters_ipv4()
        addresses = {}
        for source in sources:
            address, _, scope = source.partition('%')
            addresses[source] = [row for row in interfaces if any(ip == address for ip, _ in row['addresses'])
                                 and (not scope or scope in (str(row['index']), row['name']))]
        declared = adapter_names | {aliases[name].strip('{}').casefold() for name in adapter_names if name in aliases}
        bindings = {}
        extra = set()
        for nic in interfaces:
            name, guid = nic['name'].casefold(), nic['guid'].strip('{}').casefold()
            own_addresses = {ip for ip, _ in nic['addresses']}
            chosen = name in declared or guid in declared
            bound = {source for source, owners in addresses.items() if nic in owners}
            if chosen or (bind_sources and bound):
                if not name or not guid or name in bindings or any(item[0] == guid for item in bindings.values()):
                    raise ValueError('网卡身份不唯一：' + (name or guid))
                if aliases.get(name, guid).strip('{}').casefold() != guid:
                    raise ValueError('网卡身份已变化：' + name)
                if adapter_names and bound and not chosen:
                    raise ValueError('源 IP 所在网卡与目标绑定不符：' + '、'.join(sorted(bound)))
                if bound and any(len(addresses[ip]) != 1 for ip in bound):
                    raise ValueError('源 IP 所在网卡不唯一：' + '、'.join(sorted(bound)))
                extra.update(('adapter:' + name, 'adapter:' + guid))
                if configuring:
                    extra.update(source_keys(*own_addresses))
                bindings[name] = (guid, nic['index'], tuple(sorted(bound)))
            elif configuring and bound:
                raise ValueError('计划源 IP 已配置在另一张网卡：' + '、'.join(sorted(bound)))
        if required and bind_sources:
            for source, owners in addresses.items():
                if len(owners) != 1 or not owners[0]['up'] or owners[0]['index'] <= 0:
                    raise ValueError('无法唯一核实本机源 IP 所在的可用网卡：' + source)
        if required:
            known = set(bindings) | {item[0] for item in bindings.values()} | set(aliases)
            known.update(guid.strip('{}').casefold() for guid in aliases.values())
            if adapter_names - known:
                raise ValueError('无法核实网卡身份：' + '、'.join(sorted(adapter_names - known)))
    except (OSError, RuntimeError, ValueError, WifiEnvironmentError) as error:
        raise ReviewRequired('inventory_pending', '无法核实设备网络资源：' + str(error), 'inventory') from error
    return tuple(sorted(extra)), tuple(sorted(bindings.items()))
