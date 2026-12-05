"""可重投平台的本地收件箱。平台确认前落盘，已完成的事件仅保留去重键。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiosqlite

from agent.channel.schemas import AdapterMessage
from core.log import log


class ChannelInbox:
    def __init__(self, db: aiosqlite.Connection, receive: Callable[[AdapterMessage], Awaitable[None]]) -> None:
        self.db = db
        self._receive = receive
        self._wake = asyncio.Event()
        self._closed = False
        self._worker = asyncio.create_task(self._run(), name="channel-inbox")

    @classmethod
    async def open(cls, path: Path, receive: Callable[[AdapterMessage], Awaitable[None]]) -> ChannelInbox:
        db = await aiosqlite.connect(path, isolation_level=None)
        try:
            await db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS messages (
                    event TEXT PRIMARY KEY, body TEXT, due REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS pending ON messages(due) WHERE body IS NOT NULL;
                CREATE TABLE IF NOT EXISTS receipts (
                    id TEXT PRIMARY KEY, status TEXT NOT NULL, stage INTEGER NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transient (address TEXT PRIMARY KEY, data TEXT, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS targets (address TEXT PRIMARY KEY, data TEXT NOT NULL);
            """)
            return cls(db, receive)
        except BaseException:
            await db.close()
            raise

    async def put(self, key: str, message: AdapterMessage) -> None:
        if self._closed or not key:
            raise RuntimeError("收件箱不可用")
        await self.db.execute(
            "INSERT OR IGNORE INTO messages(event,body) VALUES (?,?)", (key, message.model_dump_json())
        )
        self._wake.set()

    async def remember(self, address: str, data: str) -> None:
        await self.db.execute(
            "INSERT INTO targets VALUES (?,?) ON CONFLICT(address) DO UPDATE SET data=excluded.data", (address, data)
        )

    async def receipt(self, mid: str, status: str, stage: int) -> None:
        await self.db.execute(
            "INSERT INTO receipts VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "status=excluded.status,stage=excluded.stage,updated=excluded.updated "
            "WHERE excluded.stage>=receipts.stage",
            (mid, status, stage, time.time()),
        )

    async def receipt_status(self, mid: str) -> str | None:
        async with self.db.execute("SELECT status FROM receipts WHERE id=?", (mid,)) as cur:
            row = await cur.fetchone()
        return str(row[0]) if row else None

    async def remember_latest(self, address: str, stamp: float) -> None:
        await self.db.execute(
            "INSERT INTO targets VALUES (?,?) ON CONFLICT(address) DO UPDATE SET data=excluded.data "
            "WHERE CAST(excluded.data AS NUMERIC)>CAST(targets.data AS NUMERIC)",
            (address, str(stamp)),
        )

    async def remember_once(self, address: str, data: str, expires: float) -> None:
        await self.db.execute("INSERT OR IGNORE INTO transient VALUES (?,?,?)", (address, data, expires))

    async def transient(self, address: str, *, consume: bool = False) -> str | None:
        query = "SELECT data FROM transient WHERE address=? AND expires>? AND data IS NOT NULL"
        if consume:
            query = (
                "INSERT OR IGNORE INTO transient SELECT 'spent/'||address, data, expires FROM transient "
                "WHERE address=? AND expires>? RETURNING data"
            )
        async with self.db.execute(query, (address, time.time())) as cursor:
            row = await cursor.fetchone()
        return str(row[0]) if row and row[0] else None

    async def target(self, address: str) -> str | None:
        async with self.db.execute("SELECT data FROM targets WHERE address=?", (address,)) as cursor:
            row = await cursor.fetchone()
        return str(row[0]) if row else None

    async def _run(self) -> None:
        prune_at = 0.0
        while True:
            self._wake.clear()
            try:
                now = time.time()
                if now >= prune_at:
                    await self.db.execute("DELETE FROM messages WHERE body IS NULL AND due < ?", (now - 7 * 86400,))
                    await self.db.execute("DELETE FROM receipts WHERE updated<?", (now - 7 * 86400,))
                    await self.db.execute("DELETE FROM transient WHERE expires<=?", (now,))
                    prune_at = now + 3600
                async with self.db.execute(
                    "SELECT event,body,attempts,due FROM messages WHERE body IS NOT NULL ORDER BY due,rowid LIMIT 1"
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None or row[3] > now:
                    try:
                        await asyncio.wait_for(self._wake.wait(), min(300, row[3] - now) if row else 300)
                    except TimeoutError:
                        pass
                    continue
                key, body, attempts, _ = row
                try:
                    await self._receive(AdapterMessage.model_validate_json(body))
                except Exception as exc:
                    log(f"频道事件等待重新受理: {type(exc).__name__}", "WARNING", tag="通道")
                    delay = min(300, 2 ** min(attempts, 9))
                    await self.db.execute(
                        "UPDATE messages SET attempts=attempts+1,due=? WHERE event=?", (time.time() + delay, key)
                    )
                else:
                    await self.db.execute("UPDATE messages SET body=NULL,due=? WHERE event=?", (time.time(), key))
            except Exception as exc:
                log(f"频道收件箱暂不可用: {type(exc).__name__}", "WARNING", tag="通道")
                await asyncio.sleep(1)

    async def close(self) -> None:
        self._closed = True
        self._worker.cancel()
        await asyncio.gather(self._worker, return_exceptions=True)
        await self.db.close()
