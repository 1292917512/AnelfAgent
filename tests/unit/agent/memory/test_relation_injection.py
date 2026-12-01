"""关系快照注入单元测试：内容字节稳定性（前缀缓存友好）与变更即时可见。"""

from __future__ import annotations

import pytest
from helpers.graph import add_verified_relation, verify_relation

from agent.memory.memory_retriever import MemoryRetriever


class _NullEmbedder:
    available = False

    async def embed_query(self, _query: str):
        return None


@pytest.mark.asyncio
async def test_relation_snippets_byte_stable_across_rounds(store) -> None:
    """图谱与参与人不变时，多轮注入内容字节一致（不伤前缀缓存命中）。"""
    retriever = MemoryRetriever(store, _NullEmbedder())
    await add_verified_relation(store.graph, "user:qq:1", "朋友", "user:qq:2")
    await add_verified_relation(store.graph, "user:qq:1", "喜欢", "topic:火锅", strength=0.9)

    scopes = ["user_qq:1"]
    first = await retriever.load_relation_snippets(scopes)
    second = await retriever.load_relation_snippets(scopes)
    assert len(first) == 1
    assert first[0]["content"] == second[0]["content"]
    # 高强度边排前（确定性排序）
    assert first[0]["content"].index("喜欢") < first[0]["content"].index("朋友")


@pytest.mark.asyncio
async def test_relation_snippets_reflect_changes_immediately(store) -> None:
    """无缓存机制：图谱变更下一轮即反映。"""
    retriever = MemoryRetriever(store, _NullEmbedder())
    await add_verified_relation(store.graph, "user:qq:1", "朋友", "user:qq:2")
    scopes = ["user_qq:1"]
    assert "同事" not in (await retriever.load_relation_snippets(scopes))[0]["content"]
    await add_verified_relation(store.graph, "user:qq:1", "同事", "user:qq:3")
    assert "同事" in (await retriever.load_relation_snippets(scopes))[0]["content"]


@pytest.mark.asyncio
async def test_relation_snippets_empty_when_no_graph(store) -> None:
    retriever = MemoryRetriever(store, _NullEmbedder())
    assert await retriever.load_relation_snippets(["user_qq:9"]) == []
    assert await retriever.load_relation_snippets([]) == []


@pytest.mark.asyncio
async def test_relation_snippets_order_immune_to_edge_updates(store) -> None:
    """同强度边被更新（updated_ns 变化）不影响注入字节序——多实体群聊常态下的缓存稳定性。"""
    retriever = MemoryRetriever(store, _NullEmbedder())
    e1 = await add_verified_relation(store.graph, "user:qq:1", "同事", "user:qq:2", strength=0.7)
    await add_verified_relation(store.graph, "user:qq:1", "朋友", "user:qq:3", strength=0.7)
    scopes = ["user_qq:1"]
    before = (await retriever.load_relation_snippets(scopes))[0]["content"]
    # 更新第一条边的证据（updated_ns 改变，内容集未变）
    await store.graph.update_relation(e1["id"], evidence="补充证据")
    await verify_relation(store.graph, e1)
    after = (await retriever.load_relation_snippets(scopes))[0]["content"]
    # 字节仅差异在证据文本，顺序不变
    assert before.index("同事") < after.index("朋友")
    assert "补充证据" in after

async def test_source_revision_withdraws_only_dependent_verified_edge(store):
    from agent.memory.memory_types import MemoryEntry, MemoryType

    mid = await store.add(MemoryEntry(content="original fact", memory_type=MemoryType.SEMANTIC,
                                      metadata={"sensitivity": "secret"}))
    old = await add_verified_relation(store.graph, "user:qq:1", "任职", "org:甲", source_memory_id=mid)
    independent = await add_verified_relation(store.graph, "user:qq:1", "同学", "user:qq:2")
    retriever = MemoryRetriever(store, _NullEmbedder())
    marked = (await retriever.load_relation_snippets(["user_qq:1"]))[0]["content"].splitlines()
    assert any("私事" in line and "任职" in line for line in marked)
    assert all("私事" not in line for line in marked if "同学" in line)
    before = await store.graph.get_relation(old["id"])
    await store.graph.edges_for_scopes(["user:qq:1"], record_access=False)
    assert (await store.graph.get_relation(old["id"]))["access_count"] == before["access_count"]
    entry = await store.get(mid)
    entry.content = "corrected fact"
    assert await store.update(entry, expected_version=entry.version)
    withdrawn = await store.graph.get_relation(old["id"])
    assert withdrawn["verification"] == "pending" and withdrawn["revision"] != old["revision"]
    assert withdrawn["metadata"]["verification"]["source_version"] == entry.version
    assert [edge["id"] for edge in await store.graph.edges_for_scopes(["user:qq:1"])] == [independent["id"]]
    with pytest.raises(ValueError, match="expected_revision"):
        await store.graph.update_relation(old["id"], verification="verified", verification_reason="old",
                                          expected_revision=old["revision"])


async def test_verified_relation_from_previous_database_with_missing_source_is_only_a_lead(store):
    from agent.memory.graph.store import format_triple

    graph = store.graph
    edge = await graph.add_relation("user:qq:1", "任职", "org:旧", source_memory_id=98765)
    db = await store._get_db()
    async with store._tx(db):
        await db.execute("UPDATE graph_edges SET metadata_json=json_set(metadata_json, "
                         "'$.verification', json_object('status','verified','reason','previous review')) WHERE id=?",
                         (edge["id"],))
    current = await graph.get_relation(edge["id"])
    assert current["verification"] == "pending" and "pending" in format_triple(current)
    assert current["metadata"]["verification"]["reason"] == "previous review"
    assert await graph.edges_for_scopes(["user:qq:1"]) == []
    assert not await graph.render_node_projection(current["subject"]["id"])
