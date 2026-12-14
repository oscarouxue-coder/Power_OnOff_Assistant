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

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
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


def compile_setup(exe, work, dist, release, archive, launcher, icon):
    setup = dist / SETUP_NAME
    meta = dict(product='DUTPilot', version=release, format=SETUP_FORMAT,
                launcher=LAUNCHER_API, sha256=digest_file(archive))
    header = work / 'setup.json'
    atomic_record(header, meta)
    defines = dict(OUTPUT=setup, ARCHIVE=archive, HEADER=header, RELEASE=release,
                   LAUNCHER=launcher, ICONFILE=icon)
    script = PROJECT / 'line_check_assistant/packaging_specs/DUTPilot.nsi'
    subprocess.run([exe, '/NOCONFIG', '/V2', '/WX', '/INPUTCHARSET', 'UTF8',
                    *(f'/D{k}={v}' for k, v in defines.items()), script], check=True, timeout=300)
    verify(setup, release, archive, meta, icon)
    digest = digest_file(setup)
    checksum = setup.with_suffix('.exe.sha256.txt')
    checksum.write_text(f'{digest} *{SETUP_NAME}\n', encoding='ascii')
    if checksum.read_text('ascii').split() != [digest_file(setup), '*' + SETUP_NAME]:
        raise ValueError('Installer checksum mismatch')
    return dict(setup_sha256=digest, setup_bytes=setup.stat().st_size, setup_format=SETUP_FORMAT,
                setup_archive_verified=True, nsis=NSIS)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check-only', action='store_true')
    mode.add_argument('--dist', type=Path)
    args = parser.parse_args()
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
        atomic_record(report, data)
        print('SETUP_STATIC_OK', data['setup_sha256'])


if __name__ == '__main__':
    main()
