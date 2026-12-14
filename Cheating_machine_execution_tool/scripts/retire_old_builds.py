"""Record verified Qt outputs and retire unchanged, older builds in this checkout."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

import psutil

RECEIPT = ".dutpilot-build.json"
LEGACY_RECEIPT = ".dutpilot-legacy.sha256"
VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
REPARSE = stat.FILE_ATTRIBUTE_REPARSE_POINT


def version(value):
    match = VERSION.fullmatch(str(value))
    if not match:
        raise ValueError(f"invalid version {value!r}")
    return tuple(map(int, match.groups()))


def checked_stat(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE:
        raise ValueError(f"link or junction: {path}")
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError(f"unexpected entry: {path}")
    return info


def checked_output(project, kind, path):
    if kind not in ("build", "dist"):
        raise ValueError(f"not a build output: {kind}")
    root = project / kind
    path = Path(os.path.abspath(path))
    relative = path.relative_to(root)
    if not relative.parts:
        raise ValueError(f"refusing output root: {root}")
    checked_stat(project)
    directory = root
    checked_stat(root)
    for part in relative.parts:
        directory /= part
        if not stat.S_ISDIR(checked_stat(directory).st_mode):
            raise ValueError(f"not a directory: {directory}")
    if path.resolve() != path:
        raise ValueError(f"redirected path: {path}")
    return path


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def inventory(root, exclude=None):
    """Record empty directories too. Never follow a reparse point."""
    entries = {}

    def visit(directory):
        for item in directory.iterdir():
            info = checked_stat(item)
            if item == exclude:
                continue
            name = item.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                entries[name] = None
                visit(item)
            else:
                entries[name] = digest(item)

    visit(root)
    return entries


def verified_version(work, dist):
    report = json.loads((dist / "PACKAGING_REPORT.json").read_text(encoding="utf-8"))
    release = report["product_version"]
    version(release)
    if (report["gui"] != "Qt" or report["qt_zip_files_match"] is not True
            or report["zip_crc"] != "passed"):
        raise ValueError(f"unverified package: {dist}")
    for file, field in (("DUTPilot_portable.zip", "zip_sha256"),
                        ("DUTPilot_portable/DUTPilot.exe", "exe_sha256")):
        if digest(dist / file) != report[field]:
            raise ValueError(f"package hash mismatch: {file}")
    setup = dist / "DUTPilot_Setup.exe"
    checksum = dist / "DUTPilot_Setup.exe.sha256.txt"
    if setup.exists() or checksum.exists() or "setup_sha256" in report:
        if (report.get("setup_archive_verified") is not True
                or digest(setup) != report["setup_sha256"]
                or checksum.read_text("ascii").split() != [report["setup_sha256"], "*" + setup.name]):
            raise ValueError("installer hash mismatch")
    build_info = work / "DUTPilotQt" / "BUILD_INFO.txt"
    if build_info.read_bytes() != (dist / "BUILD_INFO.txt").read_bytes():
        raise ValueError("work and dist do not match")
    for file in (build_info, dist / "VERSION_INFO.txt"):
        header = file.read_text(encoding="utf-8-sig").splitlines()[0]
        if not re.match(r"^DUTPilot [vV]?" + re.escape(release) + r"\s", header):
            raise ValueError(f"version mismatch: {file}")
    return release


def register(project, work, dist):
    work = checked_output(project, "build", work)
    dist = checked_output(project, "dist", dist)
    record = {
        "dist": dist.relative_to(project / "dist").as_posix(),
        "work_files": inventory(work),
        "dist_files": inventory(dist),
        "version": verified_version(work, dist),
    }
    with (work / RECEIPT).open("x", encoding="utf-8") as stream:
        json.dump(record, stream, sort_keys=True)
    return record["version"]


def check_available(path):
    """Preflight exclusive access before removing any part of a Windows batch."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    # GENERIC_READ | DELETE, no sharing, OPEN_EXISTING
    handle = create(str(path), 0x80010000, 0, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.CloseHandle(wintypes.HANDLE(handle))


def check_untracked(project, path):
    spec = ":(icase,literal)" + path.relative_to(project).as_posix()
    if subprocess.check_output(["git", "ls-files", "-z", "--", spec], cwd=project, timeout=30):
        raise ValueError(f"Git tracks files in {path}")


def check_file(path):
    info = checked_stat(path)
    if not stat.S_ISREG(info.st_mode) or not info.st_mode & stat.S_IWRITE or info.st_nlink != 1:
        raise ValueError(f"not a writable standalone file: {path}")
    try:
        check_available(path)
    except OSError as exc:
        raise OSError(f"{path}: {exc}") from exc
    return info.st_size


def running_programs():
    return {Path(proc.info["exe"]) for proc in psutil.process_iter(["exe"]) if proc.info["exe"]}


def retire_legacy(project):
    """Retry only the explicitly inventoried, pre-Qt standalone executable."""
    marker = project / "build" / LEGACY_RECEIPT
    target = project / "dist" / "LineCheckAssistant.exe"
    for path in (marker, target):
        checked_stat(path.parent)
        check_untracked(project, path)
    if target in running_programs():
        raise ValueError(f"program running: {target}")
    check_file(marker)
    size = check_file(target)
    if digest(target) != marker.read_text(encoding="ascii").strip():
        raise ValueError(f"legacy executable changed: {target}")
    target.unlink()
    marker.unlink()
    print(f"Removed legacy build ({size} bytes): {target}")
    return size


def remove_batch(project, outputs):
    """Only unlink preflighted files. Never recursively remove newly arrived data."""
    paths = []
    size = 0
    running = running_programs()
    for root, files in outputs:
        checked_output(project, root.relative_to(project).parts[0], root)
        if any(root in exe.parents for exe in running):
            raise ValueError(f"program running in {root}")
        check_untracked(project, root)
        for name, expected in files.items():
            file = root / name
            if expected is not None:
                size += check_file(file)
            paths.append((file, expected is None))
        paths.append((root, True))
    for root, files in outputs:
        checked_output(project, root.relative_to(project).parts[0], root)
        if inventory(root) != files:
            raise ValueError(f"files changed during cleanup preflight: {root}")
    for path, directory in paths:
        if not directory:
            path.unlink()
    for path in sorted((p for p, directory in paths if directory),
                       key=lambda p: len(p.parts), reverse=True):
        path.rmdir()
    return size


def receipts(root):
    checked_stat(root)
    for directory, children, files in os.walk(root):
        parent = Path(directory)
        children[:] = [name for name in children
                       if not (getattr((parent / name).lstat(), "st_file_attributes", 0) & REPARSE)
                       and not (parent / name).is_symlink()]
        if RECEIPT in files:
            yield parent / RECEIPT


def retire(project, work, dist, release):
    removed = total = skipped = 0
    if version(release) >= (1, 3, 2) and (project / "build" / LEGACY_RECEIPT).is_file():
        try:
            total += retire_legacy(project)
            removed += 1
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            skipped += 1
            print(f"Legacy cleanup incomplete: {exc}", file=sys.stderr)
    for marker in list(receipts(project / "build")):
        if marker.parent == work:
            continue
        try:
            checked_stat(marker)
            old_work = checked_output(project, "build", marker.parent)
            record = json.loads(marker.read_text(encoding="utf-8"))
            if version(record["version"]) >= version(release):
                continue
            relative = Path(record["dist"])
            if relative.anchor or ".." in relative.parts:
                raise ValueError("invalid dist reference")
            old_dist = checked_output(project, "dist", project / "dist" / relative)
            for old, current in ((old_work, work), (old_dist, dist)):
                if old == current or old in current.parents or current in old.parents:
                    raise ValueError(f"overlapping active output: {old}")
            work_files = inventory(old_work, marker)
            dist_files = inventory(old_dist)
            if work_files != record["work_files"] or dist_files != record["dist_files"]:
                raise ValueError("files changed since packaging")
            if verified_version(old_work, old_dist) != record["version"]:
                raise ValueError("receipt version mismatch")
            work_files[RECEIPT] = digest(marker)
            size = remove_batch(project, [(old_dist, dist_files), (old_work, work_files)])
            total += size
            removed += 1
            print(f"Removed v{record['version']} ({size} bytes): {old_dist} | {old_work}")
        except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as exc:
            skipped += 1
            print(f"Cleanup incomplete for {marker.parent}: {exc}", file=sys.stderr)
    print(f"Build cleanup: {removed} older builds removed, {total} bytes, {skipped} incomplete.")
    return skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--dist", type=Path, required=True)
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[1]
    release = register(project, args.work, args.dist)
    print(f"Registered verified DUTPilot v{release}: {args.work}")
    return int(bool(retire(project, args.work, args.dist, release)))


if __name__ == "__main__":
    sys.exit(main())
