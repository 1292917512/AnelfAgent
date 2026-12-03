"""沿原消息的日历范围定位已经登记发生日的证据。

模型看到本轮相对日期的目录入口，主动查询单日时可读到同日的独立原文。
目录提示仅一行，主动查询最多占用两个已有联想名额，无额外模型请求。
入口只进动态召回区，查询结果走工具通道，稳定前缀不变。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from core.log import log
from core.tags import DEFAULT_TIME_FORMAT, etag_all

from .hub import HUB_TAG
from .memory_types import MemorySearchResult
from .navigation import accessible

if TYPE_CHECKING:
    from .memory_store import MemoryStore

_LITERAL = re.compile(r"(?<![A-Za-z0-9_-])(\d{4})(?:-(\d{2})-(\d{2})|年(\d{1,2})月(\d{1,2})日)(?![A-Za-z0-9_-])")
_RELATIVE = re.compile(
    r"(?P<day>\byesterday\b|昨天|昨日)|(?P<week>\blast week\b|(?<!上)上(?:周|星期)(?![一二三四五六日天末]))"
    r"|(?P<month>\blast month\b|(?<!上)上个?月)", re.IGNORECASE,
)
_OPEN_RANGE = re.compile(r"\b(?:since|before|after|until|between)\b|之前|之后|以来|截至", re.IGNORECASE)
_REFERENCE_BEFORE = re.compile(r"(?:\brelative\s+to|相对于|相对日期基准[为是])\s*$", re.IGNORECASE)
_REFERENCE_AFTER = re.compile(r"\s*(?:为|作为)(?:参照|基准)")
DATE_MATCH_SCOPE = "按发生日定位。回答某人做过什么，只计原文由该人实施的动作。同日他人的行动分别归属；条目数只表示已收录的材料数。"


def calendar_guide(query: str, message: str) -> str:
    """仅把本条消息明确所问的昨天、上周或上月换算为目录范围。"""
    periods = {m.lastgroup for m in _RELATIVE.finditer(query)}
    if len(periods) != 1 or _OPEN_RANGE.search(query) or _LITERAL.search(query):
        return ""
    timestamp = next((v for k, v in etag_all(message, prefix_only=True) if k == "time"), "")
    try:
        anchor = datetime.strptime(timestamp, DEFAULT_TIME_FORMAT).date()
        period = periods.pop()
        if period == "week":
            end = anchor - timedelta(days=anchor.weekday() + 1)
            start = end - timedelta(days=6)
        elif period == "month":
            end = anchor.replace(day=1) - timedelta(days=1)
            start = end.replace(day=1)
        else:
            start = end = anchor - timedelta(days=1)
    except (ValueError, OverflowError):
        return ""
    return (f"[系统注入·召回范围] 按本条消息的日期，所问时段可用 "
            f'memory_index(activity_from="{start}", activity_to="{end}") 核对原文及行动者；只把本人实施的事归给本人。')


def single_event_day(query: str) -> date | None:
    """提取唯一的发生日，标作换算基准的日期只说明时钟。"""
    days = set()
    for match in _LITERAL.finditer(query):
        year, month, day, cn_month, cn_day = match.groups()
        try:
            day_value = date(int(year), int(month or cn_month), int(day or cn_day))
        except ValueError:
            return None
        if (_REFERENCE_BEFORE.search(query, max(0, match.start() - 32), match.start())
                or _REFERENCE_AFTER.match(query, match.end())):
            continue
        days.add(day_value)
        if len(days) > 1:
            return None
    return next(iter(days), None)


async def dated_evidence(store: MemoryStore, query: str, scope: str, seen: set[str]) -> list[MemorySearchResult]:
    day = single_event_day(query)
    if day is None:
        return []
    try:
        entries, _, _ = await store.list_tag_page("", activity_dates=(day, day), limit=8)
    except (OSError, sqlite3.Error) as exc:
        log(f"发生日原件暂不可查：{type(exc).__name__}", "DEBUG", tag="记忆")
        return []
    hits = []
    for entry in entries:
        if not entry.id or f"mem:{entry.id}" in seen or HUB_TAG in entry.tags or not accessible(entry, scope):
            continue
        hits.append(MemorySearchResult.from_entry(entry, 0.0, max_chars=200))
        if len(hits) == 2:
            break
    return hits
