"""本地混合召回的词面支持与邻域对比，记忆和便签共享。

模型可见：多词命中优先于孤立的重合词。自动召回跳过缺乏证据的向量近邻，主动查询保留候选。
Token 影响：只减少低置信候选，不增加模型调用或召回预算。
缓存影响：只改变动态材料，不修改稳定前缀。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from itertools import pairwise

from .identifiers import LiteralMatch, literal_matches

_TERM = re.compile(r"(?=([一-鿿]{2}))|([a-z0-9]{2,})")
_NEIGHBOURS = 10


def _terms(text: str) -> tuple[str, ...]:
    terms = dict.fromkeys(a or b for a, b in _TERM.findall(text.casefold()))
    return tuple(terms)


def _position(text: str, term: str) -> int:
    """数字和短词须完整匹配，避免 11 命中 111 或 is 命中 this。"""
    if not term.isascii() or (term.isalpha() and len(term) >= 4):
        return text.find(term)
    match = re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text)
    return match.start() if match else -1


def _support(terms: tuple[str, ...], content: str) -> tuple[float, bool]:
    """衡量 OR 检索的命中范围，对连续短语及同向出现的多个词给予有限加权。"""
    if len(terms) < 2:
        return 1.0, True
    folded = content.casefold()
    matches = [(term, pos) for term in terms if (pos := _position(folded, term)) >= 0]
    count = len(matches)
    coverage = count / len(terms)
    ordered = sum(a[1] < b[1] for a, b in pairwise(matches)) / max(1, count - 1)
    adjacent = sum(b[1] == a[1] + 1 for a, b in pairwise(matches))
    weight = min(1.0, 0.2 + 0.8 * coverage + 0.1 * ordered + 0.05 * min(2, adjacent))
    anchored = count >= 2 or coverage >= 1 / 3 or any(len(t) >= 5 or t.isdigit() for t, _ in matches)
    return weight, anchored


@dataclass(slots=True)
class AutoRecall:
    """各路查询共享焦点、计分时钟与拒绝计数，避免先完成的请求因时差占优。"""

    discarded: int = 0
    focus: str = ""
    as_of: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class Relevance:
    """只在当前候选池内校准，记忆与便签各用自己的余弦距离和全文分数基线。"""

    peak: float
    best_text: float
    background: float | None
    terms: tuple[str, ...]
    related: frozenset[str]
    literals: dict[str, LiteralMatch]

    @classmethod
    def for_query(
        cls, query: str, candidates: list[tuple[float, float, str]], *, auto: AutoRecall | None = None,
    ) -> Relevance:
        best_text = max((text for _, text, _ in candidates), default=0.0)
        focus = auto.focus if auto else query
        literals = literal_matches(query, focus, (body for _, _, body in candidates)) if best_text else {}
        if auto is not None and LiteralMatch.NUMBER_OVERLAP in literals.values():
            context = tuple(term for term in _terms(focus) if not term.isdigit())
            for body, match in literals.items():
                if match is not LiteralMatch.NUMBER_OVERLAP:
                    continue
                folded = body.casefold()
                if not any(_position(folded, term) >= 0 for term in context):
                    literals[body] = LiteralMatch.COMPETING_CODE
        # 复制到多个会话的同一条材料可能有完全相同的向量，不能由这些副本填满背景样本。
        scores = sorted({v for v, _, _ in candidates if v > 0}, reverse=True)
        if not scores:
            return cls(0.0, best_text, None, (), frozenset(), literals)
        peak = scores[0]
        background = scores[_NEIGHBOURS - 1] if len(scores) >= _NEIGHBOURS else None
        terms = _terms(query) if best_text else ()
        # 两路共同命中的近邻可为补充材料提供线索。只用首条原文，避免候选间递归传播。
        seed = next((body for v, text, body in candidates if v == peak and text), "")
        related = frozenset(_terms(seed[:700])).difference(terms) if seed and background is not None else frozenset()
        if len(terms) > 64:
            terms = terms[:16] + terms[-48:]
        return cls(peak, best_text, background, terms, related, literals)

    def parts(
        self, vector: float, text: float, content: str, auto: AutoRecall | None, *, pending: bool = False,
    ) -> tuple[float, float] | None:
        """返回归一化的向量和全文贡献。仅自动召回可舍弃候选，同时约束其追证材料。"""
        lexical = text / self.best_text if self.best_text else 0.0
        match = self.literals.get(content) if self.literals else None
        if match is LiteralMatch.COMPETING_CODE and auto is not None:
            auto.discarded += 1
            return None
        # 日期可能是参照点，主动检索也可查相似编号。只折减词面贡献，保留语义距离。
        if match is LiteralMatch.COMPETING_CODE or match is LiteralMatch.ALTERNATIVE:
            lexical *= 0.5
        if pending or not self.peak:
            return 0.0, lexical
        semantic = vector / self.peak
        weight, anchored = 1.0, match is LiteralMatch.EXACT
        if text and not anchored:
            weight, anchored = _support(self.terms, content)
        if self.background is not None and self.background < vector and semantic < 0.9 and self.related:
            if len(self.related.intersection(_terms(content[:700]))) >= 3:
                return min(0.9, semantic * 1.05), lexical * weight

        if auto is not None and not anchored and self.background is not None and vector < 0.75:
            # 与背景的余弦距离相比，要求峰值缩短至少四分之一。最接近的释义和有词面支持的候选放宽。
            gap = self.peak - self.background
            margin = 0.2 if vector == self.peak else 0.25
            if text:
                margin = 1 / 6
            if gap < margin * (1 - self.background) or vector < self.background + 0.25 * gap:
                auto.discarded += 1
                return None
        return semantic, lexical * weight
