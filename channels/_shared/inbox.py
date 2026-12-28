"""可重投平台的本地收件箱。平台确认前落盘，已完成的事件仅保留去重键。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiosqlite
from pydantic import ValidationError

from agent.channel.schemas import AdapterMessage, InboxProgress
from core.async_helper import wait_for_event
from core.log import log

from . import receipts

EVENT_TTL = 7 * 86400


def _lane(message: AdapterMessage) -> str:
    channel = message.channel
    # 话题里的追问可能引用刚刚编辑或撤回的根消息，入站交接按原生会话保序。
    return json.dumps((channel.channel_type.value, channel.channel_id))


class ChannelInbox:
    """按会话顺序交接来信。不同会话可独立下载附件和等待受理。"""

    _LIMIT = 4

    def __init__(self, db: aiosqlite.Connection, receive: Callable[[AdapterMessage], Awaitable[None]]) -> None:
        self.db = db
        self.receipts = receipts.ReceiptBook(db)
        self._receive = receive
        self._wake = asyncio.Event()
        self._closed = False
        self._active: dict[str, asyncio.Task[None]] = {}
        self._worker = asyncio.create_task(self._run(), name="channel-inbox")

    @classmethod
    async def open(cls, path: Path, receive: Callable[[AdapterMessage], Awaitable[None]]) -> ChannelInbox:
        db = await aiosqlite.connect(path, isolation_level=None)
        try:
            await db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS messages (
                    event TEXT PRIMARY KEY, body TEXT, due REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                    lane TEXT NOT NULL DEFAULT '', received REAL NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS pending ON messages(due) WHERE body IS NOT NULL;
                CREATE TABLE IF NOT EXISTS receipts (
                    id TEXT PRIMARY KEY, status TEXT NOT NULL, stage INTEGER NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transient (address TEXT PRIMARY KEY, data TEXT, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS targets (address TEXT PRIMARY KEY, data TEXT NOT NULL);
            """)
            # 只回填旧库未完成事件的会话信息，保留事件键和原始正文。
            columns = {c[1] for c in await db.execute_fetchall("PRAGMA table_info(messages)")}
            for name, spec in (("lane", "TEXT NOT NULL DEFAULT ''"), ("received", "REAL NOT NULL DEFAULT 0"),
                               ("last_error", "TEXT NOT NULL DEFAULT ''")):
                if name not in columns:
                    await db.execute(f"ALTER TABLE messages ADD COLUMN {name} {spec}")
            async with db.execute(
                "SELECT event,body FROM messages WHERE body IS NOT NULL AND "
                "(received=0 OR CASE WHEN json_valid(lane) THEN json_array_length(lane)>2 ELSE 0 END)"
            ) as cursor:
                async for key, body in cursor:
                    try:
                        lane = _lane(AdapterMessage.model_validate_json(body))
                    except ValidationError:
                        # 保留无法反序列化的正文，交由队列记录错误和重试。
                        lane = ""
                    await db.execute(
                        "UPDATE messages SET received=COALESCE(NULLIF(received,0),?),lane=? WHERE event=?",
                        (time.time(), lane, key),
                    )
            await db.execute("CREATE INDEX IF NOT EXISTS inbox_lane ON messages(lane) WHERE body IS NOT NULL")
            await db.execute("CREATE INDEX IF NOT EXISTS inbox_done ON messages(due) WHERE body IS NULL")
            await receipts.initialize(db)
            return cls(db, receive)
        except BaseException:
            await db.close()
            raise

    async def put(self, key: str, message: AdapterMessage) -> bool:
        """持久受理事件，返回是否首次写入，重复事件不再次派发。"""
        if self._closed or not key:
            raise RuntimeError("收件箱不可用")
        lane = _lane(message)
        now = time.time()
        cursor = await self.db.execute(
            "INSERT OR IGNORE INTO messages(event,body,lane,due,received) VALUES (?,?,?,?,?)",
            (key, message.model_dump_json(), lane, now, now),
        )
        if cursor.rowcount:
            self._wake.set()
        return bool(cursor.rowcount)

    async def remember(self, address: str, data: str) -> None:
        await self.db.execute(
            "INSERT INTO targets VALUES (?,?) ON CONFLICT(address) DO UPDATE SET data=excluded.data", (address, data)
        )

    async def submitted(self, mid: str, status: str) -> None:
        """平台已返回 ID，本地暂存失败不覆盖平台事实，登记跟踪时再报告缺失。"""
        try:
            await self.receipts.record(mid, status)
        except Exception as exc:
            log(f"受理凭据暂存失败: {type(exc).__name__}", "WARNING", tag="通道")

    async def receipt(self, mid: str, status: str, stage: int | None = None) -> None:
        """兼容旧调用方的 stage，跨平台优先级由状态统一确定。"""
        await self.receipts.record(mid, status)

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

    async def progress(self) -> InboxProgress:
        """只读取待处理队列的摘要，不返回用户标识和消息正文。"""
        rows = await self.db.execute_fetchall(
            "SELECT count(*),count(NULLIF(attempts,0)),min(received),max(attempts),"
            "(SELECT last_error FROM messages WHERE body IS NOT NULL AND attempts>0 "
            " ORDER BY attempts DESC,rowid LIMIT 1),"
            "(SELECT max(due) FROM messages WHERE body IS NULL) FROM messages WHERE body IS NOT NULL"
        )
        pending, retrying, oldest, attempts, error, last = next(iter(rows))
        stats, = await self.db.execute_fetchall(
            "SELECT (SELECT count(*) FROM receipts WHERE watch IS NOT NULL AND "
            "CASE WHEN json_valid(watch) THEN json_extract(watch,'$.sent') END IS NOT 1),"
            "(SELECT max(updated) FROM receipts)"
        )
        return InboxProgress(
            awaiting_receipt=stats[0], last_receipt_at=stats[1],
            pending=pending, processing=len(self._active), retrying=retrying,
            oldest_seconds=max(0, int(time.time() - oldest)) if oldest else 0, max_attempts=attempts or 0,
            last_error=error or "", last_processed_at=last, running=not self._worker.done(),
        )

    async def retry_failed(self) -> int:
        """提前重试退避中的来信，不跳过前序消息或重复提交已完成的事件。"""
        cursor = await self.db.execute(
            "UPDATE messages SET due=0 WHERE body IS NOT NULL AND attempts>0 AND due>?", (time.time(),),
        )
        if cursor.rowcount:
            self._wake.set()
        return cursor.rowcount

    async def _deliver(self, lane: str, key: str, body: str, attempts: int) -> None:
        try:
            try:
                await self._receive(AdapterMessage.model_validate_json(body))
            except Exception as exc:
                reason = type(exc).__name__
                log(f"频道事件等待重新受理: {reason}", "WARNING", tag="通道")
                delay = min(300, 2 ** min(attempts, 9))
                await self.db.execute(
                    "UPDATE messages SET attempts=attempts+1,due=?,last_error=? WHERE event=?",
                    (time.time() + delay, reason, key),
                )
            else:
                now = time.time()
                await self.db.execute(
                    "UPDATE messages SET body=NULL,due=?,lane='',last_error='' WHERE event=?", (now, key)
                )
        except Exception as exc:
            log(f"频道收件箱确认异常: {type(exc).__name__}", "WARNING", tag="通道")
            await asyncio.sleep(1)
        finally:
            self._active.pop(lane, None)
            self._wake.set()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        prune_at = recover_at = 0.0
        while not self._closed:
            self._wake.clear()
            try:
                # 维护失败不应让正常收件反复卡在同一处。持久化到期时间仍按系统时间核对。
                tick = loop.time()
                if tick >= prune_at:
                    prune_at = tick + 3600
                    now = time.time()
                    await self.db.execute("DELETE FROM messages WHERE body IS NULL AND due < ?", (now - EVENT_TTL,))
                    await self.db.execute("DELETE FROM transient WHERE expires<=?", (now,))
                if tick >= recover_at:
                    recover_at = tick + 300
                    await self.receipts.recover()
                idle = min(prune_at, recover_at) - loop.time()
                if len(self._active) >= self._LIMIT:
                    await wait_for_event(self._wake, idle)
                    continue
                # 仅选择每个会话的第一条，失败退避期间不能让更正抢先进入历史。
                async with self.db.execute(
                    "SELECT m.event,m.body,m.attempts,m.due,m.lane FROM messages m "
                    "WHERE m.body IS NOT NULL AND m.lane NOT IN (SELECT value FROM json_each(?)) "
                    "AND NOT EXISTS (SELECT 1 FROM messages p WHERE p.body IS NOT NULL "
                    "AND p.lane=m.lane AND p.rowid<m.rowid) ORDER BY m.due,m.rowid LIMIT 1",
                    (json.dumps(list(self._active)),),
                ) as cursor:
                    row = await cursor.fetchone()
                now = time.time()
                if row is None or row[3] > now:
                    await wait_for_event(self._wake, min(idle, row[3] - now) if row else idle)
                    continue
                key, body, attempts, _, lane = row
                self._active[lane] = asyncio.create_task(
                    self._deliver(lane, key, body, attempts), name="channel-inbound",
                )
            except Exception as exc:
                log(f"频道收件箱暂不可用: {type(exc).__name__}", "WARNING", tag="通道")
                await asyncio.sleep(1)

    async def close(self) -> None:
        self._closed = True
        self._worker.cancel()
        await asyncio.gather(self._worker, return_exceptions=True)
        tasks = tuple(self._active.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.db.close()
