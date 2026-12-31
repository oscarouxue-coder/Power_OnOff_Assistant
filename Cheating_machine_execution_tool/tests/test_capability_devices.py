"""Next module adapters: fake only; no subprocess, adapter, power or DUT access."""
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
import threading
import time
import unittest

from src.models.capabilities import CapabilityAuthority, CapabilityError
from src.models.dut_config_models import DutAdvancedConfigResult
from src.services.capability_service import CapabilityService
from src.services.pipeline_orchestrator import PipelineOrchestrator, PipelineError, SubTaskResult
from line_check_assistant.network_ops import CommandResult


MODULE = "src.services.capability_device_services."


class DeviceCapabilityTests(unittest.TestCase):
    def setUp(self):
        from qt_execution_fakes import install_native_fixture_locks
        install_native_fixture_locks(self)
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.snapshot = dict(channels=[dict(section="channel_1", vlan_name="vlan116", adapter_alias="vlan116",
            serial_port="COM16", network_card_ip="192.168.1.116", device_manage_ip="192.168.1.1", enabled=True)],
            power_serial_port="COM102", upgrade_settings=dict(parameter_initial_username="synthetic",
                                                             parameter_initial_password="synthetic"),
            serial_log_dir=str(self.root / "serial"))
        self.authority = CapabilityAuthority("local-user", "session", "operation", (1,), mode="full_access", grant_id="grant")
        self.manager = Mock()
        self.service = CapabilityService(self.root / "runtime", self.manager, lambda: self.snapshot, tool_root=self.root)

    def tearDown(self):
        self.service.jobs.begin_close()
        deadline = time.monotonic() + 4
        while not self.service.jobs.idle and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.service.jobs.idle)
        self.service.jobs.close()
        self.temp.cleanup()

    def result(self, capability, **kwargs):
        job = self.service.execute(capability, {"channel_ids": [1], **kwargs}, self.authority)
        deadline = time.monotonic() + 4
        while not self.service.jobs.idle and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.service.jobs.idle)
        return self.service.jobs.status(job["job_id"], self.authority)

    def test_power_uses_existing_business_and_only_selected_channel(self):
        for identifier, function in (("power.on", "turn_on_selected_channels"), ("power.off", "turn_off_selected_channels")):
            with patch(MODULE + function, return_value=CommandResult(True, "fake")) as run:
                result = self.result(identifier)
                self.assertEqual("succeeded", result["state"])
                self.assertEqual(("COM102", [1]), run.call_args[0])

    def test_no_power_com_never_guesses_or_dispatches(self):
        self.snapshot["power_serial_port"] = ""
        with patch(MODULE + "turn_on_selected_channels") as run:
            result = self.result("power.on")
            self.assertEqual("failed", result["state"])
            run.assert_not_called()

    def test_pipeline_reuses_original_orchestrator_and_data_projection(self):
        self.assertIs(PipelineOrchestrator, self.service.devices.pipeline_factory)
        observed = []
        def pipeline(ctx, emit):
            self.assertFalse(hasattr(ctx.app, "tk"))
            observed.append(ctx)
            def run(tasks):
                self.assertEqual({"legacy_power_test"}, tasks)
                ctx.app._set_power_test_progress(1, 5)
                return [SubTaskResult("legacy_power_test", True)]
            return SimpleNamespace(run=run)
        self.service.devices.pipeline_factory = pipeline
        result = self.result("aging.start")
        self.assertEqual("succeeded", result["state"])
        self.assertEqual(self.root / "Auto_power_on_off_tool", observed[0].legacy_tool_root)
        self.assertEqual([1], [int(c.section.split('_')[-1]) for c in observed[0].channels])

    def test_environment_check_uses_existing_pipeline_subtask(self):
        pipeline = Mock()
        pipeline.run.return_value = [SubTaskResult("env_check", True)]
        self.service.devices.pipeline_factory = Mock(return_value=pipeline)
        self.assertEqual("succeeded", self.result("network.line_check")["state"])
        pipeline.run.assert_called_once_with({"env_check"})

    def test_pipeline_requires_explicit_tasks_and_retains_failure_verdict(self):
        with self.assertRaises(CapabilityError):
            self.service.execute("pipeline.start", dict(channel_ids=[1]), self.authority)
        pipeline = Mock()
        pipeline.run.side_effect = PipelineError("fake failed version precheck")
        self.service.devices.pipeline_factory = Mock(return_value=pipeline)
        result = self.result("pipeline.start", tasks=["legacy_power_test"])
        self.assertEqual("failed", result["state"])
        self.assertFalse(result["result"]["ok"])

    def test_resume_never_reconstructs_or_replays_after_restart(self):
        with self.assertRaises(CapabilityError) as caught:
            self.service.execute("aging.resume", dict(channel_ids=[1], parent_job_id="old"), self.authority)
        self.assertEqual("resume_unavailable", caught.exception.code)

    def test_dut_query_returns_structured_data_without_execution_credentials(self):
        def run(requests, **kwargs):
            self.assertEqual("synthetic", requests[0].username)
            return [DutAdvancedConfigResult(requests[0], True, "queried", "fake", details={"wan": "present"})]
        with patch(MODULE + "run_dut_wan_query_batch", side_effect=run):
            result = self.result("dut.wan.query")
            self.assertEqual("succeeded", result["state"])
            self.assertNotIn("request", result["result"]["items"][0])
            self.assertNotIn("password", str(result["result"]))

    def test_dut_wan_configuration_reuses_existing_validation_and_engine(self):
        def run(requests, **kwargs):
            self.assertEqual("200", requests[0].settings.vlan_id)
            self.assertEqual(1, kwargs["max_workers"])
            return [DutAdvancedConfigResult(requests[0], True, "configured", "fake")]
        with patch(MODULE + "run_dut_advanced_config_batch", side_effect=run) as engine:
            result = self.result("dut.wan.configure", settings=dict(vlan_id="200"))
            self.assertEqual("succeeded", result["state"])
            engine.assert_called_once()

    def test_device_reported_capabilities_cannot_be_injected(self):
        for settings in (dict(supported_channels=["999"]), dict(wifi_info={}), dict(wifi_6g_info={}),
                         dict(peer_radio=dict(original={})), dict(peer_radio=dict(wifi_info={}))):
            with self.subTest(settings=settings), self.assertRaises(CapabilityError):
                self.service.execute("dut.wifi_5g.configure", dict(channel_ids=[1], settings=settings), self.authority)

    def _wifi_6g(self):
        from qt_wifi_fakes import WifiHarness
        fixture = WifiHarness()
        for name, handler in (("run_dut_status_query_batch", fixture.query_batch),
                              ("run_dut_advanced_config_batch", fixture.configure_batch)):
            handle = patch(MODULE + name, side_effect=handler)
            handle.start()
            self.addCleanup(handle.stop)
        self.snapshot["channels"].append(dict(self.snapshot["channels"][0], section="channel_2",
            vlan_name="vlan117", adapter_alias="vlan117", network_card_ip="192.168.1.117", serial_port="COM17"))
        self.authority = replace(self.authority, channels=(1, 2))
        return fixture

    def test_dual_wifi_capability_rechecks_each_device_and_never_writes_unselected_fields(self):
        from src.services.qt_native_business import QtNativeBusinessAdapter
        wifi = self._wifi_6g()
        denied = wifi.dual_fixture("通道 1")
        allowed = wifi.dual_fixture("通道 2")
        allowed.radios["Device.WiFi.Radio.32."]["X_SDMC_ChanBWMap"]["160MHz"].append(149)
        query = self.result("dut.wifi_5g.query", ssid_index="1")
        self.assertEqual(query["state"], "succeeded")
        status = query["result"]["items"][0]["settings"]
        self.assertNotIn("password", status)
        self.assertEqual(status["wifi_info"]["current_channel"], "36")
        self.assertNotIn("password2g", str(query))
        self.assertNotIn("password5g", str(query))
        self.assertIn("DUT01 · 5G WiFi", QtNativeBusinessAdapter.format_receipt(query))
        result = self.result("dut.wifi_5g.configure", channel_ids=[1, 2], settings={"channel": "149"})
        items = result["result"]["items"]
        self.assertEqual([item["ok"] for item in items], [False, True])
        self.assertIn("160MHz", QtNativeBusinessAdapter.format_receipt(result))
        self.assertFalse([c for c in denied.calls if c[0] == "call"])
        self.assertEqual([c[4]["paths"] for c in allowed.calls if c[0] == "call"], [[
            {"addr": "Device.WiFi.Radio.32.", "obj_path": {"X_SDMC_ChannelEnabled": "149"}}]])
        self.assertTrue(all(s.closed for s in wifi.sessions))

    def test_wifi_capability_rejects_hidden_peer_and_protects_keys(self):
        wifi = self._wifi_6g()
        device = wifi.dual_fixture("通道 1")
        result = self.result("dut.wifi_2g.configure", settings=dict(ssid="Test", peer_radio=dict(channel="40")))
        self.assertNotEqual(result["state"], "succeeded")
        self.assertFalse(wifi.calls)
        self.authority = replace(self.authority, operation_id="separate-owe-request")
        result = self.result("dut.wifi_2g.configure", settings=dict(dual_band_enabled=True,
                             security_mode="OWE", password="unused-private-test"))
        self.assertEqual(result["state"], "succeeded")
        self.assertNotIn("unused-private-test", str(result))
        self.assertNotIn("password2g", str(result))
        self.assertNotIn("password5g", str(result))
        data = [c[4]["paths"] for c in device.calls if c[0] == "call"]
        self.assertEqual(len(data), 1)
        self.assertEqual([p["obj_path"] for p in data[0]],
                         [{"X_SDMC_DualBandEnable": "1,0"}, {"ModeEnabled": "OWE"}, {"ModeEnabled": "OWE"}])
        with self.service.jobs.lock:
            records = self.service.jobs.db.execute("SELECT payload,result FROM jobs").fetchall()
            records.extend(self.service.jobs.db.execute("SELECT message FROM job_events").fetchall())
        for secret in ("unused-private-test", "password2g", "password5g", "synthetic"):
            self.assertNotIn(secret, str(records))

    def test_6g_native_operations_require_approval_and_reject_other_radios(self):
        from src.services.qt_native_business import local_business_request
        for operation, action in (("查询", "query"), ("配置", "configure")):
            identifier = "dut.wifi_6g." + action
            self.assertEqual(local_business_request("/业务 " + operation + "6G DUT01"), (identifier, (1,)))
            arguments = dict(channel_ids=[1])
            if action == "configure":
                arguments["settings"] = dict(ssid="Lab_6G")
            with self.assertRaises(CapabilityError) as error:
                self.service.execute(identifier, arguments, replace(self.authority, mode="ask", grant_id=""))
            self.assertEqual(error.exception.code, "approval_required")
        for proposed in (dict(band="5G"), dict(dual_band_enabled=True), dict(peer_radio={}),
                         dict(supported_channels=["99"]), dict(supported_mode_bandwidths=[]), dict(wifi_6g_info={}),
                         dict(security_mode="WPA2-Personal"), dict(ssid_index="9")):
            with self.subTest(proposed=proposed), self.assertRaises(CapabilityError):
                self.service.execute("dut.wifi_6g.configure", dict(channel_ids=[1], settings=proposed), self.authority)
        self.assertFalse(self.service.jobs.threads)

    def test_wifi_channel_assignments_require_approval_and_run_the_same_partial_writer(self):
        from src.services.qt_native_business import QtNativeBusinessAdapter
        wifi = self._wifi_6g()
        identifier = 'dut.wifi_6g.configure'
        arguments = dict(channel_ids=[2, 1], settings=dict(ssid_index='2', ssid='Merged_6G'),
                         channel_assignments=[dict(channel_id=1, channel='21'), dict(channel_id=2, channel='53')])
        with self.assertRaises(CapabilityError) as pending:
            self.service.execute(identifier, arguments, replace(self.authority, mode='ask', grant_id=''))
        self.assertEqual(pending.exception.code, 'approval_required')
        for invalid in (dict(channel_assignments=arguments['channel_assignments'][:1]),
                        dict(settings=dict(ssid_index='2', channel='37')),
                        dict(channel_assignments=[dict(row, peer_channel='1') for row in arguments['channel_assignments']])):
            with self.assertRaises(CapabilityError):
                self.service.execute(identifier, dict(arguments, **invalid), self.authority)
        self.assertFalse(wifi.calls)
        result = self.result(identifier, **arguments)
        self.assertEqual(result['state'], 'succeeded', result['result'])
        self.assertEqual(wifi.events.count(('wait', 'batch', 60)), 1)
        self.assertEqual({x['channel']: x['readback_channel'] for x in result['result']['items']}, {1: '21', 2: '53'})
        self.assertIn('DUT02 · 6G WiFi · Merged_6G · 目标信道 53', QtNativeBusinessAdapter.format_receipt(result))
        for number, value in ((1, '21'), (2, '53')):
            state = wifi.state(f'通道 {number}')
            self.assertEqual(state.radios['Device.WiFi.Radio.33.']['X_SDMC_ChannelEnabled'], value)
            self.assertEqual(state.ssids['Device.WiFi.SSID.13.']['SSID'], 'Merged_6G')

    def test_wifi_channel_assignments_can_keep_a_uniform_second_band(self):
        wifi = self._wifi_6g()
        identifier = 'dut.wifi_2g.configure'
        assignments = [dict(channel_id=1, channel='1'), dict(channel_id=2, channel='6')]
        settings = dict(ssid='Lab_Dual', dual_band_enabled=True, peer_radio=dict(band='5G', channel='44'))
        with self.assertRaisesRegex(CapabilityError, '统一信道和逐台信道'):
            self.service.execute(identifier, dict(channel_ids=[1, 2], settings=settings,
                channel_assignments=[dict(row, peer_channel='40') for row in assignments]), self.authority)
        self.assertFalse(wifi.calls)

        result = self.result(identifier, channel_ids=[1, 2], settings=settings, channel_assignments=assignments)
        self.assertEqual(result['state'], 'succeeded', result['result'])
        self.assertEqual(wifi.events.count(('wait', 'batch', 60)), 1)
        for row in result['result']['items']:
            self.assertEqual(row['readback_peer_channel'], '44')
            self.assertEqual(row['readback_channel'], assignments[row['channel'] - 1]['channel'])
            self.assertEqual(row['ssid'], 'Lab_Dual')

    def test_6g_new_password_never_enters_chat_approval_or_remote_receipt(self):
        from src.services.ai_capability_adapter import AiCapabilityAdapter
        owner = SimpleNamespace(store=Mock(), actions=Mock())
        owner.store.chat.return_value = {}
        adapter = AiCapabilityAdapter(owner, self.service)
        request = dict(capability_id="dut.wifi_6g.configure",
                       arguments=dict(channel_ids=[1], settings=dict(password="private-new-key")))
        for source in ("local", "feishu", "dingtalk"):
            for tool in ("execute_capability", "validate_capability"):
                with self.subTest(source=source, tool=tool), patch.object(adapter, "authority",
                        return_value=replace(self.authority, source=source)), self.assertRaises(CapabilityError) as error:
                    adapter.execute("session", tool, request, threading.Event(), Mock(), Mock())
                self.assertEqual(error.exception.code, "private_input_required")
                self.assertNotIn("private-new-key", str(error.exception.result()))
        owner.actions._prepare.assert_not_called()
        self.assertFalse(self.service.jobs.threads)

    def test_6g_preflight_increment_and_private_readback(self):
        from src.services.qt_native_business import QtNativeBusinessAdapter
        wifi = self._wifi_6g()
        query = self.result("dut.wifi_6g.query", ssid_index="2")
        self.assertEqual(query["state"], "succeeded", query["result"])
        status = query["result"]["items"][0]["settings"]
        self.assertEqual((status["band"], status["ssid_index"], status["ssid"]), ("6G", "2", "Old_6G"))
        self.assertNotIn("password", status)
        self.assertIn("DUT01 · 6G WiFi · SSID 2 · Old_6G · WPA3-Personal", QtNativeBusinessAdapter.format_receipt(query))
        other = wifi.state("通道 2")
        other.radios["Device.WiFi.Radio.33."]["TransmitPower"] = "50"
        key = "changed'\"new-6g"
        result = self.result("dut.wifi_6g.configure", channel_ids=[1, 2], parallel_count=2, increment_ssid=True,
                             settings=dict(ssid_index="2", ssid="Test09_6G", password=key))
        self.assertEqual(result["state"], "succeeded", result["result"])
        self.assertEqual(wifi.shared, [True])
        self.assertEqual(wifi.events.count(("wait", "batch", 60)), 1)
        self.assertIn("DUT02 · 6G WiFi · Test10_6G", QtNativeBusinessAdapter.format_receipt(result))
        for channel, ssid, power in (("通道 1", "Test09_6G", "100"), ("通道 2", "Test10_6G", "50")):
            state = wifi.state(channel)
            self.assertEqual(state.ssids["Device.WiFi.SSID.13."]["SSID"], ssid)
            self.assertEqual(state.radios["Device.WiFi.Radio.33."]["TransmitPower"], power)
            self.assertEqual(state.aps["Device.WiFi.AccessPoint.23."]["Security"]["X_SDMC_Key"], key)
        with self.service.jobs.lock:
            rows = self.service.jobs.db.execute("SELECT payload,result FROM jobs").fetchall()
            rows.extend(self.service.jobs.db.execute("SELECT message FROM job_events").fetchall())
        for secret in ("password6g", "synthetic", "changed", "new-6g"):
            self.assertNotIn(secret, str(rows))
        self.assertIn("bbfdm.set", str(rows))

    def test_6g_failed_or_incompatible_target_blocks_whole_batch(self):
        wifi = self._wifi_6g()
        other = wifi.state("通道 2")
        other.mapping_6g = ""
        result = self.result("dut.wifi_6g.configure", channel_ids=[1, 2], settings=dict(ssid="Lab_6G"))
        self.assertEqual(result["state"], "failed")
        self.assertFalse(result["result"]["dispatched"])
        self.assertIn("通道 2", result["result"]["error"])
        other.mapping_6g = "3,3,3"
        other.radios["Device.WiFi.Radio.33."]["X_SDMC_ChannelsSupported"] = "5"
        self.authority = replace(self.authority, operation_id="different-capabilities")
        result = self.result("dut.wifi_6g.configure", channel_ids=[1, 2], settings=dict(channel="21"))
        self.assertFalse(result["result"]["dispatched"])
        self.assertIn("通道 2", result["result"]["error"])
        self.assertFalse(wifi.shared)
        self.assertFalse(any(call[0] == "call" for state in wifi.states.values() for call in state.calls))

    def test_6g_capability_rejects_incompatible_retained_channel_before_batch(self):
        wifi = self._wifi_6g()
        radio = wifi.state("通道 2").radios["Device.WiFi.Radio.33."]
        radio.update(X_SDMC_ChannelEnabled="53", X_SDMC_ChanBWMap={"160MHz": [53], "80MHz": [5, 21]})
        result = self.result("dut.wifi_6g.configure", channel_ids=[1, 2], settings=dict(channel_bandwidth="80MHz"))
        self.assertFalse(result["result"]["dispatched"])
        self.assertIn("通道 2", result["result"]["error"])
        self.assertIn("信道 53", result["result"]["error"])
        self.assertFalse(wifi.shared)
        self.assertFalse(any(call[0] == "call" for state in wifi.states.values() for call in state.calls))

    def test_6g_masked_keys_cannot_be_reused_and_owe_never_writes_a_key(self):
        wifi = self._wifi_6g()
        state = wifi.state("通道 1")
        state.aps["Device.WiFi.AccessPoint.23."]["Security"]["X_SDMC_Key"] = "********"
        result = self.result("dut.wifi_6g.configure", settings=dict(ssid="Lab_6G"))
        self.assertFalse(result["result"]["dispatched"])
        self.assertFalse(wifi.shared)
        self.authority = replace(self.authority, operation_id="owe")
        result = self.result("dut.wifi_6g.configure", settings=dict(security_mode="OWE"))
        self.assertEqual(result["state"], "succeeded", result["result"])
        writes = [call[4] for call in state.calls if call[0] == "call"]
        self.assertEqual(len(writes), 1)
        self.assertNotIn("X_SDMC_Key", str(writes))

    def test_sparse_wan_modify_preserves_live_fields_and_requires_unique_readback(self):
        from src.models.dut_config_models import DutWanConnectionInfo, DutWanQueryResult
        connection = DutWanConnectionInfo(name='2_INTERNET', index='2', mode='bridge',
            service_type='OTHER', vlan_id='117', vlan_priority='4', mtu='1492', port_bind='3', nat_enabled=False)
        changes = dict(operation='modify', connection_index='2', vlan_id='230')
        def read(requests, **kwargs):
            return [DutWanQueryResult(requests[0], True, 'query', '', connections=(connection,))]
        def write(requests, **kwargs):
            actual = requests[0].settings
            self.assertEqual((actual.mode, actual.service_type, actual.vlan_id, actual.vlan_priority,
                actual.mtu, actual.port_bind, actual.nat_enabled), ('bridge', 'OTHER', '230', '4', '1492', '3', False))
            return [DutAdvancedConfigResult(requests[0], True, 'configured', 'fake')]
        with patch(MODULE + 'run_dut_wan_query_batch', side_effect=read), patch(
                MODULE + 'run_dut_advanced_config_batch', side_effect=write) as engine:
            row = self.result('dut.wan.configure', preserve_existing=True, settings=changes)
            self.assertEqual(row['state'], 'succeeded', row['result'])
            engine.assert_called_once()
        self.authority = replace(self.authority, operation_id='second-readback')
        with patch(MODULE + 'run_dut_wan_query_batch', return_value=[]), patch(
                MODULE + 'run_dut_advanced_config_batch') as engine:
            row = self.result('dut.wan.configure', preserve_existing=True, settings=dict(changes, connection_index='3'))
            self.assertFalse(row['result']['dispatched'])
            engine.assert_not_called()

    def test_invalid_config_fails_before_any_device_modification(self):
        with patch(MODULE + "run_dut_advanced_config_batch") as engine:
            result = self.result("dut.wan.configure", settings=dict(vlan_id="99999"))
            self.assertEqual("failed", result["state"])
            self.assertFalse(result["result"]["dispatched"])
            engine.assert_not_called()

    def test_device_range_enforced_even_in_full_access(self):
        with self.assertRaises(CapabilityError):
            self.service.execute("power.on", dict(channel_ids=[2]), self.authority)

    def test_admission_recheck_protects_changed_channel(self):
        def admissible(owner, keys):
            self.snapshot["channels"][0]["serial_port"] = "COM17"
            return True
        self.service.resources.admissible = admissible
        with patch(MODULE + "turn_on_selected_channels") as engine, self.assertRaises(CapabilityError):
            self.result("power.on")
        engine.assert_not_called()

    def parameter_table(self):
        from test_sample_parameter_service import values
        from src.models.sample_parameter_models import SampleParameterRecord
        from src.core.sample_parameter_table import save_parameter_records_xlsx
        path = self.root / "parameters.xlsx"
        save_parameter_records_xlsx(path, [SampleParameterRecord("vlan116", values(), 2)])
        return path

    def test_parameter_preflight_does_not_dispatch_or_expose_table_credentials(self):
        path = self.parameter_table()
        result = self.service.execute("parameters.preflight", dict(channel_ids=[1], table_path=str(path)), self.authority)
        self.assertTrue(result["ok"])
        self.assertEqual("COM16", result["targets"][0]["serial_port"])
        self.assertNotIn("secret-super", str(result))
        self.assertTrue(self.service.jobs.idle)

    def test_parameter_write_uses_shared_application_and_factory_ip_derivation(self):
        from src.models.sample_parameter_models import SampleParameterItemResult
        def run(requests, parallel, cancel, manager, network, emit):
            self.assertEqual("192.168.29.116", requests[0].factory_bind_ip)
            self.assertEqual("192.168.29.1", requests[0].factory_device_host)
            self.assertEqual((False, False), (requests[0].clear_parameters, requests[0].exit_aging))
            self.assertEqual(("vlan116", "255.255.255.0"), network["vlan116"])
            return [SampleParameterItemResult(requests[0], True, "fake", written_count=15)]
        self.service.parameters.runner = Mock(side_effect=run)
        result = self.result("parameters.write", table_path=str(self.parameter_table()))
        self.assertEqual("succeeded", result["state"])
        self.assertNotIn("request", result["result"]["items"][0])
        self.service.parameters.runner.assert_called_once()

    def test_parameter_table_missing_target_fails_before_job_or_device(self):
        path = self.parameter_table()
        self.snapshot["channels"][0]["vlan_name"] = "vlan117"
        self.snapshot["channels"][0]["adapter_alias"] = "vlan117"
        self.service.parameters.runner = Mock()
        with self.assertRaises(CapabilityError):
            self.result("parameters.write", table_path=str(path))
        self.service.parameters.runner.assert_not_called()

    def test_parameter_generation_stays_in_workspace_and_uses_existing_rules(self):
        from test_sample_parameter_table import template
        result = self.service.execute("parameters.generate", dict(channel_ids=[1], output_name="parameters.xlsx",
                                       template=asdict(template())), self.authority)
        self.assertEqual(1, result["count"])
        self.assertTrue(Path(result["path"]).is_file())
        with self.assertRaises(CapabilityError):
            self.service.execute("parameters.generate", dict(channel_ids=[1], output_name="../escape.xlsx",
                                     template=asdict(template())), self.authority)

    def test_parameter_table_replacement_during_admission_never_dispatches(self):
        path = self.parameter_table()
        self.service.parameters.runner = Mock()
        def admission(owner, keys):
            path.write_bytes(path.read_bytes() + b'\n')
            return True
        self.service.resources.admissible = admission
        with self.assertRaises(CapabilityError) as caught:
            self.result('parameters.write', table_path=str(path))
        self.assertEqual('parameter_table_changed', caught.exception.code)
        self.service.parameters.runner.assert_not_called()
