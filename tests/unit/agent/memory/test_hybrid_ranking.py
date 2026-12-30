"""真实检索管线的语义优先级、弱证据与显式搜索边界。"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable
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


def test_related_boost_respects_stronger_evidence_and_the_current_turn() -> None:
    from agent.memory.memory_types import RetrievalSignals
    from agent.memory.store.fts import LexicalQuery
    from agent.memory.store.ranking import Relevance

    query = LexicalQuery("shipping warehouse delivery", "delivery")
    linked = "optical glass lenses"
    direct = f"{linked} warehouse delivery"
    previous = f"{linked} shipping warehouse"
    companion = f"{linked} delivery"
    rows = [(1., 1., f"{linked} shipping"), (.91, .8, direct), (.91, .8, previous)]
    rows.extend((n / 100, 0., f"inventory {n}") for n in (98, 97, 96, 95, 94, 93, 89, 80))

    def contribution(rel: Relevance, body: str, score: float = .91) -> float:
        signals = RetrievalSignals(similarity=score, vector_state="matched")
        parts = rel.parts(signals, body, None)
        assert parts is not None and signals.similarity == score
        return parts[0]

    standalone = contribution(Relevance.for_query(query, rows), direct)
    rows.append((.89, .6, companion))
    for batch in (rows, rows[::-1]):
        rel = Relevance.for_query(query, batch)
        assert rel.support[previous].strength >= rel.support[companion].strength
        assert contribution(rel, direct) >= contribution(rel, companion, .89) > standalone
        assert contribution(rel, previous) == standalone


def test_semantic_peak_uses_verified_words_even_outside_the_full_text_pool() -> None:
    from agent.memory.memory_types import RetrievalSignals
    from agent.memory.store.ranking import AutoRecall, Relevance

    query = "码头 轮船 维修 截止 日期 哪天 船票 窗口"
    body = "轮船已送去维修"
    nearby = [(0.59 - i * .003, .2, f"其他材料 {i}") for i in range(9)]
    selection = AutoRecall(focus=query)
    rel = Relevance.for_query(query, [(.6, 0., body), *nearby], auto=selection)
    assert rel.support[body].distinctive and not rel.support[body].anchored
    signals = RetrievalSignals(similarity=.6, vector_rank=1, vector_state="matched")
    assert rel.parts(signals, body, selection)
    assert signals.text_rank is None and signals.support > 0
    tied = [(.6 - i * .001, .2, f"邻居 {i}") for i in range(1, 10)]
    flat = Relevance.for_query(query, [(.6, 0., body), *tied])
    assert flat.parts(signals, body, selection) is None
    # 别的文档有强语义支持，不能替当前候选提供分数。
    weaker = RetrievalSignals(similarity=.585, vector_rank=4, vector_state="matched")
    assert rel.parts(weaker, body, selection) is None

    repeated = "轮船已靠岸。维修期间轮船停航。"
    unrelated = "轮船已靠岸。\n维修期间停业。"
    background = [(score, weight, f"轮船 {i}") for i, (score, weight, _) in enumerate(nearby)]
    for text, expected in [(repeated, True), (unrelated, False)]:
        evidence = Relevance.for_query(query, [(.6, 0., text), *background], auto=selection)
        assert bool(evidence.parts(signals, text, selection)) is expected


def test_similar_semantic_evidence_does_not_require_an_exact_score_tie() -> None:
    from agent.memory.memory_types import RetrievalSignals
    from agent.memory.store.ranking import AutoRecall, Relevance

    scores = [.68, .679, .64, .63, .625, .62, .61, .60, .595, .59]
    rows = [(v, 0., f"archive {i}") for i, v in enumerate(scores)]
    rel = Relevance.for_query("harbor", rows)
    selection = AutoRecall(focus="harbor")
    kept = [i for i, (v, _, body) in enumerate(rows)
            if rel.parts(RetrievalSignals(similarity=v, vector_rank=i + 1), body, selection)]
    assert kept == [0, 1]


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


async def test_local_text_precedes_slow_vector_once_and_keeps_external_reader(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.memory.recall_fast import has_exact_evidence

    right = await _add(store, "jadecoil 的发布地点是大连", .86)
    assert not has_exact_evidence("jadecoil", ["jadecoilBackup"])
    assert not has_exact_evidence("ContextAssembly 和 scope_id", ["ContextAssembly 和 scope_id_test"])
    assert has_exact_evidence("ContextAssembly 和 scope_id", ["ContextAssembly", "scope_id"])
    assert not has_exact_evidence("普通口语提问", ["普通口语提问"])
    retriever = MemoryRetriever(store, Embedder())
    shared = asyncio.get_running_loop().create_future()
    memory = AsyncMock(wraps=store._search.search_fts)
    files = AsyncMock(wraps=store._files.search_chunks_fts)
    monkeypatch.setattr(store._search, "search_fts", memory)
    monkeypatch.setattr(store._files, "search_chunks_fts", files)
    results = await asyncio.wait_for(search_local(retriever, "jadecoil", query_vec_task=shared), 1)
    assert results[0].id == f"mem:{right}" and not shared.done()
    memory.assert_awaited_once()
    files.assert_awaited_once()
    shared.set_result(_QUERY)
    assert await shared == _QUERY


async def test_timely_vector_merges_into_prepared_text_pool(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _add(store, "项目标识 ProjectManager", .21)
    match = await _add(store, "发布项目由陈莹负责", .99)
    retriever = MemoryRetriever(store, Embedder())
    vector = asyncio.get_running_loop().create_future()
    native = store._search.search_fts

    async def complete(*args, **kwargs):
        rows = await native(*args, **kwargs)
        vector.set_result(_QUERY)
        return rows

    lexical = AsyncMock(side_effect=complete)
    monkeypatch.setattr(store._search, "search_fts", lexical)
    result = await asyncio.wait_for(
        search_local(retriever, "ProjectManager 谁负责", query_vec_task=vector), 1,
    )
    assert result[0].id == f"mem:{match}"
    lexical.assert_awaited_once()


@pytest.mark.parametrize("action", ["update", "pending", "delete", "withdraw", "access"])
async def test_revision_changes_while_vector_is_in_flight(store: MemoryStore, action: str) -> None:
    from agent.memory.recall_materials import prepare_materials

    mid = await _add(store, "陶艺展的作品在东馆。", .86)
    first = await store.search_unified("陶艺展")
    entry = await store.get(mid)
    assert entry and first[0].version == 1

    async def finish(contents: Iterable[str]) -> list[float]:
        assert entry.content in contents
        if action == "delete":
            assert await store.delete(mid)
        elif action == "withdraw":
            await store.update_importance(mid, 0.)
        elif action == "access":
            await store.record_access([mid])
        else:
            entry.content = "展品搬到了北楼。"
            assert await store.update(entry, new_embedding=_QUERY if action == "update" else None)
        return _QUERY

    evidence: list[MemorySearchResult] = []
    hits = await store.search_unified("陶艺展", finish, evidence_candidates=evidence)
    assert evidence == hits
    assert await prepare_materials(store, first, "") == (first if action == "access" else [])
    if action == "update":
        fresh, = hits
        assert fresh.version == 2 and fresh.snippet == entry.content
        assert fresh.signals and fresh.signals.vector_rank == 1 and fresh.signals.text_rank is None
    elif action == "access":
        assert hits[0].version == 1 and hits[0].snippet == entry.content
    else:
        assert not hits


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


@pytest.mark.parametrize(("label", "codes", "missing"), [
    ("登记单", ("AA430102", "AA430103"), "AA430101"),
    ("档案", ("639120", "639102"), "639012"),
    ("箱号", ("K07", "K70"), "K77"),
])
async def test_missing_serial_excludes_conflicting_records_but_allows_explicit_lookup(
    store: MemoryStore, label: str, codes: tuple[str, str], missing: str,
) -> None:
    query = f"{label} {missing} 由谁保管？"
    a = await _add(store, f"{label} {codes[0]}由林月保管。", .95, "group:qq:8")
    assert "林月" in await _fast(store, query)
    b = await _add(store, f"{label} {codes[1]}由陈青保管。", .90, "user:webui:3")
    assert not await _fast(store, query)
    assert {h.id for h in await store.search_unified(query, _QUERY)} == {f"mem:{a}", f"mem:{b}"}
    exact = await _fast(store, f"{label} {codes[1]} 由谁保管？")
    assert "陈青" in exact and "林月" not in exact


@pytest.mark.parametrize(("first", "second", "target"), [
    ("金额 12345 元", "金额 23456 元", "金额 18000 元"),
    ("总计 10500 人", "总计 20000 人", "总计 18000 人"),
    ("版本 V01", "版本 V02", "版本 V03"),
])
async def test_numeric_comparisons_keep_neighboring_values(
    store: MemoryStore, first: str, second: str, target: str,
) -> None:
    await _add(store, f"之前的记录为{first}。", .90)
    await _add(store, f"之前的记录为{second}。", .88)
    answer = await _fast(store, f"{target} 和之前的记录比较如何？")
    assert first in answer and second in answer


async def test_quantities_versions_and_distinct_families_remain_evidence(store: MemoryStore) -> None:
    await _add(store, "工程预算 23000元。", .86)
    await _add(store, "工程预算 23456元。", .88)
    await _add(store, "软件版本 V11 支持导出。", .90)
    await _add(store, "软件版本 V12 支持合并。", .87)
    assert "23456" in await _fast(store, "工程预算 25678元够用吗？")
    assert "V11" in await _fast(store, "软件版本 V13 之前的版本支持导出吗？")
    await _add(store, "登记单 T313131 需要另附文件。", .94)
    await _add(store, "登记单 T313132 需要另附文件。", .98)
    assert "V12" in await _fast(store, "登记单 T313130 和软件版本 V12 分别有什么要求？")


async def test_shared_number_in_another_series_requires_supporting_context(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall

    await _add(store, "工单 RD-14 由方怡跟进。", .87)
    await _add(store, "工单 RD-15 由薛安跟进。", .86)
    unrelated = await _add(store, "16号仓库的值班人员是吴童。", .96, "group:qq:14")
    related = await _add(store, "16号仓库需先核对工单再放货。", .81, "user:webui:3")
    query = "谁来跟进工单 RD-16？"
    for vector in (_QUERY, None):
        hits = await store.search_unified(query, vector, auto_recall=AutoRecall(focus=query))
        assert [hit.id for hit in hits] == [f"mem:{related}"]
        assert any(h.id == f"mem:{unrelated}" for h in await store.search_unified(query, vector))
    assert "吴童" in await _fast(store, "16号仓库的值班人员是谁？")


async def test_reference_selection_preserves_multiple_targets_and_past_topics(store: MemoryStore) -> None:
    await _add(store, "3号仓库由胡晓值守。", .7, "group:qq:8")
    await _add(store, "1号仓库由林月值守。", .8, "user:webui:3")
    await _add(store, "13号仓库由章涛值守。", .9)
    answer = await _fast(store, "3号 和 1号仓库由谁值守？")
    assert "胡晓" in answer and "林月" in answer and "章涛" not in answer
    assert "章涛" in await _fast(store, "1号仓库由谁值守？", "还有哪些仓库由其他人值守？")


async def test_multilane_time_decay_is_stable_and_future_notes_do_not_gain_weight(store: MemoryStore) -> None:
    from agent.memory.store._shared import file_temporal_decay
    from agent.memory.store.ranking import AutoRecall

    start = 1_700_000_000.0
    await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="归档计划", timestamp=start))
    policy = AutoRecall(focus="归档计划", as_of=start)
    first = await store.search_unified("归档计划", auto_recall=policy)
    second = await store.search_unified("归档计划", auto_recall=policy)
    later = await store.search_unified("归档计划", auto_recall=AutoRecall(focus=policy.focus, as_of=start + 86400))
    assert first[0].score == second[0].score > later[0].score
    assert file_temporal_decay("memory/events/2030-01-01.md", now=start) == 1
    assert 0 < file_temporal_decay("memory/events/2023-11-01.md", now=start) < 1


async def test_days_are_soft_evidence_not_exclusive_filters(store: MemoryStore) -> None:
    first = await _add(store, "潜水活动6月1号改在沙滩见面。", .7)
    second = await _add(store, "6月11号潜水活动在码头集合。", .8)
    assert (await store.search_unified("6月1号潜水集合位置？"))[0].id == f"mem:{first}"
    hits = await store.search_unified("6月1号和6月11号的潜水地点有区别吗？")
    assert {hit.id for hit in hits} == {f"mem:{first}", f"mem:{second}"}


@pytest.mark.parametrize(("query", "wanted", "similar"), [
    ("ZX-9917 交付地址", "订单 ZX-9917 已确定交付到银河大道 35 号。", "ZX-9918 交付地址为车站东路。"),
    ("2026-11-12 故障记录", "王林在 2026-11-12 记下的故障原因是供电问题。", "2026-11-11 的故障记录已经关闭。"),
])
async def test_exact_identifiers_rank_ahead_of_more_similar_unlabelled_alternatives(
    store: MemoryStore, query: str, wanted: str, similar: str,
) -> None:
    right = await _add(store, wanted, .86)
    other = await _add(store, similar, .91)
    hits = await store.search_unified(query, _QUERY)
    assert [hit.id for hit in hits] == [f"mem:{right}", f"mem:{other}"]


@pytest.mark.parametrize("target", ["ContextAssembly", "scope_id"])
async def test_exact_symbol_is_soft_evidence_with_word_boundaries(store: MemoryStore, target: str) -> None:
    from agent.memory.store.ranking import AutoRecall

    key = await _add(store, f"配置的实现保存在 {target} 中", .86)
    for name in (f"Other{target}", f"{target}Factory", f"{target}_backup"):
        await _add(store, f"请帮我确认 {name} 在项目里具体有什么用", .89)
    query = f"请帮我确认 {target} 在项目里具体有什么用"
    for vector in (None, _QUERY):
        hits = await store.search_unified(query, vector, auto_recall=AutoRecall(focus=query))
        assert hits[0].id == f"mem:{key}"
        assert len(hits) > 1
    other = await _add(store, "配置另有助手 ServiceCatalog", .86)
    hits = await store.search_unified(f"不是 {target}，要找 ServiceCatalog 实现的配置")
    assert {f"mem:{key}", f"mem:{other}"}.issubset({hit.id for hit in hits[:3]})
    assert await store.search_unified("不存在的 MissingCatalog 是否还有配置？")


def test_lowercase_words_require_a_complete_code_name_in_the_actual_evidence() -> None:
    from agent.memory.store.identifiers import symbol_coverage

    question = "How do I troubleshoot flowmachine in this project?"
    snippets = ["Project troubleshooting", "FlowMachineBackup", "x_flowmachine", "flowmachine", "FlowMachine"]
    assert symbol_coverage(question, question, snippets) == {"FlowMachine": 1.0}
    assert not symbol_coverage(question, "other topic", snippets)
    assert not symbol_coverage("project", "", snippets)
    assert not symbol_coverage("about the process", "", ["Process about this project"])
    assert symbol_coverage("FlowMachine", "", ["flowmachine"]) == {"flowmachine": 1.0}


def test_near_names_require_a_confirmed_target_and_do_not_hide_comparisons() -> None:
    from agent.memory.store.identifiers import SymbolQuery

    query = SymbolQuery.from_text("compare flowmachine and TaskQueue in this project")
    other = "project FlowMachineV2"
    assert query.compare([other, "project"])[1] == frozenset()
    both = "FlowMachine and TaskQueue"
    partial = "flowmachine or taskqueue_backup"
    comparison = "TaskQueue uses FlowMachineV2"
    coverage, variants = query.compare([other, partial, both, comparison, "project"])
    assert coverage == {both: 1., comparison: .5}
    assert variants == {other, partial}


@pytest.mark.parametrize("name", ["CloudBasket", "delivery_zone"])
async def test_repeated_product_mentions_cannot_replace_support_for_the_question(
    store: MemoryStore, name: str,
) -> None:
    from agent.memory.store.ranking import AutoRecall

    for topic in ("账户注销", "首次注册", "发票抬头", "售后服务"):
        await _add(store, f"{name} 的{topic}说明。", .69)
    right = await _add(store, "预约配送失败后，可以重新选择日期。", .70)
    question = f"{name} 的预约配送失败后能重新选择日期吗？"
    for vector in (None, _QUERY):
        hits = await store.search_unified(question, vector, auto_recall=AutoRecall(focus=question))
        assert hits[0].id == f"mem:{right}"
        assert any(name in h.snippet for h in hits)


async def test_lower_scoring_related_names_keep_their_independent_evidence(store: MemoryStore) -> None:
    exact = await _add(store, "HarborLight 设备维护计划及实施要求", .97)
    near = await _add(store, "HarborLightBackup 介绍运输日程", .70)
    other = await _add(store, "CampusGarden 介绍运输日程", .70)
    hits = await store.search_unified("HarborLight", _QUERY)
    assert hits[0].id == f"mem:{exact}"
    scores = {r.id: r.score for r in hits}
    assert scores[f"mem:{near}"] == pytest.approx(scores[f"mem:{other}"], abs=1e-6)


async def test_a_name_below_the_cutoff_cannot_lower_an_eligible_variant(store: MemoryStore) -> None:
    exact = await _add(store, "WestStation 的设备需要检修。", .48)
    near = await _add(store, "WestStationParking 检修排期已经发布。", .99)
    question = "WestStation 的检修排期"
    hits = await store.search_unified(question, _QUERY)
    assert [r.id for r in hits] == [f"mem:{exact}", f"mem:{near}"]
    threshold = hits[0].score + .01
    filtered = await store.search_unified(question, _QUERY, min_score=threshold)
    assert filtered[0].id == f"mem:{near}" and filtered[0].score >= threshold


async def test_name_similarity_does_not_change_the_contribution_of_explicit_tags(store: MemoryStore) -> None:
    tag = "topic:warehouse"
    await _add(store, "ParcelDesk", .5)
    near = await _add(store, "ParcelDeskBackup", .5, tag)
    other = await _add(store, "另一份登记表", .5, tag)
    results = await store.search_unified("ParcelDesk", query_tags=[tag])
    tagged = {r.id: r for r in results if tag in r.tags}
    assert tagged[f"mem:{near}"].score == pytest.approx(tagged[f"mem:{other}"].score)
    assert all(r.signals and r.signals.winner == "tag" for r in tagged.values())


async def test_symbol_does_not_override_stronger_semantics_or_unrelated_focus(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall, Relevance

    await _add(store, "ServiceCatalog 是另一个客户端列表", .2)
    right = await _add(store, "服务列表管理员是陈莹", .97)
    assert (await store.search_unified("谁管理 ServiceCatalog 这个列表", _QUERY))[0].id == f"mem:{right}"
    alternate = Relevance.for_query("ServiceCatalog", [(0., 1., "ServiceCatalog")],
                                    auto=AutoRecall(focus="最新问的是同事的办公地点"))
    assert not alternate.symbols


async def test_amounts_and_earlier_versions_are_not_competing_ids(store: MemoryStore) -> None:
    await _add(store, "设备预算30000元。", .88)
    await _add(store, "活动预算10000元。", .75)
    await _add(store, "方案 V1 预计用时三天。", .8)
    await _add(store, "方案 V2 预计用时两天。", .85)
    answer = await _fast(store, "设备预算20000元够不够？方案 V3 之前预计用时多久？")
    assert "设备预算30000" in answer and "方案 V1" in answer and "方案 V2" in answer
    await _add(store, "第一代 HD-4 镜头遮光罩停产。", .85)
    assert "HD-4" in await _fast(store, "HD-5 镜头上一代还生产遮光罩吗？")


async def test_dotted_version_is_a_soft_exact_anchor(store: MemoryStore) -> None:
    exact = await _add(store, "客户端 v3.2 默认关闭推送。", .76)
    patch = await _add(store, "客户端 v3.2.1 已开启推送。", .86)
    await _add(store, "客户端 v3.20 已开启推送。", .89)
    query = "V3.2 开启推送了吗？"
    assert (await store.search_unified(query, _QUERY))[0].id == f"mem:{exact}"
    comparison = await _fast(store, "比较客户端 v3.2 和 v3.2.1 的推送设置")
    assert "默认关闭" in comparison and "v3.2.1 已开启" in comparison
    assert any(hit.id == f"mem:{patch}" for hit in await store.search_unified("v3.2.2 之前的推送设置", _QUERY))


async def test_similar_named_rows_do_not_create_a_missing_subject(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall

    for index, name in enumerate(("江北", "江东", "湖南")):
        await _add(store, f"{name}书院的值班室在{index + 1}号楼。", .85 + index / 100, f"topic:{name}")
    query = "江南书院的值班室在哪？"
    assert not await _fast(store, query)
    assert await store.search_unified(query, _QUERY)
    assert await store.search_unified(query, _QUERY, require_tags=["topic:江北"], auto_recall=AutoRecall(focus=query))
    assert "江北书院" in await _fast(store, "江北书院的值班室在哪？")
    assert "湖南书院" in await _fast(store, "江南书院和湖南书院有多远？")
    assert "江北书院" in await _fast(store, "江北和江南书院的值班室在哪里？")
    assert "江北书院" in await _fast(store, "哪些书院有值班室？")
    await _add(store, "江东书院的值班室曾经接待过江南书院访客。", .87)
    assert "江南书院访客" in await _fast(store, query)


async def test_missing_series_preserves_context_but_not_unrelated_vector_fallback(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall

    for number in (35, 39):
        await _add(store, f"标本 XR_{number} 须冷藏。", .9)
    await _add(store, "常温保存的标本有 XR_31。", .94)
    await _add(store, "抽屉里放着档案卡片。", .61)
    related = await _add(store, "标本均应存放在二号楼。", .7)
    query = "标本 XR_3 需要存放在哪里？"
    hits = await store.search_unified(query, _QUERY, auto_recall=AutoRecall(focus=query))
    assert [h.id for h in hits] == [f"mem:{related}"]


def test_versions_exclude_decimals_and_cannot_match_a_longer_release() -> None:
    from agent.memory.store.identifiers import literal_tokens

    text = "预算 12.30，设备 V2.7 和 v2.70，服务地址 127.0.0.1，SDK v2.7.1。"
    assert [m[0] for m in literal_tokens(text)] == ["V2.7", "v2.70", "v2.7.1"]
    assert [m[0] for m in literal_tokens(text, wanted=frozenset({"v2.7"}))] == ["V2.7"]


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


@pytest.mark.parametrize(("target_is_file", "vector_target", "vector_rest"), [
    (False, False, False), (True, False, False),
    (False, False, True), (True, False, True),
    (False, True, False), (True, True, False),
    (False, True, True), (True, True, True),
])
async def test_same_evidence_competes_across_sources_during_backfill(
    store: MemoryStore, target_is_file: bool, vector_target: bool, vector_rest: bool,
) -> None:
    from agent.memory.memory_utils import pack_embedding
    from agent.memory.store.ranking import AutoRecall

    question = "橡树剧社暑期排练时间改到哪天？"
    answer = "橡树剧社的暑期排练调整到每周五。" + "附录中还有其他说明。" * 22
    chunks = []
    for i in range(19):
        target = i == 0
        text = answer if target else f"例行检查时间另行通知，编号 {i}。"
        vector = [1., 0.] if target else [.4 + i / 500, 1.]
        available = vector_target if target else vector_rest
        if target == target_is_file:
            chunks.append({
                "id": str(i), "hash": str(i), "path": "uploads/events.md", "start_line": i + 1,
                "end_line": i + 1, "text": text, "embedding": pack_embedding(vector) if available else None,
                "updated_ns": 1,
            })
        else:
            await store.add(MemoryEntry(content=text, memory_type=MemoryType.SEMANTIC,
                                        embedding=vector if available else None))
    await store.upsert_chunks(chunks)
    for vec in (None, _QUERY):
        first = (await store.search_unified(question, vec, limit=3, auto_recall=AutoRecall(focus=question)))[0]
        assert first.snippet == answer
        assert first.signals and first.signals.text_rank == 1 and first.signals.support > 0
        if not vector_target:
            assert first.signals.vector_state == "pending" and first.signals.similarity is None
        elif vec:
            assert first.signals.vector_state == "matched" and first.signals.similarity == pytest.approx(1.)
        else:
            assert first.signals.vector_state == "unavailable"
        assert "signals" not in first.model_dump()


@pytest.mark.parametrize("filter_key", ["query_tags", "require_tags"])
async def test_tag_only_evidence_distinguishes_missing_and_distant_vectors(store: MemoryStore, filter_key: str) -> None:
    tags = ["topic:venue"]
    for name, vector in [("missing", None), ("distant", [0., 1.]), ("near", _QUERY)]:
        await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=name, tags=tags, embedding=vector))
    results = await store.search_unified("无关词", _QUERY, **{filter_key: tags})
    assert {r.snippet: r.signals.vector_state for r in results if r.signals} == {
        "missing": "pending", "distant": "outside", "near": "matched",
    }
    assert all(r.signals and r.signals.text_rank is None for r in results)


async def test_vector_neighbour_can_have_text_support_outside_fts_cutoff(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall

    query = "海港展馆开幕仪式谁主持？"
    target = await _add(store, "海港展馆的主持人是顾晨。" + "其他附注。" * 60, .61)
    for i in range(20):
        await _add(store, f"海港展馆开幕仪式主持流程第{i}页。", .59 - i * .001)
    assert target not in {entry.id for entry, _ in await store.search_fts(query, limit=15)}
    evidence: list[MemorySearchResult] = []
    await store.search_unified(query, _QUERY, limit=1, auto_recall=AutoRecall(focus=query),
                               evidence_candidates=evidence)
    found = next(item for item in evidence if item.id == f"mem:{target}")
    assert found.signals and found.signals.vector_rank == 1 and found.signals.support > 0
    assert found.signals.text_rank is None and found.signals.text_score is None


async def test_single_common_term_in_crowded_fts_pool_is_only_a_lead(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall

    for i in range(15):
        await store.add(MemoryEntry(content=f"社团登记表需要签名，第{i}册。", memory_type=MemoryType.SEMANTIC))
    question = "北境航班取消需要支付多少退票手续费？"
    selection = AutoRecall(focus=question)
    assert not await store.search_unified(question, auto_recall=selection)
    assert selection.discarded
    assert await store.search_unified(question)
    assert await store.search_unified("登记表", auto_recall=AutoRecall(focus="登记表"))


async def test_current_input_support_is_distinct_from_shared_history(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall

    previous = await _add(store, "西塔的电梯今天检修，西塔电梯运维联系人是钟师傅。", .80)
    current = await _add(store, "东塔图书馆今天闭馆。", .73)
    history, focus = "西塔的电梯今天检修由谁联系？", "东塔图书馆今天开放吗？"
    for query in (history + "\n" + focus, focus + "\n" + history):
        hits = await store.search_unified(query, _QUERY, auto_recall=AutoRecall(focus=focus))
        assert hits[0].id == f"mem:{current}" and hits[0].signals.foreground > 0
        assert any(item.id == f"mem:{previous}" and not item.signals.foreground for item in hits)


def test_dialogue_alignment_requires_paired_same_space_and_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.memory.store.fts import LexicalQuery
    from agent.memory.store.ranking import AutoRecall, Candidate
    from agent.vector_space import VectorSpace

    lexical = LexicalQuery("问题")
    selection = AutoRecall(context="连续背景", focus="当前输入")
    space = VectorSpace("A", 128)
    candidates = [Candidate(MemoryEntry(id=i, memory_type=MemoryType.SEMANTIC, content=str(i)), score=.8)
                  for i in range(1, 5)]
    for i, candidate in enumerate(candidates):
        candidate.vector_hit(i + 1, .9 - i * .2)
    hits = [c.result(lexical) for c in candidates]
    lanes = [hits, hits, hits]
    selection.observe(selection.context, space, candidates)
    assert selection.align(lanes, 1) == lanes
    selection.observe(selection.focus, VectorSpace("B", 128), candidates)
    assert selection.align(lanes, 1) == lanes
    selection.observe(selection.focus, space, candidates)
    hits[-1].version = 2
    planned, base, focus = selection.align(lanes, 1)
    assert planned == hits and base == focus
    assert base[0].score > planned[0].score == .8
    assert base[2].score < planned[2].score == .8
    assert base[3] == hits[3]

    monkeypatch.setattr("agent.memory.store.ranking._weight", lambda name, default: 0.0)
    disabled = AutoRecall(context=selection.context, focus=selection.focus)
    disabled.observe(selection.context, space, candidates)
    disabled.observe(selection.focus, space, candidates)
    assert disabled.align(lanes, 1) == lanes


def test_headings_contribute_only_with_visible_prose_and_complete_words() -> None:
    from agent.memory.store.fts import LexicalQuery
    from agent.memory.store.term_evidence import verify_terms

    heading = "## 冷库保温\n巡查时间"
    plain = "札记 冷库保温\n巡查时间"
    fenced = f"~~~\n{heading}\n~~~"
    found = verify_terms(LexicalQuery("冷库保温"), [heading, plain, fenced])
    assert found[heading].strength > found[plain].strength == found[fenced].strength
    heading = "## gateway\nway"
    plain = "札记 gateway\nway"
    found = verify_terms(LexicalQuery("way"), [heading, plain])
    assert found[heading].strength == found[plain].strength


async def test_sparse_full_text_distinguishes_a_common_word_from_an_unregistered_name(store: MemoryStore) -> None:
    from agent.memory.store.ranking import AutoRecall

    await store.add(MemoryEntry(content="值班表需要签字。", memory_type=MemoryType.SEMANTIC))
    await store.add(MemoryEntry(content="Neruvia 借走了一把伞。", memory_type=MemoryType.SEMANTIC))
    question = "湖区客轮需要提前办理行李托运吗？"
    assert await store.search_unified(question)
    assert not await store.search_unified(question, auto_recall=AutoRecall(focus=question))
    question = "Neruvia 前天带走的那件东西是什么？"
    hit, = await store.search_unified(question, auto_recall=AutoRecall(focus=question))
    assert "伞" in hit.snippet


async def test_long_entry_is_verified_on_the_displayed_window(store: MemoryStore) -> None:
    from agent.memory.store.fts import LexicalQuery
    from agent.memory.store.term_evidence import verify_terms

    text = "仓库通风设备下周巡查。" + "去年的采购记录。" * 160 + "水质化验安排另见清单。"
    mid = await store.add(MemoryEntry(content=text, memory_type=MemoryType.SEMANTIC))
    question = "仓库通风和水质化验"
    hit, = await store.search_unified(question)
    shown = hit.display_text(500)
    assert ("仓库" in shown) != ("化验" in shown)
    assert hit.signals and hit.signals.support == verify_terms(LexicalQuery(question), [shown])[shown].strength
    assert (await store.get(mid)).content == text
