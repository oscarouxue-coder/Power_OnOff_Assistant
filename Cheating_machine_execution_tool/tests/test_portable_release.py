import configparser
from contextlib import redirect_stdout
import io
import os
import runpy
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.create_portable_config import PORTABLE_CONFIG_NAMES, create_portable_config


class PortableReleaseConfigTests(unittest.TestCase):
    def _write_source_configs(self, source: Path) -> None:
        source.mkdir(parents=True)
        (source / "config.ini").write_text(
            """[config]
test_project = test_project_config.ini
[ui_defaults]
selected_profile = TEST_PROJECT
[dingtalk_config]
dingtalk_flag = 1
webhook = https://example.invalid/current-webhook
secret = current-dingtalk-secret
at_all = 1
[remote_config]
remote_tool_name = current-remote-tool
remote_identification_code = current-remote-id
remote_verification_code = current-remote-code
[Emails]
emails = current@example.invalid
""",
            encoding="utf-8",
        )
        (source / "network_card_ip.ini").write_text(
            """[power_supply]
serial_port = COM102
[channel_8]
adapter_alias = current-vlan-adapter
serial_port = COM13
network_card_ip = 192.0.2.108
""",
            encoding="utf-8",
        )
        (source / "onu_registration.ini").write_text(
            """[onu_registration]
olt_ip = 192.0.2.10
source_ip = 192.0.2.20
username = current-olt-user
password = current-olt-password
olt_family = C600
c300_olt_ip = 192.0.2.30
c300_source_ip = 192.0.2.40
c300_username = current-c300-user
c300_password = current-c300-password
c600_olt_ip = 192.0.2.50
c600_source_ip = 192.0.2.60
c600_username = current-c600-user
c600_password = current-c600-password
c600_onu_id = 55
c600_onu_type = NP7287XGS
c600_real_speed = auto
c600_services = 1,170
""",
            encoding="utf-8",
        )
        (source / "sample_upgrade_settings.ini").write_text(
            """[sample_upgrade]
upgrade_mode = 全包升级
username = current-upgrade-user
password = current-upgrade-password
firmware_path = C:/current-pc/firmware.bin
parameter_initial_username = current-parameter-user
parameter_initial_password = current-parameter-password
parameter_table_path = C:/current-pc/parameters.xlsx
""",
            encoding="utf-8",
        )
        template = """[telnet]
request_url = http://192.168.1.1
port = 23
user = current-dut-user
password = current-dut-password
[order]
echo ready = ready
[connect_wifi]
choose_wireless_card = 1
wireless_card_name = current-wifi-adapter
[project_info]
project_name = current-project
software_version = current-version
internal_software_version = current-internal-version
onu_compile_time = current-compile-time
"""
        (source / "test_project_config.default.ini").write_text(template, encoding="utf-8")
        (source / "test_project_config.ini").write_text(template, encoding="utf-8")

    @staticmethod
    def _load(path: Path) -> configparser.RawConfigParser:
        parser = configparser.RawConfigParser(interpolation=None)
        parser.read(path, encoding="utf-8")
        return parser

    def test_portable_config_removes_secrets_and_machine_bindings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            destination = root / "portable"
            self._write_source_configs(source)

            created = create_portable_config(source, destination)

            self.assertEqual({path.name for path in created}, set(PORTABLE_CONFIG_NAMES))
            self.assertEqual(
                {path.name for path in destination.iterdir()},
                set(PORTABLE_CONFIG_NAMES),
            )
            bundled_text = "\n".join(path.read_text(encoding="utf-8") for path in created)
            for forbidden in (
                "current-webhook",
                "current-dingtalk-secret",
                "current-remote-id",
                "current@example.invalid",
                "current-olt-user",
                "current-olt-password",
                "current-upgrade-user",
                "current-upgrade-password",
                "C:/current-pc",
                "current-dut-user",
                "current-dut-password",
                "current-vlan-adapter",
                "current-wifi-adapter",
                "COM102",
                "COM13",
                "192.0.2.",
                "current-project",
            ):
                self.assertNotIn(forbidden, bundled_text)

            main = self._load(destination / "config.ini")
            self.assertEqual(main.get("dingtalk_config", "dingtalk_flag"), "0")
            self.assertEqual(main.get("dingtalk_config", "webhook"), "")
            self.assertEqual(main.get("remote_config", "remote_identification_code"), "")
            self.assertEqual(main.get("Emails", "emails"), "")

            network = self._load(destination / "network_card_ip.ini")
            self.assertEqual(network.sections(), ["power_supply"])
            self.assertEqual(network.get("power_supply", "serial_port"), "")

            onu = self._load(destination / "onu_registration.ini")
            self.assertEqual(onu.get("onu_registration", "c600_password"), "")
            self.assertEqual(onu.get("onu_registration", "c600_source_ip"), "")
            self.assertEqual(onu.get("onu_registration", "c600_onu_id"), "")
            self.assertEqual(onu.get("onu_registration", "c600_services"), "1,170")

            upgrade = self._load(destination / "sample_upgrade_settings.ini")
            self.assertEqual(upgrade.get("sample_upgrade", "firmware_path"), "")
            self.assertEqual(upgrade.get("sample_upgrade", "parameter_table_path"), "")

            project = self._load(destination / "test_project_config.ini")
            self.assertEqual(project.get("telnet", "user"), "")
            self.assertEqual(project.get("telnet", "password"), "")
            self.assertEqual(project.get("connect_wifi", "wireless_card_name"), "")
            self.assertEqual(project.get("project_info", "project_name"), "")
            self.assertEqual(project.get("order", "echo ready"), "ready")

    def test_destination_cannot_replace_live_source_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "config"
            self._write_source_configs(source)

            with self.assertRaisesRegex(ValueError, "不能与当前运行配置目录相同"):
                create_portable_config(source, source)

    def test_nonempty_destination_is_refused_without_deleting_existing_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            destination = root / "portable"
            self._write_source_configs(source)
            destination.mkdir()
            marker = destination / "keep-me.txt"
            marker.write_text("existing", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "输出目录必须为空"):
                create_portable_config(source, destination)

            self.assertEqual(marker.read_text(encoding="utf-8"), "existing")


class PackageSizeTests(unittest.TestCase):
    def test_only_launcher_is_stored_and_threshold_is_advisory(self):
        from scripts.packaging_layout import write_portable_zip, launcher_slice, LAUNCHER_ENTRY
        from scripts.package_size import TARGET, size_report, print_sizes, python_sizes
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'DUTPilot_portable'
            payload = directory / 'versions/1.5.0'
            (payload / 'PySide6').mkdir(parents=True)
            (payload / 'PySide6/Qt6Core.dll').write_bytes(b'qt' * 100)
            launcher = directory / 'DUTPilot.exe'
            launcher.write_bytes(b'manager')
            (payload / 'DUTPilot.exe').write_bytes(b'main' * 100)
            for i in range(12):
                (payload / f'{i}.txt').write_text('file')
            archive = directory.with_suffix('.zip.pending')
            write_portable_zip(directory, archive)
            offset, length = launcher_slice(archive, launcher)
            self.assertEqual(archive.read_bytes()[offset:offset+length], b'manager')
            with zipfile.ZipFile(archive) as bundle:
                self.assertEqual([info.filename for info in bundle.infolist()
                                  if not info.is_dir() and info.compress_type == zipfile.ZIP_STORED],
                                 [LAUNCHER_ENTRY])
                qt = bundle.getinfo('DUTPilot_portable/versions/1.5.0/PySide6/Qt6Core.dll')
            data = dict(product_version='1.5.0', manager_bytes=length, exe_bytes=length,
                        zip_bytes=archive.stat().st_size, setup_bytes=TARGET,
                        setup_archive_verified=True, uninstall_archive_verified=True)
            self.assertFalse(size_report(archive, data, None)['over_target'])
            data['setup_bytes'] += 1
            report = size_report(archive, data, dict(version='1.4.0', setup_bytes=TARGET + 10))
            self.assertTrue(report['over_target'])
            self.assertEqual(report['delta_bytes'], -9)
            self.assertEqual(report['pyside6_bytes'], qt.compress_size)
            self.assertEqual(len(report['largest_zip_entries']), 10)
            packages = python_sizes({'lark_oapi.ws': (0, 0, 20), 'lark_oapi.api': (0, 20, 70)})
            self.assertEqual(packages, {'lark_oapi': 90})
            with redirect_stdout(io.StringIO()) as output:
                print_sizes(report, packages)
            self.assertIn('WARNING', output.getvalue())
            self.assertIn('lark_oapi', output.getvalue())
            data['uninstall_archive_verified'] = False
            with self.assertRaises(ValueError):
                size_report(archive, data, None)

    def test_refuses_ambiguous_compressed_or_mismatched_launcher(self):
        from scripts.packaging_layout import launcher_slice, LAUNCHER_ENTRY
        with tempfile.TemporaryDirectory() as temp:
            launcher = Path(temp) / 'manager'
            launcher.write_bytes(b'manager')
            archive = Path(temp) / 'test.zip'
            for case in ('duplicate', 'compressed', 'different', 'header'):
                with self.subTest(case=case):
                    with zipfile.ZipFile(archive, 'w') as bundle:
                        bundle.writestr(LAUNCHER_ENTRY, b'other' if case == 'different' else b'manager',
                                        zipfile.ZIP_DEFLATED if case == 'compressed' else zipfile.ZIP_STORED)
                        if case == 'duplicate':
                            bundle.writestr(LAUNCHER_ENTRY.lower(), b'manager')
                    if case == 'header':
                        with archive.open('r+b') as stream:
                            stream.seek(8)
                            stream.write(b'\x08')
                    with self.assertRaises(ValueError):
                        launcher_slice(archive, launcher)

    def test_forbid_launcher_dependency_regressions(self):
        from scripts.packaging_layout import LAUNCHER_MODULES
        from scripts.package_size import check_launcher
        check_launcher(LAUNCHER_MODULES, ['python39.dll', 'libcrypto-1_1.dll'])
        for name in ('paramiko', 'openpyxl.reader', 'lark_oapi', 'src.services.serial_upgrade_service'):
            with self.assertRaisesRegex(ValueError, 'Unexpected'):
                check_launcher([*LAUNCHER_MODULES, name], [])
        with self.assertRaisesRegex(ValueError, 'Unexpected'):
            check_launcher(LAUNCHER_MODULES, ['cryptography/hazmat/bindings/_rust.pyd'])
        with self.assertRaisesRegex(ValueError, 'missing'):
            check_launcher(LAUNCHER_MODULES[:-1], [])


class PortableReleaseBuildScriptTests(unittest.TestCase):
    def test_standard_environment_rejects_global_python_or_wrong_platform(self):
        from scripts import check_build_environment as checker
        with patch.object(sys, "platform", "win32"), patch.object(sys, "version_info", (3, 9, 10)), patch.object(sys, "prefix", sys.base_prefix):
            with self.assertRaisesRegex(ValueError, "isolated"):
                checker.check_environment()
        with patch.object(sys, "version_info", (3, 12, 0)):
            with self.assertRaisesRegex(ValueError, "3.9.10"):
                checker.check_environment()

    def test_standard_environment_checks_lock_extras_and_hidden_heavy_modules(self):
        from scripts import check_build_environment as checker
        expected = checker.locked_versions(PROJECT_ROOT)
        installed = [types.SimpleNamespace(metadata={"Name": name}, version=version) for name, version in expected.items()]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
            with patch.object(sys, "platform", "win32"), patch.object(sys, "version_info", (3, 9, 10)), patch.object(sys, "prefix", str(root)), patch.object(checker.importlib.metadata, "distributions", return_value=installed), patch.object(checker.importlib.util, "find_spec", return_value=None) as find_spec:
                self.assertEqual(checker.check_environment()["excluded_modules"], ["numpy", "lxml", "PyQt5"])
                installed[0].version = "0.0.0"
                with self.assertRaisesRegex(ValueError, "dependency drift"):
                    checker.check_environment()
                installed[0].version = expected[checker.normalized(installed[0].metadata["Name"])]
                installed.append(types.SimpleNamespace(metadata={"Name": "unexpected-extra"}, version="1"))
                with self.assertRaisesRegex(ValueError, "Unexpected packages"):
                    checker.check_environment()
                installed.pop()
                find_spec.return_value = object()
                with self.assertRaisesRegex(ValueError, "heavy dependencies"):
                    checker.check_environment()
                find_spec.return_value = None
                (root / "pyvenv.cfg").write_text("include-system-site-packages = true\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "site-packages"):
                    checker.check_environment()

    def test_standard_spec_uses_relocated_paths_and_accepted_slim_profile(self):
        # Exercise the current Qt workspace and launcher specs without building an EXE.
        from importlib.metadata import distribution
        from scripts import check_build_environment as checker
        analyses, executables, collections = [], [], []
        def analysis(*args, **kwargs):
            analyses.append((args, kwargs))
            return types.SimpleNamespace(pure=[], zipped_data=[], scripts=[], binaries=[], zipfiles=[], datas=kwargs["datas"])
        def executable(*args, **kwargs):
            executables.append(kwargs)
            return "exe"
        def collect(*args, **kwargs):
            collections.append(kwargs)
        hooks = types.ModuleType("PyInstaller.utils.hooks")
        hooks.collect_submodules = lambda name: [name + ".fixture"]
        modules = {name: types.ModuleType(name) for name in ("PyInstaller", "PyInstaller.utils")}
        modules["PyInstaller.utils.hooks"] = hooks
        with tempfile.TemporaryDirectory() as temp:
            relocated = Path(temp) / "工程 副本 with spaces"
            spec_dir = relocated / "line_check_assistant/packaging_specs"
            spec_dir.mkdir(parents=True)
            relocated = relocated.resolve()
            spec_dir = spec_dir.resolve()
            work = relocated / "build/check/DUTPilotQt"
            from scripts.packaging_layout import LAUNCHER_MODULES
            (relocated / 'run_dutpilot_launcher.py').write_text('# entry', encoding='utf-8')
            for module in LAUNCHER_MODULES:
                path = relocated.joinpath(*module.split('.')).with_suffix('.py')
                path.parent.mkdir(parents=True, exist_ok=True)
                (path.parent / '__init__.py').write_text('import paramiko', encoding='utf-8')
                path.write_text('# ' + module, encoding='utf-8')
            spec = spec_dir / "DUTPilotQt.spec"
            spec.write_bytes((PROJECT_ROOT / "line_check_assistant/packaging_specs/DUTPilotQt.spec").read_bytes())
            assets = relocated / "line_check_assistant/packaging_assets"
            assets.mkdir()
            (assets / "QT_VERSION_INFO.txt").write_text("DUTPilot V1.3.0\n", encoding="utf-8")
            snapshot = relocated / "CONFIRMED_CASES.json"
            snapshot.write_text('{"schema_version":1,"cases":[]}', encoding="utf-8")
            license_file = Path("LicenseRef-Qt-Commercial.txt")
            package = types.SimpleNamespace(files=[license_file], locate_file=lambda file: relocated / file)
            def fixture_distribution(name):
                return package if name in ("PySide6-Essentials", "shiboken6") else distribution(name)
            with patch.dict(os.environ, {"LINECHECK_CASE_SNAPSHOT": str(snapshot)}), patch.dict(sys.modules, modules), patch.object(sys, "path", sys.path.copy()), patch.object(checker, "check_environment", return_value={}) as verify, patch("importlib.metadata.distribution", side_effect=fixture_distribution):
                runpy.run_path(str(spec), init_globals={"SPECPATH": str(spec_dir), "workpath": str(work), "Analysis": analysis, "PYZ": lambda *a, **k: "pyz", "EXE": executable, "COLLECT": collect})
            verify.assert_called_once_with(relocated, gui="Qt")
            self.assertEqual(len(analyses), 2)
            args, settings = analyses[0]
            self.assertEqual(args[0], [str(relocated / "run_dutpilot_qt.py")])
            self.assertEqual(settings["pathex"], [str(relocated), str(relocated / "Auto_power_on_off_tool")])
            self.assertEqual(settings["excludes"], ["numpy", "lxml", "PyQt5"])
            self.assertEqual(settings["hookspath"], [str(relocated / "line_check_assistant/packaging_hooks")])
            self.assertIn((str(work / "BUILD_INFO.txt"), "."), settings["datas"])
            self.assertIn((str(snapshot), "."), settings["datas"])
            icon = str(relocated / "assets/icons/DUTPilot-01.ico")
            self.assertEqual(executables[0]["icon"], icon)
            self.assertIn((icon, "assets/icons"), settings["datas"])
            for name in ("menu-chevron.svg", "menu-chevron-disabled.svg", "spin-down.svg", "spin-down-disabled.svg"):
                self.assertIn((str(relocated / "assets/icons" / name), "assets/icons"), settings["datas"])
            for exe in executables:
                self.assertFalse(exe["console"])
                self.assertFalse(exe["upx"])
            self.assertEqual(executables[0]["name"], "DUTPilot")
            self.assertEqual(collections[0]["name"], "workbench")
            isolated = work / 'launcher_input'
            self.assertEqual(analyses[1][0][0], [str(isolated / "run_dutpilot_launcher.py")])
            self.assertEqual(analyses[1][1]['pathex'], [str(isolated)])
            for module in LAUNCHER_MODULES:
                path = isolated.joinpath(*module.split('.')).with_suffix('.py')
                self.assertEqual(path.read_text(), '# ' + module)
                self.assertEqual((path.parent / '__init__.py').read_bytes(), b'')
            self.assertEqual(analyses[1][1]["excludes"], ["numpy", "lxml", "PyQt5", "PySide6", "tkinter"])
            self.assertEqual(executables[1]["name"], "DUTPilotLauncher")
            self.assertIn("requirements-qt.txt", (work / "BUILD_INFO.txt").read_text(encoding="utf-8"))

    @unittest.skipUnless(os.name == "nt", "Windows packaging entry")
    def test_build_rejects_output_or_cleanup_paths_outside_generated_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            outside = Path(temp)
            sentinel = outside / "keep.txt"
            sentinel.write_text("keep existing files", encoding="utf-8")
            for option, message in (("-WorkDirectory", "WorkDirectory must"), ("-OutputDirectory", "OutputDirectory must")):
                with self.subTest(option=option):
                    result = subprocess.run(
                        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                         str(PROJECT_ROOT / "build_line_check_assistant.ps1"), option, str(outside)],
                        cwd=PROJECT_ROOT, capture_output=True, timeout=30,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, (result.stdout + result.stderr).decode("utf-8", errors="replace"))
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep existing files")
                    self.assertEqual(sorted(p.name for p in outside.iterdir()), ["keep.txt"])

    @unittest.skipUnless(os.name == "nt", "Windows packaging entry")
    def test_build_requires_committed_clean_checkout_but_checkonly_does_not(self):
        # Exercise the real PowerShell entry in a disposable Git repository.
        # Stub environment preparation, and stop before PyInstaller at the
        # missing icon; neither the real baseline nor packaging is invoked.
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "工程 with spaces"
            project = repo / "Cheating_machine_execution_tool"
            scripts = project / "scripts"
            scripts.mkdir(parents=True)
            build = project / "build_line_check_assistant.ps1"
            build.write_bytes((PROJECT_ROOT / build.name).read_bytes())
            (scripts / "build_setup.py").write_text(
                'import sys\nassert sys.argv[1:] == ["--check-only"]\n', encoding="utf-8")
            (scripts / "prepare_build_environment.ps1").write_text(
                'Write-Host "FIXTURE_ENV_PREPARED"\nexit 0\n', encoding="utf-8")
            (scripts / "check_build_environment.py").write_text(
                'print(\'{"excluded_modules": []}\')\n', encoding="utf-8")
            (scripts / "verify_baseline.py").write_text(
                'print("UNEXPECTED_BASELINE")\nraise SystemExit(99)\n', encoding="utf-8")
            tracked = repo / "tracked.txt"
            tracked.write_text("original", encoding="utf-8")
            (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}

            def git(*args):
                result = subprocess.run(["git", "-C", str(repo), *args], env=env,
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))

            def invoke(*options):
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                     str(build), "-PythonExecutable", sys.executable, *options],
                    cwd=project, env=env, capture_output=True, timeout=30,
                )
                output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
                self.assertNotIn("UNEXPECTED_BASELINE", output)
                return result.returncode, output

            code, output = invoke()
            self.assertNotEqual(code, 0)
            self.assertIn("requires the project Git checkout", output)
            self.assertNotIn("FIXTURE_ENV_PREPARED", output)
            code, output = invoke("-CheckOnly")
            self.assertEqual(code, 0, output)
            self.assertIn("STANDARD_BUILD_CHECK_OK", output)
            git("init", "--template=")
            code, output = invoke()
            self.assertNotEqual(code, 0)
            self.assertIn("requires an existing Git commit", output)
            self.assertNotIn("FIXTURE_ENV_PREPARED", output)
            code, output = invoke("-CheckOnly")
            self.assertEqual(code, 0, output)
            self.assertIn("STANDARD_BUILD_CHECK_OK", output)

            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "core.hooksPath=.git/empty-hooks", "-c", "commit.gpgsign=false",
                "commit", "-m", "fixture")
            (repo / "ignored.txt").write_text("local artifact", encoding="utf-8")
            code, output = invoke()
            self.assertNotEqual(code, 0)
            self.assertIn("Packaging committed source:", output)
            self.assertIn("FIXTURE_ENV_PREPARED", output)
            self.assertIn("Application icon is missing", output)

            for state in ("unstaged", "staged", "untracked"):
                with self.subTest(state=state):
                    if state == "untracked":
                        (repo / "untracked.txt").write_text("new", encoding="utf-8")
                    else:
                        tracked.write_text(state, encoding="utf-8")
                        if state == "staged":
                            git("add", "tracked.txt")
                    code, output = invoke()
                    self.assertNotEqual(code, 0)
                    self.assertIn("requires a clean Git workspace", output)
                    self.assertNotIn("FIXTURE_ENV_PREPARED", output)
                    code, output = invoke("-CheckOnly")
                    self.assertEqual(code, 0, output)
                    self.assertIn("STANDARD_BUILD_CHECK_OK", output)
                    self.assertIn("FIXTURE_ENV_PREPARED", output)
                    self.assertNotIn("Packaging committed source:", output)
                    if state != "untracked":
                        git("restore", "--staged", "--worktree", "tracked.txt")
            self.assertFalse((project / "build").exists())
            self.assertFalse((project / "dist").exists())

    def test_excel_and_real_legacy_imports_work_without_optional_heavy_packages(self):
        # Run fresh so the full suite's cached imports cannot hide a dependency.
        # Neither hardware constructors nor the old GUI are invoked.
        probe = textwrap.dedent(r'''
            import importlib.abc
            import sys
            import tempfile
            from pathlib import Path
            from types import SimpleNamespace

            class BlockOptional(importlib.abc.MetaPathFinder):
                def find_spec(self, fullname, path=None, target=None):
                    if fullname.split('.')[0] in {'numpy', 'lxml', 'PyQt5'}:
                        raise ModuleNotFoundError(fullname)
            sys.meta_path.insert(0, BlockOptional())

            from line_check_assistant.app import main
            from src.core.sample_parameter_table import load_parameter_records, save_parameter_records_xlsx
            from src.models import SampleParameterRecord
            records = [SampleParameterRecord(vlan='vlan101', values={'SN': '001234567890', '2.4G SSID': 'wifi_24_fixture'})]
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / 'parameters.xlsx'
                save_parameter_records_xlsx(path, records)
                loaded = load_parameter_records(path)
                assert loaded[0].vlan == 'vlan101'
                assert loaded[0].values['SN'] == '001234567890'
                assert loaded[0].values['2.4G SSID'] == 'wifi_24_fixture'
            loaded = load_parameter_records(Path('tests/fixtures/slim_parameters.xls'))
            assert loaded[0].values['SN'] == '001234567890'
            assert loaded[0].values['2.4G SSID'] == 'wifi_24_fixture'
            import openpyxl
            assert not openpyxl.LXML
            assert not openpyxl.compat.numbers.NUMPY

            from src.services.legacy_power_test_service import _install_headless_legacy_stubs
            request = SimpleNamespace(connect_wifi_enable=True, wifi_test_2g_enable=True,
                wifi_test_5g_enable=True, wifi_auth_mode='WPA2-PSK', wifi_cipher='AES',
                product_solution='openwrt', wifi_choose_wireless_card=False,
                wifi_wireless_card_name='')
            _install_headless_legacy_stubs(request)
            sys.path.insert(0, str(Path('Auto_power_on_off_tool').resolve()))
            from test_case.powe_on_off_telnet import PowerOnOffTelnet
            from test_case.power_on_off_ssh import PowerOnOffSsh
            from test_case.wifi_connect_case import OpenWrtGetWifiInfo
            from common.wifi_connect import WifiConnect
            import pywifi
            import comtypes
            import certifi
            import ssl
            import paramiko
            ssl.create_default_context(cafile=certifi.where())
            key = paramiko.RSAKey.generate(1024)
            signature = key.sign_ssh_data(b'slim dependency probe')
            assert key.verify_ssh_sig(b'slim dependency probe', paramiko.Message(signature.asbytes()))
            for worker_type in (PowerOnOffTelnet, PowerOnOffSsh, OpenWrtGetWifiInfo):
                worker = object.__new__(worker_type)
                messages = []
                worker.show_signal[str].connect(messages.append)
                worker.show_signal[str].emit('headless signal ready')
                assert messages == ['headless signal ready']
            assert 'PyQt5.QtWidgets' not in sys.modules
            assert 'Auto_Power_On_Off_Tool' not in sys.modules
            assert 'numpy' not in sys.modules and 'lxml' not in sys.modules
            print('SLIM_SOURCE_PATHS_OK')
        ''')
        result = subprocess.run(
            [sys.executable, "-c", probe], cwd=PROJECT_ROOT,
            env={**os.environ, "PYTHONUTF8": "1"},
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SLIM_SOURCE_PATHS_OK", result.stdout)

    def test_tkinter_hook_uses_runtime_expected_tcl_and_tk_roots(self):
        hook_path = PROJECT_ROOT / "line_check_assistant" / "packaging_hooks" / "hook-_tkinter.py"

        hook_globals = runpy.run_path(str(hook_path))
        datas = hook_globals["datas"]

        self.assertEqual([destination for _source, destination in datas], ["tcl", "tk", "_tcl_data", "_tk_data"])
        for source, destination in datas:
            expected = "init.tcl" if destination in ("tcl", "_tcl_data") else "tk.tcl"
            self.assertTrue((Path(source) / expected).is_file())

    def test_build_script_creates_directory_zip_hash_and_never_launches_exe(self):
        script = (PROJECT_ROOT / "build_line_check_assistant.ps1").read_text(encoding="utf-8")
        icon_path = (
            PROJECT_ROOT
            / "assets"
            / "icons"
            / "DUTPilot-01.ico"
        )

        self.assertTrue(icon_path.is_file())
        self.assertEqual(icon_path.read_bytes()[:4], b"\x00\x00\x01\x00")
        self.assertIn("DUTPilot-01.ico", script)
        self.assertIn("$specPath", script)
        self.assertIn("prepare_build_environment.ps1", script)
        self.assertNotIn("verify_baseline.py", script)
        self.assertLess(script.index("$buildCommit = Assert-CommittedBuildSource"), script.index("-m PyInstaller"))
        self.assertIn("DUTPilot_portable", script)
        self.assertIn("create_portable_config.py", script)
        self.assertIn("$setupBuilder --portable $portableDir --archive $pendingZip", script)
        self.assertIn("DUTPilot.exe.sha256.txt", script)
        self.assertIn("DUTPilot_portable.zip.sha256.txt", script)
        self.assertIn("DUTPilot_Setup.exe.sha256.txt", script)
        self.assertLess(script.index("$packageVerifier --gui"), script.index("$setupBuilder --dist"))
        self.assertLess(script.index("$setupBuilder --dist"), script.index("retire_old_builds.py"))
        self.assertIn("Get-FileHash -LiteralPath $portableZip -Algorithm SHA256", script)
        self.assertIn('-Value "$zipHash *DUTPilot_portable.zip"', script)
        self.assertIn("PORTABLE_README.txt", script)
        self.assertIn('DUTPilotQt.spec', script)
        qt_spec = (PROJECT_ROOT / 'line_check_assistant/packaging_specs/DUTPilotQt.spec').read_text(encoding='utf-8')
        self.assertIn("[str(project_root / 'run_dutpilot_qt.py')]", qt_spec)
        self.assertTrue((PROJECT_ROOT / 'run_dutpilot_qt.py').is_file())
        self.assertIn(r'qt-build-py39\Scripts\python.exe', script)
        self.assertIn('verify_slim_package.py', script)
        self.assertIn('$packageVerifier --gui $Gui', script)
        self.assertNotIn("Start-Process", script)


if __name__ == "__main__":
    unittest.main()
