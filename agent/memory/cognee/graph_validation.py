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
from collections import Counter
from functools import cache
from typing import TYPE_CHECKING, Any, Self
from uuid import UUID

from pydantic import Field, ValidationError, model_validator
from pydantic_core import InitErrorDetails, PydanticCustomError

if TYPE_CHECKING:
    from cognee.shared.data_models import KnowledgeGraph as KnowledgeGraph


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
            names: dict[str, str | None] = {}
            for node in self.nodes:
                if not node.id.strip() or not node.type.strip():
                    raise PydanticCustomError("blank_node_field", "Node id and type must be non-blank")
                if node.id in ids:
                    raise PydanticCustomError("duplicate_node_id", "Use a unique id for every node")
                ids.add(node.id)
                if node.name.strip():
                    names[node.name] = node.id if node.name not in names else None
            errors: list[InitErrorDetails] = []
            for index, edge in enumerate(self.edges):
                if not edge.relationship_name.strip():
                    raise PydanticCustomError("blank_relationship_name", "Use a non-blank relationship_name")
                resolved: dict[str, str] = {}
                for field in ("source_node_id", "target_node_id"):
                    value = getattr(edge, field)
                    if value in ids:
                        continue
                    # ID 优先。只有同一份输出内唯一且逐字相等的显式名称可以无损换成 ID。
                    if node_id := names.get(value):
                        resolved[field] = node_id
                    elif len(errors) < 5:
                        errors.append(InitErrorDetails(
                            type=PydanticCustomError("unknown_node_id", "Use an id from nodes"),
                            loc=("edges", index, field), input=None,
                        ))
                if resolved:
                    self.edges[index] = edge.model_copy(update=resolved)
            if errors:
                raise ValidationError.from_exception_data(type(self).__name__, errors)
            return self

    return ExtractionGraph


def join_graphs(first: KnowledgeGraph, second: KnowledgeGraph) -> KnowledgeGraph:
    """两段的 ID 各自局部有效。保留全部属性、隐式名称和边方向，不推断跨段关系。"""
    nodes = []
    edges = []
    shared: dict[str, str] = {}
    for index, graph in enumerate((first, second)):
        # SDK 在同一块内会为同名节点分配不同的实体。只复用两段各自唯一、属性完全一致的节点。
        names = Counter(node.name or node.id for node in graph.nodes)
        ids: dict[str, str] = {}
        for node in graph.nodes:
            name = node.name or node.id
            key = node.model_dump_json(exclude={"id"})
            if names[name] == 1 and key in shared:
                ids[node.id] = shared[key]
                continue
            ids[node.id] = f"{index}/{node.id}"
            if not index and names[name] == 1 and node.name:
                shared[key] = ids[node.id]
            nodes.append(node.model_copy(update={"id": ids[node.id], "name": name}))
        for edge in graph.edges:
            edges.append(edge.model_copy(update={
                "source_node_id": ids[edge.source_node_id],
                "target_node_id": ids[edge.target_node_id],
            }))
    model = extraction_graph_model()
    data: dict[str, Any] = {"nodes": nodes, "edges": edges}
    for field in ("summary", "description"):
        if field in model.model_fields:
            data[field] = "\n".join(getattr(graph, field) for graph in (first, second))
    return model.model_validate(data)


@cache
def graph_instructions() -> str:
    """按当前 SDK 实际字段生成稳定的文本约束，兼容只将 Schema 视作建议的端点。"""
    from cognee.shared.data_models import Edge, Node

    return (
        f"\n\nReturn one JSON object with keys {', '.join(extraction_graph_model().model_fields)}. "
        f"nodes is an array of objects with keys {', '.join(Node.model_fields)}. "
        f"edges is an array of objects with keys {', '.join(Edge.model_fields)}. "
        "Use short unique string ids, nonblank types, and concise factual descriptions. "
        "Declare both endpoints in nodes before writing an edge. Copy their ids exactly into "
        "source_node_id and target_node_id. Use a nonblank relationship_name. "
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
