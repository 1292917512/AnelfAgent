"""用 Discord SDK 消息对象和模拟的 Gateway/REST 验证正常入站、路由及发送。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from agent.channel.channel_types import ChannelStatus
from agent.channel.schemas import AdapterChannel, ChannelType, SegmentType, SendRequest, SendSegment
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
    first, second = room.send.await_args_list
    assert first.kwargs["silent"] and "reference" in first.kwargs and "reference" not in second.kwargs
    assert first.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert second.kwargs["file"].fp.closed
    assert room.send.await_count == 2
    parts = deliveries(request(SendSegment(content="a"*1999+"😀\nend")), 1024, 2000)
    assert "".join(p.text for p in parts) == "a"*1999+"😀\nend"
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
