"""主动召回中，沿查询给出的确切日历日回读原生事件。

模型看到同一发生日的独立原文，动作的归属由每条材料决定。
复用日期目录，在既有联想名额内最多补两个原件，无额外模型请求。
仅改变主动工具结果，稳定前缀与自动检索策略均不参与。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date
from typing import TYPE_CHECKING

from core.log import log

from .hub import HUB_TAG
from .memory_types import MemorySearchResult
from .navigation import accessible

if TYPE_CHECKING:
    from .memory_store import MemoryStore

_LITERAL = re.compile(r"(?<![A-Za-z0-9_-])(\d{4})(?:-(\d{2})-(\d{2})|年(\d{1,2})月(\d{1,2})日)(?![A-Za-z0-9_-])")
DATE_MATCH_SCOPE = "按发生日定位。回答某人做过什么，只计原文由该人实施的动作。同日他人的行动分别归属；条目数只表示已收录的材料数。"


def single_event_day(query: str) -> date | None:
    days = set()
    for match in _LITERAL.finditer(query):
        year, month, day, cn_month, cn_day = match.groups()
        try:
            days.add(date(int(year), int(month or cn_month), int(day or cn_day)))
        except ValueError:
            return None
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
