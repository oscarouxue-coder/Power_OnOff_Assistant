import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.services.workspace_chat_files import MAX_BYTES, read_result_file, save_result_file


class WorkspaceChatFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        project = self.root / 'project'
        self.logs = project / 'logs'
        self.logs.mkdir(parents=True)
        self.history = project / 'history'
        self.history.mkdir()
        self.workspace = SimpleNamespace(directory=self.root, projects=SimpleNamespace(
            opened={'p': SimpleNamespace(root=project, history=self.history)}))

    def test_reads_open_project_and_saves_a_new_scrubbed_report(self):
        log = self.logs / '最近挂测.log'
        log.write_text('DUT02 READY\npassword=sample-private-value\nrepeated sample-private-value\n'
                       'Authorization: Bearer sample-private-token\n', encoding='utf-8')
        data = read_result_file(self.workspace, str(log))
        self.assertIn('DUT02 READY', data)
        self.assertNotIn('sample-private', data)
        report = Path(save_result_file(self.workspace, '挂测结果.md', data))
        self.assertEqual(report, self.root / 'chat_reports' / '挂测结果.md')
        self.assertEqual(read_result_file(self.workspace, report.name), data)
        with self.assertRaises(FileExistsError):
            save_result_file(self.workspace, report.name, 'different content')
        self.assertEqual(report.read_bytes().decode('utf-8'), data)
        self.assertEqual(set(report.parent.iterdir()), {report})

    def test_rejects_traversal_link_and_unsafe_win32_names(self):
        external = self.root / 'private.log'
        external.write_text('private', encoding='utf-8')
        for bad in (external, self.logs / '..' / 'private.log', r'\\server\share\result.txt',
                    'result.md:stream', 'NUL.txt', 'wrong.csv'):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                read_result_file(self.workspace, bad)
        for name in ('../outside.md', 'name.txt:ads', 'bad.log', 'NUL.txt', 'two/nested.txt'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                save_result_file(self.workspace, name, 'report')
        os.link(external, self.logs / 'link.log')
        with self.assertRaises(ValueError):
            read_result_file(self.workspace, self.logs / 'link.log')
        linked = self.root / 'chat_reports'
        linked.symlink_to(self.logs, target_is_directory=True)
        with self.assertRaises(ValueError):
            save_result_file(self.workspace, 'outside.md', 'report')
        self.assertFalse((self.logs / 'outside.md').exists())

    def test_reads_bounded_text_and_rejects_binary(self):
        file = self.history / '结果.txt'
        file.write_bytes(b'completed\n' + b'x' * MAX_BYTES)
        data = read_result_file(self.workspace, file)
        self.assertIn('completed', data)
        self.assertIn('128 KiB', data)
        self.assertLess(len(data), 90)
        file.write_bytes(b'abc\x00ddd')
        with self.assertRaises(ValueError):
            read_result_file(self.workspace, file)

    def test_windows_report_directory_is_pinned_during_publication(self):
        if os.name != 'nt':
            return
        rename = os.rename
        def publish(source, destination):
            with self.assertRaises(PermissionError):
                rename(source.parent, self.root / 'displaced')
            return rename(source, destination)
        with patch('src.services.workspace_chat_files.os.rename', side_effect=publish):
            saved = save_result_file(self.workspace, 'receipt.txt', 'actual result')
        self.assertEqual(Path(saved).read_text(encoding='utf-8'), 'actual result')
