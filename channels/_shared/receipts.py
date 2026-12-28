"""用收件箱已有的回执行跟踪整批异步发送。重启只重放本地结算，不调用发送接口。"""

from __future__ import annotations

import asyncio
import json
import time

import aiosqlite

from agent.channel.receipts import DeliveryWatch, receipt_sink
from core.log import log

_RETAIN = 7 * 86400
_FAILED = {"failed", "undelivered", "canceled", "cancelled"}
_DELIVERED = {"delivered", "read"}
_SENT = _DELIVERED | {"sent"}
_STAGE = {"accepted": 0, "scheduled": 0, "queued": 1, "sending": 2, "sent": 3,
          **dict.fromkeys(_FAILED, 4), "delivered": 5, "read": 6}


async def initialize(db: aiosqlite.Connection) -> None:
    """原有回执不含批次。首行存凭据，其余分段只记录首行 ID。"""
    columns = {r[1] for r in await db.execute_fetchall("PRAGMA table_info(receipts)")}
    if "batch" not in columns:
        await db.executemany("UPDATE receipts SET stage=? WHERE status=?", ((v, k) for k, v in _STAGE.items()))
    for name in ("batch", "watch"):
        if name not in columns:
            await db.execute(f"ALTER TABLE receipts ADD COLUMN {name} TEXT")
    await db.execute("CREATE INDEX IF NOT EXISTS receipt_batches ON receipts(batch) WHERE batch IS NOT NULL")
    await db.execute("CREATE INDEX IF NOT EXISTS receipt_watches ON receipts(id) WHERE watch IS NOT NULL")
    await db.execute("CREATE INDEX IF NOT EXISTS receipt_time ON receipts(updated)")


class ReceiptBook:
    """回调可能早于 HTTP 响应或登记。统一按已知的平台事实合并。"""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db
        self._lock = asyncio.Lock()

    async def record(self, mid: str, status: str) -> None:
        if not mid or status not in _STAGE:
            return
        async with self._lock:
            async with self.db.execute(
                "INSERT INTO receipts(id,status,stage,updated) VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "status=excluded.status,stage=excluded.stage,updated=excluded.updated "
                "WHERE excluded.stage>receipts.stage RETURNING batch", (mid, status, _STAGE[status], time.time()),
            ) as cur:
                row = await cur.fetchone()
            if row and row[0]:
                await self._reconcile(row[0])

    async def track(self, watch: DeliveryWatch) -> None:
        batch = watch.message_ids[0]
        async with self._lock:
            async with self.db.execute(
                "UPDATE receipts SET batch=?1,watch=CASE WHEN id=?1 THEN ?2 END "
                "WHERE id IN (SELECT value FROM json_each(?3)) AND batch IS NULL "
                "AND (SELECT count(*) FROM receipts WHERE id IN (SELECT value FROM json_each(?3)) AND batch IS NULL)=?4",
                (batch, watch.model_dump_json(), json.dumps(watch.message_ids), len(watch.message_ids)),
            ) as cur:
                if cur.rowcount != len(watch.message_ids):
                    raise ValueError("回执缺失或平台消息 ID 已关联")
            await self._reconcile(batch, registered=True)

    async def recover(self) -> None:
        """补偿本地写入异常，未得到终态的原文最长保留一个回执窗口。"""
        rows = await self.db.execute_fetchall(
            "SELECT id FROM receipts WHERE watch IS NOT NULL AND (NOT json_extract(watch,'$.sent') OR "
            "json_extract(watch,'$.created_ns')<? OR EXISTS (SELECT 1 FROM receipts r WHERE r.batch=receipts.id "
            "AND r.stage>=?))", (time.time_ns() - _RETAIN * 10**9, _STAGE["failed"]),
        )
        for (batch,) in rows:
            async with self._lock:
                await self._reconcile(batch)
        await self.db.execute(
            "DELETE FROM receipts WHERE updated<? AND (batch IS NULL OR batch NOT IN "
            "(SELECT id FROM receipts WHERE watch IS NOT NULL))", (time.time() - _RETAIN,),
        )

    async def _reconcile(self, batch: str, *, registered: bool = False) -> None:
        try:
            rows = await self.db.execute_fetchall("SELECT watch FROM receipts WHERE id=? AND watch IS NOT NULL", (batch,))
            if not rows:
                return
            watch = DeliveryWatch.model_validate_json(next(iter(rows))[0])
            rows = await self.db.execute_fetchall("SELECT id,status FROM receipts WHERE batch=?", (batch,))
            by_id: dict[str, str] = {mid: status for mid, status in rows}
            statuses = set(by_id.values())
            expired = watch.created_ns < time.time_ns() - _RETAIN * 10**9
            if statuses & _FAILED:
                if not watch.sent and len(watch.parts) == len(watch.message_ids):
                    for mid, part in zip(watch.message_ids, watch.parts, strict=True):
                        if by_id.get(mid, "") in _SENT:
                            await receipt_sink.get()(DeliveryWatch(
                                scope=watch.scope, message_ids=(mid,), content=part, created_ns=watch.created_ns,
                                reply_to=watch.reply_to,
                            ), "sent")
                failed = tuple(mid for mid, status in by_id.items() if status in _FAILED)
                await receipt_sink.get()(watch.model_copy(update={"message_ids": failed}), "failed")
            elif statuses and statuses <= _SENT:
                if not watch.sent:
                    await receipt_sink.get()(watch, "sent")
                if not expired and not statuses <= _DELIVERED:
                    if not watch.sent:
                        settled = DeliveryWatch(scope=watch.scope, relay_from=watch.relay_from,
                                                message_ids=watch.message_ids,
                                                created_ns=watch.created_ns, sent=True)
                        await self.db.execute("UPDATE receipts SET watch=? WHERE id=?", (settled.model_dump_json(), batch))
                    return
            elif expired:
                await receipt_sink.get()(watch, "unknown")
            else:
                if registered:
                    await receipt_sink.get()(watch, "accepted")
                return
            await self.db.execute("UPDATE receipts SET watch=NULL WHERE id=?", (batch,))
        except Exception as exc:
            log(f"平台回执已保存，稍后重试本地结算: {type(exc).__name__}", "WARNING", tag="通道")
