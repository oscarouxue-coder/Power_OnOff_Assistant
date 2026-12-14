"""Conservative Git submission scope policy; unknown inputs require full validation."""
from pathlib import Path
import os
import subprocess


# Restrict Markdown to documentation locations. Runtime SKILL.md files and
# packaged legal resources are product inputs, not development documentation.
DOC_DIRECTORIES = ('docs/', 'validation/', '.claude/plans/', '.claude/release_notes/',
                   'Cheating_machine_execution_tool/validation/',
                   'Cheating_machine_execution_tool/SdmcUbusLib/docs/')
DOC_FILES = frozenset({
    '.claude/skills/line-check-dev/SKILL.md',
    'Cheating_machine_execution_tool/line_check_assistant_README.md',
    'Cheating_machine_execution_tool/ZteTitanOnuProvisioner/README.md',
    'Cheating_machine_execution_tool/test_boot_upgrade/使用指南.md',
})


def is_document(name):
    return (name.lower().endswith('.md') and
            ('/' not in name or name.startswith(DOC_DIRECTORIES) or name in DOC_FILES))


def quick_scope(root):
    """Return exact scope for ordinary staged documentation-only commits; otherwise None."""
    def git(*args):
        return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.DEVNULL)

    def changes(base):
        data = git('diff', '--cached', '--raw', '-z', '--no-renames', base, '--')
        fields = data.split(b'\0')
        if fields[-1] != b'' or (len(fields) - 1) % 2:
            raise ValueError('unexpected diff format')
        result = []
        for metadata, path in zip(fields[0:-1:2], fields[1:-1:2]):
            name = os.fsdecode(path)
            old, new, _, _, status = metadata.split()
            # Renames are checked as deletion + addition, so neither endpoint
            # can disguise a source file, executable bit change or symlink.
            if (status not in (b'A', b'M', b'D') or old not in (b':000000', b':100644')
                    or new not in (b'000000', b'100644') or not is_document(name)):
                raise ValueError('unknown or non-documentation change')
            result.append(name)
        return sorted(result)

    try:
        branch = os.fsdecode(git('symbolic-ref', '--quiet', 'HEAD').strip())
        if not branch.startswith('refs/heads/'):
            return None
        for marker in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'REBASE_HEAD',
                       'rebase-merge', 'rebase-apply', 'sequencer', 'BISECT_START'):
            if (Path(root) / os.fsdecode(git('rev-parse', '--git-path', marker).strip())).exists():
                return None
        head = git('rev-parse', '--verify', 'HEAD^{commit}').decode('ascii').strip()
        main = git('rev-parse', '--verify', 'refs/heads/main^{commit}').decode('ascii').strip()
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
        # A normal commit introduces only the index delta against HEAD.
        # Branch integration is checked separately by the full merge gate.
        staged = changes(head)
        if not staged:
            return None
        return {'branch': branch, 'head': head, 'main': main, 'staged': staged}
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None
