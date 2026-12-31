"""会话长期记忆边界和 Web 入站回执，复用主库写锁与原消息行。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import AsyncContextManager, TypedDict
from weakref import WeakValueDictionary

import aiosqlite

from agent.messages import build_entity_scope, build_scope_id, parse_entity_scope
from agent.session_memory import MemoryMode as MemoryMode
from agent.storage.conversation_visibility import PENDING_RECEIPT
from agent.storage.message_index import MEMORY_SOURCE


class Receipt(TypedDict):
    status: str
    row_id: int | None
    turn_id: str


class RequestConflict(ValueError):
    """客户端沿用旧消息编号提交了不同的内容。"""


async def init_session_state(db: aiosqlite.Connection, columns: set[str]) -> None:
    if "memory_excluded" not in columns:
        await db.execute("ALTER TABLE conversation_messages ADD COLUMN memory_excluded INTEGER NOT NULL DEFAULT 0")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_excluded_memory ON conversation_messages(id) WHERE memory_excluded>0")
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
                 writer: Callable[[], AsyncContextManager[aiosqlite.Connection]],
                 invalidate: Callable[[], None]) -> None:
        self._commit_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._invalidate = invalidate
        self._connection = connection
        self._writer = writer
        self.has_exclusions = False
        self._modes: dict[str, MemoryMode] = {}

    async def load(self, db: aiosqlite.Connection) -> None:
        self.has_exclusions = bool(await db.execute_fetchall(
            "SELECT id FROM conversation_messages WHERE memory_excluded>0 LIMIT 1",
        ))
        self._modes = {row[0]: row[1] for row in await db.execute_fetchall("SELECT scope,mode FROM session_memory")}

    def known_mode(self, scope: str) -> MemoryMode:
        return self._modes.get(scope, "normal")

    async def mode(self, scope: str) -> MemoryMode:
        db = await self._connection()
        async with db.execute("SELECT mode FROM session_memory WHERE scope=?", (scope,)) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else "normal"

    def commit_lock(self, scope: str) -> asyncio.Lock:
        """与该会话的最终记忆写入排序，模型调用不持锁。"""
        return self._commit_locks.setdefault(scope, asyncio.Lock())

    async def set_mode(self, scope: str, mode: MemoryMode) -> None:
        async with self.commit_lock(scope), self._writer() as db:
            if mode == "normal":
                await db.execute("DELETE FROM session_memory WHERE scope=?", (scope,))
            else:
                await db.execute("INSERT OR REPLACE INTO session_memory(scope,mode) VALUES(?,?)", (scope, mode))
                kind, adapter, base, session = parse_entity_scope(scope)
                sid = build_scope_id(adapter, base, "#" + session if session else "")
                await db.execute(
                    "UPDATE conversation_messages SET memory_excluded=MAX(memory_excluded,?),embedding_blob=NULL "
                    "WHERE scope_type=? AND scope_id=? AND reply_pending=1", (2 if mode == "off" else 1, kind, sid),
                )
                self.has_exclusions = True
            await db.commit()
            if mode == "normal":
                self._modes.pop(scope, None)
            else:
                self._modes[scope] = mode

    async def exclude_pending(self, scope: str, ids: frozenset[int], mode: MemoryMode = "read-only") -> None:
        """将本轮决定不沉淀的原文从后续提取与历史向量队列排除。"""
        kind, adapter, base, session = parse_entity_scope(scope)
        sid = build_scope_id(adapter, base, "#" + session if session else "")
        async with self.commit_lock(scope), self._writer() as db:
            self.has_exclusions = True
            await db.executemany(
                "UPDATE conversation_messages SET memory_excluded=MAX(memory_excluded,?),embedding_blob=NULL "
                "WHERE id=? AND scope_type=? AND scope_id=? AND role='user' AND reply_pending=1",
                [(2 if mode == "off" else 1, rid, kind, sid) for rid in ids],
            )
            await db.commit()

    async def pending_mode(self, scope: str, ids: frozenset[int]) -> MemoryMode:
        """仅本次待处理的原文继承入库限制，已结算的历史不改变新轮次。"""
        db = await self._connection()
        if not self.has_exclusions or not ids:
            return "normal"
        kind, adapter, base, session = parse_entity_scope(scope)
        sid = build_scope_id(adapter, base, "#" + session if session else "")
        row, = await db.execute_fetchall(
            "SELECT MAX(memory_excluded) FROM conversation_messages WHERE scope_type=? AND scope_id=? "
            "AND reply_pending=1 AND id IN (SELECT value FROM json_each(?))",
            (kind, sid, json.dumps(list(ids))),
        )
        return "off" if row[0] == 2 else "read-only" if row[0] else "normal"

    async def valid_sources(self, rows: list[dict]) -> bool:
        """复核冻结批次的原文、可见性和记忆限制。"""
        expected = {int(r["id"]): r["content"] for r in rows}
        async with self._writer() as db:
            actual = await db.execute_fetchall(
                f"SELECT m.id,m.content FROM conversation_messages m WHERE {MEMORY_SOURCE} "
                f"AND NOT ({PENDING_RECEIPT}) AND m.id IN (SELECT value FROM json_each(?))",
                (json.dumps(list(expected)),),
            )
        return {r[0]: r[1] for r in actual} == expected

    async def excluded(self, ids: tuple[int, ...]) -> frozenset[int]:
        if not self.has_exclusions or not ids:
            return frozenset()

        db = await self._connection()
        rows = await db.execute_fetchall(
            "SELECT id FROM conversation_messages WHERE memory_excluded>0 AND id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        return frozenset(row[0] for row in rows)

    async def cancelled_sources(self, ids: tuple[int, ...]) -> dict[int, tuple[str, float]]:
        """只确认有取消回执的原文。只读、临时会话等其他排除策略不代表事实撤销。"""
        if not self.has_exclusions or not ids:
            return {}
        db = await self._connection()
        rows = await db.execute_fetchall(
            "SELECT m.id,c.scope,m.ts_ns FROM chat_receipts c JOIN conversation_messages m ON m.id=c.row_id "
            "WHERE c.status='cancelled' AND c.row_id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        return {row[0]: (row[1], row[2] / 1e9) for row in rows}

    async def receipt(self, scope: str, cid: str) -> Receipt:
        db = await self._connection()
        async with db.execute("SELECT status,row_id,turn_id FROM chat_receipts WHERE scope=? AND cid=?",
                              (scope, cid)) as cursor:
            row = await cursor.fetchone()
        if not row:
            return Receipt(status="unknown", row_id=None, turn_id="")
        return Receipt(status=row[0], row_id=row[1], turn_id=row[2])

    async def reserve(self, scope: str, cid: str, fingerprint: str) -> bool:
        """同编号只入队一次。进程重启后允许原请求重新认领未落库、未执行的占位。"""
        async with self._writer() as db:
            result = await db.execute(
                "INSERT INTO chat_receipts(scope,cid,fingerprint,created_ns,status) VALUES(?,?,?,?,'queued') "
                "ON CONFLICT(scope,cid) DO UPDATE SET status='queued',created_ns=excluded.created_ns "
                "WHERE chat_receipts.status='unknown' AND chat_receipts.row_id IS NULL "
                "AND chat_receipts.turn_id='' AND chat_receipts.fingerprint<>'' "
                "AND chat_receipts.fingerprint=excluded.fingerprint",
                (scope, cid, fingerprint, time.time_ns()),
            )
            if not result.rowcount:
                async with db.execute("SELECT fingerprint FROM chat_receipts WHERE scope=? AND cid=?",
                                      (scope, cid)) as cursor:
                    row = await cursor.fetchone()
                if row and row[0] == "":
                    await db.commit()
                    return False
                if not row or row[0] != fingerprint:
                    raise RequestConflict("消息编号已用于其他内容")
            await db.commit()
            return result.rowcount == 1

    async def failed(self, scope: str, cid: str) -> None:
        async with self._writer() as db:
            await db.execute("UPDATE chat_receipts SET status='failed' WHERE scope=? AND cid=? AND row_id IS NULL AND status='queued'",
                             (scope, cid))
            await db.commit()

    async def cancel_queued(self, scope: str, cid: str) -> Receipt:
        """与认领、入库共用写锁。迟到的同编号请求只返回取消事实。"""
        async with self.commit_lock(scope), self._writer() as db:
            if not cid:
                pending = list(await db.execute_fetchall(
                    "SELECT cid FROM chat_receipts WHERE scope=? AND status IN ('queued','accepted') LIMIT 2",
                    (scope,),
                ))
                if len(pending) != 1:
                    return Receipt(status="ambiguous" if pending else "idle", row_id=None, turn_id="")
                cid = pending[0][0]
            await db.execute(
                "INSERT OR IGNORE INTO chat_receipts(scope,cid,fingerprint,created_ns,status) "
                "VALUES(?,?,'',?,'cancelled')", (scope, cid, time.time_ns()),
            )
            await db.execute(
                "UPDATE chat_receipts SET status='cancelled' WHERE scope=? AND cid=? "
                "AND (status IN ('queued','accepted') OR (status='unknown' AND (row_id IS NULL OR EXISTS "
                "(SELECT 1 FROM conversation_messages m WHERE m.id=row_id AND reply_pending=1))))",
                (scope, cid),
            )
            row, = await db.execute_fetchall(
                "SELECT status,row_id,turn_id FROM chat_receipts WHERE scope=? AND cid=?", (scope, cid),
            )
            if row[0] == "cancelled" and row[1] is not None:
                await db.execute("UPDATE conversation_messages SET reply_pending=0,memory_excluded=MAX(memory_excluded,1),"
                                 "embedding_blob=NULL WHERE id=?", (row[1],))
                self.has_exclusions = True
                self._invalidate()
            await db.commit()
            return Receipt(status=row[0], row_id=row[1], turn_id=row[2])

    async def claim(self, scope: str, ids: frozenset[int], turn_id: str) -> frozenset[int]:
        """与取消串行认领，返回提交请求前应移除的来信。"""
        if not ids:
            return frozenset()
        async with self._writer() as db:
            await progress_receipts(db, scope, ids, turn_id, "running")
            rows = await db.execute_fetchall(
                "SELECT row_id FROM chat_receipts WHERE scope=? AND status='cancelled' "
                "AND row_id IN (SELECT value FROM json_each(?))", (scope, json.dumps(list(ids))),
            )
            await db.commit()
            return frozenset(r[0] for r in rows)

    async def progress(self, scope: str, ids: frozenset[int], turn_id: str, status: str) -> None:
        if not ids:
            return
        async with self._writer() as db:
            await progress_receipts(db, scope, ids, turn_id, status)
            await db.commit()


async def progress_receipts(
    db: aiosqlite.Connection, scope: str, ids: frozenset[int], turn_id: str, status: str,
) -> None:
    """只允许本轮覆盖的有效来信推进状态，历史原文不授予结算权。"""
    if ids:
        await db.execute(
            "UPDATE chat_receipts SET status=?,turn_id=? WHERE scope=? AND row_id IN "
            "(SELECT id FROM conversation_messages WHERE reply_pending=1 AND id IN (SELECT value FROM json_each(?))) "
            "AND (status IN ('accepted','unknown') OR (status='running' AND turn_id=?))",
            (status, turn_id, scope, json.dumps(list(ids)), turn_id),
        )


async def accept_message(db: aiosqlite.Connection, kind: str, key: str, cid: str, row_id: int) -> None:
    await db.execute("UPDATE chat_receipts SET row_id=?,status='accepted' "
                     "WHERE scope=? AND cid=? AND row_id IS NULL", (row_id, build_entity_scope(kind, "", key), cid))
