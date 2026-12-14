"""Input layout shared by the standard Qt build and its archive checks."""
from pathlib import Path
import shutil
import struct
import zipfile


LAUNCHER_ENTRY = 'DUTPilot_portable/DUTPilot.exe'
LAUNCHER_MODULES = ('src.core.host_resource_lock', 'src.core.setup_package',
                    'src.services.portable_update', 'src.services.windows_install')


def stage_launcher(project, work):
    """Don't traverse the business re-exports in core/services __init__.py."""
    root = work / 'launcher_input'
    root.mkdir()
    entry = root / 'run_dutpilot_launcher.py'
    shutil.copyfile(project / entry.name, entry)
    for module in LAUNCHER_MODULES:
        name = Path(*module.split('.')).with_suffix('.py')
        directory = root
        for part in name.parts[:-1]:
            directory /= part
            directory.mkdir(exist_ok=True)
            (directory / '__init__.py').touch()
        shutil.copyfile(project / name, root / name)
    return entry


def write_portable_zip(directory, archive):
    launcher = directory / 'DUTPilot.exe'
    if directory.name != 'DUTPilot_portable' or not launcher.is_file():
        raise ValueError('Missing portable launcher')
    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED) as bundle:
        # EXE already contains compressed archives. NSIS reads these bytes directly.
        bundle.write(launcher, LAUNCHER_ENTRY, zipfile.ZIP_STORED)
        for path in sorted(directory.rglob('*')):
            if path != launcher:
                bundle.write(path, path.relative_to(directory.parent).as_posix())


def launcher_slice(archive, launcher):
    """Bind the NSIS resource slice to the verified ZIP member and original EXE."""
    with zipfile.ZipFile(archive) as bundle:
        entries = [i for i in bundle.infolist() if i.filename.casefold() == LAUNCHER_ENTRY.casefold()]
        if len(entries) != 1 or entries[0].filename != LAUNCHER_ENTRY:
            raise ValueError('Expected a unique portable launcher')
        info = entries[0]
        if (info.compress_type != zipfile.ZIP_STORED or info.flag_bits & 9
                or info.file_size != info.compress_size or not info.file_size):
            raise ValueError('Launcher must be stored directly in the ZIP')
        expected = launcher.read_bytes()
        if bundle.read(info) != expected:
            raise ValueError('Launcher content mismatch')
    with archive.open('rb') as stream:
        stream.seek(info.header_offset)
        header = stream.read(30)
        name_size, extra_size = struct.unpack_from('<HH', header, 26)
        if (header[:4] != b'PK\x03\x04' or struct.unpack_from('<H', header, 8)[0] != 0
                or stream.read(name_size) != LAUNCHER_ENTRY.encode('ascii')):
            raise ValueError('Invalid launcher local header')
        stream.seek(extra_size, 1)
        offset = stream.tell()
        if stream.read(info.file_size) != expected:
            raise ValueError('Incorrect launcher resource slice')
    return offset, info.file_size
