"""有界原文片段选择，保留命中证据与字符位置。

模型可见：工具和召回结果中的原文窗口及省略标记。
Token：沿用调用方的字符预算，不生成摘要或额外模型请求。
缓存：无状态纯函数，不修改上下文前缀。
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class TextPassage:
    """带省略标记的片段；start/end 是原文中的半开字符区间。"""

    text: str
    start: int
    end: int

    def line_range(self, source: str, first_line: int) -> tuple[int, int]:
        """原文中的闭区间行号，末尾换行不占用下一行。"""
        start = first_line + source.count("\n", 0, self.start)
        return start, start + source.count("\n", self.start, max(self.start, self.end - 1))


def passage_around(text: str, start: int, end: int, *, max_chars: int) -> TextPassage:
    """在预算内保留指定证据，优先完整行，超长证据明确截断。"""
    if max_chars < 3:
        raise ValueError("max_chars must be at least 3")
    if len(text) <= max_chars:
        return TextPassage(text, 0, len(text))
    width = max_chars - 2
    start = max(0, min(start, len(text)))
    end = max(start, min(end, len(text)))
    before = max(0, (width - (end - start)) // 3)
    lo = max(0, min(start - before, len(text) - width))
    # 只裁掉不完整的边行。移到下一行起点后，剩余预算仍可用于命中后的原文。
    if lo and text[lo - 1] != "\n":
        line_start = text.find("\n", lo, start)
        if line_start >= 0:
            lo = line_start + 1
    hi = min(len(text), lo + width)
    if hi < len(text) and text[hi] != "\n":
        line_end = text.rfind("\n", max(lo, end), hi)
        if line_end >= end and (end > lo or text[lo:line_end].strip()):
            hi = line_end
    excerpt = ("…" if lo else "") + text[lo:hi] + ("…" if hi < len(text) else "")
    return TextPassage(excerpt, lo, hi)


def select_passage(text: str, terms: Iterable[str], *, max_chars: int = 500) -> TextPassage:
    """优先覆盖不同查询词，平分时保留最早窗口；无字面命中保留开头。"""
    if len(text) <= max_chars:
        return passage_around(text, 0, len(text), max_chars=max_chars)
    words = sorted({term for term in terms if term}, key=lambda word: (-len(word), word))
    if not words:
        return passage_around(text, 0, 0, max_chars=max_chars)
    pattern = re.compile("|".join(re.escape(word) for word in words), re.IGNORECASE)
    if len(words) == 1:
        match = pattern.search(text)
        start, end = match.span() if match else (0, 0)
        return passage_around(text, start, end, max_chars=max_chars)
    return select_matching_passage(text, pattern.finditer(text), max_chars=max_chars)


def select_matching_passage(text: str, matches: Iterable[re.Match[str]], *, max_chars: int) -> TextPassage:
    """在同一原文上的有序匹配中选择覆盖不同词最多的窗口，保持原文偏移。"""
    if len(text) <= max_chars:
        return passage_around(text, 0, len(text), max_chars=max_chars)
    start, end = matching_span(matches, max_chars=max_chars) or (0, 0)
    return passage_around(text, start, end, max_chars=max_chars)


def matching_span(
    matches: Iterable[re.Match[str]], *, max_chars: int, preferred: frozenset[str] = frozenset(),
) -> tuple[int, int] | None:
    """优先覆盖更多不同的重点词，再比较总覆盖。重点词按 casefold 后的词面传入。"""
    window: deque[tuple[int, str]] = deque()
    counts: dict[str, int] = {}
    priority = start = end = 0
    best = (0, 0)
    for match in matches:
        key = match.group().casefold()
        stop = match.end()
        window.append((match.start(), key))
        count = counts.get(key, 0)
        counts[key] = count + 1
        if not count and key in preferred:
            priority += 1
        while len(window) > 1 and stop - window[0][0] > max_chars - 2:
            _, removed = window.popleft()
            counts[removed] -= 1
            if not counts[removed]:
                del counts[removed]
                if removed in preferred:
                    priority -= 1
        score = priority, len(counts)
        if score > best:
            best, start, end = score, window[0][0], stop
    return (start, end) if best[1] else None
