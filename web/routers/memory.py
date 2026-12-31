"""记忆管理 API 路由 — 状态统计 / LTM / STM / 会话 / 实体 / 便签 / 目标 / 文件索引。"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Iterator
from typing import Annotated, Any, Callable, Dict, List, Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, File, HTTPException, Path, Query, UploadFile
from pydantic import BaseModel, Field, PositiveInt, StrictInt
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from services import GraphService, MemoryService
from web.routers.schemas import (
    CogneeBackfillRequest,
    CogneeChatModelUpdate,
    CogneeConfigUpdate,
    CogneeImproveRequest,
    CogneeIssueRequest,
)

router = APIRouter(prefix="/memory", tags=["memory"])

_mem_svc = MemoryService()

# 运行时未初始化（RuntimeError）的统一兜底响应
_FALLBACK_ERROR: Dict[str, Any] = {"error": "运行时未初始化"}
_FALLBACK_LIST: List[Any] = []


def _runtime_fallback(fallback: Any) -> Callable:
    """RuntimeError（运行时未初始化）→ 静态兜底响应；fallback 可为值或与端点同签名的 callable。"""
    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except RuntimeError:
                return fallback(*args, **kwargs) if callable(fallback) else fallback
        return wrapper
    return decorator


# ── 状态与统计 ─────────────────────────────────────────────────────

@router.get("/navigation")
async def navigate_memory(reference: str = Query(min_length=1, max_length=1024), offset: int = Query(0, ge=0),
                          limit: int = Query(8, ge=1, le=16), chat_id: str | None = Query(None, max_length=128)) -> Dict[str, Any]:
    try:
        return await _mem_svc.navigate(reference, offset, limit, chat_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/health")
@_runtime_fallback(_FALLBACK_ERROR)
async def get_health_status() -> Dict[str, Any]:
    return await _mem_svc.get_health_status()


@router.get("/cognee/status")
async def get_cognee_status() -> Dict[str, Any]:
    return await _mem_svc.get_cognee_status()


@router.get("/cognee/config")
async def get_cognee_config() -> Dict[str, Any]:
    return _mem_svc.get_cognee_config()


@router.put("/cognee/config")
async def save_cognee_config(req: CogneeConfigUpdate) -> Dict[str, Any]:
    try:
        return await _mem_svc.save_cognee_config(
            req.model_dump(exclude_none=True),
        )
    except ValueError as exc:
        from core.log import log

        log(f"Cognee 配置保存被拒绝: {exc}", "WARNING", tag="思维")
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/cognee/test-chat")
async def test_cognee_chat(req: CogneeChatModelUpdate) -> Dict[str, Any]:
    try:
        return await _mem_svc.test_cognee_chat(req.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/cognee/retry")
async def retry_cognee() -> Dict[str, Any]:
    return {"retried": await _mem_svc.retry_cognee_sync()}


@router.get("/cognee/issues")
async def cognee_sync_issues(after: Annotated[int, Query(ge=0, lt=2**63)] = 0) -> dict[str, Any]:
    try:
        return await _mem_svc.cognee_sync_issues(after)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/cognee/issues/{queue_id}")
async def resolve_cognee_sync(
    queue_id: Annotated[int, Path(gt=0, lt=2**63)], req: CogneeIssueRequest,
) -> dict[str, Any]:
    try:
        return await _mem_svc.resolve_cognee_sync(queue_id, req.revision, req.action)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/cognee/rebuild")
async def rebuild_cognee(restart: bool = False) -> Dict[str, Any]:
    """在新数据集中全量构建，保留旧数据，验收通过后恢复图谱召回。"""
    try:
        return await _mem_svc.rebuild_cognee(restart=restart)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/cognee/repair-coverage")
async def repair_cognee_coverage(namespace: str) -> Dict[str, Any]:
    """按实时审计补入差异条目，保留旧图和当前轮次的已完成内容。"""
    try:
        return await _mem_svc.repair_cognee_coverage(namespace)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/cognee/compact")
async def compact_cognee(prune_only: bool = False) -> Dict[str, Any]:
    """后台清理过期版本；prune_only=False 时还合并碎片，不删除当前逻辑数据。"""
    return await _mem_svc.compact_cognee(prune_only=prune_only)


@router.post("/cognee/backfill")
async def backfill_cognee(req: CogneeBackfillRequest) -> Dict[str, Any]:
    return await _mem_svc.backfill_cognee(limit=req.limit, dry_run=req.dry_run)


@router.get("/probe-status")
@_runtime_fallback(lambda: {"enabled": False, "inject_enabled": False, "counters": {}, "scopes": []})
async def get_probe_status() -> Dict[str, Any]:
    """异步深探观测：开关/计数器/渲染状态（Cognee 面板「深探状态」卡片数据源）。"""
    return _mem_svc.get_probe_status()


@router.get("/cognee/datasets")
async def list_cognee_datasets() -> Dict[str, Any]:
    return await _mem_svc.list_cognee_datasets()


@router.delete("/cognee/datasets/{dataset_id}")
async def retire_cognee_dataset(dataset_id: str) -> Dict[str, Any]:
    """显式选择旧数据集，归档、备份并后台清理；当前代际不接受清理。"""
    try:
        return await _mem_svc.retire_cognee_dataset(dataset_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete("/cognee/generations/{namespace}")
async def retire_cognee_generation(namespace: str) -> Dict[str, Any]:
    """清理显式选择的旧轮次；所有成员先完整归档，再原子发布删除结果。"""
    try:
        return await _mem_svc.retire_cognee_generation(namespace)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/cognee/improve")
async def improve_cognee(req: CogneeImproveRequest) -> Any:
    try:
        return await _mem_svc.improve_cognee(req.dataset_name, review_conflicts=req.review_conflicts,
                                          build_global_context_index=req.build_global_context_index)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/ltm/stats")
@_runtime_fallback({"type_counts": {}, "total": 0})
async def get_ltm_stats() -> Dict[str, Any]:
    return await _mem_svc.get_ltm_stats()


@router.get("/stm/status")
@_runtime_fallback(_FALLBACK_LIST)
async def get_pending_status() -> List[Dict[str, Any]]:
    return _mem_svc.get_pending_status()


@router.get("/index/status")
@_runtime_fallback(_FALLBACK_ERROR)
async def get_index_status() -> Dict[str, Any]:
    return await _mem_svc.get_index_status()


@router.post("/embedding/rebuild")
@_runtime_fallback(_FALLBACK_ERROR)
async def rebuild_embeddings() -> Dict[str, Any]:
    """清空全部向量数据并按当前配置的域模型后台重建（切换 embedding 模型后调用）。"""
    return await _mem_svc.rebuild_embeddings()


class EmbeddingReuseRequest(BaseModel):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/embedding/reuse/{index}")
async def reuse_embedding_index(index: Literal["memory", "conversations"], body: EmbeddingReuseRequest) -> Dict[str, Any]:
    """确认当前模型与旧向量来源一致，校验整卷后仅补齐来源标记。"""
    try:
        return await _mem_svc.reuse_embedding_index(index, body.revision)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/embedding/recover/{index}")
async def recover_embedding_index(index: Literal["memory", "conversations"]) -> Dict[str, Any]:
    """仅重建所选的受阻文本索引。"""
    try:
        return await _mem_svc.recover_embedding_index(index)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


# ── 长期记忆 (LTM) ──────────────────────────────────────────────────

@router.get("/ltm")
@_runtime_fallback(_FALLBACK_LIST)
async def list_ltm(
    memory_type: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
) -> List[Dict[str, Any]]:
    return await _mem_svc.list_ltm(memory_type=memory_type, limit=limit)


@router.get("/ltm/paginated")
@_runtime_fallback(lambda page=1, page_size=50, memory_type=None: {
    "items": [], "total": 0, "page": 1, "page_size": page_size, "pages": 0,
})
async def list_ltm_paginated(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    memory_type: Optional[str] = Query(None),
) -> Dict[str, Any]:
    return await _mem_svc.list_ltm_paginated(page=page, page_size=page_size, memory_type=memory_type)


@router.get("/ltm/search")
@_runtime_fallback(_FALLBACK_LIST)
async def search_ltm(
    query: str = Query(...),
    tags: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
) -> List[Dict[str, Any]]:
    return await _mem_svc.search_ltm(query=query, tags=tags, limit=limit)


class RecallTestRequest(BaseModel):
    query: str
    depth: str = "shallow"
    tags: Optional[list[str]] = None
    entity_scope: str = ""
    limit: int = 8
    search_types: Optional[list[str]] = None


@router.post("/recall-test")
@_runtime_fallback(_FALLBACK_ERROR)
async def recall_test(req: RecallTestRequest) -> Dict[str, Any]:
    """召回测试：与真实召回同管线（规划→多查询融合→关系/遗忘层），无副作用。"""
    if not req.query.strip():
        raise HTTPException(status_code=400, detail="查询不能为空")
    return await _mem_svc.recall_test(
        req.query.strip(),
        depth=req.depth, tags=req.tags, entity_scope=req.entity_scope,
        limit=req.limit, search_types=req.search_types,
    )


@router.get("/ltm/{mem_id}")
async def get_ltm(mem_id: int, view: Literal["full", "edit"] = "full") -> Dict[str, Any]:
    result = await _mem_svc.get_ltm(mem_id, edit=view == "edit")
    if result is None:
        raise HTTPException(404, "记忆不存在")
    return result


@router.get("/ltm/{mem_id}/source")
async def read_memory_source(mem_id: int = Path(gt=0, le=(1 << 63) - 1)) -> Dict[str, Any]:
    try:
        result = await _mem_svc.read_source(mem_id)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "记忆不存在")
    return result


class CreateLTMRequest(BaseModel):
    content: str
    memory_type: str = "semantic"
    importance: float = 0.5
    tags: Optional[list[str]] = None


@router.post("/ltm")
async def create_ltm(req: CreateLTMRequest) -> Dict[str, Any]:
    mem_id = await _mem_svc.create_ltm(req.content, req.memory_type, req.importance, req.tags)
    if mem_id is None:
        raise HTTPException(503, "记忆系统未初始化")
    return {"id": mem_id}


class UpdateLTMRequest(BaseModel):
    content: str
    importance: float = 0.5
    tags: Optional[list[str]] = None
    expected_version: int


@router.put("/ltm/{mem_id}")
async def update_ltm(mem_id: int, req: UpdateLTMRequest) -> Dict[str, Any]:
    from services.memory import ProfileConflict
    try:
        version = await _mem_svc.update_ltm(
            mem_id, req.content, req.importance, req.tags, expected_version=req.expected_version,
        )
    except ProfileConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if version is None:
        raise HTTPException(404, "记忆不存在")
    return {"ok": True, "version": version}


class EvidenceLTMRequest(BaseModel):
    signal: str  # confirm / dispute


@router.post("/ltm/{mem_id}/evidence")
@_runtime_fallback(_FALLBACK_ERROR)
async def apply_ltm_evidence(mem_id: int, req: EvidenceLTMRequest) -> Dict[str, Any]:
    """对一条反思施加用户证据信号（确认/反驳）——反思反馈回路的人审入口。"""
    if req.signal not in ("confirm", "dispute"):
        raise HTTPException(422, "signal 仅支持 confirm / dispute")
    from services.memory import ProfileConflict
    try:
        result = await _mem_svc.apply_ltm_evidence(mem_id, req.signal)
    except ProfileConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "记忆不存在")
    return result


class MergeLTMRequest(BaseModel):
    ids: list[Annotated[StrictInt, Field(gt=0, le=2**63-1)]] = Field(min_length=2)
    content: str
    expected_versions: dict[PositiveInt, Annotated[StrictInt, Field(gt=0)]] | None = None


@router.post("/ltm/merge")
async def merge_ltm(req: MergeLTMRequest) -> Dict[str, Any]:
    from services.memory import MergeConflict, MergeRejected

    if req.expected_versions is None:
        raise HTTPException(428, "请刷新页面，按所选记忆的版本提交")
    try:
        return await _mem_svc.merge_ltm(req.ids, req.content, req.expected_versions)
    except MergeConflict as exc:
        raise HTTPException(409, {"message": str(exc), "changed_ids": exc.changed_ids}) from exc
    except MergeRejected as exc:
        raise HTTPException(422, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


async def _delete_result(operation: Awaitable[bool]) -> Dict[str, bool]:
    from services.memory import GoalConflict, GoalVersionRequired

    try:
        deleted = await operation
    except GoalVersionRequired as exc:
        raise HTTPException(428, str(exc)) from exc
    except GoalConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, "记录不存在或已归档")
    return {"ok": True}


@router.delete("/ltm/{mem_id}")
async def delete_ltm(mem_id: int, expected_version: int | None = Query(None, ge=1)) -> Dict[str, bool]:
    return await _delete_result(_mem_svc.delete_ltm(mem_id, expected_version=expected_version))


@router.delete("/ltm")
async def clear_ltm(
    memory_type: Optional[str] = Query(None),
) -> Dict[str, int]:
    count = await _mem_svc.clear_ltm(memory_type=memory_type)
    return {"cleared": count}

# ── 短期记忆 (STM) ──────────────────────────────────────────────────

@router.get("/stm")
@_runtime_fallback(_FALLBACK_LIST)
async def list_stm() -> List[Dict[str, Any]]:
    return _mem_svc.list_stm()


@router.delete("/stm/{index}")
async def delete_stm(index: int) -> Dict[str, Any]:
    ok = _mem_svc.delete_stm(index)
    return {"ok": ok}


@router.delete("/stm")
async def clear_stm() -> Dict[str, int]:
    count = _mem_svc.clear_stm()
    return {"cleared": count}

# ── 会话记录 ─────────────────────────────────────────────────────────

@router.get("/conversations/scopes")
@_runtime_fallback(_FALLBACK_LIST)
async def list_conv_scopes(
    q: str = Query("", max_length=256), limit: int | None = Query(None, ge=1, le=100),
    offset: int = Query(0, ge=0, le=2**63 - 1),
) -> List[Dict[str, Any]]:
    return await _mem_svc.list_conv_scopes(q, limit, offset)


@router.get("/conversations")
@_runtime_fallback(_FALLBACK_LIST)
async def list_conv_messages(
    scope_type: str = Query("user"),
    scope_id: str = Query(...),
    limit: int = Query(200, ge=1, le=1000),
    before_id: Optional[int] = Query(None, ge=1),
    ts_from: Optional[float] = Query(None, gt=0),
    ts_to: Optional[float] = Query(None, gt=0),
    q: str = Query("", max_length=256),
    before_ts_ns: int | None = Query(None, ge=0, le=2**63 - 1),
    ts_until: int | None = Query(None, gt=0, le=9_223_372_036),
) -> List[Dict[str, Any]]:
    return await _mem_svc.list_conv_messages(
        scope_type, scope_id, limit,
        before_id=before_id, before_ts_ns=before_ts_ns, ts_from=ts_from, ts_to=ts_to, ts_until=ts_until, keyword=q,
    )


@router.get("/conversations/{row_id}/context")
async def conversation_context(scope_type: str, scope_id: str, row_id: int = Path(ge=1, le=2**63 - 1)) -> list[dict[str, Any]]:
    return await _mem_svc.conv_context(scope_type, scope_id, row_id)


@router.delete("/conversations/{row_id}")
async def delete_conv(row_id: int) -> Dict[str, str]:
    await _mem_svc.delete_conv(row_id)
    return {"status": "ok"}


class ClearConvRequest(BaseModel):
    scope_type: str
    scope_id: str


@router.post("/conversations/clear")
async def clear_conv(req: ClearConvRequest) -> Dict[str, int]:
    count = await _mem_svc.clear_conv(req.scope_type, req.scope_id)
    return {"cleared": count}

# ── 实体画像 ─────────────────────────────────────────────────────────

@router.get("/entities")
@_runtime_fallback(_FALLBACK_LIST)
async def list_entities() -> List[Dict[str, Any]]:
    return await _mem_svc.list_entities()


class SaveEntityRequest(BaseModel):
    scope_type: str
    scope_id: str
    personality: str
    revision: str


@router.put("/entities")
async def save_entity(req: SaveEntityRequest) -> Dict[str, Any]:
    from services.memory import ProfileConflict
    try:
        return await _mem_svc.save_entity(req.scope_type, req.scope_id, req.personality, req.revision)
    except ProfileConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class DeleteEntityRequest(BaseModel):
    scope_type: str
    scope_id: str
    revision: str


@router.post("/entities/delete")
async def delete_entity(req: DeleteEntityRequest) -> Dict[str, Any]:
    from services.memory import ProfileConflict
    try:
        return await _mem_svc.delete_entity(req.scope_type, req.scope_id, req.revision)
    except ProfileConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/entities/timeline")
async def profile_timeline(
    scope_type: str = "", scope_id: str = "", before_id: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100),
) -> Dict[str, Any]:
    return await _mem_svc.profile_timeline(scope_type, scope_id, before_id, limit)


@router.get("/entities/operations/{operation_id}")
async def profile_operation(operation_id: str) -> Dict[str, Any]:
    result = await _mem_svc.profile_operation(operation_id)
    if result is None:
        raise HTTPException(404, "画像操作不存在")
    return result


@router.post("/entities/operations/{operation_id}/sync")
async def sync_profile(operation_id: str) -> Dict[str, Any]:
    result = await _mem_svc.sync_profile(operation_id)
    if result is None:
        raise HTTPException(404, "画像操作不存在")
    return result


@router.get("/timeline")
async def memory_timeline(
    memory_id: int = Query(0, ge=0), before_id: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100),
) -> Dict[str, Any]:
    return await _mem_svc.memory_timeline(memory_id, before_id, limit)


@router.get("/entities/aliases")
@_runtime_fallback(_FALLBACK_LIST)
async def list_entity_aliases() -> List[Dict[str, Any]]:
    return await _mem_svc.list_entity_aliases()


class LinkEntityRequest(BaseModel):
    source_scope_type: str
    source_scope_id: str
    target_scope_type: str
    target_scope_id: str


@router.post("/entities/link")
async def link_entity(req: LinkEntityRequest) -> Dict[str, str]:
    await _mem_svc.link_entity(
        req.source_scope_type, req.source_scope_id,
        req.target_scope_type, req.target_scope_id,
    )
    return {"status": "ok"}


class UnlinkEntityRequest(BaseModel):
    scope_type: str
    scope_id: str


@router.post("/entities/unlink")
async def unlink_entity(req: UnlinkEntityRequest) -> Dict[str, Any]:
    ok = await _mem_svc.unlink_entity(req.scope_type, req.scope_id)
    return {"ok": ok}

# ── 关系图谱 ─────────────────────────────────────────────────────────

_graph_svc = GraphService()


@router.get("/graph")
@_runtime_fallback(lambda **kw: {"nodes": [], "edges": [], "stats": {
    "nodes": 0, "edges": 0, "node_types": {}, "top_predicates": {},
}})
async def get_graph(
    predicate: str = Query(default=""),
    origin: str = Query(default=""),
    include_archived: bool = Query(default=False),
    limit: int = Query(default=500, le=2000),
) -> Dict[str, Any]:
    return await _graph_svc.get_graph(
        predicate=predicate, origin=origin,
        include_archived=include_archived, limit=limit,
    )


@router.get("/graph/neighborhood")
@_runtime_fallback(lambda **kw: {"found": False, "node": None, "nodes": [], "edges": []})
async def graph_neighborhood(
    node: str = Query(...), depth: int = Query(default=1, ge=1, le=2),
) -> Dict[str, Any]:
    return await _graph_svc.query_neighborhood(node, depth=depth)


@router.get("/graph/path")
async def graph_path(start: str = Query(..., min_length=1), end: str = Query(..., min_length=1),
                     verified_only: bool = True) -> Dict[str, Any]:
    try:
        return await _graph_svc.find_path(start, end, verified_only)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/graph/node_detail")
@_runtime_fallback(lambda **kw: {"found": False})
async def graph_node_detail(node: str = Query(...)) -> Dict[str, Any]:
    return await _graph_svc.get_node_detail(node)


class GraphNodeRequest(BaseModel):
    node_key: str
    label: str = ""
    metadata: Optional[Dict[str, Any]] = None


@router.post("/graph/nodes")
async def upsert_graph_node(req: GraphNodeRequest) -> Dict[str, Any]:
    try:
        node = await _graph_svc.upsert_node(
            req.node_key, label=req.label, metadata=req.metadata,
        )
        return {"ok": True, "node": node}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/graph/nodes/delete")
async def delete_graph_node(req: GraphNodeRequest) -> Dict[str, Any]:
    ok = await _graph_svc.delete_node(req.node_key)
    if not ok:
        raise HTTPException(status_code=404, detail="节点不存在")
    return {"ok": True}


class GraphEdgeRequest(BaseModel):
    subject: str
    predicate: str
    object: str
    symmetric: bool = False
    strength: float = 0.7
    evidence: str = ""


@router.post("/graph/edges")
async def add_graph_edge(req: GraphEdgeRequest) -> Dict[str, Any]:
    try:
        edge = await _graph_svc.add_edge(
            req.subject, req.predicate, req.object,
            symmetric=req.symmetric, strength=req.strength, evidence=req.evidence,
        )
        return {"ok": True, "edge": edge}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class GraphEdgeUpdateRequest(BaseModel):
    verification: str = ""
    verification_reason: str = ""
    expected_revision: str = ""
    predicate: Optional[str] = None
    strength: Optional[float] = None
    evidence: Optional[str] = None
    symmetric: Optional[bool] = None


@router.put("/graph/edges/{edge_id}")
async def update_graph_edge(edge_id: int, req: GraphEdgeUpdateRequest) -> Dict[str, Any]:
    try:
        edge = await _graph_svc.update_edge(
            edge_id,
            predicate=req.predicate, strength=req.strength,
            evidence=req.evidence, symmetric=req.symmetric, verification=req.verification,
            verification_reason=req.verification_reason, expected_revision=req.expected_revision,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if edge is None:
        raise HTTPException(status_code=404, detail="关系边不存在")
    return {"ok": True, "edge": edge}


@router.post("/graph/edges/{edge_id}/delete")
async def delete_graph_edge(edge_id: int) -> Dict[str, Any]:
    ok = await _graph_svc.delete_edge(edge_id)
    if not ok:
        raise HTTPException(status_code=404, detail="关系边不存在")
    return {"ok": True}


class GraphMergeRequest(BaseModel):
    source_key: str
    target_key: str


@router.post("/graph/merge")
async def merge_graph_nodes(req: GraphMergeRequest) -> Dict[str, Any]:
    try:
        report = await _graph_svc.merge_nodes(req.source_key, req.target_key)
        return {"ok": True, **report}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

# ── 便签记忆 ─────────────────────────────────────────────────────────

@router.get("/notes")
async def read_notes() -> Dict[str, str]:
    return {**_mem_svc.read_memory_file("memory/memory.md"), "path": _mem_svc.get_notes_path()}


# ── 记忆体系铁律文档（config/memory_rules.md；stable 工具块规则段，AI 无写入路径） ──

@router.get("/rules")
async def get_memory_rules() -> Dict[str, str]:
    return {"content": _mem_svc.get_memory_rules()}


class WriteMemoryRulesRequest(BaseModel):
    content: str


@router.put("/rules")
async def save_memory_rules(req: WriteMemoryRulesRequest) -> Dict[str, str]:
    _mem_svc.save_memory_rules(req.content)
    return {"status": "ok"}


class WriteNotesRequest(BaseModel):
    content: str
    expected_revision: str | None = None


def _note_revision(revision: str | None) -> str:
    if not revision:
        raise HTTPException(428, "请保留当前草稿并重新读取便签，保存需要读取时的 revision")
    return revision


def _save_note(path: str, req: WriteNotesRequest) -> str:
    from services.memory import NoteConflict
    try:
        return _mem_svc.write_memory_file(path, req.content, _note_revision(req.expected_revision))
    except NoteConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/notes")
async def write_notes(req: WriteNotesRequest) -> Dict[str, str]:
    return {"status": "ok", "revision": _save_note("memory/memory.md", req)}


@router.get("/files")
async def list_memory_files() -> List[Dict[str, str]]:
    return _mem_svc.list_memory_files()


@router.get("/files/content")
async def read_memory_file(path: str = Query(...)) -> Dict[str, Any]:
    try:
        return await _mem_svc.read_note_for_edit(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class WriteMemoryFileRequest(WriteNotesRequest):
    path: str


@router.put("/files/content")
async def write_memory_file(req: WriteMemoryFileRequest) -> Dict[str, Any]:
    revision = _save_note(req.path, req)
    return {"lines": req.content.count("\n") + 1, "revision": revision}


@router.delete("/files")
async def delete_memory_file(path: str = Query(...), expected_revision: str | None = None) -> Dict[str, str]:
    from services.memory import NoteConflict
    try:
        removed = _mem_svc.delete_memory_file(path, _note_revision(expected_revision))
    except NoteConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=f"{path} 不存在")
    return {"status": "ok"}

# ── 目标计划 ─────────────────────────────────────────────────────────

@router.get("/goals")
@_runtime_fallback(lambda status="all", include_archived=False: {"goals": [], "total": 0, "filter": status})
async def list_goals(
    status: str = Query("all", description="目标状态：active / completed / cancelled / all"),
    include_archived: bool = Query(False, description="显式包含归档目标并标注归档状态"),
) -> Dict[str, Any]:
    goals = await _mem_svc.list_goals(status=status, include_archived=include_archived)
    return {"goals": goals, "total": len(goals), "filter": status}


@router.get("/goals/{goal_id}")
async def get_goal(goal_id: str) -> Dict[str, Any]:
    result = await _mem_svc.get_goal(goal_id)
    if result is None:
        raise HTTPException(404, "目标不存在")
    return result


class CreateGoalRequest(BaseModel):
    title: str
    description: str = ""
    steps: Optional[List[str]] = None
    due_time: Optional[str] = None
    recurring: bool = False


@router.post("/goals")
async def create_goal(req: CreateGoalRequest) -> Dict[str, Any]:
    try:
        return await _mem_svc.create_goal(
            req.title, req.description, req.steps, req.due_time, req.recurring,
        )
    except RuntimeError:
        raise HTTPException(503, "运行时未初始化") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class GoalVersionRequest(BaseModel):
    expected_version: int


class UpdateGoalRequest(GoalVersionRequest):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    steps: Optional[List[Dict[str, Any]]] = None
    due_time: Optional[str] = None
    recurring: Optional[bool] = None


@router.put("/goals/{goal_id}")
async def update_goal(goal_id: str, req: UpdateGoalRequest) -> Dict[str, Any]:
    from services.memory import GoalConflict
    try:
        changes = req.model_dump(exclude_unset=True)
        if "due_time" in changes and changes["due_time"] is None:
            changes["due_time"] = ""
        result = await _mem_svc.update_goal(goal_id, **changes)
    except GoalConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "目标不存在")
    return result


@router.post("/goals/{goal_id}/restore")
async def restore_goal(goal_id: str, req: GoalVersionRequest) -> Dict[str, bool]:
    from services.memory import GoalConflict

    try:
        restored = await _mem_svc.restore_goal(goal_id, expected_version=req.expected_version)
    except GoalConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if not restored:
        raise HTTPException(404, "目标不存在")
    return {"ok": True}


@router.delete("/goals/{goal_id}")
async def delete_goal(goal_id: str, expected_version: int | None = Query(None, ge=1)) -> Dict[str, bool]:
    return await _delete_result(_mem_svc.delete_goal(goal_id, expected_version=expected_version))

# ── 文件索引 ─────────────────────────────────────────────────────────

@router.post("/index/resync")
@_runtime_fallback(_FALLBACK_ERROR)
async def resync_files(force: bool = Query(False)) -> Dict[str, Any]:
    return await _mem_svc.resync_files(force=force)


@router.post("/index/clean-cache")
@_runtime_fallback(_FALLBACK_ERROR)
async def clean_embedding_cache() -> Dict[str, Any]:
    return await _mem_svc.clean_embedding_cache()


@router.get("/documents/content")
async def download_memory_document(name: str = Query(..., min_length=1, max_length=384)) -> StreamingResponse:
    try:
        stream = await _mem_svc.open_document(name)
    except (FileNotFoundError, ValueError, PermissionError) as exc:
        raise HTTPException(404, "文档不可读") from exc

    def chunks() -> Iterator[bytes]:
        with stream:
            yield from iter(lambda: stream.read(65536), b"")

    return StreamingResponse(chunks(), media_type="application/octet-stream", background=BackgroundTask(stream.close),
                             headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name.rsplit("/", 1)[-1], safe="")})


# ── 文档索引 ─────────────────────────────────────────────────────────

@router.post("/documents/upload", form_limits={"max_files": 1, "max_fields": 0})
@_runtime_fallback(_FALLBACK_ERROR)
async def upload_document(file: UploadFile = File(...)) -> Dict[str, Any]:
    return await _mem_svc.upload_document(file.filename or "document", file.file)


@router.get("/documents")
@_runtime_fallback(_FALLBACK_LIST)
async def list_documents() -> List[Dict[str, Any]]:
    return await _mem_svc.list_documents()


@router.delete("/documents")
@_runtime_fallback(_FALLBACK_ERROR)
async def delete_document(path: str = Query(...)) -> Dict[str, Any]:
    return await _mem_svc.delete_document(path)
