import asyncio
import json
from unittest.mock import AsyncMock

from channels._shared.tests.transport import local, request
from channels.simplex.adapter import SimplexChannel
from channels.simplex.config import SimplexConfig


async def test_native_cli_identity_group_quote_and_receipt(tmp_path, monkeypatch):
    ch = SimplexChannel()
    ch._config = SimplexConfig(profile_id=2)
    wrapped = {
        "chatInfo": {"type": "group", "groupInfo": {"groupId": 8}},
        "chatItem": {
            "chatDir": {"type": "groupRcv", "groupMember": {"memberId": "member"}},
            "meta": {"itemId": 77, "userMention": True},
            "content": {"type": "rcvMsgContent", "msgContent": {"type": "text", "text": "hi"}},
        },
    }
    event = {"type": "newChatItems", "user": {"userId": 2}, "chatItems": [wrapped]}
    send = AsyncMock(
        return_value={
            "type": "newChatItems",
            "user": {"userId": 2},
            "chatItems": [{"chatItem": {"meta": {"itemId": 78}}}],
        }
    )
    monkeypatch.setattr(ch, "command", send)
    async with local(ch, tmp_path) as q:
        await ch.event({**event, "user": {"userId": 3}})
        assert q.empty()
        await ch.event(event)
        got = await asyncio.wait_for(q.get(), 1)
        assert got.channel.channel_id == "#8" and got.trigger_mind
        result = await ch.forward_message(request("simplex", "#8", "line\n/_other", reply="77"))
        assert result.message_ids == ["78"]
        wire = send.await_args.args[0]
        assert wire.startswith("/_send #8 json ") and json.loads(wire.partition(" json ")[2])[0]["quotedItemId"] == 77
        assert not (await ch.forward_message(request("simplex", "@name\n", "bad"))).success
