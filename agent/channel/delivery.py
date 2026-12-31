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

from core.entity import EntityRegistry
from core.log import log
from core.tags import etag_all, tag_label
from core.tool_results import tool_result_status

from .references import reference_row_id, reply_reference
from .schemas import SegmentType, SendResponse, SendSegment

DeliveryMode = Literal["internal", "channel", "auto", "event", "silent"]
DeliveryStatus = Literal["pending", "accepted", "sent", "failed", "unknown", "skipped"]


OUTPUT_TOOL_NAMES = frozenset({"send_message", "send_photo", "send_voice", "send_file"})


def is_delivery_tool(name: str) -> bool:
    """通用输出与频道自声明的投递工具共享回执判断，不按工具名猜测。"""
    if name in OUTPUT_TOOL_NAMES:
        return True
    entry = EntityRegistry.get(name)
    return entry is not None and entry.meta.get("outbound") is True


def native_message_ids(payload: Mapping[str, object]) -> tuple[str, ...]:
    """保留平台返回的分段顺序，单值回执补充去重。拒绝把字符串逐字符拆成 ID。"""
    parts = payload.get("message_ids")
    values = list(parts) if isinstance(parts, (list, tuple)) else []
    values.append(payload.get("message_id"))
    return tuple(dict.fromkeys(
        str(mid).strip() for mid in values
        if type(mid) in (int, str) and str(mid).strip()
    ))


def confirms_send(payload: Mapping[str, object]) -> bool:
    """明确成功且无冲突。排队或异步受理只确认请求进入通道。"""
    if not (payload.get("success") is True or payload.get("ok") is True):
        return False
    unsettled = {
        "queued", "accepted", "scheduled", "pending", "running", "sending", "unknown", "partial",
        "failed", "cancelled", "canceled", "undelivered", "rejected", "error",
    }
    if any(str(payload.get(key, "")).lower() in unsettled for key in ("status", "outcome")):
        return False
    return tool_result_status(payload) == "ok"


def segment_history(kind: SegmentType, text: str) -> str:
    """保留实际文本或无正文的附件类型，避免把文件路径当成正文。"""
    if text or kind == SegmentType.TEXT:
        return text
    return {
        SegmentType.IMAGE: "[图片]", SegmentType.AUDIO: "[音频]",
        SegmentType.VOICE: "[语音]", SegmentType.VIDEO: "[视频]",
    }.get(kind, "[文件]")


def combine_segments(segments: Sequence[SendSegment], receipts: Sequence[SendResponse]) -> SendResponse:
    """合并独立段的回执。单段保留平台内部拆分详情，多段标明实际完成的位置。"""
    if len(receipts) == 1:
        return receipts[0]
    ids = list(dict.fromkeys(mid for item in receipts for mid in item.message_ids))
    complete = [i for i, item in enumerate(receipts, 1) if item.success]
    issues = [item for item in receipts if not item.success]
    result = SendResponse(
        success=not issues, message_ids=ids, message_id=ids[0] if ids else None,
        submitted_reply_to=next((item.submitted_reply_to for item in receipts if item.submitted_reply_to), None),
        submitted_thread=next((item.submitted_thread for item in receipts if item.submitted_thread), None),
        methods=[m for item in receipts for m in item.methods or ()] or None,
        file_ids=[fid for item in receipts for fid in item.file_ids or ()] or None,
    )
    if not issues:
        return result
    result.parts_completed, result.parts_total = len(complete), len(segments)
    result.completed_segments = complete
    uncertain = any(item.outcome in {"unknown", "pending"} or item.part_outcome == "unknown" for item in issues)
    result.part_outcome = "unknown" if uncertain else "failed"
    partial = bool(complete) or any(item.outcome == "partial" for item in issues)
    result.outcome = "partial" if partial else result.part_outcome
    if len(issues) == 1:
        result.code, result.hint = issues[0].code, issues[0].hint
    if partial or uncertain or any(item.retryable is False for item in issues):
        result.retryable = False
    errors, confirmed = [], []
    for index, (seg, item) in enumerate(zip(segments, receipts, strict=True), 1):
        if item.success:
            confirmed.append(segment_history(seg.type, seg.content if seg.type == SegmentType.TEXT else seg.caption))
        else:
            errors.append(f"第 {index} 段 {seg.type.value}: {item.error or item.status or '未确认'}")
            if item.confirmed_content:
                confirmed.append(item.confirmed_content)
    result.error = "；".join(errors)
    result.confirmed_content = "\n".join(confirmed) or None
    return result


def confirmed_delivery_scope(payload: object) -> str:
    """仅明确成功且带投递目标的回执能确认送达。"""
    if not isinstance(payload, dict) or not confirms_send(payload):
        return ""
    tags = dict(etag_all(str(payload.get("delivery", ""))))
    return tags.get("delivery_scope", "") if tags.get("delivery_status") == "sent" else ""


def accepted_delivery_scope(payload: object) -> str:
    """只有携带跟踪凭据的异步发送可以等待回调，不等价于发送成功。"""
    if (not isinstance(payload, dict) or payload.get("outcome") != "pending" or not native_message_ids(payload)
            or payload.get("tracking") is not True or payload.get("error")):
        return ""
    tags = dict(etag_all(str(payload.get("delivery", ""))))
    return tags.get("delivery_scope", "") if tags.get("delivery_status") == "accepted" else ""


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
    waiting: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class _DeliveryView:
    """每次模型请求单独发布视图，旧请求派生的发送任务不能读取后来才展示的原文。"""

    current: dict[str, dict[int, str]]
    references: dict[str, dict[int, str]]


_capture: ContextVar[_DeliveryCapture | None] = ContextVar("delivery_capture", default=None)
_observed_inputs: ContextVar[_DeliveryView | None] = ContextVar("delivery_inputs", default=None)


@contextmanager
def capture_deliveries(scope: str, *, acknowledge: Acknowledge | None = None) -> Iterator[None]:
    """隔离一轮执行的回执；嵌套执行与结束后迟到的后台发送不污染父轮。"""
    capture = _DeliveryCapture(scope, acknowledge=acknowledge)
    token = _capture.set(capture)
    input_token = _observed_inputs.set(None)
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
    # 下一轮可能只展示进度。保留可显式引用的原文，不扩大无引用发送的结算范围。
    previous = _observed_inputs.get()
    references = previous.references.copy() if previous else {}
    for scope, rows in observed.items():
        if visible := {key: mid for key, mid in rows.items() if mid}:
            references[scope] = references.get(scope, {}) | visible
    _observed_inputs.set(_DeliveryView(observed, references))


def displayed_references(scope: str) -> Mapping[int, str]:
    """当前执行读到过的目标会话原文。摘要、预览和其他执行的来信不在其中。"""
    capture, view = _capture.get(), _observed_inputs.get()
    return view.references.get(scope, {}) if capture and capture.active and view else {}


def delivery_inputs(scope: str, *, reply_to_message_id: str = "") -> frozenset[int]:
    """冻结发起发送时可见的原文。指定引用只确认唯一匹配项，其他话题继续排队。"""
    if not reply_to_message_id:
        capture, view = _capture.get(), _observed_inputs.get()
        return frozenset(view.current.get(scope, {})) if capture and capture.active and view else frozenset()
    rows = displayed_references(scope)
    if selected := reference_row_id(reply_to_message_id):
        native = rows.get(selected)
        if native and reply_reference(selected, native) == reply_to_message_id:
            return frozenset({selected})
        return frozenset()
    matches = frozenset(row_id for row_id, message_id in rows.items() if message_id == reply_to_message_id)
    return matches if len(matches) == 1 else frozenset()


def observe_reply_inputs(ids: frozenset[int]) -> None:
    capture = _capture.get()
    if capture and capture.active:
        capture.inputs |= ids


def pending_delivery_inputs(scope: str, observed: frozenset[int]) -> frozenset[int]:
    """当前会话使用本轮已读行，跨会话使用调用前冻结的原文。"""
    capture = _capture.get()
    if capture and capture.active and scope == capture.scope:
        return capture.inputs
    return observed


def defer_delivery(scope: str, inputs: frozenset[int]) -> None:
    capture = _capture.get()
    if capture and capture.active and scope == capture.scope:
        capture.waiting |= inputs


def waiting_inputs() -> frozenset[int]:
    capture = _capture.get()
    return capture.waiting - capture.delivered if capture and capture.active else frozenset()


def delivered_inputs() -> frozenset[int]:
    capture = _capture.get()
    return capture.delivered if capture and capture.active else frozenset()


def record_delivery(scope: str, *, interim: bool = False) -> None:
    """记录当前会话已成功发送的次数。"""
    capture = _capture.get()
    if capture and capture.active and scope == capture.scope:
        from core.activity import mark_turn
        mark_turn("delivered")
        if interim:
            return
        capture.delivered |= capture.inputs
        capture.count += 1


async def confirm_delivery(scope: str, inputs: frozenset[int], *, interim: bool = False) -> None:
    """投递已经发生，确认失败只上报，不能将发送动作重试。"""
    capture = _capture.get()
    if not capture or not capture.active:
        return
    if scope == capture.scope:
        record_delivery(scope, interim=interim)
    elif inputs and capture.acknowledge:
        try:
            await capture.acknowledge(scope, inputs)
        except Exception as exc:
            log(f"已投递但待回复状态收束失败 ({scope}): {exc}", "WARNING", tag="通道")


def delivery_count() -> int:
    """当前执行会话已确认的发送次数。"""
    capture = _capture.get()
    return capture.count if capture is not None and capture.active else 0
