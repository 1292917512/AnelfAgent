import asyncio
import base64
import json
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from channels._shared.tests.transport import local
from channels.google_chat import adapter
from channels.google_chat.config import GoogleChatConfig


async def test_pubsub_batch_and_interaction_share_native_dedup(tmp_path, monkeypatch):
    sub = "projects/demo/subscriptions/chat"
    ch = adapter.GoogleChatChannel()
    ch._config = GoogleChatConfig(
        pubsub_subscription=sub,
        pubsub_identity="delivery@example.org",
        pubsub_audience="https://test/events",
        bot_user="users/bot",
    )
    monkeypatch.setattr(adapter, "active", lambda _: ch)
    check = AsyncMock(return_value={"email": "delivery@example.org", "email_verified": True})
    monkeypatch.setattr(ch.keys, "verify", check)
    app = FastAPI()
    app.include_router(adapter.build_router())
    room = {"name": "spaces/R", "spaceType": "SPACE"}
    msg = {
        "name": "spaces/R/messages/a",
        "space": room,
        "text": "ordinary",
        "sender": {"name": "users/1", "type": "HUMAN"},
    }
    mention = {**msg, "name": "spaces/R/messages/b", "annotations": [{"userMention": {"user": {"name": "users/bot"}}}]}
    encoded = base64.b64encode(json.dumps({"messages": [{"message": msg}, {"message": mention}]}).encode()).decode()
    envelope = {
        "subscription": sub,
        "message": {"attributes": {"ce-type": "google.workspace.chat.message.v1.batchCreated"}, "data": encoded},
    }
    async with (
        local(ch, tmp_path) as q,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.post("/pubsub", json=envelope)).status_code == 200
        assert not (await asyncio.wait_for(q.get(), 1)).trigger_mind
        assert (await asyncio.wait_for(q.get(), 1)).trigger_mind
        await ch.event({"type": "MESSAGE", "space": room, "message": mention})
        async with ch.inbox.db.execute("SELECT COUNT(*) FROM messages") as cur:
            assert (await cur.fetchone())[0] == 2
        check.return_value = {"email": "other@example.org", "email_verified": True}
        assert (await client.post("/pubsub", json=envelope)).status_code == 403
