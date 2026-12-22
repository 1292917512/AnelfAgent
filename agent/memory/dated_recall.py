"""沿原消息的日历范围定位已经登记发生日的证据。

模型看到按来信时钟计算的日期范围、可见原件及其归属。
日历窗口复用本轮向量和既有名额，主动查询单日最多两份。没有新的模型请求。
证据只进本轮动态区或主动工具结果，稳定前缀不变。
"""

from __future__ import annotations

import re
import sqlite3
from calendar import monthrange
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from core.log import log
from core.tags import DEFAULT_TIME_FORMAT, etag_all

from .hub import HUB_TAG
from .memory_types import MemorySearchResult
from .navigation import accessible
from .store.identifiers import FULL_DATE
from .store.tokenizer import tokenize_for_query

if TYPE_CHECKING:
    from .memory_store import MemoryStore

_LITERAL = re.compile(rf"(?<![A-Za-z0-9_-]){FULL_DATE}(?![A-Za-z0-9_-])")
_RELATIVE = re.compile(
    r"(?P<day>\byesterday\b|昨天|昨日)|(?P<week>\blast week\b|(?<!上)上(?:周|星期)(?![一二三四五六日天末]))"
    r"|(?P<month>\blast month\b|(?<!上)上个?月)", re.IGNORECASE,
)
_OPEN_RANGE = re.compile(r"\b(?:since|before|after|until|between)\b|之前|之后|以来|截至", re.IGNORECASE)
_REFERENCE_BEFORE = re.compile(r"(?:\brelative\s+to|相对于|相对日期基准[为是])\s*$", re.IGNORECASE)
_REFERENCE_AFTER = re.compile(r"\s*(?:为|作为)(?:参照|基准)")
_MONTHS = "january february march april may june july august september october november december".split()
_ORDINALS = "first second third fourth fifth".split()
_NAMED_WEEK = re.compile(
    rf"\b({'|'.join(_ORDINALS)}) week of ({'|'.join(_MONTHS)}) (\d{{4}})\b"
    r"|(?<!\d)(\d{4})年\s*(\d{1,2})月\s*第([一二三四五1-5])(?:周|星期)", re.IGNORECASE)
DATE_MATCH_SCOPE = "按发生日定位。回答某人做过什么，只计原文由该人实施的动作。同日他人的行动分别归属；条目数只表示已收录的材料数。"


def calendar_window(query: str, message: str) -> tuple[date, date] | None:
    """相对日期以原消息为锚点；具名月份的第 N 周从该月一日按七天分段。"""
    periods = {m.lastgroup for m in _RELATIVE.finditer(query)}
    if _OPEN_RANGE.search(query) or _LITERAL.search(query):
        return None
    named = list(_NAMED_WEEK.finditer(query))
    if named:
        if len(named) != 1 or periods:
            return None
        ordinal, month, year, cn_year, cn_month, cn_week = named[0].groups()
        if year:
            y, m, week = int(year), _MONTHS.index(month.lower()) + 1, _ORDINALS.index(ordinal.lower()) + 1
        else:
            y, m = int(cn_year), int(cn_month)
            week = int(cn_week) if cn_week.isdecimal() else "一二三四五".index(cn_week) + 1
        try:
            return date(y, m, 7 * week - 6), date(y, m, min(7 * week, monthrange(y, m)[1]))
        except ValueError:
            return None
    if len(periods) != 1:
        return None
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
        return None
    return start, end


def calendar_guide(query: str, message: str) -> str:
    window = calendar_window(query, message)
    if window is None:
        return ""
    start, end = window
    return (f"[系统注入·召回范围] 本题发生日 {start} 至 {end}。原文已明确行动者、实际动作和日期即可作答。"
            f'缺少依据时查 memory_index(activity_from="{start}", activity_to="{end}")。分别归属计划、他人的行动和亲历。')


async def include_calendar_sources(store: MemoryStore, window: tuple[date, date], query: str,
                                   results: list[MemorySearchResult], limit: int,
                                   query_vec: list[float] | None) -> list[MemorySearchResult]:
    from .evidence_sources import ordinary_source

    try:
        candidates = await store.event_candidates(*window, query_vec, limit=24)
    except (sqlite3.Error, OSError) as exc:
        log(f"发生日索引暂不可读：{type(exc).__name__}", "DEBUG", tag="记忆")
        return results
    shown = results[:limit]
    slots = [i for i, old in enumerate(shown) if ordinary_source(old) and not old.provenance.get("associated")]
    free = max(0, limit - len(shown))
    protected = {hit.memory_reference() for i, hit in enumerate(shown) if i not in slots}
    terms = set(t.casefold() for t in tokenize_for_query(query))
    lower, upper = (day.isoformat() for day in window)
    # 长时段内，常规检索已命中的早期原件与日期索引的限量窗口共同竞争。
    dated = {hit.id: hit for hit in results if ordinary_source(hit)
             and lower <= str(hit.provenance.get("activity_date") or "") <= upper}
    dated.update((hit.id, hit) for hit in candidates if ordinary_source(hit))
    def relevance(hit: MemorySearchResult) -> tuple[float, int]:
        return hit.score, len(terms.intersection(t.casefold() for t in tokenize_for_query(hit.snippet)))
    ranked = sorted((hit for hit in dated.values() if hit.id not in protected), key=relevance, reverse=True)
    selected = ranked[:min(4, free + len(slots))]
    if not selected:
        return results
    ids = {hit.id for hit in selected}
    fill = [*selected, *(shown[i] for i in slots if shown[i].id not in ids)]
    updated = shown.copy()
    for i, hit in zip(slots, fill, strict=False):
        updated[i] = hit
    updated.extend(fill[len(slots):len(slots) + free])
    return [*updated, *(hit for hit in results[limit:] if hit.memory_reference() not in ids)]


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
