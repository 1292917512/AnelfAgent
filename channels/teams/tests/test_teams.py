import asyncio
import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from channels._shared.tests.transport import local, request
from channels.teams.adapter import TeamsChannel
from channels.teams.config import TeamsConfig


async def test_connector_signature_tenant_and_thread(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    app = "afe00000-1234-4321-a000-000000000001"
    tenant = "eef00000-1234-4321-b000-000000000001"
    service = "https://smba.trafficmanager.net/amer/"

    submitted = []

    def api(req):
        if req.url.path.endswith("/keys"):
            return httpx.Response(200, json={"keys": [{**jwk, "kid": "1", "endorsements": ["msteams"]}]})
        if req.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "out", "expires_in": 3600})
        assert (
            req.url.host == "smba.trafficmanager.net"
            and req.url.path.endswith("/activities/root")
            and req.headers["authorization"] == "Bearer out"
        )
        body = json.loads(req.content)
        submitted.append(body["replyToId"])
        if body["text"] == "gone":
            return httpx.Response(404)
        if body["text"] == "empty":
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"id": "sent"})

    ch = TeamsChannel()
    ch._config = TeamsConfig(app_id=app, tenant_id=tenant, app_secret="test")
    token = jwt.encode(
        {"iss": "https://api.botframework.com", "aud": app, "exp": int(time.time()) + 500, "serviceurl": service},
        key,
        algorithm="RS256",
        headers={"kid": "1"},
    )
    evt = {
        "type": "message",
        "id": "one",
        "from": {"id": "u"},
        "recipient": {"id": "bot"},
        "text": "hello",
        "serviceUrl": service,
        "channelId": "msteams",
        "channelData": {"tenant": {"id": tenant}},
        "conversation": {"id": "chan;messageid=root", "conversationType": "channel", "name": "评审组"},
        "timestamp": "2023-11-15T06:13:20+08:00",
    }
    async with local(ch, tmp_path, api) as queue:
        for bad in (
            {**evt, "serviceUrl": "https://different.invalid/"},
            {**evt, "channelData": {"tenant": {"id": "other"}}},
        ):
            with pytest.raises(HTTPException):
                await ch.activity(bad, "Bearer " + token)
        await ch.activity(evt, "Bearer " + token)
        msg = await asyncio.wait_for(queue.get(), 1)
        assert not msg.trigger_mind and msg.session_id == "thread:root"
        assert msg.timestamp == 1700000000 and msg.channel.channel_name == "评审组"
        result = await ch.forward_message(request("teams", msg.channel.channel_id, "reply", session_id=msg.session_id))
        assert result.success and result.message_ids == ["sent"] and result.submitted_reply_to == "root"

        async def reply(text, topic=msg.session_id):
            return await ch.forward_message(request("teams", msg.channel.channel_id, text, "one", session_id=topic))

        assert not (await reply("conflict", "thread:other")).success
        assert (await reply("answer")).submitted_reply_to == "root"
        gone = await reply("gone")
        assert gone.outcome == "failed" and "root" in gone.error and "404" in gone.error
        assert (await reply("empty")).outcome == "unknown"
        assert submitted == ["root"] * 4
