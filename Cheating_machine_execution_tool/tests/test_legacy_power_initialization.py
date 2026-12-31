"""正式测试初始化隔离验证；仅使用模拟串口和业务类，不连接设备。"""
from io import BytesIO
import queue
import sys
import tempfile
import threading
import types
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from test_legacy_power_test_service import _write_config_tree
from src.services import legacy_power_test_service as legacy
from src.services.property_consistency_run import PropertyRun
from src.models.property_consistency import defaults as property_defaults
from src.models.power_channel_mapping import PowerChannelBinding


class ImmediateEvent(threading.Event):
    def __init__(self):
        super().__init__()
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.is_set()


class SelectedPowerInitializationTests(unittest.TestCase):
    def run_worker(self, numbers, communication="telnet", *, initialize_power=True,
                   stop_after=None, fail_at=None, initially_stopped=False, wifi_cancel=False, shared_power=False,
                   serial_port="COM105", cycle_power=False, power_bindings=(), property_runner=None,
                   property_interval_seconds=None, property_log=None):
        event = ImmediateEvent()
        if initially_stopped:
            event.set()
        timeline, frames, workers = [], [], []
        messages = queue.Queue()

        class Serial:
            def __init__(self, *args, **kwargs):
                if shared_power:
                    timeline.append(('open', kwargs.get('port')) if power_bindings else ('open',))

            def is_open(self):
                return True

            def write(self, frame):
                frame = bytes(frame)
                timeline.append(("write", frame))
                if fail_at == len(frames) + 1:
                    raise OSError("simulated serial failure")
                frames.append(frame)
                if stop_after == len(frames):
                    event.set()
                return len(frame)

            def serial_close(self):
                timeline.append(("close",))

            close = serial_close

        class Worker:
            def __init__(self, serial, logger, *args, initialize_power=True):
                workers.append(self)
                self.serial = serial
                self.initialize_power = initialize_power
                self.dingtalk = SimpleNamespace(log=None)
                self.power_control = SimpleNamespace(
                    switch_status_list=[0] * 16, power_off=Mock(),
                    stopthreadevent=0, consumer=lambda: timeline.append(("consumer",)),
                )
                if initialize_power:
                    serial.write(bytes.fromhex("55 00 AD 00 00 AD"))

            def run_case(self, ip, channel, *args, **kwargs):
                timeline.append(("run", channel))
                if cycle_power:
                    self.serial.write(legacy.channel_power_frame(channel, True))
                    property_check = getattr(self, 'property_check', None)
                    if property_check:
                        property_check(channel, 1, property_log)
                    self.serial.write(legacy.channel_power_frame(channel, False))
                if wifi_cancel:
                    assert isinstance(self.wifi_scheduler, legacy.PowerTestWifiScheduler)
                    event.set()
                    return None
                return True

        modules = {}
        for name, attr, value in (
            ("common.serilal_client", "Serial", Serial),
            ("test_case.powe_on_off_telnet", "PowerOnOffTelnet", Worker),
            ("test_case.power_on_off_ssh", "PowerOnOffSsh", Worker),
        ):
            module = types.ModuleType(name)
            setattr(module, attr, value)
            modules[name] = module
        with tempfile.TemporaryDirectory() as temporary:
            config_root = _write_config_tree(Path(temporary), serial_port=serial_port)
            if property_interval_seconds is not None:
                config_path = config_root / "config" / "config.ini"
                config_path.write_text(
                    config_path.read_text(encoding="utf-8")
                    + "\n[other_config]\ncommand_fail_retry_interval_time = "
                    + str(property_interval_seconds)
                    + "\n",
                    encoding="utf-8",
                )
            request = replace(legacy.prepare_legacy_power_test_request(
                config_root,
                tuple(legacy.LegacyPowerChannel(n, f"192.168.1.{100 + n}") for n in numbers),
            ), communication_method=communication, connect_wifi_enable=False, shared_power=shared_power,
                power_bindings=power_bindings, property_source='fixture-scope' if property_runner else None)
            from src.core.power_supply import ProgrammablePowerSupply
            with patch.dict(sys.modules, modules), patch.object(sys, "path", list(sys.path)), \
                    patch('src.core.power_supply.ProgrammablePowerSupply', partial(ProgrammablePowerSupply, serial_factory=Serial)), \
                    patch.object(legacy.os, "chdir"), \
                    patch.object(legacy, "_install_headless_legacy_stubs"), \
                    patch.object(legacy, "_connect_legacy_log_signals"), \
                    patch.object(PropertyRun, 'open', return_value=property_runner), \
                    patch.object(legacy, "_install_legacy_result_log_forwarder", return_value=lambda: None):
                legacy._legacy_start_all_worker(request, messages, event, initialize_power=initialize_power)
        output = list(messages.queue)
        self.assertNotIn(bytes.fromhex("55 00 AD 00 00 AD"), frames)
        self.assertFalse(workers[0].initialize_power)
        workers[0].power_control.power_off.assert_not_called()
        self.assertEqual(workers[0].power_control.switch_status_list, [0] * 16)
        if not shared_power:
            self.assertEqual(timeline[-1], ("close",))
        return frames, timeline, output, event

    @patch.object(legacy.time, 'time', new=lambda: 1700000000.0)
    def test_property_check_is_injected_with_project_retries_and_global_interval(self):
        for communication in ('telnet', 'ssh'):
            with self.subTest(communication=communication):
                collector = Mock()
                collector.settings = property_defaults()
                def check_cycle(_channel, _cycle, *, retry_times, retry_interval, write_detail):
                    write_detail('[属性一致性] 通道5 第1轮 · LAN MAC · 结果=一致 (PASS)')
                    return True
                collector.check_cycle.side_effect = check_cycle
                self.assertEqual(collector.settings['retry_count'], 5)
                basic_frames, basic_timeline, basic_output, basic_event = self.run_worker((5,), communication,
                                                                                          cycle_power=True)
                with BytesIO() as property_log:
                    frames, timeline, output, event = self.run_worker((5,), communication, cycle_power=True,
                        property_runner=collector, property_interval_seconds=17, property_log=property_log)
                    self.assertEqual(property_log.getvalue().decode('utf-8'),
                                     '[属性一致性] 通道5 第1轮 · LAN MAC · 结果=一致 (PASS)\n')
                lifecycle = [row['active'] for row in output if row['type'] == 'property_lifecycle']
                output = [row for row in output if row['type'] != 'property_lifecycle']
                self.assertEqual((frames, timeline, output, event.waits),
                                 (basic_frames, basic_timeline, basic_output, basic_event.waits))
                self.assertEqual(lifecycle, [True, False], output)
                collector.check_cycle.assert_called_once_with(5, 1, retry_times=5, retry_interval=17, write_detail=ANY)
                collector.cancel.assert_called_once()
                collector.close.assert_called_once()

    def test_shared_power_worker_closes_each_selected_frame_before_next_channel(self):
        for communication in ('telnet', 'ssh'):
            with self.subTest(communication=communication):
                frames, timeline, messages, _ = self.run_worker((5, 6), communication, shared_power=True,
                                                               serial_port='COM99423')
                self.assertEqual(timeline[:6], [('open',), ('write', frames[0]), ('close',),
                                                ('open',), ('write', frames[1]), ('close',)])
                self.assertTrue(messages[-1]['ok'])

    def test_independent_mapping_routes_initialization_and_cycles_in_both_engines(self):
        bindings = (PowerChannelBinding(5, 'COM99423', 2), PowerChannelBinding(6, 'COM99424', 4))
        for communication in ('telnet', 'ssh'):
            with self.subTest(communication=communication):
                frames, timeline, messages, event = self.run_worker((5, 6), communication,
                    shared_power=True, cycle_power=True, power_bindings=bindings)
                self.assertEqual(timeline[:6], [
                    ('open', 'COM99423'), ('write', legacy.channel_power_frame(2, False)), ('close',),
                    ('open', 'COM99424'), ('write', legacy.channel_power_frame(4, False)), ('close',)])
                self.assertCountEqual([item[1] for item in timeline if item[0] == 'run'], [5, 6])
                self.assertCountEqual([item[1] for item in timeline if item[0] == 'open'],
                                      ['COM99423'] * 3 + ['COM99424'] * 3)
                self.assertCountEqual(frames, [legacy.channel_power_frame(2, False)] * 2 +
                    [legacy.channel_power_frame(4, False)] * 2 +
                    [legacy.channel_power_frame(2, True), legacy.channel_power_frame(4, True)])
                self.assertEqual(event.waits.count(0.5), 2)
                stages = [item['message'] for item in messages if item['type'] == 'stage']
                self.assertIn('下发程控电源指令：项目 CH05：COM99423，CH2，上电', stages)
                self.assertIn('下发程控电源指令：项目 CH06：COM99424，CH4，下电', stages)
                self.assertTrue(messages[-1]['ok'])

    def test_independent_mapping_stop_and_failure_do_not_dispatch_next_target(self):
        bindings = (PowerChannelBinding(5, 'COM99423', 2), PowerChannelBinding(6, 'COM99424', 4))
        for options in ({'stop_after': 1}, {'fail_at': 1}):
            with self.subTest(options=options):
                frames, timeline, messages, _ = self.run_worker((5, 6), shared_power=True,
                    power_bindings=bindings, **options)
                self.assertEqual([item for item in timeline if item[0] == 'open'], [('open', 'COM99423')])
                self.assertFalse(any(item[0] == 'run' for item in timeline))
                self.assertFalse(messages[-1]['ok'])
                if 'fail_at' in options:
                    self.assertEqual(frames, [])
                    self.assertTrue(any('项目 CH05：COM99423，CH2，下电' in item.get('message', '')
                                        for item in messages if item.get('level') == 'error'))

    def test_cycle_power_logs_actual_com_channel_and_action_in_both_serial_modes(self):
        for communication in ('telnet', 'ssh'):
            for shared in (False, True):
                with self.subTest(communication=communication, shared=shared):
                    frames, _, messages, _ = self.run_worker((2,), communication, shared_power=shared,
                                                               serial_port='COM99423', cycle_power=True)
                    self.assertEqual(frames, [bytes.fromhex(frame) for frame in (
                        '55 01 A1 00 02 A2', '55 01 A0 00 02 A3', '55 01 A1 00 02 A2')])
                    stages = [item['message'] for item in messages if item['type'] == 'stage']
                    targets = ['COM99423，CH2，下电', 'COM99423，CH2，上电', 'COM99423，CH2，下电']
                    self.assertEqual([line for line in stages if line.startswith('下发程控电源指令：')],
                                     ['下发程控电源指令：' + target for target in targets])
                    self.assertFalse(any(line.startswith(('准备程控电源指令：', '已打开程控电源串口：',
                                                         '已关闭程控电源串口：')) for line in stages))
                    self.assertFalse(any('55 01' in line for line in stages))
                    self.assertTrue(messages[-1]['ok'])

    def test_shared_power_write_failure_does_not_report_successful_dispatch(self):
        frames, _, messages, _ = self.run_worker((2,), shared_power=True, fail_at=1,
                                                   serial_port='COM99423')
        self.assertEqual(frames, [])
        stages = [item['message'] for item in messages if item['type'] == 'stage']
        self.assertFalse(any(line.startswith(('准备程控电源指令：', '已打开程控电源串口：',
                                             '已关闭程控电源串口：', '下发程控电源指令：')) for line in stages))
        errors = [item['message'] for item in messages if item.get('level') == 'error']
        self.assertTrue(any('程控电源操作异常：COM99423，CH2，下电' in line
                            and 'simulated serial failure' in line for line in errors))
        self.assertFalse(messages[-1]['ok'])
        self.assertIn('simulated serial failure', messages[-1]['detail'])

    def test_telnet_and_ssh_send_only_selected_frames_before_starting_threads(self):
        # 独立协议期望覆盖非连续通道、首尾通道及调用顺序。
        expected = {
            1: bytes.fromhex("55 01 A1 00 01 A1"),
            5: bytes.fromhex("55 01 A1 00 05 A5"),
            6: bytes.fromhex("55 01 A1 00 06 A6"),
            16: bytes.fromhex("55 01 A1 00 10 B0"),
        }
        for communication in ("telnet", "ssh"):
            for numbers in ((5,), (5, 6), (16, 1)):
                with self.subTest(communication=communication, numbers=numbers):
                    frames, timeline, messages, event = self.run_worker(numbers, communication)
                    self.assertEqual(frames, [expected[n] for n in numbers])
                    self.assertEqual(timeline[:len(numbers)], [("write", frame) for frame in frames])
                    self.assertCountEqual([item[1] for item in timeline if item[0] == "run"], numbers)
                    self.assertEqual(event.waits.count(0.5), len(numbers))
                    self.assertTrue(messages[-1]["ok"])
                    text = "\n".join(item.get("message", "") for item in messages)
                    self.assertIn(f"初始化仅断电已勾选通道：{list(numbers)}", text)
                    for number in numbers:
                        self.assertIn(f"下发程控电源指令：COM105，CH{number}，下电", text)
                    self.assertIn("未回读电源状态", text)
                    self.assertIn("全部下发完成", text)

    def test_wifi_cancel_has_separate_result_and_ready_messages(self):
        _, _, messages, _ = self.run_worker((5,), wifi_cancel=True)
        for kind in ('channel_result', 'channel_ready'):
            message = next(item for item in messages if item['type'] == kind)
            self.assertTrue(message['cancelled'])
            self.assertFalse(message['ok'])
        self.assertIn('用户已停止', messages[-1]['detail'])

    def test_duplicate_selected_channels_are_initialized_once_in_request_order(self):
        frames, _, _, event = self.run_worker((6, 5, 6))
        self.assertEqual(frames, [bytes.fromhex("55 01 A1 00 06 A6"),
                                  bytes.fromhex("55 01 A1 00 05 A5")])
        self.assertEqual(event.waits.count(0.5), 2)

    def test_stop_during_initialization_prevents_remaining_frames_and_all_threads(self):
        for count in (1, 2):
            with self.subTest(stop_after=count):
                frames, timeline, messages, _ = self.run_worker((5, 6), stop_after=count)
                self.assertEqual(len(frames), count)
                self.assertFalse(any(item[0] in ("run", "consumer") for item in timeline))
                self.assertFalse(messages[-1]["ok"])
                self.assertIn("已停止初始化断电", messages[-1]["detail"])

    def test_stop_before_initialization_sends_no_frames_and_starts_no_threads(self):
        frames, timeline, messages, _ = self.run_worker((5, 6), initially_stopped=True)
        self.assertEqual(frames, [])
        self.assertEqual(timeline, [("close",)])
        self.assertFalse(messages[-1]["ok"])

    def test_serial_failure_stops_initialization_and_reports_channel_without_repower(self):
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at):
                frames, timeline, messages, _ = self.run_worker((5, 6, 16), fail_at=fail_at)
                self.assertEqual(len(frames), fail_at - 1)
                self.assertEqual(sum(item[0] == "write" for item in timeline), fail_at)
                self.assertFalse(any(item[0] in ("run", "consumer") for item in timeline))
                self.assertFalse(messages[-1]["ok"])
                self.assertIn(f"通道 {4 + fail_at} 断电指令下发失败", messages[-1]["detail"])
                self.assertIn("simulated serial failure", messages[-1]["detail"])

    def test_resume_skips_initialization_for_telnet_and_ssh(self):
        for communication in ("telnet", "ssh"):
            with self.subTest(communication=communication):
                frames, timeline, messages, event = self.run_worker(
                    (5,), communication, initialize_power=False,
                )
                self.assertEqual(frames, [])
                self.assertIn(("run", 5), timeline)
                self.assertNotIn(0.5, event.waits)
                self.assertTrue(messages[-1]["ok"])
                self.assertTrue(any("跳过初始化断电" in item.get("message", "") for item in messages))


if __name__ == "__main__":
    unittest.main()
