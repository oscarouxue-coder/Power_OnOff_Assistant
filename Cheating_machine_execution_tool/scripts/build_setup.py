"""Pinned NSIS provisioning, offline installer compilation and static inspection."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
import zlib

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from scripts.packaging_layout import launcher_slice, write_portable_zip
from scripts.package_size import previous_build, print_sizes, size_report
from src.core.setup_package import LAUNCHER_API, SETUP_FORMAT, SETUP_NAME, digest_file, read_setup
from src.services.portable_update import atomic_record, file_version

NSIS = '3.13'
ARCHIVE = f'nsis-{NSIS}.zip'
URL = f'https://downloads.sourceforge.net/project/nsis/NSIS%203/{NSIS}/{ARCHIVE}'
SHA256 = 'ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8'


def compiler(directory):
    cache = Path(os.environ['LOCALAPPDATA']) / 'LineCheckAssistant' / 'build-tools'
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / ARCHIVE
    if not archive.is_file():
        with urllib.request.urlopen(URL, timeout=60) as response:
            data = response.read(8 * 1024 * 1024)
        if hashlib.sha256(data).hexdigest() != SHA256:
            raise ValueError(f'NSIS download mismatch. Verify {URL} before placing it in {cache}')
        archive.write_bytes(data)
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError(f'Invalid NSIS archive: {archive}')
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        bundle.extractall(directory)
    exe = Path(directory) / f'nsis-{NSIS}' / 'makensis.exe'
    actual = subprocess.check_output([exe, '/VERSION'], timeout=20).decode('ascii').strip()
    if actual != 'v' + NSIS:
        raise ValueError('Unexpected NSIS compiler: ' + actual)
    return exe


def verify(path, release, archive, meta, icon):
    import pefile
    payload, header = read_setup(path, release)
    if header != meta or payload.getvalue() != archive.read_bytes():
        raise ValueError('Embedded archive differs from verified ZIP')
    with pefile.PE(str(path), fast_load=True) as pe:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_RESOURCE']])
        groups = {entry.id: entry.directory.entries for entry in pe.DIRECTORY_ENTRY_RESOURCE.entries}
        manifest = groups[24][0].directory.entries[0].data.struct
        xml = pe.get_data(manifest.OffsetToData, manifest.Size)
        if b'level="asInvoker"' not in xml and b"level='asInvoker'" not in xml:
            raise ValueError('Installer must not require elevation')
        info = pe.VS_FIXEDFILEINFO[0]
        expected = tuple(map(int, release.split('.'))) + (0,)
        if (info.FileVersionMS >> 16, info.FileVersionMS & 65535,
                info.FileVersionLS >> 16, info.FileVersionLS & 65535) != expected:
            raise ValueError('Installer file version mismatch')
        images = set()
        for entry in groups[3]:
            item = entry.directory.entries[0].data.struct
            images.add(pe.get_data(item.OffsetToData, item.Size))
        ico = icon.read_bytes()
        for i in range(struct.unpack_from('<H', ico, 4)[0]):
            length, start = struct.unpack_from('<II', ico, 14 + 16 * i)
            if ico[start:start + length] not in images:
                raise ValueError('Installer icon mismatch')


def nsis_blocks(data, start, manager):
    """NSIS 3.13 non-solid zlib blocks, excluding the trailing CRC."""
    cursor = start + 28
    end = len(data) - 4
    first = True
    while cursor < end:
        field, = struct.unpack_from('<I', data, cursor)
        cursor += 4
        length = field & 0x7fffffff
        if cursor + length > end:
            raise ValueError('Truncated NSIS block')
        block = data[cursor:cursor + length]
        cursor += length
        if field != length:
            block = zlib.decompress(block, -15)
        if first:
            if hashlib.sha256(manager).hexdigest().encode('utf-16le') not in block:
                raise ValueError('Missing manager digest in NSIS instructions')
            first = False
        if block == manager:
            raise ValueError('Duplicate manager in NSIS stub')
        yield block
    if first:
        raise ValueError('NSIS instructions missing')


def verify_uninstaller(setup, output, release, archive, meta, launcher):
    """Replay NSIS 3.13 WriteUninstaller's PE copy and icon patches as data only."""
    import pefile
    data = setup.read_bytes()
    with pefile.PE(data=data, fast_load=True) as pe:
        start = pe.get_overlay_data_start_offset()
    signature = b'\xef\xbe\xad\xdeNullsoftInst'
    if (not start or data[start+4:start+20] != signature
            or struct.unpack_from('<I', data, start + 24)[0] != len(data) - start
            or zlib.crc32(memoryview(data)[512:-4]) != struct.unpack_from('<I', data, len(data)-4)[0]):
        raise ValueError('Invalid installer overlay or CRC')
    # The final two blocks are the icon patch table and uninstaller body.
    manager = launcher.read_bytes()
    previous = block = None
    for item in nsis_blocks(data, start, manager):
        previous, block = block, item
    if (not previous or len(block) < 28 or block[4:20] != signature or not block[0] & 1
            or struct.unpack_from('<I', block, 24)[0] != len(block)):
        raise ValueError('Invalid NSIS uninstaller')
    header = bytearray(data[:start])
    cursor = 0
    while cursor + 4 < len(previous):
        count, dest = struct.unpack_from('<II', previous, cursor)
        cursor += 8
        if not count or dest + count > start or cursor + count > len(previous):
            raise ValueError('Invalid uninstaller icon patch')
        header[dest:dest+count] = previous[cursor:cursor+count]
        cursor += count
    if previous[cursor:] != bytes(4):
        raise ValueError('Missing end of icon patches')
    crc = zlib.crc32(block[:-4], zlib.crc32(memoryview(header)[512:]))
    if struct.unpack_from('<I', block, len(block)-4)[0] != crc:
        raise ValueError('Uninstaller CRC mismatch')
    for _ in nsis_blocks(block, 0, manager):
        pass
    with output.open('wb') as stream:
        stream.write(header)
        stream.write(block)
    payload, actual = read_setup(output, release)
    if actual != meta or payload.getvalue() != archive.read_bytes():
        raise ValueError('Uninstaller does not preserve the verified ZIP')


def compile_setup(exe, work, dist, release, archive, launcher, icon):
    setup = dist / SETUP_NAME
    meta = dict(product='DUTPilot', version=release, format=SETUP_FORMAT,
                launcher=LAUNCHER_API, sha256=digest_file(archive))
    header = work / 'setup.json'
    atomic_record(header, meta)
    offset, size = launcher_slice(archive, launcher)
    defines = dict(OUTPUT=setup, ARCHIVE=archive, HEADER=header, RELEASE=release,
                   ARCHIVE_SIZE=archive.stat().st_size, MANAGER_OFFSET=offset, MANAGER_SIZE=size,
                   MANAGER_SHA256=digest_file(launcher), ICONFILE=icon)
    script = PROJECT / 'line_check_assistant/packaging_specs/DUTPilot.nsi'
    subprocess.run([exe, '/NOCONFIG', '/V2', '/WX', '/INPUTCHARSET', 'UTF8',
                    *(f'/D{k}={v}' for k, v in defines.items()), script], check=True, timeout=300)
    verify(setup, release, archive, meta, icon)
    verify_uninstaller(setup, work / 'uninstaller.bin', release, archive, meta, launcher)
    digest = digest_file(setup)
    checksum = setup.with_suffix('.exe.sha256.txt')
    checksum.write_text(f'{digest} *{SETUP_NAME}\n', encoding='ascii')
    if checksum.read_text('ascii').split() != [digest_file(setup), '*' + SETUP_NAME]:
        raise ValueError('Installer checksum mismatch')
    return dict(setup_sha256=digest, setup_bytes=setup.stat().st_size, setup_format=SETUP_FORMAT,
                setup_archive_verified=True, uninstall_archive_verified=True,
                manager_offset=offset, manager_bytes=size, nsis=NSIS)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check-only', action='store_true')
    mode.add_argument('--dist', type=Path)
    mode.add_argument('--portable', type=Path)
    parser.add_argument('--archive', type=Path)
    args = parser.parse_args()
    if args.portable:
        if args.archive != args.portable.with_suffix('.zip.pending'):
            parser.error('Expected a new pending ZIP beside the portable directory')
        write_portable_zip(args.portable, args.archive)
        return
    with tempfile.TemporaryDirectory() as folder:
        exe = compiler(folder)
        if args.check_only:
            print('NSIS_ENV_OK', NSIS)
            return
        dist = args.dist.resolve(strict=True)
        if (PROJECT / 'dist' not in dist.parents or dist != args.dist.absolute()
                or any((dist / name).exists() for name in (SETUP_NAME, SETUP_NAME + '.sha256.txt'))):
            raise ValueError('Setup output must be a new artifact within the standard dist batch')
        report = dist / 'PACKAGING_REPORT.json'
        data = json.loads(report.read_text('utf-8'))
        release = file_version(dist / 'VERSION_INFO.txt')
        archive = dist / 'DUTPilot_portable.zip'
        launcher = dist / 'DUTPilot_portable/DUTPilot.exe'
        if (data['gui'] != 'Qt' or data['zip_crc'] != 'passed'
                or data['product_version'] != release or data['zip_sha256'] != digest_file(archive)
                or data['exe_sha256'] != digest_file(launcher) or not data['qt_zip_files_match']):
            raise ValueError('Installer requires the original verified Qt package')
        data.update(compile_setup(exe, Path(folder), dist, release, archive, launcher,
                                  PROJECT / 'assets/icons/DUTPilot-01.ico'))
        data['size_report'] = size_report(archive, data, previous_build(PROJECT))
        print_sizes(data['size_report'], data['main_pyz_top_bytes'])
        atomic_record(report, data)
        print('SETUP_STATIC_OK', data['setup_sha256'])


if __name__ == '__main__':
    main()
