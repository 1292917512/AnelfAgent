"""Telegram 入站调度。同一聊天按抵达顺序执行，慢聊天不占用其他聊天的并发名额。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from inspect import iscoroutine
from typing import Any
from weakref import WeakValueDictionary

from telegram import Update
from telegram.ext import BaseUpdateProcessor

_BATCH_SIZE = 100  # getUpdates 单次最多返回 100 条。
_ACTIVE_CHATS = 8


class ChatUpdateProcessor(BaseUpdateProcessor):
    """只预取一批。PTB 在进入处理器前就创建任务，须在发起下一轮拉取前限制积压。"""

    def __init__(self) -> None:
        super().__init__(max_concurrent_updates=2 * _BATCH_SIZE)
        self._workers = asyncio.Semaphore(_ACTIVE_CHATS)
        self._locks: WeakValueDictionary[int | None, asyncio.Lock] = WeakValueDictionary()
        self._pending = 0
        self._progress = asyncio.Event()

    async def initialize(self) -> None:
        """处理器与当前 Application 同生命周期，无需额外资源。"""

    async def shutdown(self) -> None:
        """任务由 PTB 在 Application.stop 时排空。"""

    def received(self, count: int) -> None:
        """轮询返回前整批计入，包含 PTB 尚未派发的更新。"""
        self._pending += count

    @property
    def full(self) -> bool:
        return self._pending > _BATCH_SIZE

    async def wait_for_progress(self) -> None:
        self._progress.clear()
        await self._progress.wait()

    async def do_process_update(self, update: object, coroutine: Awaitable[Any]) -> None:
        chat = update.effective_chat if isinstance(update, Update) else None
        key = chat.id if chat else None
        lock = self._locks.get(key)
        if lock is None:
            self._locks[key] = lock = asyncio.Lock()
        try:
            async with lock, self._workers:
                await coroutine
        except asyncio.CancelledError:
            # PTB 在等待锁前就创建了协程，关闭尚未运行的协程。
            if iscoroutine(coroutine):
                coroutine.close()
            raise
        finally:
            if self.full:
                self._progress.set()
            self._pending -= 1
