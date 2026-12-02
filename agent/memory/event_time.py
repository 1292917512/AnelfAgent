"""记忆发生日的公共契约，写入、判重与日期目录共用同一日历格式。"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import date


def event_day(value: object, *, as_of: date | None = None) -> date | None:
    """只接受有效日历日；写入已经历的事件时以材料的参照日为上界。"""
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    return day if day.isoformat() == value and (as_of is None or day <= as_of) else None


def dedup_day(tags: Collection[str], metadata: Mapping[str, object]) -> str | None:
    """非事件沿用普通判重；无发生日的事件仅与同样无日期的记录比较。"""
    if "type:event" not in tags:
        return None
    day = event_day(metadata.get("activity_date"))
    return day.isoformat() if day else ""


def matches_event_day(metadata: Mapping[str, object], incoming: str | None) -> bool:
    stored = metadata.get("activity_date")
    return incoming is None or ("" if stored is None else stored) == incoming
