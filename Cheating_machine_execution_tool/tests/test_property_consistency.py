"""Property checks use temporary projects, synthetic DUTs and loopback-only protocol fixtures."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from src.core.ubus_http_client import UbusHttpClient, UbusTransportError
from src.models.property_consistency import FILE_NAME, defaults, equal, normalize, template_item, validate
from src.services.property_consistency_config import load_property_settings
from src.services.property_consistency_history import PropertyHistory, timestamp
from src.services.property_consistency_query import QueryBudget
from src.services.property_consistency_run import (PropertyRun, PropertyRunSource, baseline_scope, capture_baseline_rows,
    check_pretest_baselines, pretest_pairs)
from src.services.project_store import atomic_json


DUT1 = dict(dut_id='stable-a', label='DUT01', channel=1, hardware_id='SN-A', network_adapter='lab-a', vlan='')
DUT2 = dict(dut_id='stable-b', label='DUT02', channel=2, hardware_id='SN-B', network_adapter='lab-a', vlan='')
NIC = dict(name='lab-a', guid='fake-nic-guid', index=9, up=True, addresses=(('192.0.2.2', 24),))
MAC_A, MAC_B = '02:01:02:03:04:05', '02:01:02:03:04:07'


def property_settings(template='lan_mac'):
    config = defaults()
    config['enabled'] = True
    config['ubus_credentials'] = dict(username='fixture-property-user', password='fixture-property-secret')
    config['items'] = [dict(template_item(template), enabled=True)]
    return config


def save_captured_fixture(context, config, actual):
    item = config['items'][0]
    item.update(baseline_source='pretest_capture', history_run='fixture-capture')
    atomic_json(context.config_dir / FILE_NAME, config)
    _, pairs = pretest_pairs(context.config_dir, current_rules=True)
    history = PropertyHistory(context.identity.project_id, context.history)
    rows = []
    for dut, rule, channel in pairs:
        scope = baseline_scope(context.identity.project_id, dut, rule, channel)
        rows.append(dict(dut_id=dut['dut_id'], dut=dut['label'], item_id=rule['id'], label=rule['label'], scope=scope,
            state='BASELINE_CAPTURED', actual=actual, value_type=rule['value_type'],
            protected=history._protected(actual, rule, scope), finished_at=timestamp(time.time())))
    history.save_capture(item['history_run'], rows)


def write_fake_channels(directory):
    (directory / 'network_card_ip.ini').write_text(
        '[channel_1]\nadapter_alias=lab-a\nnetwork_card_ip=192.0.2.2\n'
        'device_manage_ip=192.0.2.1\nenabled=1\n'
        '[channel_2]\nadapter_alias=lab-a\nnetwork_card_ip=192.0.2.2\n'
        'device_manage_ip=192.0.2.1\nenabled=1\n', encoding='utf-8')


class PropertyConfigurationTests(unittest.TestCase):
    def test_missing_file_stays_disabled_and_unknown_fields_survive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / FILE_NAME
            self.assertEqual(load_property_settings(directory), defaults())
            current = load_property_settings(directory, current_rules=True)
            self.assertEqual(current['items'], [])
            self.assertFalse(current['enabled'])
            self.assertFalse(path.exists())
            value = property_settings()
            value['future_extension'] = {'flags': [1, 2]}
            value['items'][0]['future_value'] = 'keep'
            atomic_json(path, value)
            self.assertEqual(load_property_settings(directory), value)
            value['schema_version'] = 99
            atomic_json(path, value)
            with self.assertRaisesRegex(ValueError, '版本'):
                load_property_settings(directory)
            self.assertIn('"schema_version": 99', path.read_text(encoding='utf-8'))

    def test_current_migration_keeps_closed_legacy_items_off_and_derives_activation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / FILE_NAME
            legacy = property_settings()
            legacy['enabled'] = False
            atomic_json(path, legacy)
            original = path.read_bytes()
            current = load_property_settings(directory, current_rules=True)
            self.assertFalse(current['enabled'])
            self.assertFalse(current['items'][0]['enabled'])
            self.assertEqual(current['items'][0]['baseline_source'], 'pretest_capture')
            self.assertTrue(load_property_settings(directory)['items'][0]['enabled'])
            current['items'][0]['enabled'] = True
            self.assertTrue(validate(current)['enabled'])
            self.assertEqual(path.read_bytes(), original)

    def test_retry_count_defaults_validates_and_backfills_legacy_config(self):
        self.assertEqual(defaults()['retry_count'], 5)
        for retry_count in (1, 99):
            with self.subTest(retry_count=retry_count):
                self.assertEqual(validate(dict(defaults(), retry_count=retry_count))['retry_count'], retry_count)
        for retry_count in (0, 100, True, 5.0, '5', None):
            with self.subTest(retry_count=retry_count), self.assertRaisesRegex(ValueError, '重试次数'):
                validate(dict(defaults(), retry_count=retry_count))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / FILE_NAME
            legacy = defaults()
            legacy.pop('retry_count')
            atomic_json(path, legacy)
            loaded = load_property_settings(directory)
            self.assertEqual(loaded['retry_count'], 5)
            self.assertNotIn('retry_count', json.loads(path.read_text(encoding='utf-8')))
            atomic_json(path, loaded)
            self.assertEqual(load_property_settings(directory)['retry_count'], 5)

    def test_old_credentials_are_only_initialized_for_local_editor_and_never_overwrite(self):
        from dataclasses import replace
        from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore
        from src.services.power_setup_plan import public_value
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SampleUpgradeSettingsStore(root / 'sample_upgrade_settings.ini')
            store.save(replace(store.load(), parameter_initial_username='old-user',
                               parameter_initial_password='old-secret'))
            self.assertEqual(load_property_settings(root, migrate_legacy=True), defaults())
            value = property_settings()
            value.pop('ubus_credentials')
            atomic_json(root / FILE_NAME, value)
            self.assertEqual(load_property_settings(root)['ubus_credentials'], defaults()['ubus_credentials'])
            editor = load_property_settings(root, migrate_legacy=True)
            self.assertEqual(editor['ubus_credentials'], dict(username='old-user', password='old-secret'))
            self.assertNotIn('ubus_credentials', public_value(editor))
            self.assertNotIn('ubus_credentials', value)
            store.config_path.write_text('invalid ini', encoding='utf-8')
            self.assertEqual(load_property_settings(root, migrate_legacy=True)['ubus_credentials'],
                             defaults()['ubus_credentials'])
            store.config_path.unlink()
            atomic_json(root / FILE_NAME, validate(editor, require_credentials=True))
            store.save(replace(store.load(), parameter_initial_username='new-writer',
                               parameter_initial_password='new-secret'))
            self.assertEqual(load_property_settings(root, migrate_legacy=True), editor)
            editor['ubus_credentials'] = dict(username='', password='')
            editor['enabled'] = False
            atomic_json(root / FILE_NAME, validate(editor, require_credentials=True))
            self.assertEqual(load_property_settings(root, migrate_legacy=True), editor)
            editor['enabled'] = True
            with self.assertRaisesRegex(ValueError, 'UBUS'):
                validate(editor, require_credentials=True)

    def test_normalization_respects_explicit_format_and_supported_selectors(self):
        row = template_item('lan_mac')
        self.assertEqual(normalize('0201.0203.0405', row), MAC_A)
        for invalid in ('00:00:00:00:00:00', 'ff:ff:ff:ff:ff:ff', '02:01-02:03:04:05', '', None):
            with self.assertRaises(ValueError):
                normalize(invalid, row)
        text = template_item('software_version')
        self.assertEqual(normalize(' Value ', text), ' Value ')
        text['comparison'] = 'strip_casefold'
        self.assertEqual(normalize(' Value ', text), 'value')
        numeric = dict(text, value_type='number', comparison='tolerance', unit='版本刻度', tolerance='0.1')
        self.assertTrue(equal(normalize('1.05', numeric), normalize('1.10', numeric), numeric))
        self.assertFalse(equal('1.25', '1.10', numeric))
        with self.assertRaises(ValueError):
            normalize('NaN', numeric)
        invalid = property_settings('wan_mac')
        with self.assertRaisesRegex(ValueError, '第 1 行'):
            validate(invalid)
        invalid['items'][0]['selector'] = 'eth-wan'
        self.assertEqual(validate(invalid), invalid)


class PropertyHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.now = 1786800000.
        self.store = PropertyHistory('project-A', self.directory.name, lambda: self.now)
        self.item = dict(template_item('lan_mac'), on_mismatch='alert')

    def record(self, cycle, raw=MAC_A, dut=DUT1, run='run-A', scope='scope', **fields):
        self.now += 10
        return self.store.record(run, dut, self.item, str(cycle), cycle, scope, self.now - 1,
                                 cycle * 10, .1, raw=raw, attempted=True, **fields)

    def test_freeze_deduplicate_recover_and_display_incident_across_unknown(self):
        initial = self.record(1)
        self.assertEqual(initial['state'], 'BASELINE_CAPTURED')
        self.assertIsNone(self.record(1, MAC_B))
        self.assertEqual(self.record(1, MAC_B, dut=DUT2)['state'], 'BASELINE_CAPTURED')
        self.assertEqual(self.record(2, MAC_A, dut=DUT2)['state'], 'MISMATCH')
        mismatch = self.record(2, MAC_B)
        self.assertEqual((mismatch['state'], mismatch['alert']), ('MISMATCH', 'opened'))
        ongoing = self.record(3, MAC_B)
        self.assertEqual(ongoing['confirmed_seconds'], 10)
        self.assertFalse(ongoing.get('alert'))
        unknown = self.record(4, None, state='UNKNOWN', reason='timeout')
        self.assertFalse(unknown['recovered_at'])
        self.assertTrue(unknown['unknown_since'])
        self.store = PropertyHistory('project-A', self.directory.name, lambda: self.now)
        recovered = self.record(5)
        self.assertEqual((recovered['state'], recovered['alert'], recovered['confirmed_seconds']),
                         ('PASS', 'recovered', 10))
        self.assertEqual(recovered['incident_id'], mismatch['incident_id'])
        self.assertEqual(recovered['unknown_since'], unknown['finished_at'])
        self.assertEqual(initial['baseline_at'], recovered['baseline_at'])
        self.assertEqual((mismatch['expected'], mismatch['actual']), (MAC_A, MAC_B))
        self.assertEqual((recovered['expected'], recovered['actual']), (MAC_A, MAC_A))
        self.assertIn(MAC_A, str(self.store.page()))
        self.assertEqual(self.store.page(limit=1)['attempted'], 5)
        before = self.store.page(limit=1)['before']
        self.assertLess(self.store.page(before=before, limit=1)['rows'][0]['id'], before)
        self.assertFalse(PropertyHistory('other-project', self.directory.name).page()['rows'])
        target = Path(self.directory.name) / 'property.csv'
        self.assertEqual(self.store.export(target), 7)
        self.assertIn(MAC_B, target.read_text(encoding='utf-8-sig'))

    def test_serial_and_legacy_masked_baselines_remain_comparable(self):
        self.item = template_item('serial_number')
        self.assertEqual(self.record(1, 'fixture-serial-A')['actual'], 'fixture-serial-A')
        changed = self.record(2, 'fixture-serial-B')
        self.assertEqual((changed['state'], changed['expected'], changed['actual']),
                         ('MISMATCH', 'fixture-serial-A', 'fixture-serial-B'))

        self.item = template_item('lan_mac')
        protected = PropertyHistory._protected(MAC_A, self.item, 'scope')
        protected['display'] = '02:••:••:••:••:05'
        with patch.object(PropertyHistory, '_protected', return_value=protected):
            self.record(1, run='legacy')
        same = self.record(2, run='legacy')
        self.assertEqual((same['state'], same['actual']), ('PASS', MAC_A))
        changed = self.record(3, MAC_B, run='legacy')
        self.assertEqual((changed['state'], changed['expected'], changed['actual']),
                         ('MISMATCH', protected['display'], MAC_B))
        self.assertEqual(self.store.page(run='legacy')['rows'][-1]['actual'], protected['display'])

    def test_filtered_history_overview_includes_latest_per_item_and_dut_beyond_the_page(self):
        self.record(1, dut=DUT2)
        self.record(2, MAC_B, dut=DUT2)
        for cycle in range(1, 104):
            self.record(cycle)
        self.store.save_capture('fixture-capture', [dict(
            dut_id=DUT1['dut_id'], dut=DUT1['label'], item_id=self.item['id'], label=self.item['label'],
            scope='scope', protected=self.store._protected(MAC_A, self.item, 'scope'), actual=MAC_A,
            state='BASELINE_CAPTURED', reason='', finished_at=timestamp(self.now), comparison='equal')])
        other_item = template_item('wan_mac')
        self.store.record('run-A', DUT1, other_item, '1', 1, 'scope', self.now, 0, .1,
                          raw=MAC_A, attempted=True)
        other_project = PropertyHistory('other-project', self.directory.name, lambda: self.now)
        other_project.record('run-B', DUT1, self.item, '1', 1, 'scope', self.now, 0, .1,
                             raw=MAC_B, attempted=True)

        page = self.store.page(item=self.item['id'], dut=DUT1['dut_id'], include_overview=True)
        self.assertEqual(len(page['rows']), 100)
        self.assertTrue(page['before'])
        self.assertTrue(all(row['dut_id'] == DUT1['dut_id'] and row['item_id'] == self.item['id']
                            for row in page['rows']))
        older = self.store.page(item=self.item['id'], dut=DUT1['dut_id'], before=page['before'])
        self.assertEqual(len(older['rows']), 4)
        self.assertNotIn('overview', older)
        latest = {(row['item_id'], row['dut_id']): row for row in page['overview']
                  if row['slot'] != 'pretest_capture'}
        self.assertEqual(len(latest), 3)
        self.assertEqual(latest[(self.item['id'], DUT1['dut_id'])]['cycle'], 103)
        self.assertEqual(latest[(self.item['id'], DUT2['dut_id'])]['actual'], MAC_B)
        capture, = (row for row in page['overview'] if row['slot'] == 'pretest_capture')
        self.assertEqual((capture['run_id'], capture['expected']), ('fixture-capture', MAC_A))
        checks = self.store.page(item=self.item['id'], dut=DUT1['dut_id'], include_overview=True, checks_only=True)
        self.assertEqual(checks['overview'], page['overview'])
        self.assertEqual(checks['counts'].get('BASELINE_CAPTURED', 0), page['counts']['BASELINE_CAPTURED'] - 1)
        self.assertEqual(checks['attempted'], page['attempted'])
        earlier = self.store.page(item=self.item['id'], dut=DUT1['dut_id'], before=checks['before'], checks_only=True)
        self.assertEqual(len(checks['rows']) + len(earlier['rows']), 103)
        self.assertFalse(any(row['slot'] == 'pretest_capture' for row in checks['rows'] + earlier['rows']))

    def test_manual_reference_historical_and_changed_identity_are_distinct(self):
        self.item.update(baseline_source='manual', expected={DUT1['dut_id']: MAC_A})
        self.assertEqual(self.record(1)['state'], 'PASS')
        self.assertEqual(self.record(2, dut=DUT2)['reason'], 'baseline_missing')
        self.assertEqual(self.record(2, scope='new-device')['state'], 'PENDING_BASELINE')
        self.item['history_run'] = 'run-A'
        self.assertEqual(self.record(1, run='run-B')['state'], 'PASS')
        self.assertEqual(self.record(1, run='run-C', scope='changed')['reason'], 'historical_baseline_mismatch')
        self.item.update(baseline_source='reference', history_run='')
        self.assertEqual(self.record(1, run='ref', reference=MAC_B)['state'], 'MISMATCH')
        self.assertEqual(self.record(2, run='ref', reference=MAC_A)['state'], 'MISMATCH')

    def test_database_transaction_failure_commits_neither_baseline_nor_result(self):
        from unittest.mock import patch
        with patch.object(self.store, '_incident', side_effect=RuntimeError('fixture write error')):
            with self.assertRaises(RuntimeError):
                self.record(1)
        self.assertEqual(self.store.page()['rows'], [])
        self.assertEqual(self.record(2)['state'], 'BASELINE_CAPTURED')

    def test_clear_for_new_pretest_capture_removes_project_history_and_old_pretest_batches(self):
        self.assertEqual(self.record(1)['state'], 'BASELINE_CAPTURED')
        manual = dict(template_item('software_version'),
                      baseline_source='manual', expected={DUT1['dut_id']: 'v1'})
        self.assertEqual(self.store.record('manual-run', DUT1, manual, 'manual-1', 1, 'scope',
                                           self.now, 0, .1, raw='v1', attempted=True)['state'], 'PASS')
        protected = self.store._protected(MAC_A, self.item, 'scope')
        self.store.save_capture('pretest-old', [dict(
            dut_id=DUT1['dut_id'], dut=DUT1['label'], item_id=self.item['id'], label=self.item['label'],
            scope='scope', protected=protected, actual=MAC_A, state='BASELINE_CAPTURED', reason='',
            finished_at='2026-12-24T00:00:00.000+00:00', comparison='equal')])
        other = PropertyHistory('other-project', self.directory.name, lambda: self.now)
        other.record('other-run', DUT1, template_item('lan_mac'), '1', 1, 'scope',
                     self.now, 0, .1, raw=MAC_A, attempted=True)

        self.store.clear_for_new_pretest_capture()

        self.assertEqual(self.store.page()['rows'], [])
        self.assertFalse(self.store.capture_matches('pretest-old', DUT1, self.item, 'scope'))
        self.assertEqual(self.store.record('manual-run-2', DUT1, manual, 'manual-2', 1, 'scope',
                                           self.now, 0, .1, raw='v1', attempted=True)['state'], 'PASS')
        self.assertEqual(len(other.page()['rows']), 1)

    def test_invalid_first_capture_does_not_count_as_comparison_attempt(self):
        before = self.record(1, None, state='UNKNOWN', reason='field_missing')
        self.assertFalse(before['comparison_attempted'])
        self.assertEqual(self.record(2)['state'], 'BASELINE_CAPTURED')
        after = self.record(3, None, state='UNKNOWN', reason='timeout')
        self.assertTrue(after['comparison_attempted'])
        self.assertEqual(self.store.page()['attempted'], 1)


class PropertyRunTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        write_fake_channels(self.root)
        self.source = PropertyRunSource('project-A', 'run-A', self.root / 'history', ('adapter:lab-a',))
        self.stop = threading.Event()
        self.logs = []

    def make_run(self, query, *, settings=None, targets=(DUT1,), **kwargs):
        run = PropertyRun(self.source, self.root, settings or property_settings(), targets,
                          self.stop, self.logs.append, inventory=lambda: [NIC], query=query, **kwargs)
        self.addCleanup(run.close)
        return run

    def test_disabled_creates_no_worker_or_result_db(self):
        self.assertIsNone(PropertyRun.open(self.source, self.root, self.stop, self.logs.append))
        self.assertFalse((self.root / 'history').exists())

    def test_telnet_capture_compares_over_http_and_keeps_the_same_dut_scope(self):
        settings = property_settings()
        settings.update(login_method='telnet', ubus_credentials=dict(username='', password=''))
        settings['items'][0].update(baseline_source='pretest_capture', dut_ids=[DUT1['dut_id']])
        atomic_json(self.root / FILE_NAME, settings)
        (self.root / 'test_project_config.ini').write_text(
            '[telnet]\nport=2323\ntimeout=5\ntelnet_no_user_password_flag=1\nlogin_success_flag=#\n',
            encoding='utf-8')
        with patch('src.services.property_consistency_run.read_project_profile', return_value={'duts': [DUT1]}), \
                patch('src.services.property_consistency_query.PropertyTelnetClient') as telnet:
            telnet.return_value.bbfdm_get.return_value = [0, {'Link': [{'Name': 'br-lan', 'MACAddress': MAC_A}]}]
            rows = capture_baseline_rows('project-A', self.root, [1], self.stop, self.logs.append,
                                         inventory=lambda: [NIC])
            self.assertEqual([(row['state'], row['actual']) for row in rows], [('BASELINE_CAPTURED', MAC_A)])
            telnet.return_value.close.assert_called_once()
            history = PropertyHistory('project-A', self.source.history_dir)
            history.save_capture('telnet-batch', rows)
            settings['items'][0]['history_run'] = 'telnet-batch'
            settings.update(login_method='ubus', ubus_credentials=dict(username='web', password='web-test'))
            atomic_json(self.root / FILE_NAME, settings)
            check_pretest_baselines('project-A', self.source.history_dir, self.root, [1])
            from src.services.property_consistency_query import query_properties
            web = Mock()
            web.return_value.bbfdm_get.return_value = [0, {'Link': [{'Name': 'br-lan', 'MACAddress': MAC_A}]}]
            run = self.make_run(lambda *args: query_properties(*args, client_factory=web), settings=settings)
            run.power_window(1, 1, 3, ready_host='192.0.2.1')
            run.pending.join()
            self.assertEqual(history.page()['rows'][0]['state'], 'PASS')
            web.return_value.login.assert_called_once_with('web', 'web-test')
            telnet.assert_called_once()

    def test_confirmed_pretest_capture_is_compared_on_first_cycle_and_requires_matching_scope(self):
        settings = property_settings()
        settings['items'][0]['baseline_source'] = 'pretest_capture'
        atomic_json(self.root / FILE_NAME, settings)
        history = PropertyHistory('project-A', self.root / 'history')
        query = Mock(side_effect=[({'lan_mac': MAC_A}, '', True), ({'lan_mac': MAC_B}, '', True)])
        with patch('src.services.property_consistency_run.read_project_profile', return_value={'duts': [DUT1, DUT2]}):
            with self.assertRaisesRegex(ValueError, '缺失'):
                check_pretest_baselines('project-A', self.root / 'history', self.root, [1, 2])
            rows = capture_baseline_rows('project-A', self.root, [1, 2], self.stop, self.logs.append,
                query=query, inventory=lambda: [NIC])
            self.assertEqual([row['state'] for row in rows], ['BASELINE_CAPTURED', 'BASELINE_CAPTURED'])
            self.assertEqual([row['actual'] for row in rows], [MAC_A, MAC_B])
            self.assertEqual(history.page()['rows'], [])
            history.save_capture('capture-A', rows)
            with self.assertRaisesRegex(ValueError, '缺失'):
                check_pretest_baselines('project-A', self.root / 'history', self.root, [1, 2])
            item = settings['items'][0]
            item['history_run'] = 'capture-A'
            atomic_json(self.root / FILE_NAME, settings)
            check_pretest_baselines('project-A', self.root / 'history', self.root, [1, 2])
            check_pretest_baselines('project-A', self.root / 'history', self.root, [1, 2], current_rules=True)
            self.assertEqual(history.page()['attempted'], 0)
            result = history.record('run-A', DUT1, item, '1', 1, rows[0]['scope'], time.time(), 0, .1,
                raw=MAC_B, attempted=True)
            self.assertEqual(result['state'], 'MISMATCH')
            self.assertEqual((result['expected'], result['actual']), (MAC_A, MAC_B))
            self.assertTrue(result['comparison_attempted'])
            item['selector'] = 'different-interface'
            atomic_json(self.root / FILE_NAME, settings)
            with self.assertRaisesRegex(ValueError, '失效'):
                check_pretest_baselines('project-A', self.root / 'history', self.root, [1])
            settings['enabled'] = False
            atomic_json(self.root / FILE_NAME, settings)
            check_pretest_baselines('project-A', self.root / 'history', self.root, [1, 2])

    def test_new_run_uses_exact_comparison_and_ignores_retired_history_without_a_save(self):
        from dataclasses import replace
        settings = property_settings('software_version')
        settings['items'][0].update(value_type='number', comparison='tolerance', unit='V', tolerance='1',
            on_unknown='alert', history_run='missing-legacy-batch', baseline_source='manual',
            expected={DUT1['dut_id']: '12'})
        path = self.root / FILE_NAME
        atomic_json(path, settings)
        original = path.read_bytes()
        with patch('src.services.property_consistency_run.read_project_profile', return_value={'duts': [DUT1]}):
            with self.assertRaisesRegex(ValueError, '基准缺失'):
                check_pretest_baselines('project-A', self.source.history_dir, self.root, [1])
            with self.assertRaisesRegex(ValueError, '挂测前手动基准缺失'):
                check_pretest_baselines('project-A', self.source.history_dir, self.root, [1], current_rules=True)
            legacy = PropertyRun.open(self.source, self.root, self.stop, self.logs.append)
            self.assertIsNotNone(legacy)
            self.addCleanup(legacy.close)
            current = PropertyRun.open(replace(self.source, current_rules=True), self.root, self.stop, self.logs.append)
            self.assertIsNotNone(current)
            self.addCleanup(current.close)
            old_item, new_item = legacy.items[0], current.items[0]
            self.assertEqual(old_item['on_unknown'], 'alert')
            self.assertEqual(new_item['on_unknown'], 'record')
            self.assertEqual(new_item['history_run'], '')
            self.assertEqual(new_item['baseline_source'], 'pretest_capture')
            self.assertEqual(new_item['value_type'], 'text')
            self.assertEqual(new_item['expected'], {})
            self.assertTrue(equal('12', '12.5', old_item))
            self.assertFalse(equal('12', '12.5', new_item))
        self.assertEqual(path.read_bytes(), original)

    def test_confirmed_batch_for_old_tolerance_requires_current_rule_recapture(self):
        settings = property_settings('software_version')
        item = settings['items'][0]
        item.update(value_type='number', comparison='tolerance', unit='V', tolerance='1', baseline_source='pretest_capture')
        path = self.root / FILE_NAME
        atomic_json(path, settings)
        history = PropertyHistory('project-A', self.source.history_dir)
        query = Mock(return_value=({'software_version': '12'}, '', True))
        with patch('src.services.property_consistency_run.read_project_profile', return_value={'duts': [DUT1]}):
            for batch, current_rules in (('old-capture', False), ('current-capture', True)):
                rows = capture_baseline_rows('project-A', self.root, [1], self.stop, self.logs.append,
                    query=query, inventory=lambda: [NIC], current_rules=current_rules)
                self.assertEqual(rows[0]['state'], 'BASELINE_CAPTURED')
                history.save_capture(batch, rows)
                item['history_run'] = batch
                atomic_json(path, settings)
                check_pretest_baselines('project-A', self.source.history_dir, self.root, [1], current_rules=current_rules)
                if not current_rules:
                    with self.assertRaisesRegex(ValueError, '缺失或失效'):
                        check_pretest_baselines('project-A', self.source.history_dir, self.root, [1], current_rules=True)

    def test_failed_or_cancelled_capture_cannot_replace_confirmed_history(self):
        settings = property_settings()
        settings['items'][0]['baseline_source'] = 'pretest_capture'
        atomic_json(self.root / FILE_NAME, settings)
        history = PropertyHistory('project-A', self.root / 'history')
        with patch('src.services.property_consistency_run.read_project_profile', return_value={'duts': [DUT1, DUT2]}):
            query = Mock(side_effect=[({'lan_mac': MAC_A}, '', True), ({}, 'timeout', True)])
            rows = capture_baseline_rows('project-A', self.root, [1, 2], self.stop, self.logs.append,
                query=query, inventory=lambda: [NIC])
            self.assertEqual([row['state'] for row in rows], ['BASELINE_CAPTURED', 'UNKNOWN'])
            with self.assertRaises(ValueError):
                history.save_capture('incomplete', rows)
            self.stop.set()
            query.reset_mock()
            rows = capture_baseline_rows('project-A', self.root, [1, 2], self.stop, self.logs.append,
                query=query, inventory=lambda: [NIC])
            self.assertEqual([row['state'] for row in rows], ['CANCELLED', 'CANCELLED'])
            query.assert_not_called()
            self.assertEqual(history.page()['rows'], [])

    def test_startup_baseline_preflight_checks_first_valid_and_manual_per_selected_dut(self):
        settings = property_settings()
        settings['items'][0]['baseline_source'] = 'first_valid'
        atomic_json(self.root / FILE_NAME, settings)
        with patch('src.services.property_consistency_run.read_project_profile', return_value=None):
            with self.assertRaisesRegex(ValueError, '缺少已保存的 DUT 映射'):
                check_pretest_baselines('project-A', self.root / 'history', self.root, [1])
        with patch('src.services.property_consistency_run.read_project_profile', return_value={'duts': [DUT1, DUT2]}):
            check_pretest_baselines('project-A', self.root / 'history', self.root, [1])
            settings['items'][0].update(baseline_source='manual', expected={})
            atomic_json(self.root / FILE_NAME, settings)
            with self.assertRaisesRegex(ValueError, 'DUT01.*基准缺失'):
                check_pretest_baselines('project-A', self.root / 'history', self.root, [1])
            settings['items'][0]['expected'] = {DUT1['dut_id']: MAC_A}
            atomic_json(self.root / FILE_NAME, settings)
            check_pretest_baselines('project-A', self.root / 'history', self.root, [1])

    def test_startup_baseline_preflight_checks_reference_history_and_supported_template(self):
        from types import SimpleNamespace
        settings = property_settings('software_version')
        settings['items'][0]['baseline_source'] = 'reference'
        atomic_json(self.root / FILE_NAME, settings)
        with patch('src.services.property_consistency_run.read_project_profile', return_value={'duts': [DUT1]}), \
                patch('src.services.property_consistency_run.TestItemConfigStore') as store:
            store.return_value.load.return_value.project_info = SimpleNamespace(software_version='')
            with self.assertRaisesRegex(ValueError, '基准缺失'):
                check_pretest_baselines('project-A', self.root / 'history', self.root, [1])
            store.return_value.load.return_value.project_info = SimpleNamespace(software_version='v1')
            check_pretest_baselines('project-A', self.root / 'history', self.root, [1])

            settings['items'][0].update(baseline_source='manual', expected={DUT1['dut_id']: 'v1'},
                                        history_run='missing-history')
            atomic_json(self.root / FILE_NAME, settings)
            with self.assertRaisesRegex(ValueError, '基准缺失'):
                check_pretest_baselines('project-A', self.root / 'history', self.root, [1])

            settings = property_settings('wifi_bssid')
            settings['items'][0]['selector'] = '6G/1'
            atomic_json(self.root / FILE_NAME, settings)
            with self.assertRaisesRegex(ValueError, '不支持'):
                check_pretest_baselines('project-A', self.root / 'history', self.root, [1])

    def test_power_window_cancels_late_result_and_keeps_cycle_identity(self):
        entered, release = threading.Event(), threading.Event()
        def fake_query(*_args):
            entered.set()
            if not release.wait(2):
                raise TimeoutError('fixture failed to release')
            return {'lan_mac': MAC_A}, '', True
        run = self.make_run(fake_query)
        close = run.power_window(1, 1, 2, ready_host='192.0.2.1')
        self.assertTrue(entered.wait(1))
        run.power_window(1, 2, 2, ready_host='192.0.2.1')
        close()
        release.set()
        run.pending.join()
        run.power_window(1, 3, 3, ready_host='192.0.2.1')
        run.pending.join()
        self.assertEqual([(r['cycle'], r['state'], r['reason']) for r in reversed(run.history.page()['rows'])],
                         [(1, 'CANCELLED', 'window_closed'), (2, 'SKIPPED', 'resource_busy'), (3, 'BASELINE_CAPTURED', '')])

    def test_cycle_gate_logs_selected_values_and_queries_without_credentials(self):
        from src.services.property_consistency_query import query_properties

        settings = property_settings()
        settings['items'][0].update(baseline_source='manual', expected={DUT1['dut_id']: MAC_A})
        atomic_json(self.root / FILE_NAME, settings)
        web = Mock()
        web.return_value.login.return_value = 'fixture-session-token'
        web.return_value.bbfdm_get.return_value = [0, {
            'Link': [{'Name': 'br-lan', 'MACAddress': MAC_A}], 'Secret': 'raw-output-fixture',
        }]
        run = self.make_run(lambda *args: query_properties(*args, client_factory=web), settings=settings)
        lines = []
        self.assertTrue(run.check_cycle(1, 1, write_detail=lines.append))
        prefix = '[属性一致性] 通道1 第1轮 · DUT DUT01 · 第1/1次尝试 · '
        self.assertEqual(lines, [prefix + line for line in (
            '待检查项目：LAN MAC',
            '开始只读采集 · 登录方式=UBUS · 源 IP=192.0.2.2 · DUT 地址=192.0.2.1',
            '下发 UBUS session.login',
            '下发只读 UBUS bbfdm.get Device.Ethernet.Link.',
            f'LAN MAC · 查询对象=br-lan · 判据=equal · 基准值="{MAC_A}" · 实际值="{MAC_A}" · 结果=一致 (PASS)',
            '全部适用属性检查通过',
        )])
        web.return_value.login.assert_called_once_with('fixture-property-user', 'fixture-property-secret')
        web.return_value.bbfdm_get.assert_called_once()
        for secret in ('fixture-property-user', 'fixture-property-secret', 'fixture-session-token', 'raw-output-fixture'):
            self.assertNotIn(secret, '\n'.join(lines))

    def test_cycle_gate_retries_only_failed_items_and_accepts_first_valid_baseline(self):
        settings = property_settings()
        version = dict(template_item('software_version'), enabled=True, baseline_source='manual',
                       expected={DUT1['dut_id']: 'v1'})
        settings['items'].append(version)
        calls, notices, lines = [], [], []
        def query(_directory, _binding, items, *_args):
            calls.append([item['id'] for item in items])
            if len(calls) == 1:
                return {'lan_mac': MAC_A, 'software_version': 'v0'}, '', True
            return {'software_version': 'v1'}, '', True

        run = self.make_run(query, settings=settings, notify=notices.append)
        self.assertTrue(run.check_cycle(1, 4, retry_times=2, retry_interval=0, write_detail=lines.append))
        self.assertEqual(calls, [['lan_mac', 'software_version'], ['software_version']])
        rows = run.history.page()['rows']
        by_slot_item = {(row['slot'], row['item_id']): row['state'] for row in rows}
        self.assertEqual(by_slot_item[('cycle:4:gate:1', 'lan_mac')], 'BASELINE_CAPTURED')
        self.assertEqual(by_slot_item[('cycle:4:gate:1', 'software_version')], 'MISMATCH')
        self.assertEqual(by_slot_item[('cycle:4:gate:2', 'software_version')], 'PASS')
        log_text = '\n'.join(lines)
        self.assertIn('第1/2次尝试 · LAN MAC · 查询对象=br-lan · 判据=equal', log_text)
        self.assertIn('基准值="v1" · 实际值="v0" · 结果=不一致 (MISMATCH)', log_text)
        self.assertIn('第2/2次尝试 · 待检查项目：软件版本', log_text)
        self.assertNotIn('第2/2次尝试 · LAN MAC', log_text)
        self.assertIn('基准值="v1" · 实际值="v1" · 结果=一致 (PASS)', log_text)
        self.assertEqual([notice['status'] for notice in notices], ['retry', 'success'])
        self.assertTrue(all(notice['type'] == 'property_history' and notice['cycle'] == 4
                            for notice in notices))

    def test_cycle_gate_records_mismatch_then_timeout_and_fails_after_total_attempts(self):
        settings = property_settings()
        settings['items'][0].update(baseline_source='manual', expected={DUT1['dut_id']: MAC_A})
        notices, lines = [], []
        query = Mock(side_effect=[({'lan_mac': MAC_B}, '', True), ({}, 'field_missing', True), ({}, 'timeout', True)])
        run = self.make_run(query, settings=settings, notify=notices.append)
        self.assertFalse(run.check_cycle(1, 5, retry_times=3, retry_interval=0, write_detail=lines.append))
        self.assertEqual(query.call_count, 3)
        self.assertEqual([notice['status'] for notice in notices], ['retry', 'retry', 'failed'])
        rows = list(reversed(run.history.page()['rows']))
        self.assertEqual([(row['slot'], row['state'], row['reason']) for row in rows], [
            ('cycle:5:gate:1', 'MISMATCH', ''),
            ('cycle:5:gate:2', 'UNKNOWN', 'field_missing'),
            ('cycle:5:gate:3', 'UNKNOWN', 'timeout'),
        ])
        self.assertIn(f'基准值="{MAC_A}" · 实际值="{MAC_B}" · 结果=不一致 (MISMATCH)', '\n'.join(lines))
        self.assertIn('实际值=未取得 · 结果=未知 (UNKNOWN) · 原因=field_missing', '\n'.join(lines))
        self.assertIn(f'基准值="{MAC_A}" · 实际值=未取得 · 结果=未知 (UNKNOWN) · 原因=timeout', '\n'.join(lines))
        self.assertTrue(lines[-1].endswith('已达到尝试次数，属性检查未通过'))

    def test_cycle_gate_logs_skip_for_dut_without_applicable_items(self):
        settings = property_settings()
        settings['items'][0]['dut_ids'] = [DUT2['dut_id']]
        query, lines = Mock(), []
        run = self.make_run(query, settings=settings)
        self.assertTrue(run.check_cycle(1, 2, write_detail=lines.append))
        query.assert_not_called()
        self.assertEqual(lines, ['[属性一致性] 通道1 第2轮 · DUT DUT01 · 跳过属性检测 · 无适用检测项'])
        self.assertEqual(run.history.page()['rows'], [])

    def test_cycle_gate_keeps_query_and_result_when_log_write_fails(self):
        def read(_directory, _binding, _items, _deadline, _cancelled, emit):
            emit('下发只读 UBUS bbfdm.get Device.Ethernet.Link.')
            return {'lan_mac': MAC_A}, '', True

        query = Mock(side_effect=read)
        run = self.make_run(query)
        writer = Mock(side_effect=[None, None, OSError('fixture disk error')])
        self.assertTrue(run.check_cycle(1, 3, write_detail=writer))
        query.assert_called_once()
        self.assertEqual(writer.call_count, 3)
        self.assertEqual([row['state'] for row in run.history.page()['rows']], ['BASELINE_CAPTURED'])
        self.assertIn('通道1 第3轮 · 属性一致性明细写入失败', self.logs)

    def test_cycle_gate_wait_is_interruptible_and_does_not_write_stop_result(self):
        notified = threading.Event()
        notices = []
        def notice(row):
            notices.append(row)
            notified.set()
        query = Mock(return_value=({}, 'timeout', True))
        run = self.make_run(query, notify=notice)
        result, lines = [], []
        worker = threading.Thread(target=lambda: result.append(
            run.check_cycle(1, 6, retry_times=4, retry_interval=30, write_detail=lines.append)))
        worker.start()
        self.assertTrue(notified.wait(1))
        self.stop.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [None])
        self.assertEqual(query.call_count, 1)
        self.assertEqual([row['state'] for row in run.history.page()['rows']], ['UNKNOWN'])
        self.assertEqual([notice['status'] for notice in notices], ['retry'])
        self.assertTrue(lines[-2].endswith('本次检查未通过，等待 30 秒后重试未通过项'))
        self.assertTrue(lines[-1].endswith('属性检测已停止'))
        self.assertFalse(any('第2/4次尝试' in line for line in lines))

    def test_cycle_gate_stop_during_query_writes_no_synthetic_observation(self):
        entered = threading.Event()
        def blocked_query(_directory, _binding, _items, _deadline, cancelled, _emit):
            entered.set()
            while not cancelled():
                time.sleep(.005)
            return {'lan_mac': MAC_A}, 'stop_requested', True
        run = self.make_run(blocked_query)
        result, lines = [], []
        worker = threading.Thread(target=lambda: result.append(
            run.check_cycle(1, 7, retry_times=2, write_detail=lines.append)))
        worker.start()
        self.assertTrue(entered.wait(1))
        self.stop.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [None])
        self.assertEqual(run.history.page()['rows'], [])
        self.assertTrue(lines[-1].endswith('属性检测已停止'))
        self.assertFalse(any('结果=' in line for line in lines))

    def test_final_cycle_uses_verified_existing_read_and_never_starts_new_query(self):
        readback = {}
        PropertyRun.keep_verified_read(readback, 'echo version', "option software_version 'wrong'")
        self.assertEqual(readback, {})
        PropertyRun.keep_verified_read(readback, 'cat /etc/config/deviceinfo', "option software_version '9.2.1'")
        query = Mock()
        run = self.make_run(query, settings=property_settings('software_version'))
        run.power_window(1, 1, 0, 'no_final_cycle_window', '192.0.2.1', readback)
        run.pending.join()
        result = run.history.page()['rows'][0]
        self.assertEqual((result['state'], result['acquisition']), ('BASELINE_CAPTURED', 'existing_read'))
        query.assert_not_called()

    def test_aging_monotonic_merge_lease_failure_and_unsupported_fields(self):
        clock = [0.]
        query = Mock(return_value=({'lan_mac': MAC_B}, '', True))
        settings = property_settings()
        settings['items'].append(dict(template_item('wifi_bssid'), enabled=True, selector='6G/1'))
        run = self.make_run(query, settings=settings, targets=(DUT1,DUT2), monotonic=lambda: clock[0])
        run.poll_aging()
        run.pending.join()
        clock[0] = 10000
        run.poll_aging()
        run.poll_aging()
        run.pending.join()
        self.assertEqual(query.call_count, 4)
        self.assertEqual(run.history.page()['counts'], {'BASELINE_CAPTURED': 2, 'PASS': 2, 'UNKNOWN': 4, 'SKIPPED': 4})
        self.assertEqual({result['reason'] for result in run.history.page()['rows'] if result['state'] == 'UNKNOWN'},
                         {'unsupported'})
        run.source = PropertyRunSource('project-A', 'run-A', self.root / 'history', ())
        clock[0] += 300
        run.poll_aging()
        run.pending.join()
        self.assertEqual(query.call_count, 4)
        self.assertEqual(run.history.page()['counts']['SKIPPED'], 8)

    def test_stop_waits_for_owned_worker_and_leaves_other_run_available(self):
        started, release = threading.Event(), threading.Event()
        def block(_directory, _binding, _items, _deadline, cancelled, _emit):
            started.set()
            while not release.wait(.005) and not cancelled():
                pass
            return {'lan_mac': MAC_A}, '', True
        first = self.make_run(block)
        first.poll_aging()
        self.assertTrue(started.wait(1))
        other_stop = threading.Event()
        other_source = PropertyRunSource('project-B', 'run-B', self.root / 'other', ('adapter:lab-a',))
        other = PropertyRun(other_source, self.root, property_settings(), (DUT1,), other_stop, lambda _: None,
                            inventory=lambda: [NIC], query=lambda *_: ({'lan_mac': MAC_B}, '', True))
        self.addCleanup(other.close)
        other.poll_aging()
        other.pending.join()
        self.assertEqual(other.history.page()['counts'], {'BASELINE_CAPTURED': 1})
        self.stop.set()
        first.close()
        self.assertFalse(first.worker.is_alive())
        self.assertEqual(first.pending.qsize(), 0)
        self.assertEqual(first.history.page()['counts'], {'CANCELLED': 1})


class PropertyTransportTests(unittest.TestCase):
    def test_telnet_loopback_closes_on_cancellation_without_using_partial_json(self):
        import re
        import socket
        from concurrent.futures import ThreadPoolExecutor
        from src.services.property_consistency_query import query_properties

        cancel = threading.Event()
        def serve():
            with listener.accept()[0] as connection:
                connection.settimeout(3)
                self.assertEqual(connection.recv(1), b'\r')
                connection.sendall(b'private-banner\r\n#')
                packet = b''
                while not packet.endswith(b'\r'):
                    chunk = connection.recv(1024)
                    self.assertTrue(chunk)
                    packet += chunk
                self.assertIn(b'ubus call bbf.shell get', packet)
                tag = re.search(rb'DP[0-9a-f]+B', packet)[0]
                connection.sendall(packet + b'\r\n' + tag + b'\r\n{"SoftwareVersion":"v1"}\r\n')
                # The command has not finished. Even valid-looking JSON is not evidence yet.
                cancel.set()
                self.assertEqual(connection.recv(1), b'')

        with tempfile.TemporaryDirectory() as folder, socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            listener.settimeout(3)
            root = Path(folder)
            config = dict(property_settings('software_version'), login_method='telnet')
            atomic_json(root / FILE_NAME, config)
            (root / 'test_project_config.ini').write_text(
                f'[telnet]\nport={listener.getsockname()[1]}\ntimeout=5\ntelnet_no_user_password_flag=1\n'
                'login_success_flag=#\n', encoding='utf-8')
            logs = []
            with ThreadPoolExecutor(1) as pool:
                served = pool.submit(serve)
                result = query_properties(root, dict(source='127.0.0.1', target='127.0.0.1'), config['items'],
                                          time.monotonic() + 5, cancel.is_set, logs.append)
                served.result(timeout=4)
            self.assertEqual(result, ({}, 'stop_requested', True))
            self.assertNotIn('private-banner', str(logs))

    def test_all_templates_use_one_bound_telnet_session_and_the_same_field_selection(self):
        from functools import partial
        from line_check_assistant.test_item_config_store import TestItemConfigStore
        from src.core.property_telnet import PropertyTelnetClient
        from src.services.property_consistency_query import query_properties
        from test_property_telnet import Transcript

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            settings = dict(defaults(), enabled=True, login_method='telnet')
            selectors = {'wan_mac': 'WAN-2', 'wan_service': 'WAN-2', 'wifi_bssid': '5G/2'}
            for row in settings['items']:
                row.update(enabled=True, selector=selectors.get(row['template'], row['selector']))
            atomic_json(root / FILE_NAME, settings)
            (root / 'test_project_config.ini').write_text(
                '[telnet]\nport=2323\ntimeout=5\ninput_user_flag=Login:\ninput_password_flag=Password:\n'
                'user=fake-operator\npassword=fake-secret\nlogin_success_flag=#\n', encoding='utf-8')
            payloads = {
                'Device.Ethernet.Link.': {'Link': [{'Name': 'br-lan', 'MACAddress': MAC_A}]},
                'Device.IP.Interface.': {'Interface': [{'Name': 'WAN-1', 'X_SDMC_MacAddress': MAC_A},
                    {'Name': 'WAN-2', 'X_SDMC_MacAddress': MAC_B, 'LowerLayers': 'Device.Ethernet.VLANTermination.3.'}]},
                'Device.WiFi.X_SDMC_Mapping_5G': {'X_SDMC_Mapping_5G': '1,1,1@1,2,2'},
                'Device.WiFi.SSID.': {'SSID': [{'X_SDMC_Instance': 7}, {'X_SDMC_Instance': 11}]},
                'Device.WiFi.SSID.11.BSSID': {'BSSID': MAC_B},
                'Device.DeviceInfo.SerialNumber': {'SerialNumber': '000123'},
                'Device.DeviceInfo.SoftwareVersion': {'Device.DeviceInfo.SoftwareVersion': 'v2'},
                'Device.DeviceInfo.HardwareVersion': {'HardwareVersion': 'HW-A'},
                'Device.Ethernet.VLANTermination.3.VLANID': {'VLANID': '600'},
            }
            telnet = TestItemConfigStore(root / 'test_project_config.ini').load().telnet
            responses = [(4, 'Object bbf.shell not found'), *((0, json.dumps(v)) for v in payloads.values())]
            wire = Transcript(telnet, responses)
            factory = Mock(return_value=wire)
            logs, web = [], Mock()
            with patch('src.services.property_consistency_query.PropertyTelnetClient',
                       partial(PropertyTelnetClient, session_factory=factory)):
                values, _, attempted = query_properties(root, dict(source='192.0.2.2', target='192.0.2.1'),
                    settings['items'], time.monotonic() + 4, lambda: False, logs.append, client_factory=web)
            self.assertTrue(attempted)
            self.assertEqual(values, dict(lan_mac=MAC_A, wan_mac=MAC_B, wifi_bssid=MAC_B, serial_number='000123',
                software_version='v2', hardware_version='HW-A', wan_service=dict(vlan='600', mode='router')))
            factory.assert_called_once()
            args = factory.call_args.kwargs
            self.assertEqual((args['bind_ip'], args['device_host'], args['device_port']), ('192.0.2.2', '192.0.2.1', 2323))
            self.assertLessEqual(args['connect_timeout'], 4)
            self.assertEqual(wire.closed, 1)
            self.assertEqual([json.loads(cmd.split("'")[1])['path'] for cmd in wire.commands[1:]], list(payloads))
            self.assertTrue(all(cmd.startswith('ubus call bbfdm get ') for cmd in wire.commands[1:]))
            web.assert_not_called()
            for secret in ('fake-operator', 'fake-secret', '000123', 'TX UBUS', 'session.login'):
                self.assertNotIn(secret, str(logs))

    def test_telnet_settings_errors_and_login_failure_never_use_web_or_leak_credentials(self):
        from src.core.property_telnet import PropertyTelnetError
        from src.services.property_consistency_query import query_properties
        with tempfile.TemporaryDirectory() as folder, patch('src.services.property_consistency_query.PropertyTelnetClient') as client:
            root = Path(folder)
            config = dict(property_settings(), login_method='telnet')
            atomic_json(root / FILE_NAME, config)
            logs, web = [], Mock()
            def query(cancelled=False):
                return query_properties(root, dict(source='192.0.2.2', target='192.0.2.1'), config['items'],
                    time.monotonic() + 1, lambda: cancelled, logs.append, client_factory=web)
            self.assertEqual(query(), ({}, 'telnet_settings_invalid', False))
            client.assert_not_called()
            (root / 'test_project_config.ini').write_text(
                '[telnet]\nport=23\ntimeout=5\ntelnet_no_user_password_flag=1\nlogin_success_flag=#\n',
                encoding='utf-8')
            self.assertEqual(query(True), ({}, 'stop_requested', False))
            client.assert_not_called()
            client.return_value.login.side_effect = PropertyTelnetError('telnet_login_failed')
            self.assertEqual(query(), ({}, 'telnet_login_failed', True))
            client.return_value.close.assert_called_once()
            client.return_value.bbfdm_get.assert_not_called()
            web.assert_not_called()
            self.assertNotIn('fixture-property', str(logs))

    def test_registered_queries_extract_only_exact_fields_and_use_saved_web_login(self):
        from dataclasses import replace
        from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore
        from src.services.property_consistency_query import query_properties
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SampleUpgradeSettingsStore(root / 'sample_upgrade_settings.ini')
            binding = {'source': '192.0.2.2', 'target': '192.0.2.1'}
            items = [template_item('lan_mac'), template_item('serial_number'), template_item('software_version')]
            fake = Mock()
            self.assertEqual(query_properties(root, binding, items, time.monotonic() + 2, lambda: False,
                                             lambda _: None, client_factory=fake),
                             ({}, 'credentials_unconfigured', False))
            fake.assert_not_called()
            store.save(replace(store.load(), parameter_initial_username='fixture-web-user',
                               parameter_initial_password='fixture-web-secret'))
            self.assertEqual(query_properties(root, binding, items, time.monotonic() + 2, lambda: False,
                                             lambda _: None, client_factory=fake),
                             ({}, 'credentials_unconfigured', False))
            fake.assert_not_called()
            from src.services.project_store import ProjectStore
            atomic_json(root / FILE_NAME, property_settings())
            snapshot = root / 'snapshot'
            snapshot.mkdir()
            ProjectStore._copy_config(root, snapshot)
            changed = property_settings()
            changed['ubus_credentials'] = dict(username='other-property', password='other-secret')
            atomic_json(root / FILE_NAME, changed)
            client = fake.return_value
            client.login.return_value = 'fixture-session'
            by_path = {'Device.Ethernet.Link.': {'Link': [{'Name': 'br-lan', 'MACAddress': MAC_A},
                       {'Name': 'different-interface', 'MACAddress': MAC_B}], 'Secret': 'raw-output-fixture'},
                       'Device.DeviceInfo.SerialNumber': {'SerialNumber': 'fixture-serial'},
                       'Device.DeviceInfo.SoftwareVersion': {}}
            client.bbfdm_get.side_effect = lambda session, path, _: [0, by_path[path]]
            logs = []
            result = query_properties(snapshot, binding, items, time.monotonic() + 2, lambda: False,
                                      logs.append, client_factory=fake)
            self.assertEqual(result, ({'lan_mac': MAC_A, 'serial_number': 'fixture-serial'}, 'field_missing', True))
            client.login.assert_called_once_with('fixture-property-user', 'fixture-property-secret')
            client.close.assert_called_once()
            self.assertEqual({call.args[1] for call in client.bbfdm_get.call_args_list}, set(by_path))
            self.assertNotIn('fixture-web-secret', str(logs))
            self.assertNotIn('fixture-property-secret', str(logs))
            self.assertNotIn('raw-output-fixture', str(logs))

    def test_wifi_mapping_and_wan_vlan_query_avoid_access_point_and_ppp_config(self):
        from dataclasses import replace
        from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore
        from src.services.property_consistency_query import query_properties
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SampleUpgradeSettingsStore(root / 'sample_upgrade_settings.ini')
            store.save(replace(store.load(), parameter_initial_username='fixture', parameter_initial_password='fake'))
            atomic_json(root / FILE_NAME, property_settings())
            paths = {'Device.WiFi.X_SDMC_Mapping_5G': {'X_SDMC_Mapping_5G': '1,1,1'},
                     'Device.WiFi.SSID.': {'SSID': [{'X_SDMC_Instance': 11}]},
                     'Device.WiFi.SSID.11.BSSID': {'BSSID': MAC_A},
                     'Device.IP.Interface.': {'Interface': [{'Name': 'WAN-1',
                         'LowerLayers': 'Device.Ethernet.VLANTermination.12.'}]},
                     'Device.Ethernet.VLANTermination.12.VLANID': {'VLANID': '600'}}
            factory = Mock()
            client = factory.return_value
            client.bbfdm_get.side_effect = lambda _, path, optional=None: [0, paths[path]]
            items = [dict(template_item('wifi_bssid'), selector='5G/1'),
                     dict(template_item('wan_service'), selector='WAN-1')]
            values, _, attempted = query_properties(root, {'source': '192.0.2.2', 'target': '192.0.2.1'},
                items, time.monotonic() + 2, lambda: False, lambda _: None, client_factory=factory)
            self.assertTrue(attempted)
            self.assertEqual(values, {'wifi_bssid': MAC_A, 'wan_service': {'vlan': '600', 'mode': 'router'}})
            self.assertEqual({call.args[1] for call in client.bbfdm_get.call_args_list}, set(paths))
            client.call.assert_not_called()

    def test_absolute_deadline_aborts_dripping_http_response(self):
        class DripHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200)
                self.send_header('Content-Length', '80')
                self.end_headers()
                try:
                    for _ in range(80):
                        self.wfile.write(b'x')
                        self.wfile.flush()
                        time.sleep(.045)
                except OSError:
                    pass
        with ThreadingHTTPServer(('127.0.0.1', 0), DripHandler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                start = time.monotonic()
                from unittest.mock import patch
                with patch('src.core.ubus_http_client.ip_is_bindable_locally', return_value=True):
                    with QueryBudget(start + .22, lambda: False) as budget:
                        client = UbusHttpClient('127.0.0.1', '127.0.0.1', server.server_port, read_budget=budget)
                        try:
                            with self.assertRaises((UbusTransportError, TimeoutError)):
                                client.bbfdm_get('session-fake', 'Device.DeviceInfo.SoftwareVersion')
                        finally:
                            client.close()
                    self.assertLess(time.monotonic() - start, 1.5)
            finally:
                server.shutdown()
                worker.join()
