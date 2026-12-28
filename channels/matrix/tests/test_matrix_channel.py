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


async def test_verified_replacements_keep_thread_and_redactions_use_original(tmp_path):
    ch = MatrixChannel()
    ch._config = MatrixConfig()
    room, author = "!test:one", "@user:one"
    async with local(ch, tmp_path, uid="@bot:one") as queue:
        original = {"type": "m.room.message", "sender": author, "event_id": "$one", "origin_server_ts": 10000,
                    "content": {"msgtype": "m.text", "body": "周三", "m.relates_to": {
                        "rel_type": "m.thread", "event_id": "$root", "m.in_reply_to": {"event_id": "$question"}}}}
        edit = {**original, "event_id": "$edit", "origin_server_ts": 11000, "content": {
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$one"},
            "m.new_content": {"msgtype": "m.text", "body": "周五"}}}
        await ch.event(room, original, {})
        await ch.event(room, {**edit, "sender": "@other:one", "event_id": "$wrong"}, {})
        await ch.event(room, edit, {})
        await ch.event(room, {**original, "type": "m.room.redaction", "sender": "@moderator:one",
                              "event_id": "$delete", "content": {"redacts": "$one"}}, {})
        first, changed, deleted = [await asyncio.wait_for(queue.get(), 2) for _ in range(3)]
        assert all(m.message_id == "$one" and m.session_id == "thread:$root" and m.reply_to_id == "$question"
                   for m in (first, changed, deleted))
        assert changed.revision.event_id == "$edit" and changed.content == "周五"
        assert deleted.revision.action == "recall" and not deleted.trigger_mind
        assert deleted.sender.user_id == "@moderator:one"
