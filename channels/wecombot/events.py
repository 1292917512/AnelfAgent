"""将企业微信回调转成统一入站消息，附件下载凭证独立于模型可见的消息段。"""

from __future__ import annotations

import re
from typing import Any

from agent.channel.schemas import AdapterMessage, MessageSegment, SegmentType
from channels._shared.incoming import incoming

from .config import WeComBotConfig

_MEDIA = {
    "image": (SegmentType.IMAGE, "image.jpg"),
    "video": (SegmentType.VIDEO, "video.mp4"),
    "file": (SegmentType.FILE, "attachment.bin"),
}


def _allowed(value: str, configured: str) -> bool:
    return not configured.strip() or value in re.split(r"[,，\s]+", configured.strip())


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _items(body: dict[str, Any]) -> list[dict[str, Any]]:
    if body.get("msgtype") != "mixed":
        return [body]
    mixed = body.get("mixed")
    items = mixed.get("msg_item") if isinstance(mixed, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _content(item: dict[str, Any]) -> str:
    kind = _string(item.get("msgtype"))
    data = item.get(kind)
    return _string(data.get("content")) if kind in ("text", "voice") and isinstance(data, dict) else ""


def parse_message(
    body: dict[str, Any],
    config: WeComBotConfig,
) -> tuple[AdapterMessage, list[tuple[str, str]]] | None:
    # 智能助理调用和企业微信「频道」有独立的会话契约，不能路由成发起人的私聊。
    if body.get("compat_info") is not None:
        return None
    if body.get("aibotid") != config.bot_id.strip() or body.get("chattype") not in ("group", "single"):
        return None
    sender = body.get("from")
    user = _string(sender.get("userid")) if isinstance(sender, dict) else ""
    mid = _string(body.get("msgid"))
    if not mid or not user or not _allowed(user, config.allowed_users):
        return None
    group = body["chattype"] == "group"
    room = _string(body.get("chatid")) if group else user
    if group:
        if not room or not config.allow_groups or not _allowed(room, config.allowed_groups):
            return None
    elif not config.allow_dms:
        return None

    texts: list[str] = []
    segments: list[MessageSegment] = []
    downloads: list[tuple[str, str]] = []
    for item in _items(body):
        if text := _content(item):
            texts.append(text)
        kind = _string(item.get("msgtype"))
        data = item.get(kind)
        if kind in _MEDIA and isinstance(data, dict):
            media_type, name = _MEDIA[kind]
            segments.append(MessageSegment(type=media_type, file_name=name))
            downloads.append((_string(data.get("url")), _string(data.get("aeskey"))))
    text = "\n".join(texts).strip()
    if not text and not segments:
        return None
    if group and (name := config.bot_name.strip()):
        text = re.sub(r"^@" + re.escape(name) + r"(?:\s+|$)", "", text) or text
    # 企业微信只将群内 @ 智能机器人的交互投递给长连接，无需猜测昵称。
    msg = incoming("wecombot", room=room, user=user, mid=mid, text=text, group=group, mentioned=group, media=segments)
    quote = body.get("quote")
    if isinstance(quote, dict):
        msg.reply_content = "\n".join(filter(None, map(_content, _items(quote))))
    return msg, downloads
