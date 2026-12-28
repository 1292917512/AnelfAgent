import asyncio
import hashlib
import hmac
import json
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI

from agent.channel.schemas import AdapterChannel, ChannelType, SegmentType, SendRequest, SendSegment
from channels._shared.inbox import ChannelInbox
from channels._shared.incoming import incoming
from channels.slack import adapter
from channels.slack.adapter import SlackChannel
from channels.slack.config import SlackConfig


async def test_signed_callback_dedup_and_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ch = SlackChannel()
    ch._config = SlackConfig(bot_token="test", signing_secret="test")
    got = []
    done = asyncio.Event()

    async def receive(msg):
        got.append(msg)
        done.set()

    async def web(request):
        assert request.url.path == "/api/auth.test" and request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={"ok": True, "user_id": "U999", "team_id": "T1"})

    monkeypatch.setattr(
        "channels._shared.service_channel.async_network_client",
        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(web)),
    )
    monkeypatch.setattr("channels._shared.service_channel.channel_data_dir", lambda _: str(tmp_path))
    monkeypatch.setattr(ch, "on_message", receive)
    monkeypatch.setattr(adapter, "get_channel_manager", lambda: SimpleNamespace(get=lambda _: ch))
    await ch.start()
    try:
        app = FastAPI()
        app.include_router(adapter.build_router())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            body = json.dumps(
                {
                    "type": "event_callback",
                    "team_id": "T1",
                    "event": {
                        "type": "message",
                        "ts": "112.000001",
                        "thread_ts": "111.000001",
                        "channel": "C123",
                        "user": "U123",
                        "text": "hello",
                    },
                }
            ).encode()
            ts = str(int(time.time()))
            signature = "v0=" + hmac.new(b"test", b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
            headers = {"x-slack-request-timestamp": ts, "x-slack-signature": signature}
            assert (await client.post("/events", content=body)).status_code == 403
            for _ in range(2):
                assert (await client.post("/events", content=body, headers=headers)).status_code == 200
            await asyncio.wait_for(done.wait(), 2)
            assert len(got) == 1 and not got[0].trigger_mind and got[0].session_id == "thread:111.000001"
    finally:
        await ch.stop()


async def test_restart_replays_only_unaccepted(tmp_path: Path) -> None:
    pending, accepted = asyncio.Event(), asyncio.Event()

    async def slow(_):
        pending.set()
        await asyncio.Event().wait()

    async def sink(msg):
        assert msg.content == "body"
        accepted.set()

    path = tmp_path / "inbox.sqlite"
    msg = incoming("slack", room="U123", user="U123", mid="1", text="body")
    box = await ChannelInbox.open(path, slow)
    await box.put("1", msg)
    await asyncio.wait_for(pending.wait(), 2)
    await box.close()
    box = await ChannelInbox.open(path, sink)
    try:
        await asyncio.wait_for(accepted.wait(), 2)
    finally:
        await box.close()


async def test_text_and_file_receipts_and_scope(tmp_path: Path) -> None:
    from agent.channel.channel_types import ChannelStatus

    ch = SlackChannel()
    ch._config, ch._status = SlackConfig(bot_token="token"), ChannelStatus.RUNNING
    seen = []
    completes = False

    async def api(req):
        path = req.url.path
        if req.url.host == "files.slack.com":
            assert "authorization" not in req.headers
            return httpx.Response(200)
        if path.endswith("getUploadURLExternal"):
            assert req.headers["content-type"] == "application/x-www-form-urlencoded"
            data = parse_qs(req.content.decode())
            assert data["filename"] == ["a.txt"]
        else:
            data = json.loads(req.content)
        seen.append(data)
        if path.endswith("chat.postMessage"):
            assert data["thread_ts"] == "1.000001"
            return httpx.Response(200, json={"ok": True, "ts": "2.000001"})
        if path.endswith("getUploadURLExternal"):
            return httpx.Response(
                200, json={"ok": True, "upload_url": "https://files.slack.com/upload/one", "file_id": "F1"}
            )
        assert data["thread_ts"] == "1.000001"
        if completes:
            return httpx.Response(200, json={"ok": True, "files": [{"id": "F1"}]})
        return httpx.Response(200, json={"ok": False, "error": "not_in_channel"})

    asset = tmp_path / "a.txt"
    asset.write_text("test")
    req = SendRequest(
        adapter_key="slack",
        channel=AdapterChannel(channel_id="C1", channel_type=ChannelType.GROUP),
        segments=[SendSegment(content="part"), SendSegment(type=SegmentType.FILE, file_path=str(asset))],
        extra={"session_id": "thread:1.000001"},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as ch._http:
        result = await ch.forward_message(req)
        assert not result.success and result.message_ids == ["2.000001"] and "not_in_channel" in result.error
        ch.config.allowed_channels = "C2"
        assert not (await ch.forward_message(req)).success and len(seen) == 3
        ch.config.allowed_channels = "C1"
        completes = True
        result = await ch.forward_message(req)
        assert result.success and result.message_ids == ["2.000001"] and result.file_ids == ["F1"]


async def test_workspaces_qualify_identity_and_reject_stale_targets(tmp_path: Path) -> None:
    from agent.channel.output_tools import _resolve_send_target
    from agent.messages import build_entity_scope
    from channels._shared.tests.transport import local

    first = SlackChannel()
    first._config = SlackConfig()
    first._team = "T1"
    async with local(first, tmp_path, uid="U7"):
        qualified = first.qualify_target("C33")
        target = build_entity_scope("group", "slack", qualified, "thread:1.000001")
        assert _resolve_send_target("slack", target, first) == (qualified, "group", "thread:1.000001")
        assert _resolve_send_target("slack", "group:C33", first)[0] == qualified
        assert await first._room(qualified) == "C33"
        first._team = "T2"
        assert first.qualify_target("C33") != qualified
        with pytest.raises(ValueError, match="工作区"):
            await first._room(qualified)
        with pytest.raises(ValueError, match="工作区"):
            _resolve_send_target("slack", target, first)


async def test_root_edit_and_delete_precede_thread_follow_up(tmp_path: Path) -> None:
    from channels._shared.tests.transport import local

    channel = SlackChannel()
    channel._config = SlackConfig(require_mention=True, unmentioned_trigger_percent=0)
    channel._team = "T7"
    async with local(channel, tmp_path, uid="U7") as queue:
        first = {"type": "message", "channel": "C1", "ts": "101.000001", "text": "<@U7> 周三", "user": "U1"}

        async def emit(evt):
            await channel.event({"team_id": "T7", "type": "event_callback", "event": evt})

        await emit(first)
        changed = {**first, "text": "<@U7> 周五", "edited": {"user": "U1", "ts": "102.000002"}}
        edit = {"type": "message", "channel": "C1", "ts": "102.000003", "subtype": "message_changed",
                "message": changed, "previous_message": first}
        await emit({**edit, "message": {**changed, "user": "U8"}})
        await emit({**edit, "message": {**changed, "ts": "108.000003"}})
        await emit(edit)
        await emit(edit)
        await emit({"type": "message", "channel": "C1", "ts": "103.000004", "subtype": "message_deleted",
                    "previous_message": changed, "deleted_ts": first["ts"]})
        await emit({**first, "ts": "104.000005", "thread_ts": first["ts"], "text": "取消了吗？"})
        rows = [await asyncio.wait_for(queue.get(), 2) for _ in range(4)]
        assert [m.revision.action if m.revision else None for m in rows] == [None, "edit", "recall", None]
        assert all(m.message_id == first["ts"] for m in rows[:3])
        assert rows[1].content == changed["text"] and rows[1].timestamp == 102.000002
        assert "周五" not in rows[2].content and not rows[2].trigger_mind
        assert rows[3].reply_to_id == first["ts"] and rows[3].addressed_by == "thread"
        assert (await channel.inbox.db.execute_fetchall("SELECT COUNT(*) FROM messages"))[0][0] == 4


async def test_thread_reply_uses_bound_workspace_parent_after_restart(tmp_path: Path) -> None:
    from channels._shared.tests.transport import local, request

    ch = SlackChannel()
    ch._config, ch._team = SlackConfig(bot_token="token"), "T7"
    async with local(ch, tmp_path, uid="U7") as queue:
        event = {"channel": "C1", "type": "message", "text": "hi", "user": "U8",
                 "thread_ts": "101.000001", "ts": "102.000002"}
        await ch.event({"team_id": "T7", "type": "event_callback", "event": event})
        msg = await asyncio.wait_for(queue.get(), 1)

    sent = []

    def api(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True, "ts": "104.000003"})

    ch = SlackChannel()
    ch._config, ch._team = SlackConfig(bot_token="token"), "T7"
    async with local(ch, tmp_path, api, uid="U7"):
        for room, session in (("C2", msg.session_id), ("C1", "thread:103.000003"), ("C1", msg.session_id)):
            req = request("slack", ch.qualify_target(room), "reply", msg.message_id, session_id=session)
            req.channel.channel_type = ChannelType.GROUP
            result = await ch.forward_message(req)
            assert result.success == (room == "C1" and session == msg.session_id)
        assert len(sent) == 1 and sent[0]["thread_ts"] == result.submitted_reply_to == "101.000001"
