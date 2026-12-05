"""频道出站预检、分段及真实回执汇总。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from agent.channel.schemas import SegmentType, SendRequest, SendResponse
from agent.channel.utils.formatter import normalize_at_mentions
from agent.channel.utils.media import MAX_OUTBOUND_FILE_BYTES, resolve_local_file_path


@dataclass(frozen=True)
class Part:
    text: str
    file: Path | None = None
    kind: SegmentType = SegmentType.TEXT
    mime: str = ""


_FILE_TYPES = {SegmentType.IMAGE, SegmentType.AUDIO, SegmentType.VOICE, SegmentType.VIDEO, SegmentType.FILE}


def parts(
    request: SendRequest, text_limit: int, file_limit: int = 0, *, mention: Callable[[str], str] | None = None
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
        chunks = [text[i : i + text_limit] for i in range(0, len(text), text_limit)] or [""]
        result.append(Part(chunks[0], path, segment.type, segment.mime_type))
        result.extend(Part(chunk) for chunk in chunks[1:])
    if not result:
        raise ValueError("发送请求为空")
    return result


async def send_parts(plan: list[Part], send: Callable[[Part], Awaitable[str | None]]) -> SendResponse:
    ids: list[str] = []
    for index, part in enumerate(plan):
        try:
            receipt = await send(part)
        except Exception as exc:
            return SendResponse(
                success=False,
                message_id=ids[0] if ids else None,
                message_ids=ids,
                error=f"第 {index + 1}/{len(plan)} 段发送失败，前 {index} 段已受理: {exc}",
            )
        if receipt:
            ids.append(receipt)
    return SendResponse(success=True, message_id=ids[0] if ids else None, message_ids=ids)
