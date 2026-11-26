"""Measure four-process execution of explicitly reviewed independent modules.

This is an experiment, not an alternative submission gate. Each child uses the
standard guarded entry. Never count a partial result as a full baseline.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

# Only in-memory inputs, mock transports and per-test temporary files. No
# GUI, host resource ownership, shared config, or real device access.
GROUPS = (
    ('test_ai_trigger', 'test_onu_command_edit_service', 'test_qt_log_export',
     'test_legacy_ui_defaults_store', 'test_channel_config'),
    ('test_onu_batch_registration_service', 'test_dut_ubus_config',
     'test_dut_wifi_config', 'test_sample_upgrade_settings_store', 'test_qt_archived_logs'),
    ('test_ubus_enable_telnet', 'test_ubus_http_client', 'test_onu_registration_store',
     'test_power_test_log_service'),
    ('test_test_item_config_store', 'test_sample_parameter_table',
     'test_device_project_info_service', 'test_legacy_config_driver'),
)

RESULT = re.compile(r"(?m)^(test_\w+) \(([\w.]+)\)(?:\r?\n[^\r\n]*?)? \.\.\. (ok|skipped [^\r\n]+|FAIL|ERROR|expected failure|unexpected success)[ \t]*$")
COUNT = re.compile(r'(?m)^Ran (\d+) tests? in [0-9.]+s[ \t]*$')


def parse_output(output, modules):
    records = []
    for name, qualified, status in RESULT.findall(output):
        test_id = qualified if qualified.endswith('.' + name) else qualified + '.' + name
        records.append((test_id, status))
    totals = COUNT.findall(output)
    if len(totals) != 1 or int(totals[0]) != len(records) or not records:
        raise ValueError('missing or ambiguous test outcomes')
    if len({test_id for test_id, _ in records}) != len(records):
        raise ValueError('duplicate test IDs')
    if set(test_id.split('.')[0] for test_id, _ in records) != set(modules):
        raise ValueError('module coverage differs from request')
    if any(status not in ('ok', 'expected failure') and not status.startswith('skipped ')
           for _, status in records):
        raise ValueError('test failure')
    return Counter(records)


def run(root, modules):
    process = subprocess.run([sys.executable, 'scripts/run_tests.py', *modules, '-v'],
                             cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             encoding='utf-8', errors='replace',
                             env=dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8'))
    if process.returncode:
        raise RuntimeError(process.stdout[-16000:])
    return parse_output(process.stdout, modules)


def compare(root, rounds=3):
    modules = tuple(module for group in GROUPS for module in group)
    if len(set(modules)) != len(modules):
        raise ValueError('overlapping module groups')
    rows = []
    previous = None
    for index in range(rounds):
        started = time.perf_counter()
        serial = run(root, modules)
        serial_seconds = time.perf_counter() - started
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=4) as pool:
            workers = list(pool.map(lambda group: run(root, group), GROUPS))
        parallel = sum(workers, Counter())
        parallel_seconds = time.perf_counter() - started
        if parallel != serial or (previous is not None and serial != previous):
            raise ValueError('test identities or outcomes differ')
        previous = serial
        row = dict(round=index + 1, tests=sum(serial.values()),
                   skipped=sum(count for (_, status), count in serial.items() if status.startswith('skipped ')),
                   serial_seconds=round(serial_seconds, 3), parallel_seconds=round(parallel_seconds, 3),
                   equal=True)
        rows.append(row)
        print(json.dumps(row), flush=True)
    faster = all(row['parallel_seconds'] < row['serial_seconds'] for row in rows)
    return {'scope': 'reviewed candidate modules only', 'rounds': rows,
            'faster_each_round': faster, 'full_baseline_parallel_enabled': False}


if __name__ == '__main__':
    root = Path.cwd()
    print(json.dumps(compare(root), indent=2), flush=True)
