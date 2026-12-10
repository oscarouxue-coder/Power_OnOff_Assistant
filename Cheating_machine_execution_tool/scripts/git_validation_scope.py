"""Conservative Git submission scope policy; unknown inputs require full validation."""
from pathlib import Path
import os
import subprocess


QUICK_PREFIX = 'refs/heads/dev/docs/'
QUICK_FILES = frozenset({
    'README.md', 'PROJECT_STATUS.md', 'DEVELOPMENT_LOG.md',
    'Cheating_machine_execution_tool/line_check_assistant_README.md',
})


def quick_scope(root):
    """Return exact scope for opt-in documentation-only commits; otherwise None."""
    def git(*args):
        return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.DEVNULL)

    def changes(base):
        data = git('diff', '--cached', '--name-status', '-z', '--no-renames', base, '--')
        fields = data.split(b'\0')
        if fields[-1] != b'' or (len(fields) - 1) % 2:
            raise ValueError('unexpected diff format')
        result = []
        for status, path in zip(fields[0:-1:2], fields[1:-1:2]):
            name = os.fsdecode(path)
            if status != b'M' or name not in QUICK_FILES:
                raise ValueError('unknown or non-documentation change')
            result.append(name)
        return sorted(result)

    try:
        branch = git('symbolic-ref', '--quiet', 'HEAD').decode('ascii').strip()
        if not branch.startswith(QUICK_PREFIX) or branch == QUICK_PREFIX:
            return None
        for marker in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'REBASE_HEAD',
                       'rebase-merge', 'rebase-apply', 'sequencer', 'BISECT_START'):
            if (Path(root) / os.fsdecode(git('rev-parse', '--git-path', marker).strip())).exists():
                return None
        head = git('rev-parse', '--verify', 'HEAD^{commit}').decode('ascii').strip()
        main = git('rev-parse', '--verify', 'refs/heads/main^{commit}').decode('ascii').strip()
        git('merge-base', '--is-ancestor', main, head)
        # Exact worktree/index equality is confirmed by the receipt fingerprint.
        prefix = 'Cheating_machine_execution_tool/'
        ignored = git('ls-files', '--others', '--ignored', '--exclude-standard', '-z', '--',
                      *(prefix + directory for directory in ('src', 'line_check_assistant', 'tests', 'scripts',
                                                             'Auto_power_on_off_tool')))
        for item in ignored.split(b'\0'):
            if item:
                path = Path(os.fsdecode(item))
                if '__pycache__' not in path.parts and path.suffix not in ('.pyc', '.pyo', '.log'):
                    return None
        staged = changes(head)
        cumulative = changes(main)
        if not staged or not cumulative:
            return None
        return {'branch': branch, 'head': head, 'main': main, 'staged': staged,
                'cumulative': cumulative}
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None
