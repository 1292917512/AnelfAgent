"""Embedding 后台 worker 与批量回填链路测试。"""

from __future__ import annotations

import asyncio
import time

import pytest

from agent.memory.embedding import (
    EmbeddingWorker,
    register_embedding_backlog,
    wake_embedding_worker,
)
from agent.memory.embedding.worker import attach_pending_backlogs, embedding_worker_port
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemoryType
from agent.memory.memory_utils import hash_text, unpack_embedding


class FakeEmbedder:
    """确定性 embedding  stub：embed_text 返回固定维度的单位向量。"""

    def __init__(self, dims: int = 4) -> None:
        self.dims = dims
        self.calls: list[list[str]] = []
        self._available = True
        self.max_batch_size = 0
        self.cooldown = 0.0

    @property
    def available(self) -> bool:
        return self._available

    async def embed_text(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [[1.0] + [0.0] * (self.dims - 1) for _ in texts]

    async def probe(self) -> bool:
        return self._available


def _entry(content: str) -> MemoryEntry:
    return MemoryEntry(
        memory_type=MemoryType.SEMANTIC,
        content=content,
        importance=0.5,
    )


async def _null_embedding_count(store: MemoryStore) -> int:
    db = await store._get_db()
    cursor = await db.execute(
        "SELECT COUNT(*) AS c FROM memories WHERE embedding_blob IS NULL"
    )
    row = await cursor.fetchone()
    return int(row["c"])


class TestBackfillEmbeddings:
    async def test_batch_backfill_memories(self, store: MemoryStore) -> None:
        for i in range(5):
            await store.add(_entry(f"记忆内容 {i}"))
        assert await _null_embedding_count(store) == 5

        embedder = FakeEmbedder()
        count = await store.backfill_embeddings(embedder, batch_size=32)

        assert count == 5
        assert await _null_embedding_count(store) == 0
        # 批量：5 条文本一次 API 调用完成
        assert len(embedder.calls) == 1
        assert len(embedder.calls[0]) == 5

    async def test_batch_size_respected(self, store: MemoryStore) -> None:
        for i in range(5):
            await store.add(_entry(f"记忆内容 {i}"))

        embedder = FakeEmbedder()
        count = await store.backfill_embeddings(embedder, batch_size=2)

        assert count == 2
        assert await _null_embedding_count(store) == 3

    async def test_empty_backfill_no_api_call(self, store: MemoryStore) -> None:
        embedder = FakeEmbedder()
        count = await store.backfill_embeddings(embedder, batch_size=32)
        assert count == 0
        assert embedder.calls == []

    async def test_embed_failure_keeps_backlog(self, store: MemoryStore) -> None:
        await store.add(_entry("待回填"))

        class FailEmbedder(FakeEmbedder):
            async def embed_text(self, texts: list[str]) -> list[list[float]]:
                return []

        count = await store.backfill_embeddings(FailEmbedder(), batch_size=32)
        assert count == 0
        assert await _null_embedding_count(store) == 1


class TestBackfillChunkEmbeddings:
    async def _insert_chunks(self, store: MemoryStore, n: int) -> None:
        now_ns = int(time.time() * 1e9)
        chunks = [
            {
                "id": f"doc.md:{i * 10}-{i * 10 + 9}",
                "path": "doc.md",
                "start_line": i * 10,
                "end_line": i * 10 + 9,
                "hash": hash_text(f"段落 {i}"),
                "text": f"段落 {i}",
                "embedding": None,
                "updated_ns": now_ns,
            }
            for i in range(n)
        ]
        await store.upsert_chunks(chunks)

    async def test_batch_backfill_chunks_and_cache(self, store: MemoryStore) -> None:
        await self._insert_chunks(store, 3)

        embedder = FakeEmbedder()
        count = await store.backfill_chunk_embeddings(embedder, batch_size=32)

        assert count == 3
        assert len(embedder.calls) == 1
        # chunk 向量已落库且写入缓存（下次同 hash 直接命中）
        db = await store._get_db()
        cursor = await db.execute("SELECT COUNT(*) AS c FROM chunks WHERE embedding IS NULL")
        assert int((await cursor.fetchone())["c"]) == 0
        cached = await store.get_cached_embedding(hash_text("段落 0"))
        assert cached is not None

    async def test_second_run_noop(self, store: MemoryStore) -> None:
        await self._insert_chunks(store, 2)
        embedder = FakeEmbedder()
        await store.backfill_chunk_embeddings(embedder, batch_size=32)
        assert await store.backfill_chunk_embeddings(embedder, batch_size=32) == 0
        assert len(embedder.calls) == 1


@pytest.mark.parametrize("kind", ["memory", "chunk"])
@pytest.mark.parametrize("change", ["rewrite", "delete", "filled"])
async def test_backfill_does_not_publish_obsolete_results(store: MemoryStore, kind: str, change: str) -> None:
    original, replacement = "旧版证据", "当前证据"
    fresh_vec = [0.0, 1.0, 0.0, 0.0]
    entry = _entry(original)
    chunk = {
        "id": "note.md:1-1", "path": "note.md", "start_line": 1, "end_line": 1,
        "hash": hash_text(original), "text": original, "updated_ns": time.time_ns(),
    }
    if kind == "memory":
        entry.id = await store.add(entry)
    else:
        await store.upsert_chunks([chunk])

    class EditingEmbedder(FakeEmbedder):
        async def embed_text(self, texts: list[str]) -> list[list[float]]:
            if kind == "memory":
                if change == "delete":
                    await store.delete(entry.id)
                else:
                    entry.content = replacement if change == "rewrite" else original
                    entry.embedding = None
                    await store.update(
                        entry,
                        clear_embedding=change == "rewrite",
                        new_embedding=fresh_vec if change == "filled" else None,
                    )
            elif change == "delete":
                await store.delete_chunks_by_path("note.md")
            else:
                text = replacement if change == "rewrite" else original
                from agent.memory.memory_utils import pack_embedding
                await store.upsert_chunks([{
                    **chunk, "hash": hash_text(text), "text": text,
                    "embedding": pack_embedding(fresh_vec) if change == "filled" else None,
                }])
            return await super().embed_text(texts)

    fill = store.backfill_embeddings if kind == "memory" else store.backfill_chunk_embeddings
    assert await fill(EditingEmbedder()) == 0
    db = await store._get_db()
    if kind == "memory":
        result = await store.get(entry.id)
        assert (result is None) == (change == "delete")
        if result is not None:
            assert result.embedding == (fresh_vec if change == "filled" else None)
            assert result.content == (replacement if change == "rewrite" else original)
    else:
        cursor = await db.execute("SELECT text, embedding FROM chunks WHERE id=?", (chunk["id"],))
        row = await cursor.fetchone()
        assert (row is None) == (change == "delete")
        if row is not None:
            assert row["text"] == (replacement if change == "rewrite" else original)
            assert (unpack_embedding(row["embedding"]) if row["embedding"] else None) == (
                fresh_vec if change == "filled" else None
            )
        assert await store.get_cached_embedding(hash_text(original)) is None


async def test_embedding_cache_batches_deduplicated_hashes(store: MemoryStore) -> None:
    db = await store._get_db()
    await store.put_cached_embedding("first", [1.0, 0.0])
    await store.put_cached_embedding("last", [0.0, 1.0])
    statements: list[str] = []
    await db.set_trace_callback(statements.append)
    try:
        hashes = ["first", *[f"missing-{i}" for i in range(1000)], "last", "first"]
        found = await store.get_cached_embeddings(hashes)
        assert found == {"first": [1.0, 0.0], "last": [0.0, 1.0]}
        queries = [q for q in statements if q.startswith("SELECT hash, embedding FROM embedding_cache")]
        assert len(queries) == 3
        statements.clear()
        assert await store.get_cached_embeddings([]) == {}
        assert statements == []
    finally:
        await db.set_trace_callback(None)


class TestPurgeArchivedMemories:
    async def _archive(self, store: MemoryStore, entry_id: int, archived_days_ago: float) -> None:
        db = await store._get_db()
        archived_ns = int((time.time() - archived_days_ago * 86400) * 1e9)
        await db.execute(
            "UPDATE memories_archive SET archived_at_ns=? WHERE id=?",
            (archived_ns, entry_id),
        )
        await db.commit()

    async def test_purge_only_expired(self, store: MemoryStore) -> None:
        old_id = await store.add(_entry("远古记忆"))
        new_id = await store.add(_entry("近期记忆"))
        db = await store._get_db()
        for mid in (old_id, new_id):
            entry = await store.get(mid)
            assert entry is not None
            async with store._tx(db):
                await store._archive_entry(db, entry, "test")
        await self._archive(store, old_id, archived_days_ago=120)
        await self._archive(store, new_id, archived_days_ago=10)

        deleted = await store.purge_archived_memories(older_than_days=90)

        assert deleted == 1
        archived = await store.list_archived()
        assert [a["id"] for a in archived] == [new_id]

    async def test_retention_zero_disabled(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("归档记忆"))
        entry = await store.get(mid)
        assert entry is not None
        db = await store._get_db()
        async with store._tx(db):
            await store._archive_entry(db, entry, "test")
        await self._archive(store, mid, archived_days_ago=365)

        assert await store.purge_archived_memories(older_than_days=0) == 0
        assert len(await store.list_archived()) == 1


class TestEmbeddingWorker:
    async def test_registration_during_drain_is_processed_without_poll_delay(self, store) -> None:
        from unittest.mock import AsyncMock

        worker = EmbeddingWorker(store, FakeEmbedder())
        completed = asyncio.Event()

        async def first(_embedder, _batch_size):
            worker._backlogs.pop("first")
            worker.register_backlog("late", late)
            return 0

        async def late(_embedder, _batch_size):
            completed.set()
            return 0

        worker._backlogs = {"first": AsyncMock(side_effect=first)}
        await worker.start()
        try:
            await asyncio.wait_for(completed.wait(), 2)
        finally:
            await worker.close()

    async def test_batch_size_aligns_to_client_max_batch(self, store: MemoryStore) -> None:
        """客户端声明单批上限时，worker 批次对齐上限（一批 = 一次 API 调用）。"""
        embedder = FakeEmbedder()
        embedder.max_batch_size = 20
        worker = EmbeddingWorker(store, embedder)  # type: ignore[arg-type]
        assert worker._batch_size == 20
        embedder.max_batch_size = 0  # 未声明上限：跟随配置默认
        assert worker._batch_size == 32

    async def test_drain_once_backfills_memories_and_chunks(self, store: MemoryStore) -> None:
        await store.add(_entry("worker 回填记忆"))
        now_ns = int(time.time() * 1e9)
        await store.upsert_chunks([{
            "id": "w.md:1-5", "path": "w.md", "start_line": 1, "end_line": 5,
            "hash": hash_text("worker chunk"), "text": "worker chunk",
            "embedding": None, "updated_ns": now_ns,
        }])

        embedder = FakeEmbedder()
        worker = EmbeddingWorker(store, embedder)  # type: ignore[arg-type]
        processed = await worker._drain_once()

        # memories 1 + chunks 1（对话回填在测试环境无 runtime，自动跳过）
        assert processed == 2
        assert await _null_embedding_count(store) == 0

    async def test_worker_loop_processes_on_wake(self, store: MemoryStore) -> None:
        embedder = FakeEmbedder()
        worker = EmbeddingWorker(store, embedder)  # type: ignore[arg-type]
        embedding_worker_port.set(worker)
        await worker.start()
        try:
            await store.add(_entry("唤醒后回填"))
            wake_embedding_worker()
            for _ in range(50):
                if await _null_embedding_count(store) == 0:
                    break
                await asyncio.sleep(0.05)
            assert await _null_embedding_count(store) == 0
        finally:
            await worker.close()
            embedding_worker_port.unbind()

    async def test_worker_backoff_when_embedder_unavailable(self, store: MemoryStore) -> None:
        embedder = FakeEmbedder()
        embedder._available = False
        worker = EmbeddingWorker(store, embedder)  # type: ignore[arg-type]
        await worker.start()
        await asyncio.sleep(0.1)
        assert worker._backoff_seconds >= 2.0
        await worker.close()
        assert worker._task is None

    async def test_close_without_start(self, store: MemoryStore) -> None:
        worker = EmbeddingWorker(store, FakeEmbedder())  # type: ignore[arg-type]
        await worker.close()

    async def test_external_backlog_registration(self, store: MemoryStore) -> None:
        """外部注册的 backlog 参与 drain；单个 handler 失败被隔离，不影响其他。"""
        await store.add(_entry("注册式回填"))

        calls: list[int] = []

        async def good_handler(embedder, batch_size: int) -> int:
            calls.append(batch_size)
            return 5

        async def bad_handler(embedder, batch_size: int) -> int:
            raise RuntimeError("boom")

        worker = EmbeddingWorker(store, FakeEmbedder())  # type: ignore[arg-type]
        worker.register_backlog("external_good", good_handler)
        worker.register_backlog("external_bad", bad_handler)

        processed = await worker._drain_once()

        # memories 1 + external 5；坏 handler 异常被吞（DEBUG 日志）
        assert processed == 6
        assert calls == [worker._batch_size]
        assert await _null_embedding_count(store) == 0

    async def test_pending_backlog_flushed_on_worker_set(self, store: MemoryStore) -> None:
        """worker 未施绑时注册的 backlog 挂起，端口施绑 + attach 后自动挂载且只挂一次。"""
        async def handler(embedder, batch_size: int) -> int:
            return 0

        register_embedding_backlog("pending_test", handler)
        try:
            worker = EmbeddingWorker(store, FakeEmbedder())  # type: ignore[arg-type]
            embedding_worker_port.set(worker)
            attach_pending_backlogs(worker)
            assert "pending_test" in worker._backlogs

            # 挂起表已清空：后续新 worker 不再重复挂载
            worker2 = EmbeddingWorker(store, FakeEmbedder())  # type: ignore[arg-type]
            embedding_worker_port.set(worker2)
            attach_pending_backlogs(worker2)
            assert "pending_test" not in worker2._backlogs
        finally:
            embedding_worker_port.unbind()
