import asyncio
import json

import httpx

from channels._shared.tests.transport import local, request
from channels.ntfy.adapter import NtfyChannel
from channels.ntfy.config import NtfyConfig


async def test_resume_only_after_accept_and_publish_to_return_topic(tmp_path):
    ch = NtfyChannel()
    ch._config = NtfyConfig(server="https://ntfy.invalid", input_topic="in", output_topic="out", require_mention=True)
    evt = {"event": "message", "topic": "in", "id": "abc", "time": 120, "message": "silent"}

    def api(req):
        if req.method == "GET":
            assert req.url.params["since"] == "previous"
            return httpx.Response(
                200, text=json.dumps(evt) + "\n" + json.dumps({**evt, "event": "keepalive", "id": "later"}) + "\n"
            )
        assert json.loads(req.content) == {"topic": "out", "message": "reply"}
        return httpx.Response(200, json={"id": "new", "topic": "out"})

    async with local(ch, tmp_path, api) as q:
        await ch.inbox.remember("since", "previous")
        await ch.receive()
        got = await asyncio.wait_for(q.get(), 1)
        assert not got.trigger_mind and await ch.inbox.target("since") == "abc"
        await ch.event({**evt, "topic": "out", "id": "echo"})
        assert q.empty() and (await ch.forward_message(request("ntfy", "in", "reply"))).message_ids == ["new"]
        assert not (await ch.forward_message(request("ntfy", "another", "reply"))).success
