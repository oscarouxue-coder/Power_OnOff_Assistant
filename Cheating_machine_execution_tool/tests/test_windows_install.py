"""Temporary filesystem and fake HKCU only. No installer or workbench process."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import zipfile

from run_dutpilot_launcher import start_version
from src.core.host_resource_lock import HostResourceLock
from src.core.setup_package import SETUP_NAME, read_setup
from src.services import windows_install as installer
from src.services.app_update_service import AppUpdateError, AppUpdateService
from src.services.portable_update import PortableUpdate, file_version
from test_app_update import release_payload
from test_portable_update import release_archive


def resources(release, launcher=1):
    data = io.BytesIO(release_archive(release))
    with zipfile.ZipFile(data, 'a') as bundle:
        for name in ('DUTPilot.exe', 'BUILD_INFO.txt', 'THIRD_PARTY_NOTICES.md'):
            bundle.writestr('DUTPilot_portable/' + name, name.encode())
    header = dict(version=release, product='DUTPilot', format=1, launcher=launcher,
                  sha256=hashlib.sha256(data.getvalue()).hexdigest())
    return json.dumps(header).encode(), data.getvalue()


class SetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = base / '中文 目录' / 'DUTPilot'
        self.helper = base / 'helper'
        self.menu = base / 'menu'
        self.desktop = base / 'desktop'
        for directory in (self.menu, self.desktop, self.helper):
            directory.mkdir()
        for name in ('DUTPilot.lnk', 'Uninstall.exe', 'Manager.exe'):
            (self.helper / name).write_bytes(b'DUTPilot.exe')
        self.registry = {}
        self.namespace = 'setup-test-' + base.name
        def isolated(keys, namespace='physical-v1', **options):
            return HostResourceLock(keys, namespace=self.namespace + namespace, **options)
        locks = patch.object(installer, 'HostResourceLock', side_effect=isolated)
        locks.start()
        self.addCleanup(locks.stop)
        def register(root, release):
            self.registry.update(root=root, release=release)
        for key, function in (('registered_root', lambda: self.registry.get('root')),
                              ('register', register), ('unregister', self.registry.clear)):
            context = patch.object(installer, key, side_effect=function)
            context.start()
            self.addCleanup(context.stop)
        self.update = PortableUpdate(self.root)

    def install(self, release='1.4.0', desktop=True):
        with patch('src.core.setup_package._read_resources', return_value=resources(release)):
            installer.maintenance(self.helper, '--dutpilot-install', self.root, self.menu, self.desktop,
                                  'fixture.exe', '1' if desktop else '0', release)

    def uninstall(self):
        installer.maintenance(self.helper, '--dutpilot-uninstall', self.root, self.menu, self.desktop)

    def test_fresh_repair_and_uninstall_keep_unknown_and_changed_files(self):
        self.install()
        self.assertEqual(self.registry['release'], '1.4.0')
        link = self.desktop / 'DUTPilot.lnk'
        self.assertTrue(link.exists())
        self.assertTrue((self.menu / link.name).is_file())
        payload = self.update.payload('1.4.0')
        (payload / 'python39.dll').unlink()
        added = payload / 'project' / 'log.txt'
        added.parent.mkdir()
        added.write_text('keep')
        self.install(desktop=False)
        self.assertFalse(link.exists())
        self.assertTrue((payload / 'python39.dll').exists())
        modified = payload / 'Auto_power_on_off_tool/config/config.ini'
        modified.write_text('edited')
        self.uninstall()
        self.assertEqual(added.read_text(), 'keep')
        self.assertEqual(modified.read_text(), 'edited')
        self.assertFalse((self.root / 'DUTPilot.exe').exists())
        self.assertFalse((self.menu / link.name).exists())
        self.assertEqual(self.registry, {})

    def test_refuses_unmanaged_downgrade_and_active_workspace(self):
        self.root.mkdir(parents=True)
        original = self.root / 'DUTPilot.exe'
        original.write_bytes(b'portable')
        with self.assertRaisesRegex(ValueError, '空目录'):
            self.install()
        self.assertEqual(original.read_bytes(), b'portable')
        original.unlink()
        self.install()
        with self.assertRaisesRegex(ValueError, '禁止降级'):
            self.install('1.3.2')
        with HostResourceLock(['application:dutpilot'], namespace=self.namespace + 'workspace-instance-v1'):
            for operation in (self.install, self.uninstall):
                with self.assertRaisesRegex(RuntimeError, '安全退出'):
                    operation()
        self.assertEqual(file_version(self.root / 'VERSION_INFO.txt'), '1.4.0')

    def test_failed_upgrade_rolls_files_back_and_retry_succeeds(self):
        self.install()
        with patch.object(installer, 'register', side_effect=OSError('locked')):
            with self.assertRaisesRegex(OSError, 'locked'):
                self.install('1.5.0')
        self.assertFalse(self.update.payload('1.5.0').exists())
        self.assertEqual(file_version(self.root / 'VERSION_INFO.txt'), '1.4.0')
        self.assertEqual(self.update.state(), dict(current='1.4.0'))
        self.install('1.5.0')
        self.assertEqual(self.update.state()['pending'], '1.5.0')
        def ack(path, arguments, token, reason):
            self.assertTrue(self.update.acknowledge(path.name, token))
            return Mock(poll=lambda: 0)
        start_version(self.update, [], ack)
        self.assertEqual(self.registry['release'], '1.5.0')
        self.assertEqual(self.update.state()['previous'], '1.4.0')
        self.uninstall()
        self.assertFalse(self.root.exists())

    def test_first_install_failure_can_retry_without_overwriting_portable_shortcut(self):
        old = self.desktop / 'DUTPilot.lnk'
        old.write_bytes(b'portable link')
        new = self.desktop / 'DUTPilot (安装版).lnk'
        with patch.object(installer, 'register', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.install()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(new.exists())
        self.install()
        self.assertTrue(new.is_file())
        self.uninstall()
        self.assertFalse(new.exists())
        self.assertEqual(old.read_bytes(), b'portable link')

    def test_manual_upgrade_failed_trial_reverts_version(self):
        self.install()
        self.install('1.5.0')
        start_version(self.update, [], lambda *args: Mock(poll=lambda: 1))
        self.assertEqual(file_version(self.root / 'VERSION_INFO.txt'), '1.4.0')
        self.assertEqual(self.registry['release'], '1.4.0')
        self.assertEqual(self.update.state()['current'], '1.4.0')

    def test_setup_precedence_download_export_and_nonexecuting_update(self):
        self.install()
        release = release_payload('v1.5.0', SETUP_NAME)
        data = b'fixture setup'
        release['assets'][0]['size'] = len(data)
        release['assets'].extend(release_payload()['assets'])
        client = Mock()
        client.latest_release.return_value = release
        client.read_text_asset.return_value = hashlib.sha256(data).hexdigest() + ' *' + SETUP_NAME
        client.download_asset.side_effect = lambda url, part, cancel, progress: part.write_bytes(data)
        service = AppUpdateService(client)
        result = service.check_for_update('1.4.0')
        self.assertEqual(result.package_asset.name, SETUP_NAME)
        destination = self.update.cache_path('1.5.0', True)
        cancel = threading.Event()
        with patch('src.core.setup_package._read_resources', return_value=resources('1.5.0')), \
                patch('subprocess.Popen') as execute:
            service.download_update(result, destination, cancel)
            self.update.remember(result)
            record = self.update.cached('1.4.0')
            exported = self.update.export(record, self.helper / SETUP_NAME, False, cancel)
            self.assertEqual(exported.read_bytes(), data)
            self.assertEqual(self.update.prepare(record, '1.4.0', cancel), '1.5.0')
            self.assertIn('1.5.0', installer.inventory(self.root)['versions'])
            execute.assert_not_called()
        self.uninstall()
        self.assertFalse(self.root.exists())
        self.assertTrue(exported.exists())

    def test_missing_or_corrupt_setup_never_falls_back(self):
        client = Mock()
        service = AppUpdateService(client)
        release = release_payload('v1.5.0', SETUP_NAME)
        release['assets'].pop()
        release['assets'].extend(release_payload()['assets'])
        client.latest_release.return_value = release
        with self.assertRaisesRegex(AppUpdateError, '缺少附件'):
            service.check_for_update('1.4.0')
        with patch('src.core.setup_package._read_resources', return_value=resources('1.5.0', 2)):
            with self.assertRaisesRegex(ValueError, '手动覆盖'):
                read_setup('fixture', '1.5.0', automatic=True)
            with self.assertRaisesRegex(ValueError, '版本信息'):
                read_setup('fixture', '1.4.0')
        header, payload = resources('1.5.0')
        with patch('src.core.setup_package._read_resources', return_value=(header, payload + b'x')):
            with self.assertRaisesRegex(ValueError, '校验失败'):
                read_setup('fixture', '1.5.0')
