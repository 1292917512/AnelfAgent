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

from .identifiers import LiteralMatch, conflicting_names, literal_matches, symbol_coverage

_TERM = re.compile(r"(?=([一-鿿]{2}))|([a-z0-9]{2,})")
_NEIGHBOURS = 10


def overlap_terms(text: str) -> tuple[str, ...]:
    """按出现顺序提取去重的中文双字及完整英文数字词，不加载分词模型。"""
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


def _mark_conflicts(
    query: str, focus: str, candidates: list[tuple[float, float, str]], literals: dict[str, LiteralMatch],
) -> None:
    """只在自动召回中抑制证据相互冲突的候选，显式检索仍可找回原文。"""
    if LiteralMatch.CONFLICT in literals.values() and LiteralMatch.EXACT not in literals.values():
        context = tuple(term for term in overlap_terms(focus) if not term.isdigit())
        peak = max(v for v, _, _ in candidates)
        for vector, text, body in candidates:
            # 不能把已排除的编号当作语义支点，用较远且无正文支持的近邻补齐名额。
            if literals.get(body) is not LiteralMatch.NUMBER_OVERLAP and (text or vector >= 0.9 * peak):
                continue
            folded = body.casefold()
            if not any(_position(folded, term) >= 0 for term in context):
                literals[body] = LiteralMatch.CONFLICT
    if len(candidates) >= 3:
        for body in conflicting_names(query, focus, (body for _, text, body in candidates if text)):
            literals.setdefault(body, LiteralMatch.CONFLICT)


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
    symbols: dict[str, float]

    @classmethod
    def for_query(
        cls, query: str, candidates: list[tuple[float, float, str]], *, auto: AutoRecall | None = None,
    ) -> Relevance:
        best_text = max((text for _, text, _ in candidates), default=0.0)
        focus = auto.focus if auto else query
        literals = literal_matches(query, focus, (body for _, _, body in candidates)) if best_text else {}
        symbols = symbol_coverage(query, focus, (body for _, text, body in candidates if text)) if best_text else {}
        if auto is not None and best_text:
            _mark_conflicts(query, focus, candidates, literals)
        if LiteralMatch.EXACT in literals.values():
            # 近似编号和相邻版本的词面命中，不能压低本号及上下文材料的相对分数。
            similar = (LiteralMatch.ALTERNATIVE, LiteralMatch.CONFLICT)
            best_text = max(
                (score for _, score, body in candidates if score and literals.get(body) not in similar),
                default=best_text,
            )
        # 复制到多个会话的同一条材料可能有完全相同的向量，不能由这些副本填满背景样本。
        scores = sorted({v for v, _, _ in candidates if v > 0}, reverse=True)
        if not scores:
            return cls(0.0, best_text, None, (), frozenset(), literals, symbols)
        peak = scores[0]
        background = scores[_NEIGHBOURS - 1] if len(scores) >= _NEIGHBOURS else None
        terms = overlap_terms(query) if best_text else ()
        # 两路共同命中的近邻可为补充材料提供线索。只用首条原文，避免候选间递归传播。
        seed = next((body for v, text, body in candidates if v == peak and text
                     and literals.get(body) is not LiteralMatch.CONFLICT), "")
        related = frozenset(overlap_terms(seed[:700])).difference(terms) if seed and background is not None else frozenset()
        if len(terms) > 64:
            terms = terms[:16] + terms[-48:]
        return cls(peak, best_text, background, terms, related, literals, symbols)

    def parts(
        self, vector: float, text: float, content: str, auto: AutoRecall | None, *, pending: bool = False,
    ) -> tuple[float, float] | None:
        """返回归一化的向量和全文贡献。仅自动召回可舍弃候选，同时约束其追证材料。"""
        lexical = min(1.0, text / self.best_text) if self.best_text else 0.0
        match = self.literals.get(content) if self.literals else None
        if match is LiteralMatch.CONFLICT and auto is not None:
            auto.discarded += 1
            return None
        # 日期可能是参照点，主动检索也可查相似编号。只折减词面贡献，保留语义距离。
        if self.symbols and text:
            # 完整对象比提问中共享的普通词更有区分力，仍只占全文权重。
            lexical = (lexical + 2 * self.symbols.get(content, 0.0)) / 3
        if match is LiteralMatch.CONFLICT or match is LiteralMatch.ALTERNATIVE:
            lexical *= 0.5
        if pending or not self.peak:
            return 0.0, lexical
        semantic = vector / self.peak
        weight, anchored = 1.0, match is LiteralMatch.EXACT or content in self.symbols
        if text and not anchored:
            weight, anchored = _support(self.terms, content)
        if self.background is not None and self.background < vector and semantic < 0.9 and self.related:
            if len(self.related.intersection(overlap_terms(content[:700]))) >= 3:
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
