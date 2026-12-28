"""Google Chat 应用交互事件和异步消息 API。

模型看到标准会话中的空间消息、线程和可下载的附件。
只有接收内容和触发的回合增加 token，公钥验证和令牌交换在本地进行。
会话资源名用于动态路由，稳定前缀不变。
"""

from __future__ import annotations

import base64
import json
import re
import time
from functools import partial
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import _err, _ok
from agent.channel.manager import get_channel_manager
from agent.channel.schemas import AdapterMessage, ChannelUser, MessageSegment, SendRequest, SendResponse
from agent.channel.tool_bridge import channel_tool
from channels._shared.attachments import download
from channels._shared.callbacks import active
from channels._shared.incoming import incoming, media_kind, platform_time
from channels._shared.messaging import Part, PartSender, UnconfirmedDelivery, receipt_id
from channels._shared.oauth import AccessToken, IssuerKeys
from channels._shared.service_channel import ServiceChannel, body_bytes
from channels._shared.threads import requested_thread
from core.http_endpoints import self_authenticated
from core.log import log

from .config import GoogleChatConfig

_API = "https://chat.googleapis.com/v1/"
_SIGNER = "chat@system.gserviceaccount.com"
_SPACE = re.compile(r"spaces/[A-Za-z0-9_-]+")
_MSG = re.compile(r"spaces/[A-Za-z0-9_-]+/messages/[A-Za-z0-9_.-]+")
_USER = re.compile(r"users/[A-Za-z0-9_-]+")


class GoogleChatChannel(ServiceChannel[GoogleChatConfig]):
    channel_id, display_name, display_order = "google_chat", "Google Chat", 27
    metadata = ChannelMetadata(
        name="Google Chat",
        description="Chat 应用的私聊、空间与线程",
        homepage="https://developers.google.com/workspace/chat/",
    )
    capabilities = {Cap.SEND_TEXT, Cap.REPLY_TO, Cap.EDIT_MESSAGE, Cap.DELETE_MESSAGE}
    _Configs = GoogleChatConfig
    reconnect_fields = (
        "service_account",
        "audience",
        "proxy_mode",
        "pubsub_subscription",
        "pubsub_audience",
        "pubsub_identity",
    )
    text_limit = 4000

    def __init__(self) -> None:
        self._access = AccessToken()
        self._sa: dict[str, Any] = {}
        self.keys = IssuerKeys("https://www.googleapis.com/oauth2/v3/certs")
        self.project_keys = IssuerKeys("https://www.googleapis.com/service_accounts/v1/metadata/x509/" + _SIGNER)
        super().__init__()

    async def _headers(self) -> dict[str, str]:
        async def fetch() -> dict[str, Any]:
            now = int(time.time())
            uri = "https://oauth2.googleapis.com/token"
            assertion = jwt.encode(
                {
                    "iss": self._sa["client_email"],
                    "scope": "https://www.googleapis.com/auth/chat.bot",
                    "aud": uri,
                    "iat": now,
                    "exp": now + 3500,
                },
                self._sa["private_key"],
                algorithm="RS256",
                headers={"kid": self._sa["private_key_id"]},
            )
            token = await self.http.post(
                uri, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}
            )
            token.raise_for_status()
            return token.json()

        return {"Authorization": "Bearer " + await self._access.get(fetch)}

    async def identify(self) -> ChannelUser:
        push = (self.config.pubsub_subscription, self.config.pubsub_audience, self.config.pubsub_identity)
        if any(push) and (not all(push) or not re.fullmatch(r"projects/[^/]+/subscriptions/[^/]+", push[0])):
            raise ValueError("Pub/Sub 需要同时配置订阅资源名、受众与投递服务账号")
        audience = self.config.audience
        if not (audience.isdecimal() or audience.startswith("https://")):
            raise ValueError("Google Chat 需要配置 HTTPS 受众或项目编号")
        self._sa = json.loads(self.config.service_account)
        if self._sa.get("type") != "service_account":
            raise ValueError("Google Chat 需要服务账号凭据")
        self._access = AccessToken()
        await self._headers()
        return ChannelUser(
            platform=self.channel_id,
            user_id=self.config.bot_user or "users/app",
            user_name=self._sa["client_email"],
            is_bot=True,
        )

    def account_key(self, user: ChannelUser) -> str:
        return str(self._sa["client_email"])

    async def verify(self, header: str) -> None:
        audience = self.config.audience
        if audience.isdecimal():
            await self.project_keys.verify(self.http, header, audience=audience, issuer=_SIGNER)
        else:
            claims = await self.keys.verify(
                self.http, header, audience=audience, issuer=("accounts.google.com", "https://accounts.google.com")
            )
            if claims.get("email") != _SIGNER or claims.get("email_verified") is not True:
                raise HTTPException(403, "Google Chat 发送者无效")

    async def pubsub(self, req: Request) -> None:
        cfg = self.config
        if not cfg.pubsub_subscription:
            raise HTTPException(404, "尚未启用 Pub/Sub")
        claims = await self.keys.verify(
            self.http,
            req.headers.get("authorization", ""),
            audience=cfg.pubsub_audience,
            issuer=("accounts.google.com", "https://accounts.google.com"),
        )
        if claims.get("email") != cfg.pubsub_identity or claims.get("email_verified") is not True:
            raise HTTPException(403, "未授权的 Pub/Sub 投递账号")
        try:
            envelope = json.loads(await body_bytes(req))
            if not isinstance(envelope, dict) or envelope.get("subscription") != cfg.pubsub_subscription:
                raise HTTPException(403, "订阅不匹配")
            event = envelope["message"]
            kind = event["attributes"]["ce-type"]
            if kind not in (
                "google.workspace.chat.message.v1.created",
                "google.workspace.chat.message.v1.batchCreated",
            ):
                return
            payload = json.loads(base64.b64decode(event["data"], validate=True))
            items = [payload] if kind.endswith(".created") else payload["messages"]
            for item in items:
                msg = item["message"]
                name = msg["name"]
                if not _MSG.fullmatch(name):
                    raise ValueError("message name")
                room = name.split("/messages/")[0]
                if not self._allowed(room):
                    continue
                if not msg.get("sender"):
                    fetched = await self.http.get(_API + name, headers=await self._headers())
                    fetched.raise_for_status()
                    msg = fetched.json()
                space = msg.get("space") or {}
                if not (space.get("spaceType") or space.get("type")):
                    cached = await self.inbox.target("space/" + room)
                    if cached:
                        space = json.loads(cached)
                    else:
                        fetched = await self.http.get(_API + room, headers=await self._headers())
                        fetched.raise_for_status()
                        space = fetched.json()
                        await self.inbox.remember("space/" + room, json.dumps(space))
                await self.event({"type": "MESSAGE", "space": space, "message": msg})
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(400, "无效的 Workspace Events 消息") from exc

    def is_known_group(self, target_id: str) -> bool:
        return _SPACE.fullmatch(target_id) is not None

    def _allowed(self, space: str) -> bool:
        allowed = {s.strip() for s in self.config.allowed_spaces.split(",") if s.strip()}
        return bool(_SPACE.fullmatch(space)) and (not allowed or space in allowed)

    async def event(self, data: dict[str, Any]) -> None:
        if "chat" in data:
            payload = (data["chat"] or {}).get("messagePayload") or {}
        else:
            payload = data if data.get("type") == "MESSAGE" else {}
        msg = payload.get("message") or {}
        sender, space = msg.get("sender") or {}, payload.get("space") or msg.get("space") or {}
        user, room, mid = sender.get("name", ""), space.get("name", ""), msg.get("name", "")
        if (
            sender.get("type") == "BOT"
            or not _USER.fullmatch(user)
            or not self._allowed(room)
            or not _MSG.fullmatch(mid)
            or not mid.startswith(room + "/")
        ):
            return
        group = (space.get("spaceType") or space.get("type")) not in ("DIRECT_MESSAGE", "DM")
        address = room if group else user
        await self.inbox.remember(address, room)
        text = str(msg.get("text") or "")
        annotations = [a.get("userMention", {}).get("user", {}) for a in msg.get("annotations", [])]
        # DIRECT_MESSAGE / MESSAGE 是应用交互。argumentText 省去 Google 识别出的本应用提及。
        mentioned = bool(msg.get("slashCommand")) or any(
            u.get("name") in ("users/app", self.config.bot_user) for u in annotations if u.get("name")
        )
        mentioned = mentioned or (
            "argumentText" in msg and msg["argumentText"].strip() != text.strip() and bool(annotations)
        )
        media = [
            MessageSegment(
                type=media_kind(a.get("contentType", "")),
                mime_type=a.get("contentType", ""),
                file_name=a.get("contentName") or "attachment",
                file_id=(a.get("attachmentDataRef") or {}).get("resourceName", ""),
                url=str(a.get("downloadUri") or ""),
            )
            for a in msg.get("attachment", [])
            if isinstance(a, dict)
        ]
        thread = str((msg.get("thread") or {}).get("name") or "")
        if not text and not media:
            return
        await self.accept(
            incoming(
                self.channel_id,
                room=address,
                user=user,
                mid=mid,
                text=text,
                group=group,
                media=media,
                username=sender.get("displayName", ""),
                room_name=space.get("displayName", ""),
                timestamp=platform_time(msg.get("createTime")),
                mentioned=mentioned,
                require_mention=self.config.require_mention,
                percent=self.config.unmentioned_trigger_percent,
                session="thread:" + thread if group and thread else "",
            )
        )

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        for seg in msg.segments:
            if not seg.file_id:
                continue
            try:
                seg.file_path = await download(
                    self.http,
                    _API + "media/" + quote(seg.file_id, safe="/") + "?alt=media",
                    channel=self.channel_id,
                    name=seg.file_name,
                    headers=await self._headers(),
                )
            except (httpx.HTTPError, OSError, ValueError) as exc:
                log(f"Google Chat 附件保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
        await self.on_message(msg)

    async def _room(self, address: str) -> str:
        room = address if self.is_known_group(address) else await self.inbox.target(address)
        if not room or not self._allowed(room):
            raise ValueError("未知或未允许的 Google Chat 空间")
        return room

    async def prepare_sender(self, request: SendRequest) -> PartSender:
        room = await self._room(request.channel.channel_id)
        thread = requested_thread(request)
        if thread and not re.fullmatch(re.escape(room) + r"/threads/[\w.-]+", thread):
            raise ValueError("线程不属于目标空间")
        if message := request.reply_to:
            if not _MSG.fullmatch(message) or not message.startswith(room + "/"):
                raise ValueError("引用不属于目标空间")
            src = await self.http.get(_API + message, headers=await self._headers())
            src.raise_for_status()
            original = src.json()
            parent = str((original.get("thread") or {}).get("name") or "")
            if original.get("name") != message or not re.fullmatch(re.escape(room) + r"/threads/[\w.-]+", parent):
                raise ValueError("无法确认引用的 Google Chat 消息及所属线程")
            if thread and parent != thread:
                raise ValueError("引用与目标 Google Chat 线程不一致")
            thread = parent
        return partial(self._post, room, thread)

    async def _post(self, room: str, thread: str, part: Part) -> SendResponse:
        body: dict[str, Any] = {"text": part.text}
        params: dict[str, str] = {}
        if thread:
            body["thread"] = {"name": thread}
            params["messageReplyOption"] = "REPLY_MESSAGE_OR_FAIL"
        resp = await self.http.post(_API + room + "/messages", json=body, params=params, headers=await self._headers())
        message = receipt_id(resp, "name")
        if not _MSG.fullmatch(message) or not message.startswith(room + "/"):
            raise UnconfirmedDelivery("Google Chat 回执无法确认目标空间")
        return SendResponse(success=True, message_id=message, submitted_thread=thread or None)

    async def _change(self, chat_id: str, mid: str, text: str | None) -> str:
        try:
            room = await self._room(chat_id)
            if not _MSG.fullmatch(mid) or not mid.startswith(room + "/"):
                raise ValueError("消息不属于目标空间")
            headers = await self._headers()
            if text is None:
                resp = await self.http.delete(_API + mid, headers=headers)
            else:
                resp = await self.http.patch(
                    _API + mid, params={"updateMask": "text"}, json={"text": text}, headers=headers
                )
            resp.raise_for_status()
            return _ok({"message_id": mid})
        except Exception as exc:
            return _err(str(exc))

    @channel_tool()
    async def edit_message(self, chat_id: str, message_id: str, text: str) -> str:
        """编辑应用自己发送的消息。"""
        return await self._change(chat_id, message_id, text)

    @channel_tool(sensitive=True)
    async def delete_message(self, chat_id: str, message_id: str) -> str:
        """删除应用自己发送的消息。"""
        return await self._change(chat_id, message_id, None)


def build_router() -> APIRouter:
    router = APIRouter()

    @router.post("/events")
    @self_authenticated
    async def event(req: Request) -> dict:
        ch = get_channel_manager().get("google_chat")
        if not isinstance(ch, GoogleChatChannel) or ch.status.value != "running":
            raise HTTPException(503, "Google Chat 未就绪")
        await ch.verify(req.headers.get("authorization", ""))
        try:
            obj = json.loads(await body_bytes(req))
            if not isinstance(obj, dict):
                raise ValueError("event")
        except ValueError as exc:
            raise HTTPException(400, "无效的 Chat 事件") from exc
        await ch.event(obj)
        return {}

    @router.post("/pubsub")
    @self_authenticated
    async def push(req: Request) -> dict:
        await active(GoogleChatChannel).pubsub(req)
        return {}

    return router


CHANNEL_CLASS = GoogleChatChannel
