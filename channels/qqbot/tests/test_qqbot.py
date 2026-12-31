"""从真实频道入口验证回调身份、消息归属、平台回执和网关会话恢复。"""

import asyncio
import base64
import hashlib
import io
import json
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.routing import APIRoute

from agent.channel.channel_types import ChannelStatus
from agent.channel.schemas import AdapterMessage, SegmentType, SendRequest, SendSegment
from channels.qqbot import adapter
from channels.qqbot.client import QQAPI, QQAPIError
from channels.qqbot.config import GATEWAY_INTENTS, QQBotConfig
from channels.qqbot.events import Target, parse_event
from channels.qqbot.gateway import Gateway
from channels.qqbot.media import upload_media
from channels.qqbot.webhook import build_router
from core.http_endpoints import handles_own_auth
from core.tool_context import tool_request

BotFixture = tuple[adapter.QQBotChannel, list[httpx.Request]]


@pytest.fixture
async def bot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[BotFixture]:
    monkeypatch.setattr("channels.qqbot.sequences.channel_data_dir", lambda _: str(tmp_path))
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
        assert request.headers["Authorization"] == "QQBot test-token"
        if request.url.path == "/users/@me":
            return httpx.Response(200, json={"id": "bot", "username": "测试机器人"})
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_info": "opaque"})
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"id": "sent-" + str(len(requests))})
        if request.url.path == "/interactions/button":
            return httpx.Response(204)
        if request.url.path == "/users/@me/dms":
            return httpx.Response(200, json={"guild_id": "virtual", "channel_id": "sub"})
        if request.url.path.endswith("/restrict_chat_setting") or "/reactions/" in request.url.path:
            return httpx.Response(204)
        return httpx.Response(404)

    clients: list[httpx.AsyncClient] = []

    def new_client(**kwargs: Any) -> httpx.AsyncClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        clients.append(http)
        return http

    monkeypatch.setattr(adapter, "async_network_client", new_client)
    channel = adapter.QQBotChannel()
    channel._config = QQBotConfig(app_id="123", app_secret="test")
    await channel.start()
    try:
        yield channel, requests
    finally:
        await channel.stop()
        assert all(http.is_closed for http in clients)


def group_event(event: str = "GROUP_AT_MESSAGE_CREATE") -> dict[str, Any]:
    return {"op": 0, "id": "event", "t": event, "d": {
        "id": "incoming", "group_openid": "group1", "author": {"member_openid": "member1"},
        "content": " 你好", "attachments": [{"url": "cdn.qq.com/image", "content_type": "image/png"}],
    }}


async def test_signed_webhook_delivery_and_reply(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, traffic = bot
    dispatch = AsyncMock()
    monkeypatch.setattr(channel, "on_message", dispatch)
    monkeypatch.setattr("channels.qqbot.webhook.get_channel_manager", lambda: {"qqbot": channel})
    app = FastAPI()
    router = build_router()
    auth = {route.path: handles_own_auth(route.endpoint) for route in router.routes if isinstance(route, APIRoute)}
    assert auth == {"/setup": False, "/webhook": True}
    app.include_router(router, prefix="/api/channels/qqbot")
    path = "/api/channels/qqbot/webhook"
    assert path in app.openapi()["paths"]
    headers = {"X-Bot-Appid": "123"}
    key = Ed25519PrivateKey.from_private_bytes(b"test" * 8)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as web:
        setup_path = "/api/channels/qqbot/setup"
        initial = (await web.get(setup_path)).json()
        assert initial == {"callback_path": path, "intents": GATEWAY_INTENTS,
                           "status": "running", "mode": "webhook", "bot_name": "测试机器人",
                           "self_id": "bot", "last_event_at": 0, "last_error": ""}
        challenge = {"op": 13, "d": {"event_ts": "123", "plain_token": "qq-test"}}
        response = await web.post(path, json=challenge, headers=headers)
        key.public_key().verify(bytes.fromhex(response.json()["signature"]), b"123qq-test")
        challenge["d"]["plain_token"] = '{"op":0}'
        assert (await web.post(path, json=challenge, headers=headers)).status_code == 400
        event = group_event()
        event["d"]["message_scene"] = {"ext": ["msg_idx=REFIDX_incoming"]}
        body = json.dumps(event).encode()
        assert (await web.post(path, content=body, headers=headers)).status_code == 403
        ts = str(int(time.time()))
        headers.update({"X-Signature-Timestamp": ts, "X-Signature-Ed25519": key.sign(ts.encode() + body).hex()})
        assert (await web.post(path, content=body + b" ", headers=headers)).status_code == 403
        assert (await web.post(path, content=body, headers={**headers, "X-Bot-Appid": "other"})).status_code == 403
        replies = await asyncio.gather(*(web.post(path, content=body, headers=headers) for _ in range(2)))
        assert all(reply.json() == {"op": 12, "d": 0} for reply in replies)
        assert (await web.get(setup_path)).json()["last_event_at"] >= int(ts)
        monkeypatch.setattr("channels.qqbot.webhook.get_channel_manager", lambda: {})
        stopped = (await web.get(setup_path)).json()
        assert stopped["status"] == "stopped" and stopped["mode"] is None and stopped["callback_path"] == path
    dispatch.assert_awaited_once()
    message: AdapterMessage = dispatch.await_args.args[0]
    assert message.channel.channel_id == "group.group1" and message.sender.user_id == "member1"
    assert message.is_to_me and message.content == "你好" and message.segments[1].url == "https://cdn.qq.com/image"
    results = await asyncio.gather(channel.send_text("group.group1", "回复", reply_to="incoming"),
                                   channel.send_text("group.group1", "补充"))
    assert all(json.loads(result)["success"] for result in results)
    sent = [json.loads(req.content) for req in traffic if req.url.path == "/v2/groups/group1/messages"]
    assert [data["msg_seq"] for data in sent] == [1, 2]
    assert all(data["msg_id"] == "incoming" for data in sent)
    assert sent[0]["message_reference"] == {"message_id": "REFIDX_incoming"}
    assert "message_reference" not in sent[1]
    await channel.stop()
    await channel.start()
    await channel.dispatch(event)
    dispatch.assert_awaited_once()
    assert channel.get_status_info()["last_event_at"] == 0


@pytest.mark.parametrize(("event", "fields", "expected", "sender", "to_me"), [
    ("C2C_MESSAGE_CREATE", {"author": {"user_openid": "p"}}, "c2c.p", "c2c.p", True),
    ("DIRECT_MESSAGE_CREATE", {"author": {"id": "p"}, "guild_id": "dm1"}, "dm.dm1.p", "p", True),
    ("AT_MESSAGE_CREATE", {"author": {"id": "p"}, "channel_id": "sub"}, "channel.sub", "p", True),
    ("MESSAGE_CREATE", {"author": {"id": "p"}, "channel_id": "sub"}, "channel.sub", "p", False),
    ("GROUP_MESSAGE_CREATE", {"author": {"member_openid": "p"}, "group_openid": "grp"}, "group.grp", "p", False),
])
def test_conversation_routes(event: str, fields: dict[str, Any], expected: str, sender: str, to_me: bool) -> None:
    payload = {"op": 0, "t": event, "d": {"id": "msg", "content": "test", **fields}}
    msg = parse_event(payload, "bot", True)
    assert msg and (msg.channel.channel_id, msg.sender.user_id, msg.trigger_mind) == (expected, sender, to_me)
    payload["d"]["author"]["bot"] = True
    assert parse_event(payload, "bot", True) is None


async def test_private_session_media_partial_result(bot: BotFixture, tmp_path: Path) -> None:
    channel, traffic = bot
    assert channel.conversation_scope_for_target("dm.virtual.peer", "private") == (
        "user", "qqbot:peer#dm.virtual.peer")
    result = json.loads(await channel.send_text("peer", "私信", session_id="dm.virtual.peer", reply_to="anchor"))
    assert result["success"] and traffic[-1].url.path == "/dms/virtual/messages"
    assert json.loads(traffic[-1].content) == {"msg_id": "anchor", "content": "私信",
                                              "message_reference": {"message_id": "anchor"}}
    assert not json.loads(await channel.send_text("other", "私信", session_id="dm.virtual.peer"))["success"]
    path = tmp_path / "sample.txt"
    path.write_bytes(b"QQ")
    request = SendRequest(adapter_key="qqbot", channel=Target("c2c", "peer").channel, reply_to="in",
                          segments=[SendSegment(type=SegmentType.FILE, file_path=str(path)),
                                    SendSegment(type=SegmentType.LOCATION)])
    response = await channel.forward_message(request)
    assert not response.success and response.message_ids and "location" in str(response.error)
    upload, send = traffic[-2:]
    assert upload.url.path == "/v2/users/peer/files"
    assert json.loads(upload.content) == {"file_type": 4, "file_name": "sample.txt",
                                         "file_data": "UVE=", "srv_send_msg": False}
    assert json.loads(send.content) == {"msg_type": 7, "media": {"file_info": "opaque"},
                                        "msg_id": "in", "msg_seq": 1}


async def test_dispatch_retry_and_filters(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, _ = bot
    sink = AsyncMock(side_effect=[RuntimeError("not ready"), None])
    monkeypatch.setattr(channel, "on_message", sink)
    message = group_event()
    with pytest.raises(RuntimeError, match="not ready"):
        await channel.dispatch(message)
    await channel.dispatch(message)
    await channel.dispatch({**message, "id": "another-delivery"})
    channel.config.allowed_chats = "group.other"
    blocked = group_event("GROUP_MESSAGE_CREATE")
    blocked["d"]["id"] = "new"
    await channel.dispatch(blocked)
    assert sink.await_count == 2


@pytest.mark.parametrize(("required", "percent", "event", "addressed", "wakes"), [
    (True, 0, "GROUP_MESSAGE_CREATE", False, False),
    (True, 100, "GROUP_MESSAGE_CREATE", False, True),
    (True, 0, "GROUP_AT_MESSAGE_CREATE", True, True),
    (False, 0, "GROUP_MESSAGE_CREATE", False, True),
    (False, 100, "GROUP_MESSAGE_CREATE", False, True),
])
async def test_group_history_and_wakeup(
    bot: BotFixture, monkeypatch: pytest.MonkeyPatch, required: bool, percent: float,
    event: str, addressed: bool, wakes: bool,
) -> None:
    channel, _ = bot
    channel.config.require_mention = required
    channel.config.unmentioned_trigger_percent = percent
    sink = AsyncMock()
    monkeypatch.setattr(channel, "on_message", sink)
    payload = group_event(event)
    await channel.dispatch(payload)
    await channel.dispatch(payload)
    sink.assert_awaited_once()
    inbound = sink.await_args.args[0]
    assert (inbound.is_to_me, inbound.trigger_mind) == (addressed, wakes)
    assert QQBotConfig().intents & GATEWAY_INTENTS["chats"]


@pytest.mark.parametrize(("kind", "lifetime"), [("c2c", 3600), ("group", 3600), ("channel", 300)])
def test_passive_reply_expiry(monkeypatch: pytest.MonkeyPatch, kind: str, lifetime: int) -> None:
    from channels.qqbot.send import Replies

    replies = Replies()
    target = Target(kind, "target")
    now = 10000
    monkeypatch.setattr("channels.qqbot.send.time.time", lambda: now)
    replies.remember(target.address, "m", now - lifetime + 1)
    with tool_request(target.scope, message_id="m"):
        assert replies.anchor(target, None) == "m"
        now += 1
        with pytest.raises(ValueError, match="被动回复窗口"):
            replies.anchor(target, None)
    with tool_request(Target("group", "another").scope, message_id="other"):
        with pytest.raises(ValueError, match="被动回复窗口"):
            replies.resolve(target, "m")


async def test_rejected_anchor_does_not_become_a_proactive_denial(bot: BotFixture, monkeypatch) -> None:
    channel, _ = bot
    target = Target("group", "a")
    api = AsyncMock(side_effect=QQAPIError(400, "40034024", "trace", "invalid msg_id"))
    monkeypatch.setattr(channel.api, "request", api)
    with tool_request(Target("group", "other").scope):
        rejected = json.loads(await channel.send_text(target.address, "回复", reply_to="in"))
        assert rejected["code"] == "40034024" and rejected["retryable"] is False
        assert "原会话" in rejected["hint"] and not await channel.proactive.provide(target.scope)
        assert api.await_args.kwargs["json"]["msg_id"] == "in"
        channel._replies.remember(target.address, "past", time.time() - 7200)
        expired = json.loads(await channel.send_text(target.address, "已过期", reply_to="past"))
        assert expired["code"] == "INVALID_REPLY_REFERENCE" and expired["retryable"] is False
        assert api.await_count == 1


async def test_token_single_flight_401_refresh_and_ambiguous_write() -> None:
    tokens, writes = 0, 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal tokens, writes
        if "getAppAccessToken" in request.url.path:
            await asyncio.sleep(0)
            tokens += 1
            return httpx.Response(200, json={"access_token": str(tokens), "expires_in": "7200"})
        writes += 1
        if request.headers["Authorization"] == "QQBot 1":
            return httpx.Response(401)
        raise httpx.ReadTimeout("unconfirmed")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        api = QQAPI(http, "testid", "secret")
        assert await asyncio.gather(api.token(), api.token()) == ["1", "1"]
        with pytest.raises(httpx.ReadTimeout):
            await api.request("POST", "/messages", json={"content": "once"})
        assert (tokens, writes) == (2, 2)


async def test_gateway_resume_uses_last_accepted_sequence(bot: BotFixture) -> None:
    channel, _ = bot
    dispatch = AsyncMock(side_effect=[None, RuntimeError("inbox unavailable")])
    gateway = Gateway(channel.api, 123, dispatch, lambda _: None)
    ws = MagicMock(spec=aiohttp.ClientWebSocketResponse)
    hello = {"op": 10, "d": {"heartbeat_interval": 30000}}
    ws.receive_json.side_effect = [hello, {"op": 0, "s": 1, "t": "READY", "d": {"session_id": "session"}},
                                   {**group_event(), "s": 2}, {**group_event(), "s": 3}]
    with pytest.raises(RuntimeError, match="inbox unavailable"):
        await gateway._listen(ws)
    assert ws.send_json.await_args.args[0]["op"] == 2 and gateway.seq == 2
    ws.receive_json.side_effect = [hello, {"op": 9}]
    with pytest.raises(ConnectionError):
        await gateway._listen(ws)
    assert ws.send_json.await_args.args[0] == {"op": 6, "d": {"token": "QQBot test-token", "session_id": "session",
                                                              "seq": 2}}
    assert not gateway.session_id and gateway.seq is None


@pytest.mark.parametrize("op", [7, 9])
async def test_control_frame_drains_pending_deliveries(bot: BotFixture, op: int) -> None:
    channel, _ = bot
    delivered: list[int] = []

    async def dispatch(frame: dict[str, Any]) -> None:
        await asyncio.sleep(0)
        delivered.append(frame["s"])

    gateway = Gateway(channel.api, 123, dispatch, lambda _: None)
    ws = MagicMock(spec=aiohttp.ClientWebSocketResponse)
    ws.receive_json.side_effect = [
        {"op": 10, "d": {"heartbeat_interval": 30000}},
        {"op": 0, "s": 1, "t": "READY", "d": {"session_id": "session"}},
        {**group_event(), "s": 2}, {**group_event(), "s": 3}, {"op": op},
    ]
    if op == 7:
        await gateway._listen(ws)
        assert gateway.seq == 3 and gateway.session_id == "session"
    else:
        with pytest.raises(ConnectionError, match="op=9"):
            await gateway._listen(ws)
        assert not gateway.session_id and gateway.seq is None
    assert delivered == [2, 3]


async def test_gateway_reconnect_bounds_unfinished_work(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, _ = bot
    closed = asyncio.Event()

    async def blocked(frame: dict[str, Any]) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    gateway = Gateway(channel.api, 123, blocked, lambda _: None)
    ws = MagicMock(spec=aiohttp.ClientWebSocketResponse)
    ws.receive_json.side_effect = [
        {"op": 10, "d": {"heartbeat_interval": 30000}},
        {"op": 0, "s": 1, "t": "READY", "d": {"session_id": "session"}},
        {**group_event(), "s": 2}, {"op": 7},
    ]
    monkeypatch.setattr("channels.qqbot.gateway._DRAIN_SECONDS", 0.02)
    await asyncio.wait_for(gateway._listen(ws), 2)
    assert closed.is_set() and gateway.seq == 1


async def test_start_without_credentials_and_hot_change(bot: BotFixture) -> None:
    channel, _ = bot
    assert (await channel.health_check()).healthy
    from core.config import ConfigManager
    ConfigManager.set("qqbot_app_secret", "changed")
    assert channel.status == ChannelStatus.ERROR and channel.webhook is None
    await channel.stop()
    channel._config = QQBotConfig()
    with pytest.raises(ValueError, match="AppID"):
        await channel.start()


async def test_button_event_ack_and_template_reply(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, traffic = bot
    sink = AsyncMock()
    monkeypatch.setattr(channel, "on_message", sink)
    event = {"op": 0, "t": "INTERACTION_CREATE", "id": "callback", "d": {
        "type": 11, "chat_type": 1, "id": "button", "group_openid": "grp", "group_member_openid": "peer",
        "data": {"resolved": {"button_id": "confirm", "button_data": "ok", "message_id": "original"}},
    }}
    await channel.dispatch(event)
    await channel.dispatch(event)
    sink.assert_awaited_once()
    msg = sink.await_args.args[0]
    assert msg.is_to_me and msg.reply_to_id == "original" and msg.channel.channel_id == "group.grp"
    assert traffic[-1].url.path == "/interactions/button" and json.loads(traffic[-1].content) == {"code": 0}
    result = json.loads(await channel.send_markdown("group.grp", "**确认**", "keyboard"))
    assert result["success"] and json.loads(traffic[-1].content) == {
        "markdown": {"content": "**确认**"}, "msg_type": 2,
        "keyboard": {"id": "keyboard"}, "event_id": "callback",
    }


_BUTTON_ROWS = [[{"label": "开做", "data": "/开做", "visited_label": "已选", "style": 0},
                 {"label": "观察", "data": "/观察", "kind": "callback"}],
                [{"label": "看片", "data": "https://example.test/v", "kind": "link"}]]


async def test_custom_keyboard_encodes_declared_buttons(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, traffic = bot
    monkeypatch.setattr(channel, "on_message", AsyncMock())
    await channel.dispatch(group_event())
    before = len(traffic)
    result = json.loads(await channel.send_markdown("group.group1", "选一个", buttons=_BUTTON_ROWS))
    assert result["success"] and len(traffic) == before + 1
    body = json.loads(traffic[-1].content)
    assert body["markdown"] == {"content": "选一个"} and body["msg_type"] == 2 and body["msg_id"] == "incoming"
    first, second = body["keyboard"]["content"]["rows"]
    command, callback, link = first["buttons"][0], first["buttons"][1], second["buttons"][0]
    tips = {button["action"].pop("unsupport_tips") for button in (command, callback, link)}
    assert len(tips) == 1 and all(tips)
    assert [button["id"] for button in (command, callback, link)] == ["1", "2", "3"]
    assert command == {
        "id": "1", "render_data": {"label": "开做", "visited_label": "已选", "style": 0},
        "action": {"type": 2, "permission": {"type": 2}, "data": "/开做", "enter": True, "reply": True},
    }
    assert callback["render_data"] == {"label": "观察", "visited_label": "观察", "style": 1}
    assert callback["action"] == {"type": 1, "permission": {"type": 2}, "data": "/观察"}
    assert link["action"] == {"type": 0, "permission": {"type": 2}, "data": "https://example.test/v"}
    request = SendRequest(adapter_key="qqbot", channel=Target("group", "group1").channel,
                          segments=[SendSegment(content="选一个" * 20)], parse_mode="markdown",
                          extra={"buttons": [[{"label": "补一句", "data": "/补充", "enter": False}]]})
    assert channel._sender is not None
    assert (await channel._sender.send(request, 50, gateway_online=True)).success
    bodies = [json.loads(req.content) for req in traffic[before + 1:]]
    assert len(bodies) == 2 and "keyboard" not in bodies[0]
    assert bodies[1]["keyboard"]["content"]["rows"] == [{"buttons": [{
        "id": "1", "render_data": {"label": "补一句", "visited_label": "补一句", "style": 1},
        "action": {"type": 2, "permission": {"type": 2}, "data": "/补充", "unsupport_tips": tips.pop(),
                   "enter": False, "reply": True},
    }]}]
    assert json.loads(await channel.send_markdown("group.group1", "不带按钮", buttons=[]))["success"]
    assert "keyboard" not in json.loads(traffic[-1].content)


@pytest.mark.parametrize(("address", "extra", "hint"), [
    ("dm.g.p", {"buttons": _BUTTON_ROWS}, "单聊或群聊"),
    ("group.g", {"keyboard_id": "keyboard", "buttons": _BUTTON_ROWS}, "二选一"),
    ("group.g", {"buttons": [[]]}, "自定义按钮"),
    ("group.g", {"buttons": _BUTTON_ROWS[:1] * 6}, "自定义按钮"),
    ("group.g", {"buttons": [[{"label": "a", "data": "/a"}] * 6]}, "自定义按钮"),
    ("group.g", {"buttons": [[{"label": " ", "data": "/a"}]]}, "自定义按钮"),
    ("group.g", {"buttons": [[{"label": "a", "data": ""}]]}, "自定义按钮"),
    ("group.g", {"buttons": [[{"label": "a", "data": "/a", "kind": "url"}]]}, "自定义按钮"),
    ("group.g", {"buttons": [[{"label": "a", "data": "/a", "text": "a"}]]}, "自定义按钮"),
    ("group.g", {"buttons": [["/a"]]}, "自定义按钮"),
])
async def test_invalid_custom_keyboard_is_rejected_before_any_send(
    bot: BotFixture, address: str, extra: dict[str, Any], hint: str,
) -> None:
    channel, traffic = bot
    request = SendRequest(adapter_key="qqbot", channel=Target.parse(address).channel,
                          segments=[SendSegment(type=SegmentType.IMAGE, file_path="https://example.test/first.png"),
                                    SendSegment(content="选一个")], parse_mode="markdown", extra=extra)
    before = len(traffic)
    assert channel._sender is not None
    with pytest.raises(ValueError, match=hint):
        await channel._sender.send(request, 4000, gateway_online=True)
    assert len(traffic) == before



@pytest.mark.parametrize("address,mode,member,expected", [
    ("group.g", None, "peer", None),
    ("group.g", "markdown", "peer", '<qqbot-at-user id="peer" />'),
    ("group.g", None, "all", '<qqbot-at-everyone />'),
    ("group.g", "markdown", "all", '<qqbot-at-everyone />'),
    ("channel.c", None, "peer", '<qqbot-at-user id="peer" />'),
    ("channel.c", "markdown", "peer", '<qqbot-at-user id="peer" />'),
    ("channel.c", None, "all", '<qqbot-at-everyone />'),
    ("channel.c", "markdown", "all", '<qqbot-at-everyone />'),
    ("c2c.p", None, "peer", None),
    ("c2c.p", "markdown", "all", None),
    ("dm.g.p", None, "peer", None),
    ("dm.g.p", "markdown", "peer", None),
    ("group.g", "markdown", "", None),
    ("group.g", "markdown", 'bad"id', None),
])
async def test_outbound_mentions_follow_target_and_message_type(
    bot: BotFixture, address: str, mode: str | None, member: str, expected: str | None,
) -> None:
    from core.tags import tag_label

    channel, traffic = bot
    target = Target.parse(address)
    content = tag_label("at_uid", member) + " **结果** <原文> & 内容"
    request = SendRequest(adapter_key="qqbot", channel=target.channel,
                          segments=[SendSegment(content=content)], parse_mode=mode)
    before = len(traffic)
    assert channel._sender is not None
    if expected is None:
        with pytest.raises(ValueError):
            await channel._sender.send(request, 4000, gateway_online=True)
        assert len(traffic) == before
        return
    result = await channel._sender.send(request, 4000, gateway_online=True)
    assert result.success and len(traffic) == before + 1
    body = json.loads(traffic[-1].content)
    if mode == "markdown":
        assert body["markdown"]["content"] == expected + " **结果** <原文> & 内容"
    else:
        assert body["content"] == expected + " **结果** &lt;原文&gt; &amp; 内容"
    if target.kind == "group":
        assert body["msg_type"] == (2 if mode == "markdown" else 0)
    else:
        assert "msg_type" not in body


async def test_markdown_mentions_keep_explicit_reply_reference(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, traffic = bot
    monkeypatch.setattr(channel, "on_message", AsyncMock())
    event = group_event()
    event["d"]["message_scene"] = {"ext": ["msg_idx=REFIDX_original="]}
    await channel.dispatch(event)
    await channel.dispatch({**event, "d": {**event["d"], "id": "newer"}})
    before = len(traffic)
    rejected = json.loads(await channel.send_text(
        "group.group1", "[at_uid:member1] 技术分析", reply_to="incoming", parse_mode="text",
    ))
    assert not rejected["success"] and "qqbot_send_markdown" in rejected["error"]
    assert len(traffic) == before
    result = json.loads(await channel.send_markdown(
        "group.group1", "[at_uid:member1] **技术分析**", "keyboard", reply_to_message_id="incoming",
    ))
    assert result["success"]
    assert json.loads(traffic[-1].content) == {
        "msg_type": 2, "markdown": {"content": '<qqbot-at-user id="member1" /> **技术分析**'},
        "keyboard": {"id": "keyboard"}, "msg_id": "incoming", "msg_seq": 1,
        "message_reference": {"message_id": "REFIDX_original="},
    }


@pytest.mark.parametrize(("content", "expected", "markdown"), [
    ("[at_uid:member1] 技术分析 <原文> & 回复", '<qqbot-at-user id="member1" /> 技术分析 &lt;原文&gt; &amp; 回复', True),
    ("回复 [at_uid:one] 和 [at_uid:two]", '回复 <qqbot-at-user id="one" /> 和 <qqbot-at-user id="two" />', True),
    ("[at_uid:all] 提醒", "<qqbot-at-everyone /> 提醒", False),
    ("不提及 <原文>", "不提及 &lt;原文&gt;", False),
])
async def test_plain_group_send_uses_one_supported_body_and_retains_reply(
    bot: BotFixture, content: str, expected: str, markdown: bool,
) -> None:
    channel, traffic = bot
    before = len(traffic)
    receipt = json.loads(await channel.send_text("group.group1", content, reply_to="incoming"))
    assert receipt["success"] and len(traffic) == before + 1
    body = json.loads(traffic[-1].content)
    assert body["msg_id"] == "incoming" and body["msg_seq"] == 1
    assert body["msg_type"] == (2 if markdown else 0)
    assert (body["markdown"] if markdown else body)["content"] == expected


@pytest.mark.parametrize("invalid_part", ["text", "media", "at", "card"])
async def test_invalid_mentions_are_rejected_before_any_send_or_upload(bot: BotFixture, invalid_part: str) -> None:
    channel, traffic = bot
    bad = {"text": SendSegment(content="[at_uid:peer] 后段"),
           "media": SendSegment(type=SegmentType.IMAGE, file_path="https://example.test/p.png",
                                caption="[at_uid:peer] 图片说明"),
           "at": SendSegment(type=SegmentType.AT, at_user_id="peer"),
           "card": SendSegment(content="[at_uid:peer] 卡片说明")}[invalid_part]
    extra = {"card": {"title": "标题", "url": "https://example.test", "pic_url": "https://example.test/p.png"}}
    request = SendRequest(adapter_key="qqbot", channel=Target("group", "g").channel,
                          segments=[SendSegment(type=SegmentType.IMAGE, file_path="https://example.test/first.png"), bad],
                          extra=extra if invalid_part == "card" else {})
    before = len(traffic)
    result = await channel.forward_message(request)
    assert not result.success and not result.message_ids and len(traffic) == before
    assert "不支持" in (result.error or "") or "qqbot_send_markdown" in (result.error or "")


async def test_adjacent_at_segments_share_markdown_body(bot: BotFixture) -> None:
    channel, traffic = bot
    segments = [SendSegment(type=SegmentType.AT, at_user_id="first"), SendSegment(content=" 和 "),
                SendSegment(type=SegmentType.AT, at_user_id="second"), SendSegment(content=" 请看结果。")]
    request = SendRequest(adapter_key="qqbot", channel=Target("group", "g").channel,
                          segments=segments, parse_mode="markdown", reply_to="incoming")
    original = request.model_dump()
    before = len(traffic)
    result = await channel.forward_message(request)
    assert result.success and len(traffic) == before + 1 and request.model_dump() == original
    assert json.loads(traffic[-1].content) == {
        "msg_type": 2, "msg_id": "incoming", "msg_seq": 1,
        "markdown": {"content": '<qqbot-at-user id="first" /> 和 <qqbot-at-user id="second" /> 请看结果。'},
    }


async def test_at_coalescing_preserves_format_and_media_boundaries(bot: BotFixture) -> None:
    channel, traffic = bot
    request = SendRequest(adapter_key="qqbot", channel=Target("group", "g").channel, segments=[
        SendSegment(content="普通文本"),
        SendSegment(type=SegmentType.AT, at_user_id="peer", parse_mode="markdown"),
        SendSegment(content=" **说明**", parse_mode="markdown"),
        SendSegment(type=SegmentType.IMAGE, file_path="https://example.test/p.png"),
        SendSegment(content="独立后文", parse_mode="markdown"),
    ], reply_to="incoming")
    before = len(traffic)
    result = await channel.forward_message(request)
    assert result.success and len(result.message_ids) == 4
    bodies = [json.loads(r.content) for r in traffic[before:] if r.url.path.endswith("/messages")]
    assert [body["msg_type"] for body in bodies] == [0, 2, 7, 2]
    assert [body["msg_seq"] for body in bodies] == [1, 2, 3, 4]
    assert bodies[0]["content"] == "普通文本"
    assert bodies[1]["markdown"]["content"] == '<qqbot-at-user id="peer" /> **说明**'
    assert bodies[3]["markdown"]["content"] == "独立后文"


@pytest.mark.parametrize("mode", [None, "markdown"])
@pytest.mark.parametrize("limit", [50, 64])
async def test_split_encoded_text_preserves_mentions_entities_and_whitespace(
    bot: BotFixture, mode: str | None, limit: int,
) -> None:
    channel, traffic = bot
    content = "前文 " * 19 + "[at_uid:" + "A" * 32 + "]  \n" + "& " * 50
    request = SendRequest(adapter_key="qqbot", channel=Target("channel", "c").channel,
                          segments=[SendSegment(content=content)], parse_mode=mode, reply_to="original")
    before = len(traffic)
    assert channel._sender is not None
    if limit == 50:
        with pytest.raises(ValueError, match="无法完整发送"):
            await channel._sender.send(request, limit, gateway_online=True)
        assert len(traffic) == before
        return
    result = await channel._sender.send(request, limit, gateway_online=True)
    assert result.success
    bodies = [json.loads(r.content) for r in traffic[before:]]
    parts = [body["markdown"]["content"] if mode else body["content"] for body in bodies]
    mention = '<qqbot-at-user id="' + "A" * 32 + '" />'
    assert "".join(parts) == "前文 " * 19 + mention + "  \n" + ("& " if mode else "&amp; ") * 50
    assert all(len(part) <= 64 for part in parts) and sum(mention in part for part in parts) == 1
    assert all(body["msg_id"] == "original" and body["message_reference"] == {"message_id": "original"} for body in bodies)
    if not mode:
        assert all("&" not in part.replace("&amp;", "") for part in parts)


async def test_media_caption_uses_guild_mention_encoding(bot: BotFixture) -> None:
    channel, traffic = bot
    request = SendRequest(adapter_key="qqbot", channel=Target("channel", "c").channel,
                          segments=[SendSegment(type=SegmentType.IMAGE, file_path="https://example.test/p.png",
                                                caption="[at_uid:peer] 图 <说明>")])
    assert channel._sender is not None
    assert (await channel._sender.send(request, 4000, gateway_online=True)).success
    assert json.loads(traffic[-1].content) == {
        "content": '<qqbot-at-user id="peer" /> 图 &lt;说明&gt;', "image": "https://example.test/p.png",
    }


async def test_multipart_upload_stays_in_target_and_omits_credentials(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"
    block = 3 * 1024 * 1024
    content = b"A" * block + b"B" * block
    path.write_bytes(content)
    seen: list[str] = []

    def respond(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "token", "expires_in": 7200})
        seen.append(req.url.path)
        if req.method == "PUT":
            assert req.url.host == "store.test" and "authorization" not in req.headers
            expected = content[:block] if req.url.path == "/p0" else content[block:]
            assert req.content == expected
            return httpx.Response(200)
        data = json.loads(req.content)
        assert req.url.path.startswith("/v2/groups/g/")
        if req.url.path.endswith("upload_prepare"):
            assert (data["file_size"], data["md5"], data["sha1"]) == (
                str(len(content)), hashlib.md5(content).hexdigest(), hashlib.sha1(content).hexdigest())
            return httpx.Response(200, json={"upload_id": "upload", "block_size": str(block), "parts": [
                {"index": i, "presigned_url": "https://store.test/p" + str(i)} for i in (0, 1)
            ]})
        if req.url.path.endswith("upload_part_finish"):
            assert data["upload_id"] == "upload" and data["block_size"] == str(block)
            return httpx.Response(204)
        assert data == {"upload_id": "upload", "file_type": 2, "file_name": "video.mp4", "srv_send_msg": False}
        return httpx.Response(200, json={"file_info": "media"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert await upload_media(QQAPI(http, "123", "secret"), Target("group", "g"), str(path), 2) == "media"
    assert [s.rsplit("/", 1)[-1] for s in seen] == [
        "upload_prepare", "p0", "upload_part_finish", "p1", "upload_part_finish", "files"]


async def test_missing_heartbeat_ack_exits_connection(bot: BotFixture) -> None:
    channel, _ = bot
    gateway = Gateway(channel.api, 123, AsyncMock(), lambda _: None)
    ws = MagicMock(spec=aiohttp.ClientWebSocketResponse)
    frames = iter([{"op": 10, "d": {"heartbeat_interval": 10}},
                   {"op": 0, "s": 5, "t": "READY", "d": {"session_id": "session"}}])

    async def receive(*, timeout: float) -> dict[str, Any]:
        frame = next(frames, None)
        if frame:
            return frame
        await asyncio.sleep(timeout)
        raise TimeoutError

    ws.receive_json.side_effect = receive
    with pytest.raises(TimeoutError, match="心跳未确认"):
        await asyncio.wait_for(gateway._listen(ws), 1)
    assert ws.send_json.await_args.args == ({"op": 1, "d": 5},)


async def test_platform_operations_use_their_own_scene(bot: BotFixture) -> None:
    channel, traffic = bot
    assert json.loads(await channel.open_direct_message("guild", "peer"))["chat_id"] == "dm.virtual.peer"
    assert json.loads(traffic[-1].content) == {"source_guild_id": "guild", "recipient_id": "peer"}
    assert json.loads(await channel.set_member_mute("group.g", "m", "del"))["success"]
    assert traffic[-1].url.path == "/v2/groups/g/restrict_chat_setting"
    assert json.loads(traffic[-1].content) == {"members": [{"op": "del", "member_openid": "m"}]}
    assert await channel.set_message_reaction("channel.sub", "msg", "👍", False)
    assert traffic[-1].url.path == "/channels/sub/messages/msg/reactions/2/128077" and traffic[-1].method == "DELETE"
    before = len(traffic)
    assert "error" in json.loads(await channel.set_member_mute("channel.sub", "m", "add"))
    assert not await channel.set_message_reaction("group.g", "msg")
    assert len(traffic) == before


async def test_same_app_restart_dedup_and_origin_bound_reply(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, traffic = bot
    sink = AsyncMock()
    monkeypatch.setattr(channel, "on_message", sink)
    old, new = group_event(), group_event()
    new["d"]["id"] = "second"
    old["d"]["message_scene"] = {"ext": ["msg_idx=REFIDX_old="]}
    await channel.dispatch(old)
    await channel.dispatch(new)
    target = Target("group", "group1")
    with tool_request(target.scope, message_id="incoming"):
        assert json.loads(await channel.send_text(target.address, "回复第一条"))["success"]
    assert json.loads(traffic[-1].content)["msg_id"] == "incoming"
    await channel.stop()
    await channel.start()
    await channel.dispatch({**old, "id": "retry", "d": {**old["d"], "id": "redelivery"}})
    assert sink.await_count == 2
    assert json.loads(await channel.send_text(target.address, "补充", reply_to="incoming"))["success"]
    assert json.loads(traffic[-1].content)["msg_seq"] == 2
    with tool_request(Target("dm", "virtual", "peer").scope, message_id="incoming"):
        assert json.loads(await channel.send_text(target.address, "跨会话发送"))["success"]
    assert "msg_id" not in json.loads(traffic[-1].content)
    await channel.stop()
    channel._config = QQBotConfig(app_id="other", app_secret="different")
    await channel.start()
    await channel.dispatch(old)
    assert sink.await_count == 3


def test_quoted_element_voice_and_card() -> None:
    payload = group_event("GROUP_MESSAGE_CREATE")
    data = payload["d"]
    data.update(content=" <@bot> 回复", message_type=103, message_scene={"ext": ["ref_msg_idx=REFIDX_ref="]},
                msg_elements=[{"content": "无关", "msg_idx": "other"},
                              {"content": "原文", "msg_idx": "REFIDX_ref=", "author": {"id": "bot", "bot": True}}],
                attachments=[{"url": "http://[invalid"}, {"content_type": "voice", "url": "example.test/a.silk",
                             "voice_wav_url": "https://example.test/a.wav", "asr_refer_text": "你好"}])
    msg = parse_event(payload, "bot", True)
    assert msg and msg.is_to_me and msg.trigger_mind and msg.content == "回复\n语音转写：你好"
    assert (msg.reply_content, msg.reply_to_id) == ("原文", "REFIDX_ref=")
    assert msg.segments[-1].type == SegmentType.VOICE and msg.segments[-1].url.endswith("a.wav")
    data.update(content="", attachments=[], message_type=3, ark_data={"fields": {"title": "名片标题", "desc": "描述"}})
    msg = parse_event(payload, "bot", True)
    assert msg and msg.content == "名片标题 描述" and not msg.reply_to_id


async def test_interaction_confirmation_retry_only(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, _ = bot
    sink, ack = AsyncMock(), AsyncMock(side_effect=[httpx.ReadTimeout("lost"), {}])
    monkeypatch.setattr(channel, "on_message", sink)
    monkeypatch.setattr(channel.api, "request", ack)
    payload = {"t": "INTERACTION_CREATE", "id": "button-event", "d": {
        "type": 12, "id": "click", "chat_type": 2, "user_openid": "U", "data": {"resolved": {"feature_id": "menu"}},
    }}
    with pytest.raises(httpx.ReadTimeout):
        await channel.dispatch(payload)
    await channel.dispatch({**payload, "id": "retry"})
    await channel.dispatch(payload)
    assert sink.await_count == 1 and ack.await_count == 2
    assert "menu" in sink.await_args.args[0].content
    await channel.dispatch({**payload, "id": "clear-notice", "d": {**payload["d"], "id": "clear", "type": 14}})
    assert not sink.await_args.args[0].trigger_mind and ack.await_count == 2


async def test_official_envelope_and_unconfirmed_media_receipt(bot: BotFixture,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    channel, _ = bot
    response = httpx.Response(200, json={"err_code": 40034005, "message": "expired", "trace_id": "qq-trace"})
    with pytest.raises(QQAPIError, match="40034005.*qq-trace"):
        channel.api._result(response)
    send = AsyncMock(side_effect=[{"file_info": "ok"}, httpx.ReadTimeout("lost")])
    monkeypatch.setattr(channel.api, "request", send)
    result = json.loads(await channel.send_photo("group.g", "https://example.test/media.png"))
    assert result["outcome"] == "unknown" and not result["success"] and not result["retryable"]
    assert send.await_count == 2
    with pytest.raises(RuntimeError, match="审核.*304023.*audit"):
        channel.api._result(httpx.Response(202, json={"err_code": 304023, "data": {"message_audit": {"audit_id": "audit"}}}))


async def test_guild_quote_and_own_message_reference(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, _ = bot
    sink = AsyncMock()
    api = AsyncMock(side_effect=[{"message": {"author": {"id": "bot"}, "content": "旧文本"}},
                                 {"id": "out", "ext_info": {"ref_idx": "REFIDX_sent="}}, {"id": "followup"}])
    monkeypatch.setattr(channel, "on_message", sink)
    monkeypatch.setattr(channel.api, "request", api)
    await channel.dispatch({"t": "MESSAGE_CREATE", "d": {"id": "m", "channel_id": "sub", "content": "引用",
                           "author": {"id": "P"}, "message_reference": {"message_id": "old"}}})
    msg = sink.await_args.args[0]
    assert msg.is_to_me and msg.trigger_mind and msg.reply_content == "旧文本"
    await channel.dispatch(group_event())
    assert json.loads(await channel.send_text("group.group1", "首条"))["message_id"] == "out"
    assert json.loads(await channel.send_text("group.group1", "引用自己的回复", reply_to="out"))["success"]
    fields = api.await_args.kwargs["json"]
    assert fields["msg_id"] == "incoming" and fields["message_reference"] == {"message_id": "REFIDX_sent="}


@pytest.mark.parametrize("bad_plan", [False, True])
async def test_part_validation_and_safe_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_plan: bool) -> None:
    from channels.qqbot import media
    from core.path import ConfigPaths, upload_url_for
    monkeypatch.setattr(media, "_DIRECT_LIMIT", 2)
    monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", str(tmp_path))
    (tmp_path / "file").mkdir()
    (tmp_path / "file" / "样本.bin").write_bytes(b"abcd")
    puts: list[bytes] = []
    confirms: list[int] = []
    merges: list[dict[str, Any]] = []

    def respond(req: httpx.Request) -> httpx.Response:
        if "getAppAccessToken" in req.url.path:
            return httpx.Response(200, json={"access_token": "T", "expires_in": 7200})
        if req.method == "PUT":
            assert "Authorization" not in req.headers
            puts.append(req.content)
            return httpx.Response(503 if len(puts) == 1 else 200)
        if req.url.path.endswith("upload_prepare"):
            return httpx.Response(200, json={"upload_id": "plan", "block_size": "2", "upload_config": {"retry_delay": 0},
                "parts": [{"index": i, "presigned_url": "https://store.test/p"} for i in ([0, 0] if bad_plan else [0, 1])]})
        if req.url.path.endswith("upload_part_finish"):
            confirms.append(json.loads(req.content)["part_index"])
            return httpx.Response(200, json={"err_code": 40093001} if len(confirms) == 1 else {})
        merges.append(json.loads(req.content))
        return httpx.Response(200, json={"file_info": "ready"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        upload = upload_media(QQAPI(http, "app", "secret"), Target("group", "g"), upload_url_for("file", "样本.bin"), 4)
        if bad_plan:
            with pytest.raises(RuntimeError, match="序号"):
                await upload
            assert puts == confirms == merges == []
        else:
            assert await upload == "ready"
            assert puts == [b"ab", b"ab", b"cd"] and confirms == [0, 0, 1]
            assert len(merges) == 1 and merges[0]["srv_send_msg"] is False


async def test_markdown_material_and_card(bot: BotFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image
    channel, traffic = bot
    path = tmp_path / "cover.png"
    Image.new("RGB", (2, 2)).save(path)
    raw = path.read_bytes()
    md5 = hashlib.md5(raw).hexdigest()
    etag = md5
    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT":
            assert req.headers["Content-Type"] == "image/png" and "Authorization" not in req.headers
            assert req.content == raw
            return httpx.Response(200, headers={"ETag": f'"{etag}"'})
        if req.url.path.endswith("/prepare"):
            assert json.loads(req.content)["file_size"] == len(raw)
            return httpx.Response(200, json={"upload_id": "task", "presigned_url": "https://store.test/p"})
        assert req.url.path.endswith("/complete") and json.loads(req.content) == {"upload_id": "task", "md5": md5}
        return httpx.Response(200, json={"image_id": "I", "url": "qqbot-media://image/v1/token", "ttl": 3600})

    assert json.loads(await channel.send_card("c2c.P", "标题", "描述", "https://example.test", "https://example.test/i"))["success"]
    card = json.loads(traffic[-1].content)
    assert card["msg_type"] == 8 and card["card"]["content"]["description"] == "描述"
    assert not json.loads(await channel.send_card("channel.sub", "标题", "描述", "https://a.test", "https://b.test"))["success"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with monkeypatch.context() as patch:
            patch.setattr(channel.api, "http", http)
            material = json.loads(await channel.upload_markdown_material(path.as_uri()))
            assert material["url"] == "qqbot-media://image/v1/token" and material["image_id"] == "I"
            etag = "incorrect"
            assert "error" in json.loads(await channel.upload_markdown_material(str(path)))


async def test_navigation_pins_and_join_approval(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, _ = bot
    array = AsyncMock(side_effect=[[{"id": "g"}], [{"id": "c", "name": "chat", "type": 0}]])
    api = AsyncMock(side_effect=[{}, {"list": [], "next_cursor": ""}, {}])
    monkeypatch.setattr(channel.api, "get_list", array)
    monkeypatch.setattr(channel.api, "request", api)
    assert json.loads(await channel.list_guilds(limit=1))["next_after"] == "g"
    assert json.loads(await channel.list_subchannels("g"))["channels"][0]["chat_id"] == "channel.c"
    assert json.loads(await channel.pin_message("channel.c", "M"))["success"]
    assert api.await_args.args == ("PUT", "/channels/c/pins/M")
    assert "error" in json.loads(await channel.unpin_message("channel.c", "all"))
    assert json.loads(await channel.list_join_requests("group.g", "page"))["list"] == []
    assert json.loads(await channel.review_join_request("group.g", "U", "J", "decline", "原因"))["success"]
    assert api.await_args.args == ("POST", "/v2/groups/g/approval_join_request/U")
    assert api.await_args.kwargs["json"] == {"op": "decline", "join_request_id": "J", "reject_reason": "原因"}


def test_history_share_without_element_index_and_notifications() -> None:
    p = group_event("GROUP_MESSAGE_CREATE")
    p["d"].update(content=" ", attachments=[], message_type=103, msg_elements=[{"content": "分享的聊天记录"}],
                  message_scene={"ext": ["ref_msg_idx=TMP_history"]})
    message = parse_event(p, "bot", True)
    assert message and "分享的聊天记录" in message.content and not message.reply_to_id
    notice = parse_event({"t": "CHANNEL_UPDATE", "id": "notice", "d": {"id": "c", "name": "大厅"}}, "bot", True)
    assert notice and notice.channel.channel_id == "notification" and not notice.trigger_mind
    subscribe = parse_event({"t": "SUBSCRIBE_MESSAGE_STATUS", "d": {"openid": "u", "result": [
        {"template_id": 12, "op": 1, "subscribe_id": "private-auth-id"}]}}, "bot", True)
    assert subscribe and subscribe.channel.channel_id == "c2c.u" and "private-auth-id" not in subscribe.content


def test_capacity_does_not_admit_a_duplicate_as_a_new_event() -> None:
    from agent.channel.dedup import MessageDedup
    cache = MessageDedup(ttl_seconds=60, max_size=2)
    assert not cache.is_duplicate("old") and not cache.is_duplicate("new")
    assert cache.is_duplicate("old")
    cache.discard("old")
    assert not cache.is_duplicate("old")


async def test_get_retry_is_bounded_and_does_not_repeat_writes() -> None:
    calls: list[str] = []
    def respond(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "T", "expires_in": 7200})
        calls.append(req.method)
        if len(calls) == 2:
            return httpx.Response(200, json=[{"id": "guild"}])
        return httpx.Response(200, json={"err_code": 11252, "trace_id": "trace"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        api = QQAPI(http, "A", "secret")
        assert await api.get_list("/users/@me/guilds") == [{"id": "guild"}]
        with pytest.raises(QQAPIError, match="11252.*trace"):
            await api.request("POST", "/messages", json={"content": "once"})
        with pytest.raises(QQAPIError):
            await api.request("GET", "/guilds/g")
        assert calls == ["GET", "GET", "POST", "GET", "GET"]


async def test_group_member_and_bot_permissions(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, _ = bot
    api = AsyncMock(side_effect=[{"member_role": "admin", "username": "管理员"}, {"allow_proactive_msg": False},
                                 {"guild_id": "guild", "name": "子频道"}, {"user": {"id": "u"}, "nick": "成员"}])
    monkeypatch.setattr(channel.api, "request", api)
    assert json.loads(await channel.get_member_info("group.G", "u"))["role"] == "admin"
    assert json.loads(await channel.get_group_bot_state("group.G"))["allow_proactive_msg"] is False
    assert (await channel.get_user_info("u", "channel.C")).user_name == "成员"
    assert [c.args[1] for c in api.await_args_list] == [
        "/v2/groups/G/members/u", "/v2/groups/G/bot_state", "/channels/C", "/guilds/guild/members/u"]


async def test_partial_delivery_stops_at_uncertain_segment(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, _ = bot
    api = AsyncMock(side_effect=[{"id": "confirmed"}, httpx.ReadTimeout("lost")])
    monkeypatch.setattr(channel.api, "request", api)
    target = Target("c2c", "U")
    result = await channel.forward_message(SendRequest(adapter_key="qqbot", channel=target.channel,
        segments=[SendSegment(content=c) for c in ("一", "二", "三")]))
    assert result.outcome == "partial" and result.part_outcome == "unknown" and result.retryable is False
    assert result.confirmed_content == "一" and result.message_ids == ["confirmed"] and api.await_count == 2
    with tool_request(target.scope, message_id="trigger"):
        api.side_effect = [{"id": "reply"}]
        assert json.loads(await channel.send_text(target.address, "引用", reply_to="REFIDX_other="))["success"]
    data = api.await_args.kwargs["json"]
    assert data["msg_id"] == "trigger" and data["message_reference"]["message_id"] == "REFIDX_other="


async def test_proactive_denial_preserves_sent_text_and_leaves_the_choice_to_the_caller(
    bot: BotFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.channel import output_tools
    from agent.context.providers import collect_provider_messages
    from core.context_provider import ContextProviderRegistry

    channel, _ = bot
    channel.config.message_max_length = 50
    target, other = Target("group", "a"), Target("group", "b")
    denied = QQAPIError(403, "40034105", "T", "proactive disabled")
    api = AsyncMock(side_effect=[{"id": "first"}, denied, {"id": "reply"}, {"id": "other"}, {"id": "restored"}])
    monkeypatch.setattr(channel.api, "request", api)
    monkeypatch.setattr(output_tools, "_validate_channel", lambda _: (channel, None))
    monkeypatch.setattr(output_tools, "guard_empty_conversation", AsyncMock(return_value=""))
    monkeypatch.setattr(output_tools, "guard_outbound", lambda *_: "")
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(output_tools, "_record_sent_reply", save)
    provider = channel.proactive.provider_name
    monkeypatch.setattr(ContextProviderRegistry, "_providers", {provider: ContextProviderRegistry._providers[provider]})
    with tool_request(other.scope, message_id="from-b"):
        prefix = "首" * 45 + "&"
        result = json.loads(await output_tools.send_text_to_channel("qqbot", target.scope, prefix + "后" * 95))
        assert result["outcome"] == "partial" and result["part_outcome"] == "failed"
        assert (result["parts_completed"], result["parts_total"], result["message_ids"]) == (1, 3, ["first"])
        assert result["code"] == "40034105" and result["retryable"] is False
        assert "避免整条重发" in result["hint"] and "reply_to_message_id" in result["hint"]
        assert "confirmed_content" not in result and save.await_count == 1 and save.await_args.args[1] == prefix
        assert api.await_count == 2 and all("msg_id" not in c.kwargs["json"] for c in api.await_args_list)
        assert json.loads(await channel.send_text(target.address, "答复", reply_to="a-origin"))["success"]
        assert api.await_args.kwargs["json"]["msg_id"] == "a-origin"
        facts = await collect_provider_messages(None, target.scope)
        assert len(facts) == 1 and facts[0]["_layer"] == "provider" and "主动消息" in facts[0]["content"]
        assert await collect_provider_messages(None, other.scope) == []
        assert "近期已拒绝" in channel.reply_policy.cross_guidance(target.scope)
        assert "近期已拒绝" not in channel.reply_policy.cross_guidance(other.scope)
        channel.config.context_inject = False
        assert await collect_provider_messages(None, target.scope) == []
        assert "近期已拒绝" not in channel.reply_policy.cross_guidance(target.scope)
        channel.config.context_inject = True
    with tool_request(target.scope, message_id="from-a"):
        assert json.loads(await channel.send_text(other.address, "独立群"))["success"]
        assert "msg_id" not in api.await_args.kwargs["json"] and await channel.proactive.provide(target.scope)
    with tool_request(other.scope, message_id="from-b"):
        assert json.loads(await channel.send_text(target.address, "主动补充"))["success"]
        assert "msg_id" not in api.await_args.kwargs["json"]
        assert await collect_provider_messages(None, target.scope) == []


async def test_proactive_facts_follow_valid_events_queries_and_account_lifetime(
    bot: BotFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.context_provider import ContextProviderRegistry

    channel, _ = bot
    target = Target("group", "a")
    sink = AsyncMock(side_effect=[RuntimeError("unavailable"), None, None])
    monkeypatch.setattr(channel, "on_message", sink)
    event = {"id": "denied", "t": "GROUP_MSG_REJECT", "d": {"group_openid": "a", "op_member_openid": "member"}}
    with pytest.raises(RuntimeError, match="unavailable"):
        await channel.dispatch(event)
    assert await channel.proactive.provide(target.scope) is None
    await channel.dispatch(event)
    assert await channel.proactive.provide(target.scope)
    query = AsyncMock(side_effect=[{"allow_proactive_msg": "false"}, {"allow_proactive_msg": True},
                                  {"allow_proactive_msg": False}])
    monkeypatch.setattr(channel.api, "request", query)
    for blocked in (True, False, True):
        await channel.get_group_bot_state(target.address)
        assert bool(await channel.proactive.provide(target.scope)) is blocked
    await channel.dispatch({**event, "id": "allowed", "t": "GROUP_MSG_RECEIVE"})
    await channel.dispatch(event)
    assert await channel.proactive.provide(target.scope) is None
    channel.proactive.observe(target, False, time.monotonic())
    await channel.stop()
    assert channel.proactive.provider_name not in {m.name for m in ContextProviderRegistry.get_all()}
    await channel.start()
    assert await channel.proactive.provide(target.scope)
    await channel.stop()
    channel._config = QQBotConfig(app_id="456", app_secret="test")
    await channel.start()
    assert await channel.proactive.provide(target.scope) is None


async def test_proactive_facts_ignore_unrelated_errors_and_stale_observations(
    bot: BotFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel, _ = bot
    group = Target("group", "a")
    error = QQAPIError(403, "40034105", "", "")
    api = AsyncMock(side_effect=[error, error, QQAPIError(403, "other", "", ""),
                                 QQAPIError(403, "40034105", "", "", auth=True), error])
    monkeypatch.setattr(channel.api, "request", api)
    await channel.send_photo(group.address, "https://example.test/photo")
    await channel.send_text(group.address, "被动", reply_to="incoming")
    await channel.send_text(group.address, "无关拒绝")
    await channel.send_text(group.address, "鉴权失败")
    assert await channel.proactive.provide(group.scope) is None
    denied = json.loads(await channel.send_text(group.address, "主动"))
    assert not denied["success"] and not denied["retryable"] and denied["code"] == "40034105"
    assert "qqbot_get_group_bot_state" in denied["hint"] and await channel.proactive.provide(group.scope)
    now = time.monotonic()
    channel.proactive.observe(group, True, now)
    channel.proactive.observe(group, False, now - 1)
    assert await channel.proactive.provide(group.scope) is None
    peer = Target("c2c", "a")
    channel.proactive.event("C2C_MSG_REJECT", peer.address, now)
    notice = await channel.proactive.provide(peer.scope)
    assert notice and "get_group_bot_state" not in str(notice.content)
    monkeypatch.setattr("channels.qqbot.proactive.monotonic", lambda: now + 601)
    assert await channel.proactive.provide(peer.scope) is None


async def test_inline_media_and_guild_multipart(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image
    channel, traffic = bot
    with io.BytesIO() as stream:
        Image.new("RGB", (2, 2)).save(stream, format="PNG")
        encoded = base64.b64encode(stream.getvalue()).decode("ascii")
    assert json.loads(await channel.send_photo("group.g", "data:image/png;base64," + encoded))["success"]
    uploaded = json.loads(traffic[-2].content)
    assert uploaded["file_data"] == encoded and uploaded["file_name"] == "media.png"
    bad = json.loads(await channel.send_photo("group.g", "base64://invalid!"))
    assert not bad["success"] and "invalid!" not in bad["error"]
    before = len(traffic)
    assert not json.loads(await channel.send_photo("channel.sub", "base64://" + encoded))["success"]
    assert len(traffic) == before
    gateway = MagicMock(spec=Gateway)
    gateway.online = True
    monkeypatch.setattr(channel, "_gateway", gateway)
    assert json.loads(await channel.send_photo("channel.sub", "base64://" + encoded, reply_to="old"))["success"]
    req = traffic[-1]
    assert req.url.path == "/channels/sub/messages" and "multipart/form-data" in req.headers["content-type"]
    assert b'name="file_image"' in req.content and b'Content-Type: application/json' in req.content
    assert b'{"message_reference": {"message_id": "old"}}' in req.content


@pytest.mark.parametrize("pause_after_numbering", [False, True])
async def test_concurrent_replies_keep_submission_order_per_anchor(
    bot: BotFixture, monkeypatch: pytest.MonkeyPatch, pause_after_numbering: bool,
) -> None:
    channel, traffic = bot
    channel._replies.remember("group.group1", "incoming", time.time(), "REFIDX_incoming")
    prepare = channel._replies.prepare
    entered, resume = asyncio.Event(), asyncio.Event()
    overlapping: list[str] = []

    async def delayed(*args: Any, **kwargs: Any) -> None:
        first = not entered.is_set()
        if not first and not resume.is_set():
            overlapping.append(args[2].anchor)
        if first and not pause_after_numbering:
            entered.set()
            await resume.wait()
        await prepare(*args, **kwargs)
        if first and pause_after_numbering:
            entered.set()
            await resume.wait()

    monkeypatch.setattr(channel._replies, "prepare", delayed)
    first = asyncio.create_task(channel.send_text("group.group1", "first", reply_to="incoming"))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(channel.send_text("group.group1", "second"))
    try:
        other = await asyncio.wait_for(channel.send_text("group.group1", "other", reply_to="other"), 3)
        assert json.loads(other)["success"]
    finally:
        resume.set()
        results = await asyncio.gather(first, second)
    assert overlapping == ["other"]
    assert all(json.loads(result)["success"] for result in results)
    sent = [json.loads(r.content) for r in traffic if r.url.path.endswith("/messages")]
    batch = [part for part in sent if part["msg_id"] == "incoming"]
    assert [(part["content"], part["msg_seq"]) for part in batch] == [("first", 1), ("second", 2)]
    assert batch[0]["message_reference"] == {"message_id": "REFIDX_incoming"}
    assert "message_reference" not in batch[1]


async def test_reply_numbers_survive_new_channel_and_reuse_only_one_submission(bot: BotFixture) -> None:
    channel, traffic = bot
    target = Target("group", "group1")
    request = SendRequest(adapter_key="qqbot", channel=target.channel, reply_to="incoming",
                          segments=[SendSegment(content="first"), SendSegment(content="second")])
    assert (await channel.forward_message(request)).success
    restored = SendRequest.model_validate_json(request.model_dump_json())
    await channel.stop()
    replacement = adapter.QQBotChannel()
    replacement._config = QQBotConfig(app_id="123", app_secret="test")
    await replacement.start()
    try:
        assert (await replacement.forward_message(restored)).success
        assert json.loads(await replacement.send_text(target.address, "second", reply_to="incoming"))["success"]
        restored.segments[0].content = "changed"
        before = len(traffic)
        rejected = await replacement.forward_message(restored)
        assert not rejected.success and "投递标识" in (rejected.error or "") and len(traffic) == before
        sent = [json.loads(r.content) for r in traffic if r.url.path.endswith("/messages")]
        assert [item["msg_seq"] for item in sent] == [1, 2, 1, 2, 3]
    finally:
        await replacement.stop()


async def test_atomic_qq_sequence_ranges_are_scoped_and_expire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from channels.qqbot import sequences

    now = time.time()
    monkeypatch.setattr(sequences, "channel_data_dir", lambda _: str(tmp_path))
    monkeypatch.setattr(sequences.time, "time", lambda: now)
    parts = [("text", "", [{"content": "first private text"}, {"content": "other private text"}])]

    async def reserve(submission: str, app: str = "one", chat: str = "group.a", mid: str = "msg") -> int:
        return await asyncio.to_thread(sequences.reserve_sequences, app, chat, mid, submission, parts)

    starts = await asyncio.gather(*(reserve(f"op-{i}") for i in range(12)))
    assert sorted(starts) == list(range(1, 25, 2))
    assert await reserve("op-7") == starts[7]
    assert await reserve("op-7", app="two") == await reserve("op-7", chat="c2c.a") == 1
    assert await reserve("op-7", mid="other") == 1
    assert b"private text" not in (tmp_path / "sequences.sqlite3").read_bytes()
    now += sequences.PASSIVE_WINDOW + 2
    assert await reserve("next") == 1


async def test_sequence_store_failure_stops_before_http(bot: BotFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    channel, traffic = bot
    before = len(traffic)
    monkeypatch.setattr("channels.qqbot.send.reserve_sequences", MagicMock(side_effect=OSError("存储不可用")))
    result = json.loads(await channel.send_text("group.group1", "消息", reply_to="incoming"))
    assert not result["success"] and len(traffic) == before


async def test_sequence_contention_stops_before_http_and_releases_the_writer(
    bot: BotFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from channels.qqbot import sequences

    channel, traffic = bot
    before = len(traffic)
    with monkeypatch.context() as overrides:
        overrides.setattr(sequences, "_WRITE_TIMEOUT", 0.05)
        with closing(sqlite3.connect(tmp_path / "sequences.sqlite3")) as other:
            other.execute("BEGIN IMMEDIATE")
            blocked = await channel.send_text("group.group1", "消息", reply_to="incoming")
            assert not json.loads(blocked)["success"]
        assert not sequences._writer.locked()
        with sequences._writer:
            queued = await channel.send_text("group.group1", "消息", reply_to="incoming")
            assert not json.loads(queued)["success"]
        assert len(traffic) == before

    result = await channel.send_text("group.group1", "消息", reply_to="incoming")
    assert json.loads(result)["success"]
    sent = [json.loads(r.content) for r in traffic[before:] if r.url.path.endswith("/messages")]
    assert [part["msg_seq"] for part in sent] == [1]
