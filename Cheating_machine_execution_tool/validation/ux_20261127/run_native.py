"""Run this report's probes via the repository's guarded native unittest entry."""
import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.gui_test_process import run_gui_child


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('batch')
    parser.add_argument('scale')
    parser.add_argument('cases', nargs='+')
    args = parser.parse_args()
    output = Path(__file__).resolve().parent / args.batch / args.scale
    output.mkdir(parents=True, exist_ok=True)
    interpreter = Path(os.environ['LOCALAPPDATA']) / 'LineCheckAssistant/qt-dev-py39/Scripts/python.exe'
    env = dict(os.environ, QT_SCALE_FACTOR=args.scale, QT_QPA_PLATFORM='windows',
               PYTHONUTF8='1', DUTPILOT_QT_CAPTURE_DIRECTORY=str(output))
    result = run_gui_child([str(interpreter), 'scripts/run_tests.py', *args.cases, '-v'],
        framework='qt', native_render=True, cwd=ROOT, timeout=260, capture_output=True,
        encoding='utf-8', text=True, env=env)
    (output / 'tests.txt').write_text(result.stdout + result.stderr, encoding='utf-8')
    (output / 'isolation.json').write_text(json.dumps(result.offscreen_report, indent=2), encoding='utf-8')
    print(result.stderr[-2000:])
    return result.returncode


if __name__ == '__main__':
    sys.exit(main())
