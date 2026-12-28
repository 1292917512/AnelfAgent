"""频道活动按更新时间维护；用户子会话按其明确的主身份查找。"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import groupby

from agent.messages import build_entity_scope, parse_entity_scope


@dataclass(frozen=True, slots=True)
class ScopeActivity:
    """一次来信的不可变预览，异步读取期间不会被下一条来信改写。"""

    last_time: float = 0.0
    last_preview: str = ""
    last_row_id: int = 0
    adapter_key: str = ""
    title: str = ""
    sender: str = ""


def _session_owner(scope: str) -> str:
    kind, adapter, identity, session = parse_entity_scope(scope)
    return build_entity_scope(kind, adapter, identity) if kind == "user" and adapter and session else ""


class ChannelSnapshot:
    """同一频道内的活动窗口。过期与撤回同步移除子会话索引。"""

    def __init__(self, last_message_time: float = 0.0, active_scopes: Mapping[str, ScopeActivity] | None = None) -> None:
        self.last_message_time = last_message_time
        self._activities: OrderedDict[str, ScopeActivity] = OrderedDict()
        self._sessions: dict[str, set[str]] = {}
        if active_scopes:
            for scope, item in sorted(active_scopes.items(), key=lambda pair: pair[1].last_time):
                self._append(scope, item)

    @property
    def active_scopes(self) -> Mapping[str, ScopeActivity]:
        return self._activities

    def _append(self, scope: str, item: ScopeActivity) -> None:
        if scope in self._activities:
            self._activities.move_to_end(scope)
        elif owner := _session_owner(scope):
            self._sessions.setdefault(owner, set()).add(scope)
        self._activities[scope] = item

    def observe(self, scope: str, item: ScopeActivity, window: float) -> None:
        """常规更新只淘汰过期的最旧条目，系统时钟回拨时才重排。"""
        entries = self._activities
        rollback = bool(entries) and item.last_time < next(reversed(entries.values())).last_time
        self.last_message_time = item.last_time
        self._append(scope, item)
        if rollback:
            entries = OrderedDict(sorted(entries.items(), key=lambda pair: pair[1].last_time))
            self._activities = entries
        while entries and item.last_time - next(iter(entries.values())).last_time >= window:
            self.discard(next(iter(entries)))

    def discard(self, scope: str) -> None:
        if self._activities.pop(scope, None) is not None and (owner := _session_owner(scope)):
            sessions = self._sessions[owner]
            sessions.remove(scope)
            if not sessions:
                del self._sessions[owner]

    def linked_sessions(self, owner: str, cutoff: float) -> Iterator[tuple[str, ScopeActivity]]:
        for scope in self._sessions.get(owner, ()):
            item = self._activities[scope]
            if item.last_time >= cutoff:
                yield scope, item

    def recent(self, cutoff: float) -> Iterator[tuple[str, ScopeActivity]]:
        """由新到旧，同一时间的会话按 scope 稳定排序。"""
        for timestamp, entries in groupby(reversed(self._activities.items()), key=lambda pair: pair[1].last_time):
            if timestamp < cutoff:
                break
            yield from sorted(entries)
