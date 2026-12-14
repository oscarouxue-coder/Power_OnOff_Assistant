import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import retire_old_builds as cleanup


class BuildRetentionTests(unittest.TestCase):
    def setUp(self):
        # A disposable Git repository must not inherit the invoking hook's index or config.
        isolated = patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                           if not k.upper().startswith('GIT_')}, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve() / "工程 with spaces"
        self.project.mkdir()
        self.git("init", "--template=")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.project, check=True, capture_output=True)

    def package(self, tag, release, register=True):
        work = self.project / "build" / "work" / tag
        dist = self.project / "dist" / tag
        (work / "DUTPilotQt").mkdir(parents=True)
        (dist / "DUTPilot_portable").mkdir(parents=True)
        for file in (work / "DUTPilotQt/BUILD_INFO.txt", dist / "BUILD_INFO.txt", dist / "VERSION_INFO.txt"):
            file.write_text(f"DUTPilot V{release} PySide6 workspace\n", encoding="utf-8")
        report = dict(gui="Qt", product_version=release, qt_zip_files_match=True, zip_crc="passed")
        for name, key in (("DUTPilot_portable.zip", "zip_sha256"),
                          ("DUTPilot_portable/DUTPilot.exe", "exe_sha256")):
            (dist / name).write_bytes(b"fixture")
            report[key] = cleanup.digest(dist / name)
        (dist / "PACKAGING_REPORT.json").write_text(json.dumps(report), encoding="utf-8")
        if register:
            cleanup.register(self.project, work, dist)
        return work, dist

    def retire(self, current, release="1.3.2"):
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return cleanup.retire(self.project, *current, release)

    def test_setup_must_match_verified_report_and_checksum_before_registration(self):
        from scripts.package_size import previous_build
        work, dist = self.package("setup", "1.4.0", register=False)
        setup = dist / 'DUTPilot_Setup.exe'
        setup.write_bytes(b'setup')
        report = dist / 'PACKAGING_REPORT.json'
        data = json.loads(report.read_text(encoding='utf-8'))
        data.update(setup_sha256=cleanup.digest(setup), setup_archive_verified=True, setup_bytes=5)
        report.write_text(json.dumps(data), encoding='utf-8')
        checksum = dist / 'DUTPilot_Setup.exe.sha256.txt'
        checksum.write_text('invalid', encoding='ascii')
        with self.assertRaisesRegex(ValueError, 'installer'):
            cleanup.register(self.project, work, dist)
        self.assertFalse((work / cleanup.RECEIPT).exists())
        self.assertIsNone(previous_build(self.project))
        checksum.write_text(data['setup_sha256'] + ' *' + setup.name, encoding='ascii')
        self.assertEqual(cleanup.register(self.project, work, dist), '1.4.0')
        self.assertEqual(previous_build(self.project), dict(batch='setup', version='1.4.0', setup_bytes=5))
        setup.write_bytes(b'other')
        self.assertIsNone(previous_build(self.project))
        setup.write_bytes(b'setup')
        report.write_text('{}', encoding='utf-8')
        self.assertIsNone(previous_build(self.project))

    def test_entry_removes_only_lower_numeric_versions_with_verified_receipts(self):
        lower = self.package("qt-20261213-123456-aabbccdd", "1.3.2")
        same = self.package("duplicate", "1.3.10")
        higher = self.package("qt-v1.2.3", "1.4.0")
        unknown = self.package("unfinished", "1.2.1", register=False)
        current = self.package("自定义/output", "1.3.10", register=False)
        script = self.project / "scripts" / "retire_old_builds.py"
        script.parent.mkdir()
        argv = [str(script), "--work", str(current[0]), "--dist", str(current[1])]
        with patch.object(cleanup, "__file__", str(script)), patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cleanup.main(), 0)
        self.assertIn("1 older builds removed", output.getvalue())
        self.assertFalse(any(path.exists() for path in lower))
        self.assertTrue(all(path.exists() for path in (*same, *higher, *unknown, *current)))

    def test_added_modified_tracked_and_locked_files_protect_whole_batch(self):
        current = self.package("new", "1.3.2")
        extra = self.package("extra", "1.3.1")
        (extra[1] / "local.ini").write_text("user")
        changed = self.package("changed", "1.3.1")
        (changed[0] / "DUTPilotQt/BUILD_INFO.txt").write_text("modified")
        tracked = self.package("tracked", "1.3.1")
        self.git("add", "-f", "dist/tracked/BUILD_INFO.txt")
        locked = self.package("locked", "1.3.1")
        before = {p: cleanup.inventory(p) for p in (*extra, *changed, *tracked, *locked)}
        with (locked[0] / "DUTPilotQt/BUILD_INFO.txt").open("rb"):
            with patch.object(cleanup, "check_available", side_effect=PermissionError("busy")) \
                    if os.name != "nt" else contextlib.nullcontext():
                self.assertEqual(self.retire(current), 4)
        for path, original in before.items():
            self.assertEqual(cleanup.inventory(path), original)

    def test_invalid_receipt_and_running_executable_are_preserved(self):
        current = self.package("new", "1.3.2")
        running = self.package("running", "1.3.1")
        outside = self.package("outside", "1.3.0")
        marker = outside[0] / cleanup.RECEIPT
        record = json.loads(marker.read_text())
        record["dist"] = "../build"
        marker.write_text(json.dumps(record))
        with patch.object(cleanup.psutil, "process_iter") as processes:
            processes.return_value = [SimpleNamespace(info={
                "exe": str(running[1] / "DUTPilot_portable/DUTPilot.exe")})]
            self.assertEqual(self.retire(current), 2)
        self.assertTrue(all(p.exists() for p in (*running, *outside)))

    def test_link_and_unsafe_output_roots_are_refused(self):
        current = self.package("new", "1.3.2")
        work, dist = self.package("old", "1.3.1")
        target = self.project / "keep"
        target.mkdir()
        sentinel = target / "safe.txt"
        sentinel.write_text("keep")
        link = dist / "user"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True, check=True)
        else:
            link.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.retire(current), 1)
        self.assertTrue(work.is_dir())
        self.assertEqual(sentinel.read_text(), "keep")
        for bad in (target, link, self.project / "dist"):
            with self.assertRaises(ValueError):
                cleanup.checked_output(self.project, "dist", bad)

    def test_legacy_retry_requires_specific_digest_and_idle_file(self):
        current = self.package("new", "1.3.2")
        exe = self.project / "dist" / "LineCheckAssistant.exe"
        marker = self.project / "build" / cleanup.LEGACY_RECEIPT
        exe.write_bytes(b"original")
        self.assertEqual(self.retire(current), 0)
        self.assertTrue(exe.exists())
        marker.write_text(cleanup.digest(exe), encoding="ascii")
        with patch.object(cleanup, "running_programs", return_value={exe}):
            self.assertEqual(self.retire(current), 1)
        self.assertTrue(exe.exists())
        exe.write_bytes(b"different")
        self.assertEqual(self.retire(current), 1)
        self.assertEqual(exe.read_bytes(), b"different")
        exe.write_bytes(b"original")
        self.assertEqual(self.retire(current), 0)
        self.assertFalse(exe.exists())
        self.assertFalse(marker.exists())

    def test_failed_verification_cannot_register_or_trigger_cleanup(self):
        old = self.package("previous", "1.3.1")
        work, dist = self.package("bad", "1.3.2", register=False)
        (dist / "DUTPilot_portable.zip").write_bytes(b"broken")
        with self.assertRaises(ValueError):
            cleanup.register(self.project, work, dist)
        self.assertFalse((work / cleanup.RECEIPT).exists())
        self.assertTrue(all(p.exists() for p in old))
        script = (Path(cleanup.__file__).parents[1] / "build_line_check_assistant.ps1").read_text()
        self.assertEqual(script.count("retire_old_builds.py"), 1)
        for gate in ("if ($CheckOnly)", 'throw "Package archive verification failed"',
                     "Git commit changed during packaging; the package is not approved."):
            self.assertLess(script.index(gate), script.index("retire_old_builds.py"))
        self.assertLess(script.index("retire_old_builds.py"), script.rindex("finally {"))
