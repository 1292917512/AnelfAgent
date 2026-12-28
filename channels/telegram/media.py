"""Telegram 文件引用、相册交接和原生下载。

模型按原文收到文件 ID、相册号、片长和失败状态，视觉只读已落盘的图片。
Token 增量为原生 ID 和短标签，失败时额外给出可用的重取工具。
缓存随消息追加，本地路径按文件身份复用，不注入 Bot API URL，不改稳定前缀。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agent.channel.media import MAX_DOWNLOAD_SIZE, get_upload_dir
from agent.channel.schemas import AdapterMessage, MessageSegment, SegmentType
from agent.channel.utils.media import safe_filename
from channels._shared.batches import InboundBatches
from core.log import log

if TYPE_CHECKING:
    from telegram import Bot

_MEDIA = (
    ("photo", SegmentType.IMAGE, "image/jpeg", "jpg"),
    ("voice", SegmentType.VOICE, "audio/ogg", "ogg"),
    ("video", SegmentType.VIDEO, "video/mp4", "mp4"),
    ("video_note", SegmentType.VIDEO, "video/mp4", "mp4"),
    ("animation", SegmentType.VIDEO, "video/mp4", "mp4"),
    ("audio", SegmentType.AUDIO, "audio/mpeg", "mp3"),
    ("document", SegmentType.FILE, "", ""),
)
_ALBUM_QUIET = 0.45


def media_segment(message: Any) -> MessageSegment | None:
    """先登记原生身份。下载耗时不能改变相册归属和消息顺序。"""
    for attr, kind, mime, ext in _MEDIA:
        media = getattr(message, attr, None)
        if not media:
            continue
        if attr == "photo":
            media = media[-1]
        duration = getattr(media, "duration", None) or 0
        name = getattr(media, "file_name", None)
        if not name and ext:
            name = f"{getattr(media, 'file_unique_id', '') or attr}.{ext}"
        return MessageSegment(
            type=kind, file_id=media.file_id, file_name=name or "",
            file_size=getattr(media, "file_size", None) or 0,
            mime_type=getattr(media, "mime_type", None) or mime,
            duration=duration.total_seconds() if isinstance(duration, timedelta) else float(duration),
            media_group_id=str(getattr(message, "media_group_id", None) or ""),
            download_tool="telegram_download_file",
        )
    return None


def _target(segment: MessageSegment, suffix: str = "") -> Path:
    digest = hashlib.sha256(segment.file_id.encode()).hexdigest()[:24]
    fallback = "attachment" + (suffix if re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", suffix) else ".bin")
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", safe_filename(segment.file_name, fallback)).strip(" .")
    if len(name.encode("utf-8")) > 180:
        suffix = Path(name).suffix[:16]
        name = Path(name).stem.encode("utf-8")[:140].decode("utf-8", "ignore") + suffix
    return Path(get_upload_dir()) / segment.type.value / f"{digest}_{name or fallback}"


def _reuse(target: Path, segment: MessageSegment) -> bool:
    try:
        size = target.stat().st_size
    except FileNotFoundError:
        return False
    if not target.is_file() or not 0 < size <= MAX_DOWNLOAD_SIZE or segment.file_size not in (0, size):
        return False
    segment.file_size = size
    segment.file_path = str(target)
    segment.download_status = ""
    return True


async def download_file(bot: Bot, segment: MessageSegment) -> None:
    """只发布已下载完整的文件。Telegram 返回的临时 URL 可能含凭据，始终留在 SDK 内部。"""
    segment.download_status = "failed"
    segment.file_path = ""
    partial: Path | None = None
    try:
        if segment.file_size > MAX_DOWNLOAD_SIZE:
            segment.download_status = "too_large"
            return
        target = _target(segment)
        if _reuse(target, segment):
            return
        remote = await bot.get_file(segment.file_id)
        size = remote.file_size if isinstance(getattr(remote, "file_size", None), int) else segment.file_size
        if size and size > MAX_DOWNLOAD_SIZE:
            segment.download_status = "too_large"
            return
        if not segment.file_name:
            target = _target(segment, Path(remote.file_path or "").suffix)
            if _reuse(target, segment):
                return
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{uuid4().hex}.part")
        await remote.download_to_drive(partial)
        actual = partial.stat().st_size
        if not actual or (size and actual != size) or actual > MAX_DOWNLOAD_SIZE:
            raise OSError("下载文件大小不符")
        partial.replace(target)
        partial = None
        segment.file_size = actual
        segment.file_path = str(target)
        segment.download_status = ""
    except Exception as exc:
        log(f"Telegram 附件下载失败 ({segment.type.value}): {type(exc).__name__}", "WARNING", tag="通道")
    finally:
        if partial is not None:
            try:
                partial.unlink(missing_ok=True)
            except OSError as exc:
                log(f"Telegram 下载临时文件清理失败: {type(exc).__name__}", "DEBUG", tag="通道")


class MediaReceiver:
    """在 PTB 的事件循环内收齐相邻相册成员，再有界下载，整批交给同一次感知。"""

    def __init__(self, bot: Bot, deliver: Callable[[list[AdapterMessage]], Awaitable[None]]) -> None:
        self._bot = bot
        self._deliver = deliver
        self._downloads = asyncio.Semaphore(4)
        self._batches = InboundBatches(self._resolve)

    async def receive(self, message: AdapterMessage) -> None:
        key = (message.channel.channel_id, message.session_id)
        group = "" if message.revision else next((s.media_group_id for s in message.segments if s.media_group_id), "")
        await self._batches.submit(key, message, group=group, quiet=_ALBUM_QUIET if group else 0)

    async def _download(self, segment: MessageSegment) -> None:
        async with self._downloads:
            await download_file(self._bot, segment)

    async def _resolve(self, messages: list[AdapterMessage]) -> None:
        trigger = any(m.trigger_mind for m in messages)
        async with asyncio.TaskGroup() as tasks:
            for message in messages:
                message.trigger_mind = trigger
                for segment in message.segments:
                    if segment.file_id:
                        tasks.create_task(self._download(segment))
        await self._deliver(messages)

    async def close(self) -> None:
        await self._batches.close(drain=True)
