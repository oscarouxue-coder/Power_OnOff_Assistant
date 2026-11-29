"""Readonly device inventory and leases published by the workspace worker."""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple

from src.core.host_resource_lock import physical_key
from src.models.network_adapter import AdapterIdentity


@dataclass(frozen=True)
class DeviceInventoryView:
    ports: Tuple[str, ...] = ()
    adapters: Tuple[AdapterIdentity, ...] = ()
    ports_at: Optional[datetime] = None
    adapters_at: Optional[datetime] = None
    ports_failed: bool = False
    adapters_failed: bool = False


@dataclass(frozen=True)
class ResourceLeaseEntry:
    resource_key: str
    project_id: str
    project_name: str
    owner_id: str
    state: str


@dataclass(frozen=True)
class DeviceLeaseView:
    owners: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    sampled_at: Optional[datetime] = None
    protection_unavailable: bool = False
    entries: Tuple[ResourceLeaseEntry, ...] = ()
    read_failed: bool = False
    power_frame_ports: Tuple[str, ...] = ()


def inventory_lease_labels(leases, adapters, ports):
    """Project the same reservations used by the resource protection tab."""
    entries = {}
    power_channels = {}
    for entry in leases.entries:
        if entry.state not in ('held', 'unresolved'):
            continue
        kind, _, value = entry.resource_key.partition(':')
        if kind == 'adapter':
            key = 'adapter:' + value.casefold().strip('{}')
        elif kind in ('serial', 'power', 'power-channel'):
            try:
                key = physical_key(entry.resource_key)
            except ValueError:
                continue
        else:
            continue
        if kind == 'power-channel':
            _, port, output = key.split(':')
            power_channels.setdefault(port, []).append((int(output), entry))
        else:
            entries.setdefault(key, []).append(entry)

    if leases.protection_unavailable or leases.read_failed:
        empty = '状态不可用'
    elif leases.sampled_at is None:
        empty = '未采样'
    else:
        empty = '无活动租约'

    def describe(entry):
        state = '已持有' if entry.state == 'held' else '受保护'
        owner = entry.project_name or entry.project_id or '持有者待核实'
        return f'{state} · {owner}'

    adapter_labels = []
    for adapter in adapters:
        guid = adapter.interface_guid.casefold().strip('{}')
        alias = adapter.alias.casefold()
        physical = entries.get('adapter:' + guid, ()) if guid else ()
        named = entries.get('adapter:' + alias, ()) if alias != guid else ()
        known = {(entry.project_id, entry.owner_id, entry.state) for entry in physical}
        labels = [describe(entry) for entry in physical]
        labels.extend(describe(entry) + '（按名称）' for entry in named
                      if (entry.project_id, entry.owner_id, entry.state) not in known)
        adapter_labels.append('；'.join(dict.fromkeys(labels)) or empty)

    frame_activity = set(leases.power_frame_ports)
    port_labels = []
    for port in ports:
        key = physical_key('serial:' + port)
        labels = [describe(entry) for entry in entries.get(key, ())]
        labels.extend(f'CH{output} · {describe(entry)}'
                      for output, entry in sorted(power_channels.get(key.split(':', 1)[1], ()), key=lambda pair: pair[0]))
        if key in frame_activity:
            labels.append('程控电源指令执行中')
        port_labels.append('；'.join(dict.fromkeys(labels)) or empty)
    return tuple(adapter_labels), tuple(port_labels)
