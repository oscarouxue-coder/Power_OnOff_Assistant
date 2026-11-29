"""Replay the same isolated fixtures on both sides of the visual change."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from scripts.gui_test_process import run_gui_child

def main():
    out = HERE / sys.argv[1]
    out.mkdir(parents=True, exist_ok=True)
    qt = Path(os.environ['LOCALAPPDATA']) / 'LineCheckAssistant/qt-dev-py39/Scripts/python.exe'
    with TemporaryDirectory() as folder:
        originals = Path(folder, 'qt')
        if sys.argv[1] == 'before':
            originals.mkdir()
            for module in ('dashboard', 'project_detail', 'main_window', 'test_type_panel',
                           'ai_chat_dialog', 'channel_configuration_dialog'):
                path = f'Cheating_machine_execution_tool/src/ui/qt/{module}.py'
                content = subprocess.check_output(['git', 'show', f'3cdb835d:{path}'], cwd=ROOT)
                (originals / (module + '.py')).write_bytes(content)
        modules = [('overview', 'overview_probe'), ('monitor', 'monitor_probe'), ('ai_config', 'dialog_probe')]
        if '--load' in sys.argv:
            modules.append(('', 'probe'))
        for area, module in modules:
            archive = HERE.parent / ('ux_20261127_' + area if area else 'ux_20261127')
            source = (archive / (module + '.py')).read_text(encoding='utf-8')
            source = source.replace('window.resize(1550, 930)', 'window.resize(1600, 1000)')
            source = source.replace('chat.resize(1240, 750)', 'chat.resize(1600, 1000)')
            source = source.replace("'metrics.json'", repr(area + '-metrics.json'))
            if originals.is_dir():
                source = 'import src.ui.qt\nsrc.ui.qt.__path__.insert(0, ' + repr(str(originals)) + ')\n' + source
            source = source.replace('row.identifier, (), writable=True', """row.identifier, (
                ChatMessageView('user', '请核对 CH07 原批次的归档日志。', '2026-11-27T10:00:00', 'text'),
                ChatMessageView('assistant', '已找到原批次，等待读取归档日志的确认。', '2026-11-27T10:00:03', 'text'),
            ), writable=True""")
            anchor = 'review = chat.review_dialog'
            source = source.replace(anchor, """self.assertTrue(chat.grab().save(str(output / 'ai-waiting.png')))
        """ + anchor)
            Path(folder, module + '.py').write_text(source, encoding='utf-8')
        config = (HERE / 'config_scene.py').read_text(encoding='utf-8')
        if originals.is_dir():
            config = 'import src.ui.qt\nsrc.ui.qt.__path__.insert(0, ' + repr(str(originals)) + ')\n' + config
        Path(folder, 'config_scene.py').write_text(config, encoding='utf-8')
        env = dict(os.environ, PYTHONPATH=folder, PYTHONUTF8='1', QT_SCALE_FACTOR='1', QT_QPA_PLATFORM='windows',
                   OVERVIEW_EVIDENCE=str(out), MONITOR_UX_OUTPUT=str(out), DUTPILOT_UX_OUTPUT=str(out),
                   DUTPILOT_QT_CAPTURE_DIRECTORY=str(out), DUTPILOT_UX_REPLAYS='7200')
        cases = ['overview_probe.OverviewEvidence.test_capture_and_replay', 'monitor_probe.MonitorReplay', 'dialog_probe', 'config_scene.MappingCapture.test_editor_and_review']
        if '--load' in sys.argv:
            cases.append('probe.WorkbenchLoad.test_replay')
        r = run_gui_child([str(qt), 'scripts/run_tests.py', *cases, '-v'], cwd=ROOT, env=env, timeout=360,
                          native_render=True, framework='qt', capture_output=True, encoding='utf-8')
        (out / 'tests.txt').write_text(r.stdout + r.stderr, encoding='utf-8')
        (out / 'isolation.json').write_text(json.dumps(r.offscreen_report, indent=2), encoding='utf-8')
        print(r.stderr[-2000:])
        return r.returncode

if __name__ == '__main__':
    sys.exit(main())
