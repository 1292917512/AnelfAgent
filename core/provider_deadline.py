"""上下文快照的执行边界。整轮共用截止时刻，迟到的结果由原调用回收。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

# 每个注册源最多容忍这么多个会话的迟到工作；其余源仍可并发采集。
_MAX_DRAINING_SCOPES = 4


class ProviderExecution:
    """跟踪单个注册实例超时后仍在运行的工作，避免慢源反复占用工作线程。"""

    def __init__(self) -> None:
        self._draining: dict[asyncio.Future[Any], str] = {}

    def available(self, scope: str) -> bool:
        # 正常的并发采集保持独立，只有上一轮尚未收尾的会话需要让路。
        return scope not in self._draining.values() and len(self._draining) < _MAX_DRAINING_SCOPES

    async def call(self, provide: Callable[..., Any], scope: str, args: tuple[str, ...],
                   deadline: float) -> Any:
        if inspect.iscoroutinefunction(provide):
            pending = provide(*args)
        else:
            worker = asyncio.create_task(asyncio.to_thread(provide, *args))
            pending = await self._wait(worker, scope, deadline, cancel=False)
            if not inspect.isawaitable(pending):
                return pending
        return await self._wait(asyncio.ensure_future(pending), scope, deadline, cancel=True)

    async def _wait(self, job: asyncio.Future[Any], scope: str, deadline: float, *, cancel: bool) -> Any:
        accepted = False
        try:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            done, _ = await asyncio.wait((job,), timeout=remaining)
            if not done:
                raise TimeoutError
            accepted = True
            return None if job.cancelled() else job.result()
        finally:
            if not accepted:
                self._retire(job, scope, cancel=cancel)

    def _retire(self, job: asyncio.Future[Any], scope: str, *, cancel: bool) -> None:
        self._draining[job] = scope
        if cancel:
            job.cancel()
        job.add_done_callback(self._discard)

    def _discard(self, job: asyncio.Future[Any]) -> None:
        scope = self._draining.pop(job)
        if job.cancelled() or job.exception() is not None:
            return
        # 同步装饰器可能在线程返回时才交出协程。过期快照不再启动这个协程。
        result = job.result()
        if inspect.iscoroutine(result):
            result.close()
        elif isinstance(result, asyncio.Future) and result is not job:
            self._retire(result, scope, cancel=True)
