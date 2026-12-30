"""本地混合召回的词面支持与邻域对比，记忆和便签共享。

模型可见：多词命中优先于孤立的重合词。自动召回跳过缺乏证据的向量近邻，主动查询保留候选。
Token 影响：只减少低置信候选，不增加模型调用或召回预算。
缓存影响：只改变动态材料，不修改稳定前缀。
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field

from agent.vector_space import VectorSpace

from ..memory_types import MemoryEntry, MemorySearchResult, RetrievalSignals
from ..memory_utils import FileSignature
from ._shared import decay_half_life_hours, file_temporal_decay, frequency_boost, temporal_weight, time_decay
from .fts import LexicalQuery
from .identifiers import LiteralMatch, SymbolQuery, conflicting_names, literal_matches
from .term_evidence import Support, verify_terms

_TERM = re.compile(r"(?=([一-鿿]{2}))|([a-z0-9]{2,})")
_NEIGHBOURS = 10
_RELATED_LIMIT = .9
_Revision = tuple[str, str, int | None, FileSignature | None]


def _revision(item: MemoryEntry | MemorySearchResult) -> _Revision:
    if isinstance(item, MemoryEntry):
        return "memory", f"mem:{item.id}", item.version, None
    return item.source, item.id, item.version, item.file_signature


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
    context: str = ""
    _measured: dict[str, tuple[VectorSpace, dict[_Revision, float]]] = field(default_factory=dict, repr=False)

    def observe(self, query: str, space: VectorSpace | None, candidates: list[Candidate]) -> None:
        """只暂存连续对话和当前句的已测近邻，不保留正文、向量或规划分支。"""
        if (space and self.context and self.focus != self.context and query in (self.context, self.focus)
                and _weight("vec", .6)):
            self._measured[query] = (space, {
                _revision(c.item): c.signals.similarity for c in candidates if c.signals.similarity is not None
            })

    def align(
        self, lanes: list[list[MemorySearchResult]], planned: int,
    ) -> list[list[MemorySearchResult]]:
        """只对两路同空间、同修订的交集比较平均相似度。未测的线索保留原评分。"""
        if len(lanes) - planned != 2 or len(self._measured) != 2:
            return lanes
        base_space, base = self._measured[self.context]
        focus_space, focus = self._measured[self.focus]
        if base_space != focus_space:
            return lanes
        scores = {key: (score + focus[key]) / 2 for key, score in base.items() if key in focus}
        if len(scores) < 2:
            return lanes
        # 以共同观测的均值为中性点。单边未测的材料没有奖惩，不能因少测一路天然占优。
        center = math.fsum(scores.values()) / len(scores)
        result = lanes[:planned]
        for lane in lanes[planned:]:
            aligned = []
            for hit in lane:
                if hit.signals and (score := scores.get(_revision(hit))) is not None:
                    adjusted = hit.score * (1 + score - center)
                    hit = hit.model_copy(update={"score": min(max(1., hit.score), adjusted)})
                aligned.append(hit)
            result.append(aligned)
        return result


def _related_scores(
    query: str, candidates: list[tuple[float, float, str]], support: dict[str, Support],
    literals: dict[str, LiteralMatch], peak: float, background: float | None,
) -> dict[tuple[float, str], float]:
    """配套材料只从同一条原文扩展。比较本批真实近邻，保留同文不同相似度的独立观测。"""
    if background is None or background >= peak * _RELATED_LIMIT:
        return {}
    neighbours = [(v, body) for v, _, body in candidates
                  if v > background and literals.get(body) is not LiteralMatch.CONFLICT]
    companions = [(v, body) for v, body in neighbours if v / peak < _RELATED_LIMIT]
    if not companions:
        return {}
    seed = next((body for v, body in neighbours if v == peak and body in support), "")
    if not seed:
        return {}
    terms = frozenset(overlap_terms(seed[:700])).difference(overlap_terms(query))

    def linked(body: str) -> bool:
        return len(terms.intersection(overlap_terms(body[:700]))) >= 3

    scores = {(v, body): min(_RELATED_LIMIT, v / peak * 1.05) for v, body in companions if linked(body)}
    if not scores:
        return {}
    # 较近的原文仍须独立通过筛选。仅在正文和当前话题的支持都不弱时，避免关联加分颠倒语义次序。
    evidence = [support[body] for _, body in scores if body in support]
    strength = max((hit.strength for hit in evidence), default=0.)
    foreground = max((hit.foreground for hit in evidence), default=0.)
    floor = max(scores.values())
    for v, body in neighbours:
        if v == peak or v / peak < _RELATED_LIMIT:
            continue
        hit = support.get(body)
        if hit and hit.strength >= strength and hit.foreground >= foreground and linked(body):
            scores[v, body] = floor
    return scores


@dataclass(frozen=True, slots=True)
class Relevance:
    """记忆与文件共享原文证据和向量邻域。检索路的分数只表示该路实际命中。"""

    peak: float
    has_text: bool
    background: float | None
    related: dict[tuple[float, str], float]
    literals: dict[str, LiteralMatch]
    symbols: dict[str, float]
    symbol_variants: frozenset[str]
    symbol_weight: float
    support: dict[str, Support]
    strongest: float
    focus_peak: float
    focus_weight: float

    @classmethod
    def for_query(
        cls, query: str | LexicalQuery, candidates: list[tuple[float, float, str]], *, auto: AutoRecall | None = None,
    ) -> Relevance:
        lexical = LexicalQuery.prepare(query)
        query = lexical.raw
        focus = auto.focus if auto else query
        bodies = [body for _, _, body in candidates]
        literals = literal_matches(query, focus, bodies)
        targets = lexical.targets if (focus or query) == (lexical.primary or query) else SymbolQuery.from_text(query, focus)
        symbols, variants = targets.compare(bodies)
        if auto is not None:
            _mark_conflicts(query, focus, candidates, literals)
        similar = (LiteralMatch.ALTERNATIVE, LiteralMatch.CONFLICT)
        has_text = any(text for _, text, _ in candidates)
        support = verify_terms(lexical, bodies)
        strongest = foreground = named = 0.
        for body, hit in support.items():
            if literals.get(body) in similar or body in variants:
                continue
            strongest = max(strongest, hit.strength)
            foreground = max(foreground, hit.foreground)
            if body in symbols:
                named = max(named, hit.strength)
        # 名称完全匹配的原文也最能回答问题时保留原权重。孤立名称按正文支持的相对强度折算。
        symbol_weight = 2 * named / strongest if named and strongest else 2.
        # 只命中常见词或补充双字时，保留连续背景的权重。
        focus_weight = min(1., foreground / math.log1p(len(bodies))) if foreground else 0.
        # 同一条材料的副本不能填满背景样本，语义关联只允许从首条原文扩展一次。
        scores = sorted({v for v, _, _ in candidates if v > 0}, reverse=True)
        peak = scores[0] if scores else 0.
        background = scores[_NEIGHBOURS - 1] if len(scores) >= _NEIGHBOURS else None
        related = _related_scores(query, candidates, support, literals, peak, background)
        return cls(
            peak=peak, has_text=has_text, background=background, related=related, literals=literals,
            symbols=symbols, symbol_variants=variants, symbol_weight=symbol_weight, support=support,
            strongest=strongest, focus_peak=foreground, focus_weight=focus_weight,
        )

    @property
    def contrast(self) -> float:
        """相对背景余弦距离缩短的比例。样本不足时沿用已配置的权重。"""
        if self.background is None or self.background >= 1.:
            return 1.
        return min(1., (self.peak - self.background) / (1. - self.background))

    def parts(
        self, signals: RetrievalSignals, content: str, auto: AutoRecall | None,
    ) -> tuple[float, float] | None:
        """返回语义和词面贡献。原文核验不依赖是否进入全文前列。"""
        match = self.literals.get(content)
        if match is LiteralMatch.CONFLICT and auto is not None:
            auto.discarded += 1
            return None
        vector = signals.similarity or 0.0
        pending = signals.vector_state == "pending"
        hit = self.support.get(content)
        signals.support = hit.strength if hit else 0.0
        if hit and self.focus_peak:
            current = hit.foreground / self.focus_peak
            if hit.continuity and self.background is not None and vector > self.background:
                current = max(current, hit.continuity * vector / self.peak)
            signals.foreground = min(1., current) * self.focus_weight
        # 不同全文表的 BM25 基线不同。使用各自检索名次，并以共享原文证据校验。
        rank = signals.text_rank
        lexical = 3 / (2 + rank) if rank else 0.0
        if self.strongest:
            verified = min(1., signals.support / self.strongest)
            lexical = (lexical + verified) / 2
        if self.peak and not pending and hit:
            lexical *= min(1., 2 * hit.coverage)
        exact = match is LiteralMatch.EXACT or content in self.symbols
        if self.symbols:
            lexical = (lexical + self.symbol_weight * self.symbols.get(content, 0.0)) / (1 + self.symbol_weight)
        if match is LiteralMatch.EXACT:
            lexical = (lexical + 1.) / 2
        if match in (LiteralMatch.CONFLICT, LiteralMatch.ALTERNATIVE):
            lexical *= 0.5
        if pending or not self.peak:
            if auto is not None and not exact and not (hit and hit.standalone):
                auto.discarded += 1
                return None
            return 0.0, lexical
        semantic = vector / self.peak
        if self.background is None:
            return semantic, lexical
        linked = self.related.get((vector, content), 0.)
        if linked and semantic < _RELATED_LIMIT:
            return linked, lexical
        gap = self.peak - self.background
        position = max(0., (vector - self.background) / gap) if gap > 0 else 0.
        if auto is not None and not exact and not (hit and hit.anchored) and vector < 0.75:
            # 全文池有截断。未入池的候选也能凭原文与自身的语义区分度通过核验。
            contrast = self.contrast
            individual = contrast * position
            joint = hit and hit.distinctive and rank and position > 0.
            if not hit:
                flat = contrast < 0.25 and individual < 0.2
            elif joint or hit.well_covered:
                flat = contrast < 0.05
            else:
                flat = contrast < 0.1 and not (hit.corroborates and individual >= 0.05)
            weak = not joint and vector < self.background + 0.25 * gap
            if signals.foreground < 0.5 and (flat or weak):
                auto.discarded += 1
                return None
        # 原始相似度相近时保留小部分权重区别背景与最强近邻。
        if gap > 0:
            semantic *= .9 + .1 * position
        return max(semantic, linked), lexical


@dataclass(slots=True)
class Candidate:
    """本地一次检索中的原件及各路观测。入池、相关度判断和交付分阶段执行。"""

    item: MemoryEntry | MemorySearchResult
    signals: RetrievalSignals = field(default_factory=RetrievalSignals)
    tag: float = 0.
    score: float = 0.
    _result: MemorySearchResult | None = field(default=None, repr=False)

    @property
    def body(self) -> str:
        if self._result is not None:
            return self._result.display_text(500)
        return self.item.content if isinstance(self.item, MemoryEntry) else self.item.snippet

    def text_hit(self, rank: int, score: float, *, pending: bool) -> None:
        self.signals.text_score = score
        self.signals.text_rank = rank
        if pending:
            self.signals.vector_state = "pending"

    def vector_hit(self, rank: int, score: float) -> None:
        self.signals.similarity = score
        self.signals.vector_rank = rank
        self.signals.vector_state = "matched"

    def result(self, query: LexicalQuery) -> MemorySearchResult:
        if self._result is None:
            self._result = (
                MemorySearchResult.from_entry(self.item, self.score, focus=query.focus if len(self.body) > 300 else None)
                if isinstance(self.item, MemoryEntry) else self.item
            )
        hit = self._result
        hit.score = self.score
        hit.signals = self.signals
        return hit


@dataclass(slots=True)
class SearchTrace:
    """单次离线诊断的候选视图，含未通过筛选的原文，仅供本地评测，不作为交付材料。"""

    candidates: list[Candidate] = field(default_factory=list, repr=False)
    vector_available: bool = False


def _weight(name: str, default: float) -> float:
    from core.config import get_config_float

    return get_config_float("memory_search_w_" + name, default)


def rank_candidates(
    candidates: list[Candidate], query: LexicalQuery, *, auto: AutoRecall | None, vector_available: bool,
    tags_requested: bool, filtered: bool, min_score: float, memory_limit: int,
    trace: SearchTrace | None = None,
) -> list[Candidate]:
    """同一向量空间、同一证据尺度下融合，不把访问次数或索引缺口当作来源偏好。"""
    if not vector_available:
        # 并行检索期间模型可能已切换。保留同批全文、标签原件，释放失效的向量命中。
        current = []
        for c in candidates:
            if c.signals.vector_rank:
                if not (c.signals.text_rank or c.tag):
                    continue
                c.signals.similarity = c.signals.vector_rank = None
                c.signals.vector_state = "unavailable"
            current.append(c)
        candidates = current
    if trace is not None:
        trace.candidates = candidates
        trace.vector_available = vector_available
    if not candidates:
        return []
    w_vec, w_fts, w_tag = _weight("vec", .6), _weight("fts", .25), _weight("tag", .15) if tags_requested else 0.
    w_semantic, w_decay = _weight("semantic", .7), _weight("decay", .3)
    w_recency, w_frequency, w_importance = _weight("recency", .5), _weight("frequency", .3), _weight("importance", .2)
    now = auto.as_of if auto else time.time()
    half_life = decay_half_life_hours()
    entries = [c.item for c in candidates if isinstance(c.item, MemoryEntry)]
    # 长记忆和文件用相同的展示窗口核验；远处不相干的段落不能拼成同一条证据。
    for candidate in candidates:
        if isinstance(candidate.item, MemoryEntry) and len(candidate.item.content) > 500:
            candidate.result(query)
    max_access = max((entry.access_count for entry in entries), default=0)
    relevance = Relevance.for_query(query, [
        ((c.signals.similarity or 0.) if w_vec else 0., (c.signals.text_score or 0.) if w_fts else 0., c.body)
        for c in candidates
    ], auto=None if filtered else auto)
    if not relevance.peak:
        w_vec = 0.
    if not relevance.has_text:
        w_fts = 0.
    results = []
    best_name: Candidate | None = None
    variants: list[tuple[Candidate, float]] = []
    for c in candidates:
        signals = c.signals
        if vector_available and signals.vector_state == "unavailable" and not (filtered and isinstance(c.item, MemorySearchResult)):
            signals.vector_state = "outside"
        pending = signals.vector_state == "pending"
        body = c.body
        parts = relevance.parts(signals, body, None if filtered or c.tag else auto)
        if parts is None:
            continue
        vec_weight = 0. if pending else w_vec
        pieces = {"vec": parts[0] * vec_weight, "fts": parts[1] * w_fts, "tag": c.tag * w_tag}
        total = vec_weight + w_fts + w_tag
        semantic = sum(pieces.values()) / total if total else 0.
        if w_fts and vec_weight and signals.support and signals.text_rank and not c.tag:
            # 近邻难以区分时降低它对独立全文证据的压制。没有向量命中的原件仍不获得向量分。
            grounded = pieces["fts"] / (w_fts + w_tag + vec_weight * relevance.contrast)
            if grounded > semantic:
                semantic = grounded
                signals.winner = "fts"
        if relevance.focus_weight and w_fts:
            # 只有当前句在原文中有支持时才参与加权。省略主语时仍由完整对话提供线索。
            semantic += (signals.foreground - relevance.focus_weight * semantic) / 3
        entry = c.item
        if isinstance(entry, MemoryEntry):
            decay = (time_decay(entry.timestamp, half_life_hours=half_life, now=now) * w_recency
                     + frequency_boost(entry.access_count, max_access) * w_frequency + entry.importance * w_importance)
            multiplier = temporal_weight(entry.metadata, entry.timestamp, now=now)
        else:
            # 常青文件与新写入、普通重要性、未访问的原件基准相同。带日期的文件保留原有衰减。
            decay = w_recency + .5 * w_importance
            multiplier = file_temporal_decay(entry.path, now=now)
        c.score = (w_semantic * semantic + w_decay * decay) * multiplier
        if c.score < min_score and not (isinstance(entry, MemoryEntry) and len(entries) <= memory_limit):
            continue
        if semantic and not signals.winner:
            signals.winner = max(pieces, key=pieces.__getitem__)
        if w_fts and w_semantic and relevance.symbol_variants:
            if body in relevance.symbols and (best_name is None or c.score > best_name.score):
                best_name = c
            elif body in relevance.symbol_variants and not c.tag:
                variants.append((c, .5 * w_semantic * semantic * multiplier))
        results.append(c)
    if best_name is not None and best_name.score >= min_score and variants:
        # 只有超过完整命中的近名才需要消歧，至多折减一半相关度。不改变标签、时效与重要性。
        for item, discount in variants:
            if item.score > best_name.score:
                item.score = max(best_name.score, item.score - discount)
        results.sort(key=lambda item: (item.score, item is best_name), reverse=True)
    else:
        results.sort(key=lambda item: item.score, reverse=True)
    return results
