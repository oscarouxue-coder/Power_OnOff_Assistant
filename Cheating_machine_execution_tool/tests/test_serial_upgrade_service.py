import os
import sys
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from line_check_assistant.network_ops import CommandResult
from src.core.power_supply import POWER_CYCLE_OFF_DELAY_SECONDS, POWER_CYCLE_ON_DELAY_SECONDS
from src.models import FullPackageUpgradeRequest
from src.models.upgrade_stop import UpgradeStopped
from src.services.upgrade_stop_service import UpgradeStopControl
from src.services.serial_upgrade_service import (
    BOOT_PASSWORD,
    BOOT_USERNAME,
    TRANSFER_TFTP_COMMAND,
    TRANSFER_TFTP_PUT,
    UPGRADE_POWER_OFF_DELAY_SECONDS,
    UPGRADE_POWER_ON_DELAY_SECONDS,
    SerialUpgradeController,
    UpgradePowerCycleCoordinator,
    prepare_tftp_network,
    run_parallel_tftp_command_upgrades,
    run_parallel_tftp_put_upgrades,
    run_single_full_package_upgrade,
)


class FakeSession:
    def __init__(self, any_results=(), peek_text="", tftp_replies=(b"done write",)):
        self.any_results = list(any_results)
        self.tftp_replies = iter(tftp_replies)
        self.rx = bytearray()
        self.writes = []
        self.peek_text = peek_text
        self.peek_calls = 0

    def cursor(self):
        return len(self.rx)

    def write(self, data, sensitive=False):
        self.writes.append((data, sensitive))

    def send_line(self, text, sensitive=False):
        self.writes.append((text.encode("utf-8") + b"\r", sensitive))
        if text.startswith("tftp "):
            self.rx.extend(next(self.tftp_replies))

    def read_rx_chunk(self, cursor, timeout):
        return bytes(self.rx[cursor:])

    def wait_for_any(self, _markers, _timeout, _cursor):
        return self.any_results.pop(0) if self.any_results else None

    def peek_since(self, _cursor):
        self.peek_calls += 1
        return self.peek_text


class FakeSessionManager:
    def __init__(self, session):
        self.session = session
        self.released = []
        self.acquired = []

    def acquire_control(self, _owner, _settings, _log_path):
        self.acquired.append(_settings)
        return self.session

    def release(self, owner, port):
        self.released.append((owner, port))


class BufferedBootSession(FakeSession):
    """保留真实接收游标和标记匹配语义，不连接串口。"""

    def __init__(self, history=""):
        super().__init__()
        self.history = history
        self.on_write = lambda _data: None
        self.after_peek = lambda: None

    def cursor(self):
        return len(self.history)

    def peek_since(self, cursor):
        text = self.history[cursor:]
        self.after_peek()
        return text

    def write(self, data, sensitive=False):
        super().write(data, sensitive)
        self.on_write(data)

    def wait_for_any(self, markers, timeout, cursor):
        return next((marker for marker in markers if marker in self.history[cursor:].lower()), None)


class TftpPutBootPromptTests(unittest.TestCase):
    """旧兼容入口的回归；实际业务分发由 SharedBootLoginTests 验证。"""
    def setUp(self):
        self.now = 0.0
        self.sleeps = []
        self.session = BufferedBootSession()
        self.on_sleep = lambda _seconds: None
        self.controller = SerialUpgradeController(
            self.session, sleep_fn=self.sleep, monotonic_fn=lambda: self.now,
        )
        self.controller._begin_tftp_put_boot_observation()

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        self.on_sleep(seconds)

    def test_each_probe_waits_half_second_and_username_stops_probing(self):
        def receive(_seconds):
            self.assertEqual(self.session.writes, [(b"\r", False)] * len(self.sleeps))
            if len(self.sleeps) == 2:
                self.session.history += "UserName: "
        self.on_sleep = receive

        result = self.controller.wait_for_tftp_put_boot_username(2)

        self.assertTrue(result.ok)
        self.assertIn("已停止循环回车", result.message)
        self.assertEqual(self.sleeps, [0.5, 0.5])
        self.assertEqual(self.session.writes, [(b"\r", False)] * 2)

    def test_prompt_received_during_power_wait_needs_no_probe(self):
        for prompt in ("UserName:", "User Name:"):
            with self.subTest(prompt=prompt):
                self.session.history = prompt
                result = self.controller.wait_for_tftp_put_boot_username(1)
                self.assertTrue(result.ok)
        self.assertEqual(self.session.writes, [])
        self.assertEqual(self.sleeps, [])

    def test_old_history_does_not_trigger_login(self):
        self.session.history = "UserName: Password: "
        self.controller = SerialUpgradeController(
            self.session, sleep_fn=self.sleep, monotonic_fn=lambda: self.now,
        )
        self.controller._begin_tftp_put_boot_observation()
        self.on_sleep = lambda _seconds: setattr(self.session, "history", self.session.history + "UserName:")

        self.assertTrue(self.controller.wait_for_tftp_put_boot_username(1).ok)
        self.assertEqual(self.session.writes, [(b"\r", False)])

    def test_split_case_insensitive_prompt_is_accumulated_during_half_second(self):
        def receive(_seconds):
            for chunk in ("Us", "Er N", "aMe", ": "):
                self.session.history += chunk
        self.on_sleep = receive

        self.assertTrue(self.controller.wait_for_tftp_put_boot_username(1).ok)
        self.assertEqual(self.session.writes, [(b"\r", False)])

    def test_prompt_arriving_between_iterations_prevents_another_enter(self):
        def receive_after_check():
            if self.sleeps:
                self.session.history += "UserName:"
                self.session.after_peek = lambda: None
        self.session.after_peek = receive_after_check

        self.assertTrue(self.controller.wait_for_tftp_put_boot_username(2).ok)
        self.assertEqual(self.session.writes, [(b"\r", False)])
        self.assertEqual(self.sleeps, [0.5])

    def test_password_before_username_submission_rejects_stale_username(self):
        for prompts in ("UserName: Password: ", "Passvord: "):
            with self.subTest(prompts=prompts):
                self.session.history = prompts
                result = self.controller.wait_for_tftp_put_boot_username(1)
                self.assertFalse(result.ok)
                self.assertIn("提示符错位", result.message)
        self.assertEqual(self.session.writes, [])

    def test_username_followed_by_password_in_one_receive_window_stops(self):
        self.on_sleep = lambda _seconds: setattr(self.session, "history", "UserName: Password:")

        result = self.controller.wait_for_tftp_put_boot_username(1)

        self.assertFalse(result.ok)
        self.assertIn("提示符错位", result.message)
        self.assertEqual(self.session.writes, [(b"\r", False)])

    def test_new_username_after_old_password_is_current_stage(self):
        self.session.history = "UserName: Password: User Name: "
        self.assertTrue(self.controller.wait_for_tftp_put_boot_username(1).ok)
        self.assertEqual(self.session.writes, [])

    def test_password_arriving_during_handoff_blocks_credentials(self):
        self.session.history = "UserName: "
        self.assertTrue(self.controller.wait_for_tftp_put_boot_username(1).ok)
        self.session.history += "Password: "

        result = self.controller.login_tftp_put_boot_after_username()

        self.assertFalse(result.ok)
        self.assertIn("提示符错位", result.message)
        self.assertEqual(self.session.writes, [])

    def test_immediate_password_and_shell_responses_keep_pre_write_cursors(self):
        self.session.history = "UserName: "
        def respond(data):
            if data == (BOOT_USERNAME + "\r").encode():
                self.session.history += "Password: "
            elif data == (BOOT_PASSWORD + "\r").encode():
                self.session.history += "ECNT> "
        self.session.on_write = respond
        self.assertTrue(self.controller.wait_for_tftp_put_boot_username(1).ok)

        self.assertTrue(self.controller.login_tftp_put_boot_after_username().ok)
        self.assertEqual(self.session.writes, [
            ((BOOT_USERNAME + "\r").encode(), False),
            ((BOOT_PASSWORD + "\r").encode(), True),
        ])

    def test_existing_login_retry_uses_new_username_stage(self):
        self.session.history = "UserName: "
        password_count = 0
        def respond(data):
            nonlocal password_count
            if data == (BOOT_USERNAME + "\r").encode():
                self.session.history += "Password: "
            elif data == (BOOT_PASSWORD + "\r").encode():
                password_count += 1
                self.session.history += "UserName: " if password_count == 1 else "ECNT> "
        self.session.on_write = respond
        self.assertTrue(self.controller.wait_for_tftp_put_boot_username(1).ok)

        self.assertTrue(self.controller.login_tftp_put_boot_after_username().ok)
        self.assertEqual(password_count, 2)
        self.assertNotIn((b"\r", False), self.session.writes)

    def test_timeout_clips_last_wait_and_stops_probing(self):
        result = self.controller.wait_for_tftp_put_boot_username(0.75)
        self.assertFalse(result.ok)
        self.assertIn("超时", result.message)
        self.assertEqual(self.sleeps, [0.5, 0.25])
        self.assertEqual(self.session.writes, [(b"\r", False)] * 2)

    def test_cancel_during_half_second_stops_before_login(self):
        self.on_sleep = lambda _seconds: self.controller.cancel()
        result = self.controller.wait_for_tftp_put_boot_username(1)
        self.assertFalse(result.ok)
        self.assertIn("取消", result.message)
        self.assertEqual(self.session.writes, [(b"\r", False)])

    def test_business_stop_interrupts_half_second_without_more_writes(self):
        control = UpgradeStopControl()
        self.controller = SerialUpgradeController(
            self.session, sleep_fn=self.sleep, monotonic_fn=lambda: self.now, stop_control=control,
        )
        self.on_sleep = lambda _seconds: control.request_stop()
        with self.assertRaises(UpgradeStopped):
            self.controller.wait_for_tftp_put_boot_username(1)
        self.assertEqual(self.session.writes, [(b"\r", False)])

    def test_cancel_during_handoff_blocks_credentials(self):
        self.session.history = "UserName: "
        self.assertTrue(self.controller.wait_for_tftp_put_boot_username(1).ok)
        self.controller.cancel()
        result = self.controller.login_tftp_put_boot_after_username()
        self.assertFalse(result.ok)
        self.assertIn("取消", result.message)
        self.assertEqual(self.session.writes, [])


class SharedBootLoginTests(unittest.TestCase):
    transfers = (TRANSFER_TFTP_COMMAND, TRANSFER_TFTP_PUT, "web打开网关")

    def run_flow(self, transfer, responses, *, stop=False, power_ok=True, peek_text=""):
        prefix = "src.services.serial_upgrade_service."
        events = []
        messages = []
        control = UpgradeStopControl()
        power_done = threading.Event()

        class RecordingSession(FakeSession):
            def write(inner, data, sensitive=False):
                self.assertTrue(power_done.is_set(), "登录不得早于电源动作完成")
                events.append(("write", data, sensitive))
                super(RecordingSession, inner).write(data, sensitive)

            def wait_for_any(inner, markers, timeout, cursor):
                events.append(("wait", tuple(markers), timeout, cursor))
                # StopAwareSerialSession 会把稳定观察拆成多次短等待；
                # 用户名尚未提交时，不能提前消费模拟的后续密码提示。
                if stop and tuple(markers) == ("passvord:", "password:") and (BOOT_USERNAME.encode(), False) not in inner.writes:
                    if inner.any_results and inner.any_results[0] is None:
                        inner.any_results.pop(0)
                    return None
                return super(RecordingSession, inner).wait_for_any(markers, timeout, cursor)

        session = RecordingSession(any_results=responses, peek_text=peek_text)
        manager = FakeSessionManager(session)
        request = FullPackageUpgradeRequest(
            "vlan101", "VLAN101", "192.168.1.101", Path("firmware.bin"),
            "COM106", "root", "test", transfer_method=transfer, power_channel=1,
        )
        shared_login = SerialUpgradeController.wait_for_boot_login

        def power(**kwargs):
            self.assertEqual(session.writes, [])
            self.assertEqual(kwargs["off_delay_seconds"], 1.0)
            self.assertEqual(kwargs["on_delay_seconds"], 1.0)
            power_done.set()
            return CommandResult(power_ok, "simulated power")

        def login(controller, ready, *args, **kwargs):
            if transfer != TRANSFER_TFTP_COMMAND:
                self.assertTrue(ready.is_set())
                self.assertTrue(power_done.is_set())
            return shared_login(controller, ready, *args, **kwargs)

        def sleep(seconds):
            events.append(("sleep", seconds))
            if stop:
                control.request_stop()

        # 保留真实业务等待/重试逻辑，只将测试时钟限制为有限次循环。
        clock_calls = 0
        def clock():
            nonlocal clock_calls
            clock_calls += 1
            return clock_calls * 0.05 if clock_calls < 200 else 1000.0

        with ExitStack() as stack:
            stack.enter_context(patch(prefix + "time.monotonic", side_effect=clock))
            stack.enter_context(patch(prefix + "_power_cycle_current_channel", side_effect=power))
            common = stack.enter_context(patch.object(SerialUpgradeController, "wait_for_boot_login", autospec=True, side_effect=login))
            legacy_wait = stack.enter_context(patch.object(SerialUpgradeController, "wait_for_tftp_put_boot_username"))
            legacy_login = stack.enter_context(patch.object(SerialUpgradeController, "login_tftp_put_boot_after_username"))
            stack.enter_context(patch.object(SerialUpgradeController, "_begin_tftp_put_boot_observation", side_effect=AssertionError("旧观察入口不应调用")))
            stack.enter_context(patch(prefix + "prepare_tftp_network", return_value=CommandResult(True, "network")))
            stack.enter_context(patch(prefix + "TftpServerHandle"))
            stack.enter_context(patch.object(SerialUpgradeController, "send_tftp_command_and_wait", return_value=CommandResult(True, "done write")))
            stack.enter_context(patch.object(SerialUpgradeController, "monitor_post_tftp", return_value=True))
            upload = stack.enter_context(patch(prefix + "upload_firmware"))
            web = stack.enter_context(patch(prefix + "start_gateway_upgrade"))
            result = run_single_full_package_upgrade(
                request, manager, on_output=messages.append, sleep_fn=sleep,
                **({"stop_control": control} if stop else {}),
            )
            self.assertEqual(common.call_count, int(power_ok))
            legacy_wait.assert_not_called()
            legacy_login.assert_not_called()
            if not result.ok:
                upload.assert_not_called()
                web.assert_not_called()
            else:
                self.assertEqual(upload.call_count, int(transfer == TRANSFER_TFTP_PUT))
                self.assertEqual(web.call_count, int(transfer == "web打开网关"))
        self.assertEqual(len(manager.released), 1)
        return result, events, messages, session

    def test_all_three_paths_have_identical_login_timing_and_waits(self):
        traces = []
        for transfer in self.transfers:
            with self.subTest(transfer=transfer):
                result, events, messages, session = self.run_flow(transfer, ["username:", None, "password:", "#"])
                self.assertTrue(result.ok, result.message)
                self.assertEqual(session.writes, [
                    (b"\r", False), (BOOT_USERNAME.encode(), False), (b"\r", False),
                    (BOOT_PASSWORD.encode(), True), (b"\r", True),
                ])
                self.assertEqual([e[1] for e in events if e[0] == "sleep"][:2], [1.0, 1.0])
                self.assertEqual([e[2] for e in events if e[0] == "wait"], [1, 1.0, 30, 20])
                self.assertIn("boot 登录完成", "".join(messages))
                traces.append(events)
        self.assertEqual(len(traces), 3)
        self.assertEqual(traces[0], traces[1])
        self.assertEqual(traces[0], traces[2])

    def test_early_password_is_discarded_then_login_retries(self):
        for transfer in self.transfers:
            with self.subTest(transfer=transfer):
                result, _, _, session = self.run_flow(transfer, ["username:", "password:", "username:", None, "password:", "#"])
                self.assertTrue(result.ok, result.message)
                self.assertEqual(session.writes[:3], [(b"\r", False), (b"\r", False), (BOOT_USERNAME.encode(), False)])

    def test_incorrect_login_retries_with_same_sequence(self):
        for transfer in self.transfers:
            with self.subTest(transfer=transfer):
                result, _, _, session = self.run_flow(transfer, ["username:", None, "password:", "incorrect", "username:", None, "password:", ">"])
                self.assertTrue(result.ok, result.message)
                self.assertEqual(session.writes[:5], session.writes[5:])

    def test_garbled_password_prompt_uses_existing_salvage(self):
        for transfer in self.transfers:
            with self.subTest(transfer=transfer):
                result, _, _, session = self.run_flow(transfer, ["username:", None, None, ">"], peek_text="\ufffd")
                self.assertTrue(result.ok, result.message)
                self.assertIn((BOOT_PASSWORD.encode(), True), session.writes)

    def test_timeout_ends_without_transfer_and_logs_failure(self):
        for transfer in (TRANSFER_TFTP_PUT, "web打开网关"):
            with self.subTest(transfer=transfer):
                result, _, messages, session = self.run_flow(transfer, [])
                self.assertFalse(result.ok)
                self.assertIn("超时", result.message)
                self.assertIn(result.message, messages)
                self.assertTrue(all(data == b"\r" for data, _ in session.writes))

    def test_stop_during_login_prevents_transfer(self):
        for transfer in (TRANSFER_TFTP_PUT, "web打开网关"):
            with self.subTest(transfer=transfer):
                result, _, _, session = self.run_flow(transfer, ["username:", None, "password:", "#"], stop=True)
                self.assertFalse(result.ok)
                self.assertEqual(session.writes, [(b"\r", False), (BOOT_USERNAME.encode(), False)])

    def test_power_failure_does_not_start_login(self):
        for transfer in (TRANSFER_TFTP_PUT, "web打开网关"):
            with self.subTest(transfer=transfer):
                result, _, _, session = self.run_flow(transfer, [], power_ok=False)
                self.assertFalse(result.ok)
                self.assertEqual(session.writes, [])


class SerialUpgradeControllerTests(unittest.TestCase):
    @patch(
        "src.services.serial_upgrade_service.prepare_network_for_sample",
        return_value=CommandResult(True, "network ready"),
    )
    def test_prepare_tftp_network_waits_for_bindable_ip_before_strict_server(self, prepare_network):
        messages = []

        result = prepare_tftp_network(
            "VLAN139",
            "192.168.1.139",
            on_output=messages.append,
            sleep_fn=lambda _seconds: None,
            bind_ready_fn=lambda ip, timeout: ip == "192.168.1.139" and timeout == 15.0,
        )

        self.assertTrue(result.ok)
        self.assertIn("等待 TFTP 网卡 IP 192.168.1.139 完成绑定（最长 15 秒）。", messages)
        self.assertTrue(prepare_network.call_args.kwargs["reuse_if_ready"])

    @patch(
        "src.services.serial_upgrade_service.prepare_network_for_sample",
        return_value=CommandResult(True, "network ready"),
    )
    def test_prepare_tftp_network_reports_timeout_when_ip_never_becomes_bindable(self, prepare_network):
        result = prepare_tftp_network(
            "VLAN139",
            "192.168.1.139",
            sleep_fn=lambda _seconds: None,
            bind_ready_fn=lambda _ip, _timeout: False,
        )

        self.assertFalse(result.ok)
        self.assertIn("15 秒内仍不可绑定", result.message)
        self.assertTrue(prepare_network.call_args.kwargs["reuse_if_ready"])

    def test_parallel_power_cycle_coordinator_serializes_shared_power_port(self):
        """两个并发 power_on_channel 仍被串行化（同 COM 共享一个 lock）。"""
        supply_open_count = 0
        power_on_calls = 0
        active = []
        peak_active = []
        power_cycle_delays = []
        guard = threading.Lock()
        guard_open = threading.Lock()

        class FakeSupply:
            def __init__(self, port, *, on_output=None):
                self.port = port
                self._on_output = on_output
                self.opened = False
                self.closed = False

            def open(self):
                nonlocal supply_open_count
                with guard_open:
                    supply_open_count += 1
                self.opened = True

            def close(self):
                self.closed = True

            def power_on_channels(
                self,
                channels,
                *,
                on_channel_powered=None,
                off_delay_seconds=None,
                on_delay_seconds=None,
            ):
                nonlocal power_on_calls
                with guard:
                    power_on_calls += 1
                    active.append(list(channels))
                    peak_active.append(len(active))
                    power_cycle_delays.append((off_delay_seconds, on_delay_seconds))
                time.sleep(0.05)
                with guard:
                    active.pop()
                return list(channels)

        coordinator = UpgradePowerCycleCoordinator(
            sleep_fn=lambda _seconds: None,
            supply_factory=FakeSupply,
        )
        workers = [
            threading.Thread(
                target=coordinator.power_on_channel,
                args=("COM106", channel),
                kwargs={
                    "wait_seconds": 10,
                    "off_delay_seconds": UPGRADE_POWER_OFF_DELAY_SECONDS,
                    "on_delay_seconds": UPGRADE_POWER_ON_DELAY_SECONDS,
                },
            )
            for channel in (1, 2)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(2)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        # 锁串行化：同一 COM 任意时刻只允许一次 power_on_channels。
        self.assertEqual(max(peak_active), 1)
        self.assertEqual(power_on_calls, 2)
        self.assertEqual(
            power_cycle_delays,
            [
                (UPGRADE_POWER_OFF_DELAY_SECONDS, UPGRADE_POWER_ON_DELAY_SECONDS),
                (UPGRADE_POWER_OFF_DELAY_SECONDS, UPGRADE_POWER_ON_DELAY_SECONDS),
            ],
        )
        # 控制器不预先长期开口，实际供电类负责每帧打开、关闭。
        self.assertEqual(supply_open_count, 0)
        self.assertTrue(all(callable(s.close) for s in coordinator._supplies.values()))

    def test_parallel_power_cycle_coordinator_closes_supplies_on_close(self):
        """coordinator.close() 关闭所有持有过的 supply。"""
        opened: list[str] = []
        closed: list[str] = []

        class FakeSupply:
            def __init__(self, port, *, on_output=None):
                self.port = port

            def open(self):
                opened.append(self.port)

            def close(self):
                closed.append(self.port)

            def power_on_channels(self, channels, **_kwargs):
                return list(channels)

        coordinator = UpgradePowerCycleCoordinator(
            sleep_fn=lambda _seconds: None,
            supply_factory=FakeSupply,
        )
        coordinator.power_on_channel("COM106", 1, wait_seconds=0)
        coordinator.power_on_channel("COM107", 2, wait_seconds=0)

        self.assertEqual(opened, [])
        coordinator.close()
        self.assertEqual(sorted(closed), ["COM106", "COM107"])
        # 再次关闭幂等。
        coordinator.close()
        self.assertEqual(closed, ["COM106", "COM107"])

    def test_parallel_power_cycle_coordinator_skips_empty_power_port(self):
        supply_factory = Mock()
        messages = []
        coordinator = UpgradePowerCycleCoordinator(
            sleep_fn=lambda _seconds: None,
            supply_factory=supply_factory,
        )

        result = coordinator.power_on_channel("", 1, wait_seconds=0, on_output=messages.append)

        self.assertTrue(result.ok)
        self.assertIn("请手动重启样机后", result.message)
        self.assertEqual(messages, [result.message])
        supply_factory.assert_not_called()
        self.assertEqual(coordinator._supplies, {})

    @patch("src.services.serial_upgrade_service.run_single_full_package_upgrade")
    def test_parallel_tftp_command_limits_running_workers_and_continues_after_failure(self, run_upgrade):
        requests = [
            FullPackageUpgradeRequest(
                vlan=f"vlan10{index}",
                server_interface=f"VLAN10{index}",
                tftp_server_ip=f"192.168.1.10{index}",
                firmware_path=Path(r"F:\firmware\tclinux_allinone"),
                power_serial_port="COM106",
                final_username="root",
                final_password="secret",
                transfer_method=TRANSFER_TFTP_COMMAND,
                power_channel=index,
            )
            for index in (1, 2, 3)
        ]
        active = []
        peak_active = []
        active_lock = threading.Lock()
        first_two_started = threading.Event()
        release = threading.Event()

        def fake_upgrade(request, *_args, **kwargs):
            with active_lock:
                active.append(request.vlan)
                peak_active.append(len(active))
                if len(active) == 2:
                    first_two_started.set()
            release.wait(2)
            with active_lock:
                active.remove(request.vlan)
            return CommandResult(request.vlan != "vlan101", f"{request.vlan} completed")

        run_upgrade.side_effect = fake_upgrade
        completed_events = []
        collected = []

        def run_scheduler():
            collected.extend(
                run_parallel_tftp_command_upgrades(
                    requests,
                    Mock(),
                    on_item_complete=lambda item: completed_events.append(item),
                )
            )

        runner = threading.Thread(target=run_scheduler)
        runner.start()
        self.assertTrue(first_two_started.wait(1))
        self.assertEqual(max(peak_active), 2)
        release.set()
        runner.join(3)

        self.assertFalse(runner.is_alive())
        self.assertEqual(run_upgrade.call_count, 3)
        self.assertTrue(all(call.kwargs["strict_tftp_bind"] for call in run_upgrade.call_args_list))
        self.assertEqual(len(completed_events), 3)
        self.assertEqual(len(collected), 3)
        self.assertFalse(next(item.result.ok for item in collected if item.request.vlan == "vlan101"))
        self.assertTrue(next(item.result.ok for item in collected if item.request.vlan == "vlan103"))

    @patch("src.services.serial_upgrade_service.run_single_full_package_upgrade")
    def test_parallel_tftp_put_limits_running_workers_and_continues_after_failure(self, run_upgrade):
        requests = [
            FullPackageUpgradeRequest(
                vlan=f"vlan10{index}",
                server_interface=f"VLAN10{index}",
                tftp_server_ip=f"192.168.1.10{index}",
                firmware_path=Path(r"F:\\firmware\\tclinux_allinone"),
                power_serial_port="COM106",
                final_username="root",
                final_password="secret",
                transfer_method=TRANSFER_TFTP_PUT,
                power_channel=index,
            )
            for index in (1, 2, 3)
        ]
        active = []
        peak_active = []
        active_lock = threading.Lock()
        first_two_started = threading.Event()
        release = threading.Event()

        def fake_upgrade(request, *_args, **_kwargs):
            with active_lock:
                active.append(request.vlan)
                peak_active.append(len(active))
                if len(active) == 2:
                    first_two_started.set()
            release.wait(2)
            with active_lock:
                active.remove(request.vlan)
            return CommandResult(request.vlan != "vlan101", f"{request.vlan} completed")

        run_upgrade.side_effect = fake_upgrade
        completed_events = []
        collected = []

        def run_scheduler():
            collected.extend(
                run_parallel_tftp_put_upgrades(
                    requests,
                    Mock(),
                    on_item_complete=lambda item: completed_events.append(item),
                )
            )

        runner = threading.Thread(target=run_scheduler)
        runner.start()
        self.assertTrue(first_two_started.wait(1))
        self.assertEqual(max(peak_active), 2)
        release.set()
        runner.join(3)

        self.assertFalse(runner.is_alive())
        self.assertEqual(run_upgrade.call_count, 3)
        coordinators = [call.kwargs["power_cycle_coordinator"] for call in run_upgrade.call_args_list]
        self.assertTrue(all(coordinator is coordinators[0] for coordinator in coordinators))
        self.assertTrue(all(call.kwargs["strict_tftp_bind"] is False for call in run_upgrade.call_args_list))
        self.assertEqual(len(completed_events), 3)
        self.assertEqual([item.request.vlan for item in collected], [request.vlan for request in requests])
        self.assertFalse(next(item.result.ok for item in collected if item.request.vlan == "vlan101"))
        self.assertTrue(next(item.result.ok for item in collected if item.request.vlan == "vlan103"))

    def test_parallel_tftp_put_rejects_other_transfer_method(self):
        request = FullPackageUpgradeRequest(
            vlan="vlan101",
            server_interface="VLAN101",
            tftp_server_ip="192.168.1.101",
            firmware_path=Path(r"F:\\firmware\\tclinux_allinone"),
            power_serial_port="COM106",
            final_username="root",
            final_password="secret",
            transfer_method=TRANSFER_TFTP_COMMAND,
            power_channel=1,
        )

        with self.assertRaisesRegex(ValueError, "Tftp Put"):
            run_parallel_tftp_put_upgrades([request], Mock())

    def test_tftp_command_requires_done_and_write_stage_result(self):
        session = FakeSession()
        controller = SerialUpgradeController(session, sleep_fn=lambda _seconds: None)

        result = controller.send_tftp_command_and_wait("tftp 192.168.1.101:tclinux_allinone")

        self.assertTrue(result.ok)
        self.assertEqual(session.writes[0][0], b"tftp 192.168.1.101:tclinux_allinone\r")

    def test_boot_login_and_factory_reset_preserve_send_timing_order(self):
        event = threading.Event()
        event.set()
        session = FakeSession(any_results=["username:", None, "password:", "#"])
        sleeps = []
        controller = SerialUpgradeController(session, sleep_fn=sleeps.append)

        result = controller.wait_for_boot_login(event, timeout_seconds=1)
        controller.restore_factory_if_enabled(True)

        self.assertTrue(result.ok)
        values = [item[0] for item in session.writes]
        self.assertIn(b"firstboot -y;reboot", values)
        factory_index = values.index(b"firstboot -y;reboot")
        # 一旦稳定命中 UserName，周期探测即停止；其后的两个回车仅用于提交用户名和密码。
        self.assertEqual(
            values[:factory_index],
            [b"\r", BOOT_USERNAME.encode("utf-8"), b"\r", BOOT_PASSWORD.encode("utf-8"), b"\r"],
        )
        self.assertEqual(values[factory_index + 1], b"\r")
        self.assertEqual(sleeps[-2:], [1, 8])

    def test_post_tftp_boot_marker_sends_reset_once(self):
        session = FakeSession(any_results=["boot"])
        controller = SerialUpgradeController(session, sleep_fn=lambda _seconds: None)

        self.assertTrue(controller.monitor_post_tftp(seconds=1))
        self.assertEqual(session.writes, [(b"reset\r", False)])

    def test_restore_factory_logs_command_only_when_it_is_sent(self):
        session = FakeSession()
        controller = SerialUpgradeController(session, sleep_fn=lambda _seconds: None)
        execution_log = []

        controller.restore_factory_if_enabled(False, on_command_sent=execution_log.append)
        self.assertEqual(execution_log, [])
        self.assertEqual(session.writes, [])

        controller.restore_factory_if_enabled(True, on_command_sent=execution_log.append)

        self.assertEqual(execution_log, ["TX firstboot -y;reboot"])
        self.assertEqual(session.writes, [(b"firstboot -y;reboot", False), (b"\r", False)])

    def test_final_system_shell_prompt_ignores_password_echo_with_hash(self):
        password = "wrong#password"

        self.assertFalse(
            SerialUpgradeController._contains_final_system_shell_prompt(f"{password}\r\n", password)
        )
        self.assertTrue(
            SerialUpgradeController._contains_final_system_shell_prompt(
                "root@OpenWrt:/# ", password
            )
        )

    def test_final_login_does_not_accept_hash_inside_wrong_password_echo(self):
        """密码回显内含 # 时，必须等待真实结果，不能误判后继续恢复出厂。"""

        class PasswordEchoSession(FakeSession):
            def __init__(self):
                super().__init__()
                self.history = bytearray()
                self.result_waits = 0

            def cursor(self):
                return len(self.history)

            def peek_since(self, cursor):
                return bytes(self.history[cursor:]).decode("utf-8", "replace")

            def write(self, data, sensitive=False):
                super().write(data, sensitive)
                if data == b"\r":
                    self.history.extend(b"OpenWrt login:\r\n")

            def send_line(self, text, sensitive=False):
                super().send_line(text, sensitive)
                if sensitive:
                    self.history.extend(text.encode("utf-8") + b"\r\n")

            def wait_for_any(self, markers, _timeout, _cursor):
                marker_set = tuple(markers)
                if marker_set == ("login",):
                    return "login"
                if marker_set == ("password", "passvord"):
                    return "password"
                self.result_waits += 1
                return "#" if self.result_waits == 1 else "login incorrect"

        session = PasswordEchoSession()
        controller = SerialUpgradeController(session, sleep_fn=lambda _seconds: None)

        result = controller.login_final_system("root", "wrong#password")

        self.assertFalse(result.ok)
        self.assertEqual(result.message, "最终系统登录失败。")

    @patch.object(SerialUpgradeController, "monitor_post_tftp", return_value=False)
    @patch("src.services.serial_upgrade_service.upload_firmware")
    @patch("src.services.serial_upgrade_service.prepare_tftp_network", return_value=CommandResult(True, "network ready"))
    @patch("src.services.serial_upgrade_service.power_on_selected_channels", return_value=CommandResult(True, "powered on"))
    def test_full_package_upgrade_tftp_put_runs_full_flow_after_power_cycle(
        self,
        _power_on_selected_channels,
        _prepare_network,
        _upload_firmware,
        _monitor_post_tftp,
    ):
        """勾选恢复出厂时，Tftp Put 保留 120 秒等待及最终系统登录。"""
        # wait_for_any 调用顺序:
        #   1. wait_for_boot_login:username / 稳定检查无提前密码 / password / #
        #   2. login_final_system:login / password / #
        session = FakeSession(
            any_results=[
                "username:", None,
                "password:", "#",
                "login", "password", "#",
            ]
        )
        manager = FakeSessionManager(session)
        request = FullPackageUpgradeRequest(
            vlan="vlan102",
            server_interface="VLAN102",
            tftp_server_ip="192.168.1.102",
            firmware_path=Path(r"F:\firmware\tclinux_allinone"),
            power_serial_port="COM106",
            final_username="root",
            final_password="secret",
            restore_factory=True,
            transfer_method=TRANSFER_TFTP_PUT,
            power_channel=2,
            serial_port="COM8",
        )

        sleeps = []
        result = run_single_full_package_upgrade(request, manager, sleep_fn=sleeps.append)

        self.assertTrue(result.ok)
        self.assertEqual(manager.acquired[0].port, "COM8")
        self.assertIn(120, sleeps)
        decoded = [item[0].decode("utf-8", "ignore").rstrip("\r") for item in session.writes]
        self.assertIn("root", decoded)
        self.assertIn("firstboot -y;reboot", decoded)

    @patch.object(SerialUpgradeController, "monitor_post_tftp", return_value=True)
    @patch("src.services.serial_upgrade_service.upload_firmware")
    @patch("src.services.serial_upgrade_service.prepare_tftp_network", return_value=CommandResult(True, "network ready"))
    @patch("src.services.serial_upgrade_service.power_on_selected_channels", return_value=CommandResult(True, "powered on"))
    def test_tftp_put_post_tftp_reset_does_not_repeat_power_cycle(
        self,
        power_on_selected_channels,
        _prepare_network,
        _upload_firmware,
        _monitor_post_tftp,
    ):
        """检测到自动 reset 时，Tftp Put 保持单次首轮上下电。"""
        session = FakeSession(
            any_results=["username:", None, "password:", "#", "login", "password", "#"]
        )
        request = FullPackageUpgradeRequest(
            vlan="vlan102",
            server_interface="VLAN102",
            tftp_server_ip="192.168.1.102",
            firmware_path=Path(r"F:\firmware\tclinux_allinone"),
            power_serial_port="COM106",
            final_username="root",
            final_password="secret",
            transfer_method=TRANSFER_TFTP_PUT,
            power_channel=2,
            serial_port="COM8",
        )
        sleeps = []

        with patch.object(SerialUpgradeController, "login_final_system") as final_login:
            result = run_single_full_package_upgrade(
                request,
                FakeSessionManager(session),
                sleep_fn=sleeps.append,
            )

        self.assertTrue(result.ok)
        power_on_selected_channels.assert_called_once()
        final_login.assert_not_called()
        self.assertEqual(sleeps[-1], 3)

    @patch.object(SerialUpgradeController, "monitor_post_tftp", return_value=True)
    @patch("src.services.serial_upgrade_service.upload_firmware")
    @patch("src.services.serial_upgrade_service.prepare_tftp_network", return_value=CommandResult(True, "network ready"))
    def test_full_package_upgrade_tftp_put_continues_when_power_port_is_empty(
        self,
        _prepare_network,
        _upload_firmware,
        _monitor_post_tftp,
    ):
        session = FakeSession(
            any_results=["username:", None, "password:", "#", "login", "password", "#"]
        )
        messages = []
        request = FullPackageUpgradeRequest(
            vlan="vlan102",
            server_interface="VLAN102",
            tftp_server_ip="192.168.1.102",
            firmware_path=Path(r"F:\firmware\tclinux_allinone"),
            power_serial_port="",
            final_username="root",
            final_password="secret",
            transfer_method=TRANSFER_TFTP_PUT,
            power_channel=2,
        )
        manager = FakeSessionManager(session)

        result = run_single_full_package_upgrade(
            request,
            manager,
            on_output=messages.append,
            sleep_fn=lambda _seconds: None,
        )

        self.assertTrue(result.ok)
        self.assertIn("请手动重启样机后，再进行 Tftp Put boot 登录", "".join(messages))
        self.assertIn("请手动重启样机后", "".join(messages))
        # UserName 后直接进行 boot 登录，不再先登录最终系统或发送 reboot。
        decoded = [item[0].decode("utf-8", "ignore").rstrip("\r") for item in session.writes]
        self.assertIn(BOOT_USERNAME, decoded)
        self.assertNotIn("reboot", decoded)
        self.assertEqual(len(manager.released), 1)

    @patch.object(SerialUpgradeController, "monitor_post_tftp", return_value=False)
    @patch("src.services.serial_upgrade_service.upload_firmware")
    @patch("src.services.serial_upgrade_service.prepare_tftp_network", return_value=CommandResult(True, "network ready"))
    @patch("src.services.serial_upgrade_service.power_on_selected_channels", return_value=CommandResult(True, "powered on"))
    def test_tftp_put_starts_waiting_for_username_immediately_after_power_cycle_returns(
        self,
        _power_on_selected_channels,
        _prepare_network,
        _upload_firmware,
        _monitor_post_tftp,
    ):
        """Tftp Put 的开启帧后 1 秒稳定由电源调用完成，返回后立即发送回车。"""
        events = []
        sleeps = []

        class RecordingSession(FakeSession):
            def wait_for_any(self, markers, timeout, cursor):
                result = super().wait_for_any(markers, timeout, cursor)
                events.append(("wait", tuple(markers), result))
                return result

        session = RecordingSession(
            any_results=[
                "username:", None,
                "password:", "#",
                "login", "password", "#",
            ]
        )
        manager = FakeSessionManager(session)
        request = FullPackageUpgradeRequest(
            vlan="vlan124",
            server_interface="VLAN124",
            tftp_server_ip="192.168.1.124",
            firmware_path=Path(r"F:\firmware\tclinux_allinone"),
            power_serial_port="COM106",
            final_username="sdmc",
            final_password="secret",
            transfer_method=TRANSFER_TFTP_PUT,
            power_channel=2,
        )

        result = run_single_full_package_upgrade(
            request,
            manager,
            sleep_fn=sleeps.append,
            on_output=lambda message: events.append(("message", message)),
        )

        self.assertTrue(result.ok)
        # power_on_selected_channels 已模拟完成开启帧后的 1 秒稳定；流程不应再额外 sleep 1 秒。
        # 与 Tftp指令 一样，第一笔 sleep 前已发送探测回车和用户名。
        self.assertEqual(sleeps[:2], [1.0, 1.0])
        self.assertEqual(session.writes[:3], [(b"\r", False), (BOOT_USERNAME.encode(), False), (b"\r", False)])
        prompt_index = next(
            index
            for index, event in enumerate(events)
            if event == ("wait", ("username:", "user name:"), "username:")
        )
        status_index = next(
            index
            for index, event in enumerate(events)
            if event == ("message", "boot 登录完成。")
        )
        self.assertLess(prompt_index, status_index)

    def test_tftp_put_boot_login_keeps_password_cursor_before_username_write(self):
        """回归：Password: 在用户名写入后立刻到达时，不能因新游标而漏检。"""

        class ImmediatePasswordSession(FakeSession):
            def __init__(self):
                super().__init__()
                self.cursor_value = 0
                self.password_wait_cursors = []

            def cursor(self):
                return self.cursor_value

            def write(self, data, sensitive=False):
                super().write(data, sensitive)
                if data == b"telecomadmin\r":
                    # 模拟用户名刚写出时，串口读取线程已把 Password: 写入历史。
                    self.cursor_value = 1

            def wait_for_any(self, markers, timeout, cursor):
                if tuple(markers) == ("passvord:", "password:"):
                    self.password_wait_cursors.append(cursor)
                    return "password:" if cursor == 0 else None
                return "#"

        session = ImmediatePasswordSession()
        controller = SerialUpgradeController(session, sleep_fn=lambda _seconds: None)

        result = controller.login_tftp_put_boot_after_username()

        self.assertTrue(result.ok)
        self.assertEqual(session.password_wait_cursors, [0])
        self.assertEqual(session.writes[:2], [(b"telecomadmin\r", False), (b"nE7jA%5m\r", True)])

    def test_tftp_put_boot_login_keeps_shell_cursor_before_password_write(self):
        """回归：ECNT> 在密码写入后立刻到达时，不能因新游标而漏检。"""

        class ImmediateShellSession(FakeSession):
            def __init__(self):
                super().__init__()
                self.cursor_value = 0
                self.shell_wait_cursors = []

            def cursor(self):
                return self.cursor_value

            def write(self, data, sensitive=False):
                super().write(data, sensitive)
                if data == b"telecomadmin\r":
                    self.cursor_value = 1
                elif data == b"nE7jA%5m\r":
                    # 模拟密码刚写出时，串口读取线程已把 ECNT> 写入历史。
                    self.cursor_value = 2

            def wait_for_any(self, markers, timeout, cursor):
                if tuple(markers) == ("passvord:", "password:"):
                    return "password:"
                if "ecnt>" in markers:
                    self.shell_wait_cursors.append(cursor)
                    return "ecnt>" if cursor == 1 else None
                return None

        session = ImmediateShellSession()
        controller = SerialUpgradeController(session, sleep_fn=lambda _seconds: None)

        result = controller.login_tftp_put_boot_after_username()

        self.assertTrue(result.ok)
        self.assertEqual(session.shell_wait_cursors, [1])

    def test_full_package_upgrade_tftp_put_power_cycles_before_existing_flow(self):
        """回归保护:Tftp Put 首轮与传输后未自动 reset 时均复用当前通道上下电。"""
        session = FakeSession(
            any_results=[
                "username:", None,
                "password:", "#",
                "login", "password", "#",
            ]
        )
        manager = FakeSessionManager(session)
        messages = []
        request = FullPackageUpgradeRequest(
            vlan="vlan102",
            server_interface="VLAN102",
            tftp_server_ip="192.168.1.102",
            firmware_path=Path(r"F:\firmware\tclinux_allinone"),
            power_serial_port="COM106",
            final_username="root",
            final_password="secret",
            transfer_method=TRANSFER_TFTP_PUT,
            power_channel=2,
        )

        sleeps = []
        with patch.object(SerialUpgradeController, "monitor_post_tftp", return_value=False), \
             patch("src.services.serial_upgrade_service.upload_firmware"), \
             patch("src.services.serial_upgrade_service.prepare_tftp_network", return_value=CommandResult(True, "network ready")), \
             patch(
                 "src.services.serial_upgrade_service.power_on_selected_channels",
                 side_effect=[
                     CommandResult(True, "首次上下电完成"),
                     CommandResult(True, "后备上下电完成"),
                 ],
             ) as direct_power, \
             patch("src.services.power_on_service.turn_on_selected_channels") as turn_on, \
             patch("src.services.power_on_service.turn_off_selected_channels") as turn_off, \
             patch.object(SerialUpgradeController, "login_final_system") as final_login:
            result = run_single_full_package_upgrade(
                request,
                manager,
                sleep_fn=sleeps.append,
                on_output=messages.append,
            )

        self.assertTrue(result.ok)
        # 首轮入 boot 使用 1 秒 / 1 秒；传输后未检测到自动 reset 时，
        # 必须再对同一通道执行一次默认时序的后备上下电。
        self.assertEqual(direct_power.call_count, 2)
        first_call, fallback_call = direct_power.call_args_list
        self.assertEqual(first_call.args[0], request.power_serial_port)
        self.assertEqual(list(first_call.args[1]), [request.power_channel])
        self.assertEqual(first_call.kwargs.get("wait_seconds", 0), 0)
        self.assertEqual(first_call.kwargs["off_delay_seconds"], UPGRADE_POWER_OFF_DELAY_SECONDS)
        self.assertEqual(first_call.kwargs["on_delay_seconds"], UPGRADE_POWER_ON_DELAY_SECONDS)
        self.assertTrue(callable(first_call.kwargs["on_output"]))
        self.assertEqual(fallback_call.args[0], request.power_serial_port)
        self.assertEqual(list(fallback_call.args[1]), [request.power_channel])
        self.assertEqual(fallback_call.kwargs.get("wait_seconds", 0), 0)
        self.assertEqual(fallback_call.kwargs["off_delay_seconds"], POWER_CYCLE_OFF_DELAY_SECONDS)
        self.assertEqual(fallback_call.kwargs["on_delay_seconds"], POWER_CYCLE_ON_DELAY_SECONDS)
        self.assertIn("样机升级上下电时序：断电后等待 1 秒，上电后等待 1 秒。", messages)
        self.assertIn("未检测到 boot reset，开始重新上电。", messages)
        final_login.assert_not_called()
        self.assertEqual(sleeps[-1], 3)
        # 分通道间隔开关仍不在 Tftp Put 流程内出现,继续保持纯 cycle 语义。
        turn_on.assert_not_called()
        turn_off.assert_not_called()
        self.assertEqual(len(manager.released), 1)

    def test_full_package_upgrade_tftp_put_propagates_power_cycle_failure(self):
        """回归保护:Tftp Put 前置下电 + 上电失败时,直接返回失败结果,不进入 reboot 流程。"""
        session = FakeSession(
            any_results=[
                "login", "password", "#",
            ]
        )
        manager = FakeSessionManager(session)
        request = FullPackageUpgradeRequest(
            vlan="vlan102",
            server_interface="VLAN102",
            tftp_server_ip="192.168.1.102",
            firmware_path=Path(r"F:\firmware\tclinux_allinone"),
            power_serial_port="COM106",
            final_username="root",
            final_password="secret",
            transfer_method=TRANSFER_TFTP_PUT,
            power_channel=2,
        )

        with patch(
            "src.services.serial_upgrade_service.power_on_selected_channels",
            return_value=CommandResult(False, "程控电源直接上电失败：串口被占用"),
        ):
            result = run_single_full_package_upgrade(request, manager, sleep_fn=lambda _seconds: None)

        self.assertFalse(result.ok)
        self.assertIn("程控电源直接上电失败", result.message)
        # 下电 + 上电失败时不应触发任何 reboot / 串口登录交互
        decoded = [item[0].decode("utf-8", "ignore").rstrip("\r") for item in session.writes]
        self.assertNotIn("reboot", decoded)
        self.assertNotIn("login", decoded)
        self.assertEqual(len(manager.released), 1)

    def test_boot_login_uses_one_second_gap_between_username_and_enter(self):
        """回归：boot 登录每条指令间应留出 1 秒缓冲，避免贴在一起导致密码错位。

        现场：用户名输入太快会被 boot 菜单"吃掉"，表现为提示符一直停在
        "UserName: ftp 192..." 这种半截状态，无法进入密码提示符。
        """
        session = FakeSession(any_results=["username:", None, "password:", "#"])
        sleeps = []
        controller = SerialUpgradeController(session, sleep_fn=sleeps.append)

        result = controller._login_boot()

        self.assertTrue(result.ok)
        # username 写出后、休眠再 \r：第一次 sleep 来自用户名→\r;
        # 第二次 sleep 来自密码→\r。两次都应该是 1.0 秒而不是 0.3 秒。
        self.assertGreaterEqual(len(sleeps), 2)
        self.assertEqual(sleeps[0], 1.0)
        self.assertEqual(sleeps[1], 1.0)
        # 仍然保留 send 顺序:用户名、\r、密码、\r。
        values = [item[0] for item in session.writes]
        self.assertIn(BOOT_USERNAME.encode("utf-8"), values)
        password_bytes = [item[0] for item in session.writes if item[1]][0]
        self.assertEqual(password_bytes, BOOT_PASSWORD.encode("utf-8"))

    def test_login_boot_waits_for_password_after_username_enter_using_fresh_cursor(self):
        """回归：不能用用户名输入前缓存中的 Password: 提前发送密码。"""

        class CursorSession(FakeSession):
            def __init__(self):
                super().__init__(any_results=["username:", None, "password:", "#"])
                self.cursor_value = 0
                self.wait_calls = []

            def cursor(self):
                self.cursor_value += 1
                return self.cursor_value

            def wait_for_any(self, markers, timeout, cursor):
                self.wait_calls.append((tuple(markers), timeout, cursor))
                return super().wait_for_any(markers, timeout, cursor)

        session = CursorSession()
        controller = SerialUpgradeController(session, sleep_fn=lambda _seconds: None)

        result = controller._login_boot()

        self.assertTrue(result.ok)
        self.assertEqual(session.wait_calls[0][2], 1)
        self.assertEqual(session.wait_calls[1][2], 1)
        self.assertEqual(session.wait_calls[2][2], 2)
        self.assertEqual(session.wait_calls[3][2], 3)
        values = [item[0] for item in session.writes]
        self.assertEqual(values[:5], [b"\r", BOOT_USERNAME.encode("utf-8"), b"\r", BOOT_PASSWORD.encode("utf-8"), b"\r"])

    def test_login_boot_rejects_password_received_before_username_submission(self):
        """首轮 UserName/Password 同时出现时不能填写任何凭据。"""
        session = FakeSession(
            any_results=[
                "username:", "password:",  # 上电过渡态：丢弃整轮
                "username:", None, "password:", "#",  # 下一轮稳定登录
            ]
        )
        controller = SerialUpgradeController(session, sleep_fn=lambda _seconds: None)

        result = controller._login_boot(max_attempts=2)

        self.assertTrue(result.ok)
        values = [item[0] for item in session.writes]
        self.assertEqual(values[:2], [b"\r", b"\r"])
        self.assertEqual(values[2:], [BOOT_USERNAME.encode("utf-8"), b"\r", BOOT_PASSWORD.encode("utf-8"), b"\r"])

    def test_wait_for_boot_login_does_not_declare_success_on_orphan_prompt(self):
        """回归：wait_for_boot_login 不能仅凭残余的 # / > 直接宣告 boot 已就绪。

        必须先看到 UserName / Password 提示符并完成 _login_boot,才能宣告成功,
        否则 tftp 命令会被发到还没登录的 UserName 提示符上,变成 "UserName: ftp 192..."
        这种半截状态,后续走不下去。
        """
        # 模拟 FakeSession.pop 的顺序(每次 wait_for_any 消耗一个 marker):
        #   iter 1 wait_for_boot_login: >              ← 设备启动瞬态的 >,不能直接 return
        #   iter 2 wait_for_boot_login: username:      ← 真正的 boot 登录提示符
        #   iter 2 _login_boot 稳定窗口: None
        #   iter 2 _login_boot password: password:     ← 用户名回车后才开始等密码提示符
        #   iter 2 _login_boot result: >               ← 登录成功后看到 boot 菜单提示符
        session = FakeSession(any_results=[None, "username:", None, "password:", ">"])
        event = threading.Event()
        event.set()
        sleeps = []
        controller = SerialUpgradeController(session, sleep_fn=sleeps.append)

        result = controller.wait_for_boot_login(event, timeout_seconds=5)

        self.assertTrue(result.ok)
        # 关键:第一个 > 没有让方法直接 return;之后看到 user prompt 才调用 _login_boot,
        # 所以 sleeps 至少包含用户名→\r 和密码→\r 各 1.0 秒。
        self.assertIn(1.0, sleeps)
        # 写出顺序:应包含用户名、密码(且密码走 sensitive=True)。
        writes_bytes = [item[0] for item in session.writes]
        self.assertIn(BOOT_USERNAME.encode("utf-8"), writes_bytes)
        self.assertIn(BOOT_PASSWORD.encode("utf-8"), writes_bytes)

    def test_wait_for_boot_login_returns_failure_if_no_user_prompt_ever_appears(self):
        """回归:即便看到 # / >,若始终不出现 user/password 提示符,必须返回失败而不是误判成功。"""
        # 一直只有 > 没有 user prompt,模拟极端瞬态:几十次 > 都没有任何 user prompt。
        session = FakeSession(any_results=[">"] * 30)
        event = threading.Event()
        event.set()
        controller = SerialUpgradeController(session, sleep_fn=lambda _s: None)

        result = controller.wait_for_boot_login(event, timeout_seconds=1)

        self.assertFalse(result.ok)

    def test_login_boot_recovers_when_serial_port_is_closed_mid_flow(self):
        """回归:串口在 login_boot 期间被关闭(例如 COM 口被拔除),必须返回失败而非抛出未捕获异常。

        现场症状:boot_worker 抛出 "串口 COM39 未打开" 异常,daemon 线程死亡,
        主线程只能看到笼统的 "boot 登录线程未返回结果。",看不到底层原因。
        这里改为会话层异常被 _login_boot 捕获并返回 ok=False 的 CommandResult。
        """
        class ClosingSession(FakeSession):
            """第一次 send_line 写入后就关闭,模拟 COM 口在登录中途被移除。"""
            def __init__(self):
                super().__init__(any_results=["username:", "username:"])
                self.closed = False

            def write(self, data, sensitive=False):  # noqa: D401
                super().write(data, sensitive)
                if not self.closed and len(self.writes) >= 1:
                    self.closed = True
                    raise RuntimeError("串口 COM39 未打开(open() 失败或从未调用,常见原因:"
                                       "该 COM 端口不存在、PC 串口驱动异常或权限不足)")

        session = ClosingSession()
        controller = SerialUpgradeController(session, sleep_fn=lambda _s: None)

        result = controller._login_boot()

        self.assertFalse(result.ok)
        self.assertIn("串口交互异常", result.message)
        # 不会让 daemon 线程因为未捕获的 RuntimeError 死亡。

    def test_login_boot_salvages_after_garbled_username_echo(self):
        """Tftp指令：用户名回显含 UTF-8 替换标记时,盲发密码一次,命中 shell 提示符即成功。

        模拟现场 UART 输出损坏:UserName/Password 都是乱码,但 UART 输入正常,
        样机实际已接受账号,密码后能进入 shell。
        """
        # pop 顺序:
        #   1) USERNAME_PROMPTS 等待 → "username:"
        #   2) Password 稳定窗口检查 → None (没有 Password,继续)
        #   3) Password 30s 等待 → None (超时,乱码导致没有 Password:)
        #   4) salvage 的 SHELL 等待 → ">" (盲发密码后命中)
        session = FakeSession(
            any_results=[
                "username:", None, None, ">",
            ],
            peek_text="}\r\nC�H�\r\n",
        )
        sleeps = []
        controller = SerialUpgradeController(session, sleep_fn=sleeps.append)

        result = controller._login_boot(max_attempts=1)

        self.assertTrue(result.ok)
        self.assertIn("用户名回显乱码", result.message)
        # 验证写出顺序:探测 \r、username、\r(用户名)、password、\r(密码)
        values = [item[0] for item in session.writes]
        self.assertEqual(values, [b"\r", BOOT_USERNAME.encode("utf-8"), b"\r", BOOT_PASSWORD.encode("utf-8"), b"\r"])
        # 盲发密码时仍走 sensitive 标记
        password_writes = [item for item in session.writes if item[0] == BOOT_PASSWORD.encode("utf-8")]
        self.assertEqual(password_writes, [(BOOT_PASSWORD.encode("utf-8"), True)])

    def test_login_boot_garbled_salvage_without_shell_falls_through_to_retry(self):
        """Tftp指令：乱码回显 + 盲发密码后无 shell → 走 continue 常规重试。"""
        # iter 1 顺序:UserName / Password 稳定 / Password 30s 超时 / salvage shell 超时 → 失败 continue
        # iter 2 顺序:UserName / Password 稳定 / Password 命中 / shell 命中 → 成功
        session = FakeSession(
            any_results=[
                "username:", None, None, None,  # iter 1
                "username:", None, "password:", "#",  # iter 2
            ],
            peek_text="}\r\nC�H�\r\n",
        )
        sleeps = []
        controller = SerialUpgradeController(session, sleep_fn=sleeps.append)

        result = controller._login_boot(max_attempts=3)

        self.assertTrue(result.ok)
        # iter1: \r 探测 + username/\r + 盲发 password/\r;iter2: \r 探测 + username/\r + password/\r
        values = [item[0] for item in session.writes]
        self.assertEqual(
            values,
            [
                b"\r",  # iter1 探测
                BOOT_USERNAME.encode("utf-8"), b"\r",
                BOOT_PASSWORD.encode("utf-8"), b"\r",
                b"\r",  # iter2 探测
                BOOT_USERNAME.encode("utf-8"), b"\r",
                BOOT_PASSWORD.encode("utf-8"), b"\r",
            ],
        )

    def test_login_boot_clean_timeout_does_not_salvage(self):
        """Tftp指令：超时但响应无乱码 → 不盲发,避免误伤正常延迟场景。"""
        # iter 1:Password 超时;peek_since 返回干净文本(无 U+FFFD);不走 salvage → continue
        # iter 2:同 iter 1 → 循环结束 → 失败
        session = FakeSession(
            any_results=[
                "username:", None,  # iter 1
                "username:", None,  # iter 2
                "username:", None,  # iter 3
            ],
            peek_text="clean text without replacement markers",
        )
        controller = SerialUpgradeController(session, sleep_fn=lambda _s: None)

        result = controller._login_boot(max_attempts=3)

        self.assertFalse(result.ok)
        # 全程未写密码(只写 \r 探测 + username + \r)
        values = [item[0] for item in session.writes]
        for value in values:
            self.assertNotEqual(value, BOOT_PASSWORD.encode("utf-8"))

    def test_tftp_put_salvages_after_garbled_username_echo(self):
        """Tftp Put：用户名回显含 UTF-8 替换标记时,盲发密码一次,命中 shell 提示符即成功。"""
        # Tftp Put 把 username + \r 一次写出,然后等 Password 提示符
        # Password 超时、peek 出乱码、盲发密码等 shell 命中 "ecnt>"
        session = FakeSession(
            any_results=[
                None, "ecnt>",  # 等 Password 超时 + 盲发等 shell 命中
            ],
            peek_text="}\r\nC!���ݽɑ�\r\n",
        )
        controller = SerialUpgradeController(session, sleep_fn=lambda _s: None)

        result = controller.login_tftp_put_boot_after_username()

        self.assertTrue(result.ok)
        self.assertIn("用户名回显乱码", result.message)
        values = [item[0] for item in session.writes]
        self.assertEqual(values, [
            b"telecomadmin\r",
            BOOT_PASSWORD.encode("utf-8"), b"\r",
        ])
        password_writes = [item for item in session.writes if item[0] == BOOT_PASSWORD.encode("utf-8")]
        self.assertEqual(password_writes, [(BOOT_PASSWORD.encode("utf-8"), True)])

    def test_tftp_put_clean_timeout_still_fails_without_salvage(self):
        """Tftp Put：超时但响应无乱码 → 立即失败,无盲发。"""
        session = FakeSession(
            any_results=[None],  # Password 等不到
            peek_text="just slow response, no garbled bytes",
        )
        controller = SerialUpgradeController(session, sleep_fn=lambda _s: None)

        result = controller.login_tftp_put_boot_after_username()

        self.assertFalse(result.ok)
        self.assertIn("boot 登录未检测到 Password 提示符", result.message)
        # 只写了 username + \r,没写密码
        values = [item[0] for item in session.writes]
        self.assertEqual(values, [b"telecomadmin\r"])

    @patch.object(SerialUpgradeController, "monitor_post_tftp", return_value=True)
    @patch("src.services.serial_upgrade_service.TftpServerHandle")
    @patch("src.services.serial_upgrade_service.prepare_tftp_network", return_value=CommandResult(True, "network ready"))
    @patch("src.services.serial_upgrade_service.power_on_selected_channels", return_value=CommandResult(True, "powered"))
    def test_tftp_command_branch_releases_boot_worker_immediately_after_power_cycle_returns(
        self,
        _power_on_selected_channels,
        _prepare_network,
        _tftp_server_handle,
        _monitor_post_tftp,
    ):
        """回归：开启帧后的 1 秒稳定在电源调用内完成，返回后不再补等 10 秒或 1 秒。"""
        sleeps: list[float] = []
        writes_before_boot_release: list[tuple[bytes, bool]] = []
        # wait_for_any 调用顺序:
        #   wait_for_boot_login → _login_boot:username: / password: / #
        #   login_final_system:login / password / #
        session = FakeSession(
            any_results=[
                "username:", None, "password:", "#",
                "login", "password", "#",
            ]
        )
        manager = FakeSessionManager(session)

        def fake_power_on(*_args, on_channel_powered=None, **_kwargs):
            # 模拟电源调用在回调后完成自身的 1 秒稳定窗口才返回。
            # worker 不能在回调期间提前启动，但返回后必须立即放行。
            on_channel_powered(1)
            return CommandResult(True, "powered")

        def record_sleep(seconds: float) -> None:
            if not sleeps:
                writes_before_boot_release.extend(session.writes)
            sleeps.append(seconds)

        _power_on_selected_channels.side_effect = fake_power_on
        request = FullPackageUpgradeRequest(
            vlan="vlan101",
            server_interface="VLAN101",
            tftp_server_ip="192.168.1.101",
            firmware_path=Path(r"F:\firmware\tclinux_allinone"),
            power_serial_port="COM106",
            final_username="root",
            final_password="secret",
            transfer_method=TRANSFER_TFTP_COMMAND,
            power_channel=1,
        )

        with patch.object(SerialUpgradeController, "login_final_system") as final_login:
            result = run_single_full_package_upgrade(
                request, manager, sleep_fn=record_sleep, on_output=lambda _line: None
            )

        self.assertTrue(result.ok)
        self.assertEqual(_power_on_selected_channels.call_args.kwargs["wait_seconds"], 0)
        # 不再有电源返回后的额外等待；第一次 sleep 前，worker 已经发出回车和用户名。
        self.assertGreaterEqual(len(sleeps), 1)
        self.assertEqual(sleeps[0], 1.0)
        self.assertEqual(writes_before_boot_release, [(b"\r", False), (BOOT_USERNAME.encode("utf-8"), False)])
        _power_on_selected_channels.assert_called()
        final_login.assert_not_called()
        self.assertEqual(sleeps[-1], 3)

    @patch.object(SerialUpgradeController, "monitor_post_tftp", return_value=False)
    @patch("src.services.serial_upgrade_service.TftpServerHandle")
    @patch("src.services.serial_upgrade_service.prepare_tftp_network", return_value=CommandResult(True, "network ready"))
    def test_tftp_command_branch_invokes_programmable_power_supply(
        self,
        _prepare_network,
        _tftp_server_handle,
        _monitor_post_tftp,
    ):
        """Tftp指令(样机主动拉固件)链路必须由程控电源上电驱动。

        在 wait_for_boot_login 触发之前由 power_on_selected_channels 写入上电帧,
        业务侧不依赖样机手动上电。上电失败立即 cancel 并返回。
        """
        # wait_for_any 调用顺序:
        #   wait_for_boot_login → _login_boot:username: / password: / #
        #   login_final_system:login / password / #
        session = FakeSession(
            any_results=[
                "username:", None, "password:", "#",
                "login", "password", "#",
            ]
        )
        manager = FakeSessionManager(session)
        request = FullPackageUpgradeRequest(
            vlan="vlan101",
            server_interface="VLAN101",
            tftp_server_ip="192.168.1.101",
            firmware_path=Path(r"F:\firmware\tclinux_allinone"),
            power_serial_port="COM106",
            final_username="root",
            final_password="secret",
            transfer_method=TRANSFER_TFTP_COMMAND,
            power_channel=1,
        )

        sleeps = []
        with patch(
            "src.services.serial_upgrade_service.power_on_selected_channels",
            return_value=CommandResult(True, "powered on"),
        ) as direct_power, \
             patch("src.services.power_on_service.turn_on_selected_channels") as turn_on, \
             patch("src.services.power_on_service.turn_off_selected_channels") as turn_off, \
             patch.object(SerialUpgradeController, "login_final_system") as final_login:
            result = run_single_full_package_upgrade(request, manager, sleep_fn=sleeps.append)

        self.assertTrue(result.ok)
        # 首次进入 boot 使用 1s/1s；未检测到 reset 后的 repower 保留普通默认时序。
        self.assertEqual(direct_power.call_count, 2)
        first_call = direct_power.call_args_list[0]
        # 第一次调用应传入本次请求对应的程控电源串口 / 通道号。
        self.assertEqual(first_call.args[0], request.power_serial_port)
        self.assertEqual(list(first_call.args[1]), [request.power_channel])
        self.assertTrue(callable(first_call.kwargs["on_channel_powered"]))
        self.assertTrue(callable(first_call.kwargs["on_output"]))
        self.assertEqual(first_call.kwargs["off_delay_seconds"], UPGRADE_POWER_OFF_DELAY_SECONDS)
        self.assertEqual(first_call.kwargs["on_delay_seconds"], UPGRADE_POWER_ON_DELAY_SECONDS)
        repower_call = direct_power.call_args_list[1]
        self.assertEqual(repower_call.kwargs["off_delay_seconds"], POWER_CYCLE_OFF_DELAY_SECONDS)
        self.assertEqual(repower_call.kwargs["on_delay_seconds"], POWER_CYCLE_ON_DELAY_SECONDS)
        # turn_on / turn_off 仍不调用(它们是分通道间隔开关,本次没有需求)。
        turn_on.assert_not_called()
        turn_off.assert_not_called()
        self.assertEqual(len(manager.released), 1)
        final_login.assert_not_called()
        self.assertEqual(sleeps[-1], 3)

    def test_tftp_command_does_not_retry_on_first_attempt_success(self):
        """首次尝试即检测到 done + write 时只发一条命令,不打印重试日志。"""
        session = FakeSession(tftp_replies=[b"Bytes transferred = 1000\ndone\nwrite"])
        sleeps: list[float] = []
        output: list[str] = []
        controller = SerialUpgradeController(session, sleep_fn=sleeps.append)

        result = controller.send_tftp_command_and_wait(
            "tftp 192.168.1.101:tclinux_allinone",
            on_output=output.append,
        )

        self.assertTrue(result.ok)
        # 只有一条 tftp 命令,无重试。
        self.assertEqual(len(session.writes), 1)
        self.assertEqual(session.writes[0][0], b"tftp 192.168.1.101:tclinux_allinone\r")
        # 首次成功不打印任何重试 / ARP 相关日志。
        self.assertFalse(any("自动重试 TFTP" in line for line in output))
        self.assertFalse(any("ARP Retry count exceeded" in line for line in output))
        self.assertEqual(sleeps, [])

    def test_tftp_command_retries_on_arp_failure_then_succeeds(self):
        """首次命中 ARP 失败 + U-Boot>,第二次成功:共发 2 次命令,第 1 次后 sleep 1 秒。"""
        # 序列:1st attempt helper 见到 ARP 失败 → 2nd attempt helper 见到 done + write
        session = FakeSession(tftp_replies=[b"ARP Retry count exceeded; starting again\nU-Boot> ", b"done write"])
        sleeps: list[float] = []
        output: list[str] = []
        controller = SerialUpgradeController(session, sleep_fn=sleeps.append)

        result = controller.send_tftp_command_and_wait(
            "tftp 192.168.1.101:tclinux_allinone",
            on_output=output.append,
        )

        self.assertTrue(result.ok)
        self.assertEqual(len(session.writes), 2)
        self.assertEqual(session.writes[0][0], b"tftp 192.168.1.101:tclinux_allinone\r")
        self.assertEqual(session.writes[1][0], b"tftp 192.168.1.101:tclinux_allinone\r")
        # 1 次 retry sleep(1 秒)
        self.assertEqual(sleeps, [1.0])
        # 重试相关日志完整:
        #   - 第 1 次 ARP 失败时还剩 2 次自动重试
        #   - 第 2 次发送属于自动重试 (第 2/3 次)
        #   - 第 2 次检测到完成标记
        self.assertTrue(any("剩余 2 次自动重试" in line for line in output))
        self.assertTrue(any("自动重试 TFTP 命令" in line and "第 2/3 次" in line for line in output))
        self.assertTrue(any("第 2 次尝试时检测到完成标记" in line for line in output))

    def test_tftp_command_retries_three_times_then_fails(self):
        """3 次尝试都遇 ARP 失败 → 失败。共发 3 条命令,2 次 sleep。"""
        session = FakeSession(tftp_replies=[b"ARP Retry count exceeded; starting again\nU-Boot> "] * 3)
        sleeps: list[float] = []
        output: list[str] = []
        controller = SerialUpgradeController(session, sleep_fn=sleeps.append)

        result = controller.send_tftp_command_and_wait(
            "tftp 192.168.1.101:tclinux_allinone",
            on_output=output.append,
        )

        self.assertFalse(result.ok)
        self.assertIn("已达最大尝试次数 3", result.message)
        self.assertEqual(len(session.writes), 3)
        # 2 次 retry sleep,3 条命令之间间隔 1 秒。
        self.assertEqual(sleeps, [1.0, 1.0])
        # 每次尝试都有 ARP 失败日志,最后一次打印已达最大次数。
        arp_logs = [line for line in output if "串口报告 ARP Retry count exceeded" in line]
        self.assertEqual(len(arp_logs), 3)
        self.assertTrue(any("已达最大尝试次数 3" in line for line in output))
        self.assertFalse(any("检测到完成标记" in line for line in output))

    def test_tftp_command_does_not_retry_without_arp_marker(self):
        """peek_since 不含 ARP 失败模式 → 不重试,直接返回超时失败。"""
        session = FakeSession(tftp_replies=[b"Loading: ######"])
        sleeps: list[float] = []
        output: list[str] = []
        controller = SerialUpgradeController(
            session, sleep_fn=sleeps.append
        )

        result = controller.send_tftp_command_and_wait(
            "tftp 192.168.1.101:tclinux_allinone",
            on_output=output.append,
        )

        self.assertFalse(result.ok)
        self.assertIn("等待样机串口 TFTP 完成标记超时", result.message)
        # 只有 1 次尝试,1 条命令,无 sleep。
        self.assertEqual(len(session.writes), 1)
        self.assertEqual(sleeps, [])
        # 不打印任何重试 / ARP 日志。
        self.assertFalse(any("自动重试 TFTP" in line for line in output))
        self.assertFalse(any("ARP Retry count exceeded" in line for line in output))

    def test_tftp_command_does_not_retry_when_arp_marker_missing_u_boot_prompt(self):
        """仅有 ARP 失败标记但样机未返回 U-Boot>(卡在 Loading)→ 不重试。"""
        session = FakeSession(tftp_replies=[b"Loading: *\nARP Retry count exceeded; starting again\nLoading: *"])
        output: list[str] = []
        controller = SerialUpgradeController(
            session, sleep_fn=lambda _: None
        )

        result = controller.send_tftp_command_and_wait(
            "tftp 192.168.1.101:tclinux_allinone",
            on_output=output.append,
        )

        self.assertFalse(result.ok)
        self.assertEqual(len(session.writes), 1)
        self.assertFalse(any("自动重试 TFTP" in line for line in output))
        self.assertIn("ARP Retry count exceeded", result.message)

    def test_generic_and_arp_errors_share_one_attempt_budget(self):
        generic = b"Retry count exceeded; starting again\r\nU-Boot>"
        session = FakeSession(tftp_replies=[generic, b"ARP " + generic, generic])
        sleeps = []
        result = SerialUpgradeController(session, sleep_fn=sleeps.append).send_tftp_command_and_wait("tftp file")
        self.assertFalse(result.ok)
        self.assertIn("Retry count exceeded; starting again", result.message)
        self.assertEqual(sleeps, [1, 1])
        self.assertEqual(len(session.writes), 3)

    def test_tftp_command_waits_up_to_600_seconds_for_completion(self):
        for write_at, expected_ok, expected_elapsed in ((599, True, 599), (601, False, 600)):
            with self.subTest(write_at=write_at):
                session = FakeSession(tftp_replies=[b"done"])
                elapsed = 0

                def receive(cursor, timeout):
                    nonlocal elapsed
                    if cursor == len(session.rx):
                        if elapsed + timeout < write_at:
                            elapsed += timeout
                            return b""
                        elapsed = write_at
                        session.rx.extend(b" write")
                    return bytes(session.rx[cursor:])

                with patch.object(session, "read_rx_chunk", side_effect=receive):
                    controller = SerialUpgradeController(session, monotonic_fn=lambda: elapsed)
                    result = controller.send_tftp_command_and_wait("tftp file")

                self.assertEqual(result.ok, expected_ok)
                self.assertEqual(elapsed, expected_elapsed)
                self.assertEqual(len(session.writes), 1)

    def test_split_error_prompt_and_success_markers_across_driver_reads(self):
        session = FakeSession(tftp_replies=[b"###T T\r\nRetry count exceeded; starting again\r\nU-Boot>", b"DONE\nWrItE"])
        session.read_rx_chunk = lambda cursor, timeout: bytes(session.rx[cursor:cursor + 1])
        result = SerialUpgradeController(session, sleep_fn=lambda _: None).send_tftp_command_and_wait("tftp file")
        self.assertTrue(result.ok)
        self.assertEqual(len(session.writes), 2)

    def test_progress_old_prompt_and_writing_cannot_authorize_a_retry(self):
        for reply in (b"##T T T", b"U-Boot>\nRetry count exceeded", b"Retry count exceeded",
                      b"Retry count exceeded\nExpected prompt U-Boot>",
                      b"writing flash\nRetry count exceeded\nU-Boot>"):
            with self.subTest(reply=reply):
                session = FakeSession(tftp_replies=[reply])
                session.rx.extend(b"Retry count exceeded\nU-Boot> done write")
                with patch.object(session, "read_rx_chunk", wraps=session.read_rx_chunk) as reads:
                    result = SerialUpgradeController(session).send_tftp_command_and_wait("tftp file")
                self.assertFalse(result.ok)
                self.assertEqual(len(session.writes), 1)
                self.assertEqual(reads.call_count, 2)
                if b"Retry count exceeded" in reply:
                    self.assertIn("Retry count exceeded", result.message)

    def test_flash_evidence_during_retry_delay_prevents_resend(self):
        session = FakeSession(tftp_replies=[b"Retry count exceeded\nU-Boot>"])
        controller = SerialUpgradeController(session, sleep_fn=lambda _: session.rx.extend(b"Erasing flash"))
        result = controller.send_tftp_command_and_wait("tftp file")
        self.assertFalse(result.ok)
        self.assertIn("写入迹象", result.message)
        self.assertEqual(len(session.writes), 1)

    def test_stop_during_retry_delay_prevents_resend(self):
        session = FakeSession(tftp_replies=[b"Retry count exceeded\nU-Boot>"])
        control = UpgradeStopControl()
        controller = SerialUpgradeController(session, sleep_fn=lambda _: control.request_stop(), stop_control=control)
        with self.assertRaises(UpgradeStopped):
            controller.send_tftp_command_and_wait("tftp file")
        self.assertEqual(len(session.writes), 1)

    def test_tftp_command_skips_retry_log_when_on_output_not_provided(self):
        """不传 on_output 时,即使命中 ARP 失败也不会抛异常,只是不打印日志。"""
        session = FakeSession(tftp_replies=[b"ARP Retry count exceeded; starting again\nU-Boot> ", b"done write"])
        controller = SerialUpgradeController(session, sleep_fn=lambda _: None)

        # 不传 on_output 也应正常工作,不抛异常。
        result = controller.send_tftp_command_and_wait(
            "tftp 192.168.1.101:tclinux_allinone",
        )

        self.assertTrue(result.ok)
        self.assertEqual(len(session.writes), 2)
