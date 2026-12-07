"""用真实 PTB 和本地 HTTP 模拟验证长轮询、断线续收和停止语义。"""

from __future__ import annotations

import asyncio
import threading
from typing import Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs

import httpx
import pytest
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.request import HTTPXRequest

from agent.channel.channel_types import ChannelStatus
from agent.channel.schemas import AdapterMessage
from channels.telegram import polling
from channels.telegram.adapter import TelegramAdapter
from channels.telegram.config import TelegramConfig
from channels.telegram.polling import PollingBot, PollingRequest
from core.entity import EntityRegistry

_TOKEN = "123456:TEST_TOKEN"


def _response(result: object) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


def _update(update_id: int, chat_id: int = 7) -> dict[str, object]:
    return {"update_id": update_id, "message": {
        "message_id": update_id, "date": 1, "text": f"message {update_id}",
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": chat_id, "is_bot": False, "first_name": "Alice"},
    }}


@pytest.mark.parametrize("stop_while_full", [False, True])
async def test_burst_limits_prefetch_and_serializes_each_chat(
    monkeypatch: pytest.MonkeyPatch, stop_while_full: bool,
) -> None:
    monkeypatch.setattr("channels.telegram.commands.register_commands", AsyncMock())
    monkeypatch.setattr("channels.telegram.handlers.log", Mock())
    saturated, prefetched, released = threading.Event(), threading.Event(), threading.Event()
    confirmed, drained = threading.Event(), threading.Event()
    completed: list[int] = []
    started: list[int] = []
    offsets: list[int] = []
    peak = 0

    def chat(i: int) -> int:
        # 让同一聊天先占据队首，验证其等待者不会耗尽其他聊天的处理名额。
        return 1 if i <= 20 else 2 + i % 9

    async def receive(message: AdapterMessage) -> None:
        mid = int(message.message_id)
        if not released.is_set():
            started.append(mid)
            if len(started) == 8:
                saturated.set()
            await asyncio.to_thread(released.wait, 5)
        completed.append(mid)
        if len(completed) == 300:
            drained.set()

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal peak
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "getMe":
            return _response({"id": 1, "is_bot": True, "first_name": "Test", "username": "test_bot"})
        if endpoint == "deleteWebhook":
            return _response(True)
        assert endpoint == "getUpdates"
        params = parse_qs(request.content.decode())
        offset = int(params["offset"][0])
        offsets.append(offset)
        if int(params["timeout"][0]) == 0:
            confirmed.set()
            return _response([])
        if offset > 300:
            await asyncio.Event().wait()
        first = offset or 1
        peak = max(peak, first + 99 - len(completed))
        if first == 101:
            prefetched.set()
        return _response([_update(i, chat(i)) for i in range(first, first + 100)])

    monkeypatch.setattr("agent.channel.AsyncNetworkTransport", lambda *a, **kw: httpx.MockTransport(respond))
    adapter = TelegramAdapter()
    adapter._config = TelegramConfig(bot_token=_TOKEN)
    monkeypatch.setattr(adapter, "on_message", receive)
    stop: asyncio.Task[None] | None = None
    try:
        await adapter.start()
        assert await asyncio.to_thread(saturated.wait, 3)
        assert await asyncio.to_thread(prefetched.wait, 3)
        if stop_while_full:
            stop = asyncio.create_task(adapter.stop())
            assert await asyncio.to_thread(confirmed.wait, 3)
        else:
            released.set()
            assert await asyncio.to_thread(drained.wait, 3)
    finally:
        released.set()
        await (stop or adapter.stop())
        EntityRegistry.unregister(adapter.get_entity_name())
    assert len(started) == len({chat(i) for i in started}) == 8
    assert peak == 200
    assert offsets[:2] == [0, 101]
    end = 201 if stop_while_full else 301
    assert offsets[-1] == end
    for key in range(1, 11):
        assert [i for i in completed if chat(i) == key] == [i for i in range(1, end) if chat(i) == key]


async def test_pool_timeouts_rebuild_only_inbound_and_resume_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(polling, "monotonic", lambda: now)
    monkeypatch.setattr("channels.telegram.commands.register_commands", AsyncMock())
    clients: list[HTTPXRequest] = []
    dispatch_loop = asyncio.get_running_loop()
    offsets: list[int] = []
    outbound: list[str] = []
    messages: list[str] = []
    reconnected, delivered = threading.Event(), threading.Event()
    resume = threading.Event()

    async def receive(message: AdapterMessage) -> None:
        messages.append(message.content)
        if len(messages) == 2:
            delivered.set()

    def make_request(**kwargs: Any) -> HTTPXRequest:
        owner = asyncio.get_running_loop()
        assert owner is not dispatch_loop
        index = len(clients)
        transport = kwargs["httpx_kwargs"]["transport"]
        assert transport.mode() == "proxy"
        if index:
            assert kwargs["connection_pool_size"] == transport.options["limits"].max_connections == 2

        async def respond(request: httpx.Request) -> httpx.Response:
            nonlocal now
            assert asyncio.get_running_loop() is owner
            endpoint = request.url.path.rsplit("/", 1)[-1]
            if index == 0:
                outbound.append(endpoint)
                if endpoint == "getMe":
                    return _response({"id": 1, "is_bot": True, "first_name": "Test", "username": "test_bot"})
                assert endpoint == "deleteWebhook"
                return _response(True)
            assert endpoint == "getUpdates"
            params = parse_qs(request.content.decode())
            offset = int(params["offset"][0])
            offsets.append(offset)
            if int(params["timeout"][0]) == 0:
                return _response([])
            if index == 1:
                if offset == 0:
                    return _response([_update(41)])
                now += 31
                raise httpx.PoolTimeout("simulated", request=request)
            if offset == 42:
                reconnected.set()
                assert await asyncio.to_thread(resume.wait, 3)
                return _response([_update(42)])
            await asyncio.Event().wait()
            raise AssertionError("停止时应取消长轮询")

        kwargs["httpx_kwargs"]["transport"] = httpx.MockTransport(respond)
        client = HTTPXRequest(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr("telegram.request.HTTPXRequest", make_request)
    adapter = TelegramAdapter()
    adapter._config = TelegramConfig(bot_token=_TOKEN, proxy_mode="proxy")
    monkeypatch.setattr(adapter, "on_message", receive)
    try:
        await adapter.start()
        assert await asyncio.to_thread(reconnected.wait, 3)
        assert len(clients) == 3 and clients[1]._client.is_closed and not clients[0]._client.is_closed
        info = adapter.get_status_info()
        assert info["status"] == "reconnecting" and not info["online"]
        assert "PoolTimeout" in info["detail"] and info["last_poll_at"]
        assert not (await adapter.health_check()).healthy
        assert (await adapter.get_self_info()).user_name == "test_bot"
        resume.set()
        assert await asyncio.to_thread(delivered.wait, 3)
        assert (await adapter.health_check()).healthy and adapter.get_status_info()["online"]
        assert outbound == ["getMe", "deleteWebhook", "getMe", "getMe"]
        assert messages == ["message 41", "message 42"]
        assert offsets[:5] == [0, 42, 42, 42, 42]
    finally:
        await adapter.stop()
        EntityRegistry.unregister(adapter.get_entity_name())
    assert offsets[-1] == 43 and len(clients) == 3
    assert all(client._client.is_closed for client in clients)


async def test_only_fast_timeouts_wait_and_never_past_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    now, duration = 100.0, 0.25
    sleep = AsyncMock()
    monkeypatch.setattr(polling, "monotonic", lambda: now)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def fail(request: httpx.Request) -> httpx.Response:
        nonlocal now
        now += duration
        raise httpx.PoolTimeout("simulated", request=request)

    client = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(fail)})
    request = PollingRequest(lambda: client)
    bot = PollingBot(_TOKEN, client, request)
    async with request:
        with pytest.raises(TimedOut):
            await bot.get_updates(timeout=10)
        sleep.assert_awaited_once_with(0.75)
        sleep.reset_mock()
        duration = 2.0
        with pytest.raises(TimedOut):
            await bot.get_updates(timeout=10)
        duration = 0.25
        with pytest.raises(TimedOut):
            await bot.get_updates(timeout=0)
        sleep.assert_not_awaited()
        now = 100.0 + polling._POLL_STALL - 0.5
        with pytest.raises(TimedOut):
            await bot.get_updates(timeout=10)
        sleep.assert_awaited_once_with(0.25)


async def test_hung_poll_has_a_deadline_and_explicit_stop_does_not_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(polling, "_POLL_STALL", 0.08)
    clients: list[HTTPXRequest] = []
    started = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("挂起的请求应被取消")

    def factory() -> HTTPXRequest:
        client = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(hang)})
        clients.append(client)
        return client

    request = PollingRequest(factory)
    bot = PollingBot(_TOKEN, clients[0], request)
    async with request:
        with pytest.raises(TimedOut):
            await asyncio.wait_for(bot.get_updates(timeout=10), 2)
        assert bot.polling_health().last_success_at is None
        started.clear()
        task = asyncio.create_task(bot.get_updates(timeout=10))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(clients) == 2 and clients[0]._client.is_closed


async def test_empty_polls_and_retry_after_do_not_recycle_healthy_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    now = 100.0
    monkeypatch.setattr(polling, "monotonic", lambda: now)
    limited = False

    async def respond(request: httpx.Request) -> httpx.Response:
        if limited:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 180}})
        return _response([])

    client = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(respond)})
    factory = Mock(return_value=client)
    request = PollingRequest(factory)
    bot = PollingBot(_TOKEN, client, request)
    async with request:
        assert bot.polling_health().status == ChannelStatus.STARTING
        for _ in range(6):
            now += 30
            assert await bot.get_updates(timeout=10) == ()
        assert bot.polling_health().last_success_at and bot.polling_health().status == ChannelStatus.RUNNING
        limited = True
        with pytest.raises(RetryAfter):
            await bot.get_updates(timeout=10)
        now += 181
        limited = False
        assert await bot.get_updates(timeout=10) == ()
        factory.assert_called_once_with()
        assert not client._client.is_closed and bot.polling_health().status == ChannelStatus.RUNNING


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_rotation_keeps_previous_client_until_success(cancel: bool) -> None:
    current, candidate, replacement = (AsyncMock(spec=HTTPXRequest) for _ in range(3))
    request = PollingRequest(Mock(side_effect=[current, candidate, replacement]))
    initializing = asyncio.Event()

    async def initialize() -> None:
        initializing.set()
        if cancel:
            await asyncio.Event().wait()
        raise OSError("connection refused")

    candidate.initialize.side_effect = initialize
    async with request:
        task = asyncio.create_task(request.replace())
        await asyncio.wait_for(initializing.wait(), 1)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else NetworkError):
            await task
        candidate.shutdown.assert_awaited_once()
        current.shutdown.assert_not_awaited()
        assert request.read_timeout is current.read_timeout
        await request.replace()
        replacement.initialize.assert_awaited_once()
        current.shutdown.assert_awaited_once()
        assert request.read_timeout is replacement.read_timeout
    replacement.shutdown.assert_awaited_once()
