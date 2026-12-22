"""会话后台维护。写事务与窗口失效由 SqliteBackend 统一管理。"""

from __future__ import annotations

import time
from collections.abc import Sequence

import aiosqlite

from agent.messages import build_entity_scope

from .conversation_visibility import PENDING_RECEIPT

_NEEDS_VECTOR = "memory_excluded=0 AND embedding_blob IS NULL AND role IN ('user','assistant')"


async def init_message_indexes(db: aiosqlite.Connection, columns: set[str]) -> None:
    """补齐旧库缺失的消息列，再创建只覆盖待处理行的索引。"""
    if "trigger_mind" not in columns:
        await db.execute("ALTER TABLE conversation_messages ADD COLUMN trigger_mind INTEGER NOT NULL DEFAULT 0")
    if "reply_pending" not in columns:
        await _upgrade_reply_progress(db)
    if "media_json" not in columns:
        await db.execute("ALTER TABLE conversation_messages ADD COLUMN media_json TEXT NOT NULL DEFAULT ''")
    if "embedding_blob" not in columns:
        await db.execute("ALTER TABLE conversation_messages ADD COLUMN embedding_blob BLOB")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_reply_pending ON conversation_messages(ts_ns) WHERE reply_pending=1"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_source ON conversation_messages(scope_type,scope_id) "
        "WHERE reply_pending=1"
    )
    await db.execute(
        f"CREATE INDEX IF NOT EXISTS idx_embedding_queue ON conversation_messages(ts_ns) WHERE {_NEEDS_VECTOR}"
    )


def embedding_filter(
    max_age_days: int, scope_type: str = "", scope_id: str = "",
) -> tuple[str, list[str | int]]:
    """计数和消费使用相同的索引条件与回执状态。"""
    conditions = [_NEEDS_VECTOR, f"NOT ({PENDING_RECEIPT})"]
    params: list[str | int] = []
    if scope_type and scope_id:
        conditions.append("scope_type=? AND scope_id=?")
        params.extend((scope_type, scope_id))
    if max_age_days > 0:
        conditions.append("ts_ns>=?")
        params.append(time.time_ns() - max_age_days * 86_400 * 10**9)
    return " AND ".join(conditions), params


async def sweep_empty(
    db: aiosqlite.Connection, cutoff_ns: int,
) -> tuple[list[tuple[str, str]], dict[str, int]]:
    """同一写事务内锁定过期会话集合，所有关联表共用这组键。"""
    await db.execute("BEGIN IMMEDIATE")
    async with db.execute("""
        SELECT scope_type, scope_id FROM conversation_messages
        GROUP BY scope_type, scope_id
        HAVING MAX(role='user')=0 AND MAX(ts_ns) < ?
    """, (cutoff_ns,)) as cursor:
        scopes = [(row[0], row[1]) for row in await cursor.fetchall()]
    report = {"scopes": len(scopes), "messages": 0, "summaries": 0, "checkpoints": 0}
    if scopes:
        keys = [(build_entity_scope(kind, "", sid),) for kind, sid in scopes]
        for name, table, where, params in (
            ("summaries", "conversation_summary", "scope_type=? AND scope_id=?", scopes),
            ("checkpoints", "reply_checkpoints", "scope_key=?", keys),
            ("reply_tool_journal", "reply_tool_journal", "scope_key=?", keys),
            ("messages", "conversation_messages", "scope_type=? AND scope_id=?", scopes),
        ):
            deleted = await db.executemany(f"DELETE FROM {table} WHERE {where}", params)
            report[name] = deleted.rowcount
    return scopes, report


async def save_embeddings(
    db: aiosqlite.Connection, rows: Sequence[tuple[int, str]], vectors: Sequence[list[float]],
) -> int:
    """计算期间可并发编辑或回填，只写入原文仍一致的空位。"""
    from agent.memory.memory_utils import pack_embedding

    updates = [(pack_embedding(vec), row_id, content)
               for (row_id, content), vec in zip(rows, vectors, strict=True) if vec]
    if not updates:
        return 0
    cursor = await db.executemany(
        "UPDATE conversation_messages SET embedding_blob=? "
        "WHERE id=? AND content=? AND memory_excluded=0 AND embedding_blob IS NULL", updates,
    )
    return cursor.rowcount


async def _upgrade_reply_progress(db: aiosqlite.Connection) -> None:
    """旧库只继承原恢复规则能够确认的末行，避免把历史对话重新派发。"""
    from agent.context.message_schema import is_genuine_user_message

    await db.execute("SAVEPOINT reply_progress")
    try:
        await db.execute("ALTER TABLE conversation_messages ADD COLUMN reply_pending INTEGER NOT NULL DEFAULT 0")
        async with db.execute("""
            SELECT id, substr(content, 1, 600) FROM conversation_messages
            WHERE role='user' AND trigger_mind=1 AND id IN (
                SELECT MAX(id) FROM conversation_messages GROUP BY scope_type, scope_id
            )
        """) as cursor:
            pending = [(r[0],) async for r in cursor
                       if is_genuine_user_message({"role": "user", "content": r[1]})]
        await db.executemany("UPDATE conversation_messages SET reply_pending=1 WHERE id=?", pending)
    except BaseException:
        await db.execute("ROLLBACK TO reply_progress")
        raise
    finally:
        await db.execute("RELEASE reply_progress")
