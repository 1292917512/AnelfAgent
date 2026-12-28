"""Telegram SDK 的线程边界。应用、连接池和所有 Bot 调用共用一个事件循环。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, TypeVar

from agent.channel.channel_types import ChannelStatus
from core.log import log
from core.sanitizer import sanitize_text

from .types import PollHealth

if TYPE_CHECKING:
    from telegram import Bot
    from telegram.ext import Application
    from telegram.request import HTTPXRequest

    from .config import TelegramConfig
    from .polling import PollingBot

_T = TypeVar("_T")
_STARTUP_TIMEOUT = 30.0
_JOIN_TIMEOUT = 15.0
_POLL_CONNECTIONS = 2


class TelegramRuntime:
    """串行启停独立线程。停止意图可打断启动，旧线程退出前禁止再次启动。"""

    def __init__(
        self,
        config: Callable[[], TelegramConfig],
        install_handlers: Callable[[Application], None],
        publish_status: Callable[[ChannelStatus], None],
        drain_inbound: Callable[[], Awaitable[None]],
    ) -> None:
        self._config = config
        self._install_handlers = install_handlers
        self._drain_inbound = drain_inbound
        self._publish_status = publish_status
        self._lock = asyncio.Lock()
        self._ready = threading.Event()
        self._stop_requested = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._initializing: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None
        self._bot: PollingBot | None = None
        self._stage = "准备启动"
        self.error = ""
        self.username = ""
        self.bot_id: int | None = None

    @property
    def running(self) -> bool:
        return self._bot is not None and not self._stop_requested.is_set()

    def polling_health(self) -> PollHealth:
        bot = self._bot
        if bot is None or self._stop_requested.is_set():
            return PollHealth(ChannelStatus.STOPPED, self.error or "Telegram 频道未就绪")
        return bot.polling_health()

    async def start(self) -> None:
        async with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if self.running:
                    return
                raise RuntimeError("Telegram 旧轮询线程尚未退出，拒绝创建重复轮询")

            self._ready.clear()
            self._stop_requested.clear()
            self.error = self.username = ""
            self.bot_id = None
            self._stage = "准备启动"
            try:
                if not self._config().bot_token:
                    self.error = "Telegram Bot Token 未配置，频道无法启动"
                    raise RuntimeError(self.error)
                thread = threading.Thread(target=self._run_thread, daemon=True, name="telegram-channel")
                thread.start()
                self._thread = thread
                if not await asyncio.to_thread(self._ready.wait, _STARTUP_TIMEOUT):
                    self.error = self._format_error(TimeoutError("启动总等待时间已耗尽"))
                if self.error or not self.running:
                    raise RuntimeError(f"Telegram 频道启动失败: {self.error or '轮询线程在就绪前已退出'}")
            except BaseException:
                self._publish_status(ChannelStatus.ERROR)
                self._request_stop()
                await self._join()
                raise

    async def stop(self) -> None:
        # 在等待锁前打断初始化，取得锁后也覆盖排在本次停止之前的并发启动。
        self._request_stop()
        async with self._lock:
            if self._thread is not None:
                self._request_stop()
                await self._join()
                log("Telegram 频道已停止")
            self._publish_status(ChannelStatus.STOPPED)

    async def _join(self) -> None:
        thread = self._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, _JOIN_TIMEOUT)
            if thread.is_alive():
                raise RuntimeError("Telegram 轮询线程退出超时，保留句柄并阻止重复启动")
            self._thread = None

    def _request_stop(self) -> None:
        if self._stop_requested.is_set():
            return
        self._stop_requested.set()
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._stop_in_loop)
            except RuntimeError:
                log("Telegram 停止时事件循环已关闭", "DEBUG")

    def _stop_in_loop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        elif self._initializing is not None:
            self._initializing.cancel()

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._serve())
        except asyncio.CancelledError:
            if not self._stop_requested.is_set():
                self.error = f"{self._stage}: 轮询线程意外取消"
                self._publish_status(ChannelStatus.ERROR)
                log(f"Telegram 频道异常: {self.error}", "ERROR", tag="通道")
            elif not self.error:
                self.error = f"{self._stage}: 启动已取消"
        except Exception as exc:
            self.error = self._format_error(exc)
            self._publish_status(ChannelStatus.ERROR)
            log(f"Telegram 频道异常: {self.error}", "ERROR", tag="通道")
        finally:
            self._loop = None
            self._ready.set()

    def _request(self, *, polling: bool) -> HTTPXRequest:
        import httpx
        from telegram.request import HTTPXRequest

        from agent.channel import AsyncNetworkTransport

        size = _POLL_CONNECTIONS if polling else 256
        limits = httpx.Limits(max_connections=size, max_keepalive_connections=1 if polling else None)
        return HTTPXRequest(
            connection_pool_size=size,
            connect_timeout=5 if polling else 15,
            read_timeout=5 if polling else 30,
            httpx_kwargs={
                "transport": AsyncNetworkTransport(lambda: self._config().proxy_mode, limits=limits),
                "trust_env": False,
            },
        )

    async def _serve(self) -> None:
        """在所属事件循环装配客户端，应用未完成初始化时由退出栈负责回收。"""
        from telegram.ext import Application

        from .polling import PollingBot, PollingRequest

        self._loop = asyncio.get_running_loop()
        self._initializing = asyncio.current_task()
        async with AsyncExitStack() as clients:
            app: Application | None = None
            initialized = False
            try:
                if self._stop_requested.is_set():
                    raise asyncio.CancelledError
                request = self._request(polling=False)
                clients.push_async_callback(self._cleanup, request.shutdown)
                polling = PollingRequest(lambda: self._request(polling=True))
                clients.push_async_callback(self._cleanup, polling.shutdown)
                bot = PollingBot(self._config().bot_token, request, polling)
                app = Application.builder().bot(bot).concurrent_updates(bot.processor).build()
                self._install_handlers(app)
                self._stage = "初始化/getMe"
                await app.initialize()
                initialized = True
                self.username, self.bot_id = app.bot.username or "", app.bot.id
                await self._poll(app, bot)
            finally:
                self._initializing = self._stop = None
                if app is not None:
                    if app.updater is not None and app.updater.running:
                        await self._cleanup(app.updater.stop)
                    if app.running:
                        await self._cleanup(app.stop)
                    await self._cleanup(self._drain_inbound)
                    # PTB 在 initialize 失败时可能跳过请求清理，保留兜底直到正常关闭。
                    if await self._cleanup(app.shutdown) and initialized:
                        clients.pop_all()

    async def _poll(self, app: Application, bot: PollingBot) -> None:
        from .commands import register_commands

        self._stage = "启动消息处理器"
        await app.start()
        self._stage = "启动轮询/deleteWebhook"
        if app.updater is None:
            raise RuntimeError("Telegram Updater 未初始化")
        await app.updater.start_polling(
            allowed_updates=["message", "edited_message", "channel_post", "callback_query"],
            drop_pending_updates=False, bootstrap_retries=0,
        )
        self._stage = "运行/getUpdates"
        self._stop = asyncio.Event()
        self._initializing = None
        menu = asyncio.create_task(register_commands(app.bot))
        try:
            self._bot = bot
            self._publish_status(ChannelStatus.RUNNING)
            self._ready.set()
            log(f"Telegram 频道已启动: @{self.username}")
            await bot.wait_for_stop(self._stop)
        finally:
            self._bot = None
            menu.cancel()
            await asyncio.gather(menu, return_exceptions=True)

    async def _cleanup(self, action: Callable[[], Awaitable[None]]) -> bool:
        try:
            await asyncio.wait_for(action(), timeout=10)
            return True
        except Exception as exc:
            log(f"Telegram 清理异常: {self._format_error(exc)}", "WARNING", tag="通道")
            return False

    def _format_error(self, exc: BaseException) -> str:
        from telegram.error import TimedOut

        token = self._config().bot_token
        detail = sanitize_text(str(exc).replace(token, "<redacted>") if token else str(exc))
        message = f"{self._stage}: {type(exc).__name__}: {detail}"
        if isinstance(exc, (TimedOut, TimeoutError)):
            message += "；请检查服务端代理与 api.telegram.org:443 连通性"
        return message

    async def call(self, operation: Callable[[Bot], Awaitable[_T]]) -> _T:
        """在所属循环创建并执行 SDK 调用，拒绝跨越频道启停边界的请求。"""
        loop, bot = self._loop, self._bot
        if loop is None or bot is None or not self.running:
            raise RuntimeError("Telegram 频道未就绪")
        if asyncio.get_running_loop() is loop:
            return await operation(bot)

        async def invoke() -> _T:
            if bot is not self._bot or not self.running:
                raise RuntimeError("Telegram 频道已停止")
            return await operation(bot)

        coro = invoke()
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()
            raise
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            # 工作线程退出会取消在途 SDK 请求，只有调用方自身被取消时才向上传播取消。
            caller = asyncio.current_task()
            if bot is not self._bot and caller is not None and not caller.cancelling():
                raise RuntimeError("Telegram 频道已停止，请求未确认") from None
            raise
