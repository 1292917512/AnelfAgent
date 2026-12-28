"""Slack 官方聊天接口和事件接入。

模型通过标准入站获得消息、线程和附件，是否唤醒沿用本地提及策略。
只有消息和实际唤醒的回合占用 token，事件确认独立于推理。
线程与平台身份进入动态会话，稳定前缀保持不变。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import httpx
from fastapi import APIRouter, HTTPException, Request
from starlette.responses import JSONResponse

from agent.channel import get_proxy_url
from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import ChannelStatus, _err, _ok
from agent.channel.manager import get_channel_manager
from agent.channel.schemas import (
    AdapterMessage,
    ChannelInfo,
    ChannelType,
    ChannelUser,
    HealthStatus,
    MessageSegment,
    SendRequest,
    SendResponse,
)
from agent.channel.tool_bridge import channel_tool
from channels._shared.attachments import download
from channels._shared.incoming import incoming, media_kind
from channels._shared.messaging import Part, parts
from channels._shared.service_channel import ServiceChannel, body_bytes
from core.http_endpoints import self_authenticated
from core.log import log

from .config import SlackConfig

_TS = re.compile(r"[0-9]{1,16}\.[0-9]{6}")
_USER = re.compile(r"[UW][A-Z0-9]+")
_ROOM = re.compile(r"[CGD][A-Z0-9]+")


def _mention(uid: str) -> str:
    if not _USER.fullmatch(uid):
        raise ValueError("Slack 提及需要当前工作区的用户 ID")
    return f"<@{uid}>"


def _slack_file(url: str) -> bool:
    address = urlsplit(url)
    return (
        address.scheme == "https"
        and address.hostname == "files.slack.com"
        and not address.username
        and not address.password
        and address.port in (None, 443)
    )


class SlackChannel(ServiceChannel[SlackConfig]):
    channel_id, display_name, display_order = "slack", "Slack", 25
    metadata = ChannelMetadata(
        name="Slack", description="工作区私聊、频道、线程与文件", homepage="https://docs.slack.dev/"
    )
    capabilities = {
        Cap.SEND_TEXT,
        Cap.SEND_FILE,
        Cap.SEND_PHOTO,
        Cap.SEND_AUDIO,
        Cap.SEND_VIDEO,
        Cap.EDIT_MESSAGE,
        Cap.DELETE_MESSAGE,
        Cap.MESSAGE_REACTION,
        Cap.REPLY_TO,
    }
    _Configs = SlackConfig
    file_limit = 100 * 1024 * 1024
    reconnect_fields = ("bot_token", "mode", "signing_secret", "app_token", "proxy_mode")

    def __init__(self) -> None:
        self._team = ""
        self._socket: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        super().__init__()

    async def _api(self, method: str, data: dict[str, Any], *, token: str = "") -> dict[str, Any]:
        headers = {"Authorization": "Bearer " + (token or self.config.bot_token)}
        for attempt in range(2):
            url = "https://slack.com/api/" + method
            if method in ("conversations.info", "files.info"):
                reply = await self.http.get(url, params=data, headers=headers)
            elif method == "files.getUploadURLExternal":
                reply = await self.http.post(url, data=data, headers=headers)
            else:
                reply = await self.http.post(url, json=data, headers=headers)
            if reply.status_code == 429 and attempt == 0:
                delay = int(reply.headers.get("Retry-After", "1"))
                if 0 <= delay <= 30:
                    await asyncio.sleep(delay)
                    continue
            reply.raise_for_status()
            body = reply.json()
            if not isinstance(body, dict) or not body.get("ok"):
                raise ValueError(
                    f"Slack {method}: {body.get('error') if isinstance(body, dict) else 'invalid_response'}"
                )
            return body
        raise RuntimeError("Slack 限流")

    async def identify(self) -> ChannelUser:
        cfg = self.config
        if not cfg.bot_token or not (cfg.signing_secret if cfg.mode == "webhook" else cfg.app_token):
            raise ValueError("请填写 Slack Bot Token 和当前接入模式的凭据")
        identity = await self._api("auth.test", {})
        self._team = str(identity["team_id"])
        return ChannelUser(
            platform="slack", user_id=str(identity["user_id"]), user_name=identity.get("user", ""), is_bot=True
        )

    def account_key(self, user: ChannelUser) -> str:
        return self._team + "/" + user.user_id

    async def connect_events(self) -> None:
        if self.config.mode == "socket":
            self._ready.clear()
            self._socket = asyncio.create_task(self._socket_loop(), name="slack-socket")
            async with asyncio.timeout(30):
                await self._ready.wait()

    async def disconnect_events(self) -> None:
        if self._socket:
            self._socket.cancel()
            await asyncio.gather(self._socket, return_exceptions=True)
            self._socket = None
        self._ready.clear()

    async def _socket_loop(self) -> None:
        delay = 1
        async with aiohttp.ClientSession(trust_env=False) as session:
            while True:
                try:
                    url = (await self._api("apps.connections.open", {}, token=self.config.app_token))["url"]
                    if urlsplit(url).scheme != "wss":
                        raise ValueError("Slack Socket Mode URL 无效")
                    async with session.ws_connect(
                        url, heartbeat=25, proxy=get_proxy_url(url, self.config.proxy_mode)
                    ) as ws:
                        async for frame in ws:
                            if frame.type != aiohttp.WSMsgType.TEXT:
                                continue
                            packet = frame.json()
                            if packet.get("type") == "hello":
                                self._ready.set()
                                if self._status != ChannelStatus.ERROR:
                                    self._status = ChannelStatus.RUNNING
                                delay = 1
                            elif packet.get("type") == "disconnect":
                                break
                            elif packet.get("envelope_id"):
                                if packet.get("type") == "events_api":
                                    await self.event(packet["payload"])
                                await ws.send_json({"envelope_id": packet["envelope_id"]})
                except Exception as exc:
                    log(f"Slack Socket Mode 重连: {type(exc).__name__}", "WARNING", tag="通道")
                self._ready.clear()
                if self._status != ChannelStatus.ERROR:
                    self._status = ChannelStatus.RECONNECTING
                await asyncio.sleep(delay)
                delay = min(30, delay * 2)

    def qualify_target(self, target_id: str) -> str:
        """历史与路由携带工作区和 Bot。旧工作区的地址不能作为当前工作区的裸 ID 发送。"""
        account = self.account_key(self._self) if self._team and self._self else ""
        prefix, separator, _ = target_id.rpartition("/")
        if separator:
            if not account or prefix != account:
                raise ValueError("Slack 目标不属于当前工作区或机器人")
            return target_id
        return f"{account}/{target_id}" if account else target_id

    def _native_id(self, target_id: str) -> str:
        return self.qualify_target(target_id).rpartition("/")[2]

    def is_known_group(self, target_id: str) -> bool:
        return self._native_id(target_id).startswith(("C", "G"))

    def _allowed(self, target: str) -> bool:
        if _USER.fullmatch(target) or target.startswith("D"):
            return self.config.allow_dms
        rooms = {v.strip() for v in self.config.allowed_channels.split(",") if v.strip()}
        return bool(_ROOM.fullmatch(target)) and (not rooms or target in rooms)

    async def event(self, payload: dict[str, Any]) -> None:
        if payload.get("type") != "event_callback" or payload.get("team_id") != self._team:
            return
        evt = payload.get("event") or {}
        if evt.get("type") not in ("message", "app_mention") or evt.get("subtype") not in (
            None,
            "file_share",
            "me_message",
            "thread_broadcast",
        ):
            return
        user, room, ts = str(evt.get("user") or ""), str(evt.get("channel") or ""), str(evt.get("ts") or "")
        bot = await self.get_self_info()
        if (
            not _USER.fullmatch(user)
            or not _ROOM.fullmatch(room)
            or not _TS.fullmatch(ts)
            or evt.get("bot_id")
            or user == bot.user_id
        ):
            return
        group = not room.startswith("D")
        address = room if group else user
        if not self._allowed(address):
            return
        text = str(evt.get("text") or "")
        media = [
            MessageSegment(
                type=media_kind(item.get("mimetype", "")),
                mime_type=item.get("mimetype", ""),
                file_id=str(item["id"]),
                file_name=item.get("name", "") or "attachment",
                file_size=int(item.get("size") or 0),
                url=str(item.get("url_private_download") or item.get("url_private") or ""),
            )
            for item in evt.get("files", [])
            if isinstance(item, dict) and item.get("id")
        ]
        if not text and not media:
            return
        root = str(evt.get("thread_ts") or "")
        mentioned = evt.get("type") == "app_mention" or f"<@{bot.user_id}>" in text
        reply_to_bot = evt.get("parent_user_id") == bot.user_id
        msg = incoming(
            "slack",
            room=address,
            user=user,
            mid=ts,
            text=text,
            group=group,
            media=media,
            mentioned=mentioned or reply_to_bot,
            require_mention=self.config.require_mention,
            percent=self.config.unmentioned_trigger_percent,
            session="thread:" + root if root and root != ts else "",
            reply=root if root != ts else "",
            timestamp=float(ts),
        )
        if group:
            msg.addressed_by = "mention" if mentioned else "reply" if reply_to_bot else "thread" if msg.session_id else ""
        await self.accept(msg, room + "/" + ts)

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        for seg in msg.segments:
            if not seg.file_id:
                continue
            try:
                if not seg.url:
                    info = (await self._api("files.info", {"file": seg.file_id}))["file"]
                    seg.url = info.get("url_private_download") or info.get("url_private", "")
                if seg.url and _slack_file(seg.url) and seg.file_size <= 20 * 1024 * 1024:
                    seg.file_path = await download(
                        self.http,
                        seg.url,
                        channel="slack",
                        name=seg.file_name,
                        headers={"Authorization": "Bearer " + self.config.bot_token},
                    )
            except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
                log(f"Slack 附件保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
            seg.url = ""
        await self.on_message(msg)

    async def _room(self, address: str) -> str:
        address = self._native_id(address)
        if not self._allowed(address):
            raise ValueError("Slack 会话不可用")
        if _USER.fullmatch(address):
            return str((await self._api("conversations.open", {"users": address}))["channel"]["id"])
        return address

    def plan(self, request: SendRequest) -> list[Part]:
        if self.is_known_group(request.channel.channel_id) != (request.channel.channel_type == ChannelType.GROUP):
            raise ValueError("Slack 目标和会话类型不一致")
        return parts(request, self.text_limit, self.file_limit, markdown=True,
                     mention=lambda uid: _mention(self._native_id(uid)))

    async def post(self, request: SendRequest, part: Part) -> SendResponse:
        address = request.channel.channel_id
        room = await self._room(address)
        session = str(request.extra.get("session_id") or "")
        root = session.removeprefix("thread:") if session.startswith("thread:") else request.reply_to or ""
        if (
            (session and session != address and not session.startswith("thread:"))
            or (root and not _TS.fullmatch(root))
            or request.thread_id is not None
        ):
            raise ValueError("无效的 Slack 线程引用")
        dest = {"thread_ts": root} if root else {}
        if part.file is None:
            body = await self._api(
                "chat.postMessage",
                {"channel": room, "text": part.text, "unfurl_links": False, "unfurl_media": False, **dest},
            )
            return SendResponse(success=True, message_id=str(body["ts"]), submitted_reply_to=root or None)
        grant = await self._api(
            "files.getUploadURLExternal", {"filename": part.file.name, "length": part.file.stat().st_size}
        )
        if not _slack_file(grant["upload_url"]):
            raise ValueError("Slack 文件上传地址无效")
        with part.file.open("rb") as fp:
            upload = await self.http.post(
                grant["upload_url"], files={"file": (part.file.name, fp, part.mime or "application/octet-stream")}
            )
        upload.raise_for_status()
        result = await self._api(
            "files.completeUploadExternal",
            {
                "files": [{"id": grant["file_id"], "title": part.file.name}],
                "channel_id": room,
                "initial_comment": part.text,
                **dest,
            },
        )
        return SendResponse(success=True, message_id=str(result["files"][0]["id"]), submitted_reply_to=root or None)

    @channel_tool()
    async def edit_message(self, chat_id: str, message_id: str, text: str) -> str:
        """编辑机器人已发文本。"""
        try:
            result = await self._api(
                "chat.update", {"channel": await self._room(chat_id), "ts": message_id, "text": text}
            )
            return _ok({"message_id": result["ts"]})
        except Exception as exc:
            return _err(str(exc))

    @channel_tool(sensitive=True)
    async def delete_message(self, chat_id: str, message_id: str) -> str:
        """删除机器人已发消息。"""
        try:
            result = await self._api("chat.delete", {"channel": await self._room(chat_id), "ts": message_id})
            return _ok({"message_id": result["ts"]})
        except Exception as exc:
            return _err(str(exc))

    async def set_message_reaction(
        self, chat_id: str, message_id: str, emoji: str = "thumbsup", on: bool = True
    ) -> bool:
        try:
            await self._api(
                "reactions.add" if on else "reactions.remove",
                {
                    "channel": await self._room(chat_id),
                    "timestamp": message_id,
                    "name": "thumbsup" if emoji == "👍" else emoji.strip(":"),
                },
            )
            return True
        except Exception as exc:
            log(f"Slack 表情请求失败: {type(exc).__name__}", "DEBUG", tag="通道")
            return False

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        room = (await self._api("conversations.info", {"channel": await self._room(channel_id)}))["channel"]
        return ChannelInfo(
            channel_id=channel_id,
            channel_name=room.get("name") or room.get("user") or channel_id,
            channel_type=ChannelType.PRIVATE if room.get("is_im") else ChannelType.GROUP,
        )

    async def transport_health(self) -> HealthStatus:
        if self.status != ChannelStatus.RUNNING:
            return HealthStatus(healthy=False, detail=self.status.value)
        try:
            identity = await self._api("auth.test", {})
            return HealthStatus(healthy=identity.get("team_id") == self._team, detail=self.config.mode)
        except Exception as exc:
            return HealthStatus(healthy=False, detail=type(exc).__name__)


def build_router() -> APIRouter:
    router = APIRouter()

    @router.post("/events")
    @self_authenticated
    async def events(req: Request) -> JSONResponse:
        ch = get_channel_manager().get("slack")
        if not isinstance(ch, SlackChannel) or ch.config.mode != "webhook" or ch.status != ChannelStatus.RUNNING:
            raise HTTPException(503, "Slack 回调未就绪")
        raw = await body_bytes(req)
        ts = req.headers.get("x-slack-request-timestamp", "")
        if not re.fullmatch(r"[0-9]{1,12}", ts) or abs(time.time() - int(ts)) > 300:
            raise HTTPException(403, "Slack 回调已过期")
        signature = (
            "v0="
            + hmac.new(ch.config.signing_secret.encode(), b"v0:" + ts.encode() + b":" + raw, hashlib.sha256).hexdigest()
        )
        if not hmac.compare_digest(signature, req.headers.get("x-slack-signature", "")):
            raise HTTPException(403, "Slack 签名无效")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise HTTPException(400, "Slack JSON 无效") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "Slack 事件无效")
        if payload.get("type") == "url_verification":
            return JSONResponse({"challenge": payload.get("challenge", "")})
        await ch.event(payload)
        return JSONResponse({})

    return router


CHANNEL_CLASS = SlackChannel
