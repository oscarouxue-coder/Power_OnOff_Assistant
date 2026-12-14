"""Opt-in NSIS archive probe in the locked packaging environment. No EXE launch."""
from pathlib import Path
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from scripts.build_setup import PROJECT, compile_setup, compiler, verify_uninstaller
from scripts.packaging_layout import stage_launcher, write_portable_zip
from scripts.package_size import check_launcher, size_report
from src.core.setup_package import SETUP_NAME, read_setup
from src.services import windows_install
from src.services.app_update_service import AppUpdateService
from src.services.portable_update import PortableUpdate
from test_app_update import release_payload
from test_windows_install import resources


class SetupArchiveProbe(unittest.TestCase):
    def test_isolated_launcher_dependency_graph(self):
        from PyInstaller.config import CONF
        from PyInstaller.depend.analysis import initialize_modgraph
        with tempfile.TemporaryDirectory() as temp:
            entry = stage_launcher(PROJECT, Path(temp))
            with patch.dict(CONF, workpath=temp, pathex=[str(entry.parent)]):
                graph = initialize_modgraph(excludes=['numpy', 'lxml', 'PyQt5', 'PySide6', 'tkinter'],
                                            user_hook_dirs=[])
                graph.path = [str(entry.parent), str(PROJECT)] + graph.path
                graph.add_script(str(entry))
                names = [node.identifier for node in graph.flatten()
                         if type(node).__name__ not in ('MissingModule', 'ExcludedModule')]
                check_launcher(names, [])

    def test_each_stub_has_only_the_verified_zip_manager(self):
        with tempfile.TemporaryDirectory(prefix='安装验证 ') as temp:
            folder = Path(temp).resolve()
            tool = compiler(folder)
            portable = folder / 'DUTPilot_portable'
            payload = portable / 'versions/1.4.0'
            payload.mkdir(parents=True)
            (payload / 'DUTPilot.exe').write_bytes(b'fixture')
            launcher = portable / 'DUTPilot.exe'
            manager = os.urandom(2 * 1024 * 1024)
            launcher.write_bytes(manager)
            archive = folder / 'test.zip'
            write_portable_zip(portable, archive)
            result = compile_setup(tool, folder, folder, '1.4.0', archive, launcher,
                                   PROJECT / 'assets/icons/DUTPilot-01.ico')
            result.update(zip_bytes=archive.stat().st_size, product_version='1.4.0', exe_bytes=len(manager))
            report = size_report(archive, result, None)
            self.assertLess(report['installer_overhead_bytes'], len(manager))
            setup = folder / SETUP_NAME
            for path in (setup, folder / 'uninstaller.bin'):
                stream, meta = read_setup(path, '1.4.0', automatic=True)
                stream.seek(result['manager_offset'])
                self.assertEqual(stream.read(result['manager_bytes']), manager)
                self.assertEqual(path.read_bytes().count(manager), 1)
            with setup.open('r+b') as out:
                out.seek(-4, 2)
                byte = out.read(1)[0]
                out.seek(-1, 1)
                out.write(bytes([byte ^ 1]))
            with self.assertRaisesRegex(ValueError, 'CRC'):
                verify_uninstaller(setup, folder / 'bad.bin', '1.4.0', archive, meta, launcher)

    def test_compile_archives_and_read_real_resources_without_running_installers(self):
        with tempfile.TemporaryDirectory(prefix='安装验证 ') as temp:
            folder = Path(temp).resolve()
            tool = compiler(folder)
            helper = folder / 'helper'
            helper.mkdir()
            for name in ('Manager.exe', 'DUTPilot.lnk', 'Uninstall.exe'):
                (helper / name).write_bytes(b'DUTPilot.exe')
            root = folder / 'App'
            links = dict(menu=folder / 'start.lnk', desktop=folder / 'desktop.lnk')
            archive = folder / 'test.zip'
            setup = folder / SETUP_NAME
            icon = PROJECT / 'assets/icons/DUTPilot-01.ico'

            def build(release):
                archive.write_bytes(resources(release)[1])
                compile_setup(tool, folder, folder, release, archive, helper / 'Manager.exe', icon)

            with patch.object(windows_install, 'registered_root', return_value=None) as location, \
                    patch.object(windows_install, 'register'), patch.object(windows_install, 'unregister'):
                build('1.4.0')
                windows_install.install(root, helper, links, setup, True, '1.4.0')
                location.return_value = root
                build('1.5.0')
                client = Mock()
                client.latest_release.return_value = release_payload('v1.5.0', SETUP_NAME)
                client.latest_release.return_value['assets'][0]['size'] = setup.stat().st_size
                client.read_text_asset.return_value = setup.with_suffix('.exe.sha256.txt').read_text('ascii')
                client.download_asset.side_effect = lambda url, path, cancel, report: path.write_bytes(setup.read_bytes())
                service = AppUpdateService(client)
                update = PortableUpdate(root)
                info = service.check_for_update('1.4.0')
                cancel = threading.Event()
                cache = update.cache_path('1.5.0', True)
                with patch('subprocess.Popen') as launch:
                    service.download_update(info, cache, cancel)
                    update.remember(info)
                    record = update.cached('1.4.0')
                    self.assertEqual(update.prepare(record, '1.4.0', cancel), '1.5.0')
                    with cache.open('ab') as out:
                        out.write(b'bad')
                    with self.assertRaisesRegex(ValueError, 'SHA256'):
                        update.prepare(record, '1.4.0', cancel)
                    windows_install.uninstall(root, links)
                    launch.assert_not_called()
                self.assertTrue(cache.exists())
                self.assertFalse((root / 'DUTPilot.exe').exists())
