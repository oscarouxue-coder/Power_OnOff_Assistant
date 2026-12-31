"""Exercise both project layouts and recover interrupted moves without device I/O."""
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.core.host_resource_lock import HostResourceLock
from src.models.project import FORMAT_VERSION, LAYOUT_JOURNAL, LEGACY_FORMAT_VERSION, PROJECT_FILE, project_asset_path
from src.services import project_layout_migration as migration
from src.services.ai_project_store import project_directory
from src.services.project_status_service import ProjectStatusService
from src.services.project_store import ProjectStore, atomic_json
from src.services.workspace_chat_files import read_result_file


SOURCE = Path(__file__).resolve().parents[1]


def make_legacy_project(directory):
    store = ProjectStore(SOURCE)
    context = store.create(directory, '旧版临时项目')
    store.close(context)
    for child in context.data_root.iterdir():
        child.rename(context.root / child.name)
    context.data_root.rmdir()
    atomic_json(context.root / PROJECT_FILE, {**asdict(context.identity), 'format_version': LEGACY_FORMAT_VERSION})
    return context.root / PROJECT_FILE


class ProjectLayoutMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.manifest = make_legacy_project(self.root / '临时挂测')
        self.logs = []
        self.store = ProjectStore(SOURCE, self.logs.append)
        self.addCleanup(self.close_projects)

    def close_projects(self):
        for context in tuple(self.store.opened.values()):
            self.store.close(context)

    def populate(self):
        context = self.store.open(self.manifest)
        run = self.store.snapshot(context)
        saved_run = json.loads((run / 'run.json').read_text(encoding='utf-8'))
        atomic_json(run / 'run.json', dict(saved_run, owner='original-job', state='failed', operation='aging.start'))
        (context.config_dir / 'remaining-draft.txt').write_bytes(b'unsaved configuration')
        self.store.save(context)
        (context.config_dir / 'remaining-draft.txt').write_bytes(b'draft awaiting review')
        (run / 'Auto_power_on_off_tool/test_results').mkdir()
        (run / 'Auto_power_on_off_tool/test_results/batch.txt').write_bytes(b'original batch evidence')
        (context.history / 'ai').mkdir()
        with sqlite3.connect(str(context.history / 'ai/diagnostics.sqlite3')) as db:
            db.execute('CREATE TABLE sample(value)')
            db.execute('INSERT INTO sample VALUES (?)', ('原始会话',))
        context.ui.mkdir()
        (context.ui / 'serial.json').write_text('{"geometry": "1000x650+50+50"}', encoding='utf-8')
        for name in ('logs', 'inputs'):
            (context.root / name).mkdir()
            (context.root / name / 'original.txt').write_bytes(b'kept in place')
        self.store.close(context)
        return context, run

    def test_conversion_keeps_draft_saved_revisions_run_and_history_then_reopens(self):
        before, run = self.populate()
        contents = {path.relative_to(before.root): path.read_bytes() for path in before.root.rglob('*')
                    if path.is_file() and path != self.manifest}
        fixed_ids = {name: (before.root / name).stat().st_ino for name in ('logs', 'inputs')}
        self.assertIn('已整理', migration.migrate_project_layout(self.store, self.manifest))
        self.assertEqual({node.name for node in before.root.iterdir()}, {PROJECT_FILE, 'data', 'logs', 'inputs'})
        self.assertEqual({name: (before.root / name).stat().st_ino for name in fixed_ids}, fixed_ids)
        for relative, value in contents.items():
            base = before.root if relative.parts[0] in fixed_ids else before.root / 'data'
            self.assertEqual((base / relative).read_bytes(), value, relative)
        project = self.store.open(self.manifest)
        self.assertEqual(project.identity.format_version, FORMAT_VERSION)
        self.assertEqual(project.identity.project_id, before.identity.project_id)
        self.assertEqual(project.identity.revision, before.identity.revision)
        self.assertTrue(self.store.dirty(project))
        self.assertEqual(project_directory(project.working_root), project.history / 'ai')
        old = project.runs / run.name / 'run.json'
        ledger = ProjectStatusService()
        ledger.attach(project)
        original_job = ledger.records['original-job']
        self.assertEqual(original_job['_path'], old)
        self.assertEqual(original_job['state'], 'failed')
        self.assertNotEqual(original_job['revision'], project.identity.revision)
        new_run = self.store.snapshot(project)
        self.assertEqual(new_run.parent, project.runs)
        self.assertEqual(json.loads(new_run.joinpath('run.json').read_text())['revision'], project.identity.revision)
        self.store.close(project)
        self.assertIn('已使用', migration.migrate_project_layout(self.store, self.manifest))

    def test_new_project_and_duplicate_use_data_while_open_and_save_keep_legacy(self):
        legacy = self.store.open(self.manifest)
        self.store.save(legacy)
        self.assertEqual(legacy.identity.format_version, LEGACY_FORMAT_VERSION)
        self.assertEqual(legacy.config_dir.parts[-3], 'draft')
        self.assertEqual(legacy.runs.parent, legacy.root)
        copy = self.store.duplicate(legacy, self.root / '副本')
        self.assertEqual({entry.name for entry in copy.root.iterdir()}, {'data', PROJECT_FILE})
        self.assertNotEqual(copy.identity.project_id, legacy.identity.project_id)
        self.assertEqual(copy.identity.format_version, FORMAT_VERSION)
        self.assertEqual(copy.saved_root.parent, copy.root / 'data/revisions')

    def test_open_project_external_lease_or_orphan_worker_blocks_before_modification(self):
        project = self.store.open(self.manifest)
        with self.assertRaisesRegex(ValueError, '关闭该项目'):
            migration.migrate_project_layout(self.store, self.manifest)
        self.store.close(project)
        with HostResourceLock(['project:' + project.identity.project_id], reentrant=False):
            with self.assertRaisesRegex(ValueError, '关闭该项目'):
                migration.migrate_project_layout(self.store, self.manifest)
        from src.services.power_worker_lifetime import ACTIVE
        with patch('src.services.power_worker_lifetime.power_worker_notice', return_value=ACTIVE):
            with self.assertRaisesRegex(ValueError, ACTIVE):
                migration.migrate_project_layout(self.store, self.manifest)
        self.assertFalse((project.root / LAYOUT_JOURNAL).exists())
        self.assertEqual(self.store.read_saved_context(self.manifest).identity, project.identity)

    def test_permission_error_after_partial_move_rolls_back(self):
        project, run = self.populate()
        move = migration._move
        def denied(source, target):
            if source == project.revisions:
                raise PermissionError('fixture denied')
            move(source, target)
        with patch.object(migration, '_move', side_effect=denied):
            with self.assertRaisesRegex(ValueError, '已恢复旧目录'):
                migration.migrate_project_layout(self.store, self.manifest)
        self.assertTrue(run.is_dir())
        self.assertTrue(project.config_dir.is_dir())
        self.assertFalse((project.root / 'data').exists())
        self.assertFalse((project.root / LAYOUT_JOURNAL).exists())
        self.assertEqual(self.store.read_saved_context(self.manifest).identity, project.identity)

    def test_interruption_before_manifest_commit_blocks_open_and_recovers_on_retry(self):
        project, run = self.populate()
        def interrupted(path, value):
            if path == self.manifest and value['format_version'] == FORMAT_VERSION:
                raise KeyboardInterrupt
            atomic_json(path, value)
        with patch.object(migration, 'atomic_json', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                migration.migrate_project_layout(self.store, self.manifest)
        self.assertTrue((project.root / 'data/runs' / run.name).is_dir())
        with self.assertRaisesRegex(ValueError, '整理尚未完成'):
            self.store.open(self.manifest)
        self.assertIn('已恢复旧目录', migration.migrate_project_layout(self.store, self.manifest))
        self.assertTrue(run.is_dir())
        self.assertEqual(self.store.read_saved_context(self.manifest).identity, project.identity)

    def test_recovery_never_overwrites_a_collision(self):
        project, _ = self.populate()
        move = migration._move
        def interrupted(source, target):
            if source == project.history:
                raise KeyboardInterrupt
            move(source, target)
        with patch.object(migration, '_move', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                migration.migrate_project_layout(self.store, self.manifest)
        project.working_root.mkdir()
        marker = project.working_root / 'user.txt'
        marker.write_bytes(b'user entry')
        with self.assertRaisesRegex(ValueError, '已保留现场'):
            migration.migrate_project_layout(self.store, self.manifest)
        self.assertEqual(marker.read_bytes(), b'user entry')
        self.assertTrue((project.root / LAYOUT_JOURNAL).exists())

    def test_interruption_after_commit_keeps_new_layout_and_finalizes_on_retry(self):
        project, run = self.populate()
        with patch.object(migration, '_recover', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                migration.migrate_project_layout(self.store, self.manifest)
        self.assertTrue((project.root / LAYOUT_JOURNAL).is_file())
        self.assertIn('已整理', migration.migrate_project_layout(self.store, self.manifest))
        reopened = self.store.open(self.manifest)
        self.assertEqual(reopened.identity.format_version, FORMAT_VERSION)
        self.assertTrue((reopened.runs / run.name / 'run.json').is_file())

    def test_existing_data_directory_is_never_repurposed(self):
        project = self.store.read_saved_context(self.manifest)
        unrelated = project.root / 'data'
        unrelated.mkdir()
        marker = unrelated / 'user.txt'
        marker.write_bytes(b'user data')
        with self.assertRaisesRegex(ValueError, '已存在同名目录'):
            migration.migrate_project_layout(self.store, self.manifest)
        self.assertEqual(marker.read_bytes(), b'user data')
        self.assertFalse((project.root / LAYOUT_JOURNAL).exists())

    def test_saved_project_paths_resolve_and_external_paths_keep_their_location(self):
        project, _ = self.populate()
        previous = project.history / 'evidence.txt'
        previous.write_text('原项目证据', encoding='utf-8')
        external = self.root / 'external' / 'history' / 'evidence.txt'
        migration.migrate_project_layout(self.store, self.manifest)
        context = self.store.open(self.manifest)
        asset = context.config_dir / 'sample_upgrade_settings.ini'
        current = context.history / 'evidence.txt'
        self.assertEqual(project_asset_path(asset, str(previous)), str(current))
        self.assertEqual(project_asset_path(asset, 'history/evidence.txt'), str(current))
        self.assertEqual(project_asset_path(asset, str(external)), str(external))
        workspace = SimpleNamespace(directory=self.root / 'workspace', projects=self.store)
        self.assertEqual(read_result_file(workspace, previous), '原项目证据')
        with self.assertRaises(ValueError):
            read_result_file(workspace, external)
