"""Telegram HTML 出站格式。共用字素和 Markdown 分段，平台只负责点名链接。"""

from __future__ import annotations

import html

from agent.channel.utils.formatter import chunk_text as split
from agent.channel.utils.formatter import markdown_to_html, plain_fallback_html


def _mention(uid: str) -> str:
    if uid.isascii() and uid.isdecimal():
        return f'<a href="tg://user?id={uid}">{uid}</a>'
    return "@全体成员" if uid == "all" else "@" + html.escape(uid)


def markdown_to_telegram_html(text: str) -> str:
    return markdown_to_html(text, mention=_mention)


def chunk_text(text: str, max_len: int = 4096) -> list[str]:
    return split(text, max_len, markdown=True)


def chunk_html_text(text: str, max_len: int = 4096) -> list[dict[str, str]]:
    return [{"html": markdown_to_telegram_html(c), "text": c} for c in chunk_text(text, max_len)]


plain_fallback = plain_fallback_html
