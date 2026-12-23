"""内嵌 Web 服务在启动、绑定失败和请求未退出时都要归还给宿主。"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI

from web import server


async def test_stop_during_registration_never_opens_a_late_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = asyncio.Event()

    async def register() -> None:
        entered.set()
        await asyncio.sleep(0)

    create = Mock()
    monkeypatch.setattr(server, "register_webui_channel", register)
    monkeypatch.setattr(server, "create_app", create)
    host = server.WebServerService()
    await host.start()
    await entered.wait()
    await host.stop()
    create.assert_not_called()


async def test_failed_listener_returns_shutdown_to_lifecycle_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "register_webui_channel", AsyncMock())
    monkeypatch.setattr(server, "create_app", FastAPI)
    monkeypatch.setattr(server._QuietServer, "serve", AsyncMock(side_effect=SystemExit(1)))
    host = server.WebServerService()
    shutdown = Mock()
    monkeypatch.setattr(host, "_request_fail_fast", shutdown)
    await host.start()
    assert host._task
    await host._task
    shutdown.assert_called_once()
    assert host._server is None


async def test_active_request_cannot_skip_app_cleanup_on_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    closed = asyncio.Event()
    released = asyncio.Event()

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        closed.set()

    app = FastAPI(lifespan=lifespan)

    @app.get("/wait")
    async def pending() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    monkeypatch.setattr(server, "register_webui_channel", AsyncMock())
    monkeypatch.setattr(server, "_load_server_config", lambda: ("127.0.0.1", 0))
    monkeypatch.setattr(server, "create_app", lambda: app)
    host = server.WebServerService(stop_timeout=2)
    await host.start()
    writer = None
    try:
        async with asyncio.timeout(5):
            while not host._server or not host._server.started:
                await asyncio.sleep(.01)
            port = host._server.servers[0].sockets[0].getsockname()[1]
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /wait HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await started.wait()
    finally:
        await host.stop()
        if writer:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
    assert released.is_set() and closed.is_set()
    assert host._task and not host._task.cancelled()
