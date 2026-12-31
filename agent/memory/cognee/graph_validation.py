"""抽取校验和 Ladybug 实体覆盖验收，将图结构相关依赖限制在 SDK 边界。

模型看到什么：按 SDK 类型生成的字段、节点唯一性和关系端点约束。
token 影响：固定说明约百余 token，未添加样本文本或重复的完整 Schema。
缓存影响：仅用于后台抽取系统提示，不改变主对话前缀。

文档 ID 由 Cognee classify_documents 继承自 Data.id；DocumentChunk 经
is_part_of 关联文档。检查真实节点和边，不能用 SQL pipeline_status 替代。
"""

from __future__ import annotations

import hashlib
import json
from functools import cache
from typing import TYPE_CHECKING, Self
from uuid import UUID

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

if TYPE_CHECKING:
    from cognee.shared.data_models import KnowledgeGraph


@cache
def extraction_graph_model() -> type[KnowledgeGraph]:
    """保留 SDK 的提供商专用字段。只接受显式空图，不允许构图时静默丢弃节点或边。"""
    from cognee.shared.data_models import Edge, KnowledgeGraph, Node

    class ExtractionGraph(KnowledgeGraph):
        nodes: list[Node] = Field(...)
        edges: list[Edge] = Field(...)

        @model_validator(mode="after")
        def verify_links(self) -> Self:
            ids: set[str] = set()
            for node in self.nodes:
                if not node.id.strip() or not node.type.strip():
                    raise PydanticCustomError("blank_node_field", "Node id and type must be non-blank")
                if node.id in ids:
                    raise PydanticCustomError("duplicate_node_id", "Use a unique id for every node")
                ids.add(node.id)
            for edge in self.edges:
                if not edge.relationship_name.strip():
                    raise PydanticCustomError("blank_relationship_name", "Use a non-blank relationship_name")
                if edge.source_node_id not in ids or edge.target_node_id not in ids:
                    raise PydanticCustomError("unknown_node_id", "Both edge endpoints must exactly match node ids")
            return self

    return ExtractionGraph


@cache
def graph_instructions() -> str:
    """按当前 SDK 实际字段生成稳定的文本约束，兼容只将 Schema 视作建议的端点。"""
    from cognee.shared.data_models import Edge, Node

    return (
        f"\n\nReturn one JSON object with keys {', '.join(extraction_graph_model().model_fields)}. "
        f"nodes is an array of objects with keys {', '.join(Node.model_fields)}. "
        f"edges is an array of objects with keys {', '.join(Edge.model_fields)}. "
        "Use strings, unique nonblank ids and nonblank types. Each source_node_id and target_node_id "
        "must exactly match a node id. Use a nonblank relationship_name. "
        "Extract only facts in the text. Use empty arrays when there is nothing to extract."
    )


async def verify_graph_documents(dataset_id: UUID, data_ids: list[str]) -> None:
    """每页核验图谱中的文档及至少一个关联分块，任一缺失即阻止验收。"""
    await graph_document_stamps(dataset_id, data_ids)


async def graph_document_stamps(dataset_id: UUID, data_ids: list[str]) -> dict[str, str]:
    """完整关联分块 ID 的摘要，防止只剩一个分块仍被当作完整文档。"""
    from cognee.context_global_variables import set_database_global_context_variables
    from cognee.infrastructure.databases.graph import get_graph_engine

    stamps: dict[str, str] = {}
    if not data_ids:
        return stamps
    async with set_database_global_context_variables(dataset_id):
        graph = await get_graph_engine()
        for offset in range(0, len(data_ids), 200):
            expected = set(data_ids[offset:offset + 200])
            rows = await graph.query(
                "MATCH (c:Node)-[r:EDGE]->(d:Node) "
                "WHERE d.id IN $ids AND c.type = 'DocumentChunk' "
                "AND r.relationship_name = 'is_part_of' RETURN DISTINCT d.id, c.id",
                {"ids": sorted(expected)},
            )
            missing = expected - {str(row[0]) for row in rows}
            if missing:
                raise RuntimeError(
                    f"实际图谱缺少 {len(missing)} 个文档或分块关联（数据集 {dataset_id}）；"
                    "请重新开始全量构建，验收前不能清理旧数据"
                )
            grouped: dict[str, set[str]] = {data_id: set() for data_id in expected}
            for document, chunk in rows:
                grouped[str(document)].add(str(chunk))
            stamps.update({key: hashlib.sha256(json.dumps(sorted(value)).encode()).hexdigest()
                           for key, value in grouped.items()})
    return stamps
