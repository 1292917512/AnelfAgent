"""用收件箱已有的回执行跟踪整批异步发送。重启只重放本地结算，不调用发送接口。"""

from __future__ import annotations

import asyncio
import json
import time

import aiosqlite

from agent.channel.receipts import DeliveryWatch, PartialReceipt, TrackingResult, receipt_sink
from core.log import log

_RETAIN = 7 * 86400
_FAILED = {"failed", "undelivered", "canceled", "cancelled"}
_DELIVERED = {"delivered", "read"}
_SENT = _DELIVERED | {"sent"}
_TERMINAL = _FAILED | _SENT
_STAGE = {"accepted": 0, "scheduled": 0, "queued": 1, "sending": 2, "sent": 3,
          **dict.fromkeys(_FAILED, 4), "delivered": 5, "read": 6}


def common_progress(current: str | None, reported: str | None) -> str | None:
    """逐段合并进度时保留所有分段均已到达的阶段。"""
    if not reported or (current and _STAGE.get(current, 0) <= _STAGE.get(reported, 0)):
        return current
    return reported


async def initialize(db: aiosqlite.Connection) -> None:
    """原有回执不含批次。首行存凭据，其余分段只记录首行 ID。"""
    columns = {r[1] for r in await db.execute_fetchall("PRAGMA table_info(receipts)")}
    if "batch" not in columns:
        await db.executemany("UPDATE receipts SET stage=? WHERE status=?", ((v, k) for k, v in _STAGE.items()))
    for name in ("batch", "watch"):
        if name not in columns:
            await db.execute(f"ALTER TABLE receipts ADD COLUMN {name} TEXT")
    if "notice_pending" not in columns:
        # 升级前的受理记录不能判断是否已通知。只为新提交补偿未完成的通知。
        await db.execute("ALTER TABLE receipts ADD COLUMN notice_pending INTEGER NOT NULL DEFAULT 0")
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

    async def track(self, watch: DeliveryWatch) -> TrackingResult:
        batch = watch.message_ids[0]
        async with self._lock:
            async with self.db.execute(
                "UPDATE receipts SET batch=?1,watch=CASE WHEN id=?1 THEN ?2 END,notice_pending=(id=?1) "
                "WHERE id IN (SELECT value FROM json_each(?3)) AND batch IS NULL "
                "AND (SELECT count(*) FROM receipts WHERE id IN (SELECT value FROM json_each(?3)) AND batch IS NULL)=?4",
                (batch, watch.model_dump_json(), json.dumps(watch.message_ids), len(watch.message_ids)),
            ) as cur:
                if cur.rowcount != len(watch.message_ids):
                    raise ValueError("回执缺失或平台消息 ID 已关联")
            return await self._reconcile(batch)

    async def recover(self) -> None:
        """补偿本地写入异常，未得到终态的原文最长保留一个回执窗口。"""
        # 正常等待的批次不逐条回到 Python。未记账等全批 sent，已记账等全批 delivered。
        # 无效凭据仍交给单批校验和告警，不能让一条坏记录挡住频道启动后的正常收件。
        rows = await self.db.execute_fetchall(
            """SELECT h.id FROM receipts h WHERE h.watch IS NOT NULL AND
                CASE WHEN json_valid(h.watch) THEN
                    h.notice_pending OR json_extract(h.watch,'$.created_ns') < ?
                    OR EXISTS (SELECT 1 FROM receipts r WHERE r.batch=h.id AND r.stage=?)
                    OR NOT EXISTS (SELECT 1 FROM receipts r WHERE r.batch=h.id AND
                        r.stage < CASE WHEN json_extract(h.watch,'$.sent') THEN ? ELSE ? END)
                ELSE 1 END""",
            (time.time_ns() - _RETAIN * 10**9, _STAGE["failed"], _STAGE["delivered"], _STAGE["sent"]),
        )
        for (batch,) in rows:
            async with self._lock:
                await self._reconcile(batch)
        await self.db.execute(
            "DELETE FROM receipts WHERE updated<? AND (batch IS NULL OR batch NOT IN "
            "(SELECT id FROM receipts WHERE watch IS NOT NULL))", (time.time() - _RETAIN,),
        )

    async def _finish_parts(
        self, watch: DeliveryWatch, by_id: dict[str, str], *, expired: bool,
    ) -> TrackingResult:
        """整批无法结算时，分别保留已发事实和仍需跟踪的分段，任何单段都不能清除原来信。"""
        if not watch.notice_ns:
            # 先固定通知时间，再写会话库。跨库提交中断时重用同一时间，不重复创建提醒。
            watch = watch.model_copy(update={"notice_ns": time.time_ns()})
            await self.db.execute("UPDATE receipts SET watch=? WHERE id=?", (watch.model_dump_json(), watch.message_ids[0]))
        failed = tuple(mid for mid in watch.message_ids if by_id[mid] in _FAILED)
        pending = tuple(mid for mid in watch.message_ids if by_id[mid] not in _TERMINAL)
        pieces = watch.parts if len(watch.parts) == len(watch.message_ids) else ()
        remaining: dict[str, dict[str, object]] = {}
        for index, mid in enumerate(watch.message_ids):
            status = by_id[mid]
            if status in _FAILED:
                continue
            part = DeliveryWatch(
                scope=watch.scope, relay_from=watch.relay_from, message_ids=(mid,),
                created_ns=watch.created_ns, reply_to=watch.reply_to, content=pieces[index] if pieces else "",
            )
            if status in _SENT and not watch.sent and part.content:
                await receipt_sink.get()(part, "sent")
            if not expired and status not in _DELIVERED:
                if status == "sent":
                    part = part.model_copy(update={"sent": True, "content": ""})
                remaining[mid] = part.model_dump(mode="json")
        if failed:
            await receipt_sink.get()(watch.model_copy(update={"message_ids": failed}), "failed")
        if expired and pending:
            await receipt_sink.get()(watch.model_copy(update={"message_ids": pending}), "unknown")

        # 单条语句切换到各自的凭据，重启后不会让已失败段吞掉迟到的其他段。
        await self.db.execute(
            "UPDATE receipts AS r SET batch=id, notice_pending=0, "
            "watch=(SELECT value FROM json_each(?) WHERE key=r.id) WHERE batch=?",
            (json.dumps(remaining, ensure_ascii=False), watch.message_ids[0]),
        )
        if failed and len(failed) < len(watch.message_ids):
            return PartialReceipt(
                completed=tuple(i for i, mid in enumerate(watch.message_ids, 1) if by_id[mid] in _SENT),
                failed=tuple(i for i, mid in enumerate(watch.message_ids, 1) if by_id[mid] in _FAILED),
            )
        return "failed" if failed else "unknown"

    async def _reconcile(self, batch: str) -> TrackingResult:
        try:
            rows = await self.db.execute_fetchall(
                "SELECT watch,notice_pending FROM receipts WHERE id=? AND watch IS NOT NULL", (batch,),
            )
            if not rows:
                return None
            raw, notice_pending = next(iter(rows))
            watch = DeliveryWatch.model_validate_json(raw)
            rows = await self.db.execute_fetchall("SELECT id,status FROM receipts WHERE batch=?", (batch,))
            by_id: dict[str, str] = {mid: status for mid, status in rows}
            statuses = set(by_id.values())
            expired = watch.created_ns < time.time_ns() - _RETAIN * 10**9
            if by_id.keys() != set(watch.message_ids):
                raise ValueError("回执分段与跟踪凭据不一致")
            if statuses & _FAILED or (expired and not statuses <= _SENT):
                return await self._finish_parts(watch, by_id, expired=expired)
            if statuses <= _SENT:
                if not watch.sent:
                    await receipt_sink.get()(watch, "sent")
                if expired or statuses <= _DELIVERED:
                    await self.db.execute("UPDATE receipts SET watch=NULL,notice_pending=0 WHERE id=?", (batch,))
                elif not watch.sent:
                    settled = DeliveryWatch(scope=watch.scope, relay_from=watch.relay_from,
                                            message_ids=watch.message_ids,
                                            created_ns=watch.created_ns, sent=True)
                    await self.db.execute("UPDATE receipts SET watch=?,notice_pending=0 WHERE id=?",
                                          (settled.model_dump_json(), batch))
                return "sent"
            if notice_pending:
                await receipt_sink.get()(watch, "accepted")
                await self.db.execute("UPDATE receipts SET notice_pending=0 WHERE id=?", (batch,))
            return "accepted"
        except Exception as exc:
            log(f"平台回执已保存，稍后重试本地结算: {type(exc).__name__}", "WARNING", tag="通道")
            return None
