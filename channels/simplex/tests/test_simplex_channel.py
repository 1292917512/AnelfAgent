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
        assert result.message_ids == ["78"] and result.submitted_reply_to == "77"
        wire = send.await_args.args[0]
        assert wire.startswith("/_send #8 json ") and json.loads(wire.partition(" json ")[2])[0]["quotedItemId"] == 77
        assert not (await ch.forward_message(request("simplex", "@name\n", "bad"))).success


async def test_late_file_and_history_replay_share_message_without_second_trigger(tmp_path):
    ch = SimplexChannel()
    ch._config = SimplexConfig(profile_id=2, files_dir=str(tmp_path))
    item = {
        "chatDir": {"type": "directRcv"},
        "meta": {"itemId": 8, "itemTs": "2023-11-14T22:13:20Z"},
        "content": {"type": "rcvMsgContent", "msgContent": {"type": "file", "text": "请看附件"}},
        "file": {"fileId": 12, "fileName": "a.txt", "fileSize": 5},
    }
    wrapped = {"chatInfo": {"type": "direct", "contact": {"contactId": 3}}, "chatItem": item}
    original = {"type": "newChatItem", "chatItem": wrapped, "user": {"userId": 2}}
    complete = {**original, "type": "rcvFileComplete"}
    async with local(ch, tmp_path) as q:
        await ch.event(original)
        first = await asyncio.wait_for(q.get(), 1)
        assert first.trigger_mind and first.timestamp == 1700000000 and first.segments[-1].download_status == "pending"
        item["file"]["fileSource"] = {"filePath": "incoming"}
        (tmp_path / "incoming").write_bytes(b"h")
        await ch.event(complete)
        assert len(await ch.inbox.db.execute_fetchall("SELECT event FROM messages")) == 1
    async with local(ch, tmp_path) as q:
        (tmp_path / "incoming").write_bytes(b"hello")
        await ch.event(original)
        await ch.event(complete)
        updated = await asyncio.wait_for(q.get(), 1)
        assert not updated.trigger_mind and updated.message_id == first.message_id and updated.content == first.content
        assert updated.revision.action == "attachment" and updated.revision.event_id == "8.file"
        assert updated.segments[-1].file_path == str((tmp_path / "incoming").resolve())
        item["meta"]["itemId"] = 9
        await ch.event(original)
        await ch.event(complete)
        assert (await asyncio.wait_for(q.get(), 1)).message_id == "9"
        assert len(await ch.inbox.db.execute_fetchall("SELECT event FROM messages")) == 3
