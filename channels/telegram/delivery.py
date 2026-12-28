"""统一消息发送入口 -- 参照 openclaw bot/delivery.ts。

处理：文本分块、reply_to 策略、媒体发送、内联键盘、格式化。
"""

from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path
from typing import Any, List, Optional, Union

from agent.channel.schemas import SendResponse
from agent.channel.utils.formatter import chunk_text
from channels._shared.messaging import Part, UnconfirmedDelivery, send_parts

from . import send as tg_send
from .errors import unconfirmed_send
from .format import markdown_to_telegram_html
from .helpers import build_inline_keyboard, split_caption
from .types import InlineKeyboard, ThreadSpec


async def deliver_reply(
    bot: Any,
    chat_id: Union[str, int],
    content: str,
    *,
    reply_to: Optional[str] = None,
    reply_to_mode: str = "first",
    media_files: Optional[List[str]] = None,
    thread: Optional[ThreadSpec] = None,
    parse_mode: str = "html",
    buttons: Optional[InlineKeyboard] = None,
    text_limit: int = 4096,
    link_preview: bool = True,
) -> SendResponse:
    """统一的消息发送入口。

    Args:
        bot: Telegram Bot 实例
        chat_id: 目标会话 ID
        content: Markdown 文本内容
        reply_to: 要回复的消息 ID
        reply_to_mode: "first"=仅首条挂引用 / "all"=全部 / "off"=不引用
        media_files: 本地媒体文件路径列表
        thread: 论坛话题
        parse_mode: "html" / "plain"
        buttons: 内联键盘按钮
        text_limit: 单条消息字符限制
        link_preview: 链接预览
    """
    reply_to_id = _resolve_reply_id(reply_to) if reply_to_mode != "off" else None
    reply_markup = build_inline_keyboard(buttons)
    plan: list[Part] = []
    if media_files:
        caption, follow_up = split_caption(content)
        plan.append(Part(caption, Path(media_files[0])))
        if follow_up:
            plan.extend(Part(c) for c in chunk_text(follow_up, text_limit, markdown=parse_mode == "html"))
        plan.extend(Part("", Path(path)) for path in media_files[1:])
    elif content.strip():
        plan.extend(Part(c) for c in chunk_text(content, text_limit, markdown=parse_mode == "html"))

    async def post(part: Part) -> SendResponse:
        first = part is plan[0]
        anchor = reply_to_id if first or reply_to_mode == "all" else None
        markup = reply_markup if first else None
        html = parse_mode == "html" and bool(part.text)
        text = markdown_to_telegram_html(part.text) if html else part.text
        pm = "HTML" if html else None
        try:
            if part.file:
                mime = mimetypes.guess_type(part.file.name)[0] or "application/octet-stream"
                sender, options = _resolve_media_sender(mime)
                data = await asyncio.to_thread(part.file.read_bytes)
                mid = await sender(bot, chat_id, data, caption=text or None, parse_mode=pm,
                                   reply_to_message_id=anchor, thread=thread, **options,
                                   **({"reply_markup": markup} if markup else {}))
            else:
                mid = await tg_send.send_text(bot, chat_id, text, parse_mode=pm, fallback_text=part.text,
                                              reply_to_message_id=anchor, thread=thread, reply_markup=markup,
                                              link_preview=link_preview)
        except Exception as exc:
            if unconfirmed_send(exc):
                raise UnconfirmedDelivery(str(exc) or "Telegram 未返回发送结果") from exc
            raise
        return SendResponse(
            success=True, message_id=str(mid), submitted_reply_to=str(anchor) if anchor else None,
            submitted_thread=str(thread.id) if thread and thread.id is not None else None,
        )

    return await send_parts(plan, post)


def _resolve_reply_id(reply_to: Optional[str]) -> Optional[int]:
    if not reply_to:
        return None
    try:
        message_id = int(reply_to)
        return message_id if message_id > 0 else None
    except (ValueError, TypeError):
        return None


def _resolve_media_sender(mime: str):
    """根据 MIME 类型选择发送函数。"""
    if mime.startswith("image/gif") or mime == "video/mp4":
        if mime.startswith("image/gif"):
            return tg_send.send_animation, {}
        return tg_send.send_video, {}
    if mime.startswith("image/"):
        return tg_send.send_photo, {}
    if mime.startswith("video/"):
        return tg_send.send_video, {}
    if mime.startswith("audio/"):
        if "ogg" in mime or "opus" in mime:
            return tg_send.send_voice, {}
        return tg_send.send_audio, {}
    return tg_send.send_file, {}
