"""Run from the source root with the repository Qt interpreter and a result-directory name."""
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from gui_test_process import run_gui_child

destination = HERE / sys.argv[1]
destination.mkdir(exist_ok=True)
cases = sys.argv[2:] or ['monitor_probe.MonitorReplay']
env = dict(os.environ, QT_SCALE_FACTOR=os.environ.get('QT_SCALE_FACTOR', '1'), QT_QPA_PLATFORM='windows',
           PYTHONUTF8='1', PYTHONPATH=str(HERE), MONITOR_UX_OUTPUT=str(destination))
result = run_gui_child([sys.executable, str(ROOT / 'scripts/run_tests.py'), *cases, '-v'],
                       framework='qt', native_render=True, timeout=180, cwd=str(ROOT),
                       capture_output=True, text=True, encoding='utf-8', env=env)
(destination / 'tests.txt').write_text(result.stdout + result.stderr, encoding='utf-8')
(destination / 'isolation.json').write_text(json.dumps(result.offscreen_report, indent=2), encoding='utf-8')
print(result.stderr[-1500:])
sys.exit(result.returncode)
