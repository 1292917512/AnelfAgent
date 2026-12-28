"""单场直播的滚动统计和展示样本。

模型看到：按事件时间统计的五分钟弹幕数、保留样本数、礼物及其年龄。
Token：弹幕数不改变样本预算，旧场次和过期条目不注入。
缓存：只影响动态快照，稳定前缀不变。
"""

from __future__ import annotations

from bisect import insort_right
from collections import Counter
from dataclasses import dataclass, field
from operator import itemgetter
from typing import Any

from .signals import LiveEvent

WINDOW_SECONDS = 300


@dataclass(slots=True)
class RoomActivity:
    """每秒一个计数，正文按平台时间有序保留，迟到的旧样本不会挤掉最新样本。"""

    session: str
    _counts: Counter[int] = field(default_factory=Counter)
    _comments: list[dict[str, Any]] = field(default_factory=list)
    _gifts: list[tuple[float, str]] = field(default_factory=list)
    _second: int = -1

    def _expire(self, now: float) -> int:
        second = int(now)
        cutoff = second - WINDOW_SECONDS
        if second != self._second:
            self._second = second
            for tick in list(self._counts):
                if not cutoff < tick <= second:
                    del self._counts[tick]
        return cutoff

    def comment(self, event: LiveEvent, ts: float, now: float, limit: int) -> None:
        if int(ts) <= self._expire(now):
            return
        self._counts[int(ts)] += 1
        item = {"ts": ts, "uid": event.user_id, "name": event.user_name, "text": event.text[:200]}
        insort_right(self._comments, item, key=itemgetter("ts"))
        del self._comments[:-limit]

    def gift(self, ts: float, description: str) -> None:
        insort_right(self._gifts, (ts, description), key=itemgetter(0))
        del self._gifts[:-10]

    def count(self, now: float) -> int:
        self._expire(now)
        return self._counts.total()

    def comments(self, now: float, limit: int) -> list[dict[str, Any]]:
        cutoff = self._expire(now)
        return [item for item in self._comments[-limit:] if cutoff < int(item["ts"]) <= int(now)] if limit > 0 else []

    def gifts(self, now: float, limit: int) -> list[str]:
        return [f"{desc}（{int(now - ts)}s前）" for ts, desc in self._gifts[-limit:]
                if 0 <= now - ts < WINDOW_SECONDS] if limit > 0 else []
