"""便签显式引用的语法、原件阅读与行号。链接只描述导航目的地。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path, PureWindowsPath
from urllib.parse import quote, unquote

from core.tags import etag_all

from .note_markdown import HEADING, markdown_lines
from .topic_conclusions import parse_conclusion

NOTE_REFERENCE_VERSION = 3

MEMORY_REF = re.compile(r"(?<![A-Za-z0-9_])mem:([1-9][0-9]{0,18})(?![A-Za-z0-9_])")
_LINK = re.compile(r"\]\(((?:anelf-ref:|\./)[^\s()<>]{1,1024})\)")
_INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
_INDEX_TAGS = frozenset({"topic", "project", "skill", "goal", "user", "group", "type", "date", "main", "tag"})
_MAX_ID = (1 << 63) - 1
_PARTS = {"tag": 1, "goal": 1, "goal_step": 2, "skill": 1, "entity": 1, "profile": 1, "relation": 1,
          "note": 1, "work": 3, "message": 3, "task": 2, "tool": 1, "mcp": 1}


def positive_id(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,18}", value)) and int(value) <= _MAX_ID


def has_domain_links(content: str) -> bool:
    return any(marker in content for marker in ("](anelf-ref:", "](./", "[file:", "[skill:"))


def file_reference(root: str, path: str, revision: str = "") -> Reference | None:
    """文件身份由受管根和可搬迁的相对路径组成，历史版本可另带文件摘要。"""
    if (root not in ("workspace", "uploads") or not path or len(path) > 384
            or any(c in path for c in '\\:<>"|?*') or any(ord(c) < 32 or ord(c) == 127 for c in path)
            or any(not part or part.startswith(".") or part.endswith((" ", "."))
                   or PureWindowsPath(part).is_reserved() for part in path.split("/"))):
        return None
    if revision and not re.fullmatch(r"[a-f0-9]{64}", revision):
        return None
    ref = Reference("file", (root, path, revision) if revision else (root, path))
    return ref if len(ref.key) <= 1024 else None


@dataclass(frozen=True, slots=True)
class Reference:
    kind: str
    parts: tuple[str, ...]

    @property
    def key(self) -> str:
        if self.kind == "memory":
            return "mem:" + self.parts[0]
        return "anelf-ref:" + self.kind + "/" + "/".join(quote(v, safe="") for v in self.parts)

    @property
    def location(self) -> str:
        """同一文件不同版本共享的导航位置。"""
        return Reference("file", self.parts[:2]).key if self.kind == "file" else self.key

    @classmethod
    def from_input(cls, value: str) -> Reference | None:
        """导航入口同时接受便签的受管路径和原件生成的引用。"""
        if value.startswith("./"):
            return file_reference("workspace", value[2:])
        if value.startswith("[") and value.endswith("]"):
            tags = etag_all(value)
            if len(tags) == 1 and tags[0][0] in _INDEX_TAGS:
                return cls.parse(cls("tag", (":".join(tags[0]),)).key)
        return cls.parse(cls("note", (value,)).key if value.startswith("memory/") else value)

    @classmethod
    def parse(cls, value: str) -> Reference | None:
        if value.startswith("mem:") and positive_id(value[4:]):
            return cls("memory", (value[4:],))
        if len(value) > 1024 or not value.startswith("anelf-ref:"):
            return None
        kind, *raw = value.removeprefix("anelf-ref:").split("/")
        if len(raw) not in ((2, 3) if kind == "file" else (_PARTS.get(kind),)):
            return None
        if any(re.search(r"%(?![0-9a-fA-F]{2})", v) for v in raw):
            return None
        try:
            parts = tuple(unquote(v, errors="strict") for v in raw)
        except UnicodeError:
            return None
        if any(not p or len(p) > 384 or "\\" in p or p in (".", "..")
               or any(ord(c) < 32 or ord(c) == 127 for c in p) for p in parts):
            return None
        if kind == "file":
            return file_reference(parts[0], parts[1], parts[2] if len(parts) == 3 else "")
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
    source_version: int | None = None
    claim_key: str | None = None


def _citation_lines(content: str) -> Iterator[tuple[int, str, str]]:
    lines = markdown_lines(content.split("\n"))
    if "`" not in content:
        yield from ((number, line, line) for number, line, prose in lines if prose)
        return
    # 行内代码可以跨越同一段的换行。空行、标题和围栏终止当前段。
    for _, group in groupby(lines, key=lambda item: item[0] if not item[2] or not item[1].strip() or HEADING.match(item[1]) else 0):
        block = list(group)
        if not block[0][2]:
            continue
        text = "\n".join(item[1] for item in block)
        masked = _INLINE_CODE.sub(lambda m: "\n" * m[0].count("\n"), text)
        for (number, original, _), prose in zip(block, masked.split("\n"), strict=True):
            yield number, original, prose


def note_citations(content: str, *, relative_dir: str | None = "", topic: bool = False) -> list[NoteCitation]:
    heading = ""
    section = 1
    result: list[NoteCitation] = []
    for number, line, prose_line in _citation_lines(content):
        if HEADING.match(line):
            heading, section = line.strip()[:100], number
        if topic and (claim := parse_conclusion(line, number)):
            located = section if heading else number
            result.append(NoteCitation(number, located, heading, Reference("tag", ("type:conclusion",)).key,
                                       None if claim.pins and claim.text else 0))
            key = claim.identity
            result.extend(NoteCitation(number, located, heading, f"mem:{mid}", version, key) for mid, version in claim.pins)
            continue
        refs = [m[0] for m in MEMORY_REF.finditer(line) if positive_id(m[1])]
        for kind, value in etag_all(prose_line):
            if kind == "file" and (file := file_reference("workspace", value.removeprefix("./"))):
                refs.append(file.key)
            elif kind in _INDEX_TAGS and value:
                key = Reference("tag", (f"{kind}:{value}",)).key
                if Reference.parse(key):
                    refs.append(key)
        for match in _LINK.finditer(prose_line):
            dest = match[1]
            if dest.startswith("./"):
                if relative_dir is None or re.search(r"%(?![0-9a-fA-F]{2})", dest):
                    continue
                try:
                    path = unquote(dest[2:], errors="strict")
                    ref = file_reference("workspace", f"{relative_dir}/{path}" if relative_dir else path)
                except UnicodeError:
                    continue
            else:
                ref = Reference.parse(dest)
            if ref:
                refs.append(ref.key)
        result.extend(NoteCitation(number, section if heading else number, heading, key) for key in dict.fromkeys(refs))
    return result
