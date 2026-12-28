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


async def test_truncated_replay_and_rejected_inbox_preserve_cursor(tmp_path, monkeypatch):
    import pytest

    ch = NtfyChannel()
    ch._config = NtfyConfig(server="https://ntfy.invalid", input_topic="in", output_topic="out")
    event = {"event": "message", "topic": "in", "id": "one", "time": 1700000000, "message": "hi"}
    cursors = []

    def api(req):
        cursors.append(req.url.params["since"])
        headers = {"X-Messages-Truncated": "1"} if len(cursors) == 1 else {}
        return httpx.Response(200, text=json.dumps(event) + "\n", headers=headers)

    async def reject(*args):
        raise OSError("storage busy")

    async with local(ch, tmp_path, api) as q:
        await ch.inbox.remember("since", "before")
        with monkeypatch.context() as patch:
            patch.setattr(ch.inbox, "put", reject)
            with pytest.raises(OSError):
                await ch.receive()
        assert await ch.inbox.target("since") == "before" and q.empty()
        await ch.receive()
        assert (await asyncio.wait_for(q.get(), 1)).message_id == "one"
    async with local(ch, tmp_path, api):
        await ch.receive()
        assert cursors == ["before", "before", "one"]
        assert len(await ch.inbox.db.execute_fetchall("SELECT event FROM messages")) == 1
        status = await ch.health_check()
        assert status.healthy and "补读被服务器截断" in status.detail
