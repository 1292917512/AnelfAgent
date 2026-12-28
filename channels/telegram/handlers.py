"""入站消息处理器 -- 参照 openclaw bot-handlers.ts。

模型看到原生消息、定向依据与带有面板引用的独立按钮事件。
Token 增量为定向标签、事件 ID 和有界引用摘要，普通文本不重复。
缓存仅追加会话历史，不改变稳定前缀。
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, List, Optional
from uuid import uuid4

from agent.channel.group_trigger import sample_unmentioned_group_message
from agent.channel.schemas import (
    AdapterChannel,
    AdapterMessage,
    AdapterUser,
    ChannelType,
    MessageKind,
    MessageSegment,
    SegmentType,
)
from core.log import log
from core.tags import at_uid_tag, forward_tag, tag_label

from .context import build_message_context
from .helpers import build_sender_label, strip_bot_mention
from .types import ReplyTarget

if TYPE_CHECKING:
    from telegram import Update
    from telegram.ext import ContextTypes


def _safe_filename(name: str) -> str:
    """移除文件名中的非法字符。"""
    return re.sub(r'[<>:"/\\|?*]', '_', name)


def _upload_dir(type_dir: str) -> str:
    """下载目录：<workspace_root>/uploads/<type_dir>（workspace_root 取 ConfigManager）。"""
    try:
        from core.config import ConfigManager
        ws = str(ConfigManager.get("workspace_root", "workspace") or "workspace")
    except Exception:
        ws = "workspace"
    dl_dir = os.path.abspath(os.path.join(ws, "uploads", type_dir))
    os.makedirs(dl_dir, exist_ok=True)
    return dl_dir


async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    bot_username: str,
    require_mention: bool,
    unmentioned_trigger_percent: float = 0,
    on_message: Callable[[AdapterMessage], Awaitable[None]],
    edited: bool = False,
) -> None:
    """普通消息和编辑共用身份、原引用、媒体及唤醒规则。"""
    received_ns = time.time_ns()
    msg_ctx = build_message_context(update, bot_username, context.bot.id)
    if msg_ctx is None:
        return

    message = update.effective_message
    content, segments = await _async_extract(message, context)
    if not content and not segments:
        log(f"Telegram 消息内容为空，跳过 (chat={msg_ctx.chat_id})", "DEBUG")
        return

    if msg_ctx.was_mentioned:
        content = strip_bot_mention(content, bot_username) or content

    adapter_msg = _build_adapter_message(
        update, f"[编辑] {content}" if edited else content,
        segments=segments,
        is_to_me=msg_ctx.was_mentioned,
        trigger_mind=msg_ctx.was_mentioned or not require_mention or sample_unmentioned_group_message(
            unmentioned_trigger_percent, str(msg_ctx.chat_id), str(msg_ctx.message_id),
        ),
        reply_context=msg_ctx.reply_target,
        forward_origin=msg_ctx.forward_origin,
    )
    adapter_msg.received_ns = received_ns
    date = getattr(message, "edit_date" if edited else "date", None)
    adapter_msg.timestamp = date.timestamp() if isinstance(date, datetime) else received_ns / 1e9
    if msg_ctx.is_group and msg_ctx.was_mentioned:
        adapter_msg.addressed_by = "reply" if msg_ctx.implicit_mention else "mention"
    log(f"Telegram 分发消息: chat={msg_ctx.chat_id} user={msg_ctx.sender_name} content={content[:100]}")
    await on_message(adapter_msg)


async def handle_callback_query(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    on_message: Callable[[AdapterMessage], Awaitable[None]],
) -> None:
    """内联按钮回调处理。"""
    received_ns = time.time_ns()
    query = update.callback_query
    if not query or not query.data:
        return
    try:
        await query.answer()
    except Exception as e:
        log(f"回调查询应答失败: {e}", "DEBUG")

    if update.effective_chat is None or update.effective_message is None:
        return
    panel = update.effective_message
    adapter_msg = _build_adapter_message(update, query.data, is_to_me=True)
    adapter_msg.kind = MessageKind.EVENT
    adapter_msg.addressed_by = "interaction"
    adapter_msg.message_id = str(query.id)
    adapter_msg.reply_to_id = str(panel.message_id)
    adapter_msg.reply_content = (getattr(panel, "text", "") or getattr(panel, "caption", "") or "")[:200]
    adapter_msg.received_ns = received_ns
    adapter_msg.timestamp = received_ns / 1e9
    await on_message(adapter_msg)


async def handle_edited_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    bot_username: str,
    require_mention: bool,
    unmentioned_trigger_percent: float = 0,
    on_message: Callable[[AdapterMessage], Awaitable[None]],
) -> None:
    """保留原消息所处的话题与引用链。"""
    await handle_message(
        update, context, bot_username=bot_username, require_mention=require_mention,
        unmentioned_trigger_percent=unmentioned_trigger_percent, on_message=on_message, edited=True,
    )


async def handle_channel_post(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    on_message: Callable[[AdapterMessage], Awaitable[None]],
    channel_post_trigger: bool = False,
) -> None:
    """频道消息处理。

    channel_post_trigger=False（默认）时帖子仅感知入窗、不唤醒 Mind，
    避免任何频道帖子都触发思考；True 时按 @Bot 消息同等处理。
    """
    received_ns = time.time_ns()
    post = update.channel_post
    if not post:
        return

    chat = update.effective_chat
    content, segments = await _async_extract(post, context)
    if not content and not segments:
        return

    sender_id = ""
    sender_name = ""
    if post.sender_chat:
        sender_id = str(post.sender_chat.id)
        sender_name = getattr(post.sender_chat, "title", "") or sender_id
    elif post.from_user:
        sender_id = str(post.from_user.id)
        sender_name = build_sender_label(post.from_user)

    # 注入转发来源
    forward_origin = _extract_forward_origin_from_msg(post)
    if forward_origin:
        content = f"{tag_label(forward_tag.get_tag_name(), forward_origin)}\n{content}" if content else tag_label(forward_tag.get_tag_name(), forward_origin)

    adapter_msg = AdapterMessage(
        message_id=str(post.message_id),
        received_ns=received_ns,
        timestamp=post.date.timestamp() if isinstance(getattr(post, "date", None), datetime) else received_ns / 1e9,
        sender=AdapterUser(
            platform="telegram",
            user_id=sender_id,
            user_name=sender_name,
        ),
        channel=AdapterChannel(
            channel_id=str(chat.id) if chat else sender_id,
            channel_type=ChannelType.GROUP,
            channel_name=getattr(chat, "title", "") or "",
        ),
        content=content,
        segments=segments,
        is_to_me=channel_post_trigger,
        trigger_mind=channel_post_trigger,
    )
    await on_message(adapter_msg)


# ------------------------------------------------------------------
# 内部辅助
# ------------------------------------------------------------------

async def _tg_download(
    context: ContextTypes.DEFAULT_TYPE,
    file_id: str,
    seg_type: SegmentType,
    unique_id: str = "",
    default_ext: str = "",
    hint_name: str = "",
) -> tuple[str, str]:
    """从 Telegram Bot API 下载文件到本地 <workspace_root>/uploads/。

    返回 (local_path, tg_file_path)。失败返回 ("", "")。
    """
    type_dir = {
        SegmentType.IMAGE: "image", SegmentType.VOICE: "voice",
        SegmentType.AUDIO: "audio", SegmentType.VIDEO: "video",
        SegmentType.FILE: "file",
    }.get(seg_type, "file")

    try:
        file = await context.bot.get_file(file_id)
        tg_path = file.file_path or ""

        if hint_name:
            safe_name = _safe_filename(hint_name)
        else:
            ext = default_ext or (tg_path.rsplit(".", 1)[-1] if "." in (tg_path or "") else "bin")
            short = unique_id[:12] if unique_id else file_id[:12]
            safe_name = _safe_filename(f"{short}.{ext}")

        dl_dir = _upload_dir(type_dir)
        local_path = os.path.join(dl_dir, f"{uuid4().hex}_{safe_name}")
        await file.download_to_drive(local_path)
        return local_path, tg_path
    except Exception as exc:
        log(f"Telegram 下载 {seg_type.value} 失败: {exc}", "WARNING")
        return "", ""


def _parse_mentions(text: str, entities: list) -> str:
    """解析消息中的 @ 提及，转换为 [at_uid:xxx] 标准标签。"""
    if not entities or not text:
        return text

    sorted_entities = sorted(entities, key=lambda e: getattr(e, "offset", 0), reverse=True)

    result = text.encode("utf-16-le")
    for entity in sorted_entities:
        ent_type = getattr(entity, "type", None)
        offset = getattr(entity, "offset", 0)
        length = getattr(entity, "length", 0)
        if ent_type == "text_mention":
            user = getattr(entity, "user", None)
            if user:
                at_text = tag_label(at_uid_tag.get_tag_name(), str(user.id)).encode("utf-16-le")
                result = result[:2 * offset] + at_text + result[2 * (offset + length):]

    return result.decode("utf-16-le")


async def _async_extract(
    message: Any, context: ContextTypes.DEFAULT_TYPE
) -> tuple[str, List[MessageSegment]]:
    """异步提取消息内容和媒体段。"""
    segments: List[MessageSegment] = []
    caption = _parse_mentions(message.caption or "", message.caption_entities or [])

    if message.text:
        entities = message.entities or []
        text = _parse_mentions(message.text, entities)
        return text, segments

    if message.photo:
        photo = message.photo[-1]
        uid = getattr(photo, "file_unique_id", photo.file_id[:12])
        local, _ = await _tg_download(context, photo.file_id, SegmentType.IMAGE,
                                       unique_id=uid, default_ext="jpg")
        if local:
            segments.append(MessageSegment(
                type=SegmentType.IMAGE, url=local, file_path=local,
                file_name=os.path.basename(local),
            ))
        return caption, segments

    if message.sticker:
        emoji = message.sticker.emoji or ""
        is_animated = getattr(message.sticker, "is_animated", False)
        kind = "动态贴纸" if is_animated else "sticker"
        return f"[{kind} {emoji}]".strip(), segments

    if message.voice:
        uid = getattr(message.voice, "file_unique_id", message.voice.file_id[:12])
        local, tg = await _tg_download(context, message.voice.file_id, SegmentType.VOICE,
                                        unique_id=uid, default_ext="ogg")
        if local:
            segments.append(MessageSegment(
                type=SegmentType.VOICE, url=tg, file_path=local,
                duration=float(getattr(message.voice, "duration", 0)),
                mime_type=getattr(message.voice, "mime_type", "audio/ogg"),
                file_name=os.path.basename(local),
            ))
        return caption, segments

    if message.video:
        uid = getattr(message.video, "file_unique_id", message.video.file_id[:12])
        local, tg = await _tg_download(context, message.video.file_id, SegmentType.VIDEO,
                                        unique_id=uid, default_ext="mp4")
        if local:
            segments.append(MessageSegment(
                type=SegmentType.VIDEO, url=tg, file_path=local,
                duration=float(getattr(message.video, "duration", 0)),
                mime_type=getattr(message.video, "mime_type", "video/mp4"),
                file_name=os.path.basename(local),
            ))
        return caption, segments

    if message.video_note:
        uid = getattr(message.video_note, "file_unique_id", message.video_note.file_id[:12])
        local, tg = await _tg_download(context, message.video_note.file_id, SegmentType.VIDEO,
                                        unique_id=uid, default_ext="mp4")
        if local:
            segments.append(MessageSegment(
                type=SegmentType.VIDEO, url=tg, file_path=local,
                duration=float(getattr(message.video_note, "length", 0)),
                mime_type="video/mp4", file_name=os.path.basename(local),
            ))
        return caption, segments

    if message.animation:
        uid = getattr(message.animation, "file_unique_id", message.animation.file_id[:12])
        local, tg = await _tg_download(context, message.animation.file_id, SegmentType.VIDEO,
                                        unique_id=uid, default_ext="mp4")
        if local:
            segments.append(MessageSegment(
                type=SegmentType.VIDEO, url=tg, file_path=local,
                mime_type=getattr(message.animation, "mime_type", "video/mp4"),
                file_name=os.path.basename(local),
            ))
        return caption or "[动画]", segments

    if message.audio:
        title = getattr(message.audio, "title", None) or getattr(message.audio, "file_name", None) or "audio"
        ext = (getattr(message.audio, "file_name", "") or "audio.mp3").rsplit(".", 1)[-1] or "mp3"
        local, tg = await _tg_download(context, message.audio.file_id, SegmentType.AUDIO,
                                        hint_name=f"{_safe_filename(title)}.{ext}")
        if local:
            segments.append(MessageSegment(
                type=SegmentType.AUDIO, url=tg, file_path=local,
                duration=float(getattr(message.audio, "duration", 0)),
                mime_type=getattr(message.audio, "mime_type", "audio/mpeg"),
                file_name=os.path.basename(local),
            ))
        return caption, segments

    if message.document:
        fname = getattr(message.document, "file_name", None) or "unknown"
        local, tg = await _tg_download(context, message.document.file_id, SegmentType.FILE,
                                        hint_name=_safe_filename(fname))
        if local:
            segments.append(MessageSegment(
                type=SegmentType.FILE, url=tg, file_path=local,
                file_name=fname,
                mime_type=getattr(message.document, "mime_type", ""),
            ))
        return caption, segments

    if message.location:
        loc = message.location
        lat, lng = loc.latitude, loc.longitude
        segments.append(MessageSegment(
            type=SegmentType.LOCATION,
            content=f"{lat},{lng}",
        ))
        return f"[位置: {lat}, {lng}]", segments

    if message.contact:
        c = message.contact
        name = f"{c.first_name or ''} {c.last_name or ''}".strip()
        return f"[联系人: {name} {c.phone_number or ''}]", segments

    if message.poll:
        poll = message.poll
        options = " / ".join(
            getattr(o, "text", str(o)) for o in (poll.options or [])
        )
        return f"[投票: {poll.question}] 选项: {options}", segments

    if message.dice:
        emoji = getattr(message.dice, "emoji", "🎲")
        value = getattr(message.dice, "value", "?")
        return f"[骰子: {emoji} 结果={value}]", segments

    if getattr(message, "forward_date", None):
        return caption or "[转发消息]", segments

    return caption, segments


def _extract_forward_origin_from_msg(msg: Any) -> Optional[str]:
    """从消息中提取转发来源名称。"""
    origin = getattr(msg, "forward_origin", None)
    if origin:
        origin_type = getattr(origin, "type", None)
        if origin_type == "user":
            return build_sender_label(getattr(origin, "sender_user", None))
        if origin_type in ("chat", "channel"):
            chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
            return getattr(chat, "title", None) if chat else None
    fwd_from = getattr(msg, "forward_from", None)
    if fwd_from:
        return build_sender_label(fwd_from)
    fwd_chat = getattr(msg, "forward_from_chat", None)
    if fwd_chat:
        return getattr(fwd_chat, "title", None) or str(fwd_chat.id)
    return None


def _build_adapter_message(
    update: Update,
    content: str,
    *,
    segments: Optional[List[MessageSegment]] = None,
    is_to_me: bool = False,
    trigger_mind: bool = True,
    reply_context: Optional[ReplyTarget] = None,
    forward_origin: Optional[str] = None,
) -> AdapterMessage:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    user_id = str(user.id) if user else "unknown"
    user_name = build_sender_label(user) if user else ""

    is_group = chat.type in ("group", "supergroup") if chat else False
    channel_id = str(chat.id) if chat else user_id

    thread_id = getattr(message, "message_thread_id", None)
    is_forum = is_group and bool(getattr(chat, "is_forum", False))
    has_topic = isinstance(thread_id, int) and thread_id > 0 and (
        (is_forum and thread_id != 1) or (chat is not None and chat.type == "private")
    )
    reply_to_id = ""
    reply_content = ""

    # 仅结构化保留回复引用上下文，统一由 ChannelManager 注入 [reply_to:xxx]
    if reply_context and reply_context.id:
        reply_to_id = str(reply_context.id)
        body_preview = reply_context.body[:200] if reply_context.body else ""
        sender = (reply_context.sender or "").strip()
        if sender and body_preview:
            reply_content = f"{sender}: {body_preview}"
        else:
            reply_content = body_preview

    # 注入转发来源
    if forward_origin:
        fwd_label = tag_label(forward_tag.get_tag_name(), forward_origin)
        content = f"{fwd_label}\n{content}" if content else fwd_label

    return AdapterMessage(
        message_id=str(message.message_id) if message else "",
        session_id=f"topic:{thread_id}" if has_topic else "",
        sender=AdapterUser(
            platform="telegram",
            user_id=user_id,
            user_name=user_name,
        ),
        channel=AdapterChannel(
            channel_id=channel_id,
            channel_type=ChannelType.GROUP if is_group else ChannelType.PRIVATE,
            channel_name=getattr(chat, "title", "") or "" if chat else "",
        ),
        content=content,
        segments=segments or [],
        is_to_me=is_to_me,
        trigger_mind=trigger_mind,
        reply_to_id=reply_to_id,
        reply_content=reply_content,
    )
