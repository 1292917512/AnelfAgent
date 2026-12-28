"""Telegram 工具函数 -- 话题解析、键盘构建、文本处理。"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

from agent.channel.utils.formatter import chunk_text

from .types import InlineKeyboard, ThreadSpec

GENERAL_TOPIC_ID = 1


def resolve_thread_spec(
    is_group: bool, is_forum: bool, message_thread_id: Optional[int],
) -> ThreadSpec:
    """解析 Telegram 线程/话题标识。"""
    if not is_group:
        if message_thread_id is not None:
            return ThreadSpec(id=message_thread_id, scope="dm")
        return ThreadSpec(scope="none")
    if not is_forum:
        return ThreadSpec(scope="none")
    if message_thread_id is None:
        return ThreadSpec(id=GENERAL_TOPIC_ID, scope="forum")
    return ThreadSpec(id=message_thread_id, scope="forum")


def build_thread_params(thread: Optional[ThreadSpec]) -> Dict[str, Any]:
    """构建 Telegram API 的 message_thread_id 参数。"""
    if thread and thread.id is not None and thread.scope in {"forum", "dm"}:
        return {"message_thread_id": thread.id}
    return {}


def outbound_thread(options: dict[str, Any]) -> Optional[ThreadSpec]:
    """恢复话题会话的原生 ID，拒绝目标冲突。"""
    session = str(options.get("session_id") or "")
    explicit = options.get("thread_id")
    stored = session.removeprefix("topic:") if session.startswith("topic:") else None
    if stored is None and explicit in (None, ""):
        return None
    value = str(explicit) if explicit not in (None, "") else stored
    if value is None or not value.isascii() or not value.isdigit() or int(value) < 1:
        raise ValueError("Telegram 话题 ID 必须是正整数")
    if stored is not None and stored != value:
        raise ValueError("Telegram 会话与指定话题不一致")
    return ThreadSpec(id=int(value), scope="forum")


def build_peer_id(chat_id: int, thread_id: Optional[int] = None) -> str:
    if thread_id is not None:
        return f"telegram:{chat_id}:topic:{thread_id}"
    return f"telegram:{chat_id}"


def build_sender_label(user: Any) -> str:
    if user is None:
        return "unknown"
    full = getattr(user, "full_name", None)
    if full:
        return full
    uname = getattr(user, "username", None)
    if uname:
        return uname
    uid = getattr(user, "id", None)
    return str(uid) if uid else "unknown"


def build_inline_keyboard(buttons: Optional[InlineKeyboard]) -> Optional[Any]:
    """从按钮定义构建 python-telegram-bot InlineKeyboardMarkup。"""
    if not buttons:
        return None
    try:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        rows = []
        for row in buttons:
            tg_row = []
            for btn in row:
                text = btn.get("text", "")
                callback_data = btn.get("callback_data", "")
                url = btn.get("url")
                if not text:
                    continue
                if url:
                    tg_row.append(InlineKeyboardButton(text=text, url=url))
                elif callback_data:
                    tg_row.append(InlineKeyboardButton(text=text, callback_data=callback_data))
            if tg_row:
                rows.append(tg_row)
        return InlineKeyboardMarkup(rows) if rows else None
    except ImportError:
        return None


def split_caption(text: str, limit: int = 1024) -> tuple[str, str]:
    """将文本分为 caption（<=limit）和后续文本。"""
    if not text or len(text) <= limit:
        return text, ""
    first = chunk_text(text, limit)[0]
    return first, text[len(first):]


def _mention_pattern(bot_username: str) -> re.Pattern[str]:
    return re.compile(r"(?<![A-Za-z0-9_.])@" + re.escape(bot_username) + r"(?![A-Za-z0-9_])", re.IGNORECASE)


def strip_bot_mention(text: str, bot_username: str) -> str:
    return _mention_pattern(bot_username).sub("", text).strip() if bot_username else text


def has_bot_mention(message: Any, bot_username: str, bot_id: int | None) -> bool:
    raw = message.text or message.caption or ""
    entities = message.entities if message.text else message.caption_entities
    if not entities:
        return bool(bot_username and _mention_pattern(bot_username).search(raw))
    parsed = message.parse_entities() if message.text else message.parse_caption_entities()
    return any(
        (entity.type == "mention" and bool(bot_username) and token.casefold() == "@" + bot_username.casefold())
        or (entity.type == "text_mention" and entity.user is not None and entity.user.id == bot_id)
        for entity, token in parsed.items()
    )


def has_entity_mention(entities: Optional[list]) -> bool:
    """检查消息实体中是否包含 mention 类型。"""
    if not entities:
        return False
    return any(getattr(e, "type", None) == "mention" for e in entities)
