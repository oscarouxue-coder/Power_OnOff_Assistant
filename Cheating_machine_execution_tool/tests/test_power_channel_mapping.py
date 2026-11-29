from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
from src.models.power_channel_mapping import PowerChannelBinding, resolve_power_bindings
from src.models.project_review import ReviewRequired
from src.services.workspace_resources import WorkspaceResources, power_binding_keys


def row(number, port=None, physical=None, *, enabled=True, dut=''):
    return ChannelConfig(f'channel_{number}', serial_port=dut, enabled=enabled,
                         power_com=port, power_channel=physical)


class PowerChannelMappingTests(unittest.TestCase):
    def test_legacy_resolution_does_not_rewrite_configuration(self):
        with TemporaryDirectory() as directory:
            store = ChannelConfigStore(Path(directory) / 'network_card_ip.ini')
            store.save([row(1), row(9), row(12, enabled=False)], 'COM101')
            original = store.config_path.read_bytes()
            self.assertEqual(store.load_power_bindings(), (
                PowerChannelBinding(1, 'COM101', 1), PowerChannelBinding(9, 'COM101', 9)))
            self.assertEqual(store.load_power_serial_port(), 'COM101')
            self.assertEqual(store.config_path.read_bytes(), original)

    def test_independent_mapping_roundtrip_and_legacy_guard(self):
        with TemporaryDirectory() as directory:
            store = ChannelConfigStore(Path(directory) / 'network_card_ip.ini')
            store.save_power_mapping([row(1, 'com101', '4'), row(2, 'COM102', '1'), row(3, 'COM102', '3')])
            original = store.config_path.read_bytes()
            self.assertEqual(store.load_power_bindings(), (
                PowerChannelBinding(1, 'COM101', 4), PowerChannelBinding(2, 'COM102', 1),
                PowerChannelBinding(3, 'COM102', 3)))
            self.assertEqual(store.load()[0].power_com, 'COM101')
            with self.assertRaisesRegex(ValueError, '独立电源映射'):
                store.load_power_serial_port()
            with self.assertRaisesRegex(ValueError, '独立电源映射'):
                store.save([row(1)], 'COM101')
            self.assertEqual(store.config_path.read_bytes(), original)

    def test_disabled_slots_do_not_reserve_outputs(self):
        self.assertEqual(resolve_power_bindings([row(1, 'COM101', '8'),
            row(2, 'COM101', '8', enabled=False)], explicit=True),
            (PowerChannelBinding(1, 'COM101', 8),))

    def test_empty_explicit_and_legacy_valid(self):
        self.assertEqual(resolve_power_bindings([row(1)], ''), ())
        self.assertEqual(resolve_power_bindings([row(1, '', ''), row(2, '', '')]), ())

    def test_invalid_mappings_leave_existing_configuration_unchanged(self):
        inferred_conflict = row(1, 'COM101', '1')
        inferred_conflict.vlan_name = 'VLAN201'
        cases = (
            ([row(1, 'COM101', '2'), row(2, 'com101', '2')], '重复使用'),
            ([row(1, 'COM101', '2'), row(2, '', '')], 'DUT02 未配置'),
            ([row(1, 'COM101', '')], '项目 DUT01'),
            ([row(1, '', '2')], '项目 DUT01'),
            ([row(1, 'COM101', '17')], 'CH1–CH16'),
            ([row(1, 'COM101', '1'), row(2)], '缺少独立电源映射字段'),
            ([row(1, 'COM101', '1', dut='COM102'), row(2, 'COM102', '2')], '样机串口'),
            ([inferred_conflict], '样机串口'),
        )
        with TemporaryDirectory() as directory:
            store = ChannelConfigStore(Path(directory) / 'network_card_ip.ini')
            store.save([row(1)], 'COM101')
            original = store.config_path.read_bytes()
            for rows, message in cases:
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    store.save_power_mapping(rows)
                self.assertEqual(store.config_path.read_bytes(), original)

    def test_physical_keys_and_conflict_reference_project_channel(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        bindings = (PowerChannelBinding(1, 'COM101', 4), PowerChannelBinding(2, 'COM102', 1))
        self.assertEqual(power_binding_keys(bindings), ('power-channel:com101:4', 'power-channel:com102:1'))
        reader = SimpleNamespace(lease_entries=Mock(return_value=[SimpleNamespace(
            resource_key='power-channel:com102:1', project_id='A', project_name='项目A')]))
        WorkspaceResources.check_power_bindings(reader, 'A', bindings)
        with self.assertRaises(ReviewRequired) as caught:
            WorkspaceResources.check_power_bindings(reader, 'B', bindings)
        self.assertEqual(caught.exception.review.channels, (2,))
        self.assertIn('DUT02：COM102 CH01', str(caught.exception))

    def test_formal_request_loads_saved_binding_only_in_adapted_path(self):
        from test_legacy_power_test_service import _write_config_tree
        from src.services.legacy_power_test_service import LegacyPowerChannel, prepare_legacy_power_test_request
        with TemporaryDirectory() as directory:
            root = _write_config_tree(Path(directory))
            store = ChannelConfigStore(root / 'config/network_card_ip.ini')
            store.save_power_mapping([row(1, 'COM101', '4'), row(2, 'COM102', '1')])
            selected = [LegacyPowerChannel(2, '192.0.2.2')]
            with self.assertRaisesRegex(ReviewRequired, '受保护入口'):
                prepare_legacy_power_test_request(root, selected)
            request = prepare_legacy_power_test_request(root, selected, allow_independent_power=True)
            self.assertTrue(request.shared_power)
            self.assertEqual(request.power_bindings, (PowerChannelBinding(2, 'COM102', 1),))
            self.assertEqual(request.serial_port, '')
            with self.assertRaisesRegex(ReviewRequired, '缺少完整电源映射'):
                prepare_legacy_power_test_request(root, [LegacyPowerChannel(3, '192.0.2.3')],
                                                  allow_independent_power=True)

    def test_project_store_uses_explicit_physical_keys(self):
        from src.services.project_store import ProjectStore
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ChannelConfigStore(root / 'network_card_ip.ini').save_power_mapping(
                [row(1, 'COM101', '4'), row(2, 'COM102', '1')])
            self.assertEqual(ProjectStore(root)._power_keys(root),
                ('power-channel:com101:4', 'power-channel:com102:1'))

    def test_legacy_capability_cannot_replace_explicit_config_via_temporary_file(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from src.models.capabilities import CapabilityError
        from src.services.capability_channel_service import ChannelCapabilities
        with TemporaryDirectory() as directory:
            store = ChannelConfigStore(Path(directory) / 'network_card_ip.ini')
            store.save_power_mapping([row(1, 'COM101', '4')])
            original = store.config_path.read_bytes()
            legacy_service = SimpleNamespace(store=store)
            reflect = Mock()
            with self.assertRaisesRegex(CapabilityError, '禁止覆盖独立电源映射'):
                ChannelCapabilities._commit(legacy_service, {}, {}, reflect)
            reflect.assert_not_called()
            self.assertEqual(store.config_path.read_bytes(), original)

    def test_mapped_single_action_preserves_order_and_per_frame_release(self):
        from src.core.power_supply import channel_power_frame
        from src.services.power_on_service import set_mapped_channels_power
        events, logs = [], []
        class Serial:
            def __init__(self, **options):
                self.port = options['port']
                events.append(('open', self.port))
            def write(self, payload):
                events.append(('write', self.port, bytes(payload)))
                return len(payload)
            def close(self):
                events.append(('close', self.port))
        bindings = (PowerChannelBinding(1, 'COM99425', 4), PowerChannelBinding(2, 'COM99426', 1))
        result = set_mapped_channels_power(bindings, powered_on=True, serial_factory=Serial,
            on_output=logs.append, sleep_fn=lambda seconds: events.append(('wait', seconds)))
        self.assertTrue(result.ok)
        self.assertEqual(events, [('open', 'COM99425'), ('write', 'COM99425', channel_power_frame(4, True)),
            ('close', 'COM99425'), ('wait', 1), ('open', 'COM99426'),
            ('write', 'COM99426', channel_power_frame(1, True)), ('close', 'COM99426')])
        self.assertIn('下发程控电源指令：项目 CH02：COM99426，CH1，上电', logs)
        events.clear()
        result = set_mapped_channels_power(bindings, powered_on=False, serial_factory=Serial,
            stopped=lambda: bool(events), sleep_fn=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(events, [('open', 'COM99425'), ('write', 'COM99425', channel_power_frame(4, False)),
            ('close', 'COM99425')])

    def test_full_package_upgrade_request_uses_physical_binding(self):
        from dataclasses import asdict, replace
        from src.services.firmware_upgrade_service import build_upgrade_requests
        rows = [replace(row(1, 'COM101', '4', dut='COM1'), vlan_name='vlan101'),
                replace(row(2, 'COM102', '1', dut='COM9'), vlan_name='vlan109')]
        snapshot = dict(channels=[asdict(channel) for channel in rows], upgrade_settings={}, power_serial_port='')
        args = dict(channel_ids=[2, 1], firmware_path='synthetic.bin', upgrade_type='全包升级')
        requests = build_upgrade_requests(args, snapshot)
        self.assertEqual([(r.vlan, r.serial_port, r.power_serial_port, r.power_channel) for r in requests],
                         [('vlan109', 'COM9', 'COM102', 1), ('vlan101', 'COM1', 'COM101', 4)])


if __name__ == '__main__':
    unittest.main()
