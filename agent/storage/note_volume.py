"""便签卷的备份、恢复和迁移成员。数据根中的其他目录由各自的存储管理。"""

from pathlib import Path, PurePath

from core.file_utils import walk_files

_NOTE_TREES = ("events", "groups", "profile_backups")
TOPIC_DIRECTORIES = ("projects", "topics")


def is_note_member(path: PurePath, *, directory: bool) -> bool:
    """传统专属树可整体恢复，专题目录只恢复归档内的 Markdown 文件。"""
    first = path.parts[0]
    if first in _NOTE_TREES:
        return True
    if first in TOPIC_DIRECTORIES:
        return directory or (len(path.parts) > 1 and path.suffix.lower() == ".md")
    return not directory and len(path.parts) == 1 and path.suffix.lower() == ".md"


def note_members(root: Path) -> list[Path]:
    members = sorted(p for p in root.glob("*.md") if p.is_file())
    for name in _NOTE_TREES:
        members.extend(walk_files(root / name))
    base = root.resolve()
    for name in TOPIC_DIRECTORIES:
        members.extend(sorted(p for p in (root / name).rglob("*")
                              if p.suffix.lower() == ".md" and p.is_file() and not p.is_symlink()
                              and p.resolve() == base / p.relative_to(root)))
    return members
