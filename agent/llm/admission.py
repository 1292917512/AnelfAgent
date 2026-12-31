"""模型物理请求的调度。每个管理器持有自己的状态，按实际端点、模型和凭据分域。

模型看到什么：主对话和维护仍走各自选择的模型，调度信息不进入请求体。
token 影响：冷却期间跳过重复请求，不追加提示词。
缓存影响：调度在缓存检查之后，限流不清空向量或对话前缀。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Literal
from weakref import WeakValueDictionary

from core.config import get_config_float, get_config_int

from .protocol import is_native_responses_provider
from .providers import ProviderError
from .retry import Throttle, jittered_backoff, throttle_signal
from .url_utils import split_endpoint_suffix

if TYPE_CHECKING:
    from .config import LLMClientConfig

RequestKind = Literal["chat", "embedding"]
_background = ContextVar("model_maintenance", default=False)


@contextmanager
def maintenance_requests(enabled: bool = True) -> Iterator[None]:
    """任务局部的请求优先级，与模型选路、对话状态和调用参数无关。"""
    token = _background.set(enabled)
    try:
        yield
    finally:
        _background.reset(token)


class RequestDeferred(RuntimeError):
    """端点正在冷却。调用方可按同一截止时间推迟工作，不应探测或重置服务。"""

    status_code = 429

    def __init__(self, seconds: float, reason: str) -> None:
        self.seconds = seconds
        self.resume_at = time.monotonic() + seconds
        self.reason = reason
        self.headers = {"Retry-After": str(seconds)}
        delay = f"，{seconds:.1f}s 后可重试" if seconds > 0 else ""
        super().__init__(f"模型限流冷却中（{reason}）{delay}")


def _spacing() -> float:
    interval = max(1.0, get_config_float("embed_rate_limit_interval_seconds", 60.0))
    return interval / max(1, get_config_int("embed_rate_limit_requests", 60))


class RequestLane:
    """同路由共享排队和退避。所有状态转移在宿主事件循环内同步完成。"""

    def __init__(self, kind: RequestKind, clock: Callable[[], float],
                 retain: Callable[[RequestLane], None] | None = None) -> None:
        self.kind = kind
        self._clock = clock
        self._retain = retain
        self._foreground = 0
        self._background = 0
        self._queries = 0
        self._queue: deque[object] = deque()
        self._changed: asyncio.Event | None = None
        self._last_batch = -float("inf")
        self._until = 0.0
        self._strikes = 0
        self._reason = ""

    @property
    def remaining(self) -> float:
        return max(0.0, self._until - self._clock())

    @property
    def recovering(self) -> bool:
        """冷却结束后，等真实请求成功再恢复后台批量并发。"""
        return self._strikes > 0

    @property
    def foreground_busy(self) -> bool:
        return bool(self._foreground or self._queries)

    def check_cooldown(self) -> None:
        """可在启动昂贵的准备工作前检查，实际放行时仍重新核对。"""
        if delay := self.remaining:
            raise RequestDeferred(delay, self._reason)

    @property
    def idle(self) -> bool:
        return not (self._background or self.foreground_busy or self._queue or self.remaining)

    def needs_history(self, spacing: float) -> bool:
        """冷却和上一批发送的节拍在两次请求之间仍然有效。"""
        return bool(self.remaining) or self._last_batch + spacing > self._clock()

    def _notify(self) -> None:
        if self._changed is not None:
            self._changed.set()
            self._changed = None

    async def _wait(self) -> None:
        if self._changed is None:
            self._changed = asyncio.Event()
        await self._changed.wait()

    def _ready(self, ticket: object | None) -> bool:
        if ticket is not None:
            if self._queue[0] is not ticket or self.foreground_busy:
                return False
            return self._background < (1 if self.kind == "embedding" or self.recovering else 2)
        if self.kind == "chat":
            return True
        capacity = max(1, min(8, get_config_int("embed_request_concurrency", 1)))
        return self._foreground + self._background < capacity

    async def acquire(self, *, background: bool) -> None:
        """只在实际放行时计费。等速间隔内不占并发位，前台总能越过排队中的维护。"""
        ticket = object() if background else None
        if ticket is not None:
            self._queue.append(ticket)
        else:
            self._queries += 1
        try:
            while True:
                self.check_cooldown()
                if not self._ready(ticket):
                    await self._wait()
                    continue
                if background and self.kind == "embedding":
                    delay = self._last_batch + _spacing() - self._clock()
                    if delay > 0:
                        try:
                            async with asyncio.timeout(delay):
                                await self._wait()
                        except TimeoutError:
                            pass
                        continue
                    self._last_batch = self._clock()
                self._background += int(background)
                self._foreground += int(not background)
                return
        finally:
            if ticket is not None:
                self._queue.remove(ticket)
            else:
                self._queries -= 1
            self._notify()

    def release(self, *, background: bool, success: bool, throttle: Throttle | None = None) -> None:
        """并发失败只算一个退避窗口。旧请求晚到的成功不能冲掉新的服务端冷却。"""
        self._background -= int(background)
        self._foreground -= int(not background)
        if throttle:
            if not self.remaining:
                self._strikes = min(8, self._strikes + 1)
            delay = throttle.retry_after or 0.0
            if not delay or self._strikes > 1:
                delay = max(delay, jittered_backoff(self._strikes, base_delay=5.0, max_delay=300.0))
            if throttle.reason == "quota":
                delay = max(300.0, delay)
            self._until = max(self._until, self._clock() + delay)
            self._reason = throttle.reason
        elif success and not self.remaining:
            self._strikes = 0
        self._notify()
        if self._retain and (throttle or (background and self.kind == "embedding")):
            self._retain(self)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        background = _background.get()
        await self.acquire(background=background)
        try:
            yield
        except BaseException as exc:
            # 登录型连接的共享额度、人工恢复和已输出判定由账号驱动统一管理。
            signal = None if isinstance(exc, ProviderError) else throttle_signal(exc)
            self.release(background=background, success=False, throttle=signal)
            raise
        else:
            self.release(background=background, success=True)


class RequestScheduler:
    """宿主和隔离进程共用一个调度入口。路由摘要只在内存中使用，不保存连接信息。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # 长驻客户端仍持有的路由必须始终是同一实例。只有请求间需要的节拍与退避另行保留。
        self._lanes: WeakValueDictionary[bytes, RequestLane] = WeakValueDictionary()
        self._history: set[RequestLane] = set()

    def _retain(self, lane: RequestLane) -> None:
        if len(self._history) >= 128 and lane not in self._history:
            spacing = _spacing()
            self._history = {entry for entry in self._history if entry.needs_history(spacing)}
        self._history.add(lane)

    def lane(self, kind: RequestKind, model: str, endpoint: str, key: str) -> RequestLane:
        endpoint, _ = split_endpoint_suffix(endpoint)
        if kind == "embedding":
            endpoint = endpoint.removesuffix("/embeddings")
        if kind == "chat":
            prefix, _, name = model.partition("/")
            if prefix in {"ollama", "ollama_chat"}:
                # 本地服务的原生和兼容接口共享同一模型；SDK 为无密码连接填充占位值。
                endpoint = endpoint.removesuffix("/v1")
                key = key or "ollama"
                model = f"ollama/{name}"
            elif name.startswith("responses/") and is_native_responses_provider(prefix):
                model = f"{prefix}/{name.removeprefix('responses/')}"
        model = model.removeprefix("openai/")
        identity = hashlib.sha256("\0".join((kind, model, endpoint, key)).encode()).digest()
        lane = self._lanes.get(identity)
        if lane is None:
            lane = self._lanes[identity] = RequestLane(kind, self._clock, self._retain)
        return lane

    def for_config(self, cfg: LLMClientConfig, kind: RequestKind) -> RequestLane:
        if kind == "embedding":
            from .providers.embedding import embedding_route

            return self.lane(kind, cfg.litellm_embed_model, embedding_route(cfg).compatible_endpoint, cfg.api_key or "")
        from .providers.catalog import CATALOG

        provider = CATALOG[cfg.api_type]
        endpoint = provider.chat.api_base(cfg.base_url or provider.endpoint)
        credential = cfg.connection_id if provider.account else cfg.api_key
        return self.lane(kind, cfg.litellm_model, endpoint, credential or "")
