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


async def test_cross_thread_reply_and_overlap_with_history(tmp_path):
    ch = MattermostChannel()
    ch._config = MattermostConfig(server_url="https://mm.invalid", bot_token="test")
    ch._base = "https://mm.invalid/api/v4"
    room, key, uid, bot, parent, other = (c * 26 for c in "rkubpo")
    source = {"id": key, "channel_id": room, "user_id": uid, "message": "hey", "root_id": parent, "create_at": 2000}
    posts = []

    def api(req):
        if req.method == "POST":
            posts.append(json.loads(req.content))
            return httpx.Response(201, json={"id": "s" * 26})
        if req.url.path.endswith("/channels"):
            return httpx.Response(200, json=[{"id": room, "type": "O", "last_post_at": 2000}])
        if req.url.path.endswith("/posts"):
            return httpx.Response(200, json={"order": [key], "posts": {key: source}})
        assert req.url.path.endswith("/posts/" + key)
        return httpx.Response(200, json=source)

    async with local(ch, tmp_path, api, uid=bot) as q:
        await ch._backfill(1000)
        assert (await asyncio.wait_for(q.get(), 1)).message_id == key
        await ch.event({"channel_type": "O", "post": source})
        assert len(await ch.inbox.db.execute_fetchall("SELECT event FROM messages")) == 1
        for target in (other, parent):
            result = await ch.forward_message(
                request("mattermost", "channel." + room, "ok", key, session_id="thread:" + target)
            )
            assert result.success == (target == parent)
        assert len(posts) == 1 and posts[0]["root_id"] == parent and result.submitted_reply_to == parent
