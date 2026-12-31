from __future__ import annotations

import unittest
from dataclasses import replace

from src.core.dut_wifi_config import (
    WIFI_APPLY_SETTLE_SECONDS,
    WIFI_GET_RETRY_DELAY_SECONDS,
    apply_wifi_config,
    configure_wifi,
    query_wifi_status,
    resolve_wifi_paths,
    verify_wifi_config,
)
from src.core.ubus_http_client import UbusError, UbusTransportError
from src.models import DutWifiRadioSettings, DutWifiSettings


class _FakeWifiClient:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.dual = "0,0"
        self.mapping_2g = "1,1,1"
        self.mapping_5g = "2,2,2"
        self.mapping_6g = "3,3,3"
        self.ssids = {
            "Device.WiFi.SSID.11.": {"X_SDMC_Instance": 11, "Enable": True, "SSID": "Old_2G"},
            "Device.WiFi.SSID.12.": {"X_SDMC_Instance": 12, "Enable": True, "SSID": "Old_5G"},
            "Device.WiFi.SSID.13.": {
                "X_SDMC_Instance": 13, "Enable": True, "SSID": "Old_6G",
                "LowerLayers": "Device.WiFi.Radio.33.",
            },
        }
        self.aps = {
            "Device.WiFi.AccessPoint.21.": {
                "X_SDMC_Instance": 21,
                "MaxAllowedAssociations": "32",
                "SSIDAdvertisementEnabled": "1",
                "WMMEnable": "1",
                "Security": {
                    "ModeEnabled": "WPA2-Personal",
                    "ModesSupported": "None,WPA2-Personal,WPA3-Personal-Transition",
                    "X_SDMC_Key": "password2g",
                },
            },
            "Device.WiFi.AccessPoint.22.": {
                "X_SDMC_Instance": 22,
                "SSIDReference": "Device.WiFi.SSID.12.",
                "MaxAllowedAssociations": "32",
                "SSIDAdvertisementEnabled": "1",
                "WMMEnable": "1",
                "Security": {
                    "ModeEnabled": "WPA2-Personal",
                    "ModesSupported": "None,WPA2-Personal,WPA3-Personal-Transition",
                    "X_SDMC_Key": "password5g",
                },
            },
            "Device.WiFi.AccessPoint.23.": {
                "X_SDMC_Instance": 23,
                "SSIDReference": "Device.WiFi.SSID.13.",
                "MaxAllowedAssociations": "32",
                "SSIDAdvertisementEnabled": "1",
                "WMMEnable": "1",
                "Security": {
                    "ModeEnabled": "WPA3-Personal",
                    "ModesSupported": "WPA3-Personal,OWE",
                    "X_SDMC_Key": "password6g",
                },
            },
        }
        mode_map_2g = '{"list":[{"standard":"b,g,n,ax","bw":"20MHz,40MHz,20/40MHz"}]}'
        mode_map_5g = '{"list":[{"standard":"a,n,ac,ax","bw":"20MHz,40MHz,80MHz,160MHz"}]}'
        self.radios = {
            "Device.WiFi.Radio.31.": {
                "X_SDMC_Instance": 31,
                "OperatingFrequencyBand": "2.4GHz",
                "X_SDMC_ChannelEnabled": "auto",
                "Channel": "1",
                "OperatingChannelBandwidth": "20/40MHz",
                "OperatingStandards": "b,g,n,ax",
                "TransmitPower": "100",
                "TransmitPowerSupported": "20,40,60,80,100",
                "X_SDMC_ChannelsSupported": "1,6,11",
                "X_SDMC_ModeBWMap": mode_map_2g,
            },
            "Device.WiFi.Radio.32.": {
                "X_SDMC_Instance": 32,
                "OperatingFrequencyBand": "5GHz",
                "X_SDMC_ChannelEnabled": "auto",
                "Channel": "36",
                "OperatingChannelBandwidth": "160MHz",
                "OperatingStandards": "a,n,ac,ax",
                "TransmitPower": "80",
                "X_SDMC_TransmitPowerSupported": "25,50,75,100",
                "X_SDMC_ChannelsSupported": "36,40,44,48",
                "X_SDMC_ModeBWMap": mode_map_5g,
            },
            "Device.WiFi.Radio.33.": {
                "X_SDMC_Instance": 33,
                "OperatingFrequencyBand": "6GHz",
                "X_SDMC_ChannelEnabled": "auto",
                "Channel": "5",
                "OperatingChannelBandwidth": "160MHz",
                "OperatingStandards": "ax",
                "TransmitPower": "100",
                "TransmitPowerSupported": "25,50,75,100",
                "X_SDMC_ChannelsSupported": "5,21,37,53",
                "X_SDMC_ModeBWMap": {"list": [
                    {"standard": "ax", "bw": "20MHz,40MHz,80MHz,160MHz"},
                    {"standard": "ax,be", "bw": "80MHz,160MHz,320MHz"},
                ]},
            },
        }

    def bbfdm_get(self, session, path, optional=None):
        self.calls.append(("get", session, path, optional))
        if path == "Device.WiFi.X_SDMC_Mapping_2G":
            return [0, {"X_SDMC_Mapping_2G": self.mapping_2g}]
        if path == "Device.WiFi.X_SDMC_Mapping_5G":
            return [0, {"X_SDMC_Mapping_5G": self.mapping_5g}]
        if path == "Device.WiFi.X_SDMC_Mapping_6G":
            return [0, {"X_SDMC_Mapping_6G": self.mapping_6g}]
        if path == "Device.WiFi.X_SDMC_DualBandEnable":
            return [0, {"X_SDMC_DualBandEnable": self.dual}]
        if path == "Device.WiFi.Radio.":
            return [0, {"Radio": list(self.radios.values())}]
        if path == "Device.WiFi.AccessPoint.":
            return [0, {"AccessPoint": list(self.aps.values())}]
        if path == "Device.WiFi.SSID.":
            return [0, {"SSID": list(self.ssids.values())}]
        if path in self.radios:
            return [0, {"Radio": [dict(self.radios[path])]}]
        if path in self.aps:
            return [0, {"AccessPoint": [dict(self.aps[path])]}]
        if path in self.ssids:
            return [0, {"SSID": [dict(self.ssids[path])]}]
        raise AssertionError(f"unexpected get path: {path}")

    def call(self, session, service, method, payload):
        self.calls.append(("call", session, service, method, payload))
        if method != "set":
            raise AssertionError(f"unexpected method: {method}")
        for item in payload["paths"]:
            path = item["addr"]
            values = item["obj_path"]
            if path == "Device.WiFi.":
                self.dual = values["X_SDMC_DualBandEnable"]
            elif path in self.ssids:
                self.ssids[path].update(values)
            elif path in self.aps:
                self.aps[path].update(values)
            elif path.endswith("Security."):
                ap_path = path.removesuffix("Security.")
                self.aps[ap_path]["Security"].update(values)
            elif path in self.radios:
                self.radios[path].update(values)
                if "X_SDMC_OperatingStandards" in values:
                    self.radios[path]["OperatingStandards"] = values["X_SDMC_OperatingStandards"]
            else:
                raise AssertionError(f"unexpected set path: {path}")
        return [0, {"results": [{"data": "1"}]}]


class _TransientRadioListClient(_FakeWifiClient):
    def __init__(self) -> None:
        super().__init__()
        self.radio_list_failures = 0

    def bbfdm_get(self, session, path, optional=None):
        if path == "Device.WiFi.Radio." and self.radio_list_failures == 0:
            self.calls.append(("get", session, path, optional))
            self.radio_list_failures += 1
            raise UbusTransportError(
                "UBUS HTTP 请求失败 192.168.1.1:80：timed out"
            )
        return super().bbfdm_get(session, path, optional)


class _WidthSensitiveWifiClient(_FakeWifiClient):
    """Check each RF write against the settings in effect before that field is processed."""

    def call(self, session, service, method, payload):
        for item in payload["paths"]:
            radio = self.radios.get(item["addr"], {})
            table = radio.get("X_SDMC_ChanBWMap")
            if table is None:
                continue
            channel = radio["X_SDMC_ChannelEnabled"]
            width = radio["OperatingChannelBandwidth"]
            for key, value in item["obj_path"].items():
                if key == "X_SDMC_ChannelEnabled":
                    channel = value
                elif key == "OperatingChannelBandwidth":
                    width = value
                if channel not in tuple(map(str, table.get(width, ()))):
                    self.calls.append(("call", session, service, method, payload))
                    return [0, {"results": []}]
        return super().call(session, service, method, payload)


class DutWifiConfigTests(unittest.TestCase):
    @staticmethod
    def _writes(client):
        return [item for c in client.calls if c[0] == "call" for item in c[4]["paths"]]

    def test_combined_width_and_channel_on_all_bands_wait_for_width_before_channel(self):
        fields = frozenset({"channel", "channel_bandwidth"})
        cases = (
            ("2.4G", "31", "20/40MHz", "20MHz", "1", "11"),
            ("5G", "32", "160MHz", "80MHz", "36", "153"),
            ("6G", "33", "160MHz", "80MHz", "5", "53"),
        )
        for band, radio_id, old_width, width, common_channel, channel in cases:
            with self.subTest(band=band):
                client = _WidthSensitiveWifiClient()
                path = f"Device.WiFi.Radio.{radio_id}."
                client.radios[path].update(
                    X_SDMC_ChannelsSupported=f"auto,{common_channel},{channel}",
                    X_SDMC_ChanBWMap={old_width: ["auto", common_channel], width: ["auto", common_channel, channel]},
                )
                settings = DutWifiSettings(band=band, channel=channel, channel_bandwidth=width)
                delays = []
                actual = configure_wifi(client, "session", settings, write_fields=fields, sleep_fn=delays.append)
                self.assertEqual(self._writes(client), [
                    {"addr": path, "obj_path": {"OperatingChannelBandwidth": width}},
                    {"addr": path, "obj_path": {"X_SDMC_ChannelEnabled": channel}},
                ])
                first, second = [index for index, call in enumerate(client.calls) if call[0] == "call"]
                self.assertTrue(any(call[0] == "get" and call[2] == path for call in client.calls[first + 1:second]))
                self.assertEqual((actual.channel, actual.channel_bandwidth), (channel, width))
                self.assertEqual(delays, [WIFI_APPLY_SETTLE_SECONDS])

    def test_reverse_width_change_uses_compatible_channel_first_and_blocks_when_neither_order_works(self):
        fields = frozenset({"channel", "channel_bandwidth"})
        for target_channel in ("36", "48"):
            with self.subTest(target_channel=target_channel):
                client = _WidthSensitiveWifiClient()
                path = "Device.WiFi.Radio.32."
                client.radios[path].update(
                    X_SDMC_ChannelEnabled="153", OperatingChannelBandwidth="80MHz",
                    X_SDMC_ChannelsSupported="auto,36,48,153",
                    X_SDMC_ChanBWMap={"80MHz": ["auto", 36, 153], "160MHz": ["auto", 36, 48]},
                )
                settings = DutWifiSettings(band="5G", channel=target_channel, channel_bandwidth="160MHz")
                if target_channel == "36":
                    actual = configure_wifi(client, "session", settings, write_fields=fields, sleep_fn=lambda _: None)
                    self.assertEqual((actual.channel, actual.channel_bandwidth), ("36", "160MHz"))
                    self.assertEqual(self._writes(client), [
                        {"addr": path, "obj_path": {"X_SDMC_ChannelEnabled": "36"}},
                        {"addr": path, "obj_path": {"OperatingChannelBandwidth": "160MHz"}},
                    ])
                else:
                    with self.assertRaisesRegex(UbusError, "本台未下发配置.*过渡信道"):
                        apply_wifi_config(client, "session", settings, write_fields=fields)
                    self.assertFalse(self._writes(client))

    def test_channel_waits_for_reported_width_and_keeps_unsent_fields_on_timeout_or_stop(self):
        class PendingBandwidth(_FakeWifiClient):
            def call(self, session, service, method, payload):
                radio = self.radios["Device.WiFi.Radio.32."]
                previous_width = radio["OperatingChannelBandwidth"]
                response = super().call(session, service, method, payload)
                radio["OperatingChannelBandwidth"] = previous_width
                return response

        fields = frozenset({"channel", "channel_bandwidth", "ssid"})
        settings = DutWifiSettings(band="5G", channel="40", channel_bandwidth="80MHz", ssid="Pending")
        for outcome in ("success", "timeout", "stop"):
            with self.subTest(outcome=outcome):
                client = PendingBandwidth()
                delays = []
                logs = []

                def sleep(seconds):
                    delays.append(seconds)
                    if outcome == "success" and seconds == 1:
                        client.radios["Device.WiFi.Radio.32."]["OperatingChannelBandwidth"] = "80MHz"

                def configure():
                    return configure_wifi(
                        client, "session", settings, write_fields=fields, sleep_fn=sleep, on_log=logs.append,
                        stop_requested=lambda: outcome == "stop" and bool(delays),
                    )

                if outcome == "success":
                    self.assertEqual(configure().channel, "40")
                    self.assertEqual(delays, [1, WIFI_APPLY_SETTLE_SECONDS])
                    self.assertTrue(any("第一阶段回读确认" in log for log in logs))
                else:
                    error = InterruptedError if outcome == "stop" else UbusError
                    with self.assertRaisesRegex(error, "可能已部分变更，第二阶段未下发"):
                        configure()
                    self.assertEqual(len(self._writes(client)), 1)
                    self.assertEqual(client.ssids["Device.WiFi.SSID.12."]["SSID"], "Old_5G")
                    self.assertGreaterEqual(len(delays), 1)
                    self.assertLessEqual(sum(delays), 60)

    def test_unknown_switches_and_masked_keys_do_not_become_editor_values(self):
        for band, suffix in (("2.4G", 1), ("5G", 2), ("6G", 3)):
            with self.subTest(band=band):
                client = _FakeWifiClient()
                client.dual = "unknown,0"
                del client.ssids[f"Device.WiFi.SSID.1{suffix}."]["Enable"]
                ap = client.aps[f"Device.WiFi.AccessPoint.2{suffix}."]
                ap.update(SSIDAdvertisementEnabled="?", WMMEnable=2)
                ap["Security"]["X_SDMC_Key"] = " •●*** "
                status = query_wifi_status(client, "session", band)
                self.assertEqual((status.enabled, status.hidden, status.wmm_enabled), (None, None, None))
                if band != "6G":
                    self.assertIsNone(status.dual_band_enabled)
                self.assertEqual(status.password, "")
                self.assertFalse(self._writes(client))

    def test_spaces_are_significant_for_wifi_names_and_keys(self):
        client = _FakeWifiClient()
        for band, index in (("2.4G", 1), ("5G", 2), ("6G", 3)):
            with self.subTest(band=band):
                client.ssids[f"Device.WiFi.SSID.1{index}."]["SSID"] = " Lab "
                client.aps[f"Device.WiFi.AccessPoint.2{index}."]["Security"]["X_SDMC_Key"] = " pass key "
                current = query_wifi_status(client, "session", band)
                self.assertEqual((current.ssid, current.password), (" Lab ", " pass key "))

    def test_partial_false_and_zero_never_write_unselected_defaults_or_peer(self):
        client = _FakeWifiClient()
        client.dual = "1,0"
        settings = DutWifiSettings(enabled=False, hidden=False, wmm_enabled=False, max_associations="0",
                                   dual_band_enabled=True, ssid="unused", security_mode="None")
        fields = frozenset({"enabled", "wmm_enabled", "hidden", "max_associations"})
        waits = []
        configure_wifi(client, "session", settings, write_fields=fields, sleep_fn=waits.append)
        self.assertEqual(waits, [60])
        self.assertEqual(self._writes(client), [
            {"addr": "Device.WiFi.SSID.11.", "obj_path": {"Enable": False}},
            {"addr": "Device.WiFi.AccessPoint.21.", "obj_path": {
                "MaxAllowedAssociations": "0", "SSIDAdvertisementEnabled": "1", "WMMEnable": "0"}},
        ])
        self.assertEqual(client.dual, "1,0")
        self.assertFalse(any("DualBand" in c[2] or "Mapping_5G" in c[2] for c in client.calls))
        del client.aps["Device.WiFi.AccessPoint.21."]["WMMEnable"]
        with self.assertRaisesRegex(UbusError, "wmm_enabled"):
            verify_wifi_config(client, "session", settings, write_fields=fields)

    def test_empty_selection_never_sets_or_waits_and_explicit_dual_false_only_changes_switch(self):
        client = _FakeWifiClient()
        client.dual = "1,1"
        waits = []
        settings = DutWifiSettings(dual_band_enabled=False)
        for fields in (frozenset(), frozenset({"ssid_index"}), frozenset({"password"})):
            with self.subTest(fields=fields), self.assertRaises(UbusError):
                configure_wifi(client, "session", settings, write_fields=fields, sleep_fn=waits.append)
        self.assertEqual(waits, [])
        self.assertFalse(client.calls)
        configure_wifi(client, "session", settings, write_fields=frozenset({"dual_band_enabled"}),
                       sleep_fn=waits.append)
        self.assertEqual(self._writes(client), [
            {"addr": "Device.WiFi.", "obj_path": {"X_SDMC_DualBandEnable": "0,1"}}])

    def test_missing_dual_vector_blocks_switch_but_not_a_channel_only_write(self):
        client = _FakeWifiClient()
        settings = DutWifiSettings(channel="6", dual_band_enabled=True)
        for missing in (None, "", "?,1", ",0"):
            client.dual = missing
            with self.subTest(dual=missing), self.assertRaisesRegex(UbusError, "双频合一"):
                apply_wifi_config(client, "session", settings, write_fields=frozenset({"dual_band_enabled"}))
        del client.aps["Device.WiFi.AccessPoint.21."]["Security"]
        client.radios["Device.WiFi.Radio.31."].pop("OperatingStandards")
        configure_wifi(client, "session", settings, write_fields=frozenset({"channel"}), sleep_fn=lambda _: None)
        self.assertEqual(self._writes(client), [
            {"addr": "Device.WiFi.Radio.31.", "obj_path": {"X_SDMC_ChannelEnabled": "6"}}])

    def test_partial_dual_writes_only_shared_and_selected_independent_radio_fields(self):
        client = _FakeWifiClient()
        expected = DutWifiSettings(dual_band_enabled=True, ssid="Lab_Both", transmit_power="100",
                                   peer_radio=DutWifiRadioSettings(band="5G", channel_bandwidth="80MHz"))
        fields = frozenset({"dual_band_enabled", "ssid", "transmit_power", "peer_channel_bandwidth"})
        configure_wifi(client, "session", expected, write_fields=fields, sleep_fn=lambda _: None)
        self.assertEqual(self._writes(client), [
            {"addr": "Device.WiFi.", "obj_path": {"X_SDMC_DualBandEnable": "1,0"}},
            {"addr": "Device.WiFi.SSID.11.", "obj_path": {"SSID": "Lab_Both"}},
            {"addr": "Device.WiFi.SSID.12.", "obj_path": {"SSID": "Lab_Both"}},
            {"addr": "Device.WiFi.Radio.31.", "obj_path": {"TransmitPower": "100"}},
            {"addr": "Device.WiFi.Radio.32.", "obj_path": {
                "OperatingChannelBandwidth": "80MHz", "TransmitPower": "100"}},
        ])
        client.radios["Device.WiFi.Radio.32."]["OperatingChannelBandwidth"] = "160MHz"
        with self.assertRaisesRegex(UbusError, "5G.*channel_bandwidth"):
            verify_wifi_config(client, "session", expected, write_fields=fields)

    def test_protocol_or_width_uses_current_counterpart_without_writing_it(self):
        for band, suffix, mode, width, invalid_width in (
            ("2.4G", 1, "b,g,n,ax", "40MHz", "80MHz"),
            ("5G", 2, "a,n,ac,ax", "80MHz", "320MHz"),
            ("6G", 3, "ax", "80MHz", "320MHz"),
        ):
            with self.subTest(band=band):
                client = _FakeWifiClient()
                expected = DutWifiSettings(band=band, operating_mode="ignored", channel_bandwidth=width)
                width_fields = frozenset({"channel_bandwidth"})
                with self.assertRaisesRegex(UbusError, "带宽"):
                    apply_wifi_config(client, "session", replace(expected, channel_bandwidth=invalid_width),
                                      write_fields=width_fields)
                configure_wifi(client, "session", expected, write_fields=width_fields, sleep_fn=lambda _: None)
                mode_only = replace(expected, operating_mode=mode, channel_bandwidth="ignored")
                configure_wifi(client, "session", mode_only, write_fields=frozenset({"operating_mode"}),
                               sleep_fn=lambda _: None)
                radio = f"Device.WiFi.Radio.3{suffix}."
                self.assertEqual(self._writes(client), [
                    {"addr": radio, "obj_path": {"OperatingChannelBandwidth": width}},
                    {"addr": radio, "obj_path": {"X_SDMC_OperatingStandards": mode}},
                ])
                client.radios[radio]["OperatingChannelBandwidth"] = invalid_width
                if band == "6G":
                    # 320 MHz 是 ax,be 的已上报组合，切换到 ax 时不能沿用。
                    client.radios[radio]["OperatingStandards"] = "ax,be"
                with self.assertRaisesRegex(UbusError, "带宽"):
                    apply_wifi_config(client, "session", mode_only, write_fields=frozenset({"operating_mode"}))

    def test_partial_security_uses_live_mode_and_never_replays_cleared_key(self):
        for band, suffix, secured, opened in (
            ("2.4G", 1, "WPA2-Personal", "None"), ("6G", 3, "WPA3-Personal", "OWE"),
        ):
            with self.subTest(band=band):
                client = _FakeWifiClient()
                ap = f"Device.WiFi.AccessPoint.2{suffix}."
                security = client.aps[ap]["Security"]
                security["X_SDMC_Key"] = "********"
                auth_only = frozenset({"security_mode"})
                key_only = frozenset({"password"})
                expected = DutWifiSettings(band=band, security_mode=secured)
                configure_wifi(client, "session", expected, write_fields=auth_only, sleep_fn=lambda _: None)
                key = replace(expected, password="new-key-123", security_mode="")
                configure_wifi(client, "session", key, write_fields=key_only, sleep_fn=lambda _: None)
                security["ModeEnabled"] = opened
                with self.assertRaisesRegex(UbusError, "密码"):
                    apply_wifi_config(client, "session", expected, write_fields=auth_only)
                with self.assertRaisesRegex(UbusError, "密码"):
                    apply_wifi_config(client, "session", key, write_fields=key_only)
                self.assertEqual(self._writes(client), [
                    {"addr": ap + "Security.", "obj_path": {"ModeEnabled": secured}},
                    {"addr": ap + "Security.", "obj_path": {"X_SDMC_Key": key.password}},
                ])

    def test_6g_ssid_only_ignores_unrelated_values_and_still_checks_mapping(self):
        client = _FakeWifiClient()
        del client.aps["Device.WiFi.AccessPoint.23."]["Security"]
        del client.radios["Device.WiFi.Radio.33."]["OperatingStandards"]
        expected = DutWifiSettings(band="6G", ssid="Lab_6G")
        fields = frozenset({"ssid"})
        configure_wifi(client, "session", expected, write_fields=fields, sleep_fn=lambda _: None)
        client.mapping_6g = "2,3,3"
        with self.assertRaisesRegex(UbusError, "频段冲突"):
            apply_wifi_config(client, "session", expected, write_fields=fields)
        self.assertEqual(self._writes(client), [
            {"addr": "Device.WiFi.SSID.13.", "obj_path": {"SSID": "Lab_6G"}}])

    def test_6g_query_resolves_selected_group_and_preserves_mode_width_pairs(self):
        client = _FakeWifiClient()
        client.mapping_6g = "1,1,1@3,3,3"
        client.dual = "1,1"
        status = query_wifi_status(client, "session", "6G", "2")
        self.assertEqual((status.band, status.ssid_index, status.ssid), ("6G", "2", "Old_6G"))
        self.assertEqual(status.supported_channels, ("5", "21", "37", "53"))
        self.assertEqual(status.supported_security_modes, ("WPA3-Personal", "OWE"))
        self.assertEqual(status.supported_modes, ("ax", "ax,be"))
        self.assertIn(("ax,be", "320MHz"), status.supported_mode_bandwidths)
        self.assertNotIn(("ax", "320MHz"), status.supported_mode_bandwidths)
        self.assertFalse(status.dual_band_enabled)
        self.assertIsNone(status.peer_radio)
        self.assertTrue(all(c[0] == "get" for c in client.calls))
        self.assertEqual([c[2] for c in client.calls], [
            "Device.WiFi.X_SDMC_Mapping_6G", "Device.WiFi.Radio.", "Device.WiFi.AccessPoint.",
            "Device.WiFi.SSID.", "Device.WiFi.SSID.13.", "Device.WiFi.AccessPoint.23.",
            "Device.WiFi.Radio.33.",
        ])

    def test_6g_discovery_keeps_mapping_order_and_slot_identity_without_extra_reads(self):
        client = _FakeWifiClient()
        client.mapping_6g = "3,11,13@3,13,15@3,14,16@3,12,14"
        template = client.aps["Device.WiFi.AccessPoint.23."]
        client.aps = {}
        for number in (13, 14, 15, 16):
            client.ssids[f"Device.WiFi.SSID.{number}."] = dict(
                X_SDMC_Instance=number, SSID=f"Network_{number}", Enable=number == 13,
                X_SDMC_MODE="guest" if number == 14 else "fronthaul",
                X_SDMC_isClubWifi="1" if number == 16 else "0", LowerLayers="Device.WiFi.Radio.33.",
            )
            client.aps[f"Device.WiFi.AccessPoint.{number - 2}."] = dict(
                template, X_SDMC_Instance=number - 2, SSIDReference=f"Device.WiFi.SSID.{number}.",
            )
        status = query_wifi_status(client, "session", "6G", "2")
        self.assertEqual(status.ssid, "Network_15")
        self.assertEqual([(s.index, s.radio, s.enabled, s.kind) for s in status.wifi_6g_info.slots], [
            ("1", "33", True, "普通网络"), ("2", "33", False, "普通网络"),
            ("3", "33", False, "Club WiFi"), ("4", "33", False, "访客网络"),
        ])
        self.assertEqual(len(client.calls), 7)
        self.assertEqual([c[2] for c in client.calls[-3:]], [
            "Device.WiFi.SSID.15.", "Device.WiFi.AccessPoint.13.", "Device.WiFi.Radio.33."])
        client.aps["Device.WiFi.AccessPoint.14."]["SSIDReference"] = "Device.WiFi.SSID.15."
        client.mapping_6g = "3,11,13@broken@3,14,16@3,12,14"
        status = query_wifi_status(client, "session", "6G")
        self.assertEqual([s.index for s in status.wifi_6g_info.slots], ["1", "4"])
        with self.assertRaisesRegex(UbusError, "SSIDReference"):
            query_wifi_status(client, "session", "6G", "3")
        self.assertFalse(self._writes(client))

    def test_6g_runtime_and_capability_data_are_read_only(self):
        client = _FakeWifiClient()
        radio = client.radios["Device.WiFi.Radio.33."]
        radio.update(X_SDMC_ChanBWMap='{"80MHz":["auto","05",21],"160MHz":["auto",5]}',
                     CurrentOperatingChannelBandwidth="80MHz", X_SDMC_ChannelsInfo={"Utilization": 0})
        ap = client.aps["Device.WiFi.AccessPoint.23."]
        ap["Status"] = "Up"
        ap["Security"]["EncryptionMode"] = "AES"
        status = query_wifi_status(client, "session", "6G")
        info = status.wifi_6g_info
        self.assertEqual((status.channel, status.channel_bandwidth), ("auto", "160MHz"))
        self.assertEqual((info.current_channel, info.current_bandwidth), ("5", "80MHz"))
        self.assertEqual((info.ap_status, info.encryption, info.utilization), ("Up", "AES", 0))
        self.assertEqual(info.bandwidth_channels, (("80MHz", ("auto", "5", "21")), ("160MHz", ("auto", "5"))))
        radio.update(Channel="auto", ChannelsInUse=21, X_SDMC_ChannelsInfo='{"Utilization":100}')
        actual = configure_wifi(client, "session", status, write_fields=frozenset({"channel"}), sleep_fn=lambda _: None)
        self.assertEqual((actual.wifi_6g_info.current_channel, actual.wifi_6g_info.utilization), ("21", 100))
        self.assertEqual(self._writes(client), [
            {"addr": "Device.WiFi.Radio.33.", "obj_path": {"X_SDMC_ChannelEnabled": "auto"}}])
        self.assertEqual(status, replace(status, wifi_6g_info=None))
        self.assertIsNone(query_wifi_status(client, "session", "5G").wifi_6g_info)

    def test_6g_standard_auto_flag_keeps_running_channel_out_of_configuration(self):
        client = _FakeWifiClient()
        radio = client.radios["Device.WiFi.Radio.33."]
        del radio["X_SDMC_ChannelEnabled"]
        radio.update(AutoChannelEnable=True, Channel=5)
        status = query_wifi_status(client, "session", "6G")
        self.assertEqual((status.channel, status.wifi_6g_info.current_channel), ("auto", "5"))
        radio.update(AutoChannelEnable="false")
        self.assertEqual(query_wifi_status(client, "session", "6G").channel, "5")
        radio.update(AutoChannelEnable="unknown")
        with self.assertRaisesRegex(UbusError, "Channel"):
            query_wifi_status(client, "session", "6G")
        self.assertFalse(self._writes(client))

    def test_6g_unknown_runtime_and_malformed_channel_map_never_invent_support(self):
        client = _FakeWifiClient()
        radio = client.radios["Device.WiFi.Radio.33."]
        radio.update(Channel=0, ChannelsInUse="5,21", X_SDMC_ChannelsInfo={"Utilization": 101})
        info = query_wifi_status(client, "session", "6G").wifi_6g_info
        self.assertIsNone(info.bandwidth_channels)
        self.assertIsNone(info.utilization)
        self.assertEqual((info.current_channel, info.current_bandwidth, info.ap_status, info.encryption),
                         ("", "", "", ""))
        for broken in (None, "?", {}, [], '{"80MHz":[5],"80MHz":[21]}', {"80MHz": "5,21"},
                       {"80MHz": [5, "05"]}, {"80MHz": [False, 5]}, {"80MHz": [5, 0]}):
            with self.subTest(table=broken):
                radio["X_SDMC_ChanBWMap"] = broken
                status = query_wifi_status(client, "session", "6G")
                self.assertEqual(status.wifi_6g_info.bandwidth_channels, ())
                with self.assertRaises(UbusError):
                    apply_wifi_config(client, "session", status, write_fields=frozenset({"channel"}))
        self.assertFalse(self._writes(client))
        apply_wifi_config(client, "session", replace(status, ssid="Name"), write_fields=frozenset({"ssid"}))
        self.assertEqual(self._writes(client), [{"addr": "Device.WiFi.SSID.13.", "obj_path": {"SSID": "Name"}}])

    def test_6g_partial_radio_change_rechecks_live_channel_width_and_missing_counterparts(self):
        client = _FakeWifiClient()
        radio = client.radios["Device.WiFi.Radio.33."]
        radio["X_SDMC_ChanBWMap"] = {"80MHz": ["auto", 5, 21], "160MHz": ["auto", 5, 21]}
        status = query_wifi_status(client, "session", "6G")
        radio["X_SDMC_ChanBWMap"]["160MHz"] = ["auto", 5]
        with self.assertRaisesRegex(UbusError, "信道"):
            apply_wifi_config(client, "session", replace(status, channel="21"), write_fields=frozenset({"channel"}))
        radio.update(X_SDMC_ChannelEnabled="53")
        with self.assertRaisesRegex(UbusError, "信道"):
            apply_wifi_config(client, "session", replace(status, channel_bandwidth="80MHz"),
                              write_fields=frozenset({"channel_bandwidth"}))
        del radio["OperatingChannelBandwidth"]
        with self.assertRaisesRegex(UbusError, "OperatingChannelBandwidth"):
            apply_wifi_config(client, "session", status, write_fields=frozenset({"channel"}))
        self.assertFalse(self._writes(client))

    def test_6g_map_only_in_radio_list_is_rechecked_without_extra_gets_or_global_cache(self):
        class ListOnlyClient(_FakeWifiClient):
            def bbfdm_get(self, session, path, optional=None):
                reply = super().bbfdm_get(session, path, optional)
                if path == "Device.WiFi.Radio.33.":
                    reply[1]["Radio"][0].pop("X_SDMC_ChanBWMap", None)
                return reply

        client = ListOnlyClient()
        radio = client.radios["Device.WiFi.Radio.33."]
        logs = []
        radio["X_SDMC_ChanBWMap"] = {"160MHz": ["auto", 5, 21]}
        status = query_wifi_status(client, "session", "6G", on_log=logs.append)
        self.assertEqual(status.wifi_6g_info.bandwidth_channels, (("160MHz", ("auto", "5", "21")),))
        radio["X_SDMC_ChanBWMap"] = {"160MHz": ["auto", 5]}
        with self.assertRaisesRegex(UbusError, "信道"):
            apply_wifi_config(client, "session", replace(status, channel="21"), write_fields=frozenset({"channel"}))
        self.assertEqual(len(client.calls), 14)
        self.assertFalse(self._writes(client))
        radio["X_SDMC_ChanBWMap"] = None
        query_wifi_status(client, "session", "6G", on_log=logs.append)
        del radio["X_SDMC_ChanBWMap"]
        old = query_wifi_status(client, "session", "6G", on_log=logs.append)
        self.assertIsNone(old.wifi_6g_info.bandwidth_channels)
        summaries = [line for line in logs if "带宽信道表" in line]
        self.assertEqual(len(summaries), 3)
        for line, result in zip(summaries, ("已解析 1 档", "格式异常", "未报告")):
            self.assertIn(result, line)
            self.assertNotIn(status.password, line)

    def test_6g_partial_readback_does_not_require_unwritten_radio_fields(self):
        client = _FakeWifiClient()
        status = query_wifi_status(client, "session", "6G")
        radio = client.radios["Device.WiFi.Radio.33."]
        del radio["OperatingChannelBandwidth"]
        del radio["OperatingStandards"]
        actual = verify_wifi_config(client, "session", status, write_fields=frozenset({"channel"}))
        self.assertEqual(actual.channel, "auto")
        self.assertFalse(self._writes(client))

    def test_6g_apply_and_readback_touch_only_mapped_6g_objects(self):
        client = _FakeWifiClient()
        client.dual = "1,0"
        status = query_wifi_status(client, "session", "6G")
        expected = replace(status, ssid="Lab_01_6G", password="new-password", channel="21",
                           operating_mode="ax,be", channel_bandwidth="320MHz", transmit_power="75",
                           hidden=True, max_associations="12", wmm_enabled=False)
        client.calls.clear()
        waits = []
        actual = configure_wifi(client, "session", expected, sleep_fn=waits.append)
        self.assertEqual(waits, [60])
        self.assertEqual(actual, expected)
        self.assertEqual(client.dual, "1,0")
        writes = [c for c in client.calls if c[0] == "call"]
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[0][4]["paths"], [{
            "addr": "Device.WiFi.Radio.33.",
            "obj_path": {"X_SDMC_OperatingStandards": "ax,be", "OperatingChannelBandwidth": "320MHz"},
        }])
        self.assertEqual([item["addr"] for item in writes[1][4]["paths"]], [
            "Device.WiFi.SSID.13.", "Device.WiFi.AccessPoint.23.",
            "Device.WiFi.AccessPoint.23.Security.", "Device.WiFi.Radio.33.",
        ])
        reads = [c[2] for c in client.calls if c[0] == "get"]
        self.assertEqual(reads.count("Device.WiFi.X_SDMC_Mapping_6G"), 3)
        self.assertFalse(any("DualBand" in path or "Mapping_2G" in path or "Mapping_5G" in path
                             for path in reads))

    def test_6g_missing_invalid_or_conflicting_mapping_never_sets(self):
        for mapping in ("", "3,3", "x,3,3", "0,3,3", "9,9,9", "2,2,2", "3,3,2", "3,2,3"):
            with self.subTest(mapping=mapping):
                client = _FakeWifiClient()
                expected = query_wifi_status(client, "session", "6G")
                client.mapping_6g = mapping
                with self.assertRaises(UbusError):
                    apply_wifi_config(client, "session", expected)
                self.assertFalse(any(c[0] == "call" for c in client.calls))

    def test_6g_refuses_bad_index_stale_caps_bad_mode_pair_or_peer(self):
        client = _FakeWifiClient()
        status = query_wifi_status(client, "session", "6G")
        for kwargs in ({"ssid_index": "2"}, {"ssid_index": "0"}, {"channel_bandwidth": "320MHz"},
                       {"dual_band_enabled": True}, {"peer_radio": DutWifiRadioSettings("5G")},
                       {"security_mode": "WPA2-Personal"}, {"password": "********"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(UbusError):
                apply_wifi_config(client, "session", replace(status, **kwargs))
        client.radios["Device.WiFi.Radio.33."]["X_SDMC_ChannelsSupported"] = "5,21"
        with self.assertRaisesRegex(UbusError, "信道"):
            apply_wifi_config(client, "session", replace(status, channel="53"))
        self.assertFalse(any(c[0] == "call" for c in client.calls))

    def test_stop_during_6g_precheck_prevents_set_and_wait(self):
        client = _FakeWifiClient()
        status = query_wifi_status(client, "session", "6G")
        client.calls.clear()
        waits = []
        with self.assertRaisesRegex(InterruptedError, "未下发"):
            configure_wifi(client, "session", status, sleep_fn=waits.append,
                           stop_requested=lambda: any(c[2] == "Device.WiFi.Radio.33." for c in client.calls))
        self.assertTrue(client.calls)
        self.assertTrue(all(c[0] == "get" for c in client.calls))
        self.assertEqual(waits, [])

    def test_6g_missing_capabilities_preserve_only_current_values(self):
        client = _FakeWifiClient()
        radio = client.radios["Device.WiFi.Radio.33."]
        for field in ("X_SDMC_ModeBWMap", "X_SDMC_ChannelsSupported", "TransmitPowerSupported"):
            del radio[field]
        del client.aps["Device.WiFi.AccessPoint.23."]["Security"]["ModesSupported"]
        status = query_wifi_status(client, "session", "6G")
        self.assertFalse(status.supported_mode_bandwidths)
        with self.assertRaises(UbusError):
            apply_wifi_config(client, "session", replace(status, channel="21"))
        self.assertFalse(any(c[0] == "call" for c in client.calls))
        apply_wifi_config(client, "session", replace(status, ssid="Lab_01_6G"))
        del radio["OperatingStandards"]
        with self.assertRaisesRegex(UbusError, "OperatingStandards"):
            verify_wifi_config(client, "session", status)

    def test_6g_masked_key_never_round_trips_and_owe_omits_the_key(self):
        client = _FakeWifiClient()
        client.aps["Device.WiFi.AccessPoint.23."]["Security"]["X_SDMC_Key"] = "********"
        status = query_wifi_status(client, "session", "6G")
        self.assertEqual(status.password, "")
        with self.assertRaisesRegex(UbusError, "掩码"):
            apply_wifi_config(client, "session", status)
        self.assertFalse(any(c[0] == "call" for c in client.calls))
        actual = configure_wifi(client, "session", replace(status, security_mode="OWE", password="stale-key"),
                                sleep_fn=lambda _: None)
        self.assertEqual(actual.password, "")
        payload = next(c[4] for c in client.calls if c[0] == "call")
        self.assertNotIn("X_SDMC_Key", str(payload))
        self.assertNotIn("stale-key", str(payload))

    def test_6g_verification_fails_on_changed_key_or_wrong_band(self):
        client = _FakeWifiClient()
        expected = query_wifi_status(client, "session", "6G")
        client.aps["Device.WiFi.AccessPoint.23."]["Security"]["X_SDMC_Key"] = "unexpected-key"
        with self.assertRaisesRegex(UbusError, "回读不一致") as raised:
            verify_wifi_config(client, "session", expected)
        self.assertNotIn("unexpected-key", str(raised.exception))
        self.assertNotIn(expected.password, str(raised.exception))
        client.radios["Device.WiFi.Radio.33."]["OperatingFrequencyBand"] = "5GHz"
        with self.assertRaisesRegex(UbusError, "频段冲突"):
            verify_wifi_config(client, "session", expected)
        self.assertFalse(any(c[0] == "call" for c in client.calls))

    def test_dual_queries_report_running_values_slots_and_private_peer_originals(self):
        client = _FakeWifiClient()
        two = client.radios["Device.WiFi.Radio.31."]
        five = client.radios["Device.WiFi.Radio.32."]
        two.update(Channel=8, CurrentOperatingChannelBandwidth="20MHz", X_SDMC_ChannelsInfo={"Utilization": 76})
        five.update(Channel=36, CurrentOperatingChannelBandwidth="160MHz",
                    X_SDMC_ChannelsInfo='{"Utilization": 34}', X_SDMC_ChanBWMap='{"160MHz":["auto",36]}')
        client.aps["Device.WiFi.AccessPoint.22."]["Status"] = "Up"
        client.aps["Device.WiFi.AccessPoint.22."]["Security"]["EncryptionMode"] = "AES"
        client.ssids["Device.WiFi.SSID.14."] = dict(
            X_SDMC_Instance=14, SSID="Guest", Enable=False, X_SDMC_MODE="guest", LowerLayers="Device.WiFi.Radio.31.")
        client.aps["Device.WiFi.AccessPoint.24."] = dict(
            X_SDMC_Instance=24, SSIDReference="Device.WiFi.SSID.14.")
        client.mapping_2g = "1,1,1@broken@1,4,4"
        status = query_wifi_status(client, "session", "2.4G")
        self.assertEqual((status.channel, status.channel_bandwidth), ("auto", "20/40MHz"))
        info = status.wifi_info
        self.assertEqual((info.current_channel, info.current_bandwidth, info.utilization), ("8", "20MHz", 76))
        self.assertEqual([(s.index, s.radio, s.enabled, s.kind) for s in info.slots], [
            ("1", "31", True, ""), ("3", "31", False, "访客网络")])
        peer = status.peer_radio
        self.assertEqual((peer.wifi_info.current_channel, peer.wifi_info.current_bandwidth,
                          peer.wifi_info.utilization), ("36", "160MHz", 34))
        self.assertEqual((peer.wifi_info.ap_status, peer.wifi_info.encryption), ("Up", "AES"))
        self.assertEqual(peer.wifi_info.bandwidth_channels, (("160MHz", ("auto", "36")),))
        self.assertEqual((peer.original.ssid, peer.original.security_mode), ("Old_5G", "WPA2-Personal"))
        self.assertFalse(hasattr(peer.original, "password"))
        self.assertEqual(status, replace(status, wifi_info=None, peer_radio=replace(peer, original=None, wifi_info=None)))
        self.assertEqual(len(client.calls), 16)
        self.assertFalse(self._writes(client))

    def test_single_band_can_use_an_extra_slot_but_never_swallows_broken_peer_mapping(self):
        client = _FakeWifiClient()
        client.mapping_2g = "1,1,1@1,1,1"
        status = query_wifi_status(client, "session", "2.4G", "2")
        self.assertIsNone(status.peer_radio)
        self.assertEqual([s.index for s in status.wifi_info.slots], ["1", "2"])
        with self.assertRaisesRegex(UbusError, "5G.*索引"):
            apply_wifi_config(client, "session", replace(status, dual_band_enabled=True),
                              write_fields=frozenset({"dual_band_enabled", "ssid"}))
        self.assertFalse(self._writes(client))
        configure_wifi(client, "session", replace(status, ssid="Single"), write_fields=frozenset({"ssid"}),
                       sleep_fn=lambda _: None)
        self.assertEqual(self._writes(client), [{"addr": "Device.WiFi.SSID.11.", "obj_path": {"SSID": "Single"}}])
        for malformed in ("", "broken", "2,2,2@broken", "2,2,2@1,2,2", "2,2,2@2,2,1"):
            client.mapping_5g = malformed
            with self.subTest(mapping=malformed), self.assertRaises(UbusError):
                query_wifi_status(client, "session", "2.4G", "2")

    def test_dual_auto_flag_prevents_accidentally_fixing_working_channel(self):
        for band, number, working in (("2.4G", 31, "1"), ("5G", 32, "36")):
            with self.subTest(band=band):
                client = _FakeWifiClient()
                path = f"Device.WiFi.Radio.{number}."
                radio = client.radios[path]
                del radio["X_SDMC_ChannelEnabled"]
                radio.update(AutoChannelEnable=True)
                status = query_wifi_status(client, "session", band)
                self.assertEqual((status.channel, status.wifi_info.current_channel), ("auto", working))
                apply_wifi_config(client, "session", status, write_fields=frozenset({"channel"}))
                self.assertEqual(self._writes(client), [{"addr": path, "obj_path": {"X_SDMC_ChannelEnabled": "auto"}}])
                radio.update(X_SDMC_ChannelEnabled=" ", AutoChannelEnable="false")
                self.assertEqual(query_wifi_status(client, "session", band).channel, working)
                radio.update(AutoChannelEnable="unknown")
                self.assertEqual(query_wifi_status(client, "session", band).channel, "")

    def test_5g_rechecks_channel_tables_and_retained_values_before_a_single_field_write(self):
        class ListedRadio(_FakeWifiClient):
            def bbfdm_get(self, session, path, optional=None):
                reply = super().bbfdm_get(session, path, optional)
                if path == "Device.WiFi.Radio.32.":
                    reply[1]["Radio"][0].pop("X_SDMC_ChanBWMap", None)
                return reply

        client = ListedRadio()
        radio = client.radios["Device.WiFi.Radio.32."]
        radio.update(X_SDMC_ChannelsSupported="auto,36,149,165", X_SDMC_ChanBWMap={
            "20MHz": ["auto", 36, 149, 165], "80MHz": ["auto", 36, 149], "160MHz": ["auto", 36, 149]})
        status = query_wifi_status(client, "session", "5G")
        radio["X_SDMC_ChanBWMap"]["160MHz"] = ["auto", 36]
        for channel, width in (("149", "160MHz"), ("165", "80MHz")):
            radio.update(X_SDMC_ChannelEnabled=channel, OperatingChannelBandwidth=width)
            for field in ("channel", "channel_bandwidth", "operating_mode"):
                with self.subTest(field=field, channel=channel), self.assertRaisesRegex(UbusError, "信道"):
                    apply_wifi_config(client, "session", replace(status, channel=channel, channel_bandwidth=width),
                                      write_fields=frozenset({field}))
        self.assertFalse(self._writes(client))
        apply_wifi_config(client, "session", replace(status, channel="36"), write_fields=frozenset({"channel"}))
        self.assertEqual(self._writes(client), [
            {"addr": "Device.WiFi.Radio.32.", "obj_path": {"X_SDMC_ChannelEnabled": "36"}}])

    def test_5g_bad_tables_block_radio_but_not_name_and_missing_table_keeps_legacy_behavior(self):
        for key, value in (("X_SDMC_ChanBWMap", None), ("X_SDMC_ChanBWMap", {"80MHz": [36]}),
                           ("X_SDMC_ModeBWMap", "?"), ("X_SDMC_ModeBWMap", {"list": [{}]})):
            with self.subTest(key=key, value=value):
                client = _FakeWifiClient()
                radio = client.radios["Device.WiFi.Radio.32."]
                expected = DutWifiSettings(band="5G", channel="36", ssid="OnlyName")
                old = radio.get(key)
                radio[key] = value
                with self.assertRaisesRegex(UbusError, "带宽"):
                    apply_wifi_config(client, "session", expected, write_fields=frozenset({"channel"}))
                apply_wifi_config(client, "session", expected, write_fields=frozenset({"ssid"}))
                if old is None:
                    del radio[key]
                else:
                    radio[key] = old
                apply_wifi_config(client, "session", expected, write_fields=frozenset({"channel"}))
                self.assertEqual([item["obj_path"] for item in self._writes(client)],
                                 [{"SSID": "OnlyName"}, {"X_SDMC_ChannelEnabled": "36"}])

    def test_bad_peer_blocks_whole_device_for_direct_full_and_selective_writes(self):
        client = _FakeWifiClient()
        client.radios["Device.WiFi.Radio.32."].update(
            X_SDMC_ChannelsSupported="auto,36,149", X_SDMC_ChanBWMap={"160MHz": ["auto", 36]})
        expected = DutWifiSettings(ssid="Merged", password="only-for-test", dual_band_enabled=True,
                                   peer_radio=DutWifiRadioSettings(band="5G", channel="149",
                                                                   channel_bandwidth="160MHz", operating_mode="a,n,ac,ax"))
        waits, logs = [], []
        for fields in (None, frozenset({"dual_band_enabled", "ssid", "peer_channel"})):
            with self.subTest(fields=fields), self.assertRaisesRegex(UbusError, "5G.*信道"):
                configure_wifi(client, "session", expected, write_fields=fields, sleep_fn=waits.append,
                               on_log=logs.append)
        with self.assertRaisesRegex(UbusError, "5G.*功率"):
            apply_wifi_config(client, "session", replace(expected, transmit_power="60"),
                              write_fields=frozenset({"dual_band_enabled", "transmit_power"}))
        self.assertTrue(any("5G" in line and "未下发" in line for line in logs))
        self.assertFalse(self._writes(client))
        self.assertEqual(waits, [])
        self.assertEqual(client.dual, "0,0")

    def test_owe_requires_both_aps_to_support_it_and_never_writes_a_key(self):
        client = _FakeWifiClient()
        client.aps["Device.WiFi.AccessPoint.21."]["Security"]["ModesSupported"] += ",OWE"
        expected = DutWifiSettings(dual_band_enabled=True, security_mode="OWE", password="do-not-send")
        fields = frozenset({"dual_band_enabled", "security_mode", "password"})
        with self.assertRaisesRegex(UbusError, "5G.*认证"):
            apply_wifi_config(client, "session", expected, write_fields=fields)
        self.assertFalse(self._writes(client))
        client.aps["Device.WiFi.AccessPoint.22."]["Security"]["ModesSupported"] += ",OWE"
        configure_wifi(client, "session", expected, write_fields=fields, sleep_fn=lambda _: None)
        self.assertEqual([item["obj_path"] for item in self._writes(client)], [
            {"X_SDMC_DualBandEnable": "1,0"}, {"ModeEnabled": "OWE"}, {"ModeEnabled": "OWE"}])
        with self.assertRaisesRegex(UbusError, "密码"):
            apply_wifi_config(client, "session", expected, write_fields=frozenset({"password"}))

    def test_dual_preflight_stop_and_unknown_full_switch_never_set_or_wait(self):
        client = _FakeWifiClient()
        expected = DutWifiSettings(ssid="Both", password="test-fake", dual_band_enabled=True,
                                   peer_radio=DutWifiRadioSettings(band="5G", operating_mode="a,n,ac,ax",
                                                                   channel_bandwidth="80MHz", channel="36"))
        waits = []
        with self.assertRaisesRegex(InterruptedError, "未下发"):
            configure_wifi(client, "session", expected, sleep_fn=waits.append,
                           stop_requested=lambda: any(c[2] == "Device.WiFi.Radio.32." for c in client.calls))
        client.dual = "?,0"
        with self.assertRaisesRegex(UbusError, "双频合一"):
            configure_wifi(client, "session", expected, sleep_fn=waits.append)
        self.assertFalse(self._writes(client))
        self.assertEqual(waits, [])

    def test_query_resolves_vendor_mapping_and_never_sets(self) -> None:
        client = _FakeWifiClient()
        logs: list[str] = []

        settings = query_wifi_status(
            client, "session", "2.4G", "1", on_log=logs.append
        )

        self.assertEqual(settings.ssid, "Old_2G")
        self.assertEqual(settings.channel, "auto")
        self.assertFalse(settings.dual_band_enabled)
        self.assertEqual(settings.supported_channels, ("1", "6", "11"))
        self.assertEqual(
            settings.supported_security_modes,
            ("None", "WPA2-Personal", "WPA3-Personal-Transition"),
        )
        self.assertEqual(
            settings.supported_transmit_powers, ("20", "40", "60", "80", "100")
        )
        self.assertIsNotNone(settings.peer_radio)
        self.assertEqual(settings.peer_radio.band, "5G")
        self.assertEqual(settings.peer_radio.supported_channels, ("36", "40", "44", "48"))
        self.assertEqual(
            resolve_wifi_paths(client, "session", "5G", "1"),
            {
                "radio": "Device.WiFi.Radio.32.",
                "access_point": "Device.WiFi.AccessPoint.22.",
                "ssid": "Device.WiFi.SSID.12.",
            },
        )
        self.assertFalse(any(call[0] == "call" for call in client.calls))
        self.assertFalse(any(call[2].endswith("Mapping_6G") for call in client.calls))
        self.assertTrue(any("Device.WiFi.X_SDMC_Mapping_2G" in line for line in logs))

    def test_5g_query_uses_its_own_radio_and_capability_lists(self) -> None:
        client = _FakeWifiClient()

        settings = query_wifi_status(client, "session", "5G", "1")

        self.assertEqual(settings.band, "5G")
        self.assertEqual(settings.ssid, "Old_5G")
        self.assertEqual(settings.channel, "auto")
        self.assertEqual(settings.supported_channels, ("36", "40", "44", "48"))
        self.assertEqual(
            settings.supported_bandwidths,
            ("20MHz", "40MHz", "80MHz", "160MHz"),
        )
        self.assertEqual(settings.supported_modes, ("a,n,ac,ax",))
        self.assertEqual(
            settings.supported_transmit_powers, ("25", "50", "75", "100")
        )

    def test_both_pages_keep_each_radios_mode_width_pairs_and_ap_security(self) -> None:
        client = _FakeWifiClient()
        client.radios["Device.WiFi.Radio.31."]["X_SDMC_ModeBWMap"] = {"list": [
            {"standard": "b,g,n", "bw": "20MHz"},
            {"standard": "b,g,n,ax", "bw": "20MHz,20/40MHz"},
        ]}
        client.aps["Device.WiFi.AccessPoint.22."]["Security"]["ModesSupported"] = (
            "WPA2-Personal,WPA3-Personal"
        )
        two = query_wifi_status(client, "session", "2.4G")
        five = query_wifi_status(client, "session", "5G")
        self.assertEqual(two.supported_mode_bandwidths, (
            ("b,g,n", "20MHz"), ("b,g,n,ax", "20MHz"), ("b,g,n,ax", "20/40MHz"),
        ))
        self.assertIn(("a,n,ac,ax", "160MHz"), five.supported_mode_bandwidths)
        self.assertEqual(five.supported_security_modes, ("WPA2-Personal", "WPA3-Personal"))
        self.assertNotEqual(two.supported_security_modes, five.supported_security_modes)
        for primary, other in ((two, five), (five, two)):
            self.assertFalse(primary.dual_band_enabled)
            self.assertEqual(primary.peer_radio.supported_mode_bandwidths, other.supported_mode_bandwidths)
            self.assertEqual(primary.peer_radio.supported_security_modes, other.supported_security_modes)
        self.assertTrue(all(call[0] == "get" for call in client.calls))

    def test_peer_missing_security_list_uses_only_observed_mode(self) -> None:
        client = _FakeWifiClient()
        security = client.aps["Device.WiFi.AccessPoint.21."]["Security"]
        del security["ModesSupported"]
        for mode, expected in (("WPA2-Personal", ("WPA2-Personal",)), ("None", ("None",)), ("", ())):
            with self.subTest(mode=mode):
                security["ModeEnabled"] = mode
                status = query_wifi_status(client, "session", "5G")
                self.assertEqual(status.peer_radio.supported_security_modes, expected)

    def test_missing_channel_or_authentication_is_not_auto_or_open(self) -> None:
        client = _FakeWifiClient()
        for band, radio_id, ap_id, channel in (("2.4G", 31, 21, "1"), ("5G", 32, 22, "36")):
            with self.subTest(band=band):
                radio = client.radios[f"Device.WiFi.Radio.{radio_id}."]
                radio["X_SDMC_ChannelEnabled"] = " "
                self.assertEqual(query_wifi_status(client, "session", band).channel, channel)
                del radio["X_SDMC_ChannelEnabled"], radio["Channel"]
                del client.aps[f"Device.WiFi.AccessPoint.{ap_id}."]["Security"]["ModeEnabled"]
                status = query_wifi_status(client, "session", band)
                self.assertEqual((status.channel, status.security_mode), ("", ""))
                self.assertIn("None", status.supported_security_modes)

    def test_query_retries_transient_radio_get_after_reconnect_delay(self) -> None:
        client = _TransientRadioListClient()
        logs: list[str] = []
        delays: list[float] = []

        settings = query_wifi_status(
            client,
            "session",
            "2.4G",
            "1",
            on_log=logs.append,
            sleep_fn=delays.append,
        )

        self.assertEqual(settings.ssid, "Old_2G")
        self.assertEqual(delays, [WIFI_GET_RETRY_DELAY_SECONDS])
        radio_list_gets = [
            call
            for call in client.calls
            if call[0] == "get" and call[2] == "Device.WiFi.Radio."
        ]
        self.assertEqual(len(radio_list_gets), 3)
        self.assertTrue(any("重建连接重试 1/1" in line for line in logs))

    def test_configure_dual_band_sets_independent_radios_and_common_power(self) -> None:
        client = _FakeWifiClient()
        client.radios["Device.WiFi.Radio.32."]["X_SDMC_TransmitPowerSupported"] = "25,50,60,75,100"
        settings = DutWifiSettings(
            band="2.4G",
            ssid_index="1",
            ssid="Merged_WiFi",
            password="merged-pass",
            channel="6",
            channel_bandwidth="40MHz",
            dual_band_enabled=True,
            enabled=True,
            hidden=True,
            security_mode="WPA2-Personal",
            operating_mode="b,g,n,ax",
            transmit_power="60",
            max_associations="20",
            wmm_enabled=False,
            peer_radio=DutWifiRadioSettings(
                band="5G",
                channel="44",
                channel_bandwidth="80MHz",
                operating_mode="a,n,ac,ax",
                transmit_power="60",
            ),
        )

        delays: list[float] = []
        actual = configure_wifi(
            client, "session", settings, sleep_fn=delays.append
        )

        self.assertEqual(actual.ssid, "Merged_WiFi")
        self.assertEqual(client.dual, "1,0")
        self.assertEqual(client.ssids["Device.WiFi.SSID.12."]["SSID"], "Merged_WiFi")
        self.assertEqual(
            client.aps["Device.WiFi.AccessPoint.22."]["Security"]["X_SDMC_Key"],
            "merged-pass",
        )
        self.assertEqual(client.radios["Device.WiFi.Radio.31."]["X_SDMC_ChannelEnabled"], "6")
        self.assertEqual(client.radios["Device.WiFi.Radio.32."]["X_SDMC_ChannelEnabled"], "44")
        self.assertEqual(
            client.radios["Device.WiFi.Radio.32."]["OperatingChannelBandwidth"],
            "80MHz",
        )
        self.assertEqual(client.radios["Device.WiFi.Radio.32."]["TransmitPower"], "60")
        self.assertIsNotNone(actual.peer_radio)
        self.assertEqual(actual.peer_radio.channel, "44")
        self.assertEqual(delays, [WIFI_APPLY_SETTLE_SECONDS])
        self.assertFalse(any(call[2].endswith("Mapping_6G") for call in client.calls))
        by_radio = {item["addr"]: item["obj_path"] for item in next(
            call[4]["paths"] for call in client.calls if call[0] == "call"
        )}
        self.assertEqual(by_radio, {
            "Device.WiFi.Radio.31.": {"X_SDMC_OperatingStandards": "b,g,n,ax", "OperatingChannelBandwidth": "40MHz"},
            "Device.WiFi.Radio.32.": {"X_SDMC_OperatingStandards": "a,n,ac,ax", "OperatingChannelBandwidth": "80MHz"},
        })
        self.assertIn(
            "Device.WiFi.AccessPoint.22.Security.",
            [item["addr"] for item in self._writes(client)],
        )

    def test_apply_and_verify_can_share_one_batch_settle_wait(self) -> None:
        client = _FakeWifiClient()
        settings = DutWifiSettings(
            band="2.4G",
            ssid="Batch_001",
            password="batch-pass",
            channel="6",
            channel_bandwidth="40MHz",
            security_mode="WPA2-Personal",
            operating_mode="b,g,n,ax",
        )
        delays: list[float] = []

        applied = apply_wifi_config(
            client,
            "session",
            settings,
            sleep_fn=delays.append,
        )

        self.assertIsNone(applied)
        self.assertEqual(delays, [])
        self.assertEqual(client.ssids["Device.WiFi.SSID.11."]["SSID"], "Batch_001")
        call_count_after_apply = sum(call[0] == "call" for call in client.calls)

        actual = verify_wifi_config(
            client,
            "session",
            settings,
            sleep_fn=delays.append,
        )

        self.assertEqual(actual.ssid, "Batch_001")
        self.assertEqual(delays, [])
        self.assertEqual(
            sum(call[0] == "call" for call in client.calls),
            call_count_after_apply,
        )

    def test_open_network_does_not_send_stale_password(self) -> None:
        client = _FakeWifiClient()
        settings = DutWifiSettings(
            band="5G",
            ssid="Open_WiFi",
            password="stale-password",
            channel_bandwidth="80MHz",
            security_mode="None",
            operating_mode="a,n,ac,ax",
        )

        configure_wifi(client, "session", settings, sleep_fn=lambda _seconds: None)

        security_items = [
            item for item in self._writes(client) if item["addr"].endswith("Security.")
        ]
        self.assertEqual(security_items[0]["obj_path"], {"ModeEnabled": "None"})

    def test_consecutive_configurations_each_wait_for_wifi_to_stabilize(self) -> None:
        client = _FakeWifiClient()
        settings = DutWifiSettings(
            band="2.4G",
            ssid="Repeat_WiFi",
            password="repeat-pass",
            channel="6",
            channel_bandwidth="40MHz",
            security_mode="WPA2-Personal",
            operating_mode="b,g,n,ax",
        )
        delays: list[float] = []

        first = configure_wifi(
            client, "session", settings, sleep_fn=delays.append
        )
        second = configure_wifi(
            client, "session", settings, sleep_fn=delays.append
        )

        self.assertEqual(first.ssid, "Repeat_WiFi")
        self.assertEqual(second.ssid, "Repeat_WiFi")
        self.assertEqual(
            delays, [WIFI_APPLY_SETTLE_SECONDS, WIFI_APPLY_SETTLE_SECONDS]
        )


if __name__ == "__main__":
    unittest.main()
