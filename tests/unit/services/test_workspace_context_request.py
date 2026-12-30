import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agent.storage.sqlite_backend import SqliteBackend
from services.chat import ChatService, RequestConflict
from services.workspace_context import WorkspaceContext


@pytest.mark.asyncio
async def test_message_uses_its_own_workspace_snapshot() -> None:
    service = ChatService()
    own = WorkspaceContext(active_file="own.txt")
    with patch.object(service, "send_message", new_callable=AsyncMock) as send:
        await service.send_web_message("check", workspace_context=own)
        assert "own.txt" in send.call_args.args[0]
        await service.send_web_message("without context")
        assert send.call_args.args[0] == "without context"


@pytest.fixture
async def sqlite(tmp_path: Path) -> AsyncIterator[SqliteBackend]:
    db = SqliteBackend(str(tmp_path / "chat.db"))
    try:
        yield db
    finally:
        await db.close()


async def test_replayed_web_request_does_not_submit_again(sqlite: SqliteBackend) -> None:
    service = ChatService()
    runtime = SimpleNamespace(data_center=SimpleNamespace(sqlite=sqlite))
    with patch("services.chat.require_runtime", return_value=runtime), patch.object(
        service, "send_message", new_callable=AsyncMock,
    ) as send:
        first = await service.send_web_message("看这里", message_id="ask", images=["one.png"])
        assert first["status"] == "queued"
        assert await service.send_web_message("看这里", message_id="ask", images=["one.png"]) == first
        with pytest.raises(RequestConflict):
            await service.send_web_message("看这里", message_id="ask", images=["two.png"])
        send.assert_awaited_once()
        await service.send_web_message("看这里", message_id="ask", images=["one.png"], chat_id="other")
        assert send.await_count == 2


async def test_cancelled_http_wait_does_not_abandon_a_reserved_message(sqlite: SqliteBackend) -> None:
    service = ChatService()
    runtime = SimpleNamespace(data_center=SimpleNamespace(sqlite=sqlite))
    reserved, release = asyncio.Event(), asyncio.Event()
    original = sqlite.sessions.reserve

    async def reserve(scope: str, cid: str, fingerprint: str) -> bool:
        result = await original(scope, cid, fingerprint)
        reserved.set()
        await release.wait()
        return result

    with patch("services.chat.require_runtime", return_value=runtime), patch.object(
        service, "send_message", new_callable=AsyncMock,
    ) as send, patch.object(sqlite.sessions, "reserve", reserve):
        pending = asyncio.create_task(service.send_web_message("hello", message_id="one"))
        await asyncio.wait_for(reserved.wait(), 2)
        pending.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await service.send_web_message("hello", message_id="one")
        send.assert_awaited_once()
