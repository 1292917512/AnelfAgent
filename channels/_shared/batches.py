"""连续发言和媒体组的有限等候。按序接收，原文和各自的来源不合并。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field

from agent.channel.schemas import AdapterMessage
from core.log import log


@dataclass
class _Batch:
    group: tuple[str, str]
    deadline: float
    messages: list[AdapterMessage] = field(default_factory=list)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    timer: asyncio.TimerHandle | None = None


class InboundBatches:
    """由已经按会话保序的适配器使用。换人、换组或普通消息先等前一批交接完成。"""

    def __init__(self, deliver: Callable[[list[AdapterMessage]], Awaitable[None]]) -> None:
        self._deliver = deliver
        self._pending: dict[Hashable, tuple[_Batch, asyncio.Task[None]]] = {}

    async def submit(
        self, key: Hashable, message: AdapterMessage, *, group: str = "", quiet: float = 0,
    ) -> asyncio.Task[None] | None:
        batch_id = (message.sender.user_id, group)
        current = self._pending.get(key)
        if current and (current[0].group != batch_id or current[0].ready.is_set() or quiet <= 0):
            await self.flush(key)
            current = None
        if not group or quiet <= 0:
            await self._deliver([message])
            return None

        loop = asyncio.get_running_loop()
        if current is None:
            batch = _Batch(batch_id, loop.time() + 2 * quiet)
            task = asyncio.create_task(self._dispatch(key, batch), name="channel-inbound-batch")
            # 没有游标的推送平台不等待静默定时器。异常已记录，等待者仍可收到原始异常。
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            self._pending[key] = batch, task
        else:
            batch, task = current
        batch.messages.append(message)
        if batch.timer:
            batch.timer.cancel()
        batch.timer = loop.call_at(min(batch.deadline, loop.time() + quiet), batch.ready.set)
        return task

    async def flush(self, key: Hashable) -> None:
        current = self._pending.get(key)
        if current:
            batch, task = current
            batch.ready.set()
            await asyncio.shield(task)

    async def _dispatch(self, key: Hashable, batch: _Batch) -> None:
        try:
            await batch.ready.wait()
            await self._deliver(batch.messages)
        except Exception as exc:
            log(f"连续消息交接失败: {type(exc).__name__}", "WARNING", tag="通道")
            raise
        finally:
            if batch.timer:
                batch.timer.cancel()
            self._pending.pop(key, None)

    async def close(self, *, drain: bool = False) -> None:
        """有平台游标的未提交消息允许重投，无游标的消息先交接再关闭。"""
        tasks: list[asyncio.Task[None]] = []
        for batch, task in tuple(self._pending.values()):
            if batch.timer:
                batch.timer.cancel()
            if drain:
                batch.ready.set()
            else:
                task.cancel()
            tasks.append(task)
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
