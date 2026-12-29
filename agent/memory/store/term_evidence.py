"""核对候选原文中的词面证据，不访问数据库或模型。

模型看到经相同规则比较的本地材料，词频和命中位置只在本次检索有效。
Token 沿用检索上限，不新增调用。缓存只影响动态召回，不修改稳定前缀。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from .fts import LexicalQuery
from .tokenizer import word_specificity

_WORD = re.compile(r"[a-z0-9]+")
_BREAKS = re.compile(r"[。！？；\n]")


@dataclass(frozen=True, slots=True)
class Support:
    """原文支持强度与独立命中数。连续子词和包含它们的长词只算一个位置。"""

    strength: float = 0.0
    anchored: bool = False
    coverage: float = 0.0
    distinctive: bool = False
    foreground: float = 0.0


def _positions(text: str, terms: tuple[str, ...]) -> list[tuple[int, str]]:
    folded = text.casefold()
    matches = []
    for word in terms:
        start = folded.find(word)
        if start == -1:
            continue
        if word.isascii() and _WORD.fullmatch(word):
            hit = re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", folded)
            if hit is None:
                continue
            start = hit.start()
        matches.append((start, word))
    return matches


def _independent(matches: list[tuple[int, str]], words: set[str]) -> list[tuple[int, str]]:
    """优先保留完整词，跨词双字不能挤掉相邻的两个正常词。"""
    if len(matches) < 2:
        return matches
    taken: list[tuple[int, str]] = []
    for start, word in sorted(matches, key=lambda pair: (pair[1] not in words, -len(pair[1]), pair[0])):
        if all(start >= pos + len(other) or pos >= start + len(word) for pos, other in taken):
            taken.append((start, word))
    return sorted(taken)


def verify_terms(query: LexicalQuery, contents: Iterable[str]) -> dict[str, Support]:
    """在同一候选集统计词频。按局部共同命中比较，不因无关附注或所在索引的大小改变强度。"""
    words = {term.casefold() for term in query.words}
    terms = tuple(dict.fromkeys(t.casefold() for t in query.terms))
    if not terms:
        return {}
    foreground = query.foreground
    if len(terms) > 64:
        terms = tuple(dict.fromkeys((*[w for w in terms if w in foreground], *terms[:16], *terms[-48:])))[:64]
    found = {body: _positions(body, terms) for body in dict.fromkeys(contents)}
    counts = Counter(word for matches in found.values() for _, word in matches)
    weights: dict[str, float] = {}
    for term, count in counts.items():
        # 长词的子串仍可能是被分词切开的专名，跨词边界的偶合只作旁证。
        scale = 1. if term in words or not words else .75 if any(term in w for w in words) else .35
        weights[term] = scale * word_specificity(term) * math.log1p(len(found) / count)
    result: dict[str, Support] = {}
    for body, matches in found.items():
        if not matches:
            continue
        hits = _independent(matches, words)
        total = sum(weights[t] for _, t in hits)
        # 相距较远的词仍有贡献，共同出现在可展示窗口内才计满。
        local = total
        if hits[-1][0] - hits[0][0] > 120:
            local = max(sum(weights[t] for j, t in hits if i <= j < i + 120) for i, _ in hits)
        solid = [w for _, w in hits if w in words or not words]
        coverage = min(1., len(hits) / (len(words) or len(terms)))
        anchored = (coverage >= 1 / 3 or len(solid) >= 3 or any(len(w) >= 5 or w.isdigit() for w in solid))
        start, word = max(hits, key=lambda p: weights[p[1]])
        left = max(0, start - 80)
        for boundary in _BREAKS.finditer(body, left, start):
            left = boundary.end()
        end = _BREAKS.search(body, start, start + 80)
        right = end.start() if end else min(len(body), start + 80)
        span = right - left
        density = 1 + max(0., 1 - span / 80)
        distinct = len(solid) >= 2 or (span <= 40 and counts[word] * 3 <= len(found))
        # 连续短语的重叠双字只给有限加权，不重复贡献独立命中数。
        phrase = min(len(hits), len(matches) - len(hits))
        current = sum(weights[t] for _, t in hits if t in foreground) if foreground else 0.0
        strength = (total + local) * density / 2 * (1 + phrase / (2 * len(hits)))
        result[body] = Support(strength, anchored, coverage, distinct, current)
    return result
