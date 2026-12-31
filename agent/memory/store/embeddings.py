"""记忆、归档及文件向量的存储事务。模型计算在锁外，原件、缓存和投影在锁内复核。"""

from __future__ import annotations

import time
from typing import Protocol

from core.log import log

from ..memory_utils import pack_embedding
from .connection import MemoryConnectionManager, fetch_count

_PENDING_CHUNK = "embedding IS NULL AND path NOT IN (SELECT path FROM files WHERE stale=1)"


class BatchEmbedder(Protocol):
    async def embed_text(self, texts: list[str]) -> list[list[float]]: ...


class EmbeddingStore:
    def __init__(self, conn: MemoryConnectionManager) -> None:
        self._conn = conn

    async def fill(self, embedder: BatchEmbedder, batch_size: int, *, chunks: bool) -> int:
        """绑定实际写入的首批向量；并发修改、删除或已被填充的原件不覆盖。"""
        db = await self._conn.get_db()
        batch = self._conn.vectors.prepare(embedder)
        if batch is None:
            return 0
        if chunks:
            select = f"SELECT id, hash, text FROM chunks WHERE {_PENDING_CHUNK} LIMIT ?"
            update = f"UPDATE chunks SET embedding=? WHERE id=? AND hash=? AND {_PENDING_CHUNK}"
        else:
            select = "SELECT id, content FROM memories WHERE embedding_blob IS NULL LIMIT ?"
            update = "UPDATE memories SET embedding_blob=? WHERE id=? AND content=? AND embedding_blob IS NULL"
        async with self._conn.write_lock:
            rows = list(await db.execute_fetchall(select, (batch_size,)))
        if not rows:
            return 0
        vectors = await embedder.embed_text([row[-1] for row in rows])
        if len(vectors) != len(rows) or any(len(v) != len(vectors[0]) for v in vectors):
            return 0
        count, dims, now = 0, len(vectors[0]), time.time_ns()
        async with self._conn.tx(db):
            if not self._conn.vectors.writable(batch, dims):
                return 0
            for row, vector in zip(rows, vectors, strict=True):
                blob = pack_embedding(vector)
                updated = await db.execute(update, (blob, row[0], row[1]))
                if not updated.rowcount:
                    continue
                if chunks:
                    await self._conn.vec_upsert_chunk(db, str(row[0]), blob)
                    await db.execute(
                        "INSERT OR REPLACE INTO embedding_cache(hash, embedding, dims, updated_ns) VALUES(?,?,?,?)",
                        (row[1], blob, dims, now),
                    )
                else:
                    await self._conn.vec_upsert_memory(db, int(row[0]), blob)
                count += 1
            if count:
                await self._conn.vectors.bind(db, batch, dims)
        if count:
            log(f"Embedding 批量回填: {count} 条{'分块' if chunks else '记忆'}", "DEBUG", tag="思维")
        return count

    async def pending(self) -> dict[str, int]:
        async with self._conn.read_committed() as db:
            mem = await fetch_count(db, "SELECT COUNT(*) FROM memories WHERE embedding_blob IS NULL")
            chunks = await fetch_count(db, f"SELECT COUNT(*) FROM chunks WHERE {_PENDING_CHUNK}")
        return {"memories": mem, "chunks": chunks}

    async def reuse(self, revision: str) -> int:
        """复用已确认来源的旧向量，保留记忆、归档、分块、缓存及派生索引。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            return await self._conn.vectors.reuse(db, revision)

    async def clear(self, *, only_if_blocked: bool = False) -> dict[str, int]:
        """失效活跃与归档记忆、文档分块及缓存中的全部向量，供显式重建。

        后台 worker 只回填活跃记忆和分块；归档记忆恢复为活跃后再进入回填。
        """
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await self._conn.vectors.clear(db, only_if_blocked=only_if_blocked)
            mem = (await db.execute("UPDATE memories SET embedding_blob=NULL WHERE embedding_blob IS NOT NULL")).rowcount
            archived = (await db.execute(
                "UPDATE memories_archive SET embedding_blob=NULL WHERE embedding_blob IS NOT NULL"
            )).rowcount
            chunks = (await db.execute("UPDATE chunks SET embedding=NULL WHERE embedding IS NOT NULL")).rowcount
            await db.execute("DELETE FROM embedding_cache")
            await db.execute("DROP TABLE IF EXISTS memories_vec")
            await db.execute("DROP TABLE IF EXISTS chunks_vec")
            self._conn.vec_dims = None
        return {"memories": mem, "archived": archived, "chunks": chunks}
