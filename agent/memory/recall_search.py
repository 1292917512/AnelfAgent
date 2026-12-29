"""单次召回的并发检索与候选融合。

模型可见：向量暂不可用时仍可获得本地全文检索证据，保留原有出处和图谱忙碌提示。
Token 影响：原查询、规划与焦点查询共享已有候选上限，不增加推理请求。
缓存影响：一次召回内共享向量、图谱配置和部分结果，不跨轮缓存失败或改动稳定前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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


async def recall_vector(
    embedder: Embedder, query: str, *, deadline: float | None = None,
    shared: asyncio.Future[list[float] | None] | None = None,
) -> list[float] | None:
    """自动召回的向量等待上限。短预算也为本地全文检索留出时间，不取消外部预取。"""
    now = asyncio.get_running_loop().time()
    if deadline is not None and now >= deadline:
        return None
    budget = min(2.0, (deadline - now) * 0.8) if deadline is not None else 2.0
    try:
        async with asyncio.timeout(budget):
            if shared is not None:
                return await read_shared_vector(shared)
            return await embedder.embed_query(query)
    except Exception as exc:
        log(f"召回向量不可用，保留本地文本检索: {type(exc).__name__}", "DEBUG", tag="记忆")
        return None


@asynccontextmanager
async def prefetch_vector(
    embedder: Embedder, query: str, *, deadline: float | None,
    shared: asyncio.Future[list[float] | None] | None = None,
) -> AsyncIterator[asyncio.Future[list[float] | None] | None]:
    """借用已有预取或启动本次查询，退出时只释放自己创建的任务。"""
    if shared is not None or not query:
        yield shared
        return
    task = asyncio.create_task(recall_vector(embedder, query, deadline=deadline), name="memory.query_vector")
    try:
        yield task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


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
    config: CogneeConfig
    query: str
    limit: int
    min_score: float
    reference_dirs: tuple[str, ...]
    base_vec: list[float] | None
    shared_vector: asyncio.Future[list[float] | None] | None
    evidence: list[MemorySearchResult] | None
    deadline: float
    mentions: list[str] = field(default_factory=list)
    native_candidates: list[MemorySearchResult] = field(default_factory=list)
    partial: dict[SearchTask, list[MemorySearchResult]] = field(default_factory=dict)
    cognee_busy: bool = False
    selection: AutoRecall = field(default_factory=AutoRecall)
    _vectors: dict[str, asyncio.Future[list[float] | None]] = field(default_factory=dict)

    async def extract_mentions(self) -> list[str]:
        return await _query_mentions(self.store, self.query)

    async def _vector(self, query: str) -> list[float] | None:
        """焦点和规划可能使用同一句话。只复用向量，各自的检索范围、评分和出处保持独立。"""
        if query == self.query and self.base_vec is not None and self.shared_vector is None:
            return self.base_vec
        if query in self._vectors:
            return await read_shared_vector(self._vectors[query])
        pending = self._vectors[query] = asyncio.get_running_loop().create_future()
        try:
            vector = await recall_vector(
                self.embedder, query, deadline=self.deadline,
                shared=self.shared_vector if query == self.query else None,
            )
            pending.set_result(vector)
            return vector
        finally:
            if not pending.done():
                pending.cancel()

    async def native(self, query: str, pool_size: int) -> list[MemorySearchResult]:
        vec = await self._vector(query)
        primary = query == self.query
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

        config = self.config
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
        vec = await self._vector(query)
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
        return self.selection.align(results, landed), landed
