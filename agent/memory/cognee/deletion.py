"""在一组文档删除成功后统一清理孤立关系类型并提交检查点。

Cognee 按文档定位来源、授权和加锁；候选事务发布前完成全部收尾。

模型看到什么：不改变模型输入、召回正文或标签。
token 影响：删除和索引收尾均不调用模型。
缓存影响：待清理的关系类型仅存于删除事务，不触碰对话前缀。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any

from .ladybug_guard import CheckpointWindow, install_checkpoints

_active: ContextVar[DeletionWindow | None] = ContextVar("cognee_deletion_window", default=None)


class DeletionWindow:
    """最后一篇目标文档删除成功后，统一核对存活关系并持久化。"""

    def __init__(self, targets: list[tuple[str, str]]) -> None:
        self._pending = {(dataset, document) for dataset, document in targets}
        self._checkpoints = CheckpointWindow()
        self._edge_types: dict[int, tuple[Any, Any, set[str]]] = {}

    def includes(self, dataset_id: str, data_id: str) -> bool:
        return (dataset_id, data_id) in self._pending

    async def completed(self, dataset_id: str, data_id: str) -> None:
        """公开删除成功后确认目标；最后一篇统一收尾，异常仍由外层事务恢复。"""
        target = (dataset_id, data_id)
        if target not in self._pending:
            return
        if len(self._pending) > 1:
            self._pending.remove(target)
            return
        with self.scope():
            for graph, vector, candidates in self._edge_types.values():
                await _prune_edge_types(graph, vector, candidates)
        await self._checkpoints.flush()
        self._pending.remove(target)
        self._edge_types.clear()

    @contextmanager
    def scope(self) -> Iterator[None]:
        token = _active.set(self)
        try:
            with self._checkpoints.scope():
                yield
        finally:
            _active.reset(token)


def install() -> None:
    """仅在宿主删除窗口适配 SDK；窗口外保持原始检查点及收尾行为。"""
    from cognee.infrastructure.databases.graph.ladybug.adapter import LadybugAdapter
    from cognee.infrastructure.databases.unified import provenance_delete_planner as planner
    from cognee.modules.graph.utils.prepare_edges_for_storage import get_edge_retrieval_text

    install_checkpoints(LadybugAdapter)
    original_cleanup = planner._cleanup_orphaned_edge_types
    if getattr(original_cleanup, "_anelf_deletion_window", False):
        return

    @wraps(original_cleanup)
    async def cleanup(graph_engine: Any, vector_engine: Any, unowned_edges: Any, edge_data: Any) -> None:
        graph, vector = graph_engine, vector_engine
        window = _active.get()
        if window is None or not isinstance(graph, LadybugAdapter):
            await original_cleanup(graph, vector, unowned_edges, edge_data)
            return
        if not unowned_edges:
            return
        _, _, texts = window._edge_types.setdefault(id(graph), (graph, vector, set()))
        texts.update(text for edge in unowned_edges
                     if (text := get_edge_retrieval_text(edge_data[edge].edge_text, edge.relationship_name)))

    cleanup.__dict__["_anelf_deletion_window"] = True
    planner._cleanup_orphaned_edge_types = cleanup


async def _prune_edge_types(graph: Any, vector: Any, candidates: set[str]) -> None:
    """只读取关系文本列，一轮判定孤立类型；共享文本仍有任一关系使用就保留。"""
    from cognee.modules.graph.models.EdgeType import EdgeType
    from cognee.modules.graph.utils.prepare_edges_for_storage import get_edge_retrieval_text

    if not candidates:
        return
    rows = await graph.query(
        "MATCH ()-[r:EDGE]->() RETURN DISTINCT r.relationship_name, "
        "CAST(json_extract(r.properties, '$.edge_text') AS STRING)",
    )
    orphaned = {str(EdgeType.id_for(text)) for text in candidates}
    for name, text in rows:
        label = get_edge_retrieval_text(json.loads(text) if text else None, name)
        if label:
            orphaned.discard(str(EdgeType.id_for(label)))
    if orphaned:
        identities = sorted(orphaned)
        await graph.delete_nodes(identities)
        if await vector.has_collection("EdgeType_relationship_name"):
            await vector.delete_data_points("EdgeType_relationship_name", identities)
