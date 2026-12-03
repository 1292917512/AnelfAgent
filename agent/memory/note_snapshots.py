"""便签索引和导航共用的原件修订校验，可在同一次读取中取出指定小节。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import TextIO

from .memory_utils import file_index_hash, is_indexable_file
from .note_references import HEADING, markdown_lines


@dataclass
class NoteSnapshot:
    revision: str
    excerpt: str
    signature: tuple[int, int, int, int, int]
    sections: dict[int, str] = field(default_factory=dict)


def _sections(stream: TextIO, selected: dict[int, str]) -> Iterator[str]:
    active = 0
    for line, raw, prose in markdown_lines(stream):
        yield raw
        if prose and HEADING.match(raw):
            active = line
        key = active or line
        if key in selected and (remaining := 8192 - len(selected[key])) > 0:
            selected[key] += raw[:remaining]


def snapshot(root: Path | None, key: str, sections: tuple[int, ...] = ()) -> NoteSnapshot | None:
    if root is None or not key.startswith("memory/"):
        return None
    relative = Path(key.removeprefix("memory/"))
    if relative.anchor or ".." in relative.parts:
        return None
    path = root / relative
    try:
        if not is_indexable_file(path, root):
            return None
        first = path.stat()
        selected = dict.fromkeys(sections, "")
        with path.open(encoding="utf-8") as stream:
            if not os.path.samestat(first, os.fstat(stream.fileno())):
                return None
            if selected:
                excerpt = ""
                revision = file_index_hash(_sections(stream, selected))
            else:
                head = stream.read(65536)
                excerpt = head[:500]
                revision = file_index_hash(chain((head,), iter(lambda: stream.read(65536), "")))
        after = path.stat()
        signature = (first.st_dev, first.st_ino, first.st_size, first.st_mtime_ns, first.st_ctime_ns)
        if signature != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            return None
        return NoteSnapshot(revision, excerpt, signature, selected)
    except (OSError, UnicodeError, RuntimeError, ValueError):
        return None
