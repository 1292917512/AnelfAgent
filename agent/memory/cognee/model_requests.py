"""Cognee 模型调度桥。沿既有 RPC 管道申请和归还请求名额，不传递文本、向量或模型配置。

模型看到什么：沿用 SDK 原始输入，主进程仅接收调用类型、编号与结果类别。
token 影响：遇到共享冷却即暂停，不重复生成或探测。
缓存影响：本地查询缓存仍在申请名额前命中，调度帧不进入任何前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

from agent.llm.admission import RequestDeferred, RequestKind, RequestLane, RequestScheduler
from agent.llm.retry import Throttle, throttle_signal


def model_lanes(chat: dict[str, Any], embedding: dict[str, Any]) -> dict[str, RequestLane]:
    """只用宿主已经解析的实际模型。子进程不能指定其他路由或请求优先级。"""
    from agent.llm import get_llm_manager

    scheduler: RequestScheduler = getattr(get_llm_manager(), "requests", None) or RequestScheduler()
    chat_model = chat.get("llm_model") or ""
    if chat.get("llm_provider") == "anthropic" and not chat_model.startswith("anthropic/"):
        chat_model = f"anthropic/{chat_model}"
    return {
        "chat": scheduler.lane("chat", chat_model, chat.get("llm_endpoint") or "",
                               chat.get("llm_api_key") or ""),
        "embedding": scheduler.lane("embedding", embedding.get("embedding_model") or "",
                                    embedding.get("embedding_endpoint") or "", embedding.get("embedding_api_key") or ""),
    }


class HostPermits:
    """一次 RPC 的所有排队和在途请求。管道读取循环不能等待名额，否则无法接收归还帧。"""

    def __init__(self, lanes: dict[str, RequestLane], background: bool,
                 send: Callable[[int, float], Awaitable[None]]) -> None:
        self.lanes = lanes
        self.background = background
        self.send = send
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._held: dict[int, RequestLane] = {}
        self.deferred: RequestLane | None = None
        self.embedded = False

    def receive(self, frame: dict[str, Any]) -> None:
        ticket = frame["permit"]
        if "kind" in frame:
            if ticket in self._tasks:
                raise ValueError("重复的模型请求编号")
            self._tasks[ticket] = asyncio.create_task(self._grant(ticket, self.lanes[frame["kind"]]))
            return
        task = self._tasks.pop(ticket, None)
        if task is not None:
            task.cancel()
        lane = self._held.pop(ticket, None)
        if lane is not None:
            signal = Throttle(frame.get("after"), frame["reason"]) if frame.get("reason") else None
            if signal:
                self.deferred = lane
            success = frame.get("success", False)
            self.embedded |= lane.kind == "embedding" and success
            lane.release(background=self.background, success=success, throttle=signal)

    async def _grant(self, ticket: int, lane: RequestLane) -> None:
        try:
            try:
                await lane.acquire(background=self.background)
            except RequestDeferred as exc:
                self.deferred = lane
                await self.send(ticket, exc.seconds)
            else:
                self._held[ticket] = lane
                await self.send(ticket, 0.0)
        except ConnectionError:
            # RPC 的 EOF / 进程回收路径负责向调用者报告中断并归还所有名额。
            self.receive({"permit": ticket})

    def close(self) -> None:
        for ticket in list(self._tasks):
            self.receive({"permit": ticket})


_current: ContextVar[WorkerPermits | None] = ContextVar("cognee_request_permits", default=None)


class WorkerPermits:
    """工作进程内一次 RPC 的调用上下文。每个并发任务有独立编号，共享暂停信号。"""

    def __init__(self, send: Callable[..., None]) -> None:
        self.send = send
        self._sequence = 0
        self._pending: dict[int, asyncio.Future[float]] = {}
        self.blocked = False

    @contextmanager
    def scope(self) -> Iterator[None]:
        token = _current.set(self)
        try:
            yield
        finally:
            _current.reset(token)
            # 结束时 SDK 的衍生协程可能仍持有本次上下文。RPC 一旦关闭就不能再等宿主回帧。
            self.blocked = True
            for future in self._pending.values():
                future.cancel()

    def grant(self, ticket: int, delay: float) -> None:
        future = self._pending.get(ticket)
        if future is not None and not future.done():
            future.set_result(delay)

    @asynccontextmanager
    async def request(self, kind: RequestKind) -> AsyncIterator[None]:
        if self.blocked:
            raise RequestDeferred(0, "rate")
        self._sequence += 1
        ticket = self._sequence
        future = self._pending[ticket] = asyncio.get_running_loop().create_future()
        signal = None
        success = False
        try:
            self.send(permit=ticket, kind=kind)
            delay = await future
            if delay or self.blocked:
                self.blocked = True
                raise RequestDeferred(delay, "rate")
            try:
                yield
                success = True
            except Exception as exc:
                signal = throttle_signal(exc)
                if signal:
                    self.blocked = True
                    # SDK 逐层记录流水线异常，禁止供应商回显、生成内容与长堆栈进入诊断。
                    raise RequestDeferred(signal.retry_after or 0, signal.reason) from None
                raise
        finally:
            self._pending.pop(ticket, None)
            self.send(permit=ticket, success=success, after=signal.retry_after if signal else None,
                      reason=signal.reason if signal else "")


@asynccontextmanager
async def model_request(kind: RequestKind) -> AsyncIterator[None]:
    """SDK 独立运行时不依赖 RPC。正式工作进程按请求向宿主申请调度。"""
    current = _current.get()
    if current is None:
        yield
    else:
        async with current.request(kind):
            yield
