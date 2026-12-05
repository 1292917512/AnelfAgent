import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestServer

from channels._shared.tests.transport import local
from channels.mattermost.adapter import MattermostChannel
from channels.mattermost.config import MattermostConfig


async def test_resume_requests_next_unseen_sequence(tmp_path):
    ch = MattermostChannel()
    room, user, bot = ("r" * 26, "u" * 26, "b" * 26)
    query = []
    captured = asyncio.Event()
    release = asyncio.Event()

    async def ws(req):
        sock = web.WebSocketResponse()
        await sock.prepare(req)
        query.append(dict(req.query))
        if len(query) == 1:
            await sock.send_json({"seq": 0, "event": "hello", "data": {"connection_id": "conn"}})
            await sock.send_json(
                {
                    "seq": 1,
                    "event": "posted",
                    "data": {
                        "channel_type": "D",
                        "post": {
                            "channel_id": room,
                            "user_id": user,
                            "id": "p" * 26,
                            "message": "hey",
                            "create_at": 1000,
                        },
                    },
                }
            )
        else:
            captured.set()
            await release.wait()
        await sock.close()
        return sock

    app = web.Application()
    app.router.add_get("/api/v4/websocket", ws)
    async with TestServer(app) as server, local(ch, tmp_path, uid=bot) as q:
        ch._base = str(server.make_url("/api/v4"))
        ch._config = MattermostConfig(server_url=str(server.make_url("/")), bot_token="t")
        listener = asyncio.create_task(ch._listen())
        try:
            assert (await asyncio.wait_for(q.get(), 3)).content == "hey"
            await asyncio.wait_for(captured.wait(), 4)
            assert query[1] == {"connection_id": "conn", "sequence_number": "2"}
            assert json.loads(await ch.inbox.target("ws-cursor"))["seq"] == 2
        finally:
            release.set()
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
