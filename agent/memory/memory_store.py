"""MemoryStore：基于 SQLite FTS5 + Embedding 的统一记忆存储（门面）。

支持混合评分管线：语义评分 (Vector + FTS + TagMatch) × 衰减评分 (Recency + Frequency + Importance)。
新增文件索引体系：memory.md + memory/*.md 分块索引，双轨统一搜索。

本类为组合门面：连接/schema/vec 索引由 store.connection.MemoryConnectionManager 承担，
cognee 投影队列、文件/chunks 索引、工具错误追踪、搜索管线分别委托
store.cognee_queue / store.file_index / store.tool_errors / store.search 子模块；
新增管理查询能力通过显式选项开启，默认保持活跃库语义。
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional

import aiosqlite

from core.entity import BaseEntity, EntityType
from core.log import log

from .event_time import matches_event_day
from .graph.claims import PermanentClaimReview
from .memory_types import GOAL_SOURCE, MemoryEntry, MemorySearchResult, MemoryType
from .memory_utils import cosine_similarity, pack_embedding
from .note_references import NoteCitation
from .store._shared import (
    MEM_COLUMNS as _MEM_COLUMNS,
)
from .store._shared import (
    MEM_COLUMNS_NO_EMB as _MEM_COLUMNS_NO_EMB,
)
from .store._shared import (
    compute_effective_score as _compute_effective_score,
)
from .store._shared import (
    entry_projection_payload,
    memory_query_source,
    merged_redirect_target,
    parse_metadata_json,
    row_to_entry,
    tombstone_disclosure,
)
from .store._shared import (
    get_memory_config_value as _get_memory_config_value,
)
from .store.cognee_queue import ENTRY_KIND_MEMORY, CogneeSyncQueue
from .store.connection import MemoryConnectionManager, fetch_count
from .store.file_index import FileIndexStore
from .store.projection_state import ProjectionStateStore
from .store.reference_index import ReferenceIndex
from .store.search import SearchEngine
from .store.tag_intel import ENTITY_PREFIXES
from .store.tool_errors import ToolErrorTracker
from .tag_query import TagQuery


def default_memory_db_path() -> str:
    """派生记忆库默认路径：主库 stem + "_memory"（历史布局）。"""

    from core.storage_volume import main_sqlite_path

    main = Path(main_sqlite_path())
    return str(main.with_name(f"{main.stem}_memory{main.suffix or '.sqlite3'}"))


def _register_volume() -> None:
    from core.storage_volume import VolumeDescriptor, VolumeKind, register_volume

    register_volume(
        VolumeDescriptor(
            volume_id="memory",
            name="长期记忆库",
            description="长期记忆 / 归档 / 文档索引 / 向量 / Cognee 同步队列",
            kind=VolumeKind.SQLITE,
            default_path=default_memory_db_path,
        )
    )


_register_volume()

# 墓碑 gist 截断长度：梗概只需支撑关键词匹配与"曾知道什么"的提示，不保留全文
_TOMBSTONE_GIST_CHARS = 200


class MemoryStore(BaseEntity):
    """SQLite 记忆存储，支持 FTS5 全文检索、向量相似度搜索和标签索引。"""

    _entity_type = EntityType.DATABASE
    _entity_description = "记忆存储 — 基于 SQLite FTS5 + Embedding 的统一记忆系统"
    _entity_meta = {
        "backend": "sqlite",
        "domains": ["memories", "file_index", "graph", "cognee_queue"],
    }

    def __init__(self, db_path: Optional[str] = None, *, notes_root: Path | None = None) -> None:
        from core.storage_volume import get_volume_registry

        from .graph import GraphStore

        self._db_path = db_path or get_volume_registry().resolve_path("memory")
        get_volume_registry().mark_active("memory", self._db_path)
        self._conn = MemoryConnectionManager(self._db_path)
        self._cognee = CogneeSyncQueue(self._conn)
        # 独立数据库快照可离线检索；运行实例核对自己配置的便签原件。
        if notes_root is None and db_path is None:
            from .notes import get_memory_dir
            notes_root = get_memory_dir()
        self.notes_root = notes_root.resolve() if notes_root is not None else None
        self.references = ReferenceIndex(self._conn)
        self._files = FileIndexStore(self._conn, self.notes_root)
        self._tool_errors = ToolErrorTracker(self._conn)
        self._search = SearchEngine(self._conn, self._files)
        self.graph = GraphStore(self._conn, self._cognee)
        self.projection_state = ProjectionStateStore(self._conn, self._cognee, self.graph)
        super().__init__()

    # ------------------------------------------------------------------
    # 连接管理（委托 MemoryConnectionManager，保持原有私有属性可访问）
    # ------------------------------------------------------------------

    @property
    def _db(self) -> Optional[aiosqlite.Connection]:
        return self._conn.db

    @property
    def _db_connect_lock(self) -> asyncio.Lock:
        return self._conn.connect_lock

    @property
    def _initialized(self) -> bool:
        return self._conn.initialized

    @property
    def _fts_available(self) -> bool:
        return self._conn.fts_available

    @property
    def _chunks_fts_available(self) -> bool:
        return self._conn.chunks_fts_available

    @property
    def _vec_available(self) -> bool:
        return self._conn.vec_available

    @_vec_available.setter
    def _vec_available(self, value: bool) -> None:
        self._conn.vec_available = value

    @property
    def _vec_dims(self) -> Optional[int]:
        return self._conn.vec_dims

    @_vec_dims.setter
    def _vec_dims(self, value: Optional[int]) -> None:
        self._conn.vec_dims = value

    @property
    def _cognee_projection_enabled(self) -> bool:
        return self._cognee.enabled

    def set_cognee_projection_enabled(self, enabled: bool) -> None:
        """启用或禁用 Cognee 持久化投影队列。"""
        self._cognee.set_enabled(enabled)

    def _tx(self, db: aiosqlite.Connection) -> AbstractAsyncContextManager[None]:
        """事务模板：复合写全部成功才 commit，任一异常 rollback（见 connection.tx）。"""
        return self._conn.tx(db)

    async def _get_db(self) -> aiosqlite.Connection:
        return await self._conn.get_db()

    async def close(self) -> None:
        # 与 _get_db 的健康检查/重建共用同一把锁，避免关闭途中被其他协程复用
        await self._conn.close()

    # ------------------------------------------------------------------
    # Embedding 回填
    # ------------------------------------------------------------------

    async def backfill_embeddings(self, embedder: Any, batch_size: int = 32) -> int:
        """批量回填仍缺向量且内容未变的记忆，忽略请求期间的改写或删除。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, content FROM memories WHERE embedding_blob IS NULL LIMIT ?",
            (batch_size,),
        )
        rows = list(await cursor.fetchall())
        if not rows:
            return 0

        vecs = await embedder.embed_text([row["content"] for row in rows])
        if len(vecs) != len(rows):
            return 0

        count = 0
        # 多步写（UPDATE + vec 投影）走 tx 模板：持写锁串行化，
        # 任一异常整体回滚，避免与其他协程的写事务互相连坐
        async with self._conn.tx(db):
            for row, vec in zip(rows, vecs, strict=False):
                if not vec:
                    continue
                blob = pack_embedding(vec)
                updated = await db.execute(
                    "UPDATE memories SET embedding_blob=? WHERE id=? AND content=? AND embedding_blob IS NULL",
                    (blob, row["id"], row["content"]),
                )
                if not updated.rowcount:
                    continue
                await self._conn.vec_upsert_memory(db, int(row["id"]), blob)
                count += 1
        if count:
            log(f"Embedding 批量回填: {count} 条记忆", "DEBUG", tag="思维")
        return count

    async def backfill_chunk_embeddings(self, embedder: Any, batch_size: int = 32) -> int:
        """批量回填内容哈希仍匹配的分块，成功写入时同步向量索引与缓存。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, hash, text FROM chunks WHERE embedding IS NULL LIMIT ?",
            (batch_size,),
        )
        rows = list(await cursor.fetchall())
        if not rows:
            return 0

        vecs = await embedder.embed_text([row["text"] for row in rows])
        if len(vecs) != len(rows):
            return 0

        now_ns = int(time.time() * 1e9)
        count = 0
        # 多步写（UPDATE + vec 投影 + 缓存）走 tx 模板（同 backfill_embeddings）
        async with self._conn.tx(db):
            for row, vec in zip(rows, vecs, strict=False):
                if not vec:
                    continue
                blob = pack_embedding(vec)
                updated = await db.execute(
                    "UPDATE chunks SET embedding=? WHERE id=? AND hash=? AND embedding IS NULL",
                    (blob, row["id"], row["hash"]),
                )
                if not updated.rowcount:
                    continue
                await self._conn.vec_upsert_chunk(db, str(row["id"]), blob)
                await db.execute(
                    "INSERT OR REPLACE INTO embedding_cache(hash, embedding, dims, updated_ns) VALUES(?,?,?,?)",
                    (row["hash"], blob, len(vec), now_ns),
                )
                count += 1
        if count:
            log(f"Embedding 批量回填: {count} 条 chunk", "DEBUG", tag="思维")
        return count

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def add(self, entry: MemoryEntry, *, actor: str = "") -> int:
        """添加一条记忆，返回 id。

        migrated=1：新记忆诞生于现行体系，无需参与旧版 MD 转储迁移
        （migrated=0 仅标识需要导出到便签的历史遗留行）。
        """
        db = await self._get_db()
        async with self._tx(db):
            row_id = await self._insert_entry(db, entry, actor)
        log(f"📝 记忆写入 [{entry.memory_type.value}] id={row_id}", tag="思维")
        return row_id

    async def _insert_entry(self, db: aiosqlite.Connection, entry: MemoryEntry, actor: str) -> int:
        """在调用方持有的事务中同时提交正文、索引、审计与投影。"""
        ts_ns = int(entry.timestamp * 1e9) if entry.timestamp else int(time.time() * 1e9)
        blob = pack_embedding(entry.embedding) if entry.embedding else None
        tags_json = json.dumps(entry.tags, ensure_ascii=False)
        cursor = await db.execute(
            "INSERT INTO memories"
            "(type, content, source, importance, ts_ns, metadata_json, embedding_blob, tags_json, access_count, last_accessed_ns, migrated) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,1)",
            (
                entry.memory_type.value,
                entry.content,
                entry.source,
                entry.importance,
                ts_ns,
                json.dumps(entry.metadata, ensure_ascii=False),
                blob,
                tags_json,
                entry.access_count,
                int(entry.last_accessed * 1e9),
            ),
        )
        row_id = cursor.lastrowid or 0
        await self._conn.vec_upsert_memory(db, row_id, blob)
        await self._conn.fts_upsert_memory(db, row_id, entry.content)
        await self._record_audit(db, row_id, "add", entry.content[:80], actor=actor)
        await self._cognee.enqueue_sync(
            db,
            row_id,
            "upsert",
            entry_projection_payload(entry, row_id),
        )
        return row_id

    @staticmethod
    async def _matching_permanent(db: aiosqlite.Connection, tags: list[str]) -> MemoryEntry | None:
        from .hub import HUB_SKELETON, HUB_TAG

        if not tags:
            return None
        predicate = " AND ".join("EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value=?)" for _ in tags)
        # 同一目录存在多份旧 hub 时保留原 ID，优先呈现有人维护过的正文。
        order = "(content=?) ASC, " if HUB_TAG in tags else ""
        params = [*tags, HUB_SKELETON] if HUB_TAG in tags else [*tags, HUB_TAG]
        if HUB_TAG not in tags:
            predicate += " AND NOT EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value=?)"
        row = await (await db.execute(
            f"SELECT {_MEM_COLUMNS} FROM memories WHERE type='permanent' AND importance>0 AND {predicate} "
            f"ORDER BY {order}ts_ns DESC, id DESC LIMIT 1", params,
        )).fetchone()
        return row_to_entry(row) if row else None

    async def find_permanent(self, tags: list[str]) -> MemoryEntry | None:
        return await self._matching_permanent(await self._get_db(), tags)

    async def review_permanent_claim(self, content: str) -> PermanentClaimReview:
        """在写锁外评估 Agent 拟置顶的正文，写入者持审阅结果提交。"""
        return await PermanentClaimReview.prepare(await self._get_db(), content)

    async def get_or_add_permanent(
        self, entry: MemoryEntry, tags: list[str], *, actor: str,
        claim_review: PermanentClaimReview | None = None,
    ) -> tuple[MemoryEntry, bool]:
        """在同一写事务中选定永久条目或创建它，已有条目交由调用方按版本编辑。"""
        if entry.memory_type != MemoryType.PERMANENT:
            raise ValueError("需要永久记忆")
        db = await self._get_db()
        async with self._tx(db):
            await db.execute("BEGIN IMMEDIATE")
            existing = await self._matching_permanent(db, tags)
            if existing is not None:
                return existing, False
            if claim_review is not None:
                await claim_review.validate(db, entry.content)
            entry.id = await self._insert_entry(db, entry, actor)
        return entry, True

    async def get(self, memory_id: int) -> Optional[MemoryEntry]:
        db = await self._get_db()
        async with self._conn.write_lock:
            return await self._fetch_entry(db, memory_id)

    @staticmethod
    async def _fetch_entry(db: aiosqlite.Connection, memory_id: int, *, with_embedding: bool = True) -> Optional[MemoryEntry]:
        """复用当前连接读取单条记忆，按调用方需要选择是否加载向量。"""
        columns = _MEM_COLUMNS if with_embedding else _MEM_COLUMNS_NO_EMB
        cursor = await db.execute(f"SELECT {columns} FROM memories WHERE id=?", (memory_id,))
        row = await cursor.fetchone()
        if not row:
            return None
        return row_to_entry(row, with_embedding=with_embedding)

    async def update_importance(self, memory_id: int, importance: float) -> None:
        db = await self._get_db()
        async with self._tx(db):
            await db.execute("UPDATE memories SET importance=? WHERE id=?", (importance, memory_id))
            entry = await self._fetch_entry(db, memory_id)
            if entry:
                await self._cognee.enqueue_sync(
                    db,
                    memory_id,
                    "upsert",
                    entry_projection_payload(entry, memory_id),
                )

    @asynccontextmanager
    async def guard_version(self, memory_id: int, version: int) -> AsyncIterator[None]:
        """短暂锁定晋升来源版本；锁内只允许提交主库，不可回写本记忆库。"""
        db = await self._get_db()
        async with self._tx(db):
            cursor = await db.execute("SELECT version FROM memories WHERE id=?", (memory_id,))
            row = await cursor.fetchone()
            if row is None or int(row[0]) != version:
                raise ValueError("反思来源已变化，不能提交过时的晋升决策")
            yield

    async def update(
        self,
        entry: MemoryEntry,
        *,
        clear_embedding: bool = False,
        actor: str = "",
        expected_version: Optional[int] = None,
        new_embedding: Optional[list[float]] = None,
        claim_review: PermanentClaimReview | None = None,
    ) -> bool:
        """原地更新记忆，并保证正文、权威向量与派生索引一致。

        ``entry.embedding`` 是读取快照，不代表调用方要写入新向量；只有
        ``new_embedding`` 可显式替换向量。正文变化时默认失效旧向量并唤醒后台
        回填。``expected_version`` 用于让基于旧快照的语义决策安全失效。
        """
        if not entry.id:
            return False
        if clear_embedding and new_embedding is not None:
            raise ValueError("clear_embedding 与 new_embedding 不能同时指定")
        if new_embedding is not None and not new_embedding:
            raise ValueError("new_embedding 不能为空向量")

        db = await self._get_db()
        embedding_touched = False
        embedding_cleared = False
        old_version = 0
        async with self._tx(db):
            if claim_review is not None:
                await db.execute("BEGIN IMMEDIATE")
                await claim_review.validate(db, entry.content)
            old_cursor = await db.execute(
                "SELECT content, version, importance, metadata_json, tags_json FROM memories WHERE id=?",
                (entry.id,),
            )
            old_row = await old_cursor.fetchone()
            if old_row is None:
                return False
            old_version = int(old_row["version"] or 1)
            if expected_version is not None and old_version != expected_version:
                return False

            content_changed = str(old_row["content"]) != entry.content
            if (not content_changed and not clear_embedding and new_embedding is None
                    and float(old_row["importance"]) == entry.importance
                    and json.loads(old_row["metadata_json"] or "{}") == entry.metadata
                    and json.loads(old_row["tags_json"] or "[]") == entry.tags):
                entry.version = old_version
                return True
            set_clause = "content=?, importance=?, metadata_json=?, tags_json=?, version=version+1"
            params: list[Any] = [
                entry.content,
                entry.importance,
                json.dumps(entry.metadata, ensure_ascii=False),
                json.dumps(entry.tags, ensure_ascii=False),
            ]
            blob: Optional[bytes] = None
            if new_embedding is not None:
                blob = pack_embedding(new_embedding)
                set_clause += ", embedding_blob=?"
                params.append(blob)
                embedding_touched = True
            elif content_changed or clear_embedding:
                set_clause += ", embedding_blob=NULL"
                embedding_touched = True
                embedding_cleared = True

            params.extend((entry.id, old_version))
            cursor = await db.execute(
                f"UPDATE memories SET {set_clause} WHERE id=? AND version=?",
                params,
            )
            if (cursor.rowcount or 0) == 0:
                return False
            if embedding_touched:
                await self._conn.vec_upsert_memory(db, entry.id, blob)
            if content_changed:
                await self._conn.fts_upsert_memory(db, entry.id, entry.content)
            await self._record_audit(
                db,
                entry.id,
                "update",
                str(old_row["content"])[:120],
                actor=actor,
                data={
                    "version": old_version + 1,
                    "content_changed": content_changed,
                    "status_before": json.loads(old_row["metadata_json"] or "{}").get("lifecycle", {}).get("status", ""),
                    "status_after": entry.metadata.get("lifecycle", {}).get("status", ""),
                    "reason": entry.metadata.get("lifecycle", {}).get("reason", ""),
                    "error": entry.metadata.get("lifecycle", {}).get("error", ""),
                    "operation_id": entry.metadata.get("lifecycle", {}).get("operation_id", ""),
                },
            )
            await self._cognee.enqueue_sync(
                db,
                entry.id,
                "upsert",
                entry_projection_payload(entry, entry.id),
                previous_version=old_version,
            )

        entry.version = old_version + 1
        if new_embedding is not None:
            entry.embedding = list(new_embedding)
        elif embedding_cleared:
            entry.embedding = None
        if embedding_cleared:
            from .embedding import wake_embedding_worker

            wake_embedding_worker()
        log(f"📝 记忆更新 [{entry.memory_type.value}] id={entry.id}", tag="思维")
        return True

    async def delete(
        self, memory_id: int, *, actor: str = "", detail: str = "",
        audit_data: dict[str, Any] | None = None, expected_version: int | None = None,
    ) -> bool:
        db = await self._get_db()
        async with self._tx(db):
            predicate = "id=?" + (" AND version=?" if expected_version is not None else "")
            params = (memory_id, expected_version) if expected_version is not None else (memory_id,)
            cursor = await db.execute(f"DELETE FROM memories WHERE {predicate}", params)
            if (cursor.rowcount or 0) > 0:
                await self._conn.vec_delete_memories(db, [memory_id])
                await self._conn.fts_delete_memories(db, [memory_id])
                await self._record_audit(
                    db, memory_id, "delete", detail, actor=actor, data=audit_data, required=audit_data is not None,
                )
                await self._cognee.enqueue_sync(db, memory_id, "delete")
        return (cursor.rowcount or 0) > 0

    async def archive_memory(
        self, memory_id: int, reason: str = "manual_forget", *, actor: str = "", expected_version: int | None = None,
    ) -> bool:
        """软归档当前版本；记忆治理仍需满足活动目标保护条件。"""
        db = await self._get_db()
        async with self._tx(db):
            entry = await self._fetch_entry(db, memory_id)
            if entry is None or (expected_version is not None and entry.version != expected_version):
                return False
            return await self._move_to_archive(db, entry, reason, actor=actor)

    async def archive_revision(
        self, revision: MemoryEntry, reason: str, *, actor: str, audit_data: dict[str, Any],
    ) -> MemoryEntry | None:
        """原子归档最终修订和审计，返回已提交的快照；版本冲突及受保护条目返回 None。"""
        if revision.id is None:
            return None
        db = await self._get_db()
        async with self._tx(db):
            current = await self._fetch_entry(db, revision.id)
            if current is None or current.version != revision.version:
                return None
            final = current.model_copy(update={
                "content": revision.content, "metadata": revision.metadata, "importance": revision.importance,
                "tags": revision.tags, "embedding": None, "version": current.version + 1,
            })
            if not await self._move_to_archive(db, final, reason, actor=actor, audit_data=audit_data):
                return None
        return final

    async def clear(
        self,
        memory_type: Optional[MemoryType] = None,
        include_permanent: bool = False,
    ) -> int:
        """清除记忆。默认跳过 permanent 类型。"""
        db = await self._get_db()
        sql = "DELETE FROM memories"
        params: tuple[str, ...] = ()
        if memory_type:
            sql += " WHERE type=?"
            params = (memory_type.value,)
        elif not include_permanent:
            sql += " WHERE type != ?"
            params = (MemoryType.PERMANENT.value,)
        async with self._tx(db):
            cursor = await db.execute(f"{sql} RETURNING id", params)
            ids = [int(row[0]) for row in await cursor.fetchall()]
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                await self._conn.vec_delete_memories(db, batch)
                await self._conn.fts_delete_memories(db, batch)
            for memory_id in ids:
                await self._record_audit(db, memory_id, "delete", actor="clear", required=True)
                await self._cognee.enqueue_sync(db, memory_id, "delete")
        return len(ids)

    # ------------------------------------------------------------------
    # 审计（事件流只追加：谁改了哪条、何时、因何）
    # ------------------------------------------------------------------

    @staticmethod
    async def _record_audit(
        db: aiosqlite.Connection,
        memory_id: int,
        action: str,
        detail: str = "",
        *,
        actor: str = "",
        data: dict[str, Any] | None = None,
        required: bool = False,
    ) -> None:
        """追加记忆审计；默认失败不阻塞，required 用于必须留痕的事务。

        actor 标识触发子系统（tool:*/auto_capture/consolidator/web 等），
        任何变更可回答"谁改的"；detail 语义随 action：add=新内容摘要、
        update=被替换的旧内容摘要、archive/merge=原因或去向。
        """
        try:
            await db.execute(
                "INSERT INTO memory_audit(memory_id, action, detail, actor, ts_ns, data_json) VALUES(?,?,?,?,?,?)",
                (memory_id, action, detail[:200], actor[:40], int(time.time() * 1e9), json.dumps(data or {}, ensure_ascii=False)),
            )
        except Exception as exc:
            if required:
                raise
            log(f"记忆审计写入失败: {exc}", "DEBUG")

    async def get_audit_summary(self, hours: float = 24.0) -> Dict[str, int]:
        """近 N 小时的审计事件统计（按动作分类计数）。"""
        db = await self._get_db()
        cutoff = int((time.time() - hours * 3600) * 1e9)
        cursor = await db.execute(
            "SELECT action, COUNT(*) AS c FROM memory_audit WHERE ts_ns > ? GROUP BY action",
            (cutoff,),
        )
        return {str(r["action"]): int(r["c"]) for r in await cursor.fetchall()}

    async def list_audit(self, memory_id: int = 0, limit: int = 50, *, before_id: int = 0, goal_id: str = "") -> list[Dict[str, Any]]:
        """查询审计事件（memory_id=0 时返回全局最近事件）。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, memory_id, action, detail, actor, ts_ns, data_json FROM memory_audit "
            "WHERE (?=0 OR memory_id=?) AND (?=0 OR id<?) "
            "AND (?='' OR (action='delete' AND json_extract(data_json, '$.goal_id')=?)) ORDER BY id DESC LIMIT ?",
            (memory_id, memory_id, before_id, before_id, goal_id, goal_id, limit),
        )
        return [
            {
                "id": r["id"],
                "memory_id": r["memory_id"],
                "action": r["action"],
                "detail": r["detail"],
                "actor": r["actor"] if "actor" in r.keys() else "",
                "timestamp": r["ts_ns"] / 1e9,
                "data": json.loads(r["data_json"] or "{}"),
            }
            for r in await cursor.fetchall()
        ]

    # ------------------------------------------------------------------
    # Cognee 投影队列（委托 CogneeSyncQueue）
    # ------------------------------------------------------------------

    async def claim_cognee_sync_batch(self, limit: int) -> list[Dict[str, Any]]:
        """领取一批可执行投影任务，避免同进程重复消费。"""
        return await self._cognee.claim_batch(limit)

    async def requeue_stale_cognee_sync(self, stale_after_seconds: float = 900.0) -> int:
        """回收卡死的投影任务：processing 超过阈值时间的重置为 pending。"""
        return await self._cognee.requeue_stale(stale_after_seconds)

    async def complete_cognee_sync(
        self,
        queue_id: int,
        entry_id: int,
        *,
        entry_kind: str = ENTRY_KIND_MEMORY,
        dataset_name: str = "",
        dataset_id: str = "",
        data_id: str = "",
        content_hash: str = "",
        delete_mapping: bool = False,
        documents_json: str = "[]",
    ) -> None:
        await self._cognee.complete(
            queue_id,
            entry_id,
            entry_kind=entry_kind,
            dataset_name=dataset_name,
            dataset_id=dataset_id,
            data_id=data_id,
            content_hash=content_hash,
            delete_mapping=delete_mapping,
            documents_json=documents_json,
        )

    async def fail_cognee_sync(
        self,
        queue_id: int,
        error: str,
        *,
        max_retries: int,
        retry_delay_seconds: float,
    ) -> None:
        await self._cognee.fail(
            queue_id,
            error,
            max_retries=max_retries,
            retry_delay_seconds=retry_delay_seconds,
        )

    async def get_cognee_mapping(
        self,
        entry_id: int,
        *,
        entry_kind: str = ENTRY_KIND_MEMORY,
    ) -> Optional[Dict[str, Any]]:
        return await self._cognee.get_mapping(entry_id, entry_kind=entry_kind)

    async def get_cognee_sync_status(self) -> Dict[str, int]:
        return await self._cognee.get_status()

    async def get_cognee_sync_activity(self) -> dict[str, Any]:
        """持久队列的处理中数量、重试与未解决错误。"""
        return await self._cognee.activity()

    async def reset_cognee_projection(self) -> Dict[str, int]:
        """清空 cognee 投影队列与 ID 映射（清空重建 cognee 数据前调用）。"""
        return await self._cognee.reset()

    async def retry_failed_cognee_sync(self) -> int:
        return await self._cognee.retry_failed()

    async def enqueue_cognee_backfill(self, *, limit: int = 0) -> int:
        """显式将历史记忆加入投影队列；不会在启动时自动调用。"""
        return await self._cognee.enqueue_backfill(limit=limit)

    async def cognee_inventory_counts(self) -> dict[str, int]:
        """当前可投影的记忆、关系节点及明确排除的记忆数量。"""
        return await self._cognee.eligible_counts()

    # ------------------------------------------------------------------
    # 访问跟踪（隐式反馈回路）
    # ------------------------------------------------------------------

    async def record_access(self, memory_ids: list[int]) -> None:
        """批量记录记忆被访问（递增 access_count，更新 last_accessed）。

        强化机制：被召回的记忆 importance 微升（每次 +0.02，封顶 1.0），
        越常被想起的记忆越难忘（permanent 无需强化）。
        """
        if not memory_ids:
            return
        db = await self._get_db()
        now_ns = int(time.time() * 1e9)
        # 访问计数对所有类型记录；重要性强化仅非永久记忆（单条批量 UPDATE）
        placeholders = ",".join("?" for _ in memory_ids)
        async with self._tx(db):
            await db.execute(
                f"UPDATE memories SET access_count = access_count + 1, last_accessed_ns = ?, "
                f"importance = CASE WHEN type != 'permanent' "
                f"THEN MIN(1.0, importance + 0.02) ELSE importance END "
                f"WHERE importance>0 AND json_extract(metadata_json, '$.merged_into') IS NULL "
                f"AND id IN ({placeholders})",
                (now_ns, *memory_ids),
            )

    async def relax_importance(self, stale_days: int = 14, rate: float = 0.05) -> int:
        """重要性松弛：长期未被访问的非永久记忆，importance 向基线 0.5 缓慢回归。

        对称化 record_access 的 +0.02 强化——强化只升不降会导致 importance
        长期趋同于 1.0 失去区分度。每次整理对超过 stale_days 未访问且高于
        基线的记忆按比例下调；低于基线的交给有效分时间衰减与遗忘流程。
        permanent 与已合并（importance=0）记忆豁免。
        检索练习效应：历史访问越多的记忆回归越慢（有效速率 ÷ (1 + ln(access_count))），
        常被想起的记忆更抗遗忘——访问 0/1 次的按原速率，10 次约 ÷3.3，25 次约 ÷4.2。
        批量调整后对受影响条目补 cognee 投影（上限 200 条/轮，防投影风暴），
        保证权威层与投影层不长期漂移。
        Returns: 调整条数。
        """
        if rate <= 0:
            return 0
        db = await self._get_db()
        cutoff_ns = int((time.time() - stale_days * 86400) * 1e9)
        where = "importance > 0.5 AND type != 'permanent' AND COALESCE(last_accessed_ns, ts_ns) < ?"
        # 先取受影响行（投影同步需要条快照），再批量更新；
        # 无向量列：投影负载不含 embedding，跳过多余解包
        cursor = await db.execute(
            f"SELECT {_MEM_COLUMNS_NO_EMB} FROM memories WHERE {where} LIMIT 500",
            (cutoff_ns,),
        )
        affected = [row_to_entry(r, with_embedding=False) for r in await cursor.fetchall()]
        if not affected:
            return 0
        base_rate = min(rate, 1.0)
        async with self._tx(db):
            # UPDATE 限定到快照 id 集合：快照 500 上限 vs 全量更新的范围差
            # 会导致超出部分的变更永远拿不到投影补偿（权威/投影漂移）
            for entry in affected:
                shield = 1.0 + math.log(entry.access_count) if entry.access_count > 1 else 1.0
                entry.importance = 0.5 + (entry.importance - 0.5) * (1.0 - base_rate / shield)
            await db.executemany(
                "UPDATE memories SET importance = ? WHERE id = ?",
                [(entry.importance, entry.id) for entry in affected],
            )
            # 投影同步：用更新后的 importance 重建负载（封顶防风暴）
            for entry in affected[:200]:
                if entry.id is None:
                    continue
                await self._cognee.enqueue_sync(
                    db,
                    entry.id,
                    "upsert",
                    entry_projection_payload(entry, entry.id),
                )
        return len(affected)

    # ------------------------------------------------------------------
    # 遗忘机制（有效分评估 + 自动清理）
    # ------------------------------------------------------------------

    @staticmethod
    def compute_effective_score(entry: MemoryEntry, now: Optional[float] = None) -> float:
        """计算记忆的有效分：importance × 时间衰减 × 访问强化。

        有效分模拟人脑遗忘曲线：重要性是基础，时间推移衰减，
        频繁访问的记忆获得强化抵抗遗忘。permanent 永远返回 1.0（不遗忘）。
        """
        return _compute_effective_score(entry, now)

    async def goal_archive_blockers(self, memory_id: int) -> list[str]:
        """返回阻止归档的目标标识，供工具解释；提交时仍在事务内重新检查。"""
        db = await self._get_db()
        async with self._conn.write_lock:
            entry = await self._fetch_entry(db, memory_id)
            return await self._goal_archive_blockers(db, entry) if entry is not None else []

    @staticmethod
    async def _goal_archive_blockers(db: aiosqlite.Connection, entry: MemoryEntry) -> list[str]:
        """活动规划载体及其关联记忆受保护；终态计划仍可按既有策略归档。"""
        if entry.source == GOAL_SOURCE:
            try:
                parsed = json.loads(entry.content)
            except (json.JSONDecodeError, TypeError):
                parsed = {}
            goal = parsed if isinstance(parsed, dict) else {}
            status = goal.get("status") or entry.metadata.get("status")
            if status in ("completed", "cancelled"):
                return []
            return [str(goal.get("goal_id") or entry.metadata.get("goal_id") or f"mem:{entry.id}")]
        goal_ids = [tag[5:] for tag in entry.tags if tag.startswith("goal:") and tag[5:]]
        if not goal_ids:
            return []
        placeholders = ",".join("?" for _ in goal_ids)
        source = memory_query_source(include_archived=True)
        cursor = await db.execute(
            "SELECT DISTINCT COALESCE(json_extract(metadata_json, '$.goal_id'), "
            "json_extract(CASE WHEN json_valid(content) THEN content ELSE '{}' END, '$.goal_id')) AS goal_id "
            f"FROM {source} WHERE source=? AND "
            "COALESCE(json_extract(CASE WHEN json_valid(content) THEN content ELSE '{}' END, '$.status'), "
            "json_extract(metadata_json, '$.status'))='active' "
            f"AND goal_id IN ({placeholders})",
            (GOAL_SOURCE, *goal_ids),
        )
        return [str(row["goal_id"]) for row in await cursor.fetchall()]

    async def _archive_entry(
        self,
        db: aiosqlite.Connection,
        entry: MemoryEntry,
        reason: str,
        *,
        actor: str = "",
    ) -> bool:
        """事务内复核快照与目标保护后归档，返回是否实际提交（向量随档保留）。

        db 由调用方（tx 持有者）传入——tx 内嵌套 _get_db 在连接重建分支会
        二次获取 write_lock（不可重入），同一协程自锁死。
        """
        if entry.id is None:
            return False
        current = await self._fetch_entry(db, entry.id)
        if (
            current is None or current.id is None or current.version != entry.version
            or current.importance != entry.importance or current.access_count != entry.access_count
            or current.last_accessed != entry.last_accessed
        ):
            return False
        return await self._move_to_archive(db, current, reason, actor=actor)

    async def _move_to_archive(
        self, db: aiosqlite.Connection, entry: MemoryEntry, reason: str, *, actor: str,
        audit_data: dict[str, Any] | None = None,
    ) -> bool:
        """在调用者的写事务内转移快照，撤销活动索引并写入审计。"""
        memory_id = entry.id
        assert memory_id is not None
        if await self._goal_archive_blockers(db, entry):
            return False
        archived_at_ns = time.time_ns()
        await db.execute(
            "INSERT OR REPLACE INTO memories_archive "
            "(id, type, content, source, importance, ts_ns, metadata_json, "
            "tags_json, access_count, archived_at_ns, archive_reason, "
            "embedding_blob, last_accessed_ns, version) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entry.id,
                entry.memory_type.value,
                entry.content,
                entry.source,
                entry.importance,
                int(entry.timestamp * 1e9),
                json.dumps(entry.metadata, ensure_ascii=False),
                json.dumps(entry.tags, ensure_ascii=False),
                entry.access_count,
                archived_at_ns,
                reason,
                pack_embedding(entry.embedding) if entry.embedding else None,
                int(entry.last_accessed * 1e9),
                entry.version,
            ),
        )
        await db.execute("DELETE FROM memories WHERE id = ?", (entry.id,))
        await self._conn.vec_delete_memories(db, [memory_id])
        await self._conn.fts_delete_memories(db, [memory_id])
        await self._record_audit(db, memory_id, "archive", reason, actor=actor,
                                 data=audit_data, required=audit_data is not None)
        await self._cognee.enqueue_sync(db, memory_id, "delete")
        entry.archived_at = archived_at_ns / 1e9
        entry.archive_reason = reason
        return True

    async def restore_memory(
        self, memory_id: int, *, actor: str = "", expected_version: int | None = None,
    ) -> bool:
        """从归档恢复记忆（回到活跃记忆库，向量与最近访问时间原样回填）。"""
        db = await self._get_db()
        async with self._tx(db):
            cursor = await db.execute(
                "SELECT * FROM memories_archive WHERE id = ?",
                (memory_id,),
            )
            row = await cursor.fetchone()
            if not row:
                return False
            blob: Optional[bytes] = row["embedding_blob"] if "embedding_blob" in row.keys() else None
            last_accessed_ns = row["last_accessed_ns"] if "last_accessed_ns" in row.keys() else 0
            version = int(row["version"]) if "version" in row.keys() and row["version"] else 1
            if expected_version is not None and version != expected_version:
                return False
            await db.execute(
                "INSERT OR REPLACE INTO memories "
                "(id, type, content, source, importance, ts_ns, metadata_json, "
                "embedding_blob, tags_json, access_count, last_accessed_ns, migrated, version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (
                    row["id"],
                    row["type"],
                    row["content"],
                    row["source"],
                    row["importance"],
                    row["ts_ns"],
                    row["metadata_json"],
                    blob,
                    row["tags_json"],
                    row["access_count"],
                    last_accessed_ns,
                    version,
                ),
            )
            await self._conn.vec_upsert_memory(db, memory_id, blob)
            await self._conn.fts_upsert_memory(db, memory_id, row["content"])
            await db.execute("DELETE FROM memories_archive WHERE id = ?", (memory_id,))
            await self._record_audit(db, memory_id, "restore", "从归档恢复", actor=actor)
            # 归档时入队了 delete，恢复必须补 upsert，否则 cognee 侧残留已删除状态
            entry = await self._fetch_entry(db, memory_id)
            if entry:
                await self._cognee.enqueue_sync(
                    db,
                    memory_id,
                    "upsert",
                    entry_projection_payload(entry, memory_id),
                )
        return True

    async def count_archived(self) -> int:
        """归档表中的记忆条数（状态展示用）。"""
        db = await self._get_db()
        cursor = await db.execute("SELECT COUNT(*) AS cnt FROM memories_archive")
        row = await cursor.fetchone()
        return int(row["cnt"]) if row else 0

    async def count_tombstones(self) -> int:
        """墓碑表中的 gist 痕迹条数（状态展示用）。"""
        db = await self._get_db()
        cursor = await db.execute("SELECT COUNT(*) AS cnt FROM memories_tombstone")
        row = await cursor.fetchone()
        return int(row["cnt"]) if row else 0

    async def list_archived(self, limit: int = 50) -> list[Dict[str, Any]]:
        """列出已归档的记忆（遗忘记录）。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, type, content, importance, archived_at_ns, archive_reason "
            "FROM memories_archive ORDER BY archived_at_ns DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        return [
            {
                "id": r["id"],
                "type": r["type"],
                "content": r["content"][:100],
                "importance": r["importance"],
                "archived_at": r["archived_at_ns"] / 1e9,
                "reason": r["archive_reason"],
            }
            for r in rows
        ]

    async def purge_archived_memories(
        self,
        older_than_days: int,
        limit: int = 500,
        *,
        tombstone_max_rows: Optional[int] = None,
    ) -> int:
        """物理删除超过保留期的普通归档记忆，规划记录保留供恢复。

        删除前把每条记忆的 gist（截断梗概 + 标签）留入墓碑表 memories_tombstone
        ——实体虽删，"曾经知道什么"的元记忆仍在，召回无果时以最低权重兜底。
        墓碑表受行数硬上限约束（超限 FIFO 淘汰最老，0 = 不限），长期运行严格有界。

        Args:
            older_than_days: 归档保留天数（按 archived_at_ns 计算），<=0 时不清理。
            limit: 单次最多删除条数。
            tombstone_max_rows: 墓碑表行数上限，None 时读配置（默认 50000）。
        Returns:
            实际删除的条数。
        """
        if older_than_days <= 0:
            return 0
        db = await self._get_db()
        cutoff_ns = int((time.time() - older_than_days * 86400) * 1e9)
        if tombstone_max_rows is None:
            from core.config import get_config_int

            tombstone_max_rows = int(get_config_int("memory_tombstone_max_rows", 50000))
        now_ns = int(time.time() * 1e9)
        async with self._tx(db):
            cursor = await db.execute(
                "DELETE FROM memories_archive WHERE id IN (SELECT id FROM memories_archive "
                "WHERE archived_at_ns < ? AND source != ? ORDER BY archived_at_ns LIMIT ?) "
                "RETURNING id, type, content, source, tags_json, metadata_json, archived_at_ns, archive_reason",
                (cutoff_ns, GOAL_SOURCE, limit),
            )
            rows = list(await cursor.fetchall())
            if not rows:
                return 0
            await db.executemany(
                "INSERT INTO memories_tombstone "
                "(memory_id, type, gist, source, tags_json, purge_reason, "
                "archived_at_ns, purged_at_ns, redirect_to, sensitivity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        int(r["id"]),
                        r["type"],
                        str(r["content"])[:_TOMBSTONE_GIST_CHARS],
                        r["source"],
                        r["tags_json"],
                        r["archive_reason"],
                        int(r["archived_at_ns"]),
                        now_ns,
                        merged_redirect_target(parse_metadata_json(r["metadata_json"])),
                        parse_metadata_json(r["metadata_json"]).get("sensitivity", "normal"),
                    )
                    for r in rows
                ],
            )
            await self._enforce_tombstone_cap(db, tombstone_max_rows)
        log(f"归档清理: 物理删除 {len(rows)} 条超过 {older_than_days} 天的归档记忆（gist 已留墓碑）", tag="思维")
        return len(rows)

    @staticmethod
    async def _enforce_tombstone_cap(db: aiosqlite.Connection, max_rows: int) -> None:
        """墓碑表行数硬上限：超限 FIFO 淘汰最老墓碑（<=0 不限）。"""
        if max_rows <= 0:
            return
        await db.execute(
            "DELETE FROM memories_tombstone WHERE id NOT IN "
            "(SELECT id FROM memories_tombstone "
            "ORDER BY purged_at_ns DESC, id DESC LIMIT ?)",
            (max_rows,),
        )

    async def forget_weak_memories(
        self,
        *,
        min_age_days: int = 30,
        score_threshold: float = 0.08,
        limit: int = 100,
        min_keep_per_type: Optional[int] = None,
    ) -> Dict[str, Any]:
        """遗忘低价值记忆：有效分低于阈值且超过最小年龄的非永久记忆。

        保守策略：permanent 豁免 + 最小年龄保护（新记忆不遗忘）+
        每类最小保留护栏（min_keep_per_type，None 时读配置，默认 20）。
        遗忘为归档制（memories_archive）：不参与召回，但可通过 restore_memory 恢复。
        Returns:
            遗忘报告 {forgotten: [{id, type, score}], count}
        """
        db = await self._get_db()
        now = time.time()
        from core.config import get_config_int

        min_ts = now - min_age_days * 86400
        # 无向量列 + 候选上限：有效分计算不需要 embedding，
        # 候选放大到 limit 的 3 倍足够覆盖护栏跳过的条目
        candidate_limit = max(limit * 3, limit + 50)
        cursor = await db.execute(
            f"SELECT {_MEM_COLUMNS_NO_EMB} FROM memories "
            "WHERE type != 'permanent' AND ts_ns < ? "
            "ORDER BY importance ASC, last_accessed_ns ASC LIMIT ?",
            (int(min_ts * 1e9), candidate_limit),
        )
        rows = await cursor.fetchall()

        forgotten: list[Dict[str, Any]] = []
        # 最小保留护栏：每类活跃记忆低于下限后不再遗忘（防极端清理掏空小类）
        min_keep = (
            min_keep_per_type
            if min_keep_per_type is not None
            # 该项注册在 ConfigManager（非 MindConfig 字段），须读配置中心热值
            else int(get_config_int("memory_forget_min_keep_per_type", 20))
        )
        type_counts = await self.get_type_counts()
        async with self._tx(db):
            for row in rows:
                entry = row_to_entry(row, with_embedding=False)
                score = self.compute_effective_score(entry, now)
                remaining = type_counts.get(entry.memory_type.value, 0)
                if score >= score_threshold or remaining <= min_keep:
                    continue
                if not await self._archive_entry(
                    db, entry, f"低有效分遗忘 (score={round(score, 4)})", actor="consolidator",
                ):
                    continue
                type_counts[entry.memory_type.value] = remaining - 1
                forgotten.append({
                    "id": entry.id, "type": entry.memory_type.value,
                    "score": round(score, 4), "preview": entry.content[:50],
                })
                if len(forgotten) >= limit:
                    break
        return {"forgotten": forgotten, "count": len(forgotten)}

    async def enforce_type_limits(
        self,
        max_per_type: Optional[int] = None,
    ) -> Dict[str, int]:
        """强制每类记忆数量上限：超出时删除该类有效分最低的条目。

        permanent 类不受限。Returns: {type: 删除数量}
        """
        if max_per_type is None:
            max_per_type = int(_get_memory_config_value("memory_max_per_type", 500))
        db = await self._get_db()
        now = time.time()
        removed: Dict[str, int] = {}

        cursor = await db.execute("SELECT type, COUNT(*) as cnt FROM memories GROUP BY type")
        for row in await cursor.fetchall():
            mem_type, count = row["type"], row["cnt"]
            if mem_type == MemoryType.PERMANENT.value or count <= max_per_type:
                continue
            excess = count - max_per_type
            # 只取最可能被淘汰的候选集（低重要性 + 最久未访问），
            # 避免把超限类型的整类记忆读入内存逐条算分
            candidate_limit = max(excess * 3, excess + 20)
            cursor2 = await db.execute(
                f"SELECT {_MEM_COLUMNS} FROM memories WHERE type = ? "
                "ORDER BY importance ASC, last_accessed_ns ASC LIMIT ?",
                (mem_type, candidate_limit),
            )
            entries = [row_to_entry(r) for r in await cursor2.fetchall()]
            entries.sort(key=lambda e: self.compute_effective_score(e, now))
            archived = 0
            async with self._tx(db):
                for entry in entries:
                    if await self._archive_entry(db, entry, "类型上限清理", actor="consolidator"):
                        archived += 1
                    if archived >= excess:
                        break
            removed[mem_type] = archived

        return removed

    async def find_similar_memories(
        self,
        similarity_threshold: float = 0.92,
        *,
        limit: int = 50,
    ) -> list[tuple[MemoryEntry, MemoryEntry, float]]:
        """查找高相似度记忆对（向量余弦相似度），供自动合并。

        Returns: [(entry_a, entry_b, similarity)] 按相似度降序。
        """
        db = await self._get_db()
        if self._conn.vec_available and self._conn.vec_dims:
            # ANN 邻居法：每条向量查 k 近邻（O(n·k)），替代全配对 O(n²) 纯 Python 余弦
            return await self._find_similar_pairs_ann(db, similarity_threshold, limit)
        cursor = await db.execute(
            f"SELECT {_MEM_COLUMNS} FROM memories WHERE embedding_blob IS NOT NULL "
            "AND type != 'permanent' ORDER BY ts_ns DESC LIMIT 500"
        )
        entries = [row_to_entry(r) for r in await cursor.fetchall()]
        vecs: Dict[int, list[float]] = {}
        for e in entries:
            if e.id is not None and e.embedding:
                vecs[e.id] = e.embedding

        entry_list = [e for e in entries if e.id in vecs]
        # O(n²) 相似度计算放工作线程，避免阻塞事件循环
        return await asyncio.to_thread(
            self._find_similar_pairs,
            entry_list,
            vecs,
            similarity_threshold,
            limit,
        )

    async def _find_similar_pairs_ann(
        self,
        db: aiosqlite.Connection,
        similarity_threshold: float,
        limit: int,
    ) -> list[tuple[MemoryEntry, MemoryEntry, float]]:
        """ANN 邻居法相似对查找：每条向量查 k 近邻，阈值过滤后按相似度降序。"""
        cursor = await db.execute(
            "SELECT id, type, embedding_blob FROM memories WHERE embedding_blob IS NOT NULL "
            "AND type != 'permanent' ORDER BY ts_ns DESC LIMIT 500"
        )
        rows = await cursor.fetchall()
        if not rows:
            return []
        type_map = {int(r["id"]): r["type"] for r in rows}
        # 候选对聚合：同对去重保留最大相似度（k=自身+5 邻居）
        pair_sims: Dict[tuple[int, int], float] = {}
        for r in rows:
            rid = int(r["id"])
            cur = await db.execute(
                "SELECT rowid, distance FROM memories_vec WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (r["embedding_blob"], 6),
            )
            for nr in await cur.fetchall():
                nid = int(nr["rowid"])
                if nid == rid or nid not in type_map:
                    continue
                if type_map[nid] != type_map[rid]:
                    continue
                sim = 1.0 - float(nr["distance"])
                if sim < similarity_threshold:
                    continue
                key = (min(rid, nid), max(rid, nid))
                if sim > pair_sims.get(key, 0.0):
                    pair_sims[key] = sim
        if not pair_sims:
            return []
        ranked = sorted(pair_sims.items(), key=lambda kv: -kv[1])[:limit]
        involved = sorted({i for (a, b), _ in ranked for i in (a, b)})
        placeholders = ",".join("?" for _ in involved)
        cur = await db.execute(
            f"SELECT {_MEM_COLUMNS} FROM memories WHERE id IN ({placeholders})",
            involved,
        )
        entry_map = {int(r["id"]): row_to_entry(r) for r in await cur.fetchall()}
        return [(entry_map[a], entry_map[b], sim) for (a, b), sim in ranked if a in entry_map and b in entry_map]

    @staticmethod
    def _find_similar_pairs(
        entry_list: list[MemoryEntry],
        vecs: Dict[int, list[float]],
        similarity_threshold: float,
        limit: int,
    ) -> list[tuple[MemoryEntry, MemoryEntry, float]]:
        """在候选向量中枚举高相似度记忆对（纯计算，供 asyncio.to_thread 调用）。"""
        pairs: list[tuple[MemoryEntry, MemoryEntry, float]] = []
        for i in range(len(entry_list)):
            for j in range(i + 1, len(entry_list)):
                a, b = entry_list[i], entry_list[j]
                if a.memory_type != b.memory_type:
                    continue
                sim = cosine_similarity(vecs[a.id], vecs[b.id])  # type: ignore[index]
                if sim >= similarity_threshold:
                    pairs.append((a, b, sim))
            if len(pairs) >= limit:
                break
        pairs.sort(key=lambda p: p[2], reverse=True)
        return pairs[:limit]

    async def merge_into_keep(
        self,
        keep_id: int,
        drop_ids: list[int],
        *,
        new_content: Optional[str] = None,
        actor: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        extra_tags: Optional[list[str]] = None,
        expected_versions: Optional[Dict[int, int]] = None,
    ) -> Optional[int]:
        """合并记忆：keep 原地演进，drop 软标记重定向（importance=0 + merged_into）。

        keep 继承 drop 的标签并集、访问计数与最高重要性；new_content 非空且与
        现值不同时内容一并演进（语义合并），否则保持原文（高相似对内容等价语义）。
        drop 不物理删除——importance 置 0 退出全部召回与联想通道（各检索路径
        均带 importance>0 过滤），metadata 记 merged_into 供 resolve 重定向，
        随后进入既有归档/物删生命周期。protected（PERMANENT/宪法级）、ENTITY
        画像与规划条目由系统独占维护，不可作 drop（混入时剔除并继续合并其余）。
        返回 keep id；keep 不存在或无合法 drop 返回 None。
        """
        keep = await self.get(keep_id)
        if keep is None or keep.id is None:
            return None
        from .evidence import is_protected

        if is_protected(keep) or keep.memory_type is MemoryType.ENTITY or keep.source == GOAL_SOURCE:
            log(f"记忆合并拒绝以系统独占条目 #{keep_id} 为存活方", "DEBUG", tag="记忆")
            return None
        drops: list[MemoryEntry] = []
        for did in dict.fromkeys(drop_ids):
            if did == keep_id:
                continue
            entry = await self.get(did)
            if entry is None or entry.id is None:
                continue
            if is_protected(entry) or entry.memory_type is MemoryType.ENTITY or entry.source == GOAL_SOURCE:
                log(f"记忆合并跳过系统独占条目 #{did}", "DEBUG", tag="记忆")
                continue
            drops.append(entry)
        if not drops:
            return None

        from .provenance import merge_metadata

        sources = [keep.metadata, *(d.metadata for d in drops)]
        lineage: list[dict[str, Any]] = [
            {key: m[key] for key in ("origins", "sensitivity") if key in m} for m in sources[1:]
        ]
        keep.metadata = merge_metadata(keep.metadata, *lineage, metadata or {})
        if metadata:
            sources.append(metadata)
        for key in ("activity_date", "temporal_scope"):
            if len({str(m.get(key, "")) for m in sources}) > 1:
                keep.metadata.pop(key, None)
        keep.tags = list(dict.fromkeys(keep.tags + [t for d in drops for t in d.tags] + (extra_tags or [])))
        keep.metadata["merged_from"] = list(
            dict.fromkeys(
                [i for i in keep.metadata.get("merged_from", []) if isinstance(i, int)]
                + [d.id for d in drops if d.id is not None]
            )
        )
        content_changed = bool(new_content) and new_content != keep.content
        if content_changed:
            keep.content = str(new_content)
            keep.embedding = None

        db = await self._get_db()
        async with self._tx(db):
            # 锁定后核对整组判断基线。访问计数和重要性独立于正文版本，取提交时的值。
            await db.execute("BEGIN IMMEDIATE")
            access_count = 0
            importance = 0.0
            for candidate in [keep, *drops]:
                row = await (await db.execute(
                    "SELECT version, access_count, importance FROM memories WHERE id=? "
                    "AND importance>0 AND json_extract(metadata_json,'$.merged_into') IS NULL", (candidate.id,),
                )).fetchone()
                expected = (expected_versions or {}).get(candidate.id or 0, candidate.version)
                if row is None or int(row["version"]) != expected:
                    return None
                access_count += int(row["access_count"])
                importance = max(importance, float(row["importance"]))
            keep.access_count, keep.importance = access_count, importance
            await db.execute(
                "UPDATE memories SET content=?, importance=?, metadata_json=?, tags_json=?, "
                "access_count=?, version=version+1"
                + (", embedding_blob=NULL" if content_changed else "")
                + " WHERE id=?",
                (
                    keep.content,
                    keep.importance,
                    json.dumps(keep.metadata, ensure_ascii=False),
                    json.dumps(keep.tags, ensure_ascii=False),
                    keep.access_count,
                    keep.id,
                ),
            )
            if content_changed:
                await self._conn.vec_upsert_memory(db, keep.id, None)
            await self._conn.fts_upsert_memory(db, keep.id, keep.content)
            await self._record_audit(
                db,
                keep.id,
                "merge",
                f"吸收 {[d.id for d in drops]}" + ("，内容合成演进" if content_changed else ""),
                actor=actor,
            )
            await self._cognee.enqueue_sync(
                db,
                keep.id,
                "upsert",
                entry_projection_payload(keep, keep.id),
            )
            for d in drops:
                drop_id = d.id or 0
                d.metadata["merged_into"] = keep.id
                await db.execute(
                    "UPDATE memories SET importance=0, metadata_json=?, version=version+1 WHERE id=?",
                    (json.dumps(d.metadata, ensure_ascii=False), drop_id),
                )
                await self._record_audit(
                    db,
                    drop_id,
                    "merge",
                    f"并入 #{keep.id}",
                    actor=actor,
                )
                # drop 退出 cognee 检索面：其内容已由 keep 的投影承载
                await self._cognee.enqueue_sync(db, drop_id, "delete")
        log(f"🔗 记忆合并: {[d.id for d in drops]} → keep id={keep.id}", tag="思维")
        return keep.id

    async def resolve(self, memory_id: int, *, with_embedding: bool = True) -> Dict[str, Any]:
        """mem:ID 分层解析：active / merged / archived / tombstone / missing。

        指针稳定性语义：合并不消灭 id——被并入条目软标记 merged_into，沿链
        （限 3 跳防环）解析到最终落地条目；归档完整可恢复；物删留墓碑 gist
        与 redirect_to 去向。返回 {"status", "entry"|"row", "chain"}：
        chain 非空表示经过重定向（按并入顺序的被合并 id 列表）。
        """
        chain: list[int] = []
        current_id = memory_id
        entry: Optional[MemoryEntry] = None
        db = await self._get_db()
        for _ in range(3):
            entry = await self._fetch_entry(db, current_id, with_embedding=with_embedding)
            if entry is None:
                break
            target = merged_redirect_target(entry.metadata)
            if target is None:
                return {"status": "active", "entry": entry, "chain": chain}
            chain.append(current_id)
            current_id = target
        else:
            return {"status": "merged", "entry": None, "chain": chain}

        cursor = await db.execute(
            "SELECT id, type, content, tags_json, source, ts_ns, metadata_json, archived_at_ns, archive_reason "
            "FROM memories_archive WHERE id=?",
            (current_id,),
        )
        row = await cursor.fetchone()
        if row:
            return {
                "status": "archived",
                "row": {
                    "id": int(row["id"]),
                    "type": str(row["type"]),
                    "content": str(row["content"]),
                    "tags": json.loads(row["tags_json"] or "[]"),
                    "source": str(row["source"] or ""),
                    "timestamp": row["ts_ns"] / 1e9,
                    "metadata": parse_metadata_json(row["metadata_json"]),
                    "reason": str(row["archive_reason"]),
                    "archived_at": row["archived_at_ns"] / 1e9,
                },
                "chain": chain,
            }
        cursor = await db.execute(
            "SELECT memory_id, type, gist, tags_json, purge_reason, purged_at_ns, redirect_to, sensitivity "
            "FROM memories_tombstone WHERE memory_id=? ORDER BY purged_at_ns DESC LIMIT 1",
            (current_id,),
        )
        row = await cursor.fetchone()
        if row:
            return {
                "status": "tombstone",
                "row": {
                    "memory_id": int(row["memory_id"]),
                    "type": str(row["type"]),
                    **tombstone_disclosure(row["sensitivity"], row["gist"], json.loads(row["tags_json"] or "[]"),
                                          str(row["purge_reason"] or "")),
                    "purged_at": row["purged_at_ns"] / 1e9,
                    "redirect_to": (
                        int(row["redirect_to"])
                        if "redirect_to" in row.keys() and row["redirect_to"] is not None
                        else None
                    ),
                },
                "chain": chain,
            }
        return {"status": "missing", "chain": chain}

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    async def list_recent(
        self,
        limit: int = 20,
        memory_type: Optional[MemoryType] = None,
        source: Optional[str] = None,
    ) -> list[MemoryEntry]:
        db = await self._get_db()
        sql = f"SELECT {_MEM_COLUMNS} FROM memories WHERE 1=1"
        params: list[Any] = []
        if memory_type:
            sql += " AND type=?"
            params.append(memory_type.value)
        if source is not None:
            sql += " AND source=?"
            params.append(source)
        sql += " ORDER BY ts_ns DESC LIMIT ?"
        params.append(limit)
        async with self._conn.write_lock:
            cursor = await db.execute(sql, params)
            rows = list(await cursor.fetchall())
        return [row_to_entry(r) for r in reversed(rows)]

    async def list_by_source(
        self,
        source: str,
        *,
        memory_type: Optional[MemoryType] = None,
        limit: int = 100,
        offset: int = 0,
        include_archived: bool = False,
        contains_any: tuple[str, ...] = (),
    ) -> list[MemoryEntry]:
        """按 source 分页查询记忆（按 ts_ns 降序，返回序稳定，适合翻页遍历）。

        与 list_recent 不同：不做 reverse，保证 OFFSET 翻页时各页衔接无重叠。
        include_archived 显式穿透归档，并在只读条目上携带 archived_at/archive_reason。
        """
        db = await self._get_db()
        table = memory_query_source(include_archived=include_archived)
        columns = _MEM_COLUMNS + (", archived_at_ns, archive_reason" if include_archived else "")
        sql = f"SELECT {columns} FROM {table} WHERE source=?"
        params: list[Any] = [source]
        if memory_type:
            sql += " AND type=?"
            params.append(memory_type.value)
        if contains_any:
            sql += " AND EXISTS(SELECT 1 FROM json_each(?) WHERE instr(content,value)>0)"
            params.append(json.dumps(contains_any, ensure_ascii=False))
        sql += " ORDER BY ts_ns DESC, id DESC LIMIT ? OFFSET ?"
        params.append(limit)
        params.append(max(0, offset))
        cursor = await db.execute(sql, params)
        rows = await cursor.fetchall()
        return [row_to_entry(r) for r in rows]

    async def count(self, memory_type: Optional[MemoryType] = None) -> int:
        db = await self._get_db()
        if memory_type:
            cursor = await db.execute("SELECT COUNT(*) as cnt FROM memories WHERE type=?", (memory_type.value,))
        else:
            cursor = await db.execute("SELECT COUNT(*) as cnt FROM memories")
        row = await cursor.fetchone()
        return row["cnt"] if row else 0

    # ------------------------------------------------------------------
    # 搜索管线（委托 SearchEngine）
    # ------------------------------------------------------------------

    async def list_tags(self, *, fresh: bool = False) -> Dict[str, int]:
        """聚合标签文档频率；写入治理用 fresh 复核已提交的权威修订。"""
        return await self._search.list_tags(fresh=fresh)

    async def cooccurring_tags(
        self,
        seed_tags: list[str],
        *,
        limit: int = 3,
    ) -> list[tuple[str, float]]:
        """共现联想：与种子标签同现过的其他关联标签（共现次数×IDF 降序）。"""
        return await self._search.cooccurring_tags(seed_tags, limit=limit)

    async def extract_query_mentions(
        self,
        query: str,
        *,
        limit: int = 3,
    ) -> list[str]:
        """从查询文本识别已知实体/话题提及，返回对应标签。"""
        return await self._search.extract_query_mentions(query, limit=limit)

    async def tag_merge_candidates(self, *, limit: int = 20) -> list[Dict[str, Any]]:
        """标签归并候选（写法变体/包含关系对；豁免过滤后，事实归系统，归并决策归 AI）。"""
        return await self._search.tag_merge_candidates(limit=limit)

    async def set_tag_exemption(
        self,
        kind: str,
        signature: str,
        *,
        reason: str = "",
        actor: str = "",
    ) -> Dict[str, Any]:
        """登记标签归并候选豁免（同 kind+signature 重复登记更新理由并复活）。"""
        from .store.tag_curation import set_exemption

        return await set_exemption(self._conn, kind, signature, reason=reason, actor=actor)

    async def revoke_tag_exemption(self, kind: str, signature: str) -> bool:
        """撤销标签归并候选豁免（议程恢复生产该候选）。"""
        from .store.tag_curation import revoke_exemption

        return await revoke_exemption(self._conn, kind, signature)

    async def list_tag_exemptions(
        self, *, active_only: bool = True, limit: int = 200, offset: int = 0,
    ) -> list[Dict[str, Any]]:
        """标签归并候选豁免分页；展示上限不影响规则生效范围。"""
        from .store.tag_curation import list_exemptions

        return await list_exemptions(self._conn, active_only=active_only, limit=limit, offset=offset)

    async def expand_tag_seeds(
        self,
        seeds: list[str],
        *,
        graph_limit: int = 2,
        cooc_limit: int = 2,
    ) -> list[str]:
        """联想种子三层扩展：直接标签 → 图谱邻居 → 共现标签（保序去重）。

        图谱邻居：种子实体在关系图谱中的相邻节点（user:/group: 标签）；
        共现标签：与种子常一起出现的稀有标签（共现次数×IDF 排序）。
        """
        out = list(seeds)
        entity_seeds = [t for t in out if t.startswith(ENTITY_PREFIXES)]
        if entity_seeds:
            try:
                added = 0
                for edge in await self.graph.edges_for_scopes(entity_seeds, limit=10):
                    for endpoint in (edge["subject"], edge["object"]):
                        key = endpoint["node_key"]
                        if key.startswith(ENTITY_PREFIXES) and key not in out and added < graph_limit:
                            out.append(key)
                            added += 1
            except Exception as exc:
                log(f"图谱邻居种子扩展失败: {exc}", "DEBUG", tag="思维")
        try:
            for tag, _score in await self._search.cooccurring_tags(out, limit=cooc_limit):
                if tag not in out:
                    out.append(tag)
        except Exception as exc:
            log(f"共现种子扩展失败: {exc}", "DEBUG", tag="思维")
        return out

    async def search_by_tags(self, tags: list[str], limit: int = 20) -> list[MemoryEntry]:
        """按标签交集筛选记忆（返回包含所有指定标签的记忆）。"""
        return await self._search.search_by_tags(tags, limit)

    async def event_candidates(self, start: date, end: date, query_vec: list[float] | None,
                               limit: int) -> list[MemorySearchResult]:
        return await self._search.event_candidates(start, end, query_vec, limit)

    async def list_tag_page(
        self, tag: str, *, before_id: int = 0, limit: int = 20, include_archived: bool = False,
        activity_dates: tuple[date, date] | None = None,
    ) -> tuple[list[MemoryEntry], int, int | None]:
        """按精确标签或事件日期浏览目录，返回条目、当前总数、续页游标。"""
        return await self._search.list_tag_page(
            tag, before_id=before_id, limit=limit, include_archived=include_archived, activity_dates=activity_dates,
        )

    async def search_associative(
        self,
        tags: list[str],
        *,
        exclude_ids: Optional[set[int]] = None,
        limit: int = 5,
    ) -> list[tuple[MemoryEntry, float]]:
        """关联检索：查找与给定标签集合有任一交集的记忆（标签网络的一跳扩展）。"""
        return await self._search.search_associative(tags, exclude_ids=exclude_ids, limit=limit)

    async def search_fts(self, query: str, limit: int = 10) -> list[tuple[MemoryEntry, float]]:
        """FTS5 关键词搜索，返回 (entry, bm25_score) 列表。"""
        return await self._search.search_fts(query, limit)

    async def search_vector(
        self,
        query_vec: list[float],
        limit: int = 10,
        min_score: float = 0.3,
    ) -> list[tuple[MemoryEntry, float]]:
        """向量搜索：优先走 sqlite-vec ANN 索引，不可用时分批全表扫描。"""
        return await self._search.search_vector(query_vec, limit, min_score)

    async def search_hybrid(
        self,
        query: str,
        query_vec: Optional[list[float]] = None,
        query_tags: Optional[list[str]] = None,
        limit: int = 10,
        min_score: float = 0.1,
    ) -> list[tuple[MemoryEntry, float]]:
        """混合搜索：向量 + FTS 两路并行，取并集后统一评分。"""
        return await self._search.search_hybrid(
            query=query,
            query_vec=query_vec,
            query_tags=query_tags,
            limit=limit,
            min_score=min_score,
        )

    async def search_unified(
        self,
        query: str,
        query_vec: Optional[list[float]] = None,
        query_tags: Optional[list[str]] = None,
        limit: int = 10,
        min_score: float = 0.1,
        require_tags: Optional[list[str]] = None,
        tag_query: TagQuery | None = None,
        *,
        exclude_note_dirs: tuple[str, ...] = (),
        evidence_candidates: list[MemorySearchResult] | None = None,
    ) -> list[MemorySearchResult]:
        """统一搜索：同时检索 memories 表和 chunks 表，合并排序返回。"""
        return await self._search.search_unified(
            query=query,
            query_vec=query_vec,
            query_tags=query_tags,
            limit=limit,
            min_score=min_score,
            require_tags=require_tags,
            tag_query=tag_query,
            exclude_note_dirs=exclude_note_dirs,
            evidence_candidates=evidence_candidates,
        )

    async def resolve_memory_references(self, results: list[MemorySearchResult]) -> list[MemorySearchResult]:
        """将派生索引中可追溯的记忆引用解析为当前原文，剔除已删除或已归档项。"""
        from .memory_types import excerpt
        from .projection import is_relation_dataset

        resolved = await self._search.resolve_memory_references(results)
        snapshots: dict[int, tuple[str, str, dict[str, Any]] | None] = {}
        output: list[MemorySearchResult] = []
        for result in resolved:
            raw_id = str(result.provenance.get("graph_node_id") or result.provenance.get("anelf_graph_node_id") or "")
            if raw_id.isdecimal() and int(raw_id) > 0:
                node_id = int(raw_id)
                if node_id not in snapshots:
                    snapshots[node_id] = await self.graph.projection_snapshot(node_id)
                snapshot = snapshots[node_id]
                if snapshot is not None:
                    text, _fingerprint, attribution = snapshot
                    output.append(result.model_copy(update={"snippet": excerpt(text, 700), "tags": attribution["tags"],
                        "sensitivity": attribution["sensitivity"], "provenance": attribution["provenance"]}))
            elif not is_relation_dataset(result.dataset_name):
                output.append(result)
        return output

    async def has_capture_origin(self, key: str) -> bool:
        """核对已经随活跃或归档记忆提交的捕获或便签分段出处。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT 1 FROM memories, json_each(memories.metadata_json, '$.origins') AS origin "
            "WHERE json_extract(origin.value, '$.capture_key')=? "
            "UNION ALL SELECT 1 FROM memories_archive, "
            "json_each(memories_archive.metadata_json, '$.origins') AS origin "
            "WHERE json_extract(origin.value, '$.capture_key')=? LIMIT 1",
            (key, key),
        )
        return await cursor.fetchone() is not None

    async def has_duplicate_content(
        self, content: str, *, tags: list[str]
    ) -> bool:
        """检查正文与完整标签集合均相同的重复，不以文字相似度否决新事实。"""
        return await self.retain_exact_duplicate(content, tags, {}) is not None

    async def retain_exact_duplicate(
        self, content: str, tags: list[str], metadata: dict[str, Any], *, activity_date: str | None = None,
    ) -> int | None:
        """在同一修订保留等价条目的出处。目标变化时由调用方重新判断或保存新事实。"""
        found = await self.find_duplicate_content(content, tags=tags, activity_date=activity_date)
        if found and found.id and await self.retain_duplicate_origin(found.id, found.version, metadata,
                                                                      activity_date=activity_date):
            return found.id
        return None

    async def find_duplicate_content(
        self, content: str, *, tags: list[str], activity_date: str | None = None,
    ) -> MemoryEntry | None:
        return await self._search.find_duplicate_content(content, tags=tags, activity_date=activity_date)

    async def retain_duplicate_origin(
        self, memory_id: int, version: int, metadata: dict[str, Any], *, activity_date: str | None = None,
    ) -> bool:
        """按判断时所见版本提交出处，只修改元数据，保留并发访问产生的热度。"""
        from .provenance import merge_metadata

        db = await self._get_db()
        async with self._tx(db):
            # 取得 SQLite 写锁使无元数据变化的“已保存”回执也有明确的提交时点。
            await db.execute("BEGIN IMMEDIATE")
            entry = await self._fetch_entry(db, memory_id)
            if (entry is None or entry.version != version or entry.importance <= 0
                    or merged_redirect_target(entry.metadata) or entry.source == GOAL_SOURCE
                    or not matches_event_day(entry.metadata, activity_date)
                    or entry.memory_type in (MemoryType.ENTITY, MemoryType.PERMANENT)):
                return False
            merged = merge_metadata(entry.metadata, {
                key: metadata[key] for key in ("origins", "sensitivity") if key in metadata
            })
            if merged != entry.metadata:
                cursor = await db.execute(
                    "UPDATE memories SET metadata_json=?, version=version+1 WHERE id=? AND version=?",
                    (json.dumps(merged, ensure_ascii=False), memory_id, version),
                )
                if cursor.rowcount != 1:
                    return False
                entry.metadata = merged
                entry.version += 1
                await self._record_audit(db, memory_id, "update", actor="dedup_origin",
                                         data={"version": entry.version, "content_changed": False})
                await self._cognee.enqueue_sync(db, memory_id, "upsert", entry_projection_payload(entry, memory_id))
            return True

    async def search_forgotten(
        self,
        query: str,
        query_vec: Optional[list[float]] = None,
        *,
        limit: int = 3,
        min_score: float = 0.3,
    ) -> list[Dict[str, Any]]:
        """遗忘层兜底检索：归档记忆（可恢复）+ 墓碑 gist（仅痕迹），合并排序。"""
        return await self._search.search_forgotten(
            query,
            query_vec,
            limit=limit,
            min_score=min_score,
        )

    # ------------------------------------------------------------------
    # 管理接口
    # ------------------------------------------------------------------

    async def list_all_with_id(
        self,
        memory_type: Optional[MemoryType] = None,
        limit: int = 200,
    ) -> list[Dict[str, Any]]:
        db = await self._get_db()
        sql = "SELECT id, type, content, source, importance, ts_ns, metadata_json, tags_json, access_count, last_accessed_ns, version FROM memories WHERE 1=1"
        params: list[Any] = []
        if memory_type:
            sql += " AND type=?"
            params.append(memory_type.value)
        sql += " ORDER BY ts_ns DESC LIMIT ?"
        params.append(limit)
        cursor = await db.execute(sql, params)
        rows = await cursor.fetchall()
        return [
            {
                "id": r["id"],
                "type": r["type"],
                "content": r["content"],
                "source": r["source"],
                "importance": r["importance"],
                "ts_ns": r["ts_ns"],
                "metadata": json.loads(r["metadata_json"]) if r["metadata_json"] else {},
                "tags": json.loads(r["tags_json"]) if r["tags_json"] else [],
                "access_count": r["access_count"],
                "last_accessed_ns": r["last_accessed_ns"],
                "version": r["version"],
            }
            for r in rows
        ]

    async def list_paginated(
        self,
        page: int = 1,
        page_size: int = 50,
        memory_type: Optional[MemoryType] = None,
    ) -> Dict[str, Any]:
        """分页查询记忆，返回 {items, total, page, page_size, pages}。"""
        db = await self._get_db()
        total = await self.count(memory_type)
        offset = (max(1, page) - 1) * page_size

        sql = f"SELECT {_MEM_COLUMNS} FROM memories WHERE 1=1"
        params: list[Any] = []
        if memory_type:
            sql += " AND type=?"
            params.append(memory_type.value)
        sql += " ORDER BY ts_ns DESC LIMIT ? OFFSET ?"
        params.extend([page_size, offset])

        cursor = await db.execute(sql, params)
        rows = await cursor.fetchall()

        items = []
        for r in rows:
            entry = row_to_entry(r)
            items.append(
                {
                    "id": entry.id,
                    "type": entry.memory_type.value,
                    "content": entry.content,
                    "source": entry.source,
                    "importance": entry.importance,
                    "timestamp": entry.timestamp,
                    "tags": entry.tags,
                    "access_count": entry.access_count,
                    "version": entry.version,
                }
            )

        pages = max(1, math.ceil(total / page_size))
        return {"items": items, "total": total, "page": page, "page_size": page_size, "pages": pages}

    async def get_type_counts(self) -> Dict[str, int]:
        """按类型统计记忆条目数量。"""
        db = await self._get_db()
        cursor = await db.execute("SELECT type, COUNT(*) as cnt FROM memories GROUP BY type")
        rows = await cursor.fetchall()
        return {r["type"]: r["cnt"] for r in rows}

    async def merge_memories(
        self,
        ids: list[int],
        merged_content: str,
        *,
        actor: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        extra_tags: Optional[list[str]] = None,
    ) -> int:
        """将多条记忆合并为一条：有效分最高者原地演进为合并文本，其余软标记并入。

        合并不消灭 id：keep 保留原 id 与全部外部指针（便签 mem:ID / 图谱溯源），
        drop 的 mem:ID 经 resolve 重定向到 keep。返回 keep id；
        可合并条目不足两条或无合法 drop 返回 0。
        """
        if not ids or not merged_content.strip():
            return 0
        from .evidence import is_protected

        mergeable: list[MemoryEntry] = []
        for i in dict.fromkeys(ids):
            entry = await self.get(i)
            if (
                entry is not None
                and entry.id is not None
                and not is_protected(entry)
                and entry.memory_type is not MemoryType.ENTITY
                and entry.source != GOAL_SOURCE
            ):
                mergeable.append(entry)
        if len(mergeable) < 2:
            return 0
        keep = max(mergeable, key=lambda e: self.compute_effective_score(e))
        drop_ids = [e.id for e in mergeable if e.id != keep.id and e.id is not None]
        result = await self.merge_into_keep(
            keep.id or 0,
            drop_ids,
            new_content=merged_content.strip(),
            actor=actor,
            metadata=metadata,
            extra_tags=extra_tags,
        )
        return result or 0

    async def cleanup_low_importance(self, threshold: float = 0.05, max_age_hours: float = 24 * 90) -> int:
        """清理极低重要性老记忆：移入归档（软删除，可 restore），而非物理删除。

        与 forget_weak_memories 保持一致的归档语义；物理删除只发生在
        purge_archived_memories 的归档超期清理。
        """
        db = await self._get_db()
        cutoff_ts = int((time.time() - max_age_hours * 3600) * 1e9)
        ids_cursor = await db.execute(
            f"SELECT {_MEM_COLUMNS} FROM memories WHERE importance < ? AND ts_ns < ? AND type != ?",
            (threshold, cutoff_ts, MemoryType.PERMANENT.value),
        )
        entries = [row_to_entry(row) for row in await ids_cursor.fetchall()]
        archived = 0
        async with self._tx(db):
            for entry in entries:
                if await self._archive_entry(db, entry, "极低重要性清理", actor="consolidator"):
                    archived += 1
        return archived

    # ------------------------------------------------------------------
    # 健康状态
    # ------------------------------------------------------------------

    async def get_health_status(self) -> Dict[str, Any]:
        """返回记忆系统综合健康状态。"""
        type_counts = await self.get_type_counts()
        index_status = await self.get_index_status()
        total = sum(type_counts.values())

        warn_threshold: int = _get_memory_config_value("memory_warn_threshold", 200)
        max_per_type: int = _get_memory_config_value("memory_max_per_type", 500)

        from .health import memory_warnings
        warnings = memory_warnings(type_counts)

        return {
            "total_memories": total,
            "type_counts": type_counts,
            "archived_memories": await self.count_archived(),
            "tombstones": await self.count_tombstones(),
            "warn_threshold": warn_threshold,
            "max_per_type": max_per_type,
            "warnings": warnings,
            "has_warnings": len(warnings) > 0,
            **index_status,
        }

    # ------------------------------------------------------------------
    # 文件/chunks 索引与 embedding 缓存（委托 FileIndexStore）
    # ------------------------------------------------------------------

    async def get_file(self, path: str) -> Optional[Dict[str, Any]]:
        return await self._files.get_file(path)

    async def upsert_file(self, path: str, hash_val: str, mtime_ns: int, size: int) -> None:
        await self._files.upsert_file(path, hash_val, mtime_ns, size)

    async def replace_file_index(
        self,
        path: str,
        hash_val: str,
        mtime_ns: int,
        size: int,
        chunks: list[Dict[str, Any]],
        links: list[NoteCitation] | None = None,
    ) -> int:
        """原子替换文件及其分块，失败时保留旧索引。"""
        return await self._files.replace_file_index(path, hash_val, mtime_ns, size, chunks, links)

    async def delete_file(self, path: str) -> None:
        """删除文件记录及其所有 chunks。"""
        await self._files.delete_file(path)

    async def list_files(self) -> list[Dict[str, Any]]:
        return await self._files.list_files()

    async def list_chunk_counts(self) -> Dict[str, int]:
        """返回每个已索引文件的 chunk 数量（path → count）。"""
        return await self._files.list_chunk_counts()

    async def upsert_chunks(self, chunks: list[Dict[str, Any]]) -> int:
        """批量写入 chunks（id 冲突时替换）。返回写入数量。"""
        return await self._files.upsert_chunks(chunks)

    async def delete_chunks_by_path(self, path: str) -> int:
        return await self._files.delete_chunks_by_path(path)

    async def search_chunks_vector(
        self,
        query_vec: list[float],
        limit: int = 10,
        min_score: float = 0.3,
        *,
        query: str = "",
    ) -> list[Dict[str, Any]]:
        """在 chunks 表中执行向量搜索：优先 sqlite-vec 索引，降级分批全表扫描。"""
        return await self._files.search_chunks_vector(query_vec, limit, min_score, query=query)

    async def search_chunks_fts(self, query: str, limit: int = 10) -> list[Dict[str, Any]]:
        """在 chunks_fts 中执行全文搜索。"""
        return await self._files.search_chunks_fts(query, limit)

    async def get_index_status(self) -> Dict[str, Any]:
        """返回文件索引的统计信息。"""
        return await self._files.get_index_status()

    async def get_cached_embedding(self, text_hash: str) -> Optional[list[float]]:
        return await self._files.get_cached_embedding(text_hash)

    async def get_cached_embeddings(self, text_hashes: list[str]) -> dict[str, list[float]]:
        return await self._files.get_cached_embeddings(text_hashes)

    async def put_cached_embedding(self, text_hash: str, vec: list[float]) -> None:
        await self._files.put_cached_embedding(text_hash, vec)

    async def clean_embedding_cache(self) -> int:
        """清理不再被 chunks 引用的过期 embedding 缓存。"""
        return await self._files.clean_embedding_cache()

    async def purge_audit_log(self, older_than_days: int = 30) -> int:
        """清理过期审计日志（表只追加，不清理会让每 tick 的汇总查询线性恶化）。"""
        db = await self._get_db()
        cutoff = int((time.time() - older_than_days * 86400) * 1e9)
        async with self._tx(db):
            cursor = await db.execute(
                "DELETE FROM memory_audit WHERE ts_ns < ?",
                (cutoff,),
            )
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------
    # Embedding 管理
    # ------------------------------------------------------------------

    async def count_pending_embeddings(self) -> Dict[str, int]:
        """统计待后台 worker 回填向量的行数（memories / chunks）。"""
        db = await self._get_db()
        mem = await fetch_count(db, "SELECT COUNT(*) FROM memories WHERE embedding_blob IS NULL")
        chunks = await fetch_count(db, "SELECT COUNT(*) FROM chunks WHERE embedding IS NULL")
        return {"memories": mem, "chunks": chunks}

    async def rebuild_embeddings(self) -> Dict[str, int]:
        """失效活跃与归档记忆、文档分块及缓存中的全部向量，供显式重建。

        后台 worker 只回填活跃记忆和分块；归档记忆恢复为活跃后再进入回填。
        """
        db = await self._get_db()
        mem = await fetch_count(db, "SELECT COUNT(*) FROM memories WHERE embedding_blob IS NOT NULL")
        archived = await fetch_count(db, "SELECT COUNT(*) FROM memories_archive WHERE embedding_blob IS NOT NULL")
        chunks = await fetch_count(db, "SELECT COUNT(*) FROM chunks WHERE embedding IS NOT NULL")
        async with self._tx(db):
            await db.execute("UPDATE memories SET embedding_blob=NULL")
            await db.execute("UPDATE memories_archive SET embedding_blob=NULL")
            await db.execute("UPDATE chunks SET embedding=NULL")
            await db.execute("DELETE FROM embedding_cache")
            await db.execute("DROP TABLE IF EXISTS memories_vec")
            await db.execute("DROP TABLE IF EXISTS chunks_vec")
        self._vec_dims = None
        return {"memories": mem, "archived": archived, "chunks": chunks}

    # ------------------------------------------------------------------
    # 工具错误追踪（委托 ToolErrorTracker）
    # ------------------------------------------------------------------

    async def record_tool_error(
        self,
        tool_name: str,
        error_type: str,
        error_msg: str,
        args_json: str = "{}",
        context: str = "",
    ) -> Optional[int]:
        """记录工具执行错误，返回记录 ID。"""
        return await self._tool_errors.record(tool_name, error_type, error_msg, args_json, context)

    async def get_tool_errors(
        self,
        tool_name: str = "",
        limit: int = 20,
        unresolved_only: bool = False,
    ) -> list[Dict[str, Any]]:
        """查询工具错误历史。"""
        return await self._tool_errors.get_errors(tool_name, limit, unresolved_only)

    async def get_tool_error_stats(self) -> list[Dict[str, Any]]:
        """按工具名统计错误次数。"""
        return await self._tool_errors.get_stats()

    async def resolve_tool_error(self, error_id: int) -> bool:
        """标记工具错误为已解决。"""
        return await self._tool_errors.resolve(error_id)
