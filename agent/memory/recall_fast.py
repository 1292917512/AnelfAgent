"""低延迟召回：精确标签和本地混合检索，不调用规划模型或远端图谱。

模型可见：问题命中优先，标签近期记录只补空位。慢查询不遮蔽画像、标签记录或永久记忆。
Token 影响：复用已有 top_k 与记忆预算，合并相同出处。
缓存影响：置顶内容按固定顺序装配，不随本轮命中更换。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import date
from typing import TYPE_CHECKING

from agent.judgment.evidence import latest_user_text

from .dated_recall import calendar_guide, calendar_window, include_calendar_sources
from .evidence_sources import review_sources
from .memory_types import MemorySearchResult
from .recall_format import interval_guide
from .recall_policy import (
    RECENT_BACKFILL_LIMIT,
    RecallPolicy,
    lookup_focus,
    read_supplement,
    reference_note_dirs,
    search_deadline,
)
from .recall_search import prefetch_vector, recall_vector
from .scope_tags import boost_scope_matches, scope_tags_from_entity_scopes
from .store.identifiers import exact_targets, literal_tokens
from .store.ranking import AutoRecall

if TYPE_CHECKING:
    from .memory_retriever import MemoryRetriever


def has_exact_evidence(focus: str, contents: Iterable[str]) -> bool:
    """短等待只用于所有目标都能在本次原文中定位的情况。"""
    missing = exact_targets(focus)
    if not missing:
        return False
    for content in contents:
        found = {hit[0].casefold() for hit in literal_tokens(content, wanted=missing)}
        if found:
            missing = missing.difference(found)
            if not missing:
                return True
    return False


async def search_local(retriever: MemoryRetriever, query: str, *,
                       tags: tuple[str, ...] = (), deadline: float | None = None,
                       window: tuple[date, date] | None = None,
                       evidence_candidates: list[MemorySearchResult] | None = None,
                       focus: str = "",
                       query_vec_task: asyncio.Future[list[float] | None] | None = None) -> list[MemorySearchResult]:
    """在共享向量仍在途时先查本地原文，有明确证据时只短暂等待语义补充。"""
    k, min_score = retriever.recall_limits()
    loop = asyncio.get_running_loop()
    now = loop.time()
    if deadline is not None and now >= deadline:
        return []
    selection = AutoRecall(focus=focus)
    embedder = retriever._embedder
    vector: list[float] | None = None
    async with prefetch_vector(embedder, query, deadline=deadline, shared=query_vec_task,
                               enabled=retriever._store.can_search_vectors) as shared:
        async def finish(contents: Iterable[str]) -> list[float] | None:
            nonlocal vector
            cutoff = deadline
            if shared is None:
                return None
            if not shared.done() and has_exact_evidence(focus or query, contents):
                # 让及时到达的同一个向量参与混排，慢请求不再挡住已核对的原文。
                early = loop.time() + 0.08
                cutoff = min(early, deadline) if deadline is not None else early
            vector = await recall_vector(embedder, query, deadline=cutoff, shared=shared)
            return vector

        query_vector = finish if shared is not None and not shared.done() else await finish(())
        hits = await read_supplement(
            retriever._store.search_unified(
                query=query, query_vec=query_vector,
                require_tags=list(tags) or None, limit=k, min_score=min_score, exclude_note_dirs=reference_note_dirs(),
                evidence_candidates=evidence_candidates, auto_recall=selection,
            ),
            deadline, [], "本地混合检索",
        )
    if window and not tags and (deadline is None or loop.time() < deadline):
        return await read_supplement(
            include_calendar_sources(retriever._store, window, query, hits, k, vector), deadline, hits, "日历补查",
        )
    return hits


async def recall_local(retriever: MemoryRetriever, conversation: list[dict], *, scope: str,
                       related_scopes: list[str], policy: RecallPolicy, deadline: float | None = None,
                       query_vec_task: asyncio.Future[list[float] | None] | None = None) -> tuple[list[dict], list[dict]]:
    """按强度选择本地召回路径，标签采用精确交集并保留来源。"""
    store = retriever._store
    cutoff = search_deadline(asyncio.get_running_loop().time(), deadline) if deadline is not None else None
    profiles: list[dict] = []
    tagged: list[MemorySearchResult] = []
    found: list[MemorySearchResult] = []
    k, _ = retriever.recall_limits()
    query = retriever._extract_query(conversation) if policy.level == "fast" else ""
    focus = retriever._extract_focus_query(conversation) if policy.level != "off" and not policy.tags else ""
    message = latest_user_text(conversation) if focus else ""
    window = calendar_window(focus, message) if policy.level == "fast" and not policy.tags else None

    async def load_profiles() -> None:
        nonlocal profiles
        profiles = await read_supplement(
            retriever._load_entity_profiles([scope, *related_scopes], focus), cutoff, [], "实体画像",
        )

    async def load_tags() -> None:
        limit = min(k, RECENT_BACKFILL_LIMIT) if query else k
        entries = await read_supplement(store.search_by_tags(list(policy.tags), limit=limit), cutoff, [], "精确标签")
        flags = {"recent": True} if query else None
        tagged.extend(MemorySearchResult.from_entry(entry, 1, flags=flags) for entry in entries)

    async def search() -> None:
        candidates: list[MemorySearchResult] | None = [] if lookup_focus(scope) else None
        hits = await search_local(retriever, query, tags=policy.tags, window=window, deadline=cutoff,
                                  evidence_candidates=candidates, focus=focus,
                                  query_vec_task=query_vec_task)
        hits = boost_scope_matches(hits, scope_tags_from_entity_scopes([scope, *related_scopes]))
        if candidates and not window:
            hits = await review_sources(store, query, scope, hits, candidates, limit=k, deadline=deadline)
        found.extend(hits)

    async with asyncio.TaskGroup() as tasks:
        pins = tasks.create_task(read_supplement(retriever.load_permanent_pins(), cutoff, [], "永久记忆"))
        if policy.level != "off":
            tasks.create_task(load_tags() if policy.tags else load_profiles())
            if query:
                tasks.create_task(search())
    selected: dict[str, MemorySearchResult] = {}
    for item in (*found, *tagged):
        selected.setdefault(item.id, item)
    messages = await retriever.format_results([*pins.result(), *selected.values()], scope=scope, deadline=deadline, limit=k)
    if window:
        messages.append({"role": "system", "content": calendar_guide(focus, message)})
    elif found and not lookup_focus(scope) and (guide := interval_guide(focus)):
        messages.append({"role": "system", "content": guide})
    return profiles, messages
