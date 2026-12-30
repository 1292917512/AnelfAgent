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

from ..note_markdown import HEADING, markdown_lines
from .fts import LexicalQuery
from .tokenizer import word_specificity

_WORD = re.compile(r"[a-z0-9]")
_JOINED = re.compile(r"(?=([一-鿿]{3}))")
_BREAKS = re.compile(r"[。！？；\n]")


@dataclass(frozen=True, slots=True)
class Support:
    """原文支持强度与独立命中数。连续子词和包含它们的长词只算一个位置。"""

    strength: float = 0.0
    anchored: bool = False
    coverage: float = 0.0
    distinctive: bool = False
    foreground: float = 0.0
    continuity: float = 0.0
    standalone: bool = False
    well_covered: bool = False
    corroborates: bool = False


def _heading_support(body: str, hits: list[tuple[int, str]], weights: dict[str, float]) -> float:
    """候选中实际出现的 Markdown 标题可以补充上下文，围栏内的代码不作标题。"""
    if not (body.startswith("#") or "\n#" in body):
        return 0.
    if "```" in body or "~~~" in body:
        headings = (m[2] for _, line, prose in markdown_lines(body.splitlines()) if prose and (m := HEADING.match(line)))
    else:
        headings = (m[2] for m in HEADING.finditer(body))
    terms = tuple(t for _, t in hits)
    best = 0.
    for line in headings:
        best = max(best, sum(weights[t] for _, t in _positions(line.casefold(), terms)))
    return best


def _positions(text: str, terms: Iterable[str], offset: int = 0) -> list[tuple[int, str]]:
    """按查询词顺序找首次命中。ASCII 词检查边界，嵌在长词中时再搜索完整词。"""
    matches = []
    for word in terms:
        start = text.find(word, offset)
        if start < 0:
            continue
        if word.isascii() and word.isalnum() and (
            (start and _WORD.match(text, start - 1)) or _WORD.match(text, start + len(word))
        ):
            pattern = re.compile(rf"(?<![a-z0-9]){word}(?![a-z0-9])")
            if not (hit := pattern.search(text, start + 1)):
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
        for pos, other in taken:
            if start < pos + len(other) and pos < start + len(word):
                break
        else:
            taken.append((start, word))
    return sorted(taken)


def _local_weight(hits: list[tuple[int, str]], weights: dict[str, float], total: float) -> float:
    """按原文位置滑动同一个窗口，取相邻命中的最大权重和。"""
    if hits[-1][0] - hits[0][0] < 120:
        return total
    best = current = 0.
    left = 0
    for pos, term in hits:
        current += weights[term]
        while hits[left][0] <= pos - 120:
            current -= weights[hits[left][1]]
            left += 1
        best = max(best, current)
    return best


def _repeated_context(
    text: str, words: list[str], anchor: str, start: int, left: int, right: int,
) -> bool:
    """用原文核对同一句内的再次提及，截断边缘和嵌套子串不能算作独立实词。"""
    for pos, word in _positions(text, words, left):
        end = pos + len(word)
        if word != anchor and end <= right and (end <= start or pos >= start + len(anchor)):
            return True
    return False


def verify_terms(query: LexicalQuery, contents: Iterable[str]) -> dict[str, Support]:
    """在同一候选集统计词频。按局部共同命中比较，不因无关附注或所在索引的大小改变强度。"""
    words = {term.casefold() for term in query.words}
    terms = tuple(dict.fromkeys(t.casefold() for t in query.terms))
    if not terms:
        return {}
    foreground = query.foreground
    if len(terms) > 64:
        terms = tuple(dict.fromkeys((*[w for w in terms if w in foreground], *terms[:16], *terms[-48:])))[:64]
        words.intersection_update(terms)
    fold = any(t.upper() != t for t in terms)
    found = {}
    for body in dict.fromkeys(contents):
        text = body.casefold() if fold else body
        found[body] = _positions(text, terms)
    counts = Counter(word for matches in found.values() for _, word in matches)
    # 候选整体未充分覆盖问题时，避免几个散落的常用词把话题带偏。
    well_covered = bool(words) and len(counts.keys() & words) >= .75 * len(words)
    joined = {t for t in _JOINED.findall(query.raw) if t[:2] in counts and t[1:] in counts}
    specificity = {term: word_specificity(term) for term in counts}
    information = {t: specificity[t] * math.log1p(len(found) / n) for t, n in counts.items()}
    half_information = math.log1p(len(found)) / 2
    weights: dict[str, float] = {}
    for term in counts:
        # 长词的子串仍可能是被分词切开的专名，跨词边界的偶合只作旁证。
        scale = 1. if term in words or not words else .75 if any(term in w for w in words) else .35
        weights[term] = scale * information[term]
    result: dict[str, Support] = {}
    word_count = len(words) or len(terms)
    required = 1 / 3 if well_covered else .5
    for body, matches in found.items():
        if not matches:
            continue
        hits = _independent(matches, words)
        start, word = hits[0]
        solid = []
        for pos, term in hits:
            if weights[term] > weights[word]:
                start, word = pos, term
            if term in words or not words:
                solid.append(term)
        total = weights[word] if len(hits) == 1 else sum(weights[t] for _, t in hits)
        # 相距较远的词仍有贡献，共同出现在可展示窗口内才计满。
        local = _local_weight(hits, weights, total)
        coverage = min(1., len(hits) / word_count)
        anchored = coverage >= required or len(solid) >= 4 or any(len(w) >= 5 or w.isdigit() for w in solid)
        left = max(0, start - 80)
        for boundary in _BREAKS.finditer(body, left, start):
            left = boundary.end()
        end = _BREAKS.search(body, start, start + 80)
        right = end.start() if end else min(len(body), start + 80)
        span = right - left
        density = 1 + max(0., 1 - span / 80)
        # 短句中的孤立词需同时考虑通用频率和本批区分度，候选很少时也不能把常用词当成专名。
        specific = span <= 40 and information[word] >= half_information
        distinct = len(solid) >= 2 or specific
        # 多问和追问允许一条原文只回答其中一件事。相邻实词须属于同一句，排除跨段拼接。
        together = corroborates = False
        if len(solid) >= 2 and not (anchored or well_covered):
            together = sum(left <= pos < right and term in words for pos, term in hits) >= 2
            # 重复提及只作独立语义命中的旁证，不能单独触发全文召回。
            corroborates = together or (word in solid and _repeated_context(
                body.casefold() if fold else body, solid, word, start, left, right,
            ))
        standalone = anchored or specific or together or (well_covered and distinct)
        # 两个重叠双字必须在原文中也相连。短语只给有限加权，不增加独立命中数。
        phrase = min(len(hits), sum(t in body for t in joined)) if joined and len(matches) > 1 else 0
        current = sum(weights[t] for _, t in hits if t in foreground) if foreground else 0.0
        # 同一段中同时提到本轮与前文实词才算承接，单独的历史关键词不能主动抢占焦点。
        continuity = 0.
        if current and any(t in foreground for t in solid):
            continuity = min(1., sum(specificity[t] for t in solid if t not in foreground))
        strength = (total + local) * density / 2 * (1 + phrase / (2 * len(hits)))
        strength += 2 * _heading_support(body, hits, weights)
        result[body] = Support(
            strength=strength, anchored=anchored, coverage=coverage, distinctive=distinct,
            foreground=current, continuity=continuity, standalone=standalone, well_covered=well_covered,
            corroborates=corroborates,
        )
    return result
