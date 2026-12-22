"""单次召回的并发检索与候选融合。

模型可见：沿用召回证据与图谱忙碌提示。
Token 影响：原查询、规划与焦点查询共享已有候选上限。
缓存影响：按请求持有向量与部分结果，不进入稳定前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from core.log import log

from .embedding import read_shared_vector
from .evidence_followup import CANDIDATE_LIMIT
from .memory_types import MemorySearchResult
from .store.ranking import AutoRecall

if TYPE_CHECKING:
    from .cognee.config import CogneeConfig
    from .embedding import Embedder
    from .memory_store import MemoryStore

SearchTask = asyncio.Task[list[MemorySearchResult]]


async def _query_mentions(store: MemoryStore, query: str) -> list[str]:
    try:
        return await store.extract_query_mentions(query)
    except Exception as exc:
        log(f"查询提及识别失败: {exc}", "DEBUG", tag="思维")
        return []


async def prepare_query(
    store: MemoryStore, embedder: Embedder | None, query: str, tags: list[str],
) -> tuple[list[str] | None, list[float] | None]:
    """主动召回与诊断共用查询准备，显式权重标签优先于自动识别的提及。"""
    if not query:
        return tags or None, None
    if embedder is None:
        mentions, vector = await _query_mentions(store, query), None
    else:
        mentions, vector = await asyncio.gather(_query_mentions(store, query), embedder.embed_query(query))
    return list(dict.fromkeys(tags + mentions)) or None, vector


@dataclass(slots=True)
class RecallSearch:
    """只持有本轮共享的候选、向量和诊断。任务所有权与截止时间由召回入口管理。"""

    store: MemoryStore
    embedder: Embedder
    config: Callable[[], CogneeConfig]
    query: str
    limit: int
    min_score: float
    reference_dirs: tuple[str, ...]
    base_vec: list[float] | None
    shared_vector: asyncio.Future[list[float] | None] | None
    evidence: list[MemorySearchResult] | None
    mentions: list[str] = field(default_factory=list)
    native_candidates: list[MemorySearchResult] = field(default_factory=list)
    partial: dict[SearchTask, list[MemorySearchResult]] = field(default_factory=dict)
    cognee_busy: bool = False
    selection: AutoRecall = field(default_factory=AutoRecall)

    async def extract_mentions(self) -> list[str]:
        return await _query_mentions(self.store, self.query)

    async def native(self, query: str, pool_size: int) -> list[MemorySearchResult]:
        primary = query == self.query
        if primary and self.shared_vector is not None:
            vec = await read_shared_vector(self.shared_vector)
        elif primary and self.base_vec is not None:
            vec = self.base_vec
        else:
            vec = await self.embedder.embed_query(query)
        if primary:
            self.base_vec = vec
        hits = await self.store.search_unified(
            query=query, query_vec=vec, query_tags=self.mentions or None, limit=pool_size,
            min_score=self.min_score, exclude_note_dirs=self.reference_dirs,
            evidence_candidates=self.evidence if primary else None,
            auto_recall=self.selection,
        )
        if self.evidence is not None and primary:
            self.native_candidates.extend(hits[:CANDIDATE_LIMIT])
        return hits

    async def federated(
        self, query: str, *, node_names: list[str] | None = None, remote_after: SearchTask | None = None,
    ) -> list[MemorySearchResult]:
        from .cognee.fusion import RecallDiagnostics, federated_search
        from .cognee.runtime import get_cognee_client

        owner = asyncio.current_task()

        def preserve(results: list[MemorySearchResult]) -> None:
            if owner is not None:
                self.partial[owner] = results

        config = self.config()
        diagnostic = RecallDiagnostics()
        try:
            return await federated_search(
                self.native(query, self.limit * config.recall_pool_multiplier),
                query=query, client=get_cognee_client(), config=config, limit=self.limit,
                query_tags=self.mentions or None, node_names=node_names, on_results=preserve,
                resolve_sources=self.store.resolve_memory_references, diagnostics=diagnostic,
                remote_after=remote_after,
            )
        finally:
            self.cognee_busy |= diagnostic.cognee == "busy"

    async def focus(self, query: str) -> list[MemorySearchResult]:
        vec = await self.embedder.embed_query(query)
        return await self.store.search_unified(
            query=query, query_vec=vec, limit=self.limit, min_score=self.min_score,
            exclude_note_dirs=self.reference_dirs, auto_recall=self.selection,
        )

    async def collect(
        self, planned: list[SearchTask], base: SearchTask, focus: SearchTask | None, deadline: float,
    ) -> tuple[list[list[MemorySearchResult]], int]:
        """按计划顺序收集已完成结果；超时时保留本地部分命中，只有计划查询计入共识。"""
        lanes = [*planned, base]
        if focus is not None:
            lanes.append(focus)
        _, pending = await asyncio.wait(lanes, timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
        results: list[list[MemorySearchResult]] = []
        landed = 0
        for index, task in enumerate(lanes):
            if task in pending:
                partial = self.partial.get(task)
                if not partial:
                    continue
                results.append(partial)
            elif task.cancelled():
                continue
            elif (error := task.exception()) is not None:
                log(f"召回检索失败: {error}", "DEBUG", tag="思维")
                continue
            else:
                results.append(task.result())
            if index < len(planned):
                landed += 1
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            log(f"召回超时，保留 {len(results)}/{len(lanes)} 路结果", "DEBUG" if results else "WARNING", tag="思维")
            if not results:
                from . import metrics
                metrics.incr("recall.timeout")
        return results, landed
