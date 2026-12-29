"""同一会话或投递来源按抵达顺序处理，可选的并发名额只用于正在处理的任务。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Hashable
from contextlib import asynccontextmanager, nullcontext
from weakref import WeakValueDictionary


class ChatOrder:
    """同一事件循环内按抵达顺序处理，最后一个使用者退出后自动释放会话锁。"""

    def __init__(self, concurrency: int | None = 8) -> None:
        self._locks: WeakValueDictionary[Hashable, asyncio.Lock] = WeakValueDictionary()
        self._workers = asyncio.Semaphore(concurrency) if concurrency is not None else nullcontext()

    @asynccontextmanager
    async def enter(self, key: Hashable) -> AsyncIterator[None]:
        lock = self._locks.get(key)
        if lock is None:
            self._locks[key] = lock = asyncio.Lock()
        async with lock, self._workers:
            yield
