"""在真实 SQLite 卷上核验配置轮换、兼容性、切换期间的读写与显式重建。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path

import pytest

from agent.llm.config import LLMClientConfig
from agent.memory.embedding import Embedder
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemoryType
from agent.memory.memory_utils import hash_text
from agent.skills.skill_index import SkillIndex
from agent.skills.skill_matcher import SkillMatcher
from agent.skills.skill_store import SkillStore
from agent.storage.sqlite_backend import SqliteBackend


class _Client:
    def __init__(self) -> None:
        self.config = LLMClientConfig(
            api_type="openai", name="test", model="north", embedding_dims=2,
            base_url="https://EXAMPLE.invalid/api/v1?token=original", api_key="original",
        )
        self.calls = 0
        self.config_revision = "start"
        self.started = asyncio.Event()
        self.hold = asyncio.Event()
        self.hold.set()

    def change(self, **changes: object) -> None:
        for field, value in changes.items():
            setattr(self.config, field, value)
        self.config_revision += "+"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        primary = self.config.model == "north"
        self.started.set()
        await self.hold.wait()
        return [[1., 0.] if ("blueharbor" in text) == primary else [0., 1.] for text in texts]


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> tuple[Embedder, _Client]:
    engine, client = Embedder(), _Client()
    monkeypatch.setattr(engine, "_get_client", lambda: client)
    return engine, client


def _fact(text: str) -> MemoryEntry:
    return MemoryEntry(memory_type=MemoryType.SEMANTIC, content=text)


async def _seed(store: MemoryStore) -> None:
    for idx, text in enumerate(("blueharbor", "jadecoil")):
        await store.add(_fact(text))
        await store.upsert_chunks([{
            "id": f"chunk{idx}", "path": f"docs/{text}.md", "text": text, "hash": hash_text(text),
            "start_line": 1, "end_line": 1, "updated_ns": time.time_ns(),
        }])


async def test_model_identity_uses_route_and_width_without_credentials(model) -> None:
    engine, client = model
    first = engine.vector_space
    client.change(api_key="rotated", name="other", base_url="https://example.invalid/api/v1/", timeout=8)
    assert engine.vector_space == first
    for field, value in (("model", "east"), ("base_url", "https://example.invalid/b"), ("embedding_dims", 3),
                         ("embedding_protocol", "dashscope_native"), ("api_type", "ollama")):
        before = getattr(client.config, field)
        client.change(**{field: value})
        assert not engine.vector_space.compatible(first)
        client.change(**{field: before})
        assert engine.vector_space == first


@pytest.mark.parametrize("ann", [True, False])
async def test_same_width_switch_across_restart_keeps_text_and_original_vectors(tmp_path: Path, model, ann: bool) -> None:
    engine, client = model
    path = str(tmp_path / "vectors.db")
    store = MemoryStore(path, embedder=engine)
    try:
        await _seed(store)
        assert await store.backfill_embeddings(engine) == await store.backfill_chunk_embeddings(engine) == 2
        old = await engine.embed_query("blueharbor")
        assert await store.get_cached_embedding(hash_text("blueharbor")) == old
        db = await store._get_db()
        row = await (await db.execute("SELECT fingerprint,dims FROM embedding_space")).fetchone()
        assert row and len(row[0]) == 64 and "original" not in row[0] and row[1] == 2
    finally:
        await store.close()

    client.change(model="east")
    store = MemoryStore(path, embedder=engine)
    try:
        query = await engine.embed_query("blueharbor")
        await store._get_db()
        store._vec_available = ann and store._vec_available
        assert not await store.search_vector(query)
        assert not await store.search_chunks_vector(query)
        assert not await store.get_cached_embedding(hash_text("blueharbor"))
        assert not await store.find_similar_memories()
        assert [hit.snippet for hit in await store.search_unified("blueharbor", query)] == ["blueharbor"] * 2
        assert (await store.get_health_status())["embedding_indexes"]["memory"]["rebuild_required"]
        await store.add(_fact("new"))
        calls = client.calls
        assert await store.backfill_embeddings(engine) == 0 and client.calls == calls
        client.change(model="north", api_key="another")
        assert (await store.search_vector(old))[0][0].content == "blueharbor"
        assert not await store.search_vector(query)
        assert (await store.get_cached_embedding(hash_text("blueharbor"))) == old
        client.change(model="east")
        assert await store.rebuild_embeddings() == {"memories": 2, "archived": 0, "chunks": 2}
        assert await store.backfill_embeddings(engine) == 3
        assert await store.backfill_chunk_embeddings(engine) == 2
        assert not await store.search_vector(old)
        assert (await store.search_vector(query))[0][0].content == "blueharbor"
        assert (await store.search_chunks_vector(query))[0]["path"] == "docs/blueharbor.md"
        assert await store.get_cached_embedding(hash_text("blueharbor")) == query
    finally:
        await store.close()


async def test_unlabelled_old_space_stays_readable_by_text_until_rebuild(tmp_path: Path, model) -> None:
    from agent.memory.recall_search import prepare_query

    engine, client = model
    path = str(tmp_path / "legacy.db")
    store = MemoryStore(path)
    try:
        fact = _fact("blueharbor")
        fact.embedding = [0., 1.]
        await store.add(fact)
    finally:
        await store.close()
    store = MemoryStore(path, embedder=engine)
    try:
        await store.add(_fact("jadecoil"))
        query = await engine.embed_query("blueharbor")
        assert not await store.search_vector(query)
        assert await store.search_fts("blueharbor")
        async def unused(_: Iterable[str]) -> None:
            pytest.fail("不可用的索引不应等待共享向量")

        hits = await store.search_unified("blueharbor", unused)
        assert [hit.snippet for hit in hits] == ["blueharbor"]
        assert (await store.get_health_status())["embedding_indexes"]["memory"]["state"] == "unverified"
        assert (await prepare_query(store, engine, "fresh question", []))[1] is None
        assert await store.backfill_embeddings(engine) == 0 and client.calls == 1
        assert (await store.rebuild_embeddings(only_if_blocked=True))["memories"] == 1
        assert await store.backfill_embeddings(engine) == 2
        with pytest.raises(ValueError):
            await store.rebuild_embeddings(only_if_blocked=True)
        assert (await prepare_query(store, engine, "fresh question", []))[1] is not None
    finally:
        await store.close()


@pytest.mark.parametrize("replace", ["model", "clear", "delete"])
async def test_unpublished_or_stale_batch_cannot_claim_space(tmp_path: Path, model, replace: str) -> None:
    engine, client = model
    store = MemoryStore(str(tmp_path / "race.db"), embedder=engine)
    client.hold.clear()
    try:
        mid = await store.add(_fact("blueharbor"))
        fill = asyncio.create_task(store.backfill_embeddings(engine))
        await asyncio.wait_for(client.started.wait(), 2)
        if replace == "model":
            client.change(model="east")
        elif replace == "clear":
            await store.rebuild_embeddings()
        else:
            await store.delete(mid)
        client.hold.set()
        assert await fill == 0
        assert (await store.get_health_status())["embedding_indexes"]["memory"]["state"] == "empty"
        client.change(model="east")
        await store.add(_fact("jadecoil"))
        assert await store.backfill_embeddings(engine) > 0
    finally:
        client.hold.set()
        await store.close()


async def test_conversations_share_model_identity_but_rebuild_their_own_volume(tmp_path: Path, model) -> None:
    engine, client = model
    path = str(tmp_path / "conversation.db")
    db = SqliteBackend(path, embedder=engine)
    try:
        for text in ("blueharbor", "jadecoil"):
            await db.append_conversation(scope_type="user", scope_id="qq:42", role="user", content=text)
        assert await db.backfill_conversation_embeddings(engine) == 2
    finally:
        await db.close()
    client.change(model="east")
    db = SqliteBackend(path, embedder=engine)
    try:
        query = await engine.embed_query("blueharbor")
        assert not await db.search_conversation_vector("user", "qq:42", query, skip_recent=0)
        assert (await db.conversation_embedding_status())["state"] == "incompatible"
        assert not db.can_search_vectors
        assert await db.clear_conversation_embeddings(only_if_blocked=True) == 2
        assert await db.backfill_conversation_embeddings(engine) == 2
        with pytest.raises(ValueError):
            await db.clear_conversation_embeddings(only_if_blocked=True)
        assert db.can_search_vectors
        hits = await db.search_conversation_vector("user", "qq:42", query, skip_recent=0)
        assert [hit["content"] for hit in hits] == ["blueharbor"]
    finally:
        await db.close()


async def test_rollback_restores_space_and_rejects_old_direct_input(tmp_path: Path, model) -> None:
    engine, client = model
    store = MemoryStore(str(tmp_path / "rollback.db"), embedder=engine)
    try:
        db = await store._get_db()
        old = _fact("blueharbor")
        old.embedding = await engine.embed_query(old.content)
        await db.execute("""CREATE TRIGGER abort_insert BEFORE INSERT ON memories
                            BEGIN SELECT RAISE(ABORT, 'cancelled'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="cancelled"):
            await store.add(old)
        assert (await store.get_health_status())["embedding_indexes"]["memory"]["state"] == "empty"
        assert not await db.execute_fetchall("SELECT * FROM embedding_space")
        await db.execute("DROP TRIGGER abort_insert")
        client.change(model="east")
        with pytest.raises(ValueError, match="不兼容"):
            await store.add(old)
        await store.add(_fact("blueharbor"))
        assert await store.backfill_embeddings(engine) == 1
        await db.execute("""CREATE TRIGGER abort_clear BEFORE UPDATE OF embedding_blob ON memories
                            BEGIN SELECT RAISE(ABORT, 'cancelled'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="cancelled"):
            await store.rebuild_embeddings()
        assert (await store.get_health_status())["embedding_indexes"]["memory"]["state"] == "ready"
        hits = await store.search_vector(await engine.embed_query("blueharbor"))
        assert [entry.content for entry, _ in hits] == ["blueharbor"]
    finally:
        await store.close()


async def test_skill_cache_tracks_actual_model_and_discards_late_shared_vectors(tmp_path: Path, model) -> None:
    engine, client = model
    client.change(embedding_dims=0)
    store = SkillStore(str(tmp_path / "skills"))
    path = str(tmp_path / "skills.db")
    for name in ("blueharbor", "jadecoil"):
        store.create(name, name, "content")
    first = SkillIndex(store, engine, db_path=path)
    assert await first.warm() == 2
    old = await engine.embed_query("blueharbor")
    client.change(name="renamed", api_key="rotated")
    restored = SkillIndex(store, engine, db_path=path)
    assert restored.embedding_stats()["embedded"] == 2
    assert restored.embedding_stats()["model"] == "renamed"
    assert await restored.warm() == 0
    client.change(model="east")
    matcher = SkillMatcher(store, engine)
    matcher.index = SkillIndex(store, engine, db_path=path)
    assert matcher.index.embedding_stats()["embedded"] == 0
    assert matcher.index.rebuild_pending
    assert await matcher.index.rebuild_all() == 2
    assert not await matcher.index.similar(vec=old)
    matches = await matcher.match(["blueharbor"], query_vec=old)
    assert [item.name for item, _ in matches] == ["blueharbor"]
    fresh = await engine.embed_query("blueharbor")
    assert (await matcher.match(["unrelated"], query_vec=fresh))[0][0].name == "blueharbor"
