"""Run the comparison on the verified native private desktop from the source directory."""
import json
import os
import re
from collections import Counter
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from scripts.gui_test_process import run_gui_child


if __name__ == '__main__':
    out = HERE / sys.argv[1]
    out.mkdir(exist_ok=True)
    qt = Path(os.environ['LOCALAPPDATA']) / 'LineCheckAssistant/qt-dev-py39/Scripts/python.exe'
    env = dict(os.environ, PYTHONPATH=str(HERE), OVERVIEW_EVIDENCE=str(out), PYTHONUTF8='1',
               QT_QPA_PLATFORM='windows', QT_SCALE_FACTOR=os.environ.get('QT_SCALE_FACTOR', '1'))
    result = run_gui_child([str(qt), 'scripts/run_tests.py', *(sys.argv[2:] or ['overview_probe']), '-v'],
                           framework='qt', native_render=True, cwd=str(ROOT), env=env, timeout=240,
                           capture_output=True, encoding='utf-8')
    output = result.stdout + result.stderr
    if os.environ.get('DUTPILOT_GC_TYPES') == '1':
        # The interpreter may print complete object reprs after the warning.
        # Keep only type names and the GC warning count, never object values.
        warnings = re.findall(r'gc: (\d+) uncollectable objects at shutdown', output)
        types = re.findall(r'gc: uncollectable <([^ >]+)', output)
        debug_lines = output.split('gc:0: ResourceWarning:')[-1] if warnings else ''
        repr_types = re.findall(r'<(?:class |function |bound method )?([A-Za-z_][\w.]*)[^>]*>', debug_lines)
        addresses = re.findall(r'<PySide6\.QtCore\.Property object at (0x[0-9a-fA-F]+)>', debug_lines)
        known = json.loads((out / 'exit-gc.json').read_text(encoding='utf-8'))['known_progress_property']
        (out / 'shutdown-types.json').write_text(json.dumps(dict(counts=warnings,
            type_counts=Counter(types), repr_types=repr_types, reported_property_matches_progress_property=any(
                int(address, 16) == int(known, 16) for address in addresses)), indent=2), encoding='utf-8')
        output = output.split('gc: uncollectable <')[0].split('gc:0: ResourceWarning:')[0]
    (out / 'tests.txt').write_text(output, encoding='utf-8')
    (out / 'desktop.json').write_text(json.dumps(result.offscreen_report, indent=2), encoding='utf-8')
    print(output)
    sys.exit(result.returncode)
