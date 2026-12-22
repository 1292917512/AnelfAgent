"""真实检索管线的语义优先级、弱证据与显式搜索边界。"""

from __future__ import annotations

import asyncio
import math
from unittest.mock import AsyncMock

import pytest

from agent.memory.embedding import Embedder
from agent.memory.memory_retriever import MemoryRetriever
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType, RetrievalPlan
from agent.memory.recall_fast import search_local

_QUERY = [1.0, 0.0]


async def _add(store: MemoryStore, text: str, similarity: float, *tags: str) -> int:
    return await store.add(MemoryEntry(
        memory_type=MemoryType.SEMANTIC, content=text, tags=list(tags),
        embedding=[similarity, math.sqrt(1 - similarity ** 2)],
    ))


async def test_single_incidental_word_does_not_outrank_a_cross_channel_paraphrase(store: MemoryStore) -> None:
    target = await _add(store, "西塔消防演练由纪青统筹。", .65, "group:qq:8")
    await _add(store, "负责人要在周四签收包裹。", .54, "user:webui:2")
    hits = await store.search_unified("谁负责组织西边高楼的防火逃生训练？", _QUERY)
    assert hits[0].id == f"mem:{target}" and "group:qq:8" in hits[0].tags


async def test_recall_keeps_related_detail_and_distinguishes_similar_identifiers(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall

    head = await _add(store, "实验室光谱仪搬迁前取下石英透镜。", .68, "group:qq:8")
    detail = await _add(store, "石英透镜装在木盒里，存放于南柜。", .51, "user:webui:3")
    for i in range(10):
        await _add(store, f"每周常规检查 {i}", .45 + i * .002)
    hits = await store.search_unified("光谱仪移动前怎么做？零件放哪里？", _QUERY, auto_recall=AutoRecall())
    assert [hit.id for hit in hits] == [f"mem:{head}", f"mem:{detail}"]

    await _add(store, "RD-114 交付西区", .67)
    exact = await _add(store, "RD-11 交付东区", .66)
    assert (await store.search_unified("RD-11 交付去哪？", _QUERY))[0].id == f"mem:{exact}"

    for i in range(10):
        await _add(store, f"另一份收藏记录 {i}", .68)
    assert await store.search_unified("仪器如何搬运？", _QUERY, auto_recall=AutoRecall())


async def test_flat_vector_neighbourhood_does_not_fill_context_but_remains_searchable(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for i in range(12):
        await _add(store, f"货架维修负责人 {i}", .48 + i * .004, "topic:rack")
    query = "海洋馆的动物喂养由谁负责？"
    retriever = MemoryRetriever(store, Embedder())
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(queries=[query])))
    assert await store.search_unified(query, _QUERY)
    assert not await retriever.recall([{"role": "user", "content": query}], query_vec=_QUERY)

    vector = asyncio.get_running_loop().create_future()
    vector.set_result(_QUERY)
    candidates: list[MemorySearchResult] = []
    assert not await search_local(retriever, query, query_vec_task=vector, evidence_candidates=candidates)
    assert not candidates
    assert await search_local(retriever, query, tags=("topic:rack",), query_vec_task=vector)
    assert await search_local(retriever, "货架维修", query_vec_task=vector)
    target = await _add(store, "水族馆的饵料归青禾管理。", .83, "user:qq:33")
    matches = await search_local(retriever, query, query_vec_task=vector)
    assert [hit.id for hit in matches] == [f"mem:{target}"]


async def test_unified_search_avoids_decoding_vectors_and_keeps_pending_text_hits(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.memory.store import _shared

    for i in range(12):
        await _add(store, f"Notebook {i}", .72)
    target = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="Jasper backup"))
    assert (await store.search_vector(_QUERY))[0][0].embedding
    assert (await store.search_fts("Notebook"))[0][0].embedding
    decoded: list[int] = []
    unpack = _shared.unpack_embedding

    def track(blob: bytes) -> list[float]:
        decoded.append(len(blob))
        return unpack(blob)

    monkeypatch.setattr(_shared, "unpack_embedding", track)
    assert (await store.search_unified("Jasper backup", _QUERY))[0].id == f"mem:{target}"
    indexed = await store.search_unified("Notebook", _QUERY, limit=3)
    monkeypatch.setattr(store, "_vec_available", False)
    fallback = await store.search_unified("Notebook", _QUERY, limit=3)
    assert len(indexed) == len(fallback) == 3
    assert not decoded
