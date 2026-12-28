"""异步投递凭据。平台只回报事实，运行时负责记录历史与结算。

模型可见：受理与确认发送分开，失败或到期时在原会话收到一次核对提示。
Token 影响：异步发送时增加简短状态和平台 ID，无额外判断调用。
缓存影响：只写工具回执和原会话的新事件，不改稳定前缀。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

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


ReceiptState = Literal["accepted", "sent", "failed", "unknown"]
receipt_sink: LateBinding[Callable[[DeliveryWatch, ReceiptState], Awaitable[None]]] = LateBinding("channel.receipts")


async def track_submission(
    track: Callable[[DeliveryWatch], Awaitable[ReceiptState | None]] | None,
    payload: dict[str, Any], scope: str, inputs: frozenset[int], content: str, *, relay_from: str = "",
) -> DeliveryStatus:
    """登记异步回执，保留已受理分段。部分发送不结算原来信。"""
    parts = tuple(payload.pop("accepted_parts", None) or ())
    sent = payload.get("success") is True
    pending = payload.get("outcome") == "pending"
    state: DeliveryStatus = "sent" if sent else (
        "unknown" if payload.get("outcome") in {"unknown", "partial", "pending"} else "failed"
    )
    if pending:
        defer_delivery(relay_from or scope, inputs)
    elif not parts and not (sent and track and payload.get("status") == "sent"):
        return state
    try:
        if track is None:
            raise ValueError("频道未提供回执跟踪")
        known = await track(DeliveryWatch(
            scope=scope, relay_from=relay_from, message_ids=native_message_ids(payload),
            inputs=inputs if pending else frozenset(),
            content=content if pending else "".join(parts), parts=parts, sent=sent,
            reply_to=str(payload.get("submitted_reply_to") or ""),
        ))
        if pending:
            if known == "sent":
                payload.pop("hint", None)
                payload.update(success=True, status="sent", outcome="sent")
                return "sent"
            if known in ("failed", "unknown"):
                payload.update(
                    status=known, outcome=known, error="平台报告投递失败" if known == "failed" else "投递结果未知",
                    hint="按消息 ID 核对每一段，避免重复发送",
                )
                return known
            payload["tracking"] = True
            return "accepted"
    except Exception as exc:
        log(f"登记平台回执失败: {type(exc).__name__}", "WARNING", tag="通道")
        payload["warning"] = "无法自动跟踪，请用平台消息 ID 核对，勿重复发送。"
        if pending:
            payload.update(outcome="unknown", error=payload["warning"])
    return state
