"""异步投递凭据。平台只回报事实，运行时负责记录历史与结算。

模型可见：区分受理与确认发送，部分失败时提供分段序号，失败或到期时在原会话提示核对。
Token 影响：异步发送时增加简短状态和平台 ID，无额外判断调用。
缓存影响：只写工具回执和原会话的新事件，不改稳定前缀。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field

from core.latebind import LateBinding
from core.log import log

from .delivery import DeliveryStatus, defer_delivery, native_message_ids


class DeliveryWatch(BaseModel):
    """固定提交时的地址、消息 ID 与输入行，重启后不依赖当时的执行上下文。"""

    scope: str
    relay_from: str = ""
    message_ids: tuple[str, ...] = Field(min_length=1)
    inputs: frozenset[int] = frozenset()
    content: str = ""
    parts: tuple[str, ...] = ()
    reply_to: str = ""
    created_ns: int = Field(default_factory=time.time_ns)
    sent: bool = False
    # 失败或到期通知的首次处理时间。回调可能比原提交晚数天。
    notice_ns: int = 0


class PartialReceipt(NamedTuple):
    """已受理的消息里有部分失败。序号从 1 开始，其余段仍待确认。"""

    completed: tuple[int, ...]
    failed: tuple[int, ...]


ReceiptState = Literal["accepted", "sent", "failed", "unknown"]
TrackingResult = ReceiptState | PartialReceipt | None
receipt_sink: LateBinding[Callable[[DeliveryWatch, ReceiptState], Awaitable[None]]] = LateBinding("channel.receipts")


async def track_submission(
    track: Callable[[DeliveryWatch], Awaitable[TrackingResult]] | None,
    payload: dict[str, Any], scope: str, inputs: frozenset[int], content: str, *, relay_from: str = "",
) -> tuple[DeliveryStatus, bool]:
    """返回投递状态和历史是否交给回执处理器。部分发送永远不结算整条来信。"""
    parts = tuple(payload.pop("accepted_parts", None) or ())
    sent = payload.get("success") is True
    pending = payload.get("outcome") == "pending"
    state: DeliveryStatus = "sent" if sent else (
        "unknown" if payload.get("outcome") in {"unknown", "partial", "pending"} else "failed"
    )
    if payload.get("outcome") == "partial":
        defer_delivery(relay_from or scope, inputs)
    # 支持回调的平台可能先报告失败，提交接口稍后才返回 sent。
    if not pending and not parts and not (sent and track and payload.get("status") == "sent"):
        return state, False
    whole = pending or sent
    ids = native_message_ids(payload)
    try:
        if track is None:
            raise ValueError("频道未提供回执跟踪")
        known = await track(DeliveryWatch(
            scope=scope, relay_from=relay_from, message_ids=ids,
            inputs=inputs if whole else frozenset(),
            content=content if whole else "".join(parts), parts=parts,
            reply_to=str(payload.get("submitted_reply_to") or ""),
        ))
    except Exception as exc:
        log(f"登记平台回执失败: {type(exc).__name__}", "WARNING", tag="通道")
        payload["warning"] = "无法自动跟踪，请用平台消息 ID 核对，勿重复发送。"
        if pending:
            defer_delivery(relay_from or scope, inputs)
            payload.update(outcome="unknown", error=payload["warning"])
        return state, False
    if not whole and known == "failed":
        known = PartialReceipt((), tuple(range(1, len(ids) + 1)))
    if isinstance(known, PartialReceipt):
        defer_delivery(relay_from or scope, inputs)
        failed = list(known.failed)
        if not whole and payload.get("part_outcome") == "failed":
            # 前段已取得回执，紧随的一段在提交时即被拒。超时或尚未提交的段不算失败。
            failed.append(len(parts) + 1)
        payload.update(
            success=False, retryable=False, outcome="partial", status="failed",
            parts_completed=len(known.completed), completed_segments=list(known.completed),
            failed_segments=failed, parts_total=payload.get("parts_total") or len(ids),
            error=payload.get("error") or "平台报告部分消息段投递失败",
            hint="按消息 ID 核对各段，勿整条重发",
        )
        return "unknown", True
    if not whole:
        return state, True
    if known == "sent":
        payload.pop("hint", None)
        payload.update(success=True, status="sent", outcome="sent")
        return "sent", True

    defer_delivery(relay_from or scope, inputs)
    payload.update(success=False, retryable=False)
    if known in ("failed", "unknown"):
        payload.update(
            status=known, outcome=known, error="平台报告投递失败" if known == "failed" else "投递结果未知",
            hint="按消息 ID 核对每一段，避免重复发送",
        )
        return known, True
    if sent:
        payload.update(status="pending", outcome="pending", hint="提交已受理，等待本地回执核对，勿重复发送")
    payload["tracking"] = True
    return "accepted", True
