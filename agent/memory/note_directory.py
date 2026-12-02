"""便签目录导航，直接读取有限数量的目录项。

模型在便签上下文看到最多 24 条路径，完整目录继续由 list_memory_files 提供。
目录摘要有 1500 字符的路径预算，无正文读取或模型调用。
正文和行数变化不改变目录文字，稳定前缀沿用原有缓存。
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

_DIRECTORY_BUDGET = 48
_PATH_LIMIT = 24


def _directory_order(path: Path) -> tuple[int, str]:
    if path.name in {"projects", "topics", "groups"}:
        return 0, path.name
    return (2 if path.name in {"events", "profile_backups"} else 1), path.name


def note_directory(root: Path, *, exclude_note_dirs: tuple[str, ...] = ()) -> str:
    """只读目录项，精确获知嵌套增删；预算用尽后提供完整目录入口。"""
    pending = [root]
    names: list[str] = []
    incomplete = False
    visited = 0
    while pending and visited < _DIRECTORY_BUDGET and len(names) <= _PATH_LIMIT:
        directory = pending.pop()
        visited += 1
        children: list[Path] = []
        local_names: list[str] = []
        try:
            with os.scandir(directory) as entries:
                for item in entries:
                    if item.is_symlink():
                        continue
                    if item.is_dir(follow_symlinks=False):
                        if sys.platform == "win32":
                            attributes = item.stat(follow_symlinks=False).st_file_attributes
                            if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                                continue
                        child = Path(item.path)
                        if exclude_note_dirs and f"memory/{child.relative_to(root).as_posix()}" in exclude_note_dirs:
                            incomplete = True
                        else:
                            children.append(child)
                    elif item.name.lower().endswith(".md") and item.is_file(follow_symlinks=False):
                        path = Path(item.path)
                        if path.match("*.md") and path not in (root / "memory.md", root / "heartbeat.md"):
                            local_names.append(path.relative_to(root).as_posix())
        except FileNotFoundError:
            continue
        except OSError:
            incomplete = True
        names.extend(sorted(local_names))
        pending.extend(sorted(children, key=_directory_order, reverse=True))
    if not names and not (pending or incomplete):
        return ""
    lines = ["[可用便签文件] view_memory_outline 查看结构，read_section 读取章节"]
    used = len(lines[0])
    for name in names[:_PATH_LIMIT]:
        line = f"  - memory/{name}"
        if used + 1 + len(line) > 1500:
            break
        lines.append(line)
        used += len(line) + 1
    if pending or incomplete:
        lines.append("这里只列出部分目录，完整清单见 list_memory_files。")
    elif len(names) > len(lines) - 1:
        lines.append(f"共 {len(names)} 份便签，完整目录见 list_memory_files。")
    return "\n".join(lines)
