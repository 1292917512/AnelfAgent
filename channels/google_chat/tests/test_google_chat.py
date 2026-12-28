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
            "createTime": "2023-11-14T22:13:20.123456789Z",
            "space": {"name": room, "spaceType": "SPACE"},
            "thread": {"name": room + "/threads/t1"},
            "text": "@app hi",
            "annotations": [{"userMention": {"user": {"name": "users/1"}}}],
        }
        await ch.event({"chat": {"messagePayload": {"message": msg}}})
        got = await asyncio.wait_for(queue.get(), 1)
        assert got.trigger_mind and got.session_id.endswith("threads/t1")
        assert got.timestamp == 1700000000.123456
        assert (await ch.forward_message(request("google_chat", room, "yes", session_id=got.session_id))).success
        assert not (
            await ch.forward_message(request("google_chat", room, "no", session_id="thread:spaces/BBB/threads/t2"))
        ).success


async def test_reply_binds_thread_once_before_sending_any_part(tmp_path):
    ch = GoogleChatChannel()
    ch._config = GoogleChatConfig(audience="https://example.invalid/chat", bot_user="users/1")
    ch._access.value, ch._access.until = "test", time.monotonic() + 300
    room = "spaces/AAA"
    message, thread = room + "/messages/referred", room + "/threads/target"
    calls = []

    def api(req):
        calls.append(req.method)
        if req.method == "GET":
            assert req.url.path == "/v1/" + message
            return httpx.Response(200, json={"name": message, "thread": {"name": thread}})
        assert json.loads(req.content)["thread"]["name"] == thread
        return httpx.Response(200, json={"name": room + f"/messages/{len(calls)}"})

    async with local(ch, tmp_path, api):
        async def send(target, anchor=message):
            return await ch.forward_message(
                request("google_chat", room, "a" * (ch.text_limit + 1), anchor, session_id="thread:" + target)
            )

        assert not (await send(thread, "spaces/BBB/messages/x")).success and not calls
        assert not (await send(thread + "2")).success and calls == ["GET"]
        calls.clear()
        result = await send(thread)
        assert result.success and calls == ["GET", "POST", "POST"]
        assert result.submitted_thread == thread and result.submitted_reply_to is None


async def test_abort_remaining_parts_after_connection_change(tmp_path):
    from agent.channel.channel_types import ChannelStatus

    ch = GoogleChatChannel()
    ch._config = GoogleChatConfig(audience="https://example.invalid/chat", bot_user="users/1")
    ch._access.value, ch._access.until = "test", time.monotonic() + 300
    calls = []

    def api(req):
        calls.append(req.method)
        ch._status = ChannelStatus.RECONNECTING
        return httpx.Response(200, json={"name": "spaces/AAA/messages/first"})

    async with local(ch, tmp_path, api):
        result = await ch.forward_message(request("google_chat", "spaces/AAA", "a" * (ch.text_limit + 1)))
        assert calls == ["POST"] and result.outcome == "partial" and result.parts_completed == 1
        assert result.message_ids == ["spaces/AAA/messages/first"] and result.confirmed_content == "a" * ch.text_limit
