"""Validate the exact project directory before moving it to the Windows Recycle Bin."""
from dataclasses import dataclass
import os
from pathlib import Path
import stat

from src.models.project import PROJECT_FILE, ProjectIdentity


def _entry(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f'项目路径不是实体文件或目录，未移入回收站：{path}')
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class ProjectRecycle:
    root: Path
    identity: ProjectIdentity
    directory_id: tuple

    @classmethod
    def prepare(cls, workspace, context, directory, name, revision):
        root, identity = context.root, context.identity
        if (Path(directory), name, revision) != (root, identity.name, identity.revision):
            raise ValueError('项目名称、目录或配置版本已变化，请重新确认')
        if root.parent == root or any(Path(path).resolve().is_relative_to(root)
                                      for path in (workspace.directory, context.source_root)):
            raise ValueError('项目目录包含工作区或程序目录，未移入回收站')
        if any(other is not context and (other.root.is_relative_to(root) or root.is_relative_to(other.root))
               for other in workspace.projects.opened.values()):
            raise ValueError('目录与其他已打开项目重叠，未移入回收站')
        target = cls(root, identity, _entry(root, stat.S_ISDIR))
        target.verify(workspace.projects)
        return target

    def verify(self, projects):
        if self.root.resolve(strict=True) != self.root or _entry(self.root, stat.S_ISDIR) != self.directory_id:
            raise ValueError('原项目目录已变化，请重新确认')
        _entry(self.root / PROJECT_FILE, stat.S_ISREG)
        context = projects.read_saved_context(self.root, expected_project_id=self.identity.project_id)
        if context.identity != self.identity:
            raise ValueError('原项目清单已变化，请重新确认')
        pending = [self.root]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for item in entries:
                    path = Path(item.path)
                    if directory != self.root and item.name.casefold() == PROJECT_FILE:
                        raise ValueError(f'目录内还有独立项目，未移入回收站：{directory}')
                    if item.is_dir(follow_symlinks=False):
                        _entry(path, stat.S_ISDIR)
                        pending.append(path)


def move_to_recycle_bin(root):
    # Qt's Windows backend requests recycling through IFileOperation.
    from PySide6.QtCore import QFile

    if not QFile(str(root)).moveToTrash() or os.path.lexists(root):
        raise ValueError('Windows 无法将项目移入回收站，请核对目录占用、权限和回收站状态')


def remove_recycled_project_references(workspace, target):
    from src.services.project_store import atomic_json

    problems = []
    workspace.recent = [item for item in workspace.recent if Path(item['path']) != target.root]
    try:
        atomic_json(workspace.recent_path, workspace.recent)
    except OSError:
        problems.append('最近列表')
    try:
        entries, selected = workspace.read_session()
        remaining = [item for item in entries if not (isinstance(item, dict) and
                     item.get('project_id') == target.identity.project_id and
                     isinstance(item.get('path'), str) and Path(item['path']) == target.root)]
        if remaining != entries:
            if selected == target.identity.project_id:
                selected = ''
            workspace.write_session(dict(projects=remaining, selected_project=selected))
    except (OSError, ValueError):
        problems.append('会话恢复记录')
    return problems
