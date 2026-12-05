import asyncio
import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from channels._shared.tests.transport import local, request
from channels.google_chat.adapter import GoogleChatChannel
from channels.google_chat.config import GoogleChatConfig


async def test_google_identity_thread_and_space_boundary(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    room = "spaces/AAA"
    ch = GoogleChatChannel()
    ch._config = GoogleChatConfig(audience="https://example.invalid/chat", bot_user="users/1")

    def api(req):
        if req.url.path.endswith("certs"):
            return httpx.Response(200, json={"keys": [{**jwk, "kid": "1"}]})
        assert (
            req.url.path == "/v1/spaces/AAA/messages"
            and req.url.params["messageReplyOption"] == "REPLY_MESSAGE_OR_FAIL"
        )
        assert json.loads(req.content)["thread"]["name"] == room + "/threads/t1"
        return httpx.Response(200, json={"name": room + "/messages/reply"})

    claims = {
        "iss": "https://accounts.google.com",
        "aud": ch.config.audience,
        "exp": int(time.time()) + 300,
        "email_verified": True,
    }

    def auth(email):
        return "Bearer " + jwt.encode({**claims, "email": email}, key, algorithm="RS256", headers={"kid": "1"})

    async with local(ch, tmp_path, api) as queue:
        await ch.verify(auth("chat@system.gserviceaccount.com"))
        with pytest.raises(HTTPException):
            await ch.verify(auth("different@example.invalid"))
        ch._access.value, ch._access.until = "test", time.monotonic() + 300
        msg = {
            "name": room + "/messages/m",
            "sender": {"type": "HUMAN", "name": "users/2"},
            "space": {"name": room, "spaceType": "SPACE"},
            "thread": {"name": room + "/threads/t1"},
            "text": "@app hi",
            "annotations": [{"userMention": {"user": {"name": "users/1"}}}],
        }
        await ch.event({"chat": {"messagePayload": {"message": msg}}})
        got = await asyncio.wait_for(queue.get(), 1)
        assert got.trigger_mind and got.session_id.endswith("threads/t1")
        assert (await ch.forward_message(request("google_chat", room, "yes", session_id=got.session_id))).success
        assert not (
            await ch.forward_message(request("google_chat", room, "no", session_id="thread:spaces/BBB/threads/t2"))
        ).success
