"""低延迟召回：精确标签和本地混合检索，不调用规划模型或远端图谱。

模型可见：沿用统一记忆格式与归属标签；固定记忆始终保留。
Token 影响：结果复用 top_k 与记忆预算；缓存前缀不变。
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import TYPE_CHECKING, Any

from agent.judgment.evidence import latest_user_text
from core.log import log

from .dated_recall import calendar_guide, calendar_window, include_calendar_sources
from .embedding import read_shared_vector
from .evidence_sources import review_sources
from .memory_types import MemorySearchResult
from .recall_format import interval_guide
from .recall_policy import RecallPolicy, lookup_focus, read_supplement, reference_note_dirs
from .scope_tags import boost_scope_matches, scope_tags_from_entity_scopes
from .store.ranking import AutoRecall

if TYPE_CHECKING:
    from .memory_retriever import MemoryRetriever


async def search_local(retriever: MemoryRetriever, query: str, *,
                       tags: tuple[str, ...] = (), deadline: float | None = None,
                       window: tuple[date, date] | None = None,
                       evidence_candidates: list[MemorySearchResult] | None = None,
                       auto_recall: AutoRecall | None = None,
                       query_vec_task: asyncio.Future[list[float] | None] | None = None) -> list[MemorySearchResult]:
    """有界向量等待后执行本地混合检索，精确标签同时约束全文与向量结果。"""
    k, min_score = retriever.recall_limits()
    loop = asyncio.get_running_loop()
    vector_deadline = min(deadline, loop.time() + 2) if deadline is not None else loop.time() + 2
    vector = None
    try:
        if loop.time() < vector_deadline:
            async with asyncio.timeout_at(vector_deadline):
                vector = (await read_shared_vector(query_vec_task) if query_vec_task is not None
                          else await retriever._embedder.embed_query(query))
    except Exception as exc:
        log(f"快速召回向量不可用，采用本地文本检索: {type(exc).__name__}", "DEBUG", tag="记忆")
        vector = None
    hits = await retriever._store.search_unified(
        query=query, query_vec=vector, query_tags=list(tags) or None,
        require_tags=list(tags) or None, limit=k, min_score=min_score,
        exclude_note_dirs=reference_note_dirs(),
        evidence_candidates=evidence_candidates,
        auto_recall=auto_recall or AutoRecall(),
    )
    if window and not tags and (deadline is None or loop.time() < deadline):
        try:
            async with asyncio.timeout_at(deadline):
                return await include_calendar_sources(retriever._store, window, query, hits, k, vector)
        except TimeoutError:
            pass
    return hits


async def recall_local(retriever: MemoryRetriever, conversation: list[dict], *, scope: str,
                       related_scopes: list[str], policy: RecallPolicy, deadline: float | None = None,
                       query_vec_task: asyncio.Future[list[float] | None] | None = None) -> tuple[list[dict], list[dict]]:
    """按强度选择本地召回路径，标签采用精确交集并保留来源。"""
    store = retriever._store
    profiles: list[dict] = []
    tagged: list[MemorySearchResult] = []
    found: list[MemorySearchResult] = []
    k, _ = retriever.recall_limits()
    focus = retriever._extract_focus_query(conversation) if policy.level != "off" and not policy.tags else ""
    message = latest_user_text(conversation) if focus else ""
    window = calendar_window(focus, message) if policy.level == "fast" and not policy.tags else None

    async def load_profiles() -> None:
        nonlocal profiles
        profiles = await read_supplement(
            retriever._load_entity_profiles([scope, *related_scopes], focus), deadline, [], "实体画像",
        )

    async def load_tags() -> None:
        entries = await store.search_by_tags(list(policy.tags), limit=k)
        tagged.extend(MemorySearchResult.from_entry(entry, 1) for entry in entries)

    async def search() -> None:
        query = retriever._extract_query(conversation)
        if query:
            candidates: list[MemorySearchResult] | None = [] if lookup_focus(scope) and retriever._rerank_client is None else None
            hits = await search_local(retriever, query, tags=policy.tags, window=window, deadline=deadline,
                                      evidence_candidates=candidates, auto_recall=AutoRecall(focus=focus),
                                      query_vec_task=query_vec_task)
            hits = boost_scope_matches(hits, scope_tags_from_entity_scopes([scope, *related_scopes]))
            if candidates and not window:
                hits = await review_sources(store, query, scope, hits, candidates, limit=k, deadline=deadline)
            found.extend(hits)

    async with asyncio.TaskGroup() as tasks:
        if policy.level != "off":
            tasks.create_task(load_tags() if policy.tags else load_profiles())
            if policy.level == "fast":
                tasks.create_task(search())
    results = list({item.id: item for item in [*tagged, *found]}.values())[:k]
    pins = await retriever._load_permanent_pins(results)
    messages: list[dict[str, Any]] = await retriever._format_unified_results([*pins, *results], scope=scope)
    if window:
        messages.append({"role": "system", "content": calendar_guide(focus, message)})
    elif found and not lookup_focus(scope) and (guide := interval_guide(focus)):
        messages.append({"role": "system", "content": guide})
    return profiles, messages
