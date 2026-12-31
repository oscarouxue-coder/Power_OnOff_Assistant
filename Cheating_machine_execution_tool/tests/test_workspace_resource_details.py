"""Real temporary lease/fence records and holder identities. No physical I/O."""
from datetime import datetime
from functools import partial
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from src.core.host_resource_lock import HostResourceLock
from src.models.capabilities import CapabilityError
from src.models.network_adapter import AdapterIdentity
from src.models.qt_device_inventory import DeviceLeaseView, ResourceLeaseEntry, inventory_lease_labels
from src.services.qt_workspace_adapter import QtWorkspaceAdapter
from src.services.workspace_resources import WorkspaceResources


class WorkspaceResourceDetailsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        simulated_lock = partial(HostResourceLock, namespace='fixture-' + uuid4().hex)
        replacement = patch('src.services.workspace_resources.HostResourceLock', simulated_lock)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.directory = Path(temp.name)
        self.resources = self.open_resources()

    def open_resources(self):
        resources = WorkspaceResources(self.directory)
        self.addCleanup(resources.close)
        return resources

    def test_readiness_and_actual_conflict_have_distinct_diagnostic_reasons(self):
        from src.services.qt_device_diagnostics import QtDeviceDiagnostics
        resources = self.resources
        keys = ('adapter:fixture', 'serial:COM1800')
        access = object.__new__(QtDeviceDiagnostics)
        access.chat = SimpleNamespace(conversation=SimpleNamespace(global_access=None))
        access.execution = SimpleNamespace(closed=False, closing=False, workspace_close_requested=lambda: False,
            workspace=SimpleNamespace(maintenance=SimpleNamespace(active=False), resources=resources),
            editor_open=False, check_peer_resources=lambda keys: None,
            context=SimpleNamespace(identity=SimpleNamespace(project_id='a'), saved_root=self.directory))
        target = SimpleNamespace(vlan='fixture', port='COM1800', channel=1, bind_ip='')
        resources.inventory_ready = False
        self.assertIn('网卡身份', resources.block_reason_for('a', keys))
        self.assertEqual(access.busy_reason(target), resources.block_reason_for('a', keys))
        self.assertTrue(access.busy(target))
        self.assertTrue(resources.busy_for('a', keys))
        self.assertFalse(resources.busy_for('a', ('serial:COM1800',)))
        resources.inventory_ready = True
        resources.acquire('serial-fixture', 'b', '模拟项目', ('serial:COM1800',))
        try:
            self.assertIn('活动租约', resources.block_reason_for('a', keys))
            self.assertEqual(access.busy_reason(target), resources.block_reason_for('a', keys))
            self.assertEqual(resources.block_reason_for('b', keys), '')
        finally:
            resources.release('serial-fixture')
        resources.hardware_error = '主机资源保护不可用'
        self.assertEqual(resources.block_reason_for('a', keys), resources.hardware_error)

    def test_real_c300_c600_targets_share_the_exact_olt_including_ipv6(self):
        resources = self.resources
        for host, target in (('192.0.2.61', 'gpon-olt_1/2/1'), ('192.0.2.62', 'gpon_olt-1/1/5'),
                             ('2001:db8::16', 'gpon_olt-1/1/5'), ('2001:db8::17', 'OLT')):
            pon, olt = 'pon:' + host + ':' + target, 'olt:' + host
            self.assertEqual(resources.keys([pon, olt]), (olt, pon.lower()))
            resources.acquire('pon-job', 'a', '项目 A', [pon])
            with self.assertRaisesRegex(CapabilityError, '项目 A'):
                resources.acquire('other', 'b', '项目 B', [olt])
            rows = resources.lease_entries()
            self.assertEqual({r.resource_key for r in rows}, {olt, pon.lower()})
            self.assertTrue(all(r.owner_id == 'pon-job' and r.state == 'held' for r in rows))
            resources.release('pon-job')
        self.assertEqual(resources.keys(['pon:192.0.2.63/1/2/3']),
                         ('olt:192.0.2.63', 'pon:192.0.2.63/1/2/3'))
        self.assertEqual(resources.keys(['pon:2001:db8::16/1/2/3']),
                         ('olt:2001:db8::16', 'pon:2001:db8::16/1/2/3'))

    def test_separate_holders_unknown_fences_and_reconciliation_do_not_change_other_owners(self):
        resources = self.resources
        resources.register_adapter('模拟VLAN', 'guid-1')
        resources.acquire('power-job', 'a', '同名项目', ['power:COM007', 'dut:hardware:SN01', 'channel:7'])
        resources.acquire('gui:monitor', 'a', '同名项目', ['serial:com7', 'adapter:模拟VLAN', 'wifi:host'])
        resources.acquire('scan-job', 'b', '同名项目', ['tftp:192.0.2.1:69'])
        rows = resources.lease_entries()
        self.assertEqual({r.resource_key for r in rows}, {
            'serial:com7', 'dut:hardware:sn01', 'adapter:模拟vlan', 'adapter:guid-1', 'wifi:host', 'tftp:192.0.2.1:69'})
        self.assertEqual([r.owner_id for r in rows if r.resource_key == 'serial:com7'], ['gui:monitor', 'power-job'])
        self.assertEqual({r.project_id for r in rows}, {'a', 'b'})
        resources.release('power-job', uncertain=True)
        rows = resources.lease_entries()
        self.assertIn(ResourceLeaseEntry('serial:com7', 'a', '同名项目', 'gui:monitor', 'held'), rows)
        self.assertIn(ResourceLeaseEntry('serial:com7', 'a', '同名项目', 'power-job', 'unresolved'), rows)
        self.assertEqual({r.resource_key for r in rows if r.state == 'unresolved'},
                         {'serial:com7', 'dut:hardware:sn01'})
        resources.resolve('power-job')
        self.assertTrue(all(r.state == 'held' for r in resources.lease_entries()))
        self.assertFalse(any(r.resource_key.startswith('dut:') for r in resources.lease_entries()))
        resources.release('gui:monitor')
        resources.release('scan-job')
        self.assertEqual(resources.lease_entries(), ())

    def test_old_or_foreign_process_owner_is_unverified_in_this_instance_until_reviewed(self):
        self.resources.acquire('job-A', 'a', '项目 A', ['dut:record:fixture'])
        other = self.open_resources()
        self.assertEqual(other.lease_entries(), (
            ResourceLeaseEntry('dut:record:fixture', 'a', '项目 A', 'job-A', 'unresolved'),))
        self.assertEqual(self.resources.lease_entries()[0].state, 'held')
        self.resources.release('job-A', uncertain=True)
        self.assertEqual(other.lease_entries()[0].state, 'unresolved')
        other.resolve('job-A')
        self.assertEqual(other.lease_entries(), ())
        self.assertEqual(self.resources.lease_entries(), ())

    def test_legacy_keys_and_orphaned_fences_are_visible_without_inventing_an_owner(self):
        resources = self.resources
        resources.acquire('original', 'a', '旧项目', ['dut:hardware:sn01'])
        resources.release('original', uncertain=True)
        with resources.fence.db as db:
            db.execute('UPDATE workspace_owners SET keys=NULL WHERE owner=?', ('original',))
            db.execute('INSERT INTO fence VALUES(?,?,?)', ('wifi:unknown', 'pre-migration-owner', 'unknown'))
        self.assertEqual(resources.lease_entries(), (
            ResourceLeaseEntry('dut:hardware:sn01', 'a', '旧项目', '', 'unresolved'),
            ResourceLeaseEntry('wifi:unknown', '', '', '', 'unresolved')))
        self.assertEqual(resources.fence.db.execute('SELECT COUNT(*) FROM fence').fetchone()[0], 2)

    def test_qt_rows_cover_all_keys_and_busy_fence_reader_retains_actual_sample_time(self):
        resources = self.resources
        resources.acquire('job', 'a', '项目', ['power:COM011', 'adapter:fixture', 'dut:hardware:device'])
        adapter = QtWorkspaceAdapter.__new__(QtWorkspaceAdapter)
        adapter._service = SimpleNamespace(resources=resources)
        adapter._resource_sample, adapter._device_leases = None, DeviceLeaseView()
        adapter.lock = RLock()
        adapter._sample_resources(5.0)
        before = adapter._device_leases
        self.assertEqual({r.resource_key for r in before.entries}, {'serial:com11', 'adapter:fixture','dut:hardware:device'})
        self.assertEqual(dict(before.owners), {'serial:com11': ('项目',), 'adapter:fixture': ('项目',)})
        with sqlite3.connect(str(self.directory / 'resource_fence.sqlite3'), timeout=0) as blocker:
            blocker.execute('BEGIN EXCLUSIVE')
            adapter._sample_resources(10.0)
            failed = adapter._device_leases
            self.assertTrue(failed.read_failed)
            self.assertEqual((failed.entries, failed.owners, failed.sampled_at),
                             (before.entries, before.owners, before.sampled_at))
            self.assertEqual(adapter._resource_sample.sampled_at, 5.0)
        resources.release('job', uncertain=True)
        adapter._sample_resources(12.0)
        self.assertTrue(all(row.state == 'unresolved' for row in adapter._device_leases.entries))
        self.assertFalse(adapter._device_leases.owners)
        self.assertEqual(adapter._resource_sample.serial, 0)
        self.assertFalse(adapter._device_leases.read_failed)

    def test_inventory_labels_keep_real_protection_and_power_channels_distinct(self):
        guid = '6bcb3b12-76f5-4074-a56e-32e120e539af'
        adapters = (AdapterIdentity('VLAN171', '{' + guid.upper() + '}'), AdapterIdentity('VLAN172', ''))
        ports = ('COM011', 'COM12')
        entries = (ResourceLeaseEntry('adapter:' + guid, 'a', '项目 A', 'job-a', 'held'),
                   ResourceLeaseEntry('adapter:vlan171', 'a', '项目 A', 'job-a', 'held'),
                   ResourceLeaseEntry('adapter:vlan172', 'b', '项目 B', 'job-b', 'unresolved'),
                   ResourceLeaseEntry('power-channel:com11:16', 'a', '项目 A', 'job-a', 'held'),
                   ResourceLeaseEntry('power-channel:com11:4', 'b', '项目 B', 'job-b', 'unresolved'),
                   ResourceLeaseEntry('power-channel:com12:1', 'a', '项目 A', 'registered-a', 'registered'))
        self.assertEqual(inventory_lease_labels(DeviceLeaseView(), adapters, ports), (('未采样',) * 2,) * 2)
        stamp = datetime.now()
        leases = DeviceLeaseView(sampled_at=stamp, entries=entries)
        expected = (('已持有 · 项目 A', '受保护 · 项目 B（按名称）'),
                    ('CH4 · 受保护 · 项目 B；CH16 · 已持有 · 项目 A', '无活动租约'))
        self.assertEqual(inventory_lease_labels(leases, adapters, ports), expected)
        failed = DeviceLeaseView(sampled_at=stamp, entries=entries, read_failed=True)
        self.assertEqual(inventory_lease_labels(failed, adapters, ports), (expected[0], (expected[1][0], '状态不可用')))
