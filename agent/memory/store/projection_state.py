"""派生索引的持久化构建状态、权威快照与覆盖审计，不调用外部后端。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import aiosqlite
from pydantic import BaseModel, Field

from ..graph.store import GraphStore
from ..projection import PROJECTION_VERSION, memory_is_projectable
from ._shared import MEM_COLUMNS_NO_EMB, projection_content_hash, row_projection_payload
from .cognee_queue import CogneeSyncQueue
from .connection import MemoryConnectionManager

_STATE_KEY = "cognee_projection"


@dataclass(frozen=True, slots=True)
class ProjectionBaseline:
    """本批次写入前的原文、映射和未确认文档。仅在投影互斥窗口内复用。"""

    mappings: dict[int, dict[str, Any]]
    staged: dict[int, set[tuple[str, str]]]
    _memories: dict[int, sqlite3.Row]

    def memory_payload(self, entry_id: int) -> dict[str, Any] | None:
        row = self._memories.get(entry_id)
        return row_projection_payload(row) if row is not None else None

    def matches(self, queue_id: int, fingerprint: str) -> bool:
        mapping = self.mappings.get(queue_id)
        return mapping is not None and mapping.get("content_hash") == fingerprint and not self.staged.get(queue_id)


class ProjectionState(BaseModel):
    """格式与构建代际独立于依赖版本；旧数据集保留至人工清理。"""

    version: int = PROJECTION_VERSION
    phase: Literal["required", "requested", "scanning", "building", "verifying", "ready", "failed"] = "required"
    rebuild_requested: bool = False
    rebuild_from_scratch: bool = False
    root: str = ""
    base_prefix: str = ""
    namespace: str = ""
    previous_namespaces: list[str] = Field(default_factory=list)
    memory_cursor: int = 0
    graph_cursor: int = 0
    memory_scanned: bool = False
    graph_scanned: bool = False
    backup_path: str = ""
    counts: dict[str, int] = Field(default_factory=dict)
    verified: int = 0
    legacy_preserved: int = 0
    error: str = ""
    started_at: float = 0
    completed_at: float = 0


class ProjectionStateStore:
    """复用记忆库连接与写锁，状态和映射切换作为同一事务提交。"""

    def __init__(self, conn: MemoryConnectionManager, queue: CogneeSyncQueue, graph: GraphStore) -> None:
        self._conn = conn
        self._queue = queue
        self._graph = graph

    async def load(self) -> ProjectionState | None:
        db = await self._conn.get_db()
        row = await (await db.execute("SELECT value FROM schema_meta WHERE key=?", (_STATE_KEY,))).fetchone()
        return ProjectionState.model_validate_json(row[0]) if row else None

    async def save(self, state: ProjectionState) -> None:
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await self._save(db, state)

    @staticmethod
    async def _save(db: aiosqlite.Connection, state: ProjectionState) -> None:
        await db.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES(?,?)",
                         (_STATE_KEY, state.model_dump_json()))

    async def backup(self, backup: Path) -> None:
        """完整备份权威 SQLite，包含旧投影历史，并核验快照可读。"""
        db = await self._conn.get_db()
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.touch(exist_ok=False)
        # 单连接备份必须在无写事务时执行，持锁隔离其他业务事务。
        async with self._conn.write_lock:
            async with aiosqlite.connect(str(backup)) as target:
                task = asyncio.create_task(db.backup(target))
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
                row = await (await target.execute("PRAGMA quick_check")).fetchone()
                if row is None or row[0] != "ok":
                    raise RuntimeError("原生记忆快照完整性校验失败")

    async def begin(self, state: ProjectionState, backup: Path) -> None:
        """先完整备份权威 SQLite，再原子切换队列/映射；不修改原始内容表。"""
        await self.backup(backup)
        db = await self._conn.get_db()
        next_state = state.model_copy(update={
            "backup_path": str(backup), "phase": "scanning",
            "counts": await self._queue.eligible_counts(),
        })
        async with self._conn.tx(db):
            await db.execute("DELETE FROM cognee_sync_queue")
            await db.execute("DELETE FROM cognee_entry_map")
            await db.execute("DELETE FROM cognee_projection_attempts")
            await self._save(db, next_state)
        state.backup_path, state.phase, state.counts = next_state.backup_path, next_state.phase, next_state.counts

    async def scan_page(self, state: ProjectionState, limit: int = 100) -> ProjectionState:
        """崩溃后最多重复入队一页；指纹与稳定 ID 保证重试不会复制文档。"""
        kind = "memory" if not state.memory_scanned else "graph_node"
        cursor = state.memory_cursor if kind == "memory" else state.graph_cursor
        page = await self._queue.backfill_page(kind, cursor, limit)
        if kind == "memory":
            state.memory_cursor = page["after"]
            state.memory_scanned = page["scanned"] < limit
        else:
            state.graph_cursor = page["after"]
            state.graph_scanned = page["scanned"] < limit
        if state.memory_scanned and state.graph_scanned:
            state.phase = "building"
        await self.save(state)
        return state

    async def mappings(self) -> list[dict[str, Any]]:
        db = await self._conn.get_db()
        return [dict(r) for r in await (await db.execute("SELECT * FROM cognee_entry_map")).fetchall()]

    async def publication_baseline(self, queue_ids: list[int]) -> ProjectionBaseline:
        """读取限定批次的发布基线，不联结分片清单和未确认文档以免重复展开。"""
        db = await self._conn.get_db()
        ids = (json.dumps(queue_ids),)
        async with self._conn.write_lock:
            memories = await db.execute_fetchall(
                f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories WHERE id IN ("
                "SELECT entry_id FROM cognee_sync_queue WHERE entry_kind='memory' AND operation='upsert' "
                "AND id IN (SELECT value FROM json_each(?)))", ids,
            )
            mappings = await db.execute_fetchall(
                "SELECT q.id AS queue_id, m.* FROM cognee_sync_queue q "
                "JOIN cognee_entry_map m USING(entry_kind, entry_id) WHERE q.id IN (SELECT value FROM json_each(?))",
                ids,
            )
            attempts = await db.execute_fetchall(
                "SELECT q.id AS queue_id, a.dataset_name, a.data_id FROM cognee_sync_queue q "
                "JOIN cognee_projection_attempts a USING(entry_kind, entry_id) "
                "WHERE q.id IN (SELECT value FROM json_each(?))", ids,
            )
        staged: dict[int, set[tuple[str, str]]] = defaultdict(set)
        for row in attempts:
            staged[row["queue_id"]].add((row["dataset_name"], row["data_id"]))
        return ProjectionBaseline(
            {row["queue_id"]: dict(row) for row in mappings}, staged, {row["id"]: row for row in memories},
        )

    async def publication_sources(self) -> list[dict[str, Any]]:
        """无在途写入的权威映射用于提交验收；崩溃后未确认批次由稳定 ID 续跑。"""
        db = await self._conn.get_db()
        rows = await (await db.execute(
            "SELECT m.* FROM cognee_entry_map m WHERE NOT EXISTS ("
            "SELECT 1 FROM cognee_projection_attempts a WHERE a.entry_kind=m.entry_kind AND a.entry_id=m.entry_id)"
        )).fetchall()
        return [dict(row) for row in rows]

    async def preserved_sources(self) -> set[tuple[str, int]]:
        """映射必须能回到权威内容或明确的删除记录，不能仅凭旧映射认定无损。"""
        db = await self._conn.get_db()
        rows = await (await db.execute(
            "SELECT 'memory' AS kind,id FROM memories UNION SELECT 'memory',id FROM memories_archive "
            "UNION SELECT 'memory',memory_id FROM memories_tombstone UNION SELECT 'graph_node',id FROM graph_nodes "
            "UNION SELECT entry_kind,entry_id FROM cognee_sync_queue WHERE operation='delete'"
        )).fetchall()
        return {(str(row[0]), int(row[1])) for row in rows}

    async def legacy_source(self, kind: str, entry_id: int) -> dict[str, Any] | None:
        """读取原始身份，不沿合并链替换 ID，也不把已归档记录重新激活。"""
        db = await self._conn.get_db()
        return await self._legacy_source(db, kind, entry_id)

    @staticmethod
    async def _legacy_source(db: aiosqlite.Connection, kind: str, entry_id: int) -> dict[str, Any] | None:
        if kind == "graph_node":
            row = await (await db.execute(
                "SELECT node_key,node_type FROM graph_nodes WHERE id=?", (entry_id,),
            )).fetchone()
        elif kind == "memory":
            row = await (await db.execute(
                "SELECT type,content,'active' AS status FROM memories WHERE id=? "
                "UNION ALL SELECT type,content,'archived' FROM memories_archive WHERE id=? "
                "UNION ALL SELECT type,NULL,'tombstone' FROM memories_tombstone WHERE memory_id=? LIMIT 1",
                (entry_id, entry_id, entry_id),
            )).fetchone()
            if row is None:
                deletion = await (await db.execute(
                    "SELECT id,action,actor,ts_ns FROM memory_audit WHERE memory_id=? ORDER BY id DESC LIMIT 1",
                    (entry_id,),
                )).fetchone()
                if deletion is not None and deletion["action"] == "delete":
                    return {"content": None, "status": "deleted", "deletion_audit": {
                        "id": int(deletion["id"]), "actor": str(deletion["actor"]),
                        "ts_ns": int(deletion["ts_ns"]),
                    }}
        else:
            return None
        return dict(row) if row else None

    async def preserve_legacy_document(
        self, *, dataset_id: str, data_id: str, kind: str, entry_id: int,
        classification: str, document: dict[str, Any],
    ) -> None:
        """只追加历史原文及元数据；重试幂等，读回校验后才允许切换派生映射。"""
        payload = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            if await self._legacy_source(db, kind, entry_id) is None:
                raise RuntimeError(f"旧文档的原生来源已消失: {kind}:{entry_id}")
            await db.execute(
                "INSERT OR IGNORE INTO cognee_legacy_documents VALUES(?,?,?,?,?,?,?,?)",
                (dataset_id, data_id, digest, kind, entry_id, classification, payload, time.time_ns()),
            )
            row = await (await db.execute(
                "SELECT document_json FROM cognee_legacy_documents "
                "WHERE dataset_id=? AND data_id=? AND snapshot_hash=?", (dataset_id, data_id, digest),
            )).fetchone()
            if row is None or row[0] != payload:
                raise RuntimeError(f"旧文档留存校验失败: {data_id}")

    async def stage(self, documents: list[tuple[str, int, str, str]]) -> None:
        """一次原生事务记录本组稳定目标；新增与退役均可在发布后幂等确认。"""
        if not documents:
            return
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await db.executemany("INSERT OR IGNORE INTO cognee_projection_attempts VALUES(?,?,?,?)", documents)

    async def staged(self, kind: str = "", entry_id: int = 0) -> list[dict[str, Any]]:
        db = await self._conn.get_db()
        sql = "SELECT * FROM cognee_projection_attempts"
        cursor = await db.execute(sql + " WHERE entry_kind=? AND entry_id=?", (kind, entry_id)) if kind else await db.execute(sql)
        return [dict(row) for row in await cursor.fetchall()]

    @staticmethod
    async def _revision(db: aiosqlite.Connection) -> int:
        row = await (await db.execute("SELECT value FROM schema_meta WHERE key='projection_revision'")).fetchone()
        if row is None:
            raise RuntimeError("缺少投影审计版本，拒绝切换索引")
        return int(row[0])

    async def audit(self) -> dict[str, Any]:
        """锁外核对逐条指纹；两端版本相同才是可用于切换的一致审计。"""
        db = await self._conn.get_db()
        async with self._conn.write_lock:
            revision = await self._revision(db)
        expected: dict[tuple[str, int], str] = {}
        rows = await db.execute_fetchall(f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories")
        for row in rows:
            entry_id = int(row["id"])
            payload = row_projection_payload(row)
            if memory_is_projectable(payload):
                expected[("memory", entry_id)] = projection_content_hash(payload)
        nodes = await (await db.execute("SELECT id FROM graph_nodes WHERE archived=0")).fetchall()
        for row in nodes:
            projection = await self._graph.render_node_projection(int(row["id"]))
            if projection is not None:
                expected[("graph_node", int(row["id"]))] = projection[1]
        mappings = {(str(r["entry_kind"]), int(r["entry_id"])): r for r in await self.mappings()}
        mismatches = [f"{kind}:{entry_id}" for (kind, entry_id), fingerprint in expected.items()
                      if (kind, entry_id) not in mappings
                      or mappings[(kind, entry_id)]["content_hash"] != fingerprint]
        extra = [f"{kind}:{entry_id}" for kind, entry_id in mappings.keys() - expected.keys()]
        status = await self._queue.get_status()
        async with self._conn.write_lock:
            consistent = revision == await self._revision(db)
        return {"revision": revision, "consistent": consistent, "expected": len(expected), "mapped": len(mappings), "missing_or_stale": mismatches,
                "extra": extra, "pending": status["pending"], "failed": status["failed"]}

    async def repair_coverage(self, state: ProjectionState, audit: dict[str, Any]) -> int:
        """按一致审计补入缺失或过期投影；队列与状态原子提交，不改源内容及既有映射。"""
        if not audit["consistent"]:
            raise ValueError("原生数据正在变化，请重新执行覆盖修复")
        if audit["extra"]:
            raise ValueError("存在多余映射，需要先核对来源；覆盖修复不会自动删除数据")
        if not audit["missing_or_stale"]:
            raise ValueError("未发现原生覆盖差异；请检查后端验收错误，不能跳过验收")
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            persisted = await self.load()
            if (persisted is None or persisted.namespace != state.namespace or persisted.phase != "failed"
                    or persisted.rebuild_requested or not persisted.memory_scanned or not persisted.graph_scanned):
                raise ValueError("构建状态已变化，请刷新后重试")
            if audit["revision"] != await self._revision(db):
                raise ValueError("审计后原生数据已变化，请重新执行覆盖修复")
            for reference in audit["missing_or_stale"]:
                kind, raw_id = reference.split(":", 1)
                entry_id = int(raw_id)
                if kind == "memory":
                    row = await (await db.execute(
                        f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories WHERE id=?", (entry_id,),
                    )).fetchone()
                    if row is None:
                        raise ValueError("待修复记忆已不存在，请重新审计")
                    payload = row_projection_payload(row)
                elif kind == "graph_node":
                    payload = {"node_id": entry_id}
                else:
                    raise ValueError(f"不支持的投影类型: {kind}")
                await self._queue.enqueue_sync(db, entry_id, "upsert", payload, entry_kind=kind)
            resumed = state.model_copy(update={"phase": "building", "error": "", "verified": 0, "completed_at": 0.0})
            await self._save(db, resumed)
        state.phase, state.error, state.verified, state.completed_at = "building", "", 0, 0.0
        return len(audit["missing_or_stale"])

    async def finish(self, state: ProjectionState, verified: int, *, revision: int) -> bool:
        """以常数时间持锁比较审计版本；后端验收期间的任何新写入都会推迟切换。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            if revision != await self._revision(db):
                return False
            state.phase = "ready"
            state.verified = verified
            state.error = ""
            state.completed_at = time.time()
            await self._save(db, state)
        return True
