"""跨会话来源的字面线索。只负责定位和排序，相关性由同一个召回判断决定。

模型可见：候选保留来源、群名和最近发言人，历史必须回查原件。
Token 影响：复用五个候选位，短句仅在定位到来源时进入判断。
缓存影响：在本地匹配动态预览，不写提示词前缀。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NamedTuple

from agent.memory.evidence_terms import named_terms
from agent.memory.store.ranking import overlap_terms
from agent.messages import parse_entity_scope
from agent.mind.channel_activity import ScopeActivity

# 复合群名（如 B群）在中文双字、英文单词两个分词窗口之间。
_LABEL = re.compile(r"(?<![a-z0-9])(?:[a-z0-9_-]+群|[#@][a-z0-9_][a-z0-9_.-]*)", re.I)


def _mentions(text: str, label: str) -> bool:
    label = label.casefold()
    if len(label) < 2 or label not in text:
        return False
    left = r"(?<![a-z0-9])" if label[0].isascii() and label[0].isalnum() else ""
    right = r"(?![a-z0-9])" if label[-1].isascii() and label[-1].isalnum() else ""
    return bool(re.search(left + re.escape(label) + right, text))


@dataclass(frozen=True, slots=True)
class SourceClues:
    text: str
    terms: frozenset[str]
    names: tuple[str, ...]

    @classmethod
    def from_query(cls, text: str) -> SourceClues:
        names = named_terms(text) | set(_LABEL.findall(text))
        return cls(text.casefold(), frozenset(overlap_terms(text)), tuple(sorted(names, key=lambda n: (-len(n), n))))

    def names_source(self, scope: str, item: ScopeActivity) -> bool:
        """题中直接指明的会话或发言人，不能用部分账号或昵称匹配。"""
        if _mentions(self.text, item.title) or _mentions(self.text, item.sender):
            return True
        kind, _, identity, _ = parse_entity_scope(scope)
        if identity.isdecimal():
            return any(_mentions(self.text, label) for label in
                       (("群" + identity, identity + "群", "#" + identity) if kind == "group" else ("@" + identity,)))
        return len(identity) >= 3 and _mentions(self.text, identity)

    def common(self, preview: str) -> list[str]:
        """完整专名或复合话题才用于回查，单个重合双字不扩大检索。"""
        folded = preview.casefold()
        if names := [name for name in self.names if _mentions(folded, name)]:
            return names[:2]
        matches = [term for term in overlap_terms(folded) if term in self.terms]
        if len(matches) >= 2 or (matches and (len(matches[0]) >= 4 or self.terms == {matches[0]})):
            return matches[:3]
        return []


class SourceMatch(NamedTuple):
    focus: bool
    named: bool
    keywords: list[str]

    @property
    def located(self) -> bool:
        return self.named or bool(self.keywords)


def locate_source(scope: str, item: ScopeActivity, clues: tuple[SourceClues, ...]) -> SourceMatch:
    """优先使用最新用户正文；省略指代时才回看已有对话。"""
    for index, clue in enumerate(clues):
        named = clue.names_source(scope, item)
        words = clue.common(item.last_preview)
        if named or words:
            return SourceMatch(index == 0, named, words)
    return SourceMatch(False, False, [])
