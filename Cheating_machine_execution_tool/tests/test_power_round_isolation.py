"""Compare deterministic worker traces using the existing fake serial and process fixtures."""
from dataclasses import asdict
from functools import partial
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import test_legacy_power_initialization as hardware
import test_legacy_power_test_service as ipc


class PowerRoundIsolationTests(unittest.TestCase):
    def test_serial_frames_waits_and_observer_failures(self):
        trace = {}
        worker = hardware.SelectedPowerInitializationTests()
        for mode in ('telnet', 'ssh'):
            for resume in (False, True):
                frames, timeline, messages, event = worker.run_worker(
                    (3,), mode, initialize_power=not resume, cycle_power=True)
                self.assertTrue(messages[-1]['ok'])
                self.assertEqual(len(frames), 2 if resume else 3)
                trace[f'{mode}-{"resume" if resume else "start"}'] = dict(
                    frames=[f.hex() for f in frames], waits=event.waits, events=messages,
                    timeline=[[v.hex() if isinstance(v, bytes) else v for v in entry] for entry in timeline])
        messages = [
            dict(type='log', message='*******通道 【2】 开始第3次测试*******'),
            dict(type='log', message='通道 2 尝试执行指令：echo check 3次进行验证，验证失败'),
            dict(type='log', source='result_file', message='2026-11-25 10:00:00: 通道2下挂的设备在第3次测试时正常'),
            dict(type='channel_result', channel=2, ok=True),
            dict(type='channel_result', channel=7, ok=False)]
        fixture = ipc.LegacyPowerTestServiceTests()
        def run(observer):
            with patch.object(ipc, 'run_legacy_power_test', partial(
                    ipc.service_module.run_legacy_power_test, diagnostic_observer=observer)):
                result, states, history, progress, _ = fixture._run_status_messages(messages, total=4)
            return dict(result=asdict(result), states=states, history=history, progress=progress)
        original = run(None)
        for error in (TimeoutError, InterruptedError, RuntimeError):
            observer = Mock(side_effect=error('fixture'))
            self.assertEqual(run(observer), original)
            self.assertTrue(observer.called)
        trace['ipc'] = original
        out = os.environ.get('DUTPILOT_POWER_TRACE')
        if out:
            Path(out).write_text(json.dumps(trace, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
