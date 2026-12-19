"""投递事实标签与当前执行链的发送回执。

模型可见：执行上下文与工具结果中的投递方式、状态和目标会话。
Token 影响：每轮一条短状态；审核与发送结果作为有界动态事实追加。
缓存影响：状态置于动态尾部或工具结果，不改 stable/summary/历史前缀。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from core.log import log
from core.tags import tag_label

DeliveryMode = Literal["internal", "channel", "auto", "event", "silent"]
DeliveryStatus = Literal["pending", "sent", "failed", "unknown", "skipped"]


def delivery_tags(mode: DeliveryMode, status: DeliveryStatus, scope: str = "") -> str:
    """编码投递方式、状态与会话归属；标签仅描述事实，不触发发送。"""
    return (tag_label("delivery_mode", mode) + tag_label("delivery_status", status)
            + (tag_label("delivery_scope", scope) if scope else ""))


Acknowledge = Callable[[str, frozenset[int]], Awaitable[None]]


@dataclass
class _DeliveryCapture:
    scope: str
    acknowledge: Acknowledge | None = None
    count: int = 0
    active: bool = True
    inputs: frozenset[int] = frozenset()
    delivered: frozenset[int] = frozenset()


_capture: ContextVar[_DeliveryCapture | None] = ContextVar("delivery_capture", default=None)
_observed_inputs: ContextVar[dict[str, dict[int, str]] | None] = ContextVar("delivery_inputs", default=None)


@contextmanager
def capture_deliveries(scope: str, *, acknowledge: Acknowledge | None = None) -> Iterator[None]:
    """隔离一轮执行的回执；嵌套执行与结束后迟到的后台发送不污染父轮。"""
    capture = _DeliveryCapture(scope, acknowledge=acknowledge)
    token = _capture.set(capture)
    input_token = _observed_inputs.set({})
    try:
        yield
    finally:
        capture.active = False
        _observed_inputs.reset(input_token)
        _capture.reset(token)


def observe_delivery_context(messages: Sequence[Mapping[str, object]]) -> None:
    """只接受完整展示的跨会话用户原文，摘录和系统通知不参与确认。"""
    capture = _capture.get()
    if capture is None or not capture.active:
        return
    observed: dict[str, dict[int, str]] = {}
    for message in messages:
        source = message.get("_source")
        if not isinstance(source, dict) or source.get("origin") != "cross_channel_narrative":
            continue
        scope, row_id = source.get("scope"), source.get("id")
        if source.get("role") == "user" and isinstance(scope, str) and isinstance(row_id, int) and row_id > 0:
            observed.setdefault(scope, {})[row_id] = str(source.get("message_id") or "")
    _observed_inputs.set(observed)


def delivery_inputs(scope: str, *, reply_to_message_id: str = "") -> frozenset[int]:
    """冻结发起发送时可见的原文。指定引用只确认唯一匹配项，其他话题继续排队。"""
    capture, observed = _capture.get(), _observed_inputs.get()
    if not capture or not capture.active or not observed:
        return frozenset()
    rows = observed.get(scope, {})
    if not reply_to_message_id:
        return frozenset(rows)
    matches = frozenset(row_id for row_id, message_id in rows.items() if message_id == reply_to_message_id)
    return matches if len(matches) == 1 else frozenset()


def observe_reply_inputs(ids: frozenset[int]) -> None:
    capture = _capture.get()
    if capture and capture.active:
        capture.inputs |= ids


def delivered_inputs() -> frozenset[int]:
    capture = _capture.get()
    return capture.delivered if capture and capture.active else frozenset()


def record_delivery(scope: str) -> None:
    """记录当前会话已成功发送的次数。"""
    capture = _capture.get()
    if capture and capture.active and scope == capture.scope:
        from core.activity import mark_turn
        mark_turn("delivered")
        capture.delivered |= capture.inputs
        capture.count += 1


async def confirm_delivery(scope: str, inputs: frozenset[int]) -> None:
    """投递已经发生，确认失败只上报，不能将发送动作重试。"""
    capture = _capture.get()
    if not capture or not capture.active:
        return
    if scope == capture.scope:
        record_delivery(scope)
    elif inputs and capture.acknowledge:
        try:
            await capture.acknowledge(scope, inputs)
        except Exception as exc:
            log(f"已投递但待回复状态收束失败 ({scope}): {exc}", "WARNING", tag="通道")


def delivery_count() -> int:
    """当前执行会话已确认的发送次数。"""
    capture = _capture.get()
    return capture.count if capture is not None and capture.active else 0
