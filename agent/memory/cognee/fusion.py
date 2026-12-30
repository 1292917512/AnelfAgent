"""原生记忆与 Cognee 的联邦召回和秩融合。

模型看到什么：动态记忆区接收逐条证据；可回链的分块按原生库当前正文和标签复核。
token 影响：候选融合后按原预算截取，避免重复文档与检索模板占用上下文。
缓存影响：只修改动态召回区，不触碰稳定前缀。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Literal, Optional, TypedDict

from pydantic import ValidationError

from core.cancellation import bounded_deadline
from core.config import get_config_float
from core.log import log

from ..memory_types import MemorySearchResult, excerpt
from ..projection import canonical_tags, is_relation_dataset, projection_dataset
from ..recall_policy import EVIDENCE_WINDOW, MATERIAL_RESERVE, recall_timeout_seconds
from ..tag_query import TagQuery
from .config import CogneeConfig
from .ports import RecallBackend
from .query_scope import RELEASE_TIMEOUT, query_scope, recall_shared
from .types import CogneeIndexBusy, CogneeRecallItem


@dataclass
class CogneeSearchBatch:
    """单条检索通道的状态与结果，不携带查询原文。"""

    lane: str
    status: Literal["running", "done", "error"]
    elapsed: float = 0.0
    results: list[MemorySearchResult] = field(default_factory=list)
    error: str = ""


@dataclass
class RecallDiagnostics:
    """单次检索的覆盖范围，不把超时/降级误报成知识不存在；不存查询或供应商错误。"""

    native: str = "running"
    cognee: str = "running"
    completed_lanes: int = 0
    failed_lanes: int = 0
    timed_out: bool = False
    summary_used: bool = False
    tag_filter_limited: bool = False
    limited_stages: set[str] = field(default_factory=set)

    def record_limit(self, stage: str, exc: Exception) -> None:
        """记录覆盖缺口，避免向模型暴露查询正文、驱动异常和时间戳。"""
        self.limited_stages.add(stage)
        self.timed_out |= isinstance(exc, TimeoutError)

    def result(self) -> dict[str, Any]:
        complete = (not self.timed_out and not self.failed_lanes and not self.tag_filter_limited
                    and not self.limited_stages and self.native == "complete")
        status = "complete" if complete and self.cognee == "complete" else "partial"
        if complete and self.cognee in {"disabled", "index_not_ready", "unavailable", "no_datasets"}:
            status = "native_only"
        return {"status": status, "native": self.native, "cognee": self.cognee,
                "completed_lanes": self.completed_lanes, "failed_lanes": self.failed_lanes,
                "timed_out": self.timed_out, "summary_used": self.summary_used,
                **({"limited_stages": sorted(self.limited_stages)} if self.limited_stages else {}),
                "tag_filter_limited": self.tag_filter_limited}


class MemoryProjection(TypedDict, total=False):
    """投影文档中实际存在且已验证的记忆字段。"""

    snippet: str
    tags: list[str]
    provenance: dict[str, Any]
    timestamp: float
    memory_type: str | None
    sensitivity: str


def recall_projection(item: CogneeRecallItem) -> MemoryProjection:
    """正文保持原样；只从分块的结构化归属恢复来源，图谱综合不冒充原话。"""
    projection: MemoryProjection = {"snippet": item.content, "sensitivity": "private"}
    attribution = item.metadata.get("anelf_attribution")
    if item.source != "cognee_chunk" or not isinstance(attribution, dict):
        return projection
    try:
        restored = MemorySearchResult.model_validate({
            **attribution, "id": item.id, "snippet": "", "score": 0,
        })
    except ValidationError as exc:
        log(f"Cognee 分块出处字段无效: {type(exc).__name__}", "DEBUG", tag="记忆")
        return projection
    projection.update({
        "tags": restored.tags,
        "timestamp": restored.timestamp if 0 <= restored.timestamp < 253402300800 else 0,
        "memory_type": restored.memory_type,
        "sensitivity": restored.sensitivity if restored.sensitivity in {"normal", "private", "secret"} else "private",
        "provenance": restored.provenance,
    })
    return projection


async def federated_search(
    native_search: Awaitable[list[MemorySearchResult]],
    *,
    query: str,
    client: Optional[RecallBackend],
    config: CogneeConfig,
    limit: int,
    query_tags: Optional[list[str]] = None,
    deep: bool = False,
    node_names: Optional[list[str]] = None,
    tag_query: TagQuery | None = None,
    overview: bool = False,
    diagnostics: RecallDiagnostics | None = None,
    on_results: Callable[[list[MemorySearchResult]], None] | None = None,
    resolve_sources: Callable[[list[MemorySearchResult]], Awaitable[list[MemorySearchResult]]] | None = None,
    remote_after: asyncio.Future[list[MemorySearchResult]] | None = None,
    deadline: float | None = None,
) -> list[MemorySearchResult]:
    """并行搜索原生后端和 Cognee，失败时透明降级。

    deep=True 时使用 config.deep_search_types（含图谱类检索）替代
    config.search_types，覆盖更广但更慢；仅用于主动深度召回。
    node_names 非空时追加定向检索通道（cognee node_name 限定到
    提及实体的事实块，聊天对象明确时精度显著高于泛化检索）。
    """
    diagnostics = diagnostics or RecallDiagnostics()
    if not config.enabled or not config.recall_enabled or client is None or not client.projection_ready:
        diagnostics.cognee = ("disabled" if not config.enabled or not config.recall_enabled else
                              "unavailable" if client is None else "index_not_ready")
        try:
            async with asyncio.timeout_at(deadline):
                results = await native_search
        except TimeoutError as exc:
            diagnostics.native = "incomplete"
            diagnostics.record_limit("原生检索", exc)
            return []
        diagnostics.native = "complete"
        return results[:limit]

    datasets = datasets_for_projection(config, client.projection_namespace)
    node_names = canonical_tags([*(query_tags or []), *(node_names or [])])
    search_types = (config.deep_search_types or config.search_types) if deep else config.search_types
    native: list[MemorySearchResult] = []
    batches: dict[str, list[MemorySearchResult]] = {}

    def snapshot() -> list[MemorySearchResult]:
        return _fuse_ranked_lists(
            [(native, config.native_weight),
             *((batches[key], config.cognee_weight) for key in sorted(batches))],
            config=config, limit=limit,
        )

    def publish() -> None:
        if on_results is not None:
            on_results(snapshot())

    async def read_native() -> None:
        nonlocal native
        try:
            native = await native_search
            diagnostics.native = "complete"
        except BaseException:
            diagnostics.native = "incomplete"
            raise
        publish()

    async def consume(batch: CogneeSearchBatch) -> None:
        if batch.status == "done":
            batches[batch.lane] = batch.results
            publish()

    async def read_cognee() -> None:
        if remote_after is not None:
            # 仅次要远端角度让主查询和深探先入队，本地证据仍独立发布。
            await asyncio.wait({remote_after})
        await search_cognee(client, config, query, datasets, limit, search_types,
                            node_names=node_names, on_batch=consume, tag_query=tag_query, overview=overview,
                            diagnostics=diagnostics, resolve_sources=resolve_sources)

    tasks = [asyncio.create_task(read_native()), asyncio.create_task(read_cognee(), name="memory.cognee.recall")]
    try:
        budget = get_config_float("memory_probe_timeout_seconds", 60.0) if deep else recall_timeout_seconds()
        # 外层时限从参数执行开始计费。为取消远端任务、核验来源和装配回执保留时间。
        reserve = RELEASE_TIMEOUT + MATERIAL_RESERVE + (EVIDENCE_WINDOW if deep else 0)
        end = bounded_deadline(max(0.1, budget), reserve=reserve)
        remaining = end - time.monotonic()
        if deadline is not None:
            available = max(0.0, deadline - asyncio.get_running_loop().time())
            remaining = min(remaining, available - min(RELEASE_TIMEOUT, available / 2))
        done, pending = await asyncio.wait(tasks, timeout=max(0.0, remaining))
        diagnostics.timed_out |= bool(pending)
        for task in done:
            if not task.cancelled() and (error := task.exception()):
                log(f"联邦召回通道失败，保留已完成结果: {error}", "DEBUG", tag="思维")
        return snapshot()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if diagnostics.timed_out and diagnostics.cognee == "running":
            diagnostics.cognee = "incomplete"


async def search_cognee(
    client: RecallBackend,
    config: CogneeConfig,
    query: str,
    datasets: list[str],
    limit: int,
    search_types: Optional[list[str]] = None,
    *,
    node_names: Optional[list[str]] = None,
    on_batch: Callable[[CogneeSearchBatch], Awaitable[None]] | None = None,
    tag_query: TagQuery | None = None,
    overview: bool = False,
    diagnostics: RecallDiagnostics | None = None,
    resolve_sources: Callable[[list[MemorySearchResult]], Awaitable[list[MemorySearchResult]]] | None = None,
) -> list[MemorySearchResult]:
    """cognee 检索的统一拼装点：类型 × 数据集并行 recall + 定向通道 + 归一化。

    联邦召回（federated_search）与异步深探（probe）共用本入口——
    cognee 调用模式只在此处拼装，外层不再各自组 client.recall。
    每条通道完成即可通过 on_batch 消费，慢通道不阻塞已完成结果的呈现。
    """
    diagnostics = diagnostics or RecallDiagnostics()
    if not client.projection_ready:
        diagnostics.cognee = "index_not_ready"
        return []
    if client.projection_namespace:
        allowed = set(datasets_for_projection(config, client.projection_namespace))
        datasets = [name for name in datasets if name in allowed]
    strict = tag_query is not None and tag_query.active
    node_names = [] if strict else canonical_tags(node_names or [])
    availability = await client.initialize()
    if not availability.ready:
        diagnostics.cognee = "unavailable"
        return []
    try:
        datasets = await client.available_datasets(datasets)
    except CogneeIndexBusy:
        diagnostics.cognee = "busy"
        log("Cognee 索引写入/恢复中，本次检索保留原生结果，不排队等待构图", "DEBUG", tag="记忆")
        return []
    if not datasets:
        diagnostics.cognee = "no_datasets"
        return []
    pool_size = max(limit, limit * config.recall_pool_multiplier)
    lanes: list[tuple[str, Callable[[], Awaitable[list[CogneeRecallItem]]]]] = []
    summary_lanes: set[str] = set()
    targeted_type = None
    if node_names:
        try:
            targeted_type = client.search_type("CHUNKS")
        except (AttributeError, RuntimeError):
            targeted_type = None
    datasets = list(dict.fromkeys(datasets))
    selected_types = ["CHUNKS"] if strict else (search_types or config.search_types)
    exact_required = [tag for tag in tag_query.all_of if not tag.endswith("/*")] if tag_query else []
    filters: dict[str, Any] = {"node_name": exact_required, "node_name_filter_operator": "AND"} if exact_required else {}
    if (strict and not exact_required and tag_query is not None and tag_query.any_of
            and all(not tag.endswith("/*") for tag in tag_query.any_of)):
        filters = {"node_name": list(tag_query.any_of), "node_name_filter_operator": "OR"}
    for search_type_name in dict.fromkeys(selected_types):
        try:
            search_type = client.search_type(search_type_name)
        except (AttributeError, RuntimeError):
            continue
        for dataset_name in datasets:
            # 关系分区必须回查权威节点；无原生出处的综合回答不能通过核验准入。
            if is_relation_dataset(dataset_name) and search_type_name not in {"CHUNKS", "CHUNKS_LEXICAL"}:
                continue
            use_summary = overview and search_type_name == "GRAPH_COMPLETION" and client.global_context_ready(dataset_name)
            if use_summary:
                summary_lanes.add(f"{search_type_name}/{dataset_name}")
            summary_options = {"retriever_specific_config": {"include_global_context_index": True}} if use_summary else {}
            options = dict(
                query_type=search_type,
                **filters,
                **summary_options,
                datasets=[dataset_name],
                top_k=pool_size,
                auto_route=False,
                only_context=not use_summary and search_type_name not in {"CHUNKS", "CHUNKS_LEXICAL", "SUMMARIES"},
                include_references=True,
            )
            call = (partial(_filtered_recall, client, query, options, tag_query, limit, diagnostics, resolve_sources)
                    if strict else partial(recall_shared, client, query, **options))
            lanes.append((f"{search_type_name}/{dataset_name}", call))
    # 定向检索通道：node_name 限定到提及实体的事实块（每数据集一次，
    # 不随 search_types 翻倍——定向精度来自节点过滤而非查询类型）
    if targeted_type is not None:
        for dataset_name in datasets:
            lanes.append((f"CHUNKS:targeted/{dataset_name}", partial(recall_shared, client,
                query,
                query_type=targeted_type,
                datasets=[dataset_name],
                top_k=pool_size,
                node_name=list(node_names or []),
                auto_route=False,
                only_context=False,
                include_references=True,
            )))
    if not lanes:
        for dataset_name in datasets:
            if is_relation_dataset(dataset_name):
                continue
            lanes.append((f"AUTO/{dataset_name}", partial(recall_shared, client,
                query,
                datasets=[dataset_name],
                top_k=pool_size,
                auto_route=True,
                only_context=True,
                include_references=True,
            )))

    async def consume(lane: str, call: Callable[[], Awaitable[list[CogneeRecallItem]]]) -> list[MemorySearchResult]:
        started = time.monotonic()
        if on_batch is not None:
            await on_batch(CogneeSearchBatch(lane, "running"))
        try:
            items = await call()
            results = _project_items(items, strict=strict, resolving=resolve_sources is not None)
            if resolve_sources is not None:
                results = await resolve_sources(results)
            if strict and tag_query is not None:
                results = [result for result in results if tag_query.matches(result.tags)]
        except CogneeIndexBusy as exc:
            diagnostics.cognee = "busy"
            if on_batch is not None:
                await on_batch(CogneeSearchBatch(lane, "error", time.monotonic() - started, error=str(exc)))
            return []
        except Exception as exc:
            diagnostics.failed_lanes += 1
            detail = f"{type(exc).__name__}: {str(exc) or '检索未完成'}"
            elapsed = time.monotonic() - started
            log(f"Cognee 检索通道失败: {lane}, {elapsed:.1f}s, {detail}", "DEBUG", tag="记忆")
            if on_batch is not None:
                await on_batch(CogneeSearchBatch(lane, "error", elapsed, error=detail))
            return []
        elapsed = time.monotonic() - started
        diagnostics.completed_lanes += 1
        diagnostics.summary_used |= bool(results) and lane in summary_lanes
        log(f"Cognee 检索通道完成: {lane}, {elapsed:.1f}s, {len(results)} 条", "DEBUG", tag="记忆")
        if on_batch is not None:
            await on_batch(CogneeSearchBatch(lane, "done", elapsed, results))
        return results

    async with query_scope():
        tasks = [asyncio.create_task(consume(lane, call), name=f"cognee.search.{lane}") for lane, call in lanes]
        try:
            batches = await asyncio.gather(*tasks)
            if diagnostics.cognee != "busy":
                diagnostics.cognee = "partial" if diagnostics.failed_lanes or diagnostics.tag_filter_limited else "complete"
            return _fuse_ranked_lists(
                [(batch, 1.0) for batch in batches], config=config,
                limit=pool_size,
            )
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _project_items(items: list[CogneeRecallItem], *, strict: bool, resolving: bool) -> list[MemorySearchResult]:
    """索引结果转为来源明确的候选；硬过滤只允许结构化标签或可回查的原生引用。"""
    results: list[MemorySearchResult] = []
    for item in items:
        projection = recall_projection(item)
        provenance = {**item.metadata, **projection.pop("provenance", {})}
        provenance.pop("anelf_attribution", None)
        projection["snippet"] = excerpt(str(projection["snippet"]), 700)
        result = MemorySearchResult.model_validate({
            **projection, "id": item.id, "score": item.score, "source": item.source,
            "dataset_id": item.dataset_id, "dataset_name": item.dataset_name, "provenance": provenance,
        })
        if strict and (item.source != "cognee_chunk" or
                       ("tags" not in projection and not (resolving and result.memory_reference()))):
            continue
        results.append(result)
    return results


async def _filtered_recall(client: RecallBackend, query: str, options: dict[str, Any],
                           tags: TagQuery | None, limit: int,
                           diagnostics: RecallDiagnostics,
                           resolve_sources: Callable[[list[MemorySearchResult]], Awaitable[list[MemorySearchResult]]] | None = None,
                           ) -> list[CogneeRecallItem]:
    """标签不足时有界扩展，并撤下可能因 NodeSet 拼写合并而漏召回的预过滤。"""
    requested = int(options["top_k"])
    cap = max(requested, min(2048, requested * 4))
    options = dict(options)
    collected: dict[tuple[str, str], CogneeRecallItem] = {}
    for _ in range(3):
        items = await recall_shared(client, query, **{**options, "top_k": requested})
        for item in items:
            collected[(item.source, item.id)] = item
        candidates = _project_items(list(collected.values()), strict=True, resolving=resolve_sources is not None)
        if resolve_sources is not None:
            candidates = await resolve_sources(candidates)
        matched = {dedupe_key(item) for item in candidates if tags is not None and tags.matches(item.tags)}
        if len(matched) >= limit:
            return list(collected.values())
        if options.pop("node_name", None):
            options.pop("node_name_filter_operator", None)
        elif len(items) < requested:
            return list(collected.values())
        elif requested >= cap:
            break
        requested = min(cap, requested * 2)
    diagnostics.tag_filter_limited = True
    return list(collected.values())


def reciprocal_rank_fusion(
    native: list[MemorySearchResult],
    cognee: list[MemorySearchResult],
    *,
    config: CogneeConfig,
    limit: int,
) -> list[MemorySearchResult]:
    """使用加权 RRF 合并不可直接比较的后端分数，并按内容去重。"""
    return _fuse_ranked_lists(
        [(native, config.native_weight), (cognee, config.cognee_weight)],
        config=config, limit=limit,
    )


def _fuse_ranked_lists(
    lanes: list[tuple[list[MemorySearchResult], float]],
    *, config: CogneeConfig, limit: int,
) -> list[MemorySearchResult]:
    """逐通道计算秩，同通道重复命中只计一次，来源优先级保留原生证据。"""
    scores: dict[str, float] = {}
    chosen: dict[str, MemorySearchResult] = {}
    conflicts: dict[str, list[Any]] = {}
    references: dict[str, set[str]] = {}
    for results, _weight in lanes:
        for result in results:
            if reference := result.memory_reference():
                references.setdefault(result.content_key(), set()).add(reference)

    def add(
        results: list[MemorySearchResult],
        weight: float,
    ) -> None:
        seen: set[str] = set()
        for result in results:
            key = dedupe_key(result)
            linked = references.get(result.content_key(), set())
            if not result.memory_reference() and len(linked) == 1:
                key = next(iter(linked))
            if key in seen:
                continue
            seen.add(key)
            rank = len(seen)
            scores[key] = scores.get(key, 0.0) + weight / (config.rrf_k + rank)
            warnings = result.provenance.get("conflicts")
            if isinstance(warnings, list):
                merged = conflicts.setdefault(key, [])
                for warning in warnings:
                    if warning not in merged and len(merged) < 5:
                        merged.append(warning)
            current = chosen.get(key)
            if current is None or _source_priority(result.source) > _source_priority(current.source):
                chosen[key] = result.model_copy(deep=True)

    for results, weight in lanes:
        add(results, weight)
    fused = list(chosen.items())
    fused.sort(key=lambda item: scores[item[0]], reverse=True)
    if not fused:
        return []
    max_score = max(scores[key] for key, _ in fused) or 1.0
    output: list[MemorySearchResult] = []
    for key, result in fused[:limit]:
        result.score = scores[key] / max_score
        if key in conflicts:
            result.provenance["conflicts"] = conflicts[key]
        output.append(result)
    return output


def datasets_for_projection(
    config: CogneeConfig,
    namespace: str = "",
) -> list[str]:
    """返回同一代际的内容分区，供真实检索与诊断共用。"""
    prefix = namespace or config.dataset_prefix
    return [projection_dataset(prefix), projection_dataset(prefix, graph=True)]


def dedupe_key(result: MemorySearchResult) -> str:
    """精确回链优先；否则按内容和归属判重，未知出处不借用查询身份。"""
    return result.memory_reference() or result.content_key() or result.id


def _source_priority(source: str) -> int:
    return {
        "memory": 4,
        "file": 3,
        "cognee_chunk": 2,
        "cognee_graph": 1,
    }.get(source, 0)
