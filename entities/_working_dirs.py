"""本机进程和 SSH 共用的会话工作目录。目录只随已核实的命令回执推进。

模型可见当前工作会话的执行起点和确认目录。并发执行中，旧回执仍可见，但不会改变新命令的起点。
Token 复用已有回执字段，无额外调用。
缓存只涉及执行状态和动态上下文，不改提示前缀。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass

from entities._sdk import get_current_scope


@dataclass(frozen=True, slots=True)
class DirectoryCursor:
    scope: str
    path: str


class WorkingDirectories:
    """每个执行环境一份有界目录表。只在读写内存时加锁，命令执行无需等待其他回执。"""

    def __init__(self, limit: int = 200) -> None:
        self._entries: OrderedDict[str, DirectoryCursor] = OrderedDict()
        self._lock = threading.Lock()
        self._limit = limit

    def current(self, scope: str | None = None) -> DirectoryCursor:
        key = get_current_scope() if scope is None else scope
        with self._lock:
            return self._entries.get(key) or DirectoryCursor(key, "")

    def begin(self, scope: str | None = None) -> DirectoryCursor:
        """同一会话的每次派发都领取独立游标，即使起点相同也能区分迟到回执。"""
        key = get_current_scope() if scope is None else scope
        with self._lock:
            previous = self._entries.pop(key, None)
            cursor = DirectoryCursor(key, previous.path if previous else "")
            self._entries[key] = cursor
            if len(self._entries) > self._limit:
                self._entries.popitem(last=False)
            return cursor

    def confirm(self, cursor: DirectoryCursor, path: str) -> bool:
        """已被更新、清除或淘汰的游标不能重新写回。"""
        with self._lock:
            if self._entries.get(cursor.scope) is not cursor:
                return False
            self._entries[cursor.scope] = DirectoryCursor(cursor.scope, path)
            return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
