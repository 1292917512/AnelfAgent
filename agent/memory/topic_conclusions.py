"""专题便签的一行工作结论及其原生事实版本。Markdown 是唯一存档。

模型只在相关动态召回或主动查阅时看到仍有原件支持的工作结论。
每行最多四份依据，整批按主键查版本，无向量和模型调用。
失效时只交付重读入口。日常前缀、其他便签和原件生命周期独立。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.log import log
from core.tags import tag_label

from .note_markdown import HEADING, markdown_lines

if TYPE_CHECKING:
    from .store.reference_index import ReferenceIndex

MARKER = "> " + tag_label("type", "conclusion")
_HEADER = re.compile(
    re.escape(MARKER) + r"[ \t]+(?P<pins>mem:[0-9]+@v[^\s|]*(?:[ \t]+mem:[^\s|]+)*)[ \t]+\|(?:[ \t]|$)"
)
_PIN = re.compile(r"mem:([1-9][0-9]{0,18})@v([1-9][0-9]{0,18})")
_MAX_INT = (1 << 63) - 1


def topic_path(path: str) -> bool:
    return path.casefold().startswith(("memory/topics/", "memory/projects/"))


def parse_pins(value: str) -> tuple[tuple[int, int], ...]:
    words = value.split()
    if not 1 <= len(words) <= 4:
        return ()
    pins: dict[int, int] = {}
    for word in words:
        match = _PIN.fullmatch(word)
        if not match:
            return ()
        mid, version = map(int, match.groups())
        if mid in pins or max(mid, version) > _MAX_INT:
            return ()
        pins[mid] = version
    return tuple(pins.items())


@dataclass(frozen=True, slots=True)
class ConclusionEvidence:
    versions: Mapping[int, int]
    reviews: Mapping[tuple[str, int, str], int]


@dataclass(frozen=True, slots=True)
class TopicConclusion:
    line: int
    pins: tuple[tuple[int, int], ...]
    text: str
    path: str = ""

    @property
    def identity(self) -> str:
        """同一文件内，正文和依据版本共同标识结论，行号只作定位。"""
        pins = " ".join(f"{mid}@{version}" for mid, version in sorted(self.pins))
        return hashlib.sha256(f"{pins}\0{self.text}".encode()).hexdigest()

    @property
    def pointer(self) -> str:
        sources = " ".join(f"mem:{mid}@v{version}" for mid, version in self.pins)
        return f"专题结论 L{self.line}（待核原件 {sources}）"

    def current(self, versions: Mapping[int, int]) -> bool:
        return bool(self.text and self.pins) and all(versions.get(mid) == version for mid, version in self.pins)

    def review_ids(self, facts: ConclusionEvidence) -> list[int]:
        return list(dict.fromkeys(new for mid, _ in self.pins
                                  if (new := facts.reviews.get((self.path, self.line, f"mem:{mid}")))
                                  and all(other != new for other, _ in self.pins)))

    def reusable(self, facts: ConclusionEvidence) -> bool:
        return self.current(facts.versions) and not self.review_ids(facts)

    def status(self, facts: ConclusionEvidence) -> dict[str, Any]:
        if self.current(facts.versions) and (ids := self.review_ids(facts)):
            return {"line": self.line, "status": "new_evidence", "review_references": [f"mem:{mid}" for mid in ids]}
        return {"line": self.line, "status": "current" if self.current(facts.versions) else "needs_review"}

    def evidence_status(self, snapshot: ConclusionEvidence) -> dict[str, Any]:
        facts = []
        for mid, expected in self.pins:
            actual = snapshot.versions.get(mid)
            fact: dict[str, str | int] = {"reference": f"mem:{mid}", "recorded_version": expected}
            if actual is None:
                fact["status"] = "unavailable_for_public_conclusion"
            else:
                fact.update(current_version=actual, status="current" if actual == expected else "version_changed")
            facts.append(fact)
        status = self.status(snapshot)
        return {**status, "can_reuse_conclusion": status["status"] == "current", "evidence": facts}


def parse_conclusion(line: str, number: int, path: str = "") -> TopicConclusion | None:
    """只有显式版本引用头和分隔符共同标记受管结论，手写标签仍属于正文。"""
    header = _HEADER.match(line)
    if not header:
        return None
    text = line[header.end():].strip()
    return TopicConclusion(number, parse_pins(header["pins"]), text if len(text) <= 360 else "", path)


def mask_conclusions(path: str, content: str, start: int = 1, *,
                     fragment: bool = False) -> tuple[str, tuple[TopicConclusion, ...]]:
    """先替换整行再摘录；即使窗口从句子中间开始，也不会泄出未经复核的结论。"""
    if not topic_path(path) or MARKER not in content:
        return content, ()
    lines = content.split("\n")
    claims = []
    for number, line, prose in markdown_lines(lines):
        if claim := parse_conclusion(line, start + number - 1, path):
            lines[number - 1] = claim.pointer
            if fragment or prose:
                claims.append(claim)
    return "\n".join(lines), tuple(claims)


async def read_topic_evidence(index: ReferenceIndex | None, claims: Iterable[TopicConclusion]) -> ConclusionEvidence:
    keys = [(claim.path, claim.line, mid, claim.identity) for claim in claims for mid, _ in claim.pins]
    if keys and index is not None:
        try:
            versions = await index.public_fact_versions({mid for _, _, mid, _ in keys})
            reviews = await index.topic_reviews([(path, line, f"mem:{mid}", key) for path, line, mid, key in keys])
            return ConclusionEvidence(versions, reviews)
        except (OSError, sqlite3.Error) as exc:
            log(f"专题结论依据暂不可核对：{type(exc).__name__}", "DEBUG", tag="记忆")
    return ConclusionEvidence({}, {})


def render_conclusions(text: str, claims: Iterable[TopicConclusion], facts: ConclusionEvidence) -> str:
    for claim in claims:
        if claim.reusable(facts):
            refs = " ".join(f"mem:{mid}@v{version}" for mid, version in claim.pins)
            text = text.replace(claim.pointer, f"专题工作结论（据 {refs}）：{claim.text}", 1)
        elif updates := claim.review_ids(facts):
            refs = " ".join(f"mem:{mid}" for mid in updates)
            text = text.replace(claim.pointer, f"{claim.pointer}，另有原件 {refs} 待比对", 1)
    return text


@dataclass(frozen=True, slots=True)
class ConclusionPassage:
    template: str
    claims: tuple[TopicConclusion, ...]

    @classmethod
    def select(cls, template: str, claims: tuple[TopicConclusion, ...]) -> ConclusionPassage | None:
        selected = tuple(claim for claim in claims if claim.pointer in template)
        return cls(template, selected) if selected else None

    def render(self, facts: ConclusionEvidence) -> str:
        return render_conclusions(self.template, self.claims, facts)[:500]


def replace_conclusion(content: str, heading: str, statement: str, evidence: str) -> str:
    """只增删当前标题直属的一行结论，保留手写内容、下级标题和其他小节。"""
    if "\n" in heading or "\r" in heading or not HEADING.fullmatch(heading) or len(heading) > 100:
        raise ValueError("请指定完整 Markdown 标题（最多 100 字符）")
    if statement and (not parse_pins(evidence) or len(statement) > 360 or len(statement.splitlines()) != 1
                      or len(evidence.splitlines()) != 1):
        raise ValueError("结论限一行 360 字符；依据为一至四个不同的 mem:ID@v版本，以空格分隔")
    lines = content.splitlines(keepends=True)
    prose_lines = {i - 1 for i, _, prose in markdown_lines(lines) if prose}
    headings = [(i, line.rstrip("\n")) for i, line in enumerate(lines) if i in prose_lines and HEADING.match(line)]
    selected = [i for i, value in headings if value == heading]
    if len(selected) > 1:
        raise ValueError("同名小节不唯一，请先区分标题")
    new_line = f"{MARKER} {' '.join(evidence.split())} | {statement}\n" if statement else ""
    if not selected:
        if not new_line:
            return content
        return content + ("" if not content or content.endswith("\n") else "\n") + heading + "\n" + new_line
    start = selected[0] + 1
    stop = next((i for i, _ in headings if i >= start), len(lines))
    matches = [i for i in range(start, stop) if i in prose_lines and _HEADER.match(lines[i])]
    if len(matches) > 1:
        raise ValueError("小节内有多条工作结论，请先分成独立小节")
    if matches:
        lines[matches[0]] = new_line
    elif new_line:
        if not lines[start - 1].endswith("\n"):
            lines[start - 1] += "\n"
        lines.insert(start, new_line)
    return "".join(lines)
