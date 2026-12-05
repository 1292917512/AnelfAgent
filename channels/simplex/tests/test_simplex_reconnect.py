import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestServer

from channels._shared.tests.transport import local
from channels.simplex.adapter import SimplexChannel
from channels.simplex.config import SimplexConfig


async def test_daemon_replay_and_live_overlap(tmp_path):
    ch = SimplexChannel()
    wrapped = {
        "chatInfo": {"type": "direct", "contact": {"contactId": 4}},
        "chatItem": {
            "meta": {"itemId": 11},
            "chatDir": {"type": "directRcv"},
            "content": {"type": "rcvMsgContent", "msgContent": {"type": "text", "text": "missed"}},
        },
    }
    done = asyncio.Event()
    captured = []

    async def handler(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        async for frame in ws:
            packet = json.loads(frame.data)
            captured.append(packet["cmd"])
            if packet["cmd"] == "/user":
                resp = {"type": "activeUser", "user": {"userId": 2, "localDisplayName": "Bot"}}
            else:
                await ws.send_json({"resp": {"type": "newChatItems", "user": {"userId": 2}, "chatItems": [wrapped]}})
                resp = {"type": "chatItems", "user": {"userId": 2}, "chatItems": [wrapped]}
            await ws.send_json({"corrId": packet["corrId"], "resp": resp})
            if packet["cmd"].startswith("/_get"):
                await done.wait()
                break
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    async with TestServer(app) as server, local(ch, tmp_path) as queue:
        ch._config = SimplexConfig(profile_id=2, endpoint=str(server.make_url("/")).replace("http:", "ws:"))
        await ch.inbox.remember_latest("last-item", 10)
        task = asyncio.create_task(ch.receive())
        try:
            msg = await asyncio.wait_for(queue.get(), 3)
            assert msg.content == "missed"
            done.set()
            await asyncio.wait_for(task, 3)
            assert captured == ["/user", "/_get items after=10 count=100"]
            assert int(await ch.inbox.target("last-item")) == 11 and queue.empty()
        finally:
            done.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
