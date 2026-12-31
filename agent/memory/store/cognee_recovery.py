"""Cognee 持久队列的初始化、单步升级与中断回收。映射和待清理文档由发布流程管理。"""

from __future__ import annotations

import time

import aiosqlite

SUPERSEDED_SQL = (
    "EXISTS (SELECT 1 FROM cognee_sync_queue AS newer WHERE newer.entry_kind=old.entry_kind "
    "AND newer.entry_id=old.entry_id AND newer.id>old.id)"
)


async def _upgrade_memory_queue(db: aiosqlite.Connection) -> None:
    """原地扩展只记录 memory_id 的队列，保留队列 ID、重试预算与已发布映射。"""
    if not db.in_transaction:
        await db.execute("BEGIN IMMEDIATE")
    await db.execute("ALTER TABLE cognee_sync_queue RENAME COLUMN memory_id TO entry_id")
    await db.execute("ALTER TABLE cognee_sync_queue ADD COLUMN entry_kind TEXT NOT NULL DEFAULT 'memory'")
    if await db.execute_fetchall("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cognee_memory_map'"):
        await db.execute(
            "INSERT OR IGNORE INTO cognee_entry_map(entry_kind, entry_id, dataset_name, dataset_id, data_id, synced_ns) "
            "SELECT 'memory', memory_id, dataset_name, dataset_id, data_id, synced_ns FROM cognee_memory_map"
        )


async def init_cognee_queue(db: aiosqlite.Connection) -> None:
    """在映射表就绪后、任何消费者启动前恢复队列。"""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS cognee_sync_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_kind TEXT NOT NULL DEFAULT 'memory',
            entry_id INTEGER NOT NULL,
            operation TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_retry_ns INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_ns INTEGER NOT NULL,
            updated_ns INTEGER NOT NULL
        );
    """)
    columns = await db.execute_fetchall("PRAGMA table_info(cognee_sync_queue)")
    if any(row["name"] == "memory_id" for row in columns):
        await _upgrade_memory_queue(db)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cognee_queue_ready ON cognee_sync_queue(status, next_retry_ns, id);"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_cognee_queue_source ON cognee_sync_queue(entry_kind, entry_id);"
    )
    # 旧库可能已把中断请求重置为 pending，首次开库同时清理这些被新版取代的请求。
    migrated = await db.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES('cognee_queue_coalesced','1')")
    if migrated.rowcount:
        await db.execute(f"DELETE FROM cognee_sync_queue AS old WHERE {SUPERSEDED_SQL}")
    await recover_interrupted(db)


async def recover_interrupted(
    db: aiosqlite.Connection, *, cutoff_ns: int = 2**63 - 1, queue_ids: list[int] | None = None,
) -> int:
    """回收超时项或指定批次尚未执行的认领。由调用方持有事务。"""
    where = "status='processing' AND updated_ns<=?"
    params = [cutoff_ns]
    if queue_ids is not None:
        if not queue_ids:
            return 0
        where += f" AND id IN ({','.join('?' for _ in queue_ids)})"
        params.extend(queue_ids)
    await db.execute(
        f"DELETE FROM cognee_sync_queue AS old WHERE {where} AND {SUPERSEDED_SQL}", params,
    )
    cursor = await db.execute(
        f"UPDATE cognee_sync_queue SET status='pending', updated_ns=? WHERE {where}", (time.time_ns(), *params),
    )
    return cursor.rowcount
