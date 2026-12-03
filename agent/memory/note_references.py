"""便签显式引用的语法、原件阅读与行号。链接只描述导航目的地。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

from core.tags import etag_all

NOTE_REFERENCE_VERSION = 2

HEADING = re.compile(r"^(#{1,6})[ \t]+([^\n]+)", re.MULTILINE)
MEMORY_REF = re.compile(r"(?<![A-Za-z0-9_])mem:([1-9][0-9]{0,18})(?![A-Za-z0-9_])")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LINK = re.compile(r"\]\((anelf-ref:[^\s()<>]{1,1024})\)")
_MAX_ID = (1 << 63) - 1
_PARTS = {"tag": 1, "goal": 1, "goal_step": 2, "skill": 1, "entity": 1, "profile": 1, "relation": 1,
          "note": 1, "work": 3, "message": 3, "task": 2}


def positive_id(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,18}", value)) and int(value) <= _MAX_ID


@dataclass(frozen=True, slots=True)
class Reference:
    kind: str
    parts: tuple[str, ...]

    @property
    def key(self) -> str:
        if self.kind == "memory":
            return "mem:" + self.parts[0]
        return "anelf-ref:" + self.kind + "/" + "/".join(quote(v, safe="") for v in self.parts)

    @classmethod
    def from_input(cls, value: str) -> Reference | None:
        """导航入口同时接受便签的受管路径和原件生成的引用。"""
        return cls.parse(cls("note", (value,)).key if value.startswith("memory/") else value)

    @classmethod
    def parse(cls, value: str) -> Reference | None:
        if value.startswith("mem:") and positive_id(value[4:]):
            return cls("memory", (value[4:],))
        if len(value) > 1024 or not value.startswith("anelf-ref:"):
            return None
        kind, *raw = value.removeprefix("anelf-ref:").split("/")
        if _PARTS.get(kind) != len(raw) or any(re.search(r"%(?![0-9a-fA-F]{2})", v) for v in raw):
            return None
        try:
            parts = tuple(unquote(v, errors="strict") for v in raw)
        except UnicodeError:
            return None
        if any(not p or len(p) > 384 or "\\" in p or p in (".", "..")
               or any(ord(c) < 32 or ord(c) == 127 for c in p) for p in parts):
            return None
        if kind == "entity" and not re.fullmatch(r"[a-z][a-z0-9_]*:\S.*", parts[0]):
            return None
        if kind == "relation" and not positive_id(parts[0]):
            return None
        if kind in ("work", "message") and not positive_id(parts[1]):
            return None
        if kind == "work" and not positive_id(parts[2]):
            return None
        if kind == "message" and not re.fullmatch(r"[0-9a-f]{64}", parts[2]):
            return None
        if kind == "task" and not re.fullmatch(r"[0-9a-f]{32}", parts[1]):
            return None
        if kind == "note":
            path = Path(parts[0])
            if path.anchor or ".." in path.parts or not parts[0].startswith("memory/") or path.suffix.lower() != ".md":
                return None
        return cls(kind, parts)


@dataclass(frozen=True, slots=True)
class NoteCitation:
    line: int
    section: int
    heading: str
    target: str


def markdown_lines(lines: Iterable[str]) -> Iterator[tuple[int, str, bool]]:
    """保留围栏行的物理位置，使切块验证和引用索引看到相同的章节边界。"""
    fence = ""
    for index, line in enumerate(lines, 1):
        marker = _FENCE.match(line)
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        yield index, line, not marker and not fence


def note_citations(content: str) -> list[NoteCitation]:
    heading = ""
    section = 1
    result: list[NoteCitation] = []
    for number, line, prose in markdown_lines(content.split("\n")):
        if not prose:
            continue
        if HEADING.match(line):
            heading, section = line.strip()[:100], number
        refs = [m[0] for m in MEMORY_REF.finditer(line) if positive_id(m[1])]
        for kind, value in etag_all(line):
            if value:
                key = Reference("tag", (f"{kind}:{value}",)).key
                if Reference.parse(key):
                    refs.append(key)
        for match in _LINK.finditer(line):
            ref = Reference.parse(match[1])
            if ref:
                refs.append(ref.key)
        result.extend(NoteCitation(number, section if heading else number, heading, key) for key in dict.fromkeys(refs))
    return result
