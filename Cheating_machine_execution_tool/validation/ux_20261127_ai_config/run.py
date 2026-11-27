"""Run from the main source directory with the existing project interpreter."""
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.gui_test_process import run_gui_child

out = Path(__file__).resolve().parent / sys.argv[1]
out.mkdir(exist_ok=True)
interpreter = Path(os.environ['LOCALAPPDATA']) / 'LineCheckAssistant/qt-dev-py39/Scripts/python.exe'
env = dict(os.environ, QT_QPA_PLATFORM='windows', QT_SCALE_FACTOR=os.getenv('DUTPILOT_PROBE_SCALE','1'),
           PYTHONUTF8='1', PYTHONIOENCODING='utf-8', DUTPILOT_UX_OUTPUT=str(out),
           PYTHONPATH=str(out.parent) + os.pathsep + os.environ.get('PYTHONPATH', ''))
result = run_gui_child([str(interpreter), str(ROOT / 'scripts/run_tests.py'), *(sys.argv[2:] or ['dialog_probe']), '-v'],
    native_render=True, framework='qt', cwd=str(ROOT), timeout=300, capture_output=True, text=True, encoding='utf-8', env=env)
(out / 'native.txt').write_text(result.stdout + result.stderr, encoding='utf-8')
(out / 'isolation.json').write_text(json.dumps(result.offscreen_report, indent=2), encoding='utf-8')
print(result.stdout + result.stderr)
sys.exit(result.returncode)
