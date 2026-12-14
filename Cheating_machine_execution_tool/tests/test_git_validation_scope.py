import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from git_validation_scope import quick_scope


class ScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        environment = patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Test fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'core.hooksPath', '.git/no-hooks')
        (self.root / 'README.md').write_text('before\n')
        (self.root / 'runtime.py').write_text('value = 1\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture initial')

    def git(self, *args):
        p = subprocess.run(['git', '-C', str(self.root), *args], env=self.env, capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)

    def stage(self, path, value):
        (self.root / path).write_text(value)
        self.git('add', path)

    def test_main_and_other_branches_use_staged_documents(self):
        self.stage('README.md', 'after\n')
        for branch in ('main', 'dev/docs/demo', 'release/demo', 'feature/文档'):
            with self.subTest(branch=branch):
                if branch != 'main':
                    self.git('switch', '-c', branch)
                scope = quick_scope(self.root)
                self.assertEqual(scope['branch'], 'refs/heads/' + branch)
                self.assertEqual(scope['staged'], ['README.md'])

    def test_release_records_are_quick_on_main(self):
        docs = ['ACCEPTANCE_BASELINE.md', 'DEVELOPMENT_LOG.md', 'PROJECT_STATUS.md',
                'docs/WINDOWS_INSTALLER_ACCEPTANCE.md']
        (self.root / 'docs').mkdir()
        for name in docs:
            self.stage(name, 'before\n')
        self.git('commit', '-qm', 'existing records')
        for name in docs:
            self.stage(name, 'after\n')
        self.assertEqual(quick_scope(self.root)['staged'], sorted(docs))

    def test_mixed_commit_requires_full_but_following_document_is_quick(self):
        self.git('switch', '-c', 'feature/demo')
        self.stage('runtime.py', 'value = 2\n')
        self.stage('README.md', 'after\n')
        self.assertIsNone(quick_scope(self.root))
        self.git('commit', '-qm', 'fixture runtime')
        self.stage('README.md', 'followup\n')
        self.assertEqual(quick_scope(self.root)['staged'], ['README.md'])

    def test_doc_rename_requires_both_paths_to_be_documentation(self):
        (self.root / 'docs').mkdir()
        self.git('mv', 'README.md', 'docs/说明.md')
        self.assertEqual(quick_scope(self.root)['staged'], ['README.md', 'docs/说明.md'])
        self.git('mv', 'runtime.py', 'docs/moved.md')
        self.assertIsNone(quick_scope(self.root))

    def test_runtime_markdown_unknown_files_and_mixed_inputs_require_full(self):
        for path in ('Cheating_machine_execution_tool/assets/ai_skills/demo/SKILL.md',
                     'Cheating_machine_execution_tool/tests/fixture.md',
                     'docs/build.py', 'docs/example.md.ps1', 'unknown/file.md'):
            with self.subTest(path=path):
                (self.root / path).parent.mkdir(parents=True, exist_ok=True)
                self.stage(path, 'data\n')
                self.assertIsNone(quick_scope(self.root))
                self.git('rm', '-f', path)

    def test_executable_mode_change_requires_full(self):
        self.git('update-index', '--chmod=+x', 'README.md')
        self.assertIsNone(quick_scope(self.root))

    def test_merge_marker_forces_full(self):
        self.git('switch', '-c', 'dev/docs/demo')
        self.stage('README.md', 'after\n')
        (self.root / '.git/MERGE_HEAD').write_text('fixture\n')
        self.assertIsNone(quick_scope(self.root))

    def test_detached_head_forces_full(self):
        self.git('switch', '--detach')
        self.stage('README.md', 'after\n')
        self.assertIsNone(quick_scope(self.root))

    def test_deleted_doc_is_quick(self):
        self.git('switch', '-c', 'dev/docs/demo')
        self.git('rm', 'README.md')
        self.assertEqual(quick_scope(self.root)['staged'], ['README.md'])

    def test_missing_main_forces_full(self):
        self.git('switch', '-c', 'dev/docs/demo')
        self.git('branch', '-D', 'main')
        self.stage('README.md', 'after\n')
        self.assertIsNone(quick_scope(self.root))

    def test_ignored_unknown_source_forces_full(self):
        self.stage('.gitignore', 'Cheating_machine_execution_tool/src/ignored.py\n'
                   'Cheating_machine_execution_tool/Auto_power_on_off_tool/ignored.py\n')
        self.git('commit', '-qm', 'fixture ignored file rule')
        self.git('switch', '-c', 'dev/docs/demo')
        self.stage('README.md', 'after\n')
        for folder in ('src', 'Auto_power_on_off_tool'):
            with self.subTest(folder=folder):
                ignored = self.root / 'Cheating_machine_execution_tool' / folder / 'ignored.py'
                ignored.parent.mkdir(parents=True)
                ignored.write_text('value = 1\n')
                self.assertIsNone(quick_scope(self.root))
                ignored.unlink()


if __name__ == '__main__':
    unittest.main()
