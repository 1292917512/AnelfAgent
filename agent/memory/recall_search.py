"""单次召回的并发检索与候选融合。

模型可见：可选重排模型只看问题和候选原文，主思维仍收到带原始出处的动态材料。
Token 影响：沿用已有候选上限，深查有不同原文可比较时才请求重排，每条最多 500 字符。
缓存影响：一次召回内共享向量、图谱配置和部分结果，不跨轮缓存失败或改动稳定前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from core.log import log

from . import metrics
from .embedding import read_shared_vector
from .evidence_followup import CANDIDATE_LIMIT
from .evidence_sources import evidence_deadline
from .memory_types import MemorySearchResult
from .recall_policy import ReadFailure, mention_deadline, read_supplement
from .store.ranking import AutoRecall

if TYPE_CHECKING:
    from agent.llm.model_api import ModelAPI

    from .cognee.config import CogneeConfig
    from .embedding import Embedder
    from .memory_store import MemoryStore

SearchTask = asyncio.Task[list[MemorySearchResult]]
_Vector = list[float] | None


async def rerank_candidates(
    models: ModelAPI | None, query: str, results: list[MemorySearchResult], limit: int, *, deadline: float,
) -> list[MemorySearchResult] | None:
    """重排链共享本次预算。只有取得完整评分才接管顺序，否则保留本地排序与追证能力。"""
    if models is None or len(results) < 2 or limit < 1:
        return None
    try:
        if not models.list_models("rerank"):
            return None
        documents = [item.display_text(500) for item in results]
        if len({text for text in documents if text.strip()}) < 2:
            return None
        now = asyncio.get_running_loop().time()
        end = evidence_deadline(now, deadline)
        if end <= now:
            metrics.incr("recall.rerank_no_budget")
            return None
        async with asyncio.timeout_at(end):
            response = await models.rerank(query, documents, top_n=limit, timeout=end - now)
        # 协议层统一检查索引、数量和有限分值。成功时只复制重排选中的候选。
        ordered = [
            results[item["index"]].model_copy(update={"score": item["relevance_score"]})
            for item in response.value
        ]
        metrics.incr("recall.reranked")
        return ordered
    except TimeoutError:
        metrics.incr("recall.rerank_timeout")
    except Exception as exc:
        metrics.incr("recall.rerank_failed")
        log(f"重排不可用，保留原有材料: {type(exc).__name__}", "DEBUG", tag="记忆")
    return None


async def recall_vector(
    embedder: Embedder, query: str, *, deadline: float | None = None,
    shared: asyncio.Future[list[float] | None] | None = None,
    on_error: ReadFailure | None = None,
) -> list[float] | None:
    """共享向量等待上限。短预算也为本地全文检索留出时间，不取消外部预取。"""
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
        if on_error is not None:
            on_error("查询向量", exc)
        log(f"召回向量不可用，保留本地文本检索: {type(exc).__name__}", "DEBUG", tag="记忆")
        return None


@asynccontextmanager
async def prefetch_vector(
    embedder: Embedder, query: str, *, deadline: float | None,
    shared: asyncio.Future[list[float] | None] | None = None,
    enabled: bool = True,
) -> AsyncIterator[asyncio.Future[list[float] | None] | None]:
    """借用已有预取或启动本次查询，退出时只释放自己创建的任务。"""
    if not enabled:
        yield None
        return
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


async def _query_mentions(store: MemoryStore, query: str, on_error: ReadFailure | None = None) -> list[str]:
    try:
        return await store.extract_query_mentions(query)
    except Exception as exc:
        if on_error is not None:
            on_error("提及识别", exc)
        log(f"查询提及识别失败: {type(exc).__name__}", "DEBUG", tag="思维")
        return []


async def prepare_query(
    store: MemoryStore, embedder: Embedder | None, query: str, tags: list[str],
    *, deadline: float | None = None, on_error: ReadFailure | None = None,
) -> tuple[list[str] | None, list[float] | None]:
    """主动召回与诊断共用查询准备，显式权重标签优先于自动识别的提及。"""
    if not query:
        return tags or None, None
    mentions_read = read_supplement(
        _query_mentions(store, query, on_error), mention_deadline(deadline) if deadline is not None else None,
        [], "提及识别", on_error=on_error,
    )
    if embedder is None or not store.can_search_vectors:
        mentions, vector = await mentions_read, None
    else:
        mentions, vector = await asyncio.gather(
            mentions_read, recall_vector(embedder, query, deadline=deadline, on_error=on_error),
        )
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
    start: Callable[[Coroutine[Any, Any, _Vector]], asyncio.Task[_Vector]]
    mentions: list[str] = field(default_factory=list)
    native_candidates: list[MemorySearchResult] = field(default_factory=list)
    partial: dict[SearchTask, list[MemorySearchResult]] = field(default_factory=dict)
    cognee_busy: bool = False
    selection: AutoRecall = field(default_factory=AutoRecall)
    _vectors: dict[str, asyncio.Task[_Vector]] = field(default_factory=dict)

    async def extract_mentions(self) -> list[str]:
        return await _query_mentions(self.store, self.query)

    def prefetch(self, query: str) -> None:
        """每个问题只启动一个向量等待者，生命周期由本轮召回统一管理。"""
        primary = query == self.query
        if not self.store.can_search_vectors or query in self._vectors:
            return
        if primary and self.base_vec is not None and self.shared_vector is None:
            return
        self._vectors[query] = self.start(recall_vector(
            self.embedder, query, deadline=self.deadline, shared=self.shared_vector if primary else None,
        ))

    async def native(self, query: str, pool_size: int, *, focus: bool = False) -> list[MemorySearchResult]:
        """向量在途时复用全文预读。焦点和规划可以共用向量，各自保留标签范围和候选。"""
        self.prefetch(query)
        primary = not focus and query == self.query
        pending = self._vectors.get(query)

        async def resolve(_: Iterable[str]) -> _Vector:
            vec = self.base_vec if query == self.query else None
            if pending is not None:
                vec = await read_shared_vector(pending)
            if primary:
                self.base_vec = vec
            return vec

        hits = await self.store.search_unified(
            query=query, query_vec=resolve if pending is not None and not pending.done() else await resolve(()),
            query_tags=None if focus else self.mentions or None, limit=pool_size,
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
                metrics.incr("recall.timeout")
        return self.selection.align(results, landed), landed
