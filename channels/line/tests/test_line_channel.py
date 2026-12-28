import asyncio
import base64
import hmac
import json
import time

import httpx

from channels._shared.callbacks import signed_json
from channels._shared.tests.transport import local, request
from channels.line.adapter import LineChannel
from channels.line.config import LineConfig


async def test_reply_token_is_single_use_and_mentions_are_native(tmp_path):
    ch = LineChannel()
    ch._config = LineConfig(channel_secret="secret", access_token="token")
    me, user, room = ("U" + "a" * 32, "U" + "b" * 32, "C" + "c" * 32)
    event = {
        "type": "message",
        "timestamp": int(time.time() * 1000),
        "webhookEventId": "eid",
        "replyToken": "single",
        "source": {"type": "group", "groupId": room, "userId": user},
        "message": {
            "type": "text",
            "id": "128",
            "text": "hello",
            "quoteToken": "quote",
            "mention": {"mentionees": [{"type": "user", "isSelf": True}]},
        },
    }
    calls = []

    def api(req):
        obj = json.loads(req.content)
        calls.append(req.url.path.rsplit("/", 1)[1])
        assert obj["messages"][0]["quoteToken"] == "quote"
        if calls[-1] == "push":
            assert obj["to"] == room and "x-line-retry-key" in req.headers
        else:
            assert obj["replyToken"] == "single"
        return httpx.Response(200, json={"sentMessages": [{"id": str(len(calls))}]})

    async with local(ch, tmp_path, api, uid=me) as q:
        raw = json.dumps({"destination": me, "events": [event]}).encode()
        payload = signed_json(
            raw, "secret", base64.b64encode(hmac.digest(b"secret", raw, "sha256")).decode(), base64_digest=True
        )
        await ch.event(payload)
        got = await asyncio.wait_for(q.get(), 1)
        assert got.trigger_mind and got.channel.channel_id == room
        for _ in range(2):
            await ch.event(payload)
            result = await ch.forward_message(request("line", room, "text", reply="128"))
            assert result.success and result.methods == [calls[-1]] and result.submitted_reply_to == "128"
        assert calls == ["reply", "push"]
