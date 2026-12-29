"""从当前便签原文定位命中章节，并沿显式指针读取活跃记忆。

模型看到命中章节的路径、行号及获准读取的一跳事实，事实保留原有出处。
动态召回最多补两条短摘录，使用本地读取，无额外模型调用。
查询不修改便签、稳定前缀、向量或图谱。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.log import log
from core.text_passage import TextPassage, select_passage

from .hub import HUB_TAG
from .memory_types import MemoryEntry, MemorySearchResult
from .memory_utils import hash_text
from .navigation import accessible
from .note_markdown import HEADING, markdown_lines
from .note_references import MEMORY_REF
from .topic_conclusions import ConclusionPassage, parse_conclusion, read_topic_evidence, topic_path

if TYPE_CHECKING:
    from .memory_store import MemoryStore

_MAX_SQLITE_ID = (1 << 63) - 1


def _index_lines(stream: Iterable[str]) -> Iterator[str]:
    """产生与切块器 split('\\n') 相同的行，包括文件末尾的空行。"""
    last = ""
    for last in stream:
        yield last.removesuffix("\n")
    if not last or last.endswith("\n"):
        yield ""


def _signature(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@dataclass
class _Section:
    line: int
    heading: str
    references: list[int] = field(default_factory=list)

    def collect(self, text: str) -> None:
        if "mem:" in text and len(self.references) < 4:
            for match in MEMORY_REF.finditer(text):
                mid = int(match[1])
                if mid <= _MAX_SQLITE_ID and mid not in self.references:
                    self.references.append(mid)
                    if len(self.references) == 4:
                        break


def _scan_chunks(stream: Iterable[str], chunks: list[dict[str, Any]], *, topic: bool) -> set[str]:
    """一次顺序读取验证重叠块，并收集命中小节的显式指针。"""
    by_end: dict[int, list[dict[str, Any]]] = defaultdict(list)
    anchors: dict[int, list[dict[str, Any]]] = defaultdict(list)
    max_lines = 0
    for chunk in chunks:
        length = chunk["end_line"] - chunk["start_line"] + 1
        if chunk["start_line"] > 0 and length == chunk["snippet"].count("\n") + 1:
            by_end[chunk["end_line"]].append(chunk)
            max_lines = max(max_lines, length)
            if anchor := chunk.get("note_anchor"):
                anchors[anchor].append(chunk)
    if not by_end:
        return set()
    valid: set[str] = set()
    tail: deque[str] = deque(maxlen=max_lines)
    last = max(by_end)
    section = _Section(1, "")
    selected: _Section | None = None
    flat_windows: list[tuple[int, _Section]] = []
    lookahead = 0
    quoted = {c.line for row in chunks if (reading := row.get("note_conclusion")) for c in reading.claims}
    for index, line, prose in markdown_lines(_index_lines(stream)):
        if not prose:
            quoted.discard(index)
        if index <= last:
            tail.append(line)
            digest = ""
            for chunk in by_end.get(index, ()):
                if chunk.get("line_hash"):
                    digest = digest or hash_text(line)
                    # 受管结论只能以核验过的整行呈现，切下的片段不单独发布。
                    if digest == chunk["line_hash"] and not (topic and parse_conclusion(line, index)):
                        valid.add(chunk["id"])
                else:
                    length = index - chunk["start_line"] + 1
                    if "\n".join(list(tail)[-length:]) == chunk["snippet"]:
                        valid.add(chunk["id"])
        else:
            line = line[:8192 - lookahead]
            lookahead += len(line) + 1
        if prose:
            if HEADING.match(line):
                section = _Section(index, line.strip()[:100])
                flat_windows.clear()
            for chunk in anchors.get(index, ()):
                # 无标题的日志只沿当前摘录关联，避免借用其他日期/条目的引用。
                target = section if section.heading else _Section(index, "")
                if section.heading:
                    selected = section
                else:
                    flat_windows.append((chunk["note_end"], target))
                chunk["note_section"] = {"note_section_line": target.line, "note_references": target.references}
                if target.heading:
                    chunk["note_section"]["note_heading"] = target.heading
            claim = parse_conclusion(line, index) if topic else None
            citations = " ".join(f"mem:{mid}" for mid, _ in claim.pins) if claim else line
            if section.heading:
                section.collect(citations)
            for end, window in flat_windows:
                if index <= end:
                    window.collect(citations)
        if index >= last and (selected is not section or len(section.references) == 4
                              or lookahead >= 8192 or index >= last + 80):
            break
    for row in chunks:
        if reading := row.get("note_conclusion"):
            row["note_conclusion"] = ConclusionPassage.select(reading.template, tuple(c for c in reading.claims if c.line in quoted))
    return valid


def _current_chunks(root: Path, key: str, chunks: list[dict[str, Any]]) -> set[str]:
    relative = Path(key.removeprefix("memory/"))
    path = root / relative
    if relative.anchor or ".." in relative.parts or path.suffix.lower() != ".md":
        return set()
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            return set()
        before = path.stat()
        with path.open(encoding="utf-8") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                return set()
            valid = _scan_chunks(stream, chunks, topic=topic_path(key))
            signature = _signature(before)
            if signature != _signature(path.stat()):
                return set()
            for chunk in chunks:
                chunk["note_signature"] = signature
    except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
        log(f"便签原件暂不可核对 {key}: {type(exc).__name__}", "DEBUG", tag="记忆")
        return set()
    return valid


def current_note_chunks(root: Path, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一文件只顺序读取到最末命中行，未能核对的片段交由索引同步恢复。"""
    notes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for result in results:
        if result["path"].startswith("memory/"):
            notes[result["path"]].append(result)
    valid = {cid for path, chunks in notes.items() for cid in _current_chunks(root, path, chunks)}
    return [item for item in results if item["path"] not in notes or item["id"] in valid]


def note_passage(text: str, terms: list[str], first_line: int) -> tuple[TextPassage, int | None]:
    """同名的空上级标题由下一级正文承接，多个实际候选小节仍保留普通摘录。"""
    headings = list(HEADING.finditer(text))
    boundaries = sorted({0, len(text), *(heading.start() for heading in headings)})
    spans = list(pairwise(boundaries))
    # Markdown 文档标题可重复下方的章节标题。只有空壳且紧邻同名子节时才消去上级。
    containers: set[int] = set()
    for parent, child in pairwise(headings):
        title = parent[2].strip().casefold()
        if (title and title == child[2].strip().casefold() and len(parent[1]) < len(child[1])
                and not text[parent.end():child.start()].strip()):
            containers.add(parent.start())
    spans = [span for span in spans if span[0] not in containers]
    if not spans:
        return select_passage(text, terms), None
    words = {term.casefold() for term in terms if term}

    def score(span: tuple[int, int]) -> int:
        body = text[span[0]:span[1]].casefold()
        return sum(word in body for word in words)

    scores = [score(span) for span in spans]
    best = max(scores)
    if len(spans) > 1 and (not best or scores.count(best) > 1):
        return select_passage(text, terms), None
    start, end = spans[scores.index(best)]
    section = text[start:end]
    passage = select_passage(section, terms)
    anchor = start if HEADING.match(section) else start + passage.start
    return TextPassage(passage.text, start + passage.start, start + passage.end), first_line + text.count("\n", 0, anchor)


def _current_note_hits(root: Path, results: list[MemorySearchResult]) -> list[MemorySearchResult]:
    """融合和重排期间原件可能已变，最终使用陈旧候选前核对同一快照。"""
    signatures = {}
    kept = []
    for hit in results:
        if hit.note_signature is not None:
            if hit.path not in signatures:
                path = root / hit.path.removeprefix("memory/")
                try:
                    signatures[hit.path] = (_signature(path.stat()) if not path.is_symlink()
                                            and path.resolve().is_relative_to(root) else None)
                except (OSError, ValueError, RuntimeError):
                    signatures[hit.path] = None
            if signatures[hit.path] != hit.note_signature:
                continue
        kept.append(hit)
    return kept


async def recheck_note_hits(store: MemoryStore, results: list[MemorySearchResult]) -> list[MemorySearchResult]:
    """只对曾在在线原件上验证过的文件做最终复核。"""
    if any(hit.note_signature is not None for hit in results) and store.notes_root is not None:
        results = await asyncio.to_thread(_current_note_hits, store.notes_root, results)
        claims = [c for hit in results if hit.note_conclusion for c in hit.note_conclusion.claims]
        if claims:
            evidence = await read_topic_evidence(store.references, claims)
            return [hit.model_copy(update={"snippet": hit.note_conclusion.render(evidence)})
                    if hit.note_conclusion else hit for hit in results]
    return results


async def expand_note_hits(store: MemoryStore, results: list[MemorySearchResult], scope: str) -> list[MemorySearchResult]:
    """自动召回的各入口均在交付时核对便签快照，并只展开当前会话可读的一跳。"""
    current = await recheck_note_hits(store, results)
    return [*current, *(await resolve_note_links(store, current, scope))]


async def resolve_note_links(store: MemoryStore, results: list[MemorySearchResult], scope: str,
                             *, limit: int = 2) -> list[MemorySearchResult]:
    """在最终候选上做一次有界解引用，忽略已失效、重复及当前对象无权展开的目标。"""
    seen = {result.memory_reference() for result in results}
    checked: set[int] = set()
    linked: list[MemorySearchResult] = []
    for hit in results:
        if hit.source != "file" or hit.note_signature is None or not hit.path.startswith("memory/"):
            continue
        for mid in hit.note_references:
            if len(linked) >= limit or len(checked) >= 8:
                return linked
            if mid in checked or f"mem:{mid}" in seen:
                continue
            checked.add(mid)
            try:
                resolved = await store.resolve(mid)
            except (sqlite3.Error, OSError) as exc:
                log(f"便签引用暂不可读取: {type(exc).__name__}", "WARNING", tag="记忆")
                continue
            entry = resolved.get("entry")
            if (resolved["status"] != "active" or not isinstance(entry, MemoryEntry) or not entry.id
                    or entry.importance <= 0 or HUB_TAG in entry.tags or f"mem:{entry.id}" in seen):
                continue
            if not accessible(entry, scope):
                continue
            seen.add(f"mem:{entry.id}")
            line = hit.provenance["note_section_line"]
            linked.append(MemorySearchResult.from_entry(entry, hit.score, max_chars=260, flags={
                "associated": True, "via_note": f"{hit.path}:{line}",
            }))
    return linked
