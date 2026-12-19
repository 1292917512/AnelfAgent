"""会话长期记忆边界和 Web 入站回执，复用主库写锁与原消息行。"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import AsyncContextManager, Literal, TypedDict

import aiosqlite

from agent.messages import build_entity_scope, build_scope_id, parse_entity_scope

MemoryMode = Literal["normal", "read-only", "off"]


class Receipt(TypedDict):
    status: str
    row_id: int | None
    turn_id: str


class RequestConflict(ValueError):
    """客户端沿用旧消息编号提交了不同的内容。"""


async def init_session_state(db: aiosqlite.Connection, columns: set[str]) -> None:
    if "memory_excluded" not in columns:
        await db.execute("ALTER TABLE conversation_messages ADD COLUMN memory_excluded INTEGER NOT NULL DEFAULT 0")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_excluded_memory ON conversation_messages(id) WHERE memory_excluded=1")
    await db.execute("""CREATE TABLE IF NOT EXISTS session_memory (
        scope TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('read-only','off'))
    )""")
    await db.execute("""CREATE TABLE IF NOT EXISTS chat_receipts (
        scope TEXT NOT NULL, cid TEXT NOT NULL, fingerprint TEXT NOT NULL,
        created_ns INTEGER NOT NULL, row_id INTEGER UNIQUE, status TEXT NOT NULL, turn_id TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(scope,cid)
    )""")
    await db.execute("""CREATE TRIGGER IF NOT EXISTS remove_chat_receipt AFTER DELETE ON conversation_messages
        BEGIN DELETE FROM chat_receipts WHERE row_id=OLD.id; END""")
    await db.execute("UPDATE chat_receipts SET status='unknown' WHERE status IN ('queued','running')")
    await db.execute("DELETE FROM chat_receipts WHERE row_id IS NULL AND created_ns<?",
                     (time.time_ns() - 86400 * 10**9,))


class SessionState:
    def __init__(self, connection: Callable[[], Awaitable[aiosqlite.Connection]],
                 writer: Callable[[], AsyncContextManager[aiosqlite.Connection]]) -> None:
        self._connection = connection
        self._writer = writer
        self.has_exclusions = False
        self._modes: dict[str, MemoryMode] = {}

    async def load(self, db: aiosqlite.Connection) -> None:
        self.has_exclusions = bool(await db.execute_fetchall(
            "SELECT id FROM conversation_messages WHERE memory_excluded=1 LIMIT 1",
        ))
        self._modes = {row[0]: row[1] for row in await db.execute_fetchall("SELECT scope,mode FROM session_memory")}

    def known_mode(self, scope: str) -> MemoryMode:
        return self._modes.get(scope, "normal")

    async def mode(self, scope: str) -> MemoryMode:
        db = await self._connection()
        async with db.execute("SELECT mode FROM session_memory WHERE scope=?", (scope,)) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else "normal"

    async def set_mode(self, scope: str, mode: MemoryMode) -> None:
        async with self._writer() as db:
            if mode == "normal":
                await db.execute("DELETE FROM session_memory WHERE scope=?", (scope,))
            else:
                await db.execute("INSERT OR REPLACE INTO session_memory(scope,mode) VALUES(?,?)", (scope, mode))
            await db.commit()
            if mode == "normal":
                self._modes.pop(scope, None)
            else:
                self._modes[scope] = mode

    async def exclude_pending(self, scope: str, ids: frozenset[int]) -> None:
        """将本轮决定不沉淀的原文从后续提取与历史向量队列排除。"""
        kind, adapter, base, session = parse_entity_scope(scope)
        sid = build_scope_id(adapter, base, "#" + session if session else "")
        async with self._writer() as db:
            self.has_exclusions = True
            await db.executemany(
                "UPDATE conversation_messages SET memory_excluded=1,embedding_blob=NULL "
                "WHERE id=? AND scope_type=? AND scope_id=? AND role='user' AND reply_pending=1",
                [(rid, kind, sid) for rid in ids],
            )
            await db.commit()

    async def excluded(self, ids: tuple[int, ...]) -> frozenset[int]:
        if not self.has_exclusions or not ids:
            return frozenset()
        import json

        db = await self._connection()
        rows = await db.execute_fetchall(
            "SELECT id FROM conversation_messages WHERE memory_excluded=1 AND id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        return frozenset(row[0] for row in rows)

    async def receipt(self, scope: str, cid: str) -> Receipt:
        db = await self._connection()
        async with db.execute("SELECT status,row_id,turn_id FROM chat_receipts WHERE scope=? AND cid=?",
                              (scope, cid)) as cursor:
            row = await cursor.fetchone()
        if not row:
            return Receipt(status="unknown", row_id=None, turn_id="")
        return Receipt(status=row[0], row_id=row[1], turn_id=row[2])

    async def reserve(self, scope: str, cid: str, fingerprint: str) -> bool:
        """相同请求只入队一次。上次结果不明时由调用方查回执。"""
        async with self._writer() as db:
            result = await db.execute(
                "INSERT OR IGNORE INTO chat_receipts(scope,cid,fingerprint,created_ns,status) VALUES(?,?,?,?,'queued')",
                (scope, cid, fingerprint, time.time_ns()),
            )
            if not result.rowcount:
                async with db.execute("SELECT fingerprint FROM chat_receipts WHERE scope=? AND cid=?",
                                      (scope, cid)) as cursor:
                    row = await cursor.fetchone()
                if not row or row[0] != fingerprint:
                    raise RequestConflict("消息编号已用于其他内容")
            await db.commit()
            return result.rowcount == 1

    async def failed(self, scope: str, cid: str) -> None:
        async with self._writer() as db:
            await db.execute("UPDATE chat_receipts SET status='failed' WHERE scope=? AND cid=? AND row_id IS NULL",
                             (scope, cid))
            await db.commit()

    async def progress(self, scope: str, ids: frozenset[int], turn_id: str, status: str) -> None:
        if not ids:
            return
        async with self._writer() as db:
            await db.executemany(
                "UPDATE chat_receipts SET status=?,turn_id=? WHERE scope=? AND row_id=? "
                "AND (status IN ('accepted','unknown') OR (status='running' AND turn_id=?))",
                [(status, turn_id, scope, rid, turn_id) for rid in ids],
            )
            await db.commit()


async def accept_message(db: aiosqlite.Connection, kind: str, key: str, cid: str, row_id: int) -> None:
    await db.execute("UPDATE chat_receipts SET row_id=?,status='accepted' "
                     "WHERE scope=? AND cid=? AND row_id IS NULL", (row_id, build_entity_scope(kind, "", key), cid))
