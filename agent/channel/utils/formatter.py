"""通用文本格式化工具 — 跨频道复用。

提供 Markdown → 各平台原生格式的转换，借鉴 openclaw format.ts
和 channels/telegram/format.py。

目前支持：
- markdown_to_plain：去除所有 Markdown 标记（兜底）
- markdown_to_html：转换为 Telegram/Discord 风格的 HTML 子集
- chunk_text：按段落边界分割长文本（通用）
- normalize_at_mentions：处理 [at_uid:xxx] 标记

后续可扩展：
- markdown_to_lark_post：飞书富文本
- markdown_to_onebot_cq：QQ CQ 码
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable
from typing import List

import regex

# ----------------------------------------------------------------------
# 通用长文本分割
# ----------------------------------------------------------------------


# 单条平台点名、图文链接和完整字素不可拆开，普通长词允许在字素间断行。
_UNIT = regex.compile(r"\[at_uid:[^\]\r\n]+\]|<at [^<>\r\n]+>[^<>\r\n]*</at>|<[@#!][^<>\r\n]+>|<https?://[^<>\r\n]+>|\X")
_BLOCK = re.compile(r"(```[^\s`]*[ \t]*\n)(.*?)```", re.DOTALL)


def _pack(units: Iterable[str], limit: int, measure: Callable[[str], int]) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    used = cut = at_cut = 0
    for unit in units:
        width = measure(unit)
        if width > limit:
            raise ValueError("单个字符、点名或链接超过频道单条上限")
        if used + width > limit:
            if cut and used - at_cut + width <= limit:
                chunks.append("".join(current[:cut]))
                current = current[cut:]
                used -= at_cut
            else:
                chunks.append("".join(current))
                current = []
                used = 0
            cut = 0
        current.append(unit)
        used += width
        if used >= limit // 2 and (unit.endswith("\n") or unit in ("。", "！", "？", "!", "?")):
            cut, at_cut = len(current), used
    if current:
        chunks.append("".join(current))
    return chunks


def _units(text: str, limit: int, measure: Callable[[str], int], markdown: bool) -> Iterable[str]:
    start = 0
    if markdown:
        for block in _BLOCK.finditer(text):
            yield from (m[0] for m in _UNIT.finditer(text, start, block.start()))
            start = block.end()
            if measure(block[0]) <= limit:
                yield block[0]
                continue
            header, code = block.groups()
            room = limit - measure(header + "```")
            if room < 1:
                raise ValueError("代码块标记超过频道单条上限")
            for part in _pack((m[0] for m in _UNIT.finditer(code)), room, measure):
                yield header + part + "```"
    yield from (m[0] for m in _UNIT.finditer(text, start))


def utf16_length(text: str) -> int:
    """计算 UTF-16 代码单元数，供 Java 和按 UTF-16 限长的平台分段。"""
    return len(text.encode("utf-16-le")) // 2


def chunk_text(
    text: str, max_len: int = 4000, *, measure: Callable[[str], int] = len, markdown: bool = False,
) -> list[str]:
    """按平台计量单位分段，保留原文空白；超长 Markdown 代码块逐段闭合再开启。"""
    if max_len < 1:
        raise ValueError("文本分段上限必须大于零")
    if measure(text) <= max_len:
        return [text]
    return _pack(_units(text, max_len, measure, markdown), max_len, measure)


# ----------------------------------------------------------------------
# @ 提及标记处理
# ----------------------------------------------------------------------


_AT_PATTERN = re.compile(r"\[at_uid:([^\]]+)\]")


def normalize_at_mentions(text: str, format_fn=None) -> str:
    """将 [at_uid:xxx] 转换为指定格式。

    Args:
        text: 原始文本
        format_fn: 接收 user_id 返回字符串的函数；默认转为 "@uid"
    """
    def _default(uid: str) -> str:
        if uid == "all":
            return "@全体成员"
        return f"@{uid}"

    fn = format_fn or _default
    return _AT_PATTERN.sub(lambda m: fn(m.group(1)), text)


# ----------------------------------------------------------------------
# Markdown → 纯文本（兜底）
# ----------------------------------------------------------------------


_MD_PATTERNS = [
    (re.compile(r"```(\w*)\n(.*?)```", re.DOTALL), r"\2"),  # 代码块
    (re.compile(r"`([^`\n]+)`"), r"\1"),  # 行内代码
    (re.compile(r"\*\*(.+?)\*\*", re.DOTALL), r"\1"),  # 粗体
    (re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)"), r"\1"),  # 斜体
    (re.compile(r"~~(.+?)~~"), r"\1"),  # 删除线
    (re.compile(r"\[([^\]]+)\]\(([^)]+)\)"), r"\1 (\2)"),  # 链接
    (re.compile(r"^#{1,6}\s+", re.MULTILINE), ""),  # 标题
    (re.compile(r"^>\s?", re.MULTILINE), ""),  # 引用
]


def markdown_to_plain(text: str) -> str:
    """将 Markdown 转为纯文本（去除所有标记）。"""
    if not text:
        return ""
    result = text
    for pattern, repl in _MD_PATTERNS:
        result = pattern.sub(repl, result)
    return result.strip()


# ----------------------------------------------------------------------
# Markdown → HTML（Telegram 风格）
# ----------------------------------------------------------------------


_CODE = re.compile(r"```([-\w.+]*)[ \t]*\n(.*?)```|`([^`\n]+)`", re.DOTALL)
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_LINK_RE = re.compile(r"\[([^\]\x00]+)\]\(([^)\x00]+)\)")
_QUOTE = re.compile(r"^&gt;[ \t]?([^\n]*(?:\n&gt;[ \t]?[^\n]*)*)", re.MULTILINE)


def markdown_to_html(text: str, *, mention: Callable[[str], str] | None = None) -> str:
    """渲染频道 HTML 子集。先隔离代码和点名，防止对字面内容或生成的标记二次转换。"""
    fragments: list[str] = []

    def protect(value: str) -> str:
        fragments.append(value)
        return f"\x00{len(fragments) - 1}\x00"

    def code(match: re.Match[str]) -> str:
        lang, block, inline = match.groups()
        if inline is not None:
            return protect(f"<code>{html.escape(inline)}</code>")
        body = html.escape(block.rstrip("\n"))
        if lang:
            body = f'<code class="language-{lang}">{body}</code>'
        return protect(f"<pre>{body}</pre>")

    def render_quote(match: re.Match[str]) -> str:
        body = re.sub(r"\n&gt;[ \t]?", "\n", match[1])
        return f"<blockquote>{body}</blockquote>"

    text = _CODE.sub(code, text.replace("\x00", ""))
    if mention:
        text = normalize_at_mentions(text, lambda uid: protect(mention(uid)))
    else:
        text = normalize_at_mentions(text)
    text = html.escape(text)
    text = _LINK_RE.sub(lambda m: protect(f'<a href="{m[2]}">{m[1]}</a>'), text)
    text = _BOLD_RE.sub(r"<b>\1</b>", text)
    text = _ITALIC_RE.sub(r"<i>\1</i>", text)
    text = _STRIKE_RE.sub(r"<s>\1</s>", text)
    text = _QUOTE.sub(render_quote, text)
    return re.sub(r"\x00(\d+)\x00", lambda m: fragments[int(m[1])], text).strip()


def plain_fallback_html(text: str) -> str:
    """纯文本 → HTML 转义（HTML 解析失败时兜底）。"""
    return html.escape(text)


# ----------------------------------------------------------------------
# 分块 + 转换工具
# ----------------------------------------------------------------------


def chunk_and_convert(
    text: str,
    *,
    max_len: int = 4000,
    convert_fn=None,
) -> List[dict]:
    """分块并可选转换。返回 [{"text": str, "converted": str}, ...]"""
    chunks = chunk_text(text, max_len)
    fn = convert_fn or (lambda x: x)
    return [{"text": c, "converted": fn(c)} for c in chunks]


# ----------------------------------------------------------------------
# 异常格式化
# ----------------------------------------------------------------------


def format_exception(exc: BaseException) -> str:
    """格式化异常为可读消息。

    httpx.ConnectError / 各平台 SDK 网络异常 str() 后消息为空（或以 ": " 结尾），
    需回退为带异常类型名的网络错误描述。
    """
    msg = str(exc).strip()
    if not msg or msg.endswith(": "):
        return f"网络连接失败（{type(exc).__name__}）：频道服务不可达"
    return msg
