import io
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from src.models.command_checks import checks_for_channel, matches, validate_item
from src.services.command_check_service import (NO_APPLICABLE_CHECKS, NO_COMMAND_CHECKS, ReplyInterrupted,
    resolve_command_dut_channels, run_command_checks, ssh_reply, telnet_reply)


class CommandChecksTests(unittest.TestCase):
    def item(self, *rules):
        return validate_item(dict(name='PON 状态', command='show pon', enabled=True, attempts=2,
            conditions=[dict(rule=rule, expected=expected) for rule, expected in rules]))

    def test_echo_and_prompt_cannot_satisfy_conditions(self):
        item = self.item(('contains', 'O5'), ('not_contains', 'down'))
        self.assertTrue(matches('root@dut:/# show pon\r\nONU O5\r\nroot@dut:/# ', item))
        self.assertFalse(matches('show pon\nONU O5 down\n#', item))
        self.assertFalse(matches('onu o5', item))
        self.assertIsNone(matches('show pon\r\n# ', item))
        self.assertIsNone(matches('show pon\n#', self.item(('not_contains', 'down'))))
        self.assertTrue(matches('show pon\n ONU O5\n# ', self.item(('equal', 'ONU O5'))))
        self.assertFalse(matches('ONU O5 ready', self.item(('equal', 'ONU O5'))))

    def test_retry_log_keeps_rule_exact_command_and_each_actual_reply(self):
        item = self.item(('contains', 'O5'), ('not_contains', 'down'))
        first, second = 'ONU O3\nline two\n#', 'ONU O5\n#'
        replies = iter((first, second))
        calls = []
        events = []
        file = io.BytesIO()

        def read(command, sent, stopped):
            calls.append(command)
            sent()
            return next(replies)

        result = run_command_checks((item,), read, file, SimpleNamespace(info=events.append, warning=events.append),
                                    channel=7, cycle=12, interval=0, stopped=lambda: False)
        self.assertEqual(result, {})
        self.assertEqual(calls, ['show pon', 'show pon'])
        log = file.getvalue().decode('utf-8')
        self.assertEqual(log.count("判断规则：包含 'O5' 且 不包含 'down'"), 2)
        self.assertIn('通道7 第12轮 下发指令：show pon', log)
        self.assertIn(first, log)
        self.assertIn(second, log)
        self.assertIn('指令 show pon 重试了 1次之后，执行成功', log)
        from src.services.legacy_power_test_service import _legacy_channel_status_from_log
        history = [state for line in events if (state := _legacy_channel_status_from_log(line))]
        self.assertEqual([(row[0], row[1]) for row in history], [(7, 'retry'), (7, 'success')])

    def test_project_retry_count_overrides_legacy_counts_for_each_command(self):
        first = self.item(('contains', 'O5'))
        second = dict(first, command='show status', attempts=7)
        for total_attempts in (1, 5):
            with self.subTest(total_attempts=total_attempts):
                read = MagicMock(side_effect=['ONU O5\n#'] + ['ONU O3\n#'] * total_attempts)
                log = io.BytesIO()
                failed = run_command_checks((first, second), read, log, MagicMock(), channel=1, cycle=1,
                    interval=0, stopped=lambda: False, total_attempts=total_attempts)
                self.assertEqual(failed['command'], 'show status')
                self.assertEqual(failed['attempts'], total_attempts)
                self.assertEqual([call.args[0] for call in read.call_args_list],
                                 ['show pon'] + ['show status'] * total_attempts)
                receipt = log.getvalue().decode('utf-8')
                self.assertIn(f'尝试 1/{total_attempts}：匹配成功', receipt)
                self.assertIn(f'尝试 {total_attempts}/{total_attempts}：判断条件未全部满足', receipt)
        self.assertEqual((first['attempts'], second['attempts']), (2, 7))

    def test_cancel_preserves_partial_reply_without_dispatching_next_command(self):
        item = self.item(('not_contains', 'down'))
        stop = Event()
        log = io.BytesIO()
        on_failed = MagicMock()

        def read(command, sent, stopped):
            sent()
            stop.set()
            raise ReplyInterrupted('已停止等待回显', b'ONU pending')

        result = run_command_checks((item, item), read, log, MagicMock(),
                                    channel=1, cycle=2, interval=0, stopped=stop.is_set, on_failed=on_failed)
        self.assertIsNone(result)
        on_failed.assert_not_called()
        receipt = log.getvalue().decode('utf-8')
        self.assertEqual(receipt.count('下发指令：'), 1)
        self.assertIn('ONU pending', receipt)
        self.assertIn('结果未校验', receipt)
        self.assertNotIn('匹配成功', receipt)

    def test_terminal_notice_classifies_real_verification_outcomes(self):
        from src.services.feishu_notifications import checked_command_notice

        command = 'ifconfig wl2'
        item = dict(self.item(('contains', 'UP BROADCAST'), ('not_contains', '00:00:00:00:00:00')),
                    command=command)
        missing = f'{command}\r\nifconfig: wl2: error fetching interface information: Device not found\r\n#'
        scenarios = (
            ([missing] * 5, 'interface_missing', True),
            ([missing, ReplyInterrupted('等待回显超时')], 'reply_timeout', False),
            ([ReplyInterrupted('设备连接中断'), f'{command}\r\n#'], 'no_reply', False),
            (['some interface information'], 'mismatch', True),
            ([OSError('secret connection info')], 'connection', True),
        )
        for replies, cause, uniform in scenarios:
            with self.subTest(cause=cause):
                callback = MagicMock()
                read = MagicMock(side_effect=['UP BROADCAST\r\n#', *replies])
                failed = run_command_checks((item, item), read, io.BytesIO(), MagicMock(),
                    channel=3, cycle=85, interval=0, stopped=lambda: False,
                    total_attempts=len(replies), on_failed=callback)
                callback.assert_called_once()
                fields = checked_command_notice(*callback.call_args.args)
                self.assertEqual(failed, dict(item, attempts=len(replies)))
                self.assertEqual(fields, dict(command_interface='wl2', command_position=2,
                    verification_count=len(replies), command_rule='link_up_nonzero_mac',
                    command_cause=cause, command_cause_uniform=uniform))

    def test_empty_config_succeeds_without_dispatch(self):
        read = MagicMock()
        log = io.BytesIO()
        self.assertEqual(run_command_checks((), read, log, MagicMock(), channel=1, cycle=1,
                                           interval=0, stopped=lambda: False), {})
        read.assert_not_called()
        self.assertIn(NO_COMMAND_CHECKS, log.getvalue().decode('utf-8'))

    def test_scoped_commands_use_saved_mapping_and_skip_other_channels(self):
        item = validate_item(dict(self.item(('contains', 'O5')), dut_ids=['dut-a', 'dut-a']))
        self.assertEqual(item['dut_ids'], ['dut-a'])
        duts = [dict(dut_id='dut-a', label='DUT A', channel=7)]
        with patch('src.services.command_check_service.read_project_profile', return_value=dict(duts=duts)):
            mapping = resolve_command_dut_channels(None, (item,))
            with self.assertRaisesRegex(ValueError, '适用 DUT.*映射'):
                resolve_command_dut_channels(None, (dict(item, dut_ids=['removed']),))
        read = MagicMock(return_value='ONU O5\n#')
        log = io.BytesIO()
        for channel in (1, 7):
            self.assertEqual(run_command_checks((item,), read, log, MagicMock(), channel=channel,
                cycle=1, interval=0, stopped=lambda: False, dut_channels=mapping), {})
        read.assert_called_once()
        self.assertIn(NO_APPLICABLE_CHECKS, log.getvalue().decode('utf-8'))

    def test_dut_expectations_validate_scope_and_project_each_formal_attempt(self):
        item = dict(name='语音号码', command='show voice', enabled=True, attempts=2,
                    dut_ids=['dut-a', 'dut-b'], conditions=[dict(rule='contains'), dict(rule='not_contains')],
                    expected_by_dut={'dut-a': ['line=00123', 'disabled'], 'dut-b': ['line=+86123', 'disabled']})
        item = validate_item(item)
        for invalid in ({}, {'dut-a': ['line=00123', 'disabled']},
                        dict(item['expected_by_dut'], **{'dut-a': ['line=00123', ' ']})):
            with self.assertRaises(ValueError):
                validate_item(dict(item, expected_by_dut=invalid))
        pending = dict(item, dut_ids=[], expected_by_dut={})
        self.assertEqual(validate_item(pending, allow_unconfigured=True)['expected_by_dut'], {})
        with self.assertRaisesRegex(ValueError, '语音号码.*选择适用 DUT'):
            validate_item(pending)

        mapping = {'dut-a': 8, 'dut-b': 2}
        self.assertEqual(checks_for_channel((item,), 1, mapping), ())
        projected, = checks_for_channel((item,), 2, mapping)
        self.assertNotIn('expected_by_dut', projected)
        self.assertEqual(projected['conditions'][0]['expected'], 'line=+86123')
        read = MagicMock(side_effect=['line=+86123\n#', 'line=00123\n#'])
        log = io.BytesIO()
        observed = MagicMock()
        self.assertEqual(run_command_checks((item,), read, log, MagicMock(), channel=8, cycle=1,
            interval=0, stopped=lambda: False, observed=observed, dut_channels=mapping), {})
        self.assertEqual([call.args[0] for call in read.call_args_list], ['show voice', 'show voice'])
        self.assertEqual([call.args[3] for call in observed.call_args_list], [False, True])
        lines = log.getvalue().decode('utf-8')
        self.assertEqual(lines.count("判断规则：包含 'line=00123' 且 不包含 'disabled'"), 2)
        self.assertIn('执行结果：line=+86123', lines)
        self.assertIn('执行结果：line=00123', lines)

    def test_telnet_and_ssh_return_device_output_after_dispatch(self):
        telnet = MagicMock()
        telnet.tn.read_very_eager.side_effect = [b'# ', b'show pon\r\nONU O5\r\n# ']
        telnet.login_success_flag = '#'
        sent = MagicMock()
        self.assertIn('ONU O5', telnet_reply(telnet, 'show pon', sent, lambda: False))
        telnet.tn.write.assert_called_once_with(b'show pon\n')
        sent.assert_called_once()

        ssh = MagicMock()
        channel = ssh.ssh_client.get_transport().open_session.return_value.__enter__.return_value
        channel.recv_ready.side_effect = [True, False]
        channel.recv.return_value = b'ONU O5\n'
        channel.exit_status_ready.return_value = True
        channel.recv_exit_status.return_value = 0
        sent = MagicMock()
        self.assertEqual(ssh_reply(ssh, 'show pon', sent, lambda: False), 'ONU O5\n')
        channel.exec_command.assert_called_once_with('show pon')
        sent.assert_called_once()
