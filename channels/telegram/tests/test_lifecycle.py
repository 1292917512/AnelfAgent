"""Telegram 启动失败、跨线程取消和资源清理的离线回归。"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from telegram.error import InvalidToken, TimedOut
from telegram.request import HTTPXRequest

from agent.channel.channel_types import ChannelStatus
from agent.channel.schemas import ChannelType, ChannelUserRole
from agent.messages import build_entity_scope
from channels.telegram.adapter import TelegramAdapter
from channels.telegram.config import TelegramConfig
from channels.telegram.polling import PollingBot
from core.entity import EntityRegistry


@dataclass
class Request:
    options: dict[str, Any]
    closed: bool = False
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.get_running_loop)

    async def shutdown(self) -> None:
        assert asyncio.get_running_loop() is self.loop
        self.closed = True


@dataclass
class Bot:
    username: str = "test_bot"
    id: int = 1

    async def get_me(self) -> None:
        raise AssertionError("initialize 后不应重复请求 getMe")


@dataclass
class Updater:
    fail: bool = False
    running: bool = False
    stops: int = 0

    async def start_polling(self, **kwargs: Any) -> None:
        assert kwargs["drop_pending_updates"] is False
        if self.fail:
            raise TimedOut()
        self.running = True

    async def stop(self) -> None:
        await asyncio.sleep(0.03)
        self.running = False
        self.stops += 1


@dataclass
class Application:
    fail_stage: str = ""
    delay: float = 0.03
    running: bool = False
    initialized: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False
    shutdowns: int = 0
    stops: int = 0
    bot: Bot = field(default_factory=Bot)
    updater: Updater = field(default_factory=Updater)

    handlers: list[Any] = field(default_factory=list)
    clients: list[Request] = field(default_factory=list)
    ready: bool = False

    def add_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    async def initialize(self) -> None:
        self.initialized.set()
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.fail_stage == "initialize":
            raise TimedOut()
        self.ready = True

    async def start(self) -> None:
        if self.fail_stage == "start":
            raise TimedOut()
        self.running = True

    async def stop(self) -> None:
        self.running = False
        self.stops += 1

    async def shutdown(self) -> None:
        self.shutdowns += 1
        if self.ready:
            for client in self.clients:
                await client.shutdown()
            self.ready = False


@pytest.fixture
async def channel(monkeypatch: pytest.MonkeyPatch):
    import telegram.ext
    import telegram.request

    app = Application()
    requests = app.clients
    builder = Mock()
    builder.bot.return_value = builder
    builder.concurrent_updates.return_value = builder
    builder.build.return_value = app
    monkeypatch.setattr(telegram.ext.Application, "builder", lambda: builder)

    def request(**kwargs: Any) -> Request:
        obj = Request(kwargs)
        requests.append(obj)
        return obj

    async def menu(bot: Any) -> None:
        pass

    monkeypatch.setattr(telegram.request, "HTTPXRequest", request)
    monkeypatch.setattr("channels.telegram.commands.register_commands", menu)
    monkeypatch.setattr("channels.telegram.runtime._STARTUP_TIMEOUT", 1)
    adapter = TelegramAdapter()
    adapter._config = TelegramConfig(bot_token="123456:TEST_TOKEN")
    try:
        yield adapter, app, requests, builder
    finally:
        await adapter.stop()
        EntityRegistry.unregister(adapter.get_entity_name())


async def test_update_handlers_do_not_shadow_channel_posts_or_edits(channel) -> None:
    from telegram import Update

    adapter, app, _, _ = channel
    await adapter.start()
    for kind, expected in [("message", "_on_message"), ("edited_message", "_on_edited_message"),
                           ("channel_post", "_on_channel_post")]:
        chat_type = "channel" if kind == "channel_post" else "supergroup"
        update = Update.de_json({"update_id": 1, kind: {"message_id": 2, "date": 1, "text": "hello",
                                "chat": {"id": -1, "type": chat_type}}}, None)
        matches = [handler.callback.__name__ for handler in app.handlers if handler.check_update(update)]
        assert matches == [expected]


async def test_start_and_stop_do_not_block_main_loop(channel) -> None:
    adapter, app, requests, builder = channel
    progress: list[str] = []
    task = asyncio.create_task(adapter.start())
    asyncio.get_running_loop().call_later(0.01, progress.append, "start")
    await task
    assert progress == ["start"]
    assert adapter.status is ChannelStatus.RUNNING
    await adapter.start()
    assert builder.build.call_count == 1
    asyncio.get_running_loop().call_later(0.01, progress.append, "stop")
    await adapter.stop()
    assert progress == ["start", "stop"]
    assert adapter._runtime._thread is None
    assert not adapter._runtime.running
    assert len(requests) == 2 and all(request.closed for request in requests)
    assert app.updater.stops == app.stops == app.shutdowns == 1


@pytest.mark.parametrize("phase,expected", [
    ("initialize", "初始化/getMe"), ("start", "启动消息处理器"), ("polling", "启动轮询/deleteWebhook"),
])
async def test_failure_at_any_startup_phase_cleans_up(channel, phase: str, expected: str) -> None:
    adapter, app, requests, _ = channel
    app.fail_stage = phase
    app.updater.fail = phase == "polling"
    with pytest.raises(RuntimeError, match=expected) as error:
        await adapter.start()
    assert "TimedOut" in str(error.value)
    assert "api.telegram.org:443" in str(error.value)
    assert adapter.status is ChannelStatus.ERROR
    assert adapter._runtime._thread is None
    assert all(request.closed for request in requests)
    assert app.shutdowns == 1
    app.fail_stage = ""
    app.updater.fail = False
    await adapter.start()
    assert adapter.status is ChannelStatus.RUNNING


async def test_startup_budget_cancels_pending_initialization(channel) -> None:
    adapter, app, requests, _ = channel
    app.delay = 60
    with pytest.raises(RuntimeError, match="启动总等待时间已耗尽"):
        await adapter.start()
    assert app.cancelled
    assert adapter._runtime._thread is None
    assert not app.updater.running
    assert all(request.closed for request in requests)


async def test_cancelling_start_joins_thread_and_closes_requests(channel) -> None:
    adapter, app, requests, _ = channel
    app.delay = 60
    task = asyncio.create_task(adapter.start())
    assert await asyncio.to_thread(app.initialized.wait, 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert app.cancelled
    assert adapter._runtime._thread is None
    assert all(request.closed for request in requests)


async def test_stop_during_initialization_does_not_lose_stop_signal(channel) -> None:
    adapter, app, requests, _ = channel
    app.delay = 60
    task = asyncio.create_task(adapter.start())
    assert await asyncio.to_thread(app.initialized.wait, 1)
    await adapter.stop()
    with pytest.raises(RuntimeError, match="启动已取消"):
        await task
    assert adapter.status is ChannelStatus.STOPPED
    assert adapter._runtime._thread is None
    assert all(request.closed for request in requests)


async def test_unfinished_thread_is_retained_and_blocks_replacement(channel) -> None:
    adapter, app, _, builder = channel
    thread = Mock()
    thread.is_alive.return_value = True
    adapter._runtime._thread = thread
    try:
        with pytest.raises(RuntimeError, match="保留句柄"):
            await adapter.stop()
        assert adapter._runtime._thread is thread
        with pytest.raises(RuntimeError):
            await adapter.start()
        builder.build.assert_not_called()
    finally:
        adapter._runtime._thread = None


async def test_both_request_pools_receive_proxy(channel) -> None:
    adapter, _, requests, _ = channel
    adapter._config = TelegramConfig(
        bot_token="123456:TEST_TOKEN", proxy_mode="proxy",
    )
    await adapter.start()
    for request in requests:
        assert request.options["httpx_kwargs"]["transport"].mode() == "proxy"
        assert request.options["httpx_kwargs"]["trust_env"] is False


async def test_dead_updater_returns_control_to_supervisor(channel, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, app, requests, _ = channel
    monkeypatch.setattr("channels.telegram.polling._POLL_STALL", 0.1)
    await adapter.start()
    thread = adapter._runtime._thread
    assert thread is not None
    await asyncio.to_thread(thread.join, 2)
    assert not thread.is_alive() and adapter.status is ChannelStatus.ERROR
    assert "轮询任务无进展" in adapter.get_status_info()["error"]
    assert app.updater.stops == 1 and all(request.closed for request in requests)


async def test_metadata_queries_use_owner_loop_and_preserve_scoped_targets(
    channel, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, _, _, _ = channel
    calls: list[asyncio.AbstractEventLoop] = []
    denied = False

    async def chat(bot: PollingBot, chat_id: int | str) -> SimpleNamespace:
        calls.append(asyncio.get_running_loop())
        assert int(chat_id) == -123
        return SimpleNamespace(id=-123, type="supergroup", title="group", username=None,
                               first_name=None, description="description", invite_link=None,
                               get_member_count=Mock())

    async def count(bot: PollingBot, chat_id: int | str) -> int:
        calls.append(asyncio.get_running_loop())
        if denied:
            raise PermissionError
        return 17

    async def member(bot: PollingBot, chat_id: int, user_id: int) -> SimpleNamespace:
        calls.append(asyncio.get_running_loop())
        assert (chat_id, user_id) == (-123, 42)
        return SimpleNamespace(status="administrator", user=SimpleNamespace(id=42, full_name="Alice", is_bot=False))

    monkeypatch.setattr(PollingBot, "get_chat", chat)
    monkeypatch.setattr(PollingBot, "get_chat_member_count", count)
    monkeypatch.setattr(PollingBot, "get_chat_member", member)
    await adapter.start()
    target = build_entity_scope("group", "telegram", "-123", "topic:7")
    user = await adapter.get_user_info("42", target)
    info = await adapter.get_channel_info(target)
    assert (user.user_name, user.role) == ("Alice", ChannelUserRole.ADMIN)
    assert (info.channel_type, info.member_count) == (ChannelType.GROUP, 17)
    assert json.loads(await adapter.get_chat_info("-123"))["member_count"] == 17
    denied = True
    partial = await adapter.get_channel_info("-123")
    assert partial.channel_name == "group" and partial.member_count is None
    assert len(calls) == 7 and set(calls) == {adapter._runtime._loop}
    assert asyncio.get_running_loop() not in calls


async def test_cancel_propagates_to_sdk_and_stop_rejects_new_calls(channel) -> None:
    adapter, _, _, _ = channel
    started, cancelled = threading.Event(), threading.Event()

    async def blocked(bot: PollingBot) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    await adapter.start()
    task = asyncio.create_task(adapter._runtime.call(blocked))
    assert await asyncio.to_thread(started.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(cancelled.wait, 2)
    await adapter.stop()
    started.clear()
    with pytest.raises(RuntimeError, match="未就绪"):
        await adapter._runtime.call(blocked)
    assert not started.is_set()


async def test_stopping_runtime_does_not_cancel_the_calling_task(channel) -> None:
    adapter, _, _, _ = channel
    started = threading.Event()

    async def blocked(bot: PollingBot) -> None:
        started.set()
        await asyncio.Event().wait()

    await adapter.start()
    task = asyncio.create_task(adapter._runtime.call(blocked))
    assert await asyncio.to_thread(started.wait, 2)
    await adapter.stop()
    with pytest.raises(RuntimeError, match="已停止"):
        await asyncio.wait_for(task, 1)
    assert not task.cancelled()


async def test_builder_failure_closes_resources_on_owner_loop(channel) -> None:
    adapter, _, requests, builder = channel
    builder.build.side_effect = RuntimeError("invalid builder")
    with pytest.raises(RuntimeError, match="invalid builder"):
        await adapter.start()
    assert adapter.status == ChannelStatus.ERROR
    assert len(requests) == 2 and all(request.closed for request in requests)
    assert adapter._runtime._thread is None


async def test_startup_error_redacts_token_and_keeps_error_type(channel) -> None:
    adapter, _, _, _ = channel
    token = "123456:DO_NOT_LOG"
    adapter._config = TelegramConfig(bot_token=token)
    message = adapter._runtime._format_error(InvalidToken(f"Token {token} rejected"))
    assert token not in message
    assert "InvalidToken" in message


async def test_stop_before_first_coroutine_step_allocates_no_clients(channel, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, _, requests, _ = channel
    new_event_loop = asyncio.new_event_loop

    def stopped_loop() -> asyncio.AbstractEventLoop:
        loop = new_event_loop()
        loop.call_soon(adapter._runtime._request_stop)
        return loop

    monkeypatch.setattr(asyncio.events, "new_event_loop", stopped_loop)
    with pytest.raises(RuntimeError, match="启动已取消"):
        await adapter.start()
    assert adapter._runtime._thread is None
    assert not requests


@pytest.mark.parametrize("method,stage", [("getMe", "初始化/getMe"), ("deleteWebhook", "启动轮询/deleteWebhook")])
async def test_real_sdk_timeout_closes_both_http_clients(
    monkeypatch: pytest.MonkeyPatch, method: str, stage: str,
) -> None:
    requests: list[HTTPXRequest] = []
    called: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        called.append(endpoint)
        if endpoint == method:
            raise httpx.ConnectTimeout("connection timed out", request=request)
        assert endpoint == "getMe"
        return httpx.Response(200, json={"ok": True, "result": {
            "id": 1, "is_bot": True, "first_name": "Test", "username": "test_bot",
        }})

    def request_factory(**kwargs: Any) -> HTTPXRequest:
        kwargs.pop("httpx_kwargs", None)
        request = HTTPXRequest(**kwargs, httpx_kwargs={
            "transport": httpx.MockTransport(respond), "trust_env": False,
        })
        requests.append(request)
        return request

    monkeypatch.setattr("telegram.request.HTTPXRequest", request_factory)
    adapter = TelegramAdapter()
    adapter._config = TelegramConfig(bot_token="123456:TEST_TOKEN")
    try:
        with pytest.raises(RuntimeError, match=stage) as error:
            await adapter.start()
        assert "TimedOut" in str(error.value)
        assert adapter._runtime._thread is None
        assert called.count("getMe") == 1
        assert len(requests) == 2 and all(request._client.is_closed for request in requests)
    finally:
        await adapter.stop()
        EntityRegistry.unregister(adapter.get_entity_name())
