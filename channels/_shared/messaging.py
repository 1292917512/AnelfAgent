"""频道出站预检、分段及真实回执汇总。

模型可见：失败时保留平台错误码、核对建议及已受理的分段，不把剩余段视为已发送。
Token 影响：仅失败回执增加少量字段，无额外请求。
缓存影响：仅工具返回和已确认的历史正文，不改稳定前缀。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

import httpx

from agent.channel.delivery import confirms_send, native_message_ids, segment_history
from agent.channel.schemas import SegmentType, SendRequest, SendResponse
from agent.channel.utils.formatter import chunk_text, normalize_at_mentions
from agent.channel.utils.media import MAX_OUTBOUND_FILE_BYTES, resolve_local_file_path

from .receipts import common_progress


@dataclass(frozen=True)
class Part:
    text: str
    file: Path | None = None
    kind: SegmentType = SegmentType.TEXT
    mime: str = ""

    @property
    def history_text(self) -> str:
        """分别确认的无正文附件也需要在历史中保留已发送的事实。"""
        return segment_history(self.kind, self.text) if self.file else self.text


_FILE_TYPES = {SegmentType.IMAGE, SegmentType.AUDIO, SegmentType.VOICE, SegmentType.VIDEO, SegmentType.FILE}


def parts(
    request: SendRequest, text_limit: int, file_limit: int = 0, *, mention: Callable[[str], str] | None = None,
    markdown: bool = False, measure: Callable[[str], int] = len,
) -> list[Part]:
    """按请求顺序预检所有段，保留换行，说明文字首段附在文件上。"""
    result: list[Part] = []
    if text_limit < 1:
        raise ValueError("无效的文本上限")
    for segment in request.segments:
        path = None
        if segment.type == SegmentType.TEXT:
            text = segment.content
        elif segment.type == SegmentType.AT and mention:
            text = mention(segment.at_user_id)
        elif segment.type in _FILE_TYPES and file_limit:
            path = Path(resolve_local_file_path(segment.file_path or segment.content))
            if not path.is_file() or not 0 < path.stat().st_size <= min(file_limit, MAX_OUTBOUND_FILE_BYTES):
                raise ValueError("附件为空、不可读或超过频道上限")
            text = segment.caption
        else:
            raise ValueError(f"不支持的消息段 {segment.type.value}")
        if not path and not text.strip():
            raise ValueError("消息正文为空")
        if segment.type != SegmentType.AT:
            text = normalize_at_mentions(text, mention)
        chunks = chunk_text(text, text_limit, markdown=markdown, measure=measure)
        result.append(Part(chunks[0], path, segment.type, segment.mime_type))
        result.extend(Part(chunk) for chunk in chunks[1:])
    if not result:
        raise ValueError("发送请求为空")
    return result


class UnconfirmedDelivery(Exception):
    """请求可能已提交，但没有可靠的结果。"""


class _HistoryPart(Protocol):
    """平台可自行编码请求，只需为每次提交提供相应的历史正文。"""

    @property
    def history_text(self) -> str: ...


_Part = TypeVar("_Part", bound=_HistoryPart)
PartSender = Callable[[Part], Awaitable[str | SendResponse | None]]


def receipt_id(response: httpx.Response, field: str = "id") -> str:
    """写入已返回成功但凭据无法辨认时，交给调用者核对，不能按拒收处理。"""
    response.raise_for_status()
    try:
        body = response.json()
    except ValueError as exc:
        raise UnconfirmedDelivery("提交后未收到有效的 JSON 回执") from exc
    value = body.get(field) if isinstance(body, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise UnconfirmedDelivery("提交后回执缺少消息 ID")
    return value


async def send_parts(
    plan: list[_Part], send: Callable[[_Part], Awaitable[str | SendResponse | None]],
) -> SendResponse:
    """仅在整批有明确回执时确认，保留受理中的 ID 和确实提交的前段。"""
    if not plan:
        return SendResponse(success=False, error="发送请求为空")
    ids: list[str] = []
    files: list[str] = []
    methods: list[str] = []
    pending = ""
    status: str | None = None
    quote: str | None = None
    thread: str | None = None
    for index, part in enumerate(plan):
        receipt = None
        try:
            receipt = await send(part)
            if isinstance(receipt, SendResponse):
                payload = receipt.model_dump(exclude_none=True)
                mids = native_message_ids(payload)
                if receipt.outcome == "pending" and not receipt.error:
                    if not mids:
                        raise UnconfirmedDelivery("受理凭据缺少消息 ID")
                    pending = common_progress(pending, receipt.status) or "accepted"
                elif not confirms_send(payload):
                    if receipt.outcome == "unknown":
                        raise UnconfirmedDelivery(receipt.error or "未确认发送")
                    raise ValueError(receipt.error or "发送被拒")
                else:
                    status = common_progress(status, receipt.status)
                ids.extend(mids)
                files.extend(receipt.file_ids or ())
                quote = quote or receipt.submitted_reply_to
                thread = thread or receipt.submitted_thread
                methods.extend(receipt.methods or ())
            elif receipt:
                ids.append(receipt)
        except Exception as exc:
            uncertain = isinstance(exc, (TimeoutError, ConnectionError, UnconfirmedDelivery, httpx.TransportError))
            detail = str(exc)
            if isinstance(exc, httpx.HTTPStatusError):
                status_code = exc.response.status_code
                uncertain = status_code == 408 or status_code >= 500
                detail = f"HTTP {status_code}"
            outcome = "unknown" if uncertain else "failed"
            reported = receipt if isinstance(receipt, SendResponse) else None
            return SendResponse(
                success=False, message_id=ids[0] if ids else None, message_ids=ids, status=pending or None,
                code=reported.code if reported else None, hint=reported.hint if reported else None,
                retryable=False if index or uncertain else (reported.retryable if reported else None),
                outcome="partial" if index else outcome, part_outcome=outcome, parts_completed=index,
                parts_total=len(plan),
                accepted_parts=[p.history_text for p in plan[:index]] if pending or status == "sent" else None,
                confirmed_content="".join(p.history_text for p in plan[:index]) if index and not pending else None,
                submitted_reply_to=quote, submitted_thread=thread, file_ids=files or None, methods=methods or None,
                error=f"第 {index + 1}/{len(plan)} 段发送失败，前 {index} 段已受理: {detail}",
            )
    return SendResponse(
        success=not pending, message_id=ids[0] if ids else None, message_ids=ids, status=pending or status,
        outcome="pending" if pending else None, submitted_reply_to=quote, submitted_thread=thread,
        file_ids=files or None, methods=methods or None,
        accepted_parts=[p.history_text for p in plan] if (pending or status == "sent") and len(plan) > 1 else None,
    )
