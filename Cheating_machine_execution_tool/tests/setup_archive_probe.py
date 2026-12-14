"""Opt-in NSIS archive probe in the locked packaging environment. No EXE launch."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from scripts.build_setup import PROJECT, compile_setup, compiler
from src.core.setup_package import SETUP_NAME
from src.services import windows_install
from src.services.app_update_service import AppUpdateService
from src.services.portable_update import PortableUpdate
from test_app_update import release_payload
from test_windows_install import resources


class SetupArchiveProbe(unittest.TestCase):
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
