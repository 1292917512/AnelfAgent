"""通过本机 WebSocket、临时 SQLite 和模拟附件服务验证频道，不使用企业账号。"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiohttp
import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from agent.channel import NetworkRoute
from agent.channel.channel_types import ChannelStatus
from agent.channel.config import load_channel_config_model
from agent.channel.manager import ChannelManager, get_channel_display, load_channel_class
from agent.channel.schemas import AdapterMessage, ChannelType, SegmentType, SendSegment
from agent.channel.supervision import ChannelSupervisor
from channels._shared.tests.transport import request
from channels.wecombot import connection
from channels.wecombot.adapter import WeComBotChannel
from channels.wecombot.config import WeComBotConfig
from channels.wecombot.events import parse_message
from core.entity import EntityRegistry

Frame = dict[str, Any]


def _event(mid: str, *, group: bool = False, **fields: Any) -> Frame:
    body = {
        "aibotid": "bot",
        "msgid": mid,
        "from": {"userid": "alice"},
        "chattype": "group" if group else "single",
        "msgtype": "text",
        "text": {"content": "@助手 你好" if group else "你好"},
        **fields,
    }
    if group:
        body["chatid"] = "room"
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": "callback-" + mid}, "body": body}


class Peer:
    def __init__(self) -> None:
        self.ws: web.WebSocketResponse
        self.sent: asyncio.Queue[Frame] = asyncio.Queue()
        self.messages: asyncio.Queue[AdapterMessage] = asyncio.Queue()
        self.auth_error = 0
        self.subscriptions: list[Frame] = []

    async def handle(self, req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.ws = ws
        async for packet in ws:
            frame = packet.json()
            if frame["cmd"] == "aibot_subscribe":
                self.subscriptions.append(frame["body"])
                await self.ack(frame, self.auth_error)
            else:
                self.sent.put_nowait(frame)
        return ws

    async def expect(self, cmd: str) -> Frame:
        frame = await asyncio.wait_for(self.sent.get(), 3)
        assert frame["cmd"] == cmd
        return frame

    async def ack(self, frame: Frame, code: int = 0, **data: Any) -> None:
        await self.ws.send_json(
            {
                "headers": frame["headers"],
                "errcode": code,
                "errmsg": "bad offline-secret" if code else "ok",
                "body": data,
            }
        )


@pytest.fixture
async def link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[WeComBotChannel, Peer]]:
    peer = Peer()
    app = web.Application()
    app.router.add_get("/", peer.handle)
    async with TestServer(app, host="127.0.0.1") as server:
        monkeypatch.setattr(connection, "_URL", str(server.make_url("/").with_scheme("ws")))
        monkeypatch.setattr("channels._shared.service_channel.channel_data_dir", lambda _: str(tmp_path))
        ch = WeComBotChannel()
        ch._config = WeComBotConfig(bot_id="bot", secret="offline-secret", bot_name="助手", proxy_mode="direct")
        monkeypatch.setattr(ch, "on_message", peer.messages.put)
        try:
            yield ch, peer
        finally:
            await ch.stop()
            EntityRegistry.unregister(ch.get_entity_name())


def test_independent_channel_and_config() -> None:
    assert load_channel_class("wecombot") is WeComBotChannel
    assert get_channel_display("wecombot")[0] == "企业微信智能机器人"
    model = load_channel_config_model("wecombot")
    assert model is not None and not model().enabled
    assert model.model_fields["secret"].json_schema_extra == {"value_type": "password"}
    assert "offline-secret" not in repr(WeComBotConfig(secret="offline-secret"))


async def test_authentication_must_succeed_before_running(link: tuple[WeComBotChannel, Peer]) -> None:
    ch, peer = link
    peer.auth_error = 40013
    with pytest.raises(RuntimeError, match="40013") as err:
        await ch.start()
    assert "offline-secret" not in str(err.value) + str(ch.get_status_info())
    assert ch.status == ChannelStatus.ERROR and not (await ch.health_check()).healthy
    assert ch._http is None and ch._inbox is None and ch._socket is None
    peer.auth_error = 0
    await ch.start()
    await ch.start()
    assert len(peer.subscriptions) == 2 and (await ch.health_check()).healthy
    assert peer.subscriptions[-1] == {"bot_id": "bot", "secret": "offline-secret"}


async def test_fallback_only_before_subscription(
    link: tuple[WeComBotChannel, Peer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch, peer = link
    route = NetworkRoute("fallback", "test", (None, "http://proxy.invalid:1234"))
    monkeypatch.setattr(connection, "resolve_network_route", lambda *_: route)
    connect = aiohttp.ClientSession.ws_connect
    attempts: list[str | None] = []

    async def dial(session: aiohttp.ClientSession, url: str, **kwargs: Any) -> aiohttp.ClientWebSocketResponse:
        attempts.append(kwargs.pop("proxy"))
        if len(attempts) == 1:
            raise aiohttp.ClientConnectionError("offline")
        return await connect(session, url, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", dial)
    await ch.start()
    assert attempts == [None, "http://proxy.invalid:1234"]
    await ch.stop()
    peer.auth_error = 40013
    with pytest.raises(RuntimeError, match="40013"):
        await ch.start()
    assert attempts[2:] == [None] and len(peer.subscriptions) == 2


async def test_dedup_reply_and_group_push_survive_restart(link: tuple[WeComBotChannel, Peer]) -> None:
    ch, peer = link
    await ch.start()
    dm = _event("dm", msgtype="voice", voice={"content": "语音识别"})
    await peer.ws.send_json(dm)
    await peer.ws.send_json(dm)
    await peer.ws.send_json(_event("g", group=True, quote={"msgtype": "text", "text": {"content": "引用"}}))
    first = await asyncio.wait_for(peer.messages.get(), 3)
    second = await asyncio.wait_for(peer.messages.get(), 3)
    assert (first.channel.channel_id, first.content, first.is_to_me) == ("alice", "语音识别", True)
    assert second.channel.channel_type == ChannelType.GROUP and second.trigger_mind
    assert (second.channel.channel_id, second.content, second.reply_content) == ("room", "你好", "引用")
    assert ch.is_known_group("room")
    await ch.stop()
    await ch.start()
    await peer.ws.send_json(dm)
    await peer.ws.send_json(_event("new"))
    assert (await asyncio.wait_for(peer.messages.get(), 3)).message_id == "new"
    reply = asyncio.create_task(ch.forward_message(request("wecombot", "alice", "收到", "dm")))
    sent = await peer.expect("aibot_respond_msg")
    assert sent["headers"]["req_id"] == "callback-dm"
    assert sent["body"] == {"msgtype": "markdown", "markdown": {"content": "收到"}}
    await peer.ack(sent)
    result = await asyncio.wait_for(reply, 2)
    assert result.success and not result.message_ids and result.methods == ["reply"]
    other = asyncio.create_task(ch.forward_message(request("wecombot", "room", "群通知", "dm")))
    group = await peer.expect("aibot_send_msg")
    assert group["body"]["chatid"] == "room" and group["body"]["chat_type"] == 2
    await peer.ack(group)
    assert (await asyncio.wait_for(other, 2)).methods == ["push"]


async def test_receipts_follow_request_ids_and_reject_platform_errors(link: tuple[WeComBotChannel, Peer]) -> None:
    ch, peer = link
    await ch.start()
    a = asyncio.create_task(ch.forward_message(request("wecombot", "alice", "一")))
    first = await peer.expect("aibot_send_msg")
    b = asyncio.create_task(ch.forward_message(request("wecombot", "bob", "二")))
    second = await peer.expect("aibot_send_msg")
    assert first["body"]["chat_type"] == 1
    await peer.ack({"headers": {"req_id": "unrelated"}})
    await peer.ack(second, 45009)
    result = await asyncio.wait_for(b, 2)
    assert not result.success and "45009" in str(result.error) and "offline-secret" not in str(result.error)
    assert not a.done()
    await peer.ack(first, msgid="receipt")
    assert (await asyncio.wait_for(a, 2)).message_ids == ["receipt"]
    pending = asyncio.create_task(ch.forward_message(request("wecombot", "bob", "三")))
    await peer.expect("aibot_send_msg")
    await ch.stop()
    assert not (await asyncio.wait_for(pending, 2)).success


@pytest.mark.parametrize("takeover", [False, True])
async def test_heartbeat_and_single_connection_ownership(
    link: tuple[WeComBotChannel, Peer],
    monkeypatch: pytest.MonkeyPatch,
    takeover: bool,
) -> None:
    ch, peer = link
    monkeypatch.setattr(connection, "_HEARTBEAT", 0.03)
    monkeypatch.setattr(connection, "_ACK_TIMEOUT", 0.2)
    await ch.start()
    ping = await peer.expect("ping")
    assert "body" not in ping
    await peer.ack(ping)
    await peer.expect("ping")
    if takeover:
        await peer.ws.send_json(
            {
                "cmd": "aibot_event_callback",
                "headers": {"req_id": "kicked"},
                "body": {"aibotid": "bot", "msgtype": "event", "event": {"eventtype": "disconnected_event"}},
            }
        )
    task = ch._reader
    assert task is not None
    await asyncio.wait_for(task, 3)
    assert ch.status == (ChannelStatus.STOPPED if takeover else ChannelStatus.ERROR)
    assert not (await ch.health_check()).healthy and len(peer.subscriptions) == 1
    if takeover:
        assert "接管" in ch.get_status_info()["detail"]
        await ch.start()
        assert (await ch.health_check()).healthy


async def test_supervisor_resubscribes_after_disconnect(link: tuple[WeComBotChannel, Peer]) -> None:
    ch, peer = link
    manager = ChannelManager()
    supervisor = ChannelSupervisor(manager, base_backoff=0)
    manager.register(ch)
    try:
        assert await manager.start_channel("wecombot")
        reader = ch._reader
        assert reader is not None
        await peer.ws.close()
        await asyncio.wait_for(reader, 3)
        assert ch.status == ChannelStatus.ERROR
        await supervisor._inspect_once()
        async with asyncio.timeout(3):
            while not (await ch.health_check()).healthy:
                await asyncio.sleep(0.01)
        await peer.ws.send_json(_event("recovered"))
        assert (await asyncio.wait_for(peer.messages.get(), 2)).message_id == "recovered"
        assert len(peer.subscriptions) == 2
    finally:
        await supervisor.stop()
        await manager.stop_channel("wecombot")
        manager.unregister("wecombot")
        EntityRegistry.unregister(manager.get_entity_name())


async def test_byte_limit_and_unconfirmed_delivery_are_not_replayed(
    link: tuple[WeComBotChannel, Peer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch, peer = link
    await ch.start()
    text = "a" * 20479 + "中😀" * 4000
    parts = ch.plan(request("wecombot", "alice", text))
    assert "".join(p.text for p in parts) == text
    assert all(0 < len(p.text.encode()) <= 20480 for p in parts)
    assert len(ch.plan(request("wecombot", "alice", "a" * 20480))) == 1
    monkeypatch.setattr(connection, "_ACK_TIMEOUT", 0.15)
    task = asyncio.create_task(ch.forward_message(request("wecombot", "alice", "一次")))
    frame = await peer.expect("aibot_send_msg")
    result = await asyncio.wait_for(task, 2)
    assert not result.success and "未确认" in str(result.error)
    await peer.ack(frame)
    assert peer.sent.empty()


def test_platform_identity_and_access_filter() -> None:
    cfg = WeComBotConfig(bot_id="bot", allowed_users="bob，alice", allowed_groups="room")
    group = _event("g", group=True)["body"]
    assert parse_message(group, cfg)
    for fields in ({"from": {"userid": "eve"}}, {"chatid": "other"}, {"aibotid": "another"}, {"msgid": ""}):
        assert parse_message({**group, **fields}, cfg) is None
    assert parse_message(_event("proxy", compat_info={"source": "ai_assistant"})["body"], cfg) is None
    cfg.allow_dms = cfg.allow_groups = False
    assert parse_message(group, cfg) is None and parse_message(_event("dm")["body"], cfg) is None


async def test_mixed_attachment_decrypts_without_forwarding_secrets(
    link: tuple[WeComBotChannel, Peer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch, peer = link
    key = bytes(range(32))
    pad = padding.PKCS7(256).padder()
    aes = Cipher(algorithms.AES256(key), modes.CBC(key[:16])).encryptor()
    ciphertext = aes.update(pad.update(b"mock image") + pad.finalize()) + aes.finalize()
    calls: list[str] = []

    def get(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.host)
        return httpx.Response(200, content=ciphertext)

    monkeypatch.setattr("channels.wecombot.media.get_upload_dir", lambda: str(tmp_path))
    monkeypatch.setattr(
        "channels._shared.service_channel.async_network_client",
        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(get)),
    )
    await ch.start()
    image = {
        "url": "https://ww-aibot-img.cos.ap-guangzhou.myqcloud.com/signed",
        "aeskey": base64.b64encode(key).decode().rstrip("="),
    }
    await peer.ws.send_json(
        _event(
            "mixed",
            msgtype="mixed",
            mixed={
                "msg_item": [
                    {"msgtype": "text", "text": {"content": "看图"}},
                    {"msgtype": "image", "image": image},
                    {"msgtype": "image", "image": {**image, "url": "https://127.0.0.1/local"}},
                ]
            },
        )
    )
    msg = await asyncio.wait_for(peer.messages.get(), 3)
    assert Path(msg.segments[1].file_path).read_bytes() == b"mock image"
    assert len(calls) == 1 and "下载失败" in msg.content and "看图" in msg.content
    assert "signed" not in msg.model_dump_json() and image["aeskey"] not in msg.model_dump_json()


async def test_media_upload_and_partial_receipts(
    link: tuple[WeComBotChannel, Peer],
    tmp_path: Path,
) -> None:
    ch, peer = link
    await ch.start()
    path = tmp_path / "sample.txt"
    path.write_bytes(b"x" * (512 * 1024 + 7))
    req = request("wecombot", "alice", "说明")
    req.segments.append(SendSegment(type=SegmentType.FILE, file_path=str(path)))
    send = asyncio.create_task(ch.forward_message(req))
    await peer.ack(await peer.expect("aibot_send_msg"), msgid="first")
    init = await peer.expect("aibot_upload_media_init")
    assert init["body"]["total_chunks"] == 2 and init["body"]["filename"] == path.name
    await peer.ack(init, upload_id="upload")
    chunks = []
    for i in range(2):
        part = await peer.expect("aibot_upload_media_chunk")
        assert part["body"]["chunk_index"] == i and part["body"]["upload_id"] == "upload"
        chunks.append(base64.b64decode(part["body"]["base64_data"]))
        await peer.ack(part)
    assert b"".join(chunks) == path.read_bytes()
    end = await peer.expect("aibot_upload_media_finish")
    await peer.ack(end, media_id="temp", type="file")
    last = await peer.expect("aibot_send_msg")
    assert last["body"]["file"] == {"media_id": "temp"}
    await peer.ack(last, 40007)
    result = await asyncio.wait_for(send, 2)
    assert not result.success and result.message_ids == ["first"]
    path.write_bytes(b"tiny")
    assert not (await ch.forward_message(req)).success and peer.sent.empty()
