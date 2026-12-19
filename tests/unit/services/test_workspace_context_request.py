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


async def test_replayed_web_request_does_not_submit_again(tmp_path: Path) -> None:
    sqlite = SqliteBackend(str(tmp_path / "chat.db"))
    service = ChatService()
    runtime = SimpleNamespace(data_center=SimpleNamespace(sqlite=sqlite))
    try:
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
    finally:
        await sqlite.close()
