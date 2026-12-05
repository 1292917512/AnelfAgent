import asyncio
import json

import httpx

from channels._shared.tests.transport import local, request
from channels.matrix.adapter import MatrixChannel
from channels.matrix.config import MatrixConfig


async def test_retry_reuses_txn_and_encrypted_room_never_writes(tmp_path):
    ch = MatrixChannel()
    ch._config = MatrixConfig(homeserver="https://matrix.invalid", access_token="secret")
    room = "!abc:server"
    uid = "@a:server"
    encrypted = False
    writes = []

    def api(req):
        if req.method == "GET":
            assert req.url.path.endswith("/state/m.room.encryption/")
            return (
                httpx.Response(200, json={"algorithm": "m.megolm.v1.aes-sha2"})
                if encrypted
                else httpx.Response(404, json={"errcode": "M_NOT_FOUND"})
            )
        writes.append(req.url.raw_path)
        if len(writes) == 1:
            raise httpx.ReadTimeout("ack lost")
        assert json.loads(req.content)["m.relates_to"]["m.in_reply_to"]["event_id"] == "$original"
        return httpx.Response(200, json={"event_id": "$server"})

    async with local(ch, tmp_path, api, uid="@bot:server") as q:
        directs = {uid: [room]}
        await ch.inbox.remember("direct", json.dumps(directs))
        await ch.event(
            room,
            {
                "type": "m.room.message",
                "sender": uid,
                "event_id": "$original",
                "origin_server_ts": 6000,
                "content": {"msgtype": "m.text", "body": "hi"},
            },
            directs,
        )
        got = await asyncio.wait_for(q.get(), 1)
        result = await ch.forward_message(
            request("matrix", uid, "bye", reply=got.message_id, session_id=got.session_id)
        )
        assert result.message_ids == ["$server"] and writes[0] == writes[1]
        encrypted = True
        assert not (await ch.forward_message(request("matrix", uid, "private"))).success and len(writes) == 2
