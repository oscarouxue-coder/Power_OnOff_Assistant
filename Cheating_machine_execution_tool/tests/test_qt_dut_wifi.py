"""WiFi adapter over original batch/single/core with fake UBUS and fake time."""
from dataclasses import asdict, replace
from itertools import product
import json
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
import test_qt_dut_configuration as base
from qt_execution_fakes import configure_project
from qt_wifi_fakes import WifiHarness
from src.models.capabilities import CapabilityError
from src.models.dut_config_models import DutWifiRadioSettings, DutWifiSettings
from src.models.dut_wifi_form import wifi_editor_defaults, wifi_status_form_values


def parameters(settings):
    if isinstance(settings, dict):
        return dict(settings)
    def clean(value):
        if isinstance(value,dict):return {k:clean(v) for k,v in value.items() if not k.startswith('supported_') and v is not None}
        return value
    return clean(asdict(settings))


class QtDutWifiTests(unittest.TestCase):
    cleanup_runtime=base.QtDutConfigurationTests.cleanup_runtime
    wait=base.QtDutConfigurationTests.wait
    finish=base.QtDutConfigurationTests.finish

    def setUp(self):
        base.QtDutConfigurationTests.setUp(self)
        self.wifi=WifiHarness()
        for name,handler in (
            ('src.services.qt_dut_configuration.run_dut_status_query_batch',self.wifi.query_batch),
            ('src.services.qt_dut_configuration.run_dut_advanced_config_batch',self.wifi.configure_batch)):
            handle=patch(name,side_effect=handler);handle.start();self.addCleanup(handle.stop)
        self.addCleanup(self.wifi.release.set)
        self.addCleanup(self.wifi.release_settle.set)

    def preview(self,feature='wifi_2g',query=False,settings=None,increment=False,ids=None,index='1',query_id='',segment=None,
                assignments=None):
        args=dict(token=self.token,action=feature+('_query' if query else '_configure'),channel_ids=ids or [1,7],
            username='fixture-user',password='fixture-private-password',parallel_count=2,ssid_index=index)
        if assignments is not None:
            args.update(channel_assignments=assignments, query_id=query_id)
            if settings is not None or increment:
                args.update(settings=parameters(settings or {}), increment_ssid=increment)
        elif not query:
            args.update(settings=parameters(settings if settings is not None else wifi_editor_defaults(feature)),
                        increment_ssid=increment, query_id=query_id)
        if segment is not None:
            args['ssid_increment_segment'] = segment
        return self.execution.dut_command('preview',args)

    def execute(self,confirmation):
        self.execution.dut_command('execute',dict(token=self.token,confirmation=confirmation['confirmation']))

    def query(self,feature='wifi_2g',ids=None,index='1'):
        self.execute(self.preview(feature,query=True,ids=ids,index=index));return self.finish()

    def test_6g_preview_compares_final_names_and_masks_unknown_and_reused_keys(self):
        first, second = (self.wifi.state(channel) for channel in ('通道 1', '通道 7'))
        first.ssids['Device.WiFi.SSID.13.']['SSID'] = 'Lab01_6G'
        second.ssids['Device.WiFi.SSID.13.']['SSID'] = 'Lab01_6G'
        second.aps['Device.WiFi.AccessPoint.23.']['Security']['X_SDMC_Key'] = '********'
        q = self.query('wifi_6g')['wifi_queries']['wifi_6g']
        summary = self.preview('wifi_6g', settings=dict(ssid='Lab01_6G', password='password6g'),
                               increment=True, query_id=q['query_id'])['summary']
        self.assertIn('DUT01 · 原值重发 SSID、WiFi 密码', summary)
        self.assertIn('DUT07 · 变更 SSID · 原值未知 WiFi 密码', summary)
        self.assertIn('SSID=Lab02_6G', summary)
        self.assertNotIn('同射频', summary)
        for secret in ('password6g', '********', 'fixture-private-password'):
            self.assertNotIn(secret, summary)
        self.assertFalse(self.wifi.events)

    def test_6g_preview_groups_radio_impact_by_actual_slot_indices_and_selected_fields(self):
        self.wifi.mapping_count = 1
        first = self.wifi.state('通道 1')
        first.mapping_6g = '3,3,3@4,4,4@3,5,5'
        first.radios['Device.WiFi.Radio.34.'] = dict(X_SDMC_Instance=34, OperatingFrequencyBand='6GHz')
        for i, radio in ((4, 34), (5, 33)):
            first.ssids[f'Device.WiFi.SSID.1{i}.'] = dict(
                X_SDMC_Instance=10+i, Enable=False, LowerLayers=f'Device.WiFi.Radio.{radio}.')
            first.aps[f'Device.WiFi.AccessPoint.2{i}.'] = dict(
                X_SDMC_Instance=20+i, SSIDReference=f'Device.WiFi.SSID.1{i}.')
        q = self.query('wifi_6g')['wifi_queries']['wifi_6g']
        for changes in (dict(channel='21'), dict(channel_bandwidth='80MHz'), dict(operating_mode='ax'),
                        dict(transmit_power='50')):
            with self.subTest(changes=changes):
                summary = self.preview('wifi_6g', settings=changes, query_id=q['query_id'])['summary']
                self.assertIn('DUT01 · 下发射频参数可能影响同射频的 SSID 3\n', summary)
                self.assertEqual(summary.count('同射频'), 1)
                self.assertIn('DUT01、DUT07 · ', summary)
        local = self.preview('wifi_6g', settings=dict(enabled=False), query_id=q['query_id'])['summary']
        self.assertNotIn('同射频', local)
        self.assertIn('变更 启用 WiFi', local)
        self.assertFalse(self.wifi.events)

    def test_blank_or_location_only_is_rejected_before_network(self):
        for raw in ({}, {'ssid_index':'1', 'band':'2.4G'}, {'ssid':'  ', 'channel':'', 'password':''}):
            with self.subTest(raw=raw), self.assertRaisesRegex(CapabilityError, '至少填写一项'):
                self.preview(settings=raw)
        with self.assertRaises(CapabilityError):
            self.preview(settings={'channel':'6'}, increment=True)
        self.assertFalse(self.wifi.network_calls)
        self.assertIsNone(self.execution.dut.pending)

    def test_channel_only_skips_entire_ap_and_does_not_compare_unselected_ssid(self):
        self.wifi.mismatch = True
        preview = self.preview(settings={'channel':'6', 'operating_mode':'', 'password':'', 'ssid':''})
        self.assertIn('信道=6', preview['summary'])
        for text in ('协议=', '带宽=', '双频合一=', '认证模式=', 'WiFi 密码'):
            self.assertNotIn(text, preview['summary'])
        self.execute(preview)
        self.assertEqual(self.finish()['state'], 'succeeded')
        for state in self.wifi.states.values():
            self.assertEqual([call[4]['paths'] for call in state.calls if call[0] == 'call'],
                             [[dict(addr='Device.WiFi.Radio.31.', obj_path={'X_SDMC_ChannelEnabled':'6'})]])
        job = self.execution.jobs[self.execution.dut.latest]
        receipt = self.execution.capabilities.jobs.status(self.execution.dut.latest, job['authority'])
        for row in receipt['request']['arguments']['wifi']['targets']:
            self.assertEqual(row['settings'], {'channel':'6'})

    def test_6g_only_name_after_query_with_masked_key_preserves_key(self):
        state = self.wifi.state('通道 1')
        state.aps['Device.WiFi.AccessPoint.23.']['Security']['X_SDMC_Key'] = '********'
        q = self.query('wifi_6g', ids=[1])['wifi_queries']['wifi_6g']
        self.assertNotIn('password', q['settings'])
        self.execute(self.preview('wifi_6g', settings={'ssid':'New6G'}, ids=[1], query_id=q['query_id']))
        self.assertEqual(self.finish()['state'], 'succeeded')
        self.assertEqual([c[4]['paths'] for c in state.calls if c[0] == 'call'],
                         [[dict(addr='Device.WiFi.SSID.13.', obj_path={'SSID':'New6G'})]])

    def test_different_radio_modes_allow_common_width_without_writing_either_mode(self):
        other = self.wifi.state('通道 7').radios['Device.WiFi.Radio.31.']
        other.update(OperatingStandards='b,g,n', X_SDMC_ModeBWMap={'list':[{'standard':'b,g,n','bw':'20MHz,20/40MHz'}]})
        q = self.query()['wifi_queries']['wifi_2g']
        self.assertNotIn('operating_mode', q['settings'])
        self.assertEqual(q['settings']['channel_bandwidth'], '20/40MHz')
        self.assertFalse(q['choices']['mode_bandwidths'])
        with self.assertRaises(CapabilityError):
            self.preview(settings={'channel_bandwidth':'40MHz'}, query_id=q['query_id'])
        self.execute(self.preview(settings={'channel_bandwidth':'20MHz'}, query_id=q['query_id']))
        self.assertEqual(self.finish()['state'], 'succeeded')
        for state in self.wifi.states.values():
            paths = [c[4]['paths'] for c in state.calls if c[0] == 'call']
            self.assertEqual(paths, [[dict(addr='Device.WiFi.Radio.31.', obj_path={'OperatingChannelBandwidth':'20MHz'})]])
        self.assertEqual(other['OperatingStandards'], 'b,g,n')

    def test_direct_false_and_zero_after_failed_query_are_not_defaults(self):
        self.wifi.mapping_count = 0
        q = self.query()['wifi_queries']['wifi_2g']
        self.assertFalse(q['all_succeeded'])
        self.assertIsNone(q['settings'])
        self.wifi.mapping_count = 8
        direct = self.preview(settings={'wmm_enabled':False, 'max_associations':'0'})
        self.assertIn('WMM=关闭', direct['summary'])
        self.execute(direct)
        self.assertEqual(self.finish()['state'], 'succeeded')
        for state in self.wifi.states.values():
            self.assertEqual([c[4]['paths'] for c in state.calls if c[0] == 'call'],
                             [[dict(addr='Device.WiFi.AccessPoint.21.',
                                    obj_path={'WMMEnable':'0', 'MaxAllowedAssociations':'0'})]])

    def test_editor_explicitly_drops_stale_choices_after_index_round_trip(self):
        q = self.query()['wifi_queries']['wifi_2g']
        with self.assertRaises(CapabilityError):
            self.preview(settings={'channel':'13'}, query_id=q['query_id'])
        self.assertTrue(self.preview(settings={'channel':'13'}, query_id='')['confirmation'])
        self.assertFalse(self.wifi.events)

    def test_query_from_closed_window_does_not_autofill_new_editor(self):
        self.wifi.release.clear()
        self.execute(self.preview(query=True))
        self.wait(lambda: bool(self.wifi.calls))
        self.execution.dut_command('detach', dict(token=self.token))
        self.token = self.execution.dut_command('show', {})['token']
        self.wifi.release.set()
        result = self.finish()
        self.assertEqual(result['state'], 'succeeded')
        self.assertEqual(result['wifi_queries'], {})

    def test_changed_project_discards_queried_settings(self):
        self.query()
        self.execution.dut._next_binding_check = 0
        with patch.object(self.execution, '_binding', return_value='new-revision'):
            result = self.execution.dut_command('poll', dict(token=self.token))
            self.assertTrue(result['configuration_changed'])
            self.assertEqual(result['wifi_queries'], {})

    def test_6g_rejects_stale_query_and_incompatible_radio_settings(self):
        with self.assertRaises(CapabilityError):
            self.preview('wifi_6g', settings={})
        self.assertFalse(self.wifi.calls)
        query = self.query('wifi_6g')['wifi_queries']['wifi_6g']
        actual = DutWifiSettings(**query['settings'])
        self.assertIsNone(actual.peer_radio)
        for change in (dict(dual_band_enabled=True), dict(peer_radio=DutWifiRadioSettings('5G')),
                       dict(band='5G'), dict(channel_bandwidth='320MHz'), dict(password='********'),
                       dict(channel='36'), dict(security_mode='WPA2-Personal')):
            with self.subTest(change=change), self.assertRaises(CapabilityError):
                self.preview('wifi_6g', settings=replace(actual, **change), query_id=query['query_id'])
        for change in (dict(query_id=query['query_id'], ids=[1]),
                       dict(query_id=query['query_id'], index='2')):
            with self.subTest(change=change), self.assertRaises(CapabilityError):
                self.preview('wifi_6g', settings=replace(actual, ssid_index=change.get('index','1')), **change)
        self.wifi.state('通道 7').mapping_6g = ''
        failed = self.query('wifi_6g')['wifi_queries']['wifi_6g']
        self.assertFalse(failed['all_succeeded'])
        self.assertFalse(failed['choices'])
        for ticket in (failed, query):
            with self.assertRaises(CapabilityError):
                self.preview('wifi_6g', settings=actual, query_id=ticket['query_id'])
        self.assertFalse(self.wifi.events)

    def test_channel_batch_binds_by_dut_in_all_bands_and_only_writes_radio(self):
        self.identities = configure_project(self.workspace, self.context, numbers=[1, 2, 3])
        for feature, radio, channels in (('wifi_2g', 31, ('1', '6', '11')),
                                          ('wifi_5g', 32, ('36', '40', '44')),
                                          ('wifi_6g', 33, ('5', '21', '37'))):
            with self.subTest(feature=feature):
                self.wifi.events.clear()
                for state in self.wifi.states.values():
                    state.calls.clear()
                assigned = dict(enumerate(channels, 1))
                confirmation = self.preview(feature, ids=[2, 3, 1], assignments=[
                    dict(channel_id=n, channel=assigned[n]) for n in (3, 1, 2)])
                for number, channel in assigned.items():
                    self.assertRegex(confirmation['summary'], rf'DUT0{number} / [^\n]+信道 原值未知 → {channel}\b')
                self.assertFalse(self.wifi.events)
                self.execute(confirmation)
                receipt = self.finish()
                self.assertEqual(receipt['state'], 'succeeded', receipt['rows'])
                self.assertEqual(self.wifi.events.count(('wait', 'batch', 60)), 1)
                for row in receipt['rows']:
                    number = row['number']
                    self.assertEqual(row['target_channel'], assigned[number])
                    self.assertEqual(row['readback_channel'], assigned[number])
                    calls = self.wifi.state(f'通道 {number}').calls
                    writes = [c[4]['paths'] for c in calls if c[0] == 'call']
                    self.assertEqual(len(writes), 1)
                    self.assertEqual([p['addr'] for p in writes[0]], [f'Device.WiFi.Radio.{radio}.'])
                    self.assertEqual(writes[0][0]['obj_path'], {'X_SDMC_ChannelEnabled': assigned[number]})

    def test_channel_batch_uses_disjoint_live_options_and_rejects_invalid_assignment(self):
        for number, channel in ((1, '21'), (7, '53')):
            radio = self.wifi.state(f'通道 {number}').radios['Device.WiFi.Radio.33.']
            radio['X_SDMC_ChannelsSupported'] = radio['X_SDMC_ChannelEnabled'] = channel
        query = self.query('wifi_6g')['wifi_queries']['wifi_6g']
        ticket = query['query_id']
        self.assertEqual(query['target_channels']['1']['choices'], ('21',))
        self.assertEqual(query['target_channels']['7']['choices'], ('53',))
        self.assertFalse(query['choices']['channel'])
        a = dict(channel_id=1, channel='21')
        b = dict(channel_id=7, channel='53')
        for assignments in ([a], [a, a], [a, dict(b, channel_id=2)], [a, dict(b, channel='21')]):
            with self.assertRaises(CapabilityError):
                self.preview('wifi_6g', assignments=assignments, query_id=ticket)
        confirmation = self.preview('wifi_6g', assignments=[b, a], query_id=ticket)
        self.execution.dut_command('cancel', dict(token=self.token))
        with self.assertRaises(CapabilityError):
            self.execute(confirmation)
        self.assertFalse(self.wifi.events)
        self.execute(self.preview('wifi_6g', assignments=[b, a], query_id=ticket))
        self.assertEqual(self.finish()['state'], 'succeeded')

    def test_dual_channel_batch_combines_increment_password_and_pending_bandwidth(self):
        self.identities = configure_project(self.workspace, self.context, numbers=[1, 2, 3])
        self.execution.dut._next_binding_check = 0
        self.execution.dut_command('poll', dict(token=self.token))
        channels = {1: ('1', '149'), 2: ('6', '153'), 3: ('11', '157')}
        for number in channels:
            fixture = self.wifi.dual_fixture(f'通道 {number}')
            fixture.radios['Device.WiFi.Radio.32.'].update(OperatingChannelBandwidth='160MHz',
                X_SDMC_ChannelEnabled='36')
        ids = [3, 1, 2]
        ticket = self.query(ids=ids)['wifi_queries']['wifi_2g']['query_id']
        assignments = [dict(channel_id=n, channel=primary, peer_channel=peer) for n, (primary, peer) in channels.items()]
        settings = dict(ssid='Lab01_WiFi', password='fixture-wifi-batch-password', dual_band_enabled=True,
                        peer_radio=dict(band='5G', channel_bandwidth='80MHz'))

        with self.assertRaisesRegex(CapabilityError, 'DUT03.*5G'):
            self.preview(ids=ids, assignments=assignments, query_id=ticket,
                         settings=dict(settings, peer_radio=dict(band='5G', channel_bandwidth='160MHz')))
        incomplete = [dict(row) for row in assignments]
        incomplete[-1].pop('peer_channel')
        with self.assertRaisesRegex(CapabilityError, 'DUT03'):
            self.preview(ids=ids, assignments=incomplete, settings=settings, query_id=ticket)
        self.assertFalse(self.wifi.events)

        confirmation = self.preview(ids=ids, settings=settings, assignments=assignments, increment=True, query_id=ticket)
        self.assertNotIn(settings['password'], confirmation['summary'])
        self.assertIn('WiFi 密码已填写', confirmation['summary'])
        for position, number in enumerate(ids, 1):
            primary, peer = channels[number]
            self.assertRegex(confirmation['summary'], rf'DUT0{number} .*SSID=Lab0{position}_WiFi .*→ {primary} / 5G 信道 36 → {peer}')
        self.execute(confirmation)
        receipt = self.finish()
        self.assertEqual(receipt['state'], 'succeeded', receipt['rows'])
        self.assertEqual(self.wifi.events.count(('wait', 'batch', 60)), 1)
        for row in receipt['rows']:
            number = row['number']
            primary, peer = channels[number]
            self.assertEqual((row['readback_channel'], row['readback_peer_channel']), (primary, peer))
            writes = [c[4]['paths'] for c in self.wifi.state(f'通道 {number}').calls if c[0] == 'call']
            self.assertEqual(len(writes), 2)
            self.assertEqual(writes[0], [
                {'addr': 'Device.WiFi.Radio.32.', 'obj_path': {'OperatingChannelBandwidth': '80MHz'}},
            ])
            by_path = {entry['addr']: entry['obj_path'] for entry in writes[1]}
            self.assertEqual(by_path['Device.WiFi.Radio.31.'], {'X_SDMC_ChannelEnabled': primary})
            self.assertEqual(by_path['Device.WiFi.Radio.32.'], {'X_SDMC_ChannelEnabled': peer})
            for ssid, ap in ((11, 21), (12, 22)):
                self.assertEqual(by_path[f'Device.WiFi.SSID.{ssid}.']['SSID'], f'Lab0{ids.index(number)+1}_WiFi')
                self.assertEqual(by_path[f'Device.WiFi.AccessPoint.{ap}.Security.']['X_SDMC_Key'], settings['password'])

    def test_5g_first_stage_failure_leaves_other_dut_eligible_for_batch_readback(self):
        first, second = (self.wifi.state(f'通道 {number}') for number in (1, 7))
        for state in (first, second):
            state.radios['Device.WiFi.Radio.32.'].update(
                X_SDMC_ChannelsSupported='auto,36,153',
                X_SDMC_ChanBWMap={'160MHz': ['auto', 36], '80MHz': ['auto', 36, 153]},
            )
        with patch.object(first, 'call', return_value=[9]) as reject:
            self.execute(self.preview('wifi_5g', settings=dict(channel_bandwidth='80MHz'),
                                      assignments=[dict(channel_id=n, channel='153') for n in (1, 7)]))
            rows = {row['number']: row for row in self.finish()['rows']}

        reject.assert_called_once()
        self.assertEqual(reject.call_args.args[3]['paths'], [
            {'addr': 'Device.WiFi.Radio.32.', 'obj_path': {'OperatingChannelBandwidth': '80MHz'}},
        ])
        self.assertFalse(rows[1]['ok'])
        self.assertIn('第二阶段未下发', rows[1]['message'])
        self.assertEqual(first.radios['Device.WiFi.Radio.32.']['X_SDMC_ChannelEnabled'], 'auto')
        self.assertTrue(rows[7]['ok'])
        self.assertEqual(rows[7]['readback_channel'], '153')
        self.assertEqual(self.wifi.events.count(('wait', 'batch', 60)), 1)
        self.assertFalse(any(event[:2] == ('verify', '通道 1') for event in self.wifi.events))

    def test_6g_manual_and_batch_skip_invalid_mapping_and_keep_unverified_on_stop(self):
        missing = self.wifi.state('通道 7')
        missing.mapping_6g = ''
        self.execute(self.preview('wifi_6g', settings={'channel': '21'}))
        rows = {row['number']: row for row in self.finish()['rows']}
        self.assertTrue(rows[1]['ok'])
        self.assertFalse(rows[7]['ok'])
        self.assertFalse(any(c[0] == 'call' for c in missing.calls))

        self.wifi.events.clear()
        self.wifi.settle_entered.clear()
        self.wifi.release_settle.clear()
        self.execute(self.preview('wifi_6g', assignments=[dict(channel_id=1, channel='37'),
                                                          dict(channel_id=7, channel='53')]))
        self.assertTrue(self.wifi.settle_entered.wait(4))
        self.execution.dut_command('stop', dict(token=self.token))
        self.wifi.release_settle.set()
        receipt = self.finish()
        rows = {row['number']: row for row in receipt['rows']}
        self.assertEqual(receipt['state'], 'stopped')
        self.assertIn('未完成回读', rows[1]['message'])
        self.assertNotIn('readback_channel', rows[1])
        self.assertFalse(any(c[0] == 'call' for c in missing.calls))

    def test_6g_different_devices_use_intersection_and_one_wait_for_increment(self):
        second = self.wifi.state('通道 7')
        second.ssids['Device.WiFi.SSID.13.']['SSID'] = 'Other'
        radio = second.radios['Device.WiFi.Radio.33.']
        radio['X_SDMC_ChannelsSupported'] = '21,53'
        radio['X_SDMC_ModeBWMap'] = {'list':[{'standard':'ax','bw':['80MHz','160MHz']}]}
        query = self.query('wifi_6g')['wifi_queries']['wifi_6g']
        self.assertNotIn('ssid', query['settings'])
        self.assertEqual(query['settings']['operating_mode'], 'ax')
        self.assertEqual(query['choices']['channel'], ('auto','21','53'))
        self.assertEqual(set(query['choices']['mode_bandwidths']), {('ax','80MHz'),('ax','160MHz')})
        requested = DutWifiSettings(band='6G', ssid='Test_009_6GHz', channel='21', security_mode='WPA3-Personal',
                                    password='expected-secret', channel_bandwidth='80MHz', operating_mode='ax')
        for change in (dict(channel='37'), dict(operating_mode='ax,be')):
            with self.assertRaises(CapabilityError):
                self.preview('wifi_6g',settings=replace(requested, **change),query_id=query['query_id'])
        confirmation = self.preview('wifi_6g',settings=requested,query_id=query['query_id'],increment=True)
        self.assertIn('Test_010_6GHz', confirmation['summary'])
        self.assertNotIn('双频', confirmation['summary'])
        self.assertNotIn('expected-secret', confirmation['summary'])
        self.execute(confirmation)
        self.assertEqual(self.finish()['state'], 'succeeded')
        self.assertEqual([e for e in self.wifi.events if e[0]=='wait' and e[2]==60], [('wait','batch',60)])
        self.assertEqual(second.ssids['Device.WiFi.SSID.13.']['SSID'], 'Test_010_6GHz')
        self.assertEqual(len([e for e in self.wifi.events if e[0]=='verify']), 2)
        self.assertIn('6G WiFi配置', '\n'.join(v.message for v in self.logs))
        with self.assertRaises(CapabilityError):
            self.preview('wifi_6g',settings=requested,query_id=query['query_id'])

    def test_6g_recheck_before_set_and_private_key_never_enters_receipts(self):
        query = self.query('wifi_6g', ids=[1])['wifi_queries']['wifi_6g']
        actual = DutWifiSettings(**query['settings'])
        settings = replace(actual, channel='21', password='new-secret6')
        confirmation = self.preview('wifi_6g', ids=[1], settings=settings, query_id=query['query_id'])
        state = self.wifi.state('通道 1')
        state.radios['Device.WiFi.Radio.33.']['X_SDMC_ChannelsSupported'] = '5,53'
        self.execute(confirmation)
        self.assertNotEqual(self.finish()['state'], 'succeeded')
        self.assertFalse(any(c[0]=='call' for c in state.calls))
        for ident, item in self.execution.jobs.items():
            data = self.execution.capabilities.jobs.status(ident,item['authority'])
            for key in ('password6g', 'new-secret6'):
                self.assertNotIn(key,json.dumps(data))
                self.assertNotIn(key,'\n'.join(v.message for v in self.logs))

    def test_6g_filter_no_common_channel_or_changed_project_never_writes(self):
        radio = self.wifi.state('通道 7').radios['Device.WiFi.Radio.33.']
        radio['X_SDMC_ChannelsSupported'] = radio['X_SDMC_ChannelEnabled'] = '69'
        query = self.query('wifi_6g')['wifi_queries']['wifi_6g']
        self.assertTrue(query['all_succeeded'])
        self.assertEqual(query['choices']['channel'], ())
        with self.assertRaises(CapabilityError):
            self.preview('wifi_6g', settings={'channel':'69'}, query_id=query['query_id'])
        self.assertTrue(self.preview('wifi_6g', settings={'ssid':'Lab'}, query_id=query['query_id'])['confirmation'])
        single = self.query('wifi_6g', ids=[1])['wifi_queries']['wifi_6g']
        actual = DutWifiSettings(**single['settings'])
        preview = self.preview('wifi_6g', ids=[1], settings=actual, query_id=single['query_id'])
        with patch.object(self.execution, '_binding', return_value='changed'):
            with self.assertRaises(CapabilityError):
                self.execute(preview)
            with self.assertRaises(CapabilityError):
                self.preview('wifi_6g', ids=[1], settings=actual, query_id=single['query_id'])
        self.assertFalse(self.wifi.events)

    def test_shared_wifi_defaults_match_legacy_forms_without_tk(self):
        # The values below were captured from both original windows.
        common = {'channel': 'auto',
         'max_associations': '32',
         'peer_channel': 'auto',
         'security_mode': 'WPA2-Personal',
         'ssid_index': '1',
         'transmit_power': '100'}
        variants = {'wifi_2g': {'channel_bandwidth': '20/40MHz',
                     'operating_mode': 'b,g,n,ax',
                     'password': 'Sdmc@1234_2G',
                     'peer_channel_bandwidth': '160MHz',
                     'peer_operating_mode': 'a,n,ac,ax',
                     'ssid': 'Test_2G_01'},
         'wifi_5g': {'channel_bandwidth': '160MHz',
                     'operating_mode': 'a,n,ac,ax',
                     'password': 'Sdmc@1234_5G',
                     'peer_channel_bandwidth': '20/40MHz',
                     'peer_operating_mode': 'b,g,n,ax',
                     'ssid': 'Test_5G_01'}}
        for feature, fields in variants.items():
            expected = dict(common, **fields)
            values = wifi_status_form_values(wifi_editor_defaults(feature))
            self.assertEqual({key: values[key] for key in expected}, expected)
        result=subprocess.run([sys.executable,'-c',"import sys;import src.models.dut_wifi_form;assert 'tkinter' not in sys.modules"],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_query_actual_mapping_and_caps_are_private_but_public_result_has_no_key(self):
        status=self.query(index='8')
        self.assertEqual(status['state'],'succeeded')
        query=status['wifi_queries']['wifi_2g']
        self.assertEqual(query['settings']['password'],'password2g')
        self.assertEqual(query['settings']['ssid_index'],'8')
        self.assertEqual(query['choices']['channel'], ('auto','1','6','11'))
        self.assertNotIn('supported_channels', query['settings'])
        item=self.execution.jobs[self.execution.dut.latest]
        durable=self.execution.capabilities.jobs.status(self.execution.dut.latest,item['authority'])
        self.assertNotIn('password2g',json.dumps(durable))
        self.assertNotIn('password2g','\n'.join(v.message for v in self.logs))
        self.assertFalse([c for s in self.wifi.states.values() for c in s.calls if c[0]=='call'])
        self.assertTrue(all(c.closed for c in self.wifi.sessions))

    def test_normal_configuration_uses_original_core_and_each_original_60_second_wait(self):
        self.execute(self.preview('wifi_5g'))
        status=self.finish()
        self.assertEqual(status['state'],'succeeded')
        self.assertEqual(self.wifi.shared,[False])
        waits=[e for e in self.wifi.events if e[0]=='wait' and e[2]==60]
        self.assertEqual(len(waits),2);self.assertTrue(all(e[1]!='batch' for e in waits))
        for state in self.wifi.states.values():
            self.assertEqual(state.ssids['Device.WiFi.SSID.12.']['SSID'],'Test_5G_01')
            self.assertEqual(state.radios['Device.WiFi.Radio.32.']['OperatingChannelBandwidth'],'160MHz')

    def test_increment_batch_preserves_order_one_shared_wait_and_verified_outcomes(self):
        settings=replace(wifi_editor_defaults('wifi_2g'),ssid='Lab_009')
        before=self.execution._binding()
        confirmation=self.preview(settings=settings,increment=True)
        self.assertIn('统一稳定等待60秒',confirmation['summary'])
        self.assertNotIn(settings.password,confirmation['summary'])
        self.execute(confirmation)
        self.assertEqual(self.finish()['state'],'succeeded')
        self.assertEqual(self.wifi.shared,[True])
        waits=[(i,e) for i,e in enumerate(self.wifi.events) if e[0]=='wait' and e[2]==60]
        self.assertEqual(len(waits),1);self.assertEqual(waits[0][1][1],'batch')
        self.assertTrue(all(i<waits[0][0] for i,e in enumerate(self.wifi.events) if e[0]=='apply'))
        self.assertTrue(all(i>waits[0][0] for i,e in enumerate(self.wifi.events) if e[0]=='verify'))
        self.assertEqual(self.wifi.state('通道 1').ssids['Device.WiFi.SSID.11.']['SSID'],'Lab_009')
        self.assertEqual(self.wifi.state('通道 7').ssids['Device.WiFi.SSID.11.']['SSID'],'Lab_010')
        self.assertEqual(self.execution._binding(),before)
        job=self.execution.jobs[self.execution.dut.latest]
        saved=self.execution.capabilities.jobs.status(self.execution.dut.latest,job['authority'])
        self.assertTrue(saved['request']['arguments']['wifi']['shared_settle'])
        self.assertNotIn(settings.password,json.dumps(saved))

    def test_5g_middle_sequence_matches_eight_confirmed_targets_logs_and_readback(self):
        ids = list(range(1, 9))
        self.identities = configure_project(self.workspace, self.context, numbers=ids)
        settings = replace(wifi_editor_defaults('wifi_5g'), ssid='SDMC_Agtest01_5G')
        confirmation = self.preview('wifi_5g', settings=settings, increment=True, ids=ids)
        expected = [f'SDMC_Agtest{number:02d}_5G' for number in ids]
        lines = [line for line in confirmation['summary'].splitlines() if ' / vlan' in line]
        self.assertEqual(len(lines), len(ids))
        for number, line, ssid in zip(ids, lines, expected):
            self.assertTrue(line.startswith(f'DUT{number:02d} / vlan{100 + number} / '), line)
            self.assertIn(f'SSID={ssid}', line)
        self.assertFalse(self.wifi.calls)
        self.execute(confirmation)
        self.assertEqual(self.finish()['state'], 'succeeded')
        self.assertEqual(self.wifi.shared, [True])
        self.assertEqual([event for event in self.wifi.events if event[0] == 'wait' and event[2] == 60],
                         [('wait', 'batch', 60)])
        for number, ssid in zip(ids, expected):
            channel = f'通道 {number}'
            self.assertIn(('verify', channel, ssid), self.wifi.events)
            self.assertEqual(self.wifi.state(channel).ssids['Device.WiFi.SSID.12.']['SSID'], ssid)
            message = f'DUT{number:02d} / vlan{100 + number} → SSID={ssid}'
            self.assertTrue(any(entry.channel == number and message in entry.message for entry in self.logs))
        for secret in (settings.password, 'fixture-private-password'):
            self.assertNotIn(secret, confirmation['summary'])
            self.assertFalse(any(secret in entry.message for entry in self.logs))

    def test_2g_increment_segment_is_independent_of_ssid_index_and_channel_number(self):
        for channel in ('通道 1', '通道 7'):
            self.wifi.state(channel).dual = '0,0,0,0,0,0,0,0'
        settings = replace(wifi_editor_defaults('wifi_2g'), ssid='AP01_V2_Test_2.4G', ssid_index='8',
                           dual_band_enabled=True)
        for segment, expected in ((1, 'AP02_V2_Test_2.4G'), (2, 'AP01_V3_Test_2.4G')):
            with self.subTest(segment=segment):
                confirmation = self.preview(settings=settings, index='8', increment=True, segment=segment)
                self.assertIn('SSID索引=8', confirmation['summary'])
                self.assertIn(f'SSID={expected}', confirmation['summary'])
                self.execute(confirmation)
                self.assertEqual(self.finish()['state'], 'succeeded')
                for path in ('Device.WiFi.SSID.11.', 'Device.WiFi.SSID.12.'):
                    self.assertEqual(self.wifi.state('通道 1').ssids[path]['SSID'], settings.ssid)
                    self.assertEqual(self.wifi.state('通道 7').ssids[path]['SSID'], expected)

    def test_unresolved_or_invalid_increment_segment_blocks_preview_and_network(self):
        for ssid, segment in (('AP01_V2_Test_5G', None), ('AP01_V2_03', None), ('Test_5G', None),
                              ('AP01_V2_Test_5G', 3), ('AP01_5G', 2), ('AP01_5G', 0),
                              ('AP01_V2_Test_5G', True), ('a' * 28 + '9_5G', None)):
            with self.subTest(ssid=ssid, segment=segment):
                settings = replace(wifi_editor_defaults('wifi_5g'), ssid=ssid)
                with self.assertRaises(CapabilityError):
                    self.preview('wifi_5g', settings=settings, increment=True, segment=segment)
                self.assertIsNone(self.execution.dut.pending)
        self.assertFalse(self.execution.dut.latest)
        self.assertFalse(self.wifi.calls)
        self.assertFalse(self.wifi.network_calls)

    def test_single_increment_keeps_single_device_configure_wait(self):
        self.execute(self.preview(increment=True,ids=[7]))
        self.assertEqual(self.finish()['state'],'succeeded')
        self.assertEqual(self.wifi.shared,[False])
        self.assertEqual([e[0] for e in self.wifi.events if e[0] in ('apply','verify','configure')],['configure'])

    def test_dual_band_updates_both_radios_and_original_shared_parameters(self):
        self.wifi.state('通道 1').radios['Device.WiFi.Radio.32.']['X_SDMC_TransmitPowerSupported'] = '25,50,75,80,100'
        settings=replace(wifi_editor_defaults('wifi_2g'),dual_band_enabled=True,transmit_power='80',
            peer_radio=DutWifiRadioSettings('5G',channel='36',channel_bandwidth='80MHz',operating_mode='a,n,ac,ax',transmit_power='80'))
        self.execute(self.preview(settings=settings,ids=[1]))
        self.assertEqual(self.finish()['state'],'succeeded')
        state=self.wifi.state('通道 1')
        self.assertEqual(state.ssids['Device.WiFi.SSID.11.']['SSID'],state.ssids['Device.WiFi.SSID.12.']['SSID'])
        self.assertEqual(state.radios['Device.WiFi.Radio.32.']['OperatingChannelBandwidth'],'80MHz')
        for instance in (31, 32):
            self.assertEqual(state.radios[f'Device.WiFi.Radio.{instance}.']['TransmitPower'], '80')
        self.assertEqual(state.radios['Device.WiFi.Radio.33.']['TransmitPower'], '100')
        self.assertFalse(any(call[0] == 'get' and call[2].endswith('Mapping_6G') for call in state.calls))

    def test_dual_direct_preflight_rejects_only_the_unsupported_target_without_partial_apply(self):
        first, second = (self.wifi.state(n) for n in ('通道 1', '通道 7'))
        first.radios['Device.WiFi.Radio.32.']['X_SDMC_TransmitPowerSupported'] = '80,100'
        requested = dict(ssid='Lab', dual_band_enabled=True, transmit_power='80')
        direct = self.preview(settings=requested)
        self.assertIn('原值未知', direct['summary'])
        self.assertIn('逐台核对', direct['summary'])
        self.assertFalse(first.calls or second.calls)
        self.execute(direct)
        result = self.finish()
        self.assertNotEqual(result['state'], 'succeeded')
        self.assertIn('发射功率', str(result['rows']))
        self.assertEqual(first.ssids['Device.WiFi.SSID.12.']['SSID'], 'Lab')
        self.assertEqual(second.ssids['Device.WiFi.SSID.11.']['SSID'], 'Old_2G')
        self.assertFalse(any(c[0] == 'call' for c in second.calls))

    def test_dual_preview_compares_both_original_aps_and_limits_peer_radio_warning(self):
        self.wifi.mapping_count = 2
        query = self.query()['wifi_queries']['wifi_2g']
        settings = dict(ssid='Old_2G', password='password2g', dual_band_enabled=True,
                        peer_radio=dict(channel='36'))
        summary = self.preview(settings=settings, query_id=query['query_id'])['summary']
        self.assertIn('2.4G · 变更 双频合一 · 原值重发 SSID、WiFi 密码', summary)
        self.assertIn('5G · 变更 SSID、信道 · 原值未知 WiFi 密码', summary)
        self.assertIn('5G · 下发射频参数可能影响同射频的 SSID 2', summary)
        self.assertEqual(summary.count('同射频'), 1)
        self.assertNotIn('password2g', summary)
        self.assertNotIn('password5g', summary)
        # Explicitly expired queries must never supply stale differences.
        direct = self.preview(settings=settings)['summary']
        self.assertNotIn('原值重发', direct)
        self.assertNotIn('同射频的 SSID 2', direct)
        self.assertFalse(self.wifi.events)

    def test_owe_never_sends_keys_and_uses_both_ap_modes_for_password_only_edits(self):
        state = self.wifi.state('通道 1')
        for instance in (21, 22):
            state.aps[f'Device.WiFi.AccessPoint.{instance}.']['Security']['ModesSupported'] = 'WPA2-Personal,OWE'
        state.aps['Device.WiFi.AccessPoint.22.']['Security']['ModeEnabled'] = 'OWE'
        q = self.query(ids=[1])['wifi_queries']['wifi_2g']
        for change in (dict(password='my-new-key'), dict(security_mode='WPA2-Personal')):
            with self.assertRaisesRegex(CapabilityError, '5G.*密码'):
                self.preview(ids=[1], settings=dict(dual_band_enabled=True, **change), query_id=q['query_id'])
        confirmation = self.preview(ids=[1], settings=dict(security_mode='OWE', password='old-unused-key',
                                    dual_band_enabled=True), query_id=q['query_id'])
        self.assertNotIn('密码', confirmation['summary'])
        self.execute(confirmation)
        self.assertEqual(self.finish()['state'], 'succeeded')
        paths, = [c[4]['paths'] for c in state.calls if c[0] == 'call']
        self.assertEqual([v['obj_path'] for v in paths if v['addr'].endswith('Security.')],
                         [{'ModeEnabled':'OWE'}, {'ModeEnabled':'OWE'}])

    def test_single_band_slots_preserve_numbers_and_unavailable_peer_never_allows_dual(self):
        from src.models.dut_config_models import DutWifiInfo, DutWifiSlot
        from src.models.dut_wifi_form import editor_common_choices, editor_wifi_conflict
        slots = (DutWifiSlot('1', '1', True, '普通网络'), DutWifiSlot('3', '1', False, '访客网络'))
        primary = replace(wifi_editor_defaults('wifi_2g'), wifi_info=DutWifiInfo(slots=slots))
        peer = replace(primary.peer_radio, wifi_info=DutWifiInfo(slots=slots[:1]))
        active = dict(band='2.4G', ssid_index='3', dual_band_enabled=True)
        for original, expected in ((peer, ['1']), (None, [])):
            shared = editor_common_choices([replace(primary, peer_radio=original)])
            self.assertEqual([i for i, _ in shared['dual_ssid_slots']], expected)
            self.assertEqual(shared['ssid_slots'][1], ('3', '3 · 访客网络 · 关闭'))
            self.assertIn('SSID', editor_wifi_conflict(shared, active))
            self.assertFalse(editor_wifi_conflict(shared, dict(active, dual_band_enabled=False)))

    def test_damaged_maps_block_radio_edits_but_allow_unrelated_settings(self):
        state = self.wifi.state('通道 1')
        radio = state.radios['Device.WiFi.Radio.32.']
        for key in ('X_SDMC_ChanBWMap', 'X_SDMC_ModeBWMap'):
            with self.subTest(key=key), patch.dict(radio, {key:'{bad'}):
                q = self.query('wifi_5g', ids=[1])['wifi_queries']['wifi_5g']
                for change in ({'channel':'36'}, {'channel_bandwidth':'160MHz'}, {'operating_mode':'a,n,ac,ax'}):
                    with self.assertRaisesRegex(CapabilityError, '带宽'):
                        self.preview('wifi_5g', ids=[1], settings=change, query_id=q['query_id'])
                self.assertTrue(self.preview('wifi_5g', ids=[1], settings={'ssid':'Lab'},
                                             query_id=q['query_id'])['confirmation'])
        self.assertFalse(self.wifi.events)

    def test_real_query_caps_block_unsupported_values_and_client_cannot_forge_lists(self):
        query=self.query()['wifi_queries']['wifi_2g']
        with self.assertRaises(CapabilityError):self.preview(settings=replace(wifi_editor_defaults('wifi_2g'),channel='13'),query_id=query['query_id'])
        args=dict(token=self.token,action='wifi_2g_configure',channel_ids=[1,7],username='fixture-user',password='fixture-private-password',
            parallel_count=1,ssid_index='1',increment_ssid=False,settings=parameters(wifi_editor_defaults('wifi_2g')))
        args['settings']['supported_channels']=['13']
        with self.assertRaises(CapabilityError):self.execution.dut_command('preview',args)

    def test_no_peer_query_does_not_invent_a_peer_power_capability_intersection(self):
        for channel in ('通道 1','通道 7'):
            radio=self.wifi.state(channel).radios['Device.WiFi.Radio.31.']
            radio['TransmitPower']='35';radio['TransmitPowerSupported']='35,45,65'
        query=self.query()['wifi_queries']['wifi_2g']
        # A partial form must neither narrow the primary options nor bypass
        # the independently cached capabilities of the second Radio.
        cache=self.execution.dut.wifi.queries['wifi_2g']
        cache['settings'].pop('peer_radio')
        single = replace(wifi_editor_defaults('wifi_2g'), transmit_power='45', peer_radio=None)
        self.assertTrue(self.preview(settings=single,query_id=query['query_id'])['confirmation'])
        settings=replace(wifi_editor_defaults('wifi_2g'),dual_band_enabled=True,transmit_power='45',
            peer_radio=replace(wifi_editor_defaults('wifi_2g').peer_radio,transmit_power='45'))
        with self.assertRaisesRegex(CapabilityError, '发射功率'):
            self.preview(settings=settings,query_id=query['query_id'])
        self.assertEqual(len(self.wifi.calls),2)

    def test_different_target_settings_do_not_return_a_common_configuration(self):
        self.wifi.state('通道 7').ssids['Device.WiFi.SSID.11.']['SSID']='different'
        query=self.query()['wifi_queries']['wifi_2g']
        self.assertTrue(query['all_succeeded'])
        self.assertNotIn('ssid', query['settings'])
        self.assertEqual(query['settings']['channel'], 'auto')
        self.assertIs(query['settings']['hidden'], False)
        self.assertEqual(query['choices']['security_mode'], ('None', 'WPA2-Personal', 'WPA3-Personal-Transition'))
        self.assertEqual(query['choices']['mode_bandwidths'],
                         (('b,g,n,ax', '20MHz'), ('b,g,n,ax', '40MHz'), ('b,g,n,ax', '20/40MHz')))
        other = self.query('wifi_5g')['wifi_queries']['wifi_5g']
        self.assertEqual(other['settings']['ssid'], 'Old_5G')
        self.assertEqual(other['choices']['mode_bandwidths'], query['choices']['peer_mode_bandwidths'])
        self.assertEqual({mode for mode, _ in other['choices']['mode_bandwidths']}, {'a,n,ac,ax'})

    def test_multi_target_preview_uses_shared_auth_and_mode_width_pairs_even_without_query_id(self):
        for channel, widths in (('通道 1', '20MHz,40MHz'), ('通道 7', '40MHz')):
            radio = self.wifi.state(channel).radios['Device.WiFi.Radio.31.']
            radio['X_SDMC_ModeBWMap'] = {'list': [
                {'standard': 'b,g,n,ax', 'bw': '20MHz,20/40MHz'},
                {'standard': 'b,g,n,ax,be', 'bw': widths},
            ]}
        second = self.wifi.state('通道 7')
        second.aps['Device.WiFi.AccessPoint.21.']['Security']['ModesSupported'] = 'WPA2-Personal,None'
        second.radios['Device.WiFi.Radio.31.']['X_SDMC_ChannelsSupported'] = '6,11,13'
        query = self.query()['wifi_queries']['wifi_2g']
        self.assertEqual(query['settings']['ssid'], 'Old_2G')
        self.assertEqual(query['settings']['security_mode'], 'WPA2-Personal')
        self.assertEqual(query['choices']['security_mode'], ('None', 'WPA2-Personal'))
        self.assertEqual(set(query['choices']['mode_bandwidths']),
                         {('b,g,n,ax', '20MHz'), ('b,g,n,ax', '20/40MHz'), ('b,g,n,ax,be', '40MHz')})
        valid = replace(wifi_editor_defaults('wifi_2g'), channel='6', operating_mode='b,g,n,ax,be',
                        channel_bandwidth='40MHz')
        self.assertTrue(self.preview(settings=valid, query_id=query['query_id'])['confirmation'])
        for change in (dict(channel='1'), dict(channel='13'), dict(security_mode='WPA3-Personal-Transition'),
                       dict(channel_bandwidth='20MHz'), dict(operating_mode='b,g,n,ax')):
            with self.subTest(change=change), self.assertRaises(CapabilityError):
                self.preview(settings=replace(valid, **change), query_id=query['query_id'])
        args = dict(token=self.token, action='wifi_2g_configure', channel_ids=[1, 7], parallel_count=2,
                    username='fixture-user', password='fixture-private-password', ssid_index='1',
                    settings=parameters(replace(wifi_editor_defaults('wifi_2g'), security_mode='WPA3-Personal')),
                    increment_ssid=False)
        with self.assertRaises(CapabilityError):
            self.execution.dut_command('preview', args)
        self.assertFalse(self.wifi.events)

    def test_dual_preview_requires_common_ap_auth_power_and_valid_peer_mode_width(self):
        second = self.wifi.state('通道 7')
        second.aps['Device.WiFi.AccessPoint.22.']['Security']['ModesSupported'] = 'WPA2-Personal'
        for channel in ('通道 1', '通道 7'):
            self.wifi.state(channel).radios['Device.WiFi.Radio.32.']['X_SDMC_ModeBWMap'] = {'list': [
                {'standard': 'a,n,ac,ax', 'bw': '160MHz'}, {'standard': 'a,n,ac,ax,be', 'bw': '80MHz'}]}
        query = self.query()['wifi_queries']['wifi_2g']
        self.assertEqual(query['choices']['peer_security_mode'], ('WPA2-Personal',))
        single = replace(wifi_editor_defaults('wifi_2g'), security_mode='WPA3-Personal-Transition', transmit_power='60')
        self.assertTrue(self.preview(settings=single, query_id=query['query_id'])['confirmation'])
        dual = replace(wifi_editor_defaults('wifi_2g'), dual_band_enabled=True)
        self.assertTrue(self.preview(settings=dual, query_id=query['query_id'])['confirmation'])
        for change in (dict(security_mode=single.security_mode),
                       dict(transmit_power='60', peer_radio=replace(dual.peer_radio, transmit_power='60')),
                       dict(peer_radio=replace(dual.peer_radio, operating_mode='a,n,ac,ax,be'))):
            with self.subTest(change=change), self.assertRaises(CapabilityError):
                self.preview(settings=replace(dual, **change), query_id=query['query_id'])
        self.assertFalse(self.wifi.events)

    def test_5g_batch_preserves_status_but_does_not_offer_unlisted_values(self):
        second = self.wifi.state('通道 7')
        second.ssids['Device.WiFi.SSID.12.']['SSID'] = 'Different_5G'
        radio = second.radios['Device.WiFi.Radio.32.']
        radio['X_SDMC_ModeBWMap'] = {'list': [{'standard': 'a,n,ac,ax', 'bw': '80MHz'}]}
        radio['X_SDMC_ChannelsSupported'] = '40,48'
        second.aps['Device.WiFi.AccessPoint.22.']['Security']['ModesSupported'] = 'WPA3-Personal-Transition'
        result = self.query('wifi_5g')
        query = result['wifi_queries']['wifi_5g']
        self.assertNotIn('ssid', query['settings'])
        self.assertEqual(query['settings']['operating_mode'], 'a,n,ac,ax')
        self.assertEqual(query['choices']['security_mode'], ('WPA3-Personal-Transition',))
        self.assertEqual(query['choices']['mode_bandwidths'], (('a,n,ac,ax', '80MHz'),))
        self.assertNotIn('80', query['choices']['transmit_power'])
        self.assertEqual({r['settings']['security_mode'] for r in result['rows']}, {'WPA2-Personal'})
        self.assertEqual({r['settings']['transmit_power'] for r in result['rows']}, {'80'})
        valid = replace(wifi_editor_defaults('wifi_5g'), security_mode='WPA3-Personal-Transition',
                        channel='40', channel_bandwidth='80MHz')
        self.assertTrue(self.preview('wifi_5g', settings=valid, query_id=query['query_id'])['confirmation'])
        for change in (dict(channel='36'), dict(security_mode='WPA2-Personal'), dict(transmit_power='80'),
                       dict(channel_bandwidth='160MHz')):
            with self.subTest(change=change), self.assertRaises(CapabilityError):
                self.preview('wifi_5g', settings=replace(valid, **change), query_id=query['query_id'])
        self.assertFalse(self.wifi.events)

    def test_missing_capabilities_use_single_target_defaults_but_only_real_current_values_in_batch(self):
        second = self.wifi.state('通道 7')
        radio = second.radios['Device.WiFi.Radio.31.']
        security = second.aps['Device.WiFi.AccessPoint.21.']['Security']
        del radio['X_SDMC_ModeBWMap'], security['ModesSupported']
        single = self.query(ids=[7])['wifi_queries']['wifi_2g']
        fallback = replace(wifi_editor_defaults('wifi_2g'), operating_mode='b,g,n', channel_bandwidth='20MHz',
                           security_mode='WPA3-Personal')
        self.assertTrue(self.preview(ids=[7], settings=fallback, query_id=single['query_id'])['confirmation'])
        batch = self.query()['wifi_queries']['wifi_2g']
        self.assertEqual(batch['choices']['mode_bandwidths'], (('b,g,n,ax', '20/40MHz'),))
        self.assertEqual(batch['choices']['security_mode'], ('WPA2-Personal',))
        self.assertTrue(self.preview(query_id=batch['query_id'])['confirmation'])
        del radio['OperatingStandards'], security['ModeEnabled']
        missing = self.query()['wifi_queries']['wifi_2g']
        self.assertTrue(missing['all_succeeded'])
        self.assertFalse(missing['choices']['mode_bandwidths'])
        self.assertFalse(missing['choices']['security_mode'])
        with self.assertRaises(CapabilityError):
            self.preview(query_id=missing['query_id'])

    def test_disjoint_auth_or_partial_failure_cannot_preview_using_static_defaults(self):
        second = self.wifi.state('通道 7')
        second.aps['Device.WiFi.AccessPoint.21.']['Security'].update(
            ModeEnabled='WPA3-Personal', ModesSupported='WPA3-Personal')
        query = self.query()['wifi_queries']['wifi_2g']
        self.assertTrue(query['all_succeeded'])
        self.assertFalse(query['choices']['security_mode'])
        with self.assertRaises(CapabilityError):
            self.preview(query_id=query['query_id'])
        del second.radios['Device.WiFi.Radio.31.']['X_SDMC_Instance']
        result = self.query()
        self.assertEqual(sum(bool(row.get('ok')) for row in result['rows']), 1)
        failed = result['wifi_queries']['wifi_2g']
        self.assertFalse(failed['all_succeeded'])
        self.assertFalse(failed['choices'])
        with self.assertRaises(CapabilityError):
            self.preview(query_id=failed['query_id'])
        self.assertFalse(self.wifi.events)

    def test_stopped_shared_wait_never_reports_applied_but_unverified_as_success(self):
        self.wifi.release_settle.clear()
        self.execute(self.preview(increment=True))
        self.assertTrue(self.wifi.settle_entered.wait(4))
        self.execution.dut_command('stop',dict(token=self.token))
        self.assertTrue(self.wifi.stop_seen.wait(3));self.assertFalse(self.execution.idle)
        self.assertTrue(self.workspace.resources.owners)
        self.wifi.release_settle.set()
        status=self.finish()
        self.assertEqual(status['state'],'stopped')
        self.assertFalse(any(r.get('ok') for r in status['rows']))
        self.assertFalse(any(e[0]=='verify' for e in self.wifi.events))

    def test_channel_batch_readback_mismatch_reports_applied_but_unverified(self):
        original_pause = self.wifi.pause

        def change_radio_after_write(seconds, stop, channel):
            original_pause(seconds, stop, channel)
            if channel == 'batch' and seconds == 60:
                radio = self.wifi.state('通道 7').radios['Device.WiFi.Radio.33.']
                radio['X_SDMC_ChannelEnabled'] = '21'

        with patch.object(self.wifi, 'pause', side_effect=change_radio_after_write):
            self.execute(self.preview('wifi_6g', assignments=[dict(channel_id=1, channel='21'),
                                                              dict(channel_id=7, channel='37')]))
            receipt = self.finish()
        self.assertEqual(receipt['state'], 'unknown')
        rows = {row['number']: row for row in receipt['rows']}
        self.assertEqual(rows[1]['readback_channel'], '21')
        self.assertFalse(rows[7]['ok'])
        self.assertIn('回读未验证', rows[7]['message'])
        self.assertNotIn('readback_channel', rows[7])

    def test_readback_mismatch_is_an_unknown_write_outcome_not_success(self):
        self.wifi.mismatch=True
        self.execute(self.preview(increment=True))
        status=self.finish();self.assertEqual(status['state'],'unknown')
        self.assertFalse(any(r.get('ok') for r in status['rows']))
        calls = len(self.wifi.calls)
        self.assertTrue(self.preview()['confirmation'])
        self.assertEqual(len(self.wifi.calls), calls)

    def test_expiry_cancel_config_and_query_changes_prevent_dispatch(self):
        query=self.query()['wifi_queries']['wifi_2g']
        confirmation=self.preview(query_id=query['query_id'])
        self.execution.dut_command('cancel',dict(token=self.token))
        with self.assertRaises(CapabilityError):self.execute(confirmation)
        confirmation=self.preview(query_id=query['query_id'])
        p=self.execution.dut.pending;self.execution.dut.pending=(*p[:2],time.monotonic()-121,*p[3:])
        with self.assertRaises(CapabilityError):self.execute(confirmation)
        confirmation=self.preview(query_id=query['query_id'])
        self.execution.dut.wifi.queries['wifi_2g']['query_id']='0'*32
        with self.assertRaises(CapabilityError):self.execute(confirmation)
        self.assertFalse([e for e in self.wifi.events if e[0] in ('apply','configure')])

    def test_malformed_ssid_sequence_band_index_and_radio_fail_before_job(self):
        for settings in (replace(wifi_editor_defaults('wifi_2g'),ssid='NoSuffix'),
                replace(wifi_editor_defaults('wifi_2g'),band='5G'),replace(wifi_editor_defaults('wifi_2g'),ssid='中'*11)):
            with self.assertRaises(CapabilityError):self.preview(settings=settings,increment=True)
        with self.assertRaises(CapabilityError):self.preview(query=True,index='9')
        self.assertFalse(self.wifi.calls)

    def test_query_index_failure_remains_failure_and_never_falls_back_to_first_ssid(self):
        self.wifi.mapping_count=1
        status=self.query(index='8')
        self.assertEqual(status['state'],'failed')
        self.assertFalse(status['wifi_queries']['wifi_2g']['all_succeeded'])
        self.assertIsNone(status['wifi_queries']['wifi_2g']['settings'])

    def test_quoted_key_and_credentials_never_enter_logs_or_durable_metadata(self):
        password='fixture"key\\secret'
        settings=replace(wifi_editor_defaults('wifi_2g'),password=password)
        self.execute(self.preview(settings=settings,ids=[1]))
        self.assertEqual(self.finish()['state'],'succeeded')
        self.assertEqual(self.wifi.state('通道 1').aps['Device.WiFi.AccessPoint.21.']['Security']['X_SDMC_Key'],password)
        text='\n'.join(v.message for v in self.logs)
        self.assertNotIn(password,text);self.assertNotIn(repr(password)[1:-1],text)
        job=self.execution.jobs[self.execution.dut.latest]
        self.assertNotIn(password,json.dumps(self.execution.capabilities.jobs.status(self.execution.dut.latest,job['authority'])))

    def test_open_auth_omits_wire_key_but_keeps_entered_password_in_request(self):
        settings=replace(wifi_editor_defaults('wifi_2g'),security_mode='None',password='retained-password')
        self.execute(self.preview(settings=settings,ids=[1]));self.assertEqual(self.finish()['state'],'succeeded')
        self.assertEqual(self.wifi.calls[0].settings.password,'retained-password')
        sets=[c[4]['paths'] for c in self.wifi.state('通道 1').calls if c[0]=='call']
        self.assertFalse(any('X_SDMC_Key' in p['obj_path'] for group in sets for p in group))

    def test_np18x08xgs_dual_radio_460_combinations_match_ui_preview_and_prewrite(self):
        from src.models.dut_wifi_6g import validate_wifi_target
        from src.models.dut_wifi_form import editor_wifi_choices
        from src.services.qt_dut_wifi import _check_choices

        # NP18X08XGS S23.65.15.001, MX. Only non-secret capability fields.
        two = ('b', 'b,g', 'b,g,n', 'b,g,n,ax', 'b,g,n,ax,be')
        five = ('a', 'a,n', 'a,n,ac', 'a,n,ac,ax', 'a,n,ac,ax,be')
        cases = (
            ('wifi_2g', 31, two, ('20MHz', '40MHz', '20/40MHz'), (1, 1, 3, 3, 3),
             ['auto', *range(1, 12)], (12, 12, 12), (132, 48, 0)),
            ('wifi_5g', 32, five, ('20MHz', '40MHz', '80MHz', '160MHz'), (1, 2, 4, 4, 4),
             ['auto', *range(36, 65, 4), *range(149, 166, 4)], (14, 13, 13, 9), (188, 70, 22)),
        )
        fields = frozenset({'operating_mode', 'channel_bandwidth', 'channel'})
        for feature, radio_id, modes, widths, modes_count, channels, capacities, totals in cases:
            radio = self.wifi.state('通道 1').radios[f'Device.WiFi.Radio.{radio_id}.']
            radio.update(OperatingStandards=modes[-1], X_SDMC_ChannelsSupported=','.join(map(str, channels)),
                         X_SDMC_ModeBWMap={'list': [{'standard': m, 'bw': ','.join(widths[:n])}
                                                   for m, n in zip(modes, modes_count)]},
                         X_SDMC_ChanBWMap=json.dumps({w: channels[:n] for w, n in zip(widths, capacities)}))
            query = self.query(feature, ids=[1])['wifi_queries'][feature]
            cache = self.execution.dut.wifi.queries[feature]
            current, = cache['statuses']
            results = [0, 0, 0]
            for mode, width, ch in product(modes, widths, channels):
                mismatch = ((mode in ('b', 'b,g', 'a') and width != '20MHz')
                            or (mode == 'a,n' and width in ('80MHz', '160MHz')))
                bad_channel = (feature == 'wifi_5g' and ch != 'auto'
                               and ((width == '160MHz' and ch > 64) or (width != '20MHz' and ch == 165)))
                allowed = not (mismatch or bad_channel)
                results[1 if mismatch else 2 if bad_channel else 0] += 1
                with self.subTest(feature=feature, mode=mode, width=width, channel=ch):
                    options = editor_wifi_choices(query['choices'], False, mode, '', width=width)
                    self.assertEqual(width in options['channel_bandwidth'] and str(ch) in options['channel'], allowed)
                    target = replace(current, operating_mode=mode, channel_bandwidth=width, channel=str(ch))
                    self.assertEqual(not validate_wifi_target(target, current, fields), allowed)
                    # The fixture's original 5G power is absent from its supported list.
                    full = replace(target, transmit_power='100')
                    self.assertEqual(not validate_wifi_target(full, current), allowed)
                    if allowed:
                        _check_choices(target, fields, cache)
                    else:
                        with self.assertRaises(CapabilityError):
                            _check_choices(target, fields, cache)
            self.assertEqual(tuple(results), totals)
        self.assertFalse(self.wifi.events)

    def test_dual_per_target_width_channels_only_apply_to_active_radios(self):
        from src.models.dut_wifi_form import editor_wifi_choices, editor_wifi_conflict
        for channel, width, selected in (('通道 1', '80MHz', '149'), ('通道 7', '160MHz', '40')):
            self.wifi.state(channel).radios['Device.WiFi.Radio.32.'].update(
                X_SDMC_ChannelsSupported='36,40,149,165', OperatingChannelBandwidth=width,
                X_SDMC_ChannelEnabled=selected, X_SDMC_ChanBWMap={'80MHz':['auto', 36, 40, 149],
                    '160MHz':['auto', 36, 40], '20MHz':['auto', 36, 40, 149, 165]})
        q = self.query()['wifi_queries']['wifi_2g']
        choices = q['choices']
        # The bandwidth tables explicitly advertise auto on both radios.
        self.assertEqual(editor_wifi_choices(choices, True, '', '')['peer_channel'], ('auto', '36', '40'))
        self.assertIn('149', editor_wifi_choices(choices, True, '', '', peer_width='80MHz')['peer_channel'])
        for change in ({'channel':'149'}, {'channel_bandwidth':'160MHz'},
                       {'channel':'165','channel_bandwidth':'80MHz'}):
            selected = dict(band='2.4G', ssid_index='1', **{'peer_' + k: v for k, v in change.items()})
            self.assertFalse(editor_wifi_conflict(choices, selected))
            self.assertIn('5G 信道', editor_wifi_conflict(choices, dict(selected, dual_band_enabled=True)))
            with self.assertRaisesRegex(CapabilityError, '5G 信道'):
                self.preview(settings=dict(dual_band_enabled=True, peer_radio=change), query_id=q['query_id'])
        valid = self.preview(settings=dict(dual_band_enabled=True, peer_radio=dict(channel='36')),
                             query_id=q['query_id'])
        self.execute(valid)
        self.assertEqual(self.finish()['state'], 'succeeded')
        for state in self.wifi.states.values():
            paths = [c[4]['paths'] for c in state.calls if c[0] == 'call']
            self.assertEqual(paths[0][1:], [{'addr':'Device.WiFi.Radio.32.', 'obj_path':{'X_SDMC_ChannelEnabled':'36'}}])

    def test_6g_np18x08xgs_all_300_combinations_match_both_reported_tables(self):
        from src.models.dut_wifi_6g import validate_6g_target
        from src.models.dut_wifi_form import editor_wifi_choices
        from src.services.qt_dut_wifi import _check_choices

        # NP18X08XGS S23.65.15.001, only the two radio tables and public options.
        channels = ['auto', *range(1, 94, 4)]
        widths = ['20MHz', '40MHz', '80MHz', '160MHz', '320MHz-1', '320MHz-2']
        radio = self.wifi.state('通道 1').radios['Device.WiFi.Radio.33.']
        radio.update(OperatingStandards='ax,be', OperatingChannelBandwidth='320MHz-1',
            X_SDMC_ChannelsSupported=','.join(map(str, channels)),
            X_SDMC_ModeBWMap=json.dumps({'list': [
                {'standard': 'ax', 'bw': ','.join(widths[:4])},
                {'standard': 'ax,be', 'bw': ','.join(widths)}]}),
            X_SDMC_ChanBWMap=json.dumps({**{w: channels for w in widths[:4]},
                '320MHz-1': ['auto', *range(1, 62, 4)], '320MHz-2': ['auto', *range(33, 94, 4)]}))
        q = self.query('wifi_6g', ids=[1])['wifi_queries']['wifi_6g']
        cache = self.execution.dut.wifi.queries['wifi_6g']
        status, = cache['statuses']
        results = {'valid': 0, 'mode': 0, 'channel': 0}
        fields = frozenset({'operating_mode', 'channel_bandwidth', 'channel'})
        for mode, width, ch in product(('ax', 'ax,be'), widths, channels):
            reason = 'valid'
            if mode == 'ax' and width.startswith('320'):
                reason = 'mode'
            elif ch != 'auto' and ((width == '320MHz-1' and ch > 61) or (width == '320MHz-2' and ch < 33)):
                reason = 'channel'
            results[reason] += 1
            with self.subTest(mode=mode, width=width, channel=ch):
                options = editor_wifi_choices(q['choices'], False, mode, '', six_ghz=True, width=width)
                self.assertEqual(width in options['channel_bandwidth'] and str(ch) in options['channel'],
                                 reason == 'valid')
                requested = replace(status, operating_mode=mode, channel_bandwidth=width, channel=str(ch))
                self.assertEqual(not validate_6g_target(requested, status, fields), reason == 'valid')
                self.assertEqual(not validate_6g_target(requested, status), reason == 'valid')
                if reason == 'valid':
                    _check_choices(requested, fields, cache)
                else:
                    with self.assertRaises(CapabilityError):
                        _check_choices(requested, fields, cache)
        self.assertEqual(results, {'valid': 234, 'mode': 50, 'channel': 16})
        self.assertFalse(self.wifi.events)

    def test_6g_partial_radio_changes_use_each_dut_and_recheck_after_confirmation(self):
        from src.models.dut_wifi_form import editor_wifi_choices
        first, other = (self.wifi.state(channel).radios['Device.WiFi.Radio.33.']
                        for channel in ('通道 1','通道 7'))
        for radio, width, channel in ((first, '80MHz', '5'), (other, '160MHz', '53')):
            radio.update(OperatingChannelBandwidth=width, X_SDMC_ChannelEnabled=channel,
                         X_SDMC_ChanBWMap={'80MHz': ['auto', 5, 21], '160MHz': ['auto', 21, 53]})
        query = self.query('wifi_6g')['wifi_queries']['wifi_6g']
        self.assertNotIn('channel_bandwidth', query['settings'])
        self.assertNotIn('channel', query['settings'])
        self.assertNotIn('wifi_6g_info', query['settings'])
        self.assertEqual(editor_wifi_choices(query['choices'], False, '', '', six_ghz=True)['channel'], ('21',))
        for changes in ({'channel':'5'}, {'channel':'53'}, {'channel_bandwidth':'160MHz'},
                        {'channel_bandwidth':'80MHz'}, {'channel':'5', 'channel_bandwidth':'160MHz'}):
            with self.subTest(changes=changes), self.assertRaisesRegex(CapabilityError, '信道'):
                self.preview('wifi_6g', settings=changes, query_id=query['query_id'])
        self.assertFalse(self.wifi.events)
        confirmation = self.preview('wifi_6g', settings={'channel':'21'}, query_id=query['query_id'])
        other['X_SDMC_ChanBWMap']['160MHz'] = ['auto', 53]
        self.execute(confirmation)
        self.assertNotEqual(self.finish()['state'], 'succeeded')
        self.assertFalse(any(c[0] == 'call' for c in self.wifi.state('通道 7').calls))
        self.assertEqual([c[4]['paths'] for c in self.wifi.state('通道 1').calls if c[0] == 'call'],
                         [[dict(addr='Device.WiFi.Radio.33.', obj_path={'X_SDMC_ChannelEnabled':'21'})]])
