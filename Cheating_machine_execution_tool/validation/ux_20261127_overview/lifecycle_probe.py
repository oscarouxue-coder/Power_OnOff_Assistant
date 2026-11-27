"""Exercise retained production window routes in one synthetic, isolated workspace."""
import atexit
from collections import Counter
import gc
import json
import os
from pathlib import Path
import threading
import time
import unittest
import weakref

import psutil
from PySide6.QtCore import QCoreApplication, QEvent
import shiboken6

from qt_workbench_probe import QtProjectWorkspaceTests


OUT = Path(os.environ['OVERVIEW_EVIDENCE'])
PROCESS = psutil.Process()


def garbage_types():
    return dict(Counter(type(obj).__module__ + '.' + type(obj).__qualname__ for obj in gc.garbage))


def sample(app=None):
    info = dict(rss_bytes=PROCESS.memory_info().rss, process_handles=PROCESS.num_handles(),
                native_threads=PROCESS.num_threads(), python_threads=threading.active_count(),
                garbage_types=garbage_types())
    if app is not None:
        windows = app.topLevelWidgets()
        info.update(qt_top_levels=len(windows), visible_windows=sum(win.isVisible() for win in windows),
                    widgets=len(app.allWidgets()))
    return info


def exit_audit():
    pre = garbage_types()
    collected = gc.collect()
    stats = dict(before=pre, after=garbage_types(), collected=collected, handles=PROCESS.num_handles(),
                 threads=PROCESS.num_threads())
    if os.environ.get('DUTPILOT_GC_TYPES') == '1':
        from src.ui.qt.progress_widgets import _ProgressView
        stats['known_progress_property'] = hex(id(vars(_ProgressView)['paintedProgress']))
        gc.set_debug(gc.DEBUG_UNCOLLECTABLE)
    (OUT / 'exit-gc.json').write_text(json.dumps(stats, indent=2), encoding='utf-8')


atexit.register(exit_audit)


class ExitAudit(unittest.TestCase):
    """Optionally attach the type-only exit audit to an existing regression invocation."""
    def test_gc_observer(self):
        self.assertTrue(gc.isenabled())


class LifecycleEvidence(QtProjectWorkspaceTests):
    def setUp(self):
        self.evidence = {'pid': os.getpid(), 'samples': [], 'initial_process': sample()}
        self.addCleanup(self._closed)
        super().setUp()

    def _closed(self):
        gc.collect()
        self.evidence['workspace_closed'] = self.controller.adapter.closed.is_set() and not self.controller.adapter.thread.is_alive()
        self.evidence['after_cleanup'] = sample(self.app)
        (OUT / 'lifecycle.json').write_text(json.dumps(self.evidence, indent=2), encoding='utf-8')
        self.assertTrue(self.evidence['workspace_closed'])

    def test_repeat_workspace_dialogs(self):
        for number in range(2):
            self.controller.submit('create', self.root / f'life-{number}', f'交替项目 {number}')
            self.wait_for(lambda: len(self.window.projects) == number + 1)
        ids = [project.project_id for project in self.window.projects]
        self.evidence['before_repeats'] = sample(self.app)
        opened = []
        started = time.monotonic()
        for index in range(1, 61):
            owner, other = ids[index % 2], ids[(index + 1) % 2]
            self.window.select_project(owner)
            self.wait_for(lambda: self.window.selected_project == owner and self.window.ai_chat_action.isEnabled())
            self.window.ai_chat_action.trigger()
            self.wait_for(lambda: owner in self.controller.ai_chat.windows and
                          self.controller.ai_chat.windows[owner].view is not None)
            chat = self.controller.ai_chat.windows[owner]
            self.wait_for(self.window.detail.channel_edit_button.isEnabled)
            self.window.detail.channel_edit_button.click()
            self.wait_for(lambda: owner in self.controller.configuration_editors and
                          not self.controller.configuration_editors[owner].resources_refreshing)
            editor = self.controller.configuration_editors[owner]
            self.assertTrue(chat.isVisible() and editor.isVisible())
            opened.extend((weakref.ref(chat), weakref.ref(editor)))
            self.window.select_project(other)
            self.assertEqual(self.window.selected_project, other)
            self.assertEqual(chat.project_id, owner)
            self.assertEqual(self.controller.configuration_editors[owner], editor)
            self.assertTrue(chat.close() and editor.close())
            self.wait_for(lambda: owner not in self.controller.ai_chat.windows and
                          owner not in self.controller.configuration_editors and
                          not self.controller.adapter._executions[owner].editor_open)
            del chat, editor
            self.window.show_dashboard()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()
            if index in (1, 5) or index % 10 == 0:
                gc.collect()
                after = sample(self.app)
                after.update(cycle=index, elapsed=round(time.monotonic() - started, 3),
                    surviving_native_dialogs=sum(r() is not None and shiboken6.isValid(r()) for r in opened),
                    surviving_python_wrappers=sum(r() is not None for r in opened))
                self.evidence['samples'].append(after)
                self.assertEqual(after['surviving_native_dialogs'], 0)
                self.assertEqual(after['visible_windows'], 1)
        self.evidence['cycles'] = index
        self.evidence['dialogs_opened_and_closed'] = len(opened)
