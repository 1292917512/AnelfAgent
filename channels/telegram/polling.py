"""Telegram 入站长轮询。连接失效时保留 Updater 的队列、offset 和出站客户端。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import timedelta
from time import monotonic, time
from typing import Any

from telegram import Update
from telegram.error import RetryAfter, TimedOut
from telegram.ext import ExtBot
from telegram.request import BaseRequest, HTTPXRequest

from agent.channel.channel_types import ChannelStatus
from core.log import log

from .errors import get_retry_after

_POLL_STALL = 90.0


class PollingRequest(BaseRequest):
    """给 PTB 提供稳定的请求入口，重建时连同已关闭的代理传输一起替换。"""

    def __init__(self, factory: Callable[[], HTTPXRequest]) -> None:
        self._factory = factory
        self._client = factory()

    @property
    def read_timeout(self) -> float | None:
        return self._client.read_timeout

    async def initialize(self) -> None:
        await self._client.initialize()

    async def shutdown(self) -> None:
        await self._client.shutdown()

    async def do_request(self, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
        return await self._client.do_request(*args, **kwargs)

    async def replace(self) -> None:
        old = self._client
        self._client = self._factory()
        try:
            async with asyncio.timeout(5):
                await old.shutdown()
        except Exception as exc:
            log(f"Telegram 旧轮询连接关闭失败 ({type(exc).__name__})", "WARNING", tag="通道")
        await self._client.initialize()


class PollingBot(ExtBot[None]):
    """按成功解析的 getUpdates 计时，覆盖 PTB 静默重试的 TimedOut 和单次挂起。"""

    def __init__(self, token: str, request: HTTPXRequest, polling: PollingRequest) -> None:
        super().__init__(token, request=request, get_updates_request=polling)
        self._polling = polling
        self._deadline = 0.0
        self._last_success_at: float | None = None
        self._last_failure = ""
        self._recovering = False

    @property
    def last_poll_at(self) -> float | None:
        return self._last_success_at

    def polling_health(self) -> tuple[ChannelStatus, str]:
        if self._last_failure == "RetryAfter":
            return ChannelStatus.RECONNECTING, "getUpdates 正在按 Telegram 限流要求等待重试"
        if self._recovering or (self._deadline and monotonic() >= self._deadline):
            return ChannelStatus.RECONNECTING, (
                f"getUpdates 超过 {_POLL_STALL:g} 秒未成功，正在重连 ({self._last_failure or '超时'})"
            )
        if self._last_failure:
            return ChannelStatus.RECONNECTING, f"getUpdates 暂时失败，正在重试 ({self._last_failure})"
        if self._last_success_at is None:
            return ChannelStatus.STARTING, "等待 getUpdates 首次成功"
        return ChannelStatus.RUNNING, ""

    async def wait_for_stop(self, stop: asyncio.Event) -> None:
        """轮询任务若已退出，无法自行更换客户端，交给频道监督器恢复。"""
        if not self._deadline:
            self._deadline = monotonic() + _POLL_STALL
        while not stop.is_set():
            # 留出一次重建和 SDK 网络退避的时间，正常重试会推进 deadline。
            remaining = self._deadline + _POLL_STALL - monotonic()
            if remaining <= 0:
                raise RuntimeError(f"getUpdates 轮询任务无进展 ({self._last_failure or '未知原因'})")
            try:
                await asyncio.wait_for(stop.wait(), remaining)
            except TimeoutError:
                continue

    async def get_updates(
        self,
        offset: int | None = None,
        limit: int | None = None,
        timeout: int | timedelta | None = None,
        allowed_updates: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> tuple[Update, ...]:
        # Updater.stop 以 timeout=0 确认已入队的更新，不能触发重建或刷新心跳。
        if not timeout:
            return await super().get_updates(offset, limit, timeout, allowed_updates, **kwargs)

        now = monotonic()
        if not self._deadline:
            self._deadline = now + _POLL_STALL
        if now >= self._deadline:
            self._recovering = True
            self._deadline = now + _POLL_STALL
            log(f"Telegram getUpdates 连续 {_POLL_STALL:g} 秒未成功，重建轮询连接 "
                f"({self._last_failure or '超时'})", "WARNING", tag="通道")
            await self._polling.replace()
        try:
            async with asyncio.timeout(self._deadline - monotonic()):
                updates = await super().get_updates(offset, limit, timeout, allowed_updates, **kwargs)
        except RetryAfter as exc:
            # PTB 负责按 Telegram 指定的时间退避，限流期间不抢跑。
            self._deadline = monotonic() + get_retry_after(exc) + _POLL_STALL
            self._last_failure = "RetryAfter"
            raise
        except TimeoutError as exc:
            # 事件循环可能在单调时钟到达截止值前一个时钟刻度触发定时器。
            self._deadline = monotonic()
            self._last_failure = "TimeoutError"
            raise TimedOut() from exc
        except Exception as exc:
            self._last_failure = type(exc.__cause__ or exc).__name__
            raise
        self._last_success_at = time()
        self._deadline = monotonic() + _POLL_STALL
        self._last_failure = ""
        if self._recovering:
            log("Telegram getUpdates 轮询已恢复", tag="通道")
            self._recovering = False
        return updates
