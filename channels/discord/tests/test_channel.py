"""用 Discord SDK 消息对象和模拟的 Gateway/REST 验证正常入站、路由及发送。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import httpx
import pytest

from agent.channel.channel_types import ChannelStatus
from agent.channel.schemas import AdapterChannel, ChannelType, SegmentType, SendRequest, SendSegment
from channels._shared import attachments
from channels.discord import adapter
from channels.discord.adapter import DiscordChannel
from channels.discord.config import DiscordConfig
from channels.discord.messages import deliveries, inbound

BOT = 716234567890123450
USER = BOT + 1
GUILD = BOT + 2
ROOM = BOT + 3
MSG = BOT + 4


def user(uid: int) -> dict:
    return {"id": str(uid), "username": "tester", "discriminator": "0", "avatar": None, "bot": uid == BOT}


def make_message(*, dm: bool = False, mentions: tuple[int, ...] = (), attachment: bool = False) -> discord.Message:
    sdk = discord.Client(intents=discord.Intents.default())
    state = sdk._connection
    guild = discord.Guild(data={"id": str(GUILD), "name": "server"}, state=state)
    channel = (discord.DMChannel(me=discord.ClientUser(state=state, data=user(BOT)), state=state,
                                 data={"id": str(ROOM), "recipients": [user(USER)]}) if dm else
               discord.TextChannel(state=state, guild=guild, data={"id": str(ROOM), "name": "chat", "type": 0, "position": 0}))
    data = {"id": str(MSG), "channel_id": str(ROOM), "author": user(USER), "type": 0, "content": "hello",
            "mentions": [user(uid) for uid in mentions], "attachments": [], "embeds": [], "timestamp": "2025-01-01T00:00:00Z"}
    if attachment:
        data["attachments"] = [{"id": str(MSG+1), "filename": "photo.png", "url": "https://cdn.discordapp.com/item",
                                "proxy_url": "https://media.discordapp.net/item", "size": 3, "content_type": "image/png"}]
    return discord.Message(state=state, channel=channel, data=data)


@pytest.mark.parametrize(("dm", "mentions", "gate", "percent", "addressed", "wake"), [
    (True, (), True, 0, True, True), (False, (), True, 0, False, False),
    (False, (BOT,), True, 0, True, True), (False, (), True, 100, False, True),
    (False, (USER,), False, 0, False, True),
])
def test_sdk_message(dm: bool, mentions: tuple[int, ...], gate: bool, percent: int, addressed: bool, wake: bool) -> None:
    msg = make_message(dm=dm, mentions=mentions, attachment=True)
    parsed = inbound(msg, BOT, DiscordConfig(require_mention=gate, unmentioned_trigger_percent=percent))
    assert parsed and (parsed.is_to_me, parsed.trigger_mind) == (addressed, wake)
    assert parsed.channel.channel_id == (str(USER) if dm else f"channel.{ROOM}")
    assert parsed.segments[-1].type == SegmentType.IMAGE
    assert inbound(msg, BOT, DiscordConfig(allow_dms=False, allowed_guilds="1")) is None


def setup_channel() -> DiscordChannel:
    ch = DiscordChannel()
    ch._client = Mock()
    ch._config = DiscordConfig()
    ch._status = ChannelStatus.RUNNING
    return ch


async def test_replay_only_retries_unaccepted_event(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = setup_channel()
    sink = AsyncMock(side_effect=[RuntimeError("offline"), None])
    monkeypatch.setattr(ch, "on_message", sink)
    message = make_message()
    assert ch._client is not None
    with pytest.raises(RuntimeError, match="offline"):
        await ch.accept(ch._client, message, BOT)
    await ch.accept(ch._client, message, BOT)
    await ch.accept(ch._client, message, BOT)
    assert sink.await_count == 2 and f"channel.{ROOM}" in ch._known_chats


def request(*segments: SendSegment) -> SendRequest:
    return SendRequest(adapter_key="discord", channel=AdapterChannel(channel_id=f"channel.{ROOM}", channel_type=ChannelType.GROUP),
                       segments=list(segments), reply_to=str(MSG))


async def test_partial_receipt_preflight_and_silent_mentions(tmp_path: Path) -> None:
    ch = setup_channel()
    assert ch._client is not None
    room = Mock(spec=discord.TextChannel, id=ROOM)
    room.guild = SimpleNamespace(id=GUILD, filesize_limit=1024)
    ch._client.get_channel.return_value = room
    room.send = AsyncMock(side_effect=[SimpleNamespace(id=111), TimeoutError("no acknowledgement")])
    file = tmp_path / "file.txt"
    file.write_bytes(b"abcd")
    bad = await ch.forward_message(request(SendSegment(content="first"), SendSegment(type=SegmentType.FILE, file_path=str(tmp_path/"missing"))))
    assert not bad.success
    room.send.assert_not_awaited()
    msg = request(SendSegment(content="hello @everyone"), SendSegment(type=SegmentType.FILE, file_path=str(file), caption="cap"))
    msg.silent = True
    result = await ch.forward_message(msg)
    assert not result.success and result.message_ids == ["111"]
    assert (result.outcome, result.part_outcome, result.parts_completed) == ("partial", "unknown", 1)
    assert (result.confirmed_content, result.submitted_reply_to) == ("hello @everyone", str(MSG))
    first, second = room.send.await_args_list
    assert first.kwargs["silent"] and "reference" in first.kwargs and "reference" not in second.kwargs
    assert first.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert second.kwargs["file"].fp.closed
    assert room.send.await_count == 2
    family = "👨‍👩‍👧‍👦"
    parts = deliveries(request(SendSegment(content="a"*1998 + family + "\nend")), 1024, 2000)
    assert [part.text for part in parts] == ["a"*1998, family + "\nend"]
    assert all(len(p.text.encode("utf-16-le")) <= 4000 for p in parts)


async def test_thread_does_not_fall_back_to_parent() -> None:
    ch = setup_channel()
    assert ch._client is not None
    thread = Mock(spec=discord.Thread, id=ROOM+1, parent_id=ROOM)
    thread.guild = SimpleNamespace(id=GUILD)
    ch._client.get_channel.return_value = thread
    assert await ch._target(f"channel.{ROOM}", ROOM+1) is thread
    thread.parent_id = ROOM+2
    with pytest.raises(ValueError, match="不属于"):
        await ch._target(f"channel.{ROOM}", ROOM+1)
    ch._config = DiscordConfig(allowed_guilds="5")
    with pytest.raises(ValueError, match="允许范围"):
        await ch._target(f"channel.{ROOM+1}")


async def test_start_ready_reconnect_and_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = DiscordChannel()
    ch._config = DiscordConfig(bot_token="offline-fixture")
    ready, hold = asyncio.Event(), asyncio.Event()
    client = Mock()
    client.login = AsyncMock()
    client.close = AsyncMock()

    async def connect(*, reconnect: bool) -> None:
        assert reconnect
        ready.set()
        await hold.wait()

    client.connect = connect
    client.wait_until_ready = ready.wait
    client.is_ready.return_value, client.latency = True, .01
    monkeypatch.setattr(adapter, "_Gateway", lambda owner: client)
    await ch.start()
    assert (await ch.health_check()).healthy
    ch.connection_changed(client, False)
    assert not (await ch.health_check()).healthy
    ch.connection_changed(client, True)
    assert ch.status == ChannelStatus.RUNNING
    await ch.stop()
    assert ch._task is None and ch.status == ChannelStatus.STOPPED
    client.close.assert_awaited_once()


async def test_rest_payload_uses_native_message_id_and_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = setup_channel()
    msg = make_message()
    room = msg.channel
    monkeypatch.setattr(ch, "_target", AsyncMock(return_value=room))
    response = {"id": str(MSG + 1), "channel_id": str(ROOM), "type": 0, "author": user(BOT),
                "content": "reply", "mentions": [], "attachments": [], "embeds": []}
    send = AsyncMock(return_value=response)
    monkeypatch.setattr(room._state.http, "send_message", send)
    out = await ch.forward_message(request(SendSegment(content="reply")))
    assert out.success and out.message_ids == [response["id"]]
    payload = send.await_args.kwargs["params"].payload
    assert payload["message_reference"]["message_id"] == MSG
    assert payload["nonce"] and payload["enforce_nonce"] is True
    assert payload["allowed_mentions"]["parse"] == []


async def test_login_failure_closes_transport_and_leaves_restartable_state(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = DiscordChannel()
    ch._config = DiscordConfig(bot_token="offline-fixture")
    client = Mock()
    client.login = AsyncMock(side_effect=discord.LoginFailure("invalid token"))
    client.close = AsyncMock()
    monkeypatch.setattr(adapter, "_Gateway", lambda owner: client)
    with pytest.raises(discord.LoginFailure):
        await ch.start()
    assert ch.status == ChannelStatus.ERROR and ch._client is None and ch._task is None
    client.close.assert_awaited_once()


async def test_cached_edit_and_recall_are_independent_idempotent_events(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timezone

    ch = setup_channel()
    sink = AsyncMock()
    monkeypatch.setattr(ch, "on_message", sink)
    message = make_message(attachment=True)
    assert ch._client is not None
    await ch.accept(ch._client, message, BOT)
    message.content = "新的安排"
    message._edited_timestamp = datetime.now(timezone.utc)
    for action in ("edit", "edit", "recall", "recall"):
        await ch.accept(ch._client, message, BOT, change=action)
    first, edited, removed = (call.args[0] for call in sink.await_args_list)
    assert first.message_id == edited.message_id == removed.message_id == str(MSG)
    assert edited.revision.action == "edit" and edited.content == "新的安排"
    assert removed.revision.action == "recall" and not removed.segments and not removed.trigger_mind


async def test_unresolved_quote_keeps_chat_order_and_checks_the_original(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = setup_channel()
    ch._config = DiscordConfig(require_mention=True, unmentioned_trigger_percent=0)
    assert ch._client is not None
    parent, msg, correction = make_message(), make_message(), make_message()
    parent.id, parent.author.id, parent.content = MSG - 1, BOT, "下午三点？"
    msg.reference = discord.MessageReference.from_message(parent)
    correction.id = MSG + 1
    sink = AsyncMock()
    monkeypatch.setattr(ch, "on_message", sink)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(mid: int) -> discord.Message:
        assert mid == parent.id
        started.set()
        await release.wait()
        return parent

    fetch = AsyncMock(side_effect=slow)
    monkeypatch.setattr(discord.TextChannel, "fetch_message", fetch)
    first = asyncio.create_task(ch.accept(ch._client, msg, BOT))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(ch.accept(ch._client, correction, BOT))
    await asyncio.sleep(0)
    sink.assert_not_awaited()
    release.set()
    await asyncio.gather(first, second)
    await ch.accept(ch._client, msg, BOT)
    fetch.assert_awaited_once_with(parent.id)
    quoted, plain = (call.args[0] for call in sink.await_args_list)
    assert quoted.trigger_mind and (quoted.addressed_by, quoted.reply_content) == ("reply", parent.content)
    assert plain.message_id == str(correction.id) and not plain.trigger_mind
    fetch.side_effect = [TimeoutError(), parent]
    parent.id += 100
    for msg.id in (MSG + 2, MSG + 3):
        await ch.accept(ch._client, msg, BOT)
        entry = sink.await_args.args[0]
        assert not entry.trigger_mind and not entry.reply_content and entry.reply_to_id == str(MSG - 1)


async def test_renew_attachment_checks_ids_and_size_before_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = setup_channel()
    assert ch._client is not None
    room = Mock(spec=discord.TextChannel, id=ROOM, guild=SimpleNamespace(id=GUILD))
    ch._client.get_channel.return_value = room
    original = make_message(attachment=True)
    file = original.attachments[0]
    file.filename = "../片段:?*" + "照片" * 80 + ".png"
    file.url += "?signature=temporary"
    room.fetch_message = AsyncMock(return_value=original)
    monkeypatch.setattr(attachments, "get_upload_dir", lambda: str(tmp_path))
    get = Mock(side_effect=[httpx.Response(200, content=b"ab"), httpx.Response(200, content=b"abc")])
    monkeypatch.setattr(adapter, "async_network_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(get)))
    args = (f"channel.{ROOM}", str(original.id), str(file.id))
    assert "error" in json.loads(await ch.download_file(args[0], args[1], str(file.id + 1)))
    original.channel.id += 1
    assert "error" in json.loads(await ch.download_file(*args))
    original.channel.id = ROOM
    get.assert_not_called()
    failed = await ch.download_file(*args)
    assert "error" in json.loads(failed) and "temporary" not in failed
    assert not list((tmp_path / "discord").iterdir())
    result = await ch.download_file(*args)
    data = json.loads(result)
    target = Path(data["file_path"])
    assert data["success"] and data["file_id"] == str(file.id) and "temporary" not in result
    assert target.read_bytes() == b"abc" and target.suffix == ".png" and len(target.name.encode()) < 255
    assert target.parent == tmp_path / "discord" and not set(':?*').intersection(target.name)
    assert str(get.call_args.args[0].url) == file.url
