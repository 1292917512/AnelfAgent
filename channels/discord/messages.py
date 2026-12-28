"""Discord 聊天事件和发送段的协议转换。

模型在普通会话中看到正文、附件及引用，原生话题使用各自的频道 ID。
消息长度和附件决定动态上下文开销，解析和唤醒策略没有额外提示词。
消息进入历史层，稳定前缀保持不变。
"""

from dataclasses import dataclass
from pathlib import Path

import discord

from agent.channel.group_trigger import sample_unmentioned_group_message
from agent.channel.schemas import (
    AdapterChannel,
    AdapterMessage,
    AdapterUser,
    ChannelType,
    MessageSegment,
    SegmentType,
    SendRequest,
)
from agent.channel.utils.formatter import normalize_at_mentions
from agent.channel.utils.media import MAX_OUTBOUND_FILE_BYTES, resolve_local_file_path

from .config import DiscordConfig

SERVER_PREFIX = "channel."
MEDIA = {SegmentType.IMAGE, SegmentType.VOICE, SegmentType.AUDIO, SegmentType.VIDEO, SegmentType.FILE}


def snowflake(value: str) -> int:
    if not 1 <= len(value) <= 20 or not value.isascii() or not value.isdigit() or not 0 < int(value) < 1 << 64:
        raise ValueError("无效的 Discord ID")
    return int(value)


def inbound(message: discord.Message, bot_id: int, cfg: DiscordConfig) -> AdapterMessage | None:
    if message.author.bot or message.webhook_id or message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return None
    private = message.guild is None
    if private:
        if not cfg.allow_dms or message.channel.type != discord.ChannelType.private:
            return None
        address, name = str(message.author.id), message.author.display_name
    else:
        if message.guild is None or not cfg.permits(message.guild.id, message.channel.id, getattr(message.channel, "parent_id", None)):
            return None
        address, name = SERVER_PREFIX + str(message.channel.id), getattr(message.channel, "name", "")
    reference = message.reference
    if reference and (reference.channel_id != message.channel.id or reference.type != discord.MessageReferenceType.default):
        reference = None
    quoted = reference.resolved if reference else None
    if reference and quoted is None:
        cached = reference.cached_message
        if cached and cached.channel.id == message.channel.id:
            quoted = cached
    reply_to_bot = isinstance(quoted, discord.Message) and quoted.author.id == bot_id
    mentioned = any(user.id == bot_id for user in message.mentions)
    addressed = private or mentioned or reply_to_bot
    text = message.content
    segments = [MessageSegment(content=text)] if text else []
    for attachment in message.attachments:
        mime = (attachment.content_type or "").partition(";")[0]
        kinds = {"image": SegmentType.IMAGE, "audio": SegmentType.AUDIO, "video": SegmentType.VIDEO}
        kind = SegmentType.VOICE if attachment.is_voice_message() else kinds.get(mime.partition("/")[0], SegmentType.FILE)
        segments.append(MessageSegment(type=kind, url=attachment.url, file_name=attachment.filename,
                                       file_size=attachment.size, file_id=str(attachment.id), mime_type=mime))
    if not text:
        text = " ".join([a.filename for a in message.attachments] + [s.name for s in message.stickers])
        if not text:
            text = "\n".join(" ".join(filter(None, (e.title, e.description, e.url))) for e in message.embeds).strip()
    if not text and not segments:
        return None
    return AdapterMessage(
        message_id=str(message.id), sender=AdapterUser(platform="discord", user_id=str(message.author.id),
            user_name=message.author.display_name, avatar=str(message.author.display_avatar.url)),
        channel=AdapterChannel(channel_id=address, channel_type=ChannelType.PRIVATE if private else ChannelType.GROUP,
                               channel_name=name), content=text, segments=segments, is_to_me=addressed,
        addressed_by=("" if private else "reply" if reply_to_bot else "mention" if mentioned else ""),
        trigger_mind=addressed or not cfg.require_mention or sample_unmentioned_group_message(
            cfg.unmentioned_trigger_percent, address, str(message.id)),
        timestamp=message.created_at.timestamp(), reply_to_id=str(reference.message_id) if reference and reference.message_id else "",
        reply_content=quoted.content[:300] if isinstance(quoted, discord.Message) else "",
    )


@dataclass(frozen=True)
class Delivery:
    text: str
    path: Path | None = None
    mentions: tuple[int, ...] = ()


def _chunks(text: str, limit: int) -> list[str]:
    """保留换行，按 UTF-16 长度限制分段，并保持完整的 Unicode 字符。"""
    result: list[str] = []
    start = width = 0
    for index, character in enumerate(text):
        size = 2 if ord(character) > 0xffff else 1
        if width and width + size > limit:
            result.append(text[start:index])
            start, width = index, 0
        width += size
    result.append(text[start:])
    return result


def deliveries(request: SendRequest, file_limit: int, text_limit: int) -> list[Delivery]:
    """预检整条请求，分段保留全部文本，附件说明随附件发送。"""
    result: list[Delivery] = []
    for seg in request.segments:
        mentions: list[int] = []

        def mention(uid: str) -> str:
            if uid == "all":
                return "@everyone"
            number = snowflake(uid)
            mentions.append(number)
            return f"<@{number}>"

        if seg.type in (SegmentType.TEXT, SegmentType.AT):
            txt = mention(seg.at_user_id) if seg.type == SegmentType.AT else normalize_at_mentions(seg.content, mention)
            if not txt.strip():
                raise ValueError("Discord 文本为空")
            result.extend(Delivery(part, mentions=tuple(mentions)) for part in _chunks(txt, text_limit))
        elif seg.type in MEDIA:
            path = Path(resolve_local_file_path(seg.file_path or seg.content))
            if not path.is_file():
                raise ValueError("Discord 附件需要可读取的本地文件")
            if path.stat().st_size > min(file_limit, MAX_OUTBOUND_FILE_BYTES):
                raise ValueError("附件超过当前 Discord 会话的上传限制")
            caption = normalize_at_mentions(seg.caption, mention)
            parts = _chunks(caption, text_limit)
            result.append(Delivery(parts[0], path, tuple(mentions)))
            result.extend(Delivery(part, mentions=tuple(mentions)) for part in parts[1:])
        else:
            raise ValueError(f"Discord 不支持消息段 {seg.type.value}")
    if not result:
        raise ValueError("Discord 消息为空")
    return result
