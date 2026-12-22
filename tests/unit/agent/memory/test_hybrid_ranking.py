"""真实检索管线的语义优先级、弱证据与显式搜索边界。"""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent.memory.embedding import Embedder
from agent.memory.memory_retriever import MemoryRetriever
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType, RetrievalPlan
from agent.memory.recall_fast import recall_local, search_local
from agent.memory.recall_policy import RecallPolicy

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


async def test_short_reference_reaches_the_fts_pool_before_ranking(store: MemoryStore) -> None:
    for number in range(10, 30):
        await _add(store, f"配方 R-{number} 的确认人是小青。", .8)
    target = await _add(store, "配方 R-1 的确认人是小陆。", .7, "group:qq:8")
    query = "配方 r-1 的确认人是谁？"
    assert (await store.search_fts(query, limit=1))[0][0].id == target
    assert (await store.search_unified(query, limit=1))[0].id == f"mem:{target}"


async def test_conflicting_reference_is_not_reintroduced_by_fallback_or_followup(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    query = "工单 ZT-1 由谁处理？"
    other = await _add(store, "工单 ZT-11 交给于平。", .93, "topic:ticket")
    await _add(store, "工单 ZT-31 交给老徐。", .82)
    retriever = MemoryRetriever(store, Embedder())
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(queries=[query])))
    assert not await retriever.recall([{"role": "user", "content": query}], query_vec=_QUERY)
    assert any(hit.id == f"mem:{other}" for hit in await store.search_unified(query, _QUERY))
    tagged = await search_local(retriever, query, tags=("topic:ticket",), query_vec_task=_no_vector())
    assert tagged[0].id == f"mem:{other}"


def _no_vector() -> asyncio.Future[list[float] | None]:
    vector: asyncio.Future[list[float] | None] = asyncio.get_running_loop().create_future()
    vector.set_result(None)
    return vector


async def _fast(store: MemoryStore, *texts: str) -> str:
    messages = [{"role": "user", "content": text} for text in texts]
    _, results = await recall_local(
        MemoryRetriever(store, Embedder()), messages, scope="", related_scopes=[],
        policy=RecallPolicy(level="fast"), query_vec_task=_no_vector(),
    )
    return "\n".join(m["content"] for m in results)


async def test_reference_selection_preserves_multiple_targets_and_past_topics(store: MemoryStore) -> None:
    await _add(store, "3号仓库由胡晓值守。", .7, "group:qq:8")
    await _add(store, "1号仓库由林月值守。", .8, "user:webui:3")
    await _add(store, "13号仓库由章涛值守。", .9)
    answer = await _fast(store, "3号 和 1号仓库由谁值守？")
    assert "胡晓" in answer and "林月" in answer and "章涛" not in answer
    assert "章涛" in await _fast(store, "1号仓库由谁值守？", "还有哪些仓库由其他人值守？")


async def test_days_are_soft_evidence_not_exclusive_filters(store: MemoryStore) -> None:
    first = await _add(store, "潜水活动6月1号改在沙滩见面。", .7)
    second = await _add(store, "6月11号潜水活动在码头集合。", .8)
    assert (await store.search_unified("6月1号潜水集合位置？"))[0].id == f"mem:{first}"
    hits = await store.search_unified("6月1号和6月11号的潜水地点有区别吗？")
    assert {hit.id for hit in hits} == {f"mem:{first}", f"mem:{second}"}


async def test_amounts_and_earlier_versions_are_not_competing_ids(store: MemoryStore) -> None:
    await _add(store, "设备预算30000元。", .88)
    await _add(store, "活动预算10000元。", .75)
    await _add(store, "方案 V1 预计用时三天。", .8)
    await _add(store, "方案 V2 预计用时两天。", .85)
    answer = await _fast(store, "设备预算20000元够不够？方案 V3 之前预计用时多久？")
    assert "设备预算30000" in answer and "方案 V1" in answer and "方案 V2" in answer
    await _add(store, "第一代 HD-4 镜头遮光罩停产。", .85)
    assert "HD-4" in await _fast(store, "HD-5 镜头上一代还生产遮光罩吗？")


async def test_date_in_common_does_not_override_different_ticket_in_notes(store: MemoryStore, tmp_path: Path) -> None:
    from agent.memory.memory_sync import index_single_file

    for number, person in [(11, "韩南"), (1, "林竹")]:
        path = tmp_path / f"{number}.md"
        path.write_text(f"6月1号工单 Z-{number} 交给{person}。", encoding="utf-8")
        await index_single_file(store, Embedder(), path, f"memory/{path.name}")
    query = "6月1号工单 Z-1 交给谁？"
    answer = await _fast(store, query)
    assert "林竹" in answer and "韩南" not in answer
    assert any("韩南" in hit.snippet for hit in await store.search_unified(query))
