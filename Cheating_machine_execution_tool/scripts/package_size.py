"""Size accounting for a verified Qt installer. The target is advisory only."""
from collections import Counter
import json
from pathlib import Path
import zipfile

from scripts.retire_old_builds import checked_output, checked_stat, digest, receipts, version

MIB = 1024 * 1024
TARGET = 60 * MIB


def check_launcher(modules, binaries):
    from scripts.packaging_layout import LAUNCHER_MODULES
    if not set(LAUNCHER_MODULES).issubset(modules):
        raise ValueError('Stable launcher modules are missing')
    allowed = {*LAUNCHER_MODULES, 'src', 'src.core', 'src.services'}
    unrelated = {'paramiko', 'openpyxl', 'xlrd', 'serial', 'cryptography', 'nacl', 'bcrypt',
                 'lark_oapi', 'pywifi', 'tftpy', 'pyside6', 'tkinter', 'line_check_assistant',
                 'test_case', 'common', 'crypto', 'requests', 'websockets', 'httpx'}
    for name in (*modules, *binaries):
        package = name.replace('\\', '.').replace('/', '.').split('.')[0].lower()
        if package in unrelated or (package == 'src' and name not in allowed):
            raise ValueError('Unexpected business dependency in launcher: ' + name)


def python_sizes(modules):
    # PYZ entry sizes are nested inside the main EXE, not additive ZIP totals.
    sizes = Counter()
    for name, (_, _, length) in modules.items():
        sizes[name.split('.')[0]] += length
    return dict(sizes.most_common(10))


def previous_build(project):
    """Use only a previously registered report, even for custom batch paths."""
    latest = None
    try:
        markers = list(receipts(project / 'build'))
    except (OSError, ValueError):
        return None
    for marker in markers:
        try:
            stamp = checked_stat(marker).st_mtime_ns
            if latest and stamp <= latest[0]:
                continue
            record = json.loads(marker.read_text(encoding='utf-8'))
            relative = Path(record['dist'])
            if relative.anchor or '..' in relative.parts:
                continue
            folder = checked_output(project, 'dist', project / 'dist' / relative)
            report = folder / 'PACKAGING_REPORT.json'
            setup = folder / 'DUTPilot_Setup.exe'
            checked_stat(report)
            size = checked_stat(setup).st_size
            if digest(report) != record['dist_files'][report.name]:
                continue
            old = json.loads(report.read_text(encoding='utf-8'))
            version(old['product_version'])
            if (old['gui'] != 'Qt' or old['setup_archive_verified'] is not True
                    or old['setup_bytes'] != size or old['product_version'] != record['version']
                    or old['setup_sha256'] != record['dist_files'][setup.name]
                    or old['setup_sha256'] != digest(setup)):
                continue
            latest = stamp, dict(version=old['product_version'], batch=relative.as_posix(), setup_bytes=size)
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            continue
    return latest[1] if latest else None


def size_report(archive, data, previous):
    setup = data['setup_bytes']
    zipped = archive.stat().st_size
    if (data['zip_bytes'] != zipped or setup <= zipped or data['manager_bytes'] != data['exe_bytes']
            or not data['setup_archive_verified'] or not data['uninstall_archive_verified']):
        raise ValueError('Inconsistent verified package measurements')
    prefix = 'versions/' + data['product_version'] + '/'
    with zipfile.ZipFile(archive) as bundle:
        sizes = {entry.filename.removeprefix('DUTPilot_portable/'): entry.compress_size
                 for entry in bundle.infolist() if not entry.is_dir()}
    qt = sum(count for name, count in sizes.items() if name.startswith(prefix + 'PySide6/'))
    result = dict(target_bytes=TARGET, over_target=setup > TARGET, setup_bytes=setup,
                  zip_bytes=zipped, installer_overhead_bytes=setup - zipped,
                  launcher_bytes=sizes['DUTPilot.exe'], main_exe_bytes=sizes[prefix + 'DUTPilot.exe'],
                  pyside6_bytes=qt, largest_zip_entries=dict(Counter(sizes).most_common(10)),
                  previous=previous, delta_bytes=setup - previous['setup_bytes'] if previous else None)
    if result['launcher_bytes'] != data['exe_bytes']:
        raise ValueError('Stored launcher size mismatch')
    return result


def print_sizes(report, python_packages):
    def mib(size):
        return f'{size / MIB:.2f}'

    print('MiB | ' + ' | '.join(f'{key}={mib(report[key + "_bytes"])}' for key in
          ('setup', 'zip', 'installer_overhead', 'launcher', 'main_exe', 'pyside6')))
    if report['over_target']:
        print(f'WARNING: installer exceeds the {TARGET // MIB} MiB target. Largest contributors below.')
    if report['previous']:
        print(f"Previous v{report['previous']['version']}: {mib(report['previous']['setup_bytes'])} MiB, "
              f"change {report['delta_bytes'] / MIB:+.2f} MiB")
    else:
        print('No verified previous installer report available.')
    print('Largest ZIP members (MiB):')
    for name, size in report['largest_zip_entries'].items():
        print(f'  {mib(size):>7}  {name}')
    print('Inside main EXE, PYZ (MiB): ' + ', '.join(
        f'{name}={mib(size)}' for name, size in python_packages.items()))
