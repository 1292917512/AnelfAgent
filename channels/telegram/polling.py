"""Telegram 入站长轮询。连接失效时保留 Updater 的队列、offset 和出站客户端。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import timedelta
from time import monotonic, time
from typing import Any

from telegram import Update
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.ext import ExtBot
from telegram.request import BaseRequest, HTTPXRequest

from agent.channel.channel_types import ChannelStatus
from core.log import log

from .errors import get_retry_after
from .types import PollHealth
from .updates import ChatUpdateProcessor

_POLL_STALL = 90.0
_CLIENT_TIMEOUT = 5.0
_MIN_TIMEOUT_INTERVAL = 1.0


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
        """新客户端初始化成功后才接管请求。未完成的切换保留旧客户端。"""
        try:
            candidate = self._factory()
            try:
                async with asyncio.timeout(_CLIENT_TIMEOUT):
                    await candidate.initialize()
            except BaseException:
                await self._close(candidate)
                raise
        except Exception as exc:
            # SDK 只对 TelegramError 做网络退避，不将底层异常或凭据写入错误文本。
            raise NetworkError(f"Telegram 轮询连接初始化失败 ({type(exc).__name__})") from exc
        old, self._client = self._client, candidate
        await self._close(old)

    @staticmethod
    async def _close(client: HTTPXRequest) -> None:
        try:
            async with asyncio.timeout(_CLIENT_TIMEOUT):
                await client.shutdown()
        except Exception as exc:
            log(f"Telegram 轮询连接关闭失败 ({type(exc).__name__})", "WARNING", tag="通道")


class PollingBot(ExtBot[None]):
    """按成功解析的 getUpdates 计时，覆盖 PTB 静默重试的 TimedOut 和单次挂起。"""

    def __init__(self, token: str, request: HTTPXRequest, polling: PollingRequest) -> None:
        super().__init__(token, request=request, get_updates_request=polling)
        self._polling = polling
        self._processor = ChatUpdateProcessor()
        self._deadline = 0.0
        self._health = PollHealth(ChannelStatus.STARTING, "等待 getUpdates 首次成功")
        self._recovering = False

    @property
    def processor(self) -> ChatUpdateProcessor:
        return self._processor

    def polling_health(self) -> PollHealth:
        health = self._health
        if health.status != ChannelStatus.RECONNECTING and self._deadline and monotonic() >= self._deadline:
            reason = "本地消息处理积压，已暂停拉取" if self._processor.full else "getUpdates 已超时，等待重连"
            return PollHealth(ChannelStatus.RECONNECTING, reason, health.last_success_at)
        return health

    def _degraded(self, detail: str) -> None:
        self._health = PollHealth(ChannelStatus.RECONNECTING, detail, self._health.last_success_at)

    async def wait_for_stop(self, stop: asyncio.Event) -> None:
        """轮询任务若已退出，无法自行更换客户端，交给频道监督器恢复。"""
        if not self._deadline:
            self._deadline = monotonic() + _POLL_STALL
        while not stop.is_set():
            # 留出一次重建和 SDK 网络退避的时间，正常重试会推进 deadline。
            remaining = self._deadline + _POLL_STALL - monotonic()
            if remaining <= 0:
                raise RuntimeError(f"getUpdates 轮询任务无进展 ({self.polling_health().detail or '未知原因'})")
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

        while self._processor.full:
            await self._processor.wait_for_progress()
            # 本地排队期间仅实际处理进展延长看门狗，不冒充网络成功。
            self._deadline = monotonic() + _POLL_STALL

        now = monotonic()
        if not self._deadline:
            self._deadline = now + _POLL_STALL
        try:
            if now >= self._deadline:
                self._recovering = True
                if self._health.status != ChannelStatus.RECONNECTING:
                    self._degraded("getUpdates 已超时，正在重连")
                log(f"Telegram getUpdates 连续 {_POLL_STALL:g} 秒未成功，重建轮询连接 "
                    f"({self._health.detail or '超时'})", "WARNING", tag="通道")
                await self._polling.replace()
                self._deadline = monotonic() + _POLL_STALL
            async with asyncio.timeout(self._deadline - monotonic()):
                updates = await super().get_updates(offset, limit, timeout, allowed_updates, **kwargs)
        except RetryAfter as exc:
            # PTB 负责按 Telegram 指定的时间退避，限流期间不抢跑。
            self._deadline = monotonic() + get_retry_after(exc) + _POLL_STALL
            self._degraded("getUpdates 正在按 Telegram 限流要求等待重试")
            raise
        except TimeoutError as exc:
            # 事件循环可能在单调时钟到达截止值前一个时钟刻度触发定时器。
            self._deadline = monotonic()
            self._degraded("getUpdates 轮询超时，正在重连")
            raise TimedOut() from exc
        except Exception as exc:
            self._degraded(f"getUpdates 暂时失败，正在重试 ({type(exc.__cause__ or exc).__name__})")
            if isinstance(exc, TimedOut):
                # PTB 对 TimedOut 立即重试。只补齐快速失败的间隔，不推迟到期重建。
                delay = min(self._deadline, now + _MIN_TIMEOUT_INTERVAL) - monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
            raise
        self._processor.received(len(updates))
        self._deadline = monotonic() + _POLL_STALL
        self._health = PollHealth(ChannelStatus.RUNNING, "", time())
        if self._recovering:
            log("Telegram getUpdates 轮询已恢复", tag="通道")
            self._recovering = False
        return updates
