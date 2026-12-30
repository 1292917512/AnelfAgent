"""主动检索的单次执行流程。共享截止时间，汇合后统一核验来源、格式化和记账。

模型可见：工具返回已核验的正文、独立的关联与归档线索，覆盖不全时列出缺失环节。
Token 影响：仅在部分读取失败时增加短说明，不把分段计时交给模型。
缓存影响：保持工具声明与稳定前缀不变，进度只记入诊断日志。
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from agent.messages import build_entity_scope
from core.cancellation import bounded_deadline
from core.config import get_config_float, get_config_int
from core.conversation_scope import current_scope
from core.log import log

from . import metrics
from .cognee.config import load_cognee_config
from .cognee.fusion import RecallDiagnostics, federated_search
from .dated_recall import DATE_MATCH_SCOPE, dated_evidence
from .evidence_followup import follow_evidence
from .graph import entity_node_keys, format_triple
from .memory_types import MemorySearchResult
from .note_navigation import resolve_note_links
from .recall_associations import recall_associations
from .recall_format import format_forgotten_item, format_recall_result
from .recall_materials import verify_sources
from .recall_policy import EVIDENCE_WINDOW, read_supplement, recall_timeout_seconds, search_deadline
from .recall_search import prepare_query
from .store.tag_intel import ENTITY_PREFIXES

if TYPE_CHECKING:
    from .embedding import Embedder
    from .memory_store import MemoryStore
    from .probe import DeepProbeHub
    from .tag_query import TagQuery


def _node_keys(tags: list[str] | None, adapter: str) -> list[str]:
    scope = ""
    for tag in tags or ():
        if tag.startswith(ENTITY_PREFIXES):
            kind, identity = tag.split(":", 1)
            scope = build_entity_scope(kind, "", identity)
            break
    return entity_node_keys(tags, scope, adapter=adapter)


class _Expansion(NamedTuple):
    related: list[MemorySearchResult]
    edges: list[dict[str, Any]]


async def _expand(
    store: MemoryStore, query: str, scope: str, results: list[MemorySearchResult], node_keys: list[str],
    *, deep: bool, include_calendar: bool, deadline: float, diagnostics: RecallDiagnostics,
) -> _Expansion:
    """相互独立的补充并发读取，按固定顺序去重。某条超时不丢失其他来源。"""
    limit = 6 if deep else 3
    failure = diagnostics.record_limit
    async with asyncio.TaskGroup() as group:
        related = group.create_task(read_supplement(
            recall_associations(store, results, limit=limit, deep=deep), deadline, [], "记忆联想", on_error=failure,
        ))
        relations = group.create_task(read_supplement(
            store.graph.edges_for_scopes(node_keys, limit=10), deadline, [], "关系邻域", on_error=failure,
        )) if deep and node_keys else None
        links = await read_supplement(
            resolve_note_links(store, results, scope), deadline, [], "便签原文", on_error=failure,
        )
        calendar: list[MemorySearchResult] = []
        if include_calendar and len(links) < limit:
            seen = {item.memory_reference() for item in (*results, *links)}
            calendar = (await read_supplement(
                dated_evidence(store, query, scope, seen), deadline, [], "日期原文", on_error=failure,
            ))[:limit - len(links)]

    for item in links:
        item.provenance["hop"] = "note"
    for item in calendar:
        item.provenance["hop"] = "event_day"
    unique: dict[str, MemorySearchResult] = {}
    for hit in (*links, *calendar, *related.result()):
        unique.setdefault(hit.id, hit)
    return _Expansion(list(unique.values())[:limit], relations.result() if relations else [])


def _format_related(hit: MemorySearchResult) -> dict[str, Any]:
    detail: dict[str, Any] = {key: hit.provenance[key] for key in ("hop", "linked_from") if key in hit.provenance}
    return {**format_recall_result(hit), "related": True, **detail}


async def manual_recall(
    store: MemoryStore, embedder: Embedder | None, query: str, tags: list[str], tag_query: TagQuery,
    *, depth: str, limit: int, min_score: float, adapter: str, hub: DeepProbeHub,
) -> dict[str, Any]:
    """一次工具调用内共享查询准备、检索、来源复核和补充材料的时限。"""
    from .cognee.runtime import get_cognee_client

    loop = asyncio.get_running_loop()
    start = loop.time()
    deep = depth in {"deep", "overview"}
    budget = get_config_float("memory_probe_timeout_seconds", 60.0) if deep else recall_timeout_seconds()
    remaining = bounded_deadline(max(0.1, budget)) - time.monotonic()
    deadline = search_deadline(start, start + remaining)
    search_end = search_deadline(start, deadline)
    diagnostics = RecallDiagnostics()
    scope = current_scope()
    tag_list, vector = await prepare_query(
        store, embedder, query, tags, deadline=search_end, on_error=diagnostics.record_limit,
    )
    prepared = loop.time()
    config = load_cognee_config()
    pool = limit * config.recall_pool_multiplier * (2 if deep else 1)
    keys = _node_keys(tag_list, adapter)
    lexical: list[MemorySearchResult] | None = [] if deep and not tag_query.active and min_score == 0 else None
    async with asyncio.TaskGroup() as group:
        archive = None
        if not tag_query.active:
            archive = group.create_task(read_supplement(
                store.search_forgotten(query, vector, limit=get_config_int("memory_forgotten_recall_limit", 3)),
                min(search_end, prepared + EVIDENCE_WINDOW), [], "归档检索", on_error=diagnostics.record_limit,
            ))
        results = await federated_search(
            store.search_unified(query=query, query_vec=vector, query_tags=tag_list, limit=pool,
                                 tag_query=tag_query, evidence_candidates=lexical),
            query=query, client=get_cognee_client(), config=config, limit=limit, tag_query=tag_query,
            query_tags=tag_list, deep=deep, overview=depth == "overview", diagnostics=diagnostics,
            resolve_sources=store.resolve_memory_references, deadline=search_end,
            node_names=list(dict.fromkeys((tag_list or []) + keys)) or None,
        )
        searched = loop.time()
        if min_score > 0:
            results = [r for r in results if r.score >= min_score]
        retrieved = {key for hit in results if (key := hit.access_key())}
        if lexical:
            results = await follow_evidence(store, query, scope, results, results, limit=limit,
                                            deadline=deadline, mode="local", lexical_sources=lexical)
        extra = _Expansion([], []) if tag_query.active else await _expand(
            store, query, scope, results, keys, deep=deep, include_calendar=min_score == 0,
            deadline=min(search_end, loop.time() + EVIDENCE_WINDOW), diagnostics=diagnostics,
        )

    expanded = loop.time()
    # 便签、联想和追证都可能读到随后被修订或撤回的原文。交付前一次批量核验，避免逐项往返。
    originals = {hit.id for hit in results}
    valid = await verify_sources(store, [*results, *extra.related], deadline=deadline, on_error=diagnostics.record_limit)
    results = [hit for hit in valid if hit.id in originals]
    intact = len(results) == len(originals)
    related = [hit for hit in valid if hit.id not in originals and (intact or hit.provenance.get("hop") == "event_day")]
    sources = [hit for hit in related if hit.provenance.get("hop") in ("note", "event_day")]
    verified = loop.time()
    # 只给直接命中且通过复核的版本计入访问，追证和联想不反向强化。
    revisions = dict(key for hit in results if (key := hit.access_key()) and key in retrieved)
    await read_supplement(store.record_exposure(revisions), deadline, None, "访问统计")
    archive_min = get_config_float("memory_archive_recall_min_score", 0.5)
    forgotten = [format_forgotten_item(item) for item in (archive.result() if archive else [])
                 if item["score"] >= archive_min or (not results and item["score"] >= 0.25)]
    retrieval = diagnostics.result()
    payload: dict[str, Any] = {
        "count": len(results), "depth": depth, "retrieval": retrieval,
        "results": [format_recall_result(r) for r in results], "related": [_format_related(r) for r in related],
        **({"match_scope": DATE_MATCH_SCOPE} if any(h.provenance.get("hop") == "event_day" for h in sources) else {}),
        **({"relations": [format_triple(e) for e in extra.edges]} if extra.edges else {}),
    }
    if tag_query.active and not results and diagnostics.native == "complete" and not diagnostics.limited_stages:
        payload["filter_hint"] = ("本次限定了标签，未找到匹配记录。filter_tags/filter_any/filter_not 只匹配标签。"
                                  "用 memory_index 核实标签，仅按关键词查询时可移入 query。")
    if retrieval["status"] != "complete":
        hint = "本次检索覆盖有限，空结果不代表事实不存在。"
        if diagnostics.cognee in {"busy", "index_not_ready", "unavailable"}:
            hint += "图谱索引状态可查看 cognee_status。"
        payload["retrieval_hint"] = hint
    if depth == "overview" and not diagnostics.summary_used:
        payload["overview_hint"] = ("本次未使用全局摘要。需要主题综合时，先从 list_cognee_datasets 选择当前数据集，"
                                    "用 improve_cognee_dataset(action='summary') 刷新后再查询；普通事实查询无需刷新。")
    if forgotten:
        payload["forgotten"] = forgotten
        payload["forgotten_hint"] = ("以下为已遗忘的记忆，不参与常规召回。"
                                     "kind=archived 的可经 restore_memory(id) 恢复到活跃记忆库；"
                                     "kind=tombstone 的原文已物理删除仅剩梗概，重建事实时请先核对可用来源。")
    hub.record(scope, results=[*results, *sources], edge_ids=(int(e["id"]) for e in extra.edges))
    metrics.incr("recall.manual_search")
    metrics.incr("recall.manual_results", len(results))
    finished = loop.time()
    if finished - start >= 1 or retrieval["status"] == "partial":
        log(f"主动召回 {depth} {retrieval['status']} 预算 {remaining:.2f}s，准备 {prepared - start:.2f}s，"
            f"检索 {searched - prepared:.2f}s，追证与补充 {expanded - searched:.2f}s，"
            f"复核 {verified - expanded:.2f}s，收尾 {finished - verified:.2f}s，剩余 {deadline - finished:.2f}s，"
            f"原生 {diagnostics.native}，图谱 {diagnostics.cognee}，受限 {sorted(diagnostics.limited_stages)}",
            "DEBUG", tag="记忆")
    return payload
