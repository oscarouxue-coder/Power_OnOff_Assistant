"""Stable, dependency-isolated entry point shipped at the portable directory root."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from src.core.host_resource_lock import HostResourceBusy, HostResourceLock
from src.services.portable_update import PortableUpdate, atomic_record, read_record
from src.services.windows_install import maintenance, sync_version


def spawn(path, arguments, token='', notice=''):
    env = os.environ.copy()
    env.pop('_MEIPASS2', None)
    env['DUTPILOT_LAUNCHER'] = '1'
    env['DUTPILOT_UPDATE_TRIAL'] = token
    env['DUTPILOT_UPDATE_NOTICE'] = notice
    # PyInstaller 5 sets the process DLL search directory. Each child must
    # load its own versioned Python/Qt DLLs.
    if sys.platform == 'win32':
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    return subprocess.Popen([str(path / 'DUTPilot.exe'), *arguments], env=env)


def confirm(update, candidate, state):
    atomic_record(update.journal, dict(current=candidate, previous=state['current']))
    refresh_registration(update, candidate)
    try:
        update.retire(state.get('previous'))
    except (OSError, ValueError):
        # Retention is best effort. A locked/modified older directory belongs to the operator.
        pass


def refresh_registration(update, release):
    try:
        sync_version(update.root, release)
    except (OSError, ValueError, KeyError):
        # The activation journal remains authoritative if Windows metadata is locked.
        pass


def start_version(update, arguments, start=spawn):
    gate = HostResourceLock(['portable:' + str(update.root)], reentrant=False)
    try:
        gate.acquire()
    except HostResourceBusy:
        raise RuntimeError('工作台正在启动或切换版本。若候选窗口持续无响应，请关闭该窗口后从原入口重开。') from None
    try:
        state = update.state()
        current = state['current']
        candidate = state.get('pending')
        reason = ''
        if state.get('trial'):
            # A previous launcher was interrupted. Accept only its matching ready receipt.
            if read_record(update.control / 'ready.json') == dict(version=state['trial'], token=state['token']):
                confirm(update, state['trial'], state)
                current = state['trial']
            else:
                reason = f'新版 {state["trial"]} 上次启动未确认，已恢复 {current}'
        elif candidate:
            token = uuid.uuid4().hex
            atomic_record(update.journal, dict(current=current, trial=candidate, token=token,
                                               previous=state.get('previous', '')))
            try:
                process = start(update.payload(candidate), arguments, token, '')
            except OSError as error:
                reason = f'新版 {candidate} 启动失败，已恢复 {current}（{error}）'
            else:
                while True:
                    exited = process.poll() is not None
                    ready = read_record(update.control / 'ready.json')
                    if ready == dict(version=candidate, token=token):
                        confirm(update, candidate, state)
                        return process
                    if exited:
                        reason = f'新版 {candidate} 未完成工作区启动，已恢复 {current}'
                        break
                    time.sleep(.2)
        if reason:
            atomic_record(update.journal, dict(current=current, previous=state.get('previous', '')))
        refresh_registration(update, current)
        return start(update.payload(current), arguments, '', reason)
    finally:
        gate.close()


def launch(update, arguments, start=spawn):
    from src.services.portable_update import RESTART_FOR_UPDATE
    while True:
        result = start_version(update, arguments, start).wait()
        if result != RESTART_FOR_UPDATE:
            return result
        # Session restoration owns the project list. Keep explicit peer routing only.
        import argparse
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument('--project-peers')
        options, _ = parser.parse_known_args(arguments)
        arguments = ['--project-peers', options.project_peers] if options.project_peers else []


if __name__ == '__main__':
    try:
        if Path(sys.executable).name.casefold() == 'manager.exe' and sys.argv[1:2] in (
                ['--dutpilot-install'], ['--dutpilot-uninstall']):
            maintenance(Path(sys.executable).resolve().parent, *sys.argv[1:])
            sys.exit(0)
        sys.exit(launch(PortableUpdate(Path(sys.executable).resolve().parent), sys.argv[1:]))
    except Exception as error:
        ctypes.windll.user32.MessageBoxW(None, str(error), 'DUTPilot', 0x10)
        sys.exit(1)
