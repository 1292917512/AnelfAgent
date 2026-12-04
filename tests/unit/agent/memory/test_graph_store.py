"""GraphStore 单元测试：关系图谱权威存储的 CRUD / 查询 / 合并 / 投影入队。"""

from __future__ import annotations

import pytest
from helpers.graph import verify_relation

from agent.memory.graph import format_triple, parse_node_key

# ==================================================================
# node_key 解析
# ==================================================================


def test_parse_node_key_builtin_types() -> None:
    assert parse_node_key("user:qq:123") == ("user", "qq:123")
    assert parse_node_key("person:老王") == ("person", "老王")
    assert parse_node_key("topic:火锅") == ("topic", "火锅")


def test_parse_node_key_unknown_prefix_becomes_custom() -> None:
    assert parse_node_key("galaxy:地球")[0] == "custom"


def test_parse_node_key_rejects_invalid() -> None:
    with pytest.raises(ValueError):
        parse_node_key("没有冒号")


# ==================================================================
# 关系 CRUD
# ==================================================================


@pytest.mark.asyncio
async def test_add_relation_auto_creates_nodes(store) -> None:
    edge = await store.graph.add_relation(
        "user:qq:123", "朋友", "person:老王",
        subject_label="阿辰", object_label="老王",
        symmetric=True, strength=0.9, evidence="经常一起吃饭",
    )
    assert edge["predicate"] == "朋友"
    assert edge["symmetric"] is True
    assert edge["subject"]["label"] == "阿辰"
    assert edge["object"]["node_type"] == "person"
    assert "阿辰(user:qq:123)" in format_triple(edge)


@pytest.mark.asyncio
async def test_add_relation_upserts_on_same_triple(store) -> None:
    first = await store.graph.add_relation("user:qq:1", "同事", "user:qq:2", strength=0.5)
    second = await store.graph.add_relation(
        "user:qq:1", "同事", "user:qq:2", strength=0.9, evidence="同组",
    )
    assert second["id"] == first["id"]
    assert second["strength"] == 0.9
    assert second["evidence"] == "同组"
    stats = await store.graph.stats()
    assert stats["edges"] == 1


async def test_extraction_preserves_names_and_only_real_changes_enqueue(store) -> None:
    store.set_cognee_projection_enabled(True)
    graph = store.graph
    edge = await graph.add_relation("user:qq:1", "喜欢", "topic:茶", subject_label="阿辰",
                                    evidence="每天喝茶", origin="heartbeat_extract")
    await graph.add_relation("user:qq:1", "喜欢", "topic:咖啡", origin="heartbeat_extract")
    db = await store._conn.get_db()
    await db.execute("DELETE FROM cognee_sync_queue")
    await db.commit()
    repeated = await graph.add_relation("user:qq:1", "喜欢", "topic:茶", subject_label="用户",
                                        evidence="每天喝茶", origin="heartbeat_extract")
    await graph.upsert_node("user:qq:1", label="阿辰")
    await graph.update_relation(edge["id"], strength=edge["strength"], evidence="每天喝茶")
    assert repeated["updated"] == edge["updated"]
    assert (await graph.get_node("user:qq:1"))["label"] == "阿辰"
    assert not await store.claim_cognee_sync_batch(20)
    # 强度是原生召回信号，不属于投影正文；真实变化仍写权威库。
    await graph.update_relation(edge["id"], strength=0.9)
    assert (await graph.get_relation(edge["id"]))["strength"] == 0.9
    # 首次显式维护同时登记所有权，后续自动提取不能覆盖。
    assert len(await store.claim_cognee_sync_batch(20)) == 2
    await db.execute("DELETE FROM cognee_sync_queue")
    await db.commit()
    await graph.update_relation(edge["id"], strength=0.8)
    assert not await store.claim_cognee_sync_batch(20)
    await graph.update_relation(edge["id"], evidence="改喝红茶")
    assert len(await store.claim_cognee_sync_batch(20)) == 2
    await db.execute("DELETE FROM cognee_sync_queue")
    await db.commit()
    # 显式改名继续传播到全部邻居，不能以降低队列为代价保留过期名称。
    await graph.upsert_node("user:qq:1", label="新的正式名称")
    assert len(await store.claim_cognee_sync_batch(20)) == 3


async def test_extraction_fills_placeholder_but_cannot_restore_archived_node(store) -> None:
    await store.graph.upsert_node("user:qq:1")
    edge = await store.graph.add_relation("user:qq:1", "喜欢", "topic:茶", subject_label="阿辰",
                                          origin="heartbeat_extract")
    assert edge["subject"]["label"] == "阿辰"
    await store.graph.set_node_archived("user:qq:1", True)
    with pytest.raises(ValueError, match="归档"):
        await store.graph.add_relation("user:qq:1", "喜欢", "topic:茶", origin="heartbeat_extract")
    assert (await store.graph.get_node("user:qq:1"))["archived"]


@pytest.mark.parametrize("origin", ["auto_capture", "unknown"])
async def test_unknown_relation_origin_cannot_become_a_manual_rename(store, origin: str) -> None:
    graph = store.graph
    await graph.upsert_node("user:qq:1", label="正式名称")
    store.set_cognee_projection_enabled(True)
    with pytest.raises(ValueError, match="未知关系来源"):
        await graph.add_relation("user:qq:1", "关联", "topic:新节点", subject_label="意外覆盖", origin=origin)
    assert (await graph.get_node("user:qq:1"))["label"] == "正式名称"
    assert await graph.get_node("topic:新节点") is None
    assert await store.claim_cognee_sync_batch(10) == []


@pytest.mark.asyncio
async def test_add_relation_rejects_self_loop_and_empty_predicate(store) -> None:
    with pytest.raises(ValueError):
        await store.graph.add_relation("user:qq:1", "认识", "user:qq:1")
    with pytest.raises(ValueError):
        await store.graph.add_relation("user:qq:1", "  ", "user:qq:2")


@pytest.mark.asyncio
async def test_alias_resolver_normalizes_entity_keys(store) -> None:
    async def resolver(scope_type: str, scope_id: str):
        if (scope_type, scope_id) == ("user", "webui:web_user"):
            return ("user", "qq:123")
        return None

    store.graph.set_alias_resolver(resolver)
    edge = await store.graph.add_relation("user:webui:web_user", "喜欢", "topic:火锅")
    assert edge["subject"]["node_key"] == "user:qq:123"
    # 查询侧同样归一
    result = await store.graph.query_relations("user:webui:web_user")
    assert result["found"] is True
    assert result["node"]["node_key"] == "user:qq:123"


@pytest.mark.asyncio
async def test_update_and_archive_relation(store) -> None:
    edge = await store.graph.add_relation("user:qq:1", "同事", "user:qq:2")
    updated = await store.graph.update_relation(
        edge["id"], predicate="好友", strength=0.8, symmetric=True,
    )
    assert updated is not None
    assert updated["predicate"] == "好友"
    assert updated["symmetric"] is True

    assert await store.graph.set_relation_archived(edge["id"], True) is True
    result = await store.graph.query_relations("user:qq:1")
    assert result["edges"] == []
    assert await store.graph.set_relation_archived(edge["id"], False) is True
    result = await store.graph.query_relations("user:qq:1")
    assert len(result["edges"]) == 1


@pytest.mark.asyncio
async def test_node_archive_cascades_edges(store) -> None:
    await store.graph.add_relation("user:qq:1", "同事", "user:qq:2")
    assert await store.graph.set_node_archived("user:qq:2", True) is True
    result = await store.graph.query_relations("user:qq:1")
    assert result["edges"] == []
    # 恢复节点不级联恢复边（语义文档化）
    assert await store.graph.set_node_archived("user:qq:2", False) is True
    result = await store.graph.query_relations("user:qq:1")
    assert result["edges"] == []


# ==================================================================
# 查询与路径
# ==================================================================


@pytest.mark.asyncio
async def test_query_relations_depth_two(store) -> None:
    await store.graph.add_relation("user:a:1", "认识", "user:a:2")
    await store.graph.add_relation("user:a:2", "认识", "user:a:3")
    shallow = await store.graph.query_relations("user:a:1", depth=1)
    assert len(shallow["edges"]) == 1
    deep = await store.graph.query_relations("user:a:1", depth=2)
    assert len(deep["edges"]) == 2
    assert {n["node_key"] for n in deep["nodes"]} == {"user:a:1", "user:a:2", "user:a:3"}


@pytest.mark.asyncio
async def test_find_path_bfs(store) -> None:
    await store.graph.add_relation("user:a:1", "认识", "user:a:2")
    await store.graph.add_relation("user:a:2", "同事", "user:a:3")
    await store.graph.add_relation("user:a:1", "直达", "user:a:3")
    path = await store.graph.find_path("user:a:1", "user:a:3")
    assert len(path) == 1
    assert path[0]["predicate"] == "直达"
    # 反向遍历（无向）
    path = await store.graph.find_path("user:a:3", "user:a:2", max_depth=1)
    assert len(path) == 1
    assert await store.graph.find_path("user:a:1", "user:b:9") == []


# ==================================================================
# 合并
# ==================================================================


@pytest.mark.asyncio
async def test_merge_nodes_rewires_and_merges_conflicts(store) -> None:
    await store.graph.add_relation("person:老王", "同事", "user:qq:2", strength=0.6)
    await store.graph.add_relation("user:qq:9", "同事", "user:qq:2", strength=0.8, evidence="实锤")
    await store.graph.add_relation("person:老王", "喜欢", "topic:羽毛球")

    report = await store.graph.merge_nodes("person:老王", "user:qq:9")
    assert report["edges_moved"] == 1  # 喜欢→羽毛球
    assert report["edges_merged"] == 1  # 同事冲突合并
    assert report["edges_dropped"] == 0

    source = await store.graph.get_node("person:老王")
    assert source is not None and source["archived"] is True
    assert source["metadata"]["merged_into"] == "user:qq:9"

    result = await store.graph.query_relations("user:qq:9")
    assert len(result["edges"]) == 2
    colleague = next(e for e in result["edges"] if e["predicate"] == "同事")
    assert colleague["strength"] == 0.8


# ==================================================================
# cognee 投影入队
# ==================================================================


async def test_verification_controls_recall_and_stale_projection(store) -> None:
    from agent.memory.memory_types import MemorySearchResult

    graph = store.graph
    edge = await graph.add_relation("user:qq:1", "更名为", "topic:其他游戏", strength=0.99,
                                    evidence="群友的通告梗", origin="heartbeat_extract")
    recalled = MemorySearchResult(id="remote:1", snippet="旧索引中的不实结论", score=0.9,
        source="cognee_chunk", dataset_name="anelf_relations",
        provenance={"anelf_graph_node_id": edge["subject"]["id"]})
    assert edge["verification"] == "pending"
    assert await graph.edges_for_scopes(["user:qq:1"]) == []
    assert await store.resolve_memory_references([recalled]) == []
    verified = await verify_relation(graph, edge)
    assert len(await graph.edges_for_scopes(["user:qq:1"])) == 1
    current = await store.resolve_memory_references([recalled])
    assert len(current) == 1 and "旧索引中的不实结论" not in current[0].snippet
    rejected = await graph.update_relation(edge["id"], verification="rejected",
        verification_reason="对照原始来源确认是玩梗", expected_revision=verified["revision"])
    assert rejected["verification"] == "rejected"
    assert await graph.edges_for_scopes(["user:qq:1"]) == []
    assert await store.resolve_memory_references([recalled]) == []
    repeated = await graph.add_relation("user:qq:1", "更名为", "topic:其他游戏", strength=1,
                                         evidence="重复通告", origin="heartbeat_extract")
    assert repeated["revision"] == rejected["revision"]
    assert repeated["evidence"] == edge["evidence"]
    with pytest.raises(ValueError, match="变化"):
        await graph.update_relation(edge["id"], verification="verified", verification_reason="过期决策",
                                    expected_revision=verified["revision"])
    await graph.set_relation_archived(edge["id"], True)
    repeated = await graph.add_relation("user:qq:1", "更名为", "topic:其他游戏", origin="heartbeat_extract")
    assert repeated["archived"] is True


async def test_edits_and_merge_invalidate_verification(store) -> None:
    graph = store.graph
    edge = await graph.add_relation("person:别名", "喜欢", "topic:茶", evidence="原文")
    verified = await verify_relation(graph, edge)
    changed = await graph.update_relation(edge["id"], evidence="改动后的来源")
    assert changed["verification"] == "pending"
    assert changed["revision"] != verified["revision"]
    await verify_relation(graph, changed)
    await graph.upsert_node("person:主名")
    await graph.merge_nodes("person:别名", "person:主名")
    assert (await graph.get_relation(edge["id"]))["verification"] == "pending"


async def test_legacy_projection_reconciliation_is_idempotent_and_preserves_sources(store) -> None:
    graph = store.graph
    edge = await graph.add_relation("topic:legacy", "属于", "topic:rumor", evidence="旧记录")
    store.set_cognee_projection_enabled(True)
    db = await store._get_db()
    await db.execute("INSERT INTO cognee_entry_map(entry_kind,entry_id,dataset_name,dataset_id,data_id,synced_ns,content_hash) "
                     "VALUES('graph_node',?,'anelf_relations','dataset','legacy',1,'old')", (edge["subject"]["id"],))
    await db.commit()
    await graph.reconcile_verification_projections()
    batch = await store.claim_cognee_sync_batch(10)
    assert len(batch) == 1 and batch[0]["entry_id"] == edge["subject"]["id"]
    await graph.reconcile_verification_projections()
    assert await store.claim_cognee_sync_batch(10) == []
    assert (await graph.get_relation(edge["id"]))["revision"] == edge["revision"]
    assert await graph.projection_snapshot(edge["subject"]["id"]) is None


async def test_retagged_source_invalidates_all_fact_views_and_only_its_published_projection(store):
    from agent.memory.memory_types import MemoryEntry, MemoryType

    graph = store.graph
    mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="Production office is Nantes.",
                                      tags=["project:harbor", "env:prod"]))
    edge = await graph.add_relation("user:webui:visitor", "office", "thing:nantes", source_memory_id=mid)
    edge = await verify_relation(graph, edge)
    manual = await verify_relation(graph, await graph.add_relation("thing:radio", "uses", "thing:relay", evidence="report"))
    changed = await store.get(mid)
    changed.tags = ["project:harbor", "env:test"]
    assert await store.update(changed, expected_version=changed.version)
    current = await graph.get_relation(edge["id"])
    assert current["verification"] == "pending" and current["metadata"]["verification"]["source_version"] == 1
    assert current["source_version"] == 2 and current["revision"] != edge["revision"]
    assert not await graph.edges_for_scopes(["user:webui:visitor"])
    assert not await graph.find_path("user:webui:visitor", "thing:nantes", verified_only=True)
    assert await graph.projection_fragments_snapshot(edge["subject"]["id"]) is None
    assert (await graph.get_relation(manual["id"]))["verification"] == "verified"
    db = await store._get_db()
    await db.execute("INSERT OR IGNORE INTO schema_meta VALUES('graph_verification_projection_v1','1')")
    await db.executemany("INSERT INTO cognee_entry_map(entry_kind,entry_id,dataset_name,dataset_id,data_id,synced_ns,content_hash)"
                         " VALUES('graph_node',?,'relations','dataset',?,1,'published')",
                         [(e["subject"]["id"], str(e["id"])) for e in (edge, manual)])
    await db.commit()
    store.set_cognee_projection_enabled(True)
    await graph.reconcile_verification_projections()
    batch = await store.claim_cognee_sync_batch(10)
    assert [(r["entry_kind"], r["entry_id"]) for r in batch] == [("graph_node", edge["subject"]["id"])]
    await graph.reconcile_verification_projections()
    assert not await store.claim_cognee_sync_batch(10)
    with pytest.raises(ValueError, match="重新查询"):
        await graph.update_relation(edge["id"], verification="verified", verification_reason="checked old source",
                                    expected_revision=edge["revision"])
    await verify_relation(graph, current)
    assert (await graph.edges_for_scopes(["user:webui:visitor"]))[0]["id"] == edge["id"]


async def test_unchanged_projection_requeues_only_newly_stale_edges(store) -> None:
    from agent.memory.memory_types import MemoryEntry, MemoryType
    from agent.memory.store._shared import entry_projection_payload, projection_content_hash

    mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="Sample source."))
    edge = await verify_relation(store.graph, await store.graph.add_relation("thing:left", "uses", "thing:right", source_memory_id=mid))
    entry = await store.get(mid)
    fingerprint = projection_content_hash(entry_projection_payload(entry, mid))
    db = await store._get_db()
    await db.execute("INSERT INTO cognee_entry_map(entry_kind,entry_id,dataset_name,dataset_id,data_id,synced_ns,content_hash)"
                     " VALUES('memory',?,'facts','dataset','doc',1,?)", (mid, fingerprint))
    await db.commit()
    store.set_cognee_projection_enabled(True)
    entry.importance = 0.75
    assert await store.update(entry, expected_version=entry.version)
    first = await store.claim_cognee_sync_batch(10)
    endpoints = {edge["subject"]["id"], edge["object"]["id"]}
    assert {(job["entry_kind"], job["entry_id"]) for job in first} == {("graph_node", n) for n in endpoints}
    entry.importance = 0.65
    assert await store.update(entry, expected_version=entry.version)
    assert not await store.claim_cognee_sync_batch(10)


@pytest.mark.asyncio
async def test_relation_change_enqueues_graph_node_projection(store) -> None:
    store.set_cognee_projection_enabled(True)
    await store.graph.add_relation("user:qq:1", "朋友", "user:qq:2")
    batch = await store.claim_cognee_sync_batch(10)
    kinds = {(item["entry_kind"], item["entry_id"]) for item in batch}
    assert len(batch) == 2  # 两端节点各一条
    assert all(kind == "graph_node" for kind, _ in kinds)
    assert all(item["operation"] == "upsert" for item in batch)


@pytest.mark.asyncio
async def test_render_node_document(store) -> None:
    edge = await store.graph.add_relation(
        "user:qq:1", "喜欢", "topic:火锅",
        subject_label="阿辰", strength=0.8, evidence="每周必吃",
    )
    doc = await store.graph.render_node_document(edge["subject"]["id"])
    assert doc is None
    await verify_relation(store.graph, edge)
    doc = await store.graph.render_node_document(edge["subject"]["id"])
    assert doc is not None
    assert "[关系节点] 阿辰（user:qq:1" in doc
    assert "喜欢 → 火锅（topic:火锅）" in doc
    assert "每周必吃" in doc
    # 归档节点不渲染
    await store.graph.set_node_archived("user:qq:1", True)
    assert await store.graph.render_node_document(edge["subject"]["id"]) is None


@pytest.mark.asyncio
async def test_render_node_projection_fingerprint_includes_evidence(store) -> None:
    edge = await store.graph.add_relation(
        "user:qq:1", "喜欢", "topic:火锅", strength=0.5, evidence="初识",
    )
    node_id = edge["subject"]["id"]
    await verify_relation(store.graph, edge)
    first = await store.graph.render_node_projection(node_id)
    assert first is not None
    doc_a, fp_a = first
    # 证据更新必须进入新文档和新指纹
    await store.graph.add_relation(
        "user:qq:1", "喜欢", "topic:火锅", strength=0.9, evidence="每周必吃",
    )
    assert await store.graph.render_node_projection(node_id) is None
    await verify_relation(store.graph, edge)
    second = await store.graph.render_node_projection(node_id)
    assert second is not None
    doc_b, fp_b = second
    assert fp_a != fp_b
    assert doc_a != doc_b
    # 邻域结构变化（新增边）：指纹必须变化以触发重投影
    await store.graph.add_relation("user:qq:1", "讨厌", "topic:香菜")
    third = await store.graph.render_node_projection(node_id)
    assert third is not None
    assert third[1] != fp_a
    # 归档节点不渲染
    await store.graph.set_node_archived("user:qq:1", True)
    assert await store.graph.render_node_projection(node_id) is None
