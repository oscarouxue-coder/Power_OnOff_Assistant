"""Voice and TR069 editor regressions using the original device code and Fake UBUS."""
from dataclasses import asdict, replace
import json
import unittest
from unittest.mock import patch

import test_qt_dut_configuration as base
from qt_voice_tr069_fakes import ManagementHarness
from src.core.dut_ubus_config import MANAGEMENT_SERVER_PATH, MANUAL_INFORM_STAGE_PATH
from src.models.capabilities import CapabilityError
from src.models.dut_config_models import DutTr069Settings, DutVoiceSettings
from src.services.dut_voice_batch import voice_sequence_value


class QtDutVoiceTr069Tests(unittest.TestCase):
    cleanup_runtime = base.QtDutConfigurationTests.cleanup_runtime
    wait = base.QtDutConfigurationTests.wait
    finish = base.QtDutConfigurationTests.finish

    def setUp(self):
        base.QtDutConfigurationTests.setUp(self)
        self.management = ManagementHarness()
        for method, handler in (
            ('run_dut_status_query_batch', self.management.query_batch),
            ('run_dut_advanced_config_batch', self.management.configure_batch),
        ):
            mock = patch('src.services.qt_dut_configuration.'+method, side_effect=handler)
            mock.start()
            self.addCleanup(mock.stop)
        self.addCleanup(self.management.release_inform.set)
        self.addCleanup(self.management.release.set)

    def preview(self, feature, settings=None, index='2', query_id='', channel_ids=(7,), batch=None):
        action = '_query' if settings is None else '_configure'
        parameters = dict(token=self.token, action=feature+action, channel_ids=list(channel_ids),
                          username='fixture-user', password='fixture-private-password', parallel_count=1)
        if feature == 'voice':
            parameters['line_index'] = index
        if settings is not None:
            values = dict(settings) if isinstance(settings, dict) else {
                k: v for k, v in asdict(settings).items() if not k.startswith('supported_')}
            if 'codecs' in values:
                values['codecs'] = list(values['codecs'])
            parameters.update(settings=values, query_id=query_id)
        if batch is not None:
            parameters['voice_batch'] = batch
        return self.execution.dut_command('preview', parameters)

    def execute(self, confirmation):
        self.execution.dut_command('execute', dict(token=self.token, confirmation=confirmation['confirmation']))

    def assert_private(self, *values):
        job = self.execution.jobs[self.execution.dut.latest]
        status = self.execution.capabilities.jobs.status(self.execution.dut.latest, job['authority'])
        durable = json.dumps(status)
        display = '\n'.join(row.message for row in self.logs)
        for value in values:
            self.assertNotIn(value, durable)
            self.assertNotIn(json.dumps(value)[1:-1], durable)
            self.assertNotIn(value, display)
            self.assertNotIn(repr(value)[1:-1], display)

    def voice(self, **changes):
        values = dict(line_index='2', display_name='1002', auth_username='fixture-voice',
                      auth_password='fixture-voice-write-secret', proxy_server='192.0.2.60',
                      registrar_server='192.0.2.61', dtmf_method='SIPINFO', sip_mode='IMSSIP', codecs=('G.729',)*5)
        values.update(changes)
        return DutVoiceSettings(**values)

    def test_voice_sequence_uses_numeric_selection_step_and_dut_number(self):
        number = dict(template='07550112', start=0, length=8, step=10)
        fixed = dict(template='07550112', start=5, length=2, step=1)
        self.assertEqual([voice_sequence_value(number, n) for n in (1, 2, 3, 7)],
                         ['07550112', '07550122', '07550132', '07550172'])
        self.assertEqual([voice_sequence_value(fixed, n) for n in (3, 7)], ['07550132', '07550172'])
        carry = dict(template='语音-0099@ims', start=3, length=4, step=1)
        self.assertEqual(voice_sequence_value(carry, 2), '语音-0100@ims')
        with self.assertRaisesRegex(ValueError, '位宽'):
            voice_sequence_value(dict(template='07550192', start=6, length=1, step=1), 2)
        with self.assertRaisesRegex(ValueError, '连续数字'):
            voice_sequence_value(dict(template='AB12', start=1, length=2, step=1), 1)

    def test_voice_batch_freezes_by_dut_and_keeps_passwords_private(self):
        private = 'voice-batch-seven-"\\private'
        batch = dict(rules=dict(auth_username=dict(template='07550112', start=0, length=8, step=10),
                                display_name=dict(template='SIP-001', start=4, length=3, step=1)),
                     assignments=[dict(number=1, auth_password=''), dict(number=7, display_name='临时语音',
                                                                           auth_password=private)])
        self.management.voice_mismatches.add('07550172')
        preview = self.preview('voice', {'auth_password': 'voice-batch-common-secret'}, channel_ids=(7, 1), batch=batch)
        self.assertNotIn(private, repr(preview))
        self.assertEqual([(row['number'], row['auth_username'], row['display_name'], row['password_action'])
                          for row in preview['voice_rows']],
                         [(7, '07550172', '临时语音', '下发密码'), (1, '07550112', 'SIP-001', '保留原值')])
        self.assertFalse(self.management.clients)
        self.execute(preview)
        result = self.finish()
        rows = {row['number']: row for row in result['rows']}
        self.assertEqual(result['state'], 'unknown')
        self.assertEqual(rows[1]['voice_readback'], dict(display_name='SIP-001', auth_username='07550112'))
        self.assertEqual(rows[7]['stage'], 'voice_mismatch')
        self.assertEqual(rows[7]['voice_readback']['auth_username'], 'different-readback')
        accounts = [call[3] for client in self.management.clients for call in client.calls
                    if call[0] == 'set' and call[2].endswith('SIP.Client.2.')]
        self.assertEqual(accounts, [
            {'AuthUserName': '07550172', 'RegisterURI': '临时语音', 'X_SDMC_AuthPassword': private},
            {'AuthUserName': '07550112', 'RegisterURI': 'SIP-001'},
        ])
        self.assert_private(private, 'voice-batch-common-secret')

    def test_voice_batch_rejects_wrong_targets_and_overflow_then_stops_safely(self):
        batch = dict(rules=dict(auth_username=dict(template='07550192', start=6, length=1, step=1)),
                     assignments=[dict(number=1), dict(number=7)])
        with self.assertRaisesRegex(CapabilityError, '一一对应'):
            self.preview('voice', {}, batch=batch)
        with self.assertRaisesRegex(CapabilityError, 'DUT07.*位宽'):
            self.preview('voice', {}, channel_ids=(1, 7), batch=batch)
        self.assertFalse(self.management.calls)
        batch['rules']['auth_username'] = dict(template='07550112', start=0, length=8, step=10)
        self.management.release.clear()
        self.execute(self.preview('voice', {}, channel_ids=(1, 7), batch=batch))
        self.assertTrue(self.management.started.wait(4))
        self.execution.dut_command('stop', dict(token=self.token))
        self.assertTrue(self.management.stop_seen.wait(3))
        self.management.release.set()
        self.assertEqual(self.finish()['state'], 'stopped')
        self.assertEqual(len(self.management.calls), 1)
        self.assertFalse(self.management.clients)

    def test_voice_query_uses_line_and_private_caps_block_unsupported_write(self):
        self.execute(self.preview('voice'))
        snapshot = self.finish()
        self.assertEqual(snapshot['state'], 'succeeded')
        query = snapshot['voice_tr069_queries']['voice']
        self.assertEqual(query['settings']['line_index'], '2')
        secret = query['settings']['auth_password']
        self.assertIn('fixture-quoted-voice', secret)
        self.assert_private(secret)
        calls = self.management.clients[0].calls
        self.assertTrue(all(call[0]=='get' for call in calls))
        self.assertTrue(any(call[2].endswith('SIP.Client.2.') for call in calls))
        with self.assertRaises(CapabilityError):
            self.preview('voice', self.voice(sip_mode='SIP'), query_id=query['query_id'])
        with self.assertRaises(CapabilityError):
            self.preview('voice', self.voice(line_index='1'), index='1', query_id=query['query_id'])
        with self.assertRaises(CapabilityError):
            self.preview('voice', dict(asdict(self.voice()), supported_sip_modes=['SIP']))

    def test_voice_passes_unchanged_secret_and_ordered_codecs_to_original_core(self):
        settings = self.voice(codecs=('G.729','G.722','G.729','G.711 A-law','G.711 U-law'))
        confirmation = self.preview('voice', settings)
        self.assertNotIn(settings.auth_password, confirmation['summary'])
        self.execute(confirmation)
        self.assertEqual(self.finish()['state'], 'succeeded')
        calls = self.management.clients[-1].calls
        account = next(c for c in calls if c[0] == 'set' and c[2].endswith('SIP.Client.2.'))
        self.assertEqual(account[3]['X_SDMC_AuthPassword'], settings.auth_password)
        codecs = next(c for c in calls if c[0] == 'call')[4]['paths']
        self.assertEqual([item['value'] for item in codecs], list(settings.codecs))
        self.assertTrue(self.management.clients[-1].closed)
        self.assert_private(settings.auth_password)

    def test_empty_actions_and_bad_selected_values_are_rejected_before_dispatch(self):
        for feature, values in (
            ('voice', {'line_index': '2', 'auth_username': ' ', 'codecs': [''] * 5}),
            ('voice', {'proxy_port': '65536'}),
            ('voice', {'auth_password': '********'}),
            ('voice', {'codecs': ['G.729']}),
            ('tr069', {'acs_url': '', 'manual_inform': True}),
            ('tr069', {'periodic_inform_interval': '0'}),
            ('tr069', {'acs_url': 'not-a-url'}),
        ):
            with self.subTest(feature=feature, fields=values), self.assertRaises(CapabilityError):
                self.preview(feature, values)
        self.assertFalse(self.management.network_calls)
        self.assertFalse(self.management.clients)

    def test_sparse_voice_direct_write_skips_empty_groups_and_keeps_codec_positions(self):
        confirmation = self.preview('voice', {'account_enabled': False, 'auth_password': '',
            'proxy_port': ' ', 'codecs': ['', 'G.729', '', '', 'G.722']})
        self.assertIn('SIP 账号=关闭', confirmation['summary'])
        self.assertIn('编码 5=G.722', confirmation['summary'])
        self.assertNotIn('代理端口', confirmation['summary'])
        pending = self.execution.dut.pending[-1]
        self.assertEqual(pending['advanced'][0].write_fields, {'account_enabled', 'codec_2', 'codec_5'})
        recorded = self.execution.dut.voice_tr069.recorded(pending)
        self.assertEqual(recorded['voice']['settings'], {'account_enabled': False,
                         'codec_2': 'G.729', 'codec_5': 'G.722'})
        self.execute(confirmation)
        self.assertEqual(self.finish()['state'], 'succeeded')
        calls = self.management.clients[-1].calls
        self.assertEqual([c[0] for c in calls], ['set', 'call', 'get'])
        self.assertTrue(calls[0][2].endswith('.SIP.Client.2.'))
        self.assertEqual(calls[0][3], {'Enable': '0'})
        self.assertEqual([item['addr'].rsplit('.', 2)[1] for item in calls[1][4]['paths']], ['2', '5'])

    def test_voice_common_fields_keep_false_and_individual_codecs_and_intersect_choices(self):
        first = self.voice(account_enabled=False, auth_password='********',
                           supported_dtmf_methods=('SIPINFO', 'RFC2833'), supported_codecs=('G.729',))
        second = replace(first, display_name='2002', codecs=('G.729', 'G.722', 'G.729', 'G.729', 'G.729'),
                         supported_dtmf_methods=('SIPINFO',), supported_codecs=('G.729', 'G.722'))
        with patch('src.services.dut_status_query_service.query_voice_status', side_effect=[first, second]):
            self.execute(self.preview('voice', channel_ids=(1, 7)))
            state = self.finish()
        query = state['voice_tr069_queries']['voice']
        self.assertTrue(query['all_succeeded'])
        self.assertNotIn('display_name', query['settings'])
        self.assertNotIn('auth_password', query['settings'])
        self.assertIs(query['settings']['account_enabled'], False)
        self.assertEqual(query['settings']['codecs'], ['G.729', '', 'G.729', 'G.729', 'G.729'])
        self.assertEqual(query['choices']['dtmf_method'], ('SIPINFO',))
        self.assertEqual(query['choices']['codecs'], ('G.729',))
        with self.assertRaises(CapabilityError):
            self.preview('voice', {'dtmf_method': 'RFC2833'}, query_id=query['query_id'], channel_ids=(1, 7))

    def test_tr069_query_capabilities_filter_original_payload_and_inform(self):
        self.execute(self.preview('tr069'))
        query = self.finish()['voice_tr069_queries']['tr069']
        self.assertNotIn('manual_inform', query['settings'])
        self.assert_private(query['settings']['acs_password'], query['settings']['connection_request_password'])
        settings = DutTr069Settings(acs_url='https://acs.example.test/acs', acs_password='fixture-acs-write-secret',
                                    connection_request_password='fixture-request-write-secret')
        with self.assertRaises(CapabilityError):
            self.preview('tr069', replace(settings, manual_inform=True), query_id=query['query_id'])
        self.execute(self.preview('tr069', settings, query_id=query['query_id']))
        self.assertEqual(self.finish()['state'], 'succeeded')
        calls = self.management.clients[-1].calls
        set_call = next(c for c in calls if c[0] == 'set')
        self.assertEqual(set_call[2], MANAGEMENT_SERVER_PATH)
        self.assertEqual(set_call[3], {'URL':settings.acs_url, 'Password':settings.acs_password,
                                     'ConnectionRequestPassword':settings.connection_request_password})
        self.assertFalse(any(c[0] == 'call' for c in calls))
        self.assert_private(settings.acs_password, settings.connection_request_password)

    def test_tr069_query_filters_different_values_unknown_switches_and_unsupported_fields(self):
        first = DutTr069Settings(acs_url='http://a.example.test', acs_password='●●●●',
            periodic_inform_enabled=False, connection_request_enabled=None, supported_fields=(
                'acs_url', 'acs_password', 'periodic_inform_enabled', 'connection_request_enabled', 'certificate_enabled'))
        second = replace(first, acs_url='http://b.example.test', supported_fields=first.supported_fields[:-1])
        with patch('src.services.dut_status_query_service.query_tr069_status', side_effect=[first, second]):
            self.execute(self.preview('tr069', channel_ids=(1, 7)))
            query = self.finish()['voice_tr069_queries']['tr069']
        self.assertEqual(query['settings'], {'periodic_inform_enabled': False})
        self.assertEqual(query['supported_fields'], second.supported_fields)
        self.execute(self.preview('tr069', {**query['settings'], 'acs_url': '', 'certificate_enabled': True},
                                  query_id=query['query_id'], channel_ids=(1, 7)))
        self.assertEqual(self.finish()['state'], 'succeeded')
        for client in self.management.clients[-2:]:
            self.assertEqual(client.management_values, {'PeriodicInformEnable': False})

    def test_tr069_empty_report_is_not_unrestricted_and_failed_query_allows_fresh_input(self):
        self.management.reported_fields.clear()
        self.execute(self.preview('tr069'))
        query = self.finish()['voice_tr069_queries']['tr069']
        self.assertEqual(query['settings'], {})
        with self.assertRaises(CapabilityError):
            self.preview('tr069', {'certificate_enabled': False}, query_id=query['query_id'])
        self.management.failure = True
        self.execute(self.preview('tr069'))
        failure = self.finish()['voice_tr069_queries']['tr069']
        self.assertIsNone(failure['settings'])
        self.management.failure = False
        with self.assertRaises(CapabilityError):
            self.preview('tr069', {'certificate_enabled': False}, query_id=failure['query_id'])
        self.execute(self.preview('tr069', {'certificate_enabled': False}))
        self.assertEqual(self.finish()['state'], 'succeeded')
        self.assertEqual(self.management.clients[-1].management_values, {'X_SDMC_CertificateEnable': False})

    def test_direct_manual_inform_requires_live_support_before_writing(self):
        self.execute(self.preview('tr069', {'acs_url': 'http://acs.example.test', 'manual_inform': True}))
        status = self.finish()
        self.assertFalse(status['rows'][0]['ok'])
        self.assertEqual([c[0] for c in self.management.clients[-1].calls], ['get'])

    def test_tr069_manual_inform_failure_is_unknown_after_write(self):
        self.management.reported_fields['X_SDMC_ManualInformStage'] = '3_finish_inform'
        self.management.inform_result = 'unexpected-failure-code'
        settings = DutTr069Settings(acs_url='https://acs.example.test/acs', manual_inform=True)
        self.execute(self.preview('tr069', settings))
        status = self.finish()
        self.assertEqual(status['state'], 'unknown')
        self.assertFalse(status['rows'][0]['ok'])
        trigger = [c for c in self.management.clients[-1].calls if c[0] == 'call']
        self.assertEqual(len(trigger), 1)
        self.assertEqual(trigger[0][4]['path'], MANUAL_INFORM_STAGE_PATH)

    def test_tr069_manual_inform_stop_keeps_worker_until_safe_point(self):
        self.management.reported_fields['X_SDMC_ManualInformStage'] = '3_finish_inform'
        self.management.release_inform.clear()
        settings = DutTr069Settings(acs_url='https://acs.example.test/acs', manual_inform=True)
        self.execute(self.preview('tr069', settings))
        self.assertTrue(self.management.inform_waiting.wait(4))
        self.execution.dut_command('stop', dict(token=self.token))
        self.assertTrue(self.management.stop_seen.wait(3))
        self.assertFalse(self.execution.idle)
        self.assertTrue(self.workspace.resources.owners)
        self.management.release_inform.set()
        status = self.finish()
        self.assertEqual(status['state'], 'stopped')
        self.assertFalse(status['rows'][0]['ok'])

    def test_acs_url_userinfo_is_private_in_query_and_actual_write(self):
        private_url = 'http://fixture-url-user:fixture-url-private@acs.example.test/acs'
        self.management.reported_fields['URL'] = private_url
        self.execute(self.preview('tr069'))
        query = self.finish()['voice_tr069_queries']['tr069']
        self.assertEqual(query['settings']['acs_url'], private_url)
        self.assert_private('fixture-url-private')
        settings = DutTr069Settings(acs_url=private_url)
        confirmation = self.preview('tr069', settings, query_id=query['query_id'])
        self.assertNotIn('fixture-url-private', confirmation['summary'])
        self.execute(confirmation)
        self.assertEqual(self.finish()['state'], 'succeeded')
        self.assertEqual(self.management.clients[-1].management_values['URL'], private_url)
        self.assert_private('fixture-url-private')
