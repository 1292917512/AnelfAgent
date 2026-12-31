"""Cognee 异步投影队列：记忆/关系节点变更 → cognee 知识图谱的持久化 outbox。

写路径在业务事务内调用 enqueue_sync 压缩入队；后台 worker 经
claim_batch / complete / fail 消费；reset/retry/backfill 供管理接口使用。
连接与事务均由 MemoryConnectionManager 提供，本模块不自建连接。

条目类型（entry_kind）：memory（记忆，entry_id=memories.id）/
graph_node（关系图谱节点，entry_id=graph_nodes.id）。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any, Dict, Optional

import aiosqlite

from core.log import log

from ..projection import memory_is_projectable
from ._shared import MEM_COLUMNS_NO_EMB, projection_content_hash, row_projection_payload
from .cognee_recovery import SUPERSEDED_SQL, recover_interrupted
from .connection import MemoryConnectionManager, fetch_count

# 投影条目类型
ENTRY_KIND_MEMORY = "memory"
ENTRY_KIND_GRAPH_NODE = "graph_node"


class CogneeSyncQueue:
    """cognee_sync_queue + cognee_entry_map 两张表的全部读写。"""

    def __init__(self, conn: MemoryConnectionManager) -> None:
        self._conn = conn
        self._projection_enabled = False

    def set_enabled(self, enabled: bool) -> None:
        """启用或禁用 Cognee 持久化投影队列。"""
        self._projection_enabled = enabled

    @property
    def enabled(self) -> bool:
        return self._projection_enabled

    async def enqueue_related_nodes(
        self, db: aiosqlite.Connection, entry_id: int, *, verified_version: int | None = None,
    ) -> None:
        """原文投影相同时，只撤回因版本变动失去核验基线的关系。"""
        if not self._projection_enabled:
            return
        sql = "SELECT subject_id,object_id FROM graph_edges WHERE source_memory_id=? AND archived=0"
        params = [entry_id]
        if verified_version is not None:
            sql += (" AND json_extract(metadata_json,'$.verification.status')='verified'"
                    " AND json_extract(metadata_json,'$.verification.source_version')=?")
            params.append(verified_version)
        rows = await (await db.execute(sql, params)).fetchall()
        for node_id in sorted({int(node) for row in rows for node in row}):
            await self.enqueue_sync(db, node_id, "upsert", {"node_id": node_id}, entry_kind=ENTRY_KIND_GRAPH_NODE)

    async def enqueue_sync(
        self,
        db: aiosqlite.Connection,
        entry_id: int,
        operation: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        entry_kind: str = ENTRY_KIND_MEMORY,
        force: bool = False,
        previous_version: int | None = None,
    ) -> None:
        """在当前事务中追加 Cognee 投影操作，并压缩尚未执行的旧操作。

        内容未变的 upsert 在此直接跳过（指纹与上次成功同步一致 =
        投影已是最新），避免 importance 漂移等无效变更逐条重跑图谱
        抽取；backfill 等显式修复路径经 force=True 绕过判重。
        """
        if not self._projection_enabled or entry_id <= 0:
            return
        unchanged = (
            operation == "upsert"
            and not force
            and entry_kind == ENTRY_KIND_MEMORY
            and payload is not None
            and memory_is_projectable(payload)
            and await self._already_projected(db, entry_id, payload)
        )
        if entry_kind == ENTRY_KIND_MEMORY and (not unchanged or previous_version is not None):
            await self.enqueue_related_nodes(db, entry_id, verified_version=previous_version if unchanged else None)
        if unchanged:
            await db.execute(
                "DELETE FROM cognee_sync_queue "
                "WHERE entry_kind=? AND entry_id=? AND status IN ('pending', 'failed')",
                (entry_kind, entry_id),
            )
            return
        if (
            operation == "upsert"
            and entry_kind == ENTRY_KIND_MEMORY
            and payload
            and not memory_is_projectable(payload)
        ):
            # 计划、已失效或已合并条目退出活跃图谱；在途任务也必须后续删除。
            cursor = await db.execute(
                "SELECT data_id FROM cognee_entry_map WHERE entry_kind=? AND entry_id=?",
                (entry_kind, entry_id),
            )
            mapping_row = await cursor.fetchone()
            staged = await (await db.execute(
                "SELECT 1 FROM cognee_projection_attempts WHERE entry_kind=? AND entry_id=? LIMIT 1",
                (entry_kind, entry_id),
            )).fetchone()
            processing = await (await db.execute(
                "SELECT 1 FROM cognee_sync_queue WHERE entry_kind=? AND entry_id=? "
                "AND status='processing' LIMIT 1", (entry_kind, entry_id),
            )).fetchone()
            if (not mapping_row or not mapping_row["data_id"]) and processing is None and staged is None:
                await db.execute(
                    "DELETE FROM cognee_sync_queue "
                    "WHERE entry_kind=? AND entry_id=? AND status IN ('pending', 'failed')",
                    (entry_kind, entry_id),
                )
                return
            operation, payload = "delete", None
        now_ns = time.time_ns()
        if force:
            payload = {**(payload or {}), "force": True}
        await db.execute(
            "DELETE FROM cognee_sync_queue "
            "WHERE entry_kind=? AND entry_id=? AND status IN ('pending', 'failed')",
            (entry_kind, entry_id),
        )
        await db.execute(
            "INSERT INTO cognee_sync_queue"
            "(entry_kind, entry_id, operation, payload_json, status, attempts, next_retry_ns, "
            "last_error, created_ns, updated_ns) VALUES(?,?,?,?,'pending',0,0,'',?,?)",
            (
                entry_kind,
                entry_id,
                operation,
                json.dumps(payload or {}, ensure_ascii=False),
                now_ns,
                now_ns,
            ),
        )

    async def _already_projected(
        self,
        db: aiosqlite.Connection,
        entry_id: int,
        payload: Dict[str, Any],
    ) -> bool:
        """upsert 负载与上次成功同步的指纹一致时视为已投影。

        在途批次（processing）持有更新版本的负载并会在完成时覆写映射，
        此时不得跳过——内容回退到已同步版本的入队必须照常排队。
        """
        fingerprint = projection_content_hash(payload)
        if not fingerprint:
            return False
        if await (await db.execute(
            "SELECT 1 FROM cognee_projection_attempts WHERE entry_kind=? AND entry_id=? LIMIT 1",
            (ENTRY_KIND_MEMORY, entry_id),
        )).fetchone():
            return False
        cursor = await db.execute(
            "SELECT content_hash FROM cognee_entry_map "
            "WHERE entry_kind=? AND entry_id=?",
            (ENTRY_KIND_MEMORY, entry_id),
        )
        row = await cursor.fetchone()
        if not row or str(row["content_hash"] or "") != fingerprint:
            return False
        cursor = await db.execute(
            "SELECT 1 FROM cognee_sync_queue "
            "WHERE entry_kind=? AND entry_id=? AND status='processing' LIMIT 1",
            (ENTRY_KIND_MEMORY, entry_id),
        )
        return await cursor.fetchone() is None

    async def claim_batch(self, limit: int, *, withdrawals_only: bool = False) -> list[Dict[str, Any]]:
        """领取一批可执行投影任务，避免同进程重复消费。"""
        db = await self._conn.get_db()
        now_ns = time.time_ns()
        operations = "AND operation='delete' " if withdrawals_only else ""
        async with self._conn.tx(db):
            cursor = await db.execute(
                "SELECT id, entry_kind, entry_id, operation, payload_json, attempts, last_error "
                "FROM cognee_sync_queue WHERE status='pending' AND next_retry_ns<=? "
                f"{operations}ORDER BY id LIMIT ?", (now_ns, max(1, limit)),
            )
            rows = await cursor.fetchall()
            if not rows:
                return []
            ids = [int(row["id"]) for row in rows]
            placeholders = ",".join("?" for _ in ids)
            await db.execute(
                f"UPDATE cognee_sync_queue SET status='processing', updated_ns=? "
                f"WHERE status='pending' AND id IN ({placeholders})",
                (now_ns, *ids),
            )
        result: list[Dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
            except (json.JSONDecodeError, TypeError):
                payload = {}
            result.append({
                "queue_id": int(row["id"]),
                "entry_kind": str(row["entry_kind"]),
                "entry_id": int(row["entry_id"]),
                "operation": str(row["operation"]),
                "payload": payload,
                "attempts": int(row["attempts"]),
                "last_error": str(row["last_error"] or ""),
            })
        return result

    async def release(self, queue_ids: list[int]) -> None:
        """归还因冷却未执行的在途项，不增加次数或复活已被更新取代的请求。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await recover_interrupted(db, queue_ids=queue_ids)

    async def requeue_stale(self, stale_after_seconds: float = 900.0) -> int:
        """回收卡死的投影任务：processing 超过阈值时间的重置为 pending。

        worker 认领后若进程退出或任务被取消，条目会永远卡在 processing。
        有后续变更时由新条目接管未确认文档，否则复用原条目及失败次数。
        """
        db = await self._conn.get_db()
        cutoff_ns = time.time_ns() - int(stale_after_seconds * 1e9)
        async with self._conn.tx(db):
            requeued = await recover_interrupted(db, cutoff_ns=cutoff_ns)
        if requeued:
            log(f"Cognee 投影队列回收卡死任务: {requeued} 条", "WARNING", tag="思维")
        return requeued

    async def complete(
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
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            # 先删队列条目并确认其存在：reset 已清空队列时
            # rowcount 为 0，跳过映射写入，防止在途 worker 复活刚清掉的映射
            cursor = await db.execute(
                "DELETE FROM cognee_sync_queue WHERE id=?", (queue_id,),
            )
            if (cursor.rowcount or 0) == 0:
                return
            if delete_mapping:
                await db.execute(
                    "DELETE FROM cognee_entry_map WHERE entry_kind=? AND entry_id=?",
                    (entry_kind, entry_id),
                )
            elif dataset_name:
                await db.execute(
                    "INSERT OR REPLACE INTO cognee_entry_map"
                    "(entry_kind, entry_id, dataset_name, dataset_id, data_id, synced_ns, "
                    "content_hash, documents_json) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        entry_kind, entry_id, dataset_name, dataset_id, data_id,
                        time.time_ns(), content_hash, documents_json,
                    ),
                )
            if delete_mapping or dataset_name:
                await db.execute("DELETE FROM cognee_projection_attempts WHERE entry_kind=? AND entry_id=?",
                                 (entry_kind, entry_id))

    async def fail(
        self,
        queue_id: int,
        error: str,
        *,
        max_retries: int,
        retry_delay_seconds: float,
    ) -> None:
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            # 在途写入失败时，新版内容或撤回可能已经入队，旧任务不能在其后重放。
            await db.execute(
                f"DELETE FROM cognee_sync_queue AS old WHERE old.id=? AND {SUPERSEDED_SQL}",
                (queue_id,),
            )
            now = time.time_ns()
            next_retry_ns = now + int(max(0.5, retry_delay_seconds) * 1e9)
            await db.execute(
                "UPDATE cognee_sync_queue SET status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END, "
                "attempts=attempts+1, next_retry_ns=?, "
                "last_error=?, updated_ns=? WHERE id=?",
                (max_retries, next_retry_ns, error[:1000], now, queue_id),
            )

    async def get_mapping(
        self,
        entry_id: int,
        *,
        entry_kind: str = ENTRY_KIND_MEMORY,
    ) -> Optional[Dict[str, Any]]:
        db = await self._conn.get_db()
        cursor = await db.execute(
            "SELECT entry_kind, entry_id, dataset_name, dataset_id, data_id, synced_ns, "
            "content_hash, documents_json FROM cognee_entry_map WHERE entry_kind=? AND entry_id=?",
            (entry_kind, entry_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_status(self) -> Dict[str, int]:
        snapshot = await self.activity()
        return {key: int(snapshot[key]) for key in ("pending", "failed", "synced")}

    async def activity(self) -> dict[str, Any]:
        """一次 SQLite 快照读取队列、映射和错误，避免跨查询状态不一致。"""
        db = await self._conn.get_db()
        row = await (await db.execute(
            "SELECT COUNT(CASE WHEN status IN ('pending','processing') THEN 1 END) AS pending, "
            "COUNT(CASE WHEN status='failed' THEN 1 END) AS failed, "
            "COUNT(CASE WHEN status='processing' THEN 1 END) AS processing, "
            "COUNT(CASE WHEN attempts>0 AND status IN ('pending','processing') THEN 1 END) AS retrying, "
            "MIN(CASE WHEN status='pending' AND attempts>0 THEN next_retry_ns END) AS next_retry_ns, "
            "(SELECT COUNT(*) FROM cognee_entry_map) AS synced, "
            "(SELECT last_error FROM cognee_sync_queue WHERE last_error<>'' "
            "ORDER BY updated_ns DESC LIMIT 1) AS last_error FROM cognee_sync_queue"
        )).fetchone()
        return {
            **{key: int(row[key]) if row else 0 for key in ("pending", "failed", "synced", "processing", "retrying")},
            "next_retry_at": int(row["next_retry_ns"] or 0) / 1e9 if row else 0,
            "last_error": str(row["last_error"] or "") if row else "",
        }

    async def issues(self, after: int, limit: int) -> list[dict[str, Any]]:
        """按稳定编号读出失败与退避中的条目，不读取原文负载。"""
        db = await self._conn.get_db()
        rows = await (await db.execute(
            "SELECT q.id AS queue_id, q.entry_kind, q.entry_id, q.operation, q.status, q.attempts, "
            "q.updated_ns, q.last_error, m.id AS memory_id, n.node_key FROM cognee_sync_queue q "
            "LEFT JOIN memories m ON q.entry_kind='memory' AND m.id=q.entry_id "
            "LEFT JOIN graph_nodes n ON q.entry_kind='graph_node' AND n.id=q.entry_id "
            "WHERE q.id>? AND q.attempts>0 ORDER BY q.id LIMIT ?",
            (after, limit),
        )).fetchall()
        return [dict(row) for row in rows]

    async def resolve_issue(self, queue_id: int, revision: int, *, skip: bool) -> bool:
        """只处理查阅时的同一次失败，保留映射和未确认的后端清理目标。"""
        db = await self._conn.get_db()
        match = "WHERE id=? AND updated_ns=? AND attempts>0 AND status IN ('pending','failed')"
        async with self._conn.tx(db):
            if skip:
                cursor = await db.execute(
                    f"DELETE FROM cognee_sync_queue {match} AND operation='upsert'", (queue_id, revision),
                )
            else:
                cursor = await db.execute(
                    "UPDATE cognee_sync_queue SET status='pending', attempts=0, "
                    f"next_retry_ns=0, last_error='', updated_ns=? {match}",
                    (time.time_ns(), queue_id, revision),
                )
        return cursor.rowcount == 1

    async def reset(self) -> Dict[str, int]:
        """清空 cognee 投影队列与 ID 映射（清空重建 cognee 数据前调用）。

        映射指向已被 prune 的 cognee 数据，不清理会导致重建时对陈旧 ID
        执行删除而产生批量伪失败；队列清零使状态计数从新一轮重建起算。
        """
        db = await self._conn.get_db()
        queued = await fetch_count(db, "SELECT COUNT(*) FROM cognee_sync_queue")
        mapped = await fetch_count(db, "SELECT COUNT(*) FROM cognee_entry_map")
        async with self._conn.tx(db):
            await db.execute("DELETE FROM cognee_sync_queue")
            await db.execute("DELETE FROM cognee_entry_map")
            await db.execute("DELETE FROM cognee_projection_attempts")
        return {"queue": queued, "mappings": mapped}

    async def retry_failed(self) -> int:
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            cursor = await db.execute(
                "UPDATE cognee_sync_queue SET status='pending', attempts=0, "
                "next_retry_ns=0, last_error='', updated_ns=? WHERE status='failed'",
                (time.time_ns(),),
            )
        return cursor.rowcount or 0

    async def resume_failed(self, before_ns: int, eligible: Callable[[str], bool], limit: int) -> int:
        """按旧版本恢复符合条件的失败写入，保留预算。筛选时不持有写锁、不读取正文。"""
        db = await self._conn.get_db()
        selected: list[tuple[int, int]] = []
        async with db.execute(
            "SELECT id, updated_ns, last_error FROM cognee_sync_queue "
            "WHERE status='failed' AND operation='upsert' AND updated_ns<? ORDER BY id", (before_ns,),
        ) as rows:
            async for row in rows:
                if eligible(row["last_error"]):
                    selected.append((row["id"], row["updated_ns"]))
                    if len(selected) >= limit:
                        break
        if not selected:
            return 0
        async with self._conn.tx(db):
            now = time.time_ns()
            cursor = await db.executemany(
                "UPDATE cognee_sync_queue SET status='pending', next_retry_ns=0, updated_ns=? "
                "WHERE id=? AND updated_ns=? AND status='failed'",
                [(now, *item) for item in selected],
            )
        return cursor.rowcount

    async def enqueue_backfill(self, *, limit: int = 0) -> int:
        """回填活跃记忆与关系节点；原始归档、计划、合并行不进入活跃索引。"""
        if not self._projection_enabled:
            return 0
        count = 0
        for kind in (ENTRY_KIND_MEMORY, ENTRY_KIND_GRAPH_NODE):
            after = 0
            while limit <= 0 or count < limit:
                size = min(100, limit - count) if limit > 0 else 100
                page = await self.backfill_page(kind, after, size)
                count += page["queued"]
                after = page["after"]
                if page["scanned"] < size:
                    break
        return count

    async def backfill_page(self, kind: str, after: int, limit: int = 100) -> dict[str, int]:
        """按主键分页，读取与入队共用事务，避免旧快照覆盖并发更新。"""
        if kind not in (ENTRY_KIND_MEMORY, ENTRY_KIND_GRAPH_NODE):
            raise ValueError("未知投影类型")
        if not self.enabled:
            raise RuntimeError("投影变更记录未启用")
        db = await self._conn.get_db()
        queued = 0
        async with self._conn.tx(db):
            sql = (f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories WHERE id>? ORDER BY id LIMIT ?"
                   if kind == ENTRY_KIND_MEMORY else
                   "SELECT id FROM graph_nodes WHERE archived=0 AND id>? ORDER BY id LIMIT ?")
            rows = list(await (await db.execute(sql, (after, max(1, limit)))).fetchall())
            for row in rows:
                after = int(row["id"])
                payload = row_projection_payload(row) if kind == ENTRY_KIND_MEMORY else {"node_id": after}
                if kind == ENTRY_KIND_MEMORY and not memory_is_projectable(payload):
                    continue
                await self.enqueue_sync(db, after, "upsert", payload, entry_kind=kind, force=True)
                queued += 1
        return {"after": after, "scanned": len(rows), "queued": queued}

    async def eligible_counts(self) -> dict[str, int]:
        """预览与实际回填使用同一资格判定。"""
        db = await self._conn.get_db()
        rows = await db.execute_fetchall("SELECT source,importance,metadata_json FROM memories")
        memories = excluded = 0
        for row in rows:
            if memory_is_projectable({
                "source": row["source"], "importance": row["importance"],
                "metadata": json.loads(row["metadata_json"] or "{}"),
            }):
                memories += 1
            else:
                excluded += 1
        graph = await fetch_count(db, "SELECT COUNT(*) FROM graph_nodes WHERE archived=0")
        return {"memories": memories, "graph_nodes": graph, "excluded_memories": excluded}
