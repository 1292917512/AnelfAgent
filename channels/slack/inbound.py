"""Slack 聊天、编辑和删除事件规整。

模型收到原话、原线程与有独立事件 ID 的变更，不重复收到旧文本或已删除文件。
Token 仅随实际正文和变更标签增长，过滤预览展开等元数据更新。
缓存沿用旧历史，只追加真实事件。
"""

from __future__ import annotations

import re
from typing import Any

from agent.channel.schemas import AdapterMessage, MessageSegment
from channels._shared.incoming import incoming, media_kind

from .config import SlackConfig

TS = re.compile(r"[0-9]{1,16}\.[0-9]{6}")
USER = re.compile(r"[UW][A-Z0-9]+")
ROOM = re.compile(r"[CGD][A-Z0-9]+")


def parse_event(event: dict[str, Any], event_id: str, bot_id: str, config: SlackConfig) -> AdapterMessage | None:
    room = str(event.get("channel") or "")
    subtype = event.get("subtype")
    if not ROOM.fullmatch(room) or event.get("type") not in ("message", "app_mention"):
        return None
    stamp = str(event.get("ts") or "")
    previous = event.get("previous_message") or {}
    if not isinstance(previous, dict):
        return None
    if subtype == "message_changed":
        current = event.get("message") or {}
        if not isinstance(current, dict) or not isinstance(current.get("edited"), dict):
            return None
        stamp = str(current["edited"].get("ts") or stamp)
        if previous.get("user") and previous["user"] != current.get("user"):
            return None
        if previous and current.get("text") == previous.get("text") and current.get("files") == previous.get("files"):
            return None
    elif subtype == "message_deleted":
        current = previous
    elif subtype in (None, "file_share", "me_message", "thread_broadcast"):
        current = event
    else:
        return None

    user = str(current.get("user") or "")
    mid = str(current.get("ts") or event.get("deleted_ts") or "")
    if (not USER.fullmatch(user) or user == bot_id or current.get("bot_id")
            or not TS.fullmatch(mid) or not TS.fullmatch(stamp)
            or any(item.get("channel", room) != room or item.get("ts", mid) != mid for item in (previous, current))
            or event.get("deleted_ts", mid) != mid):
        return None
    deleted = subtype == "message_deleted"
    text = "消息已删除" if deleted else str(current.get("text") or "")
    media = [] if deleted else [
        MessageSegment(
            type=media_kind(item.get("mimetype", "")), mime_type=item.get("mimetype", ""),
            file_id=str(item["id"]), file_name=item.get("name", "") or "attachment",
            file_size=int(item.get("size") or 0),
            url=str(item.get("url_private_download") or item.get("url_private") or ""),
        )
        for item in current.get("files", []) if isinstance(item, dict) and item.get("id")
    ]
    if not text and not media:
        return None
    root = str(current.get("thread_ts") or previous.get("thread_ts") or "")
    if root and (not TS.fullmatch(root) or previous.get("thread_ts", root) != root):
        return None
    group = not room.startswith("D")
    mentioned = event.get("type") == "app_mention" or f"<@{bot_id}>" in text
    reply_to_bot = not deleted and current.get("parent_user_id") == bot_id
    msg = incoming(
        "slack", room=room if group else user, user=user, mid=mid, text=text, group=group, media=media,
        mentioned=mentioned or reply_to_bot, require_mention=config.require_mention,
        percent=config.unmentioned_trigger_percent, session="thread:" + root if root and root != mid else "",
        reply=root if root != mid else "", timestamp=float(stamp),
    )
    if group:
        msg.addressed_by = "mention" if mentioned else "reply" if reply_to_bot else "thread" if msg.session_id else ""
    if subtype in ("message_changed", "message_deleted"):
        msg.mark_revision("recall" if deleted else "edit", event_id or f"{subtype}:{mid}:{stamp}")
    return msg
