import asyncio
import json

import httpx

from channels._shared.tests.transport import local, request
from channels.mattermost.adapter import MattermostChannel
from channels.mattermost.config import MattermostConfig


async def test_native_roots_membership_and_dedup(tmp_path):
    ch = MattermostChannel()
    ch._config = MattermostConfig(server_url="https://mm.invalid", bot_token="test")
    ch._base = "https://mm.invalid/api/v4"
    room, mid, uid, bot, root = (c * 26 for c in "rmubr")
    root = "x" * 26

    def api(req):
        if req.method == "GET":
            return httpx.Response(200, json={"id": root, "channel_id": room, "root_id": ""})
        assert req.headers["authorization"] == "Bearer test" and json.loads(req.content)["root_id"] == root
        return httpx.Response(201, json={"id": "s" * 26})

    async with local(ch, tmp_path, api, uid=bot) as q:
        evt = {
            "channel_type": "O",
            "mentions": json.dumps([bot]),
            "post": json.dumps(
                {
                    "id": mid,
                    "user_id": uid,
                    "channel_id": room,
                    "root_id": root,
                    "message": "hello",
                    "create_at": 120000,
                }
            ),
        }
        await ch.event(evt)
        await ch.event(evt)
        msg = await asyncio.wait_for(q.get(), 1)
        assert msg.trigger_mind and msg.session_id == "thread:" + root and q.empty()
        assert (
            await ch.forward_message(request("mattermost", "channel." + room, "ok", session_id=msg.session_id))
        ).message_ids == ["s" * 26]
        ch.config.allowed_channels = "z" * 26
        assert not (await ch.forward_message(request("mattermost", "channel." + room, "denied"))).success
