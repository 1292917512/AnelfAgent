"""Teams Bot Connector 的单租户聊天和会话引用。

模型通过标准会话看到私聊、群及频道线程的文本、图片与附件描述。
只有原消息及实际唤醒回合产生增量 token，OAuth 和回调确认在本地完成。
平台令牌与会话引用留在频道内，稳定前缀保持不变。
"""

from __future__ import annotations

import base64
import json
import mimetypes
import re
from functools import partial
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
from bs4 import BeautifulSoup
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import _err, _ok
from agent.channel.manager import get_channel_manager
from agent.channel.schemas import AdapterMessage, ChannelUser, MessageSegment, SegmentType, SendRequest, SendResponse
from agent.channel.tool_bridge import channel_tool
from channels._shared.attachments import download
from channels._shared.incoming import incoming, media_kind, platform_time
from channels._shared.messaging import Part, PartSender, receipt_id
from channels._shared.oauth import AccessToken, IssuerKeys
from channels._shared.service_channel import ServiceChannel, body_bytes
from channels._shared.threads import remember_parent, requested_thread, resolve_parent
from core.http_endpoints import self_authenticated
from core.log import log

from .config import TeamsConfig

_ISSUER = "https://api.botframework.com"


class TeamsChannel(ServiceChannel[TeamsConfig]):
    channel_id, display_name, display_order = "teams", "Microsoft Teams", 26
    capabilities = {Cap.SEND_TEXT, Cap.SEND_PHOTO, Cap.REPLY_TO, Cap.EDIT_MESSAGE, Cap.DELETE_MESSAGE}
    metadata = ChannelMetadata(
        name="Microsoft Teams",
        description="Microsoft Entra 单租户机器人、群组及频道线程",
        homepage="https://learn.microsoft.com/microsoftteams/platform/bots/what-are-bots",
    )
    _Configs = TeamsConfig
    reconnect_fields = ("app_id", "tenant_id", "app_secret", "proxy_mode")
    file_limit = 64 * 1024

    def __init__(self) -> None:
        self.keys = IssuerKeys("https://login.botframework.com/v1/.well-known/keys")
        self.token = AccessToken()
        super().__init__()

    async def _token(self) -> str:
        async def fetch() -> dict[str, Any]:
            tenant = str(UUID(self.config.tenant_id))
            response = await self.http.post(
                f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.config.app_id,
                    "client_secret": self.config.app_secret,
                    "scope": "https://api.botframework.com/.default",
                },
            )
            response.raise_for_status()
            return response.json()

        return await self.token.get(fetch)

    async def identify(self) -> ChannelUser:
        if not self.config.app_secret:
            raise ValueError("缺少 Teams 应用密钥")
        UUID(self.config.app_id)
        self.token = AccessToken()
        await self._token()
        return ChannelUser(platform="teams", user_id=self.config.app_id, user_name="Teams Bot", is_bot=True)

    def is_known_group(self, target_id: str) -> bool:
        return target_id.startswith("conversation.")

    async def activity(self, envelope: dict[str, Any], authorization: str) -> None:
        claims = await self.keys.verify(
            self.http, authorization, issuer=_ISSUER, audience=self.config.app_id, endorsement="msteams"
        )
        service = str(envelope.get("serviceUrl") or "")
        url = urlsplit(service)
        if (
            envelope.get("channelId") != "msteams"
            or not service
            or claims.get("serviceurl", claims.get("serviceUrl")) != service
            or url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise HTTPException(403, "无效的 Teams 连接器地址")
        convo = envelope.get("conversation") or {}
        channel_data = envelope.get("channelData") or {}
        tenant = str((channel_data.get("tenant") or {}).get("id") or convo.get("tenantId") or "")
        if tenant.lower() != self.config.tenant_id.lower():
            raise HTTPException(403, "Teams 租户不匹配")
        if envelope.get("type") != "message":
            return
        who, mid, cid = (
            str((envelope.get("from") or {}).get("id") or ""),
            str(envelope.get("id") or ""),
            str(convo.get("id") or ""),
        )
        recipient = str((envelope.get("recipient") or {}).get("id") or "")
        if not who or not cid or not mid or who == recipient:
            return
        group = convo.get("conversationType") != "personal"
        # Teams 的频道 conversation ID 可以携带 ;messageid= 根帖后缀。
        base, _, thread = cid.partition(";messageid=")
        address = "conversation." + base if group else who
        await self.inbox.remember(address, json.dumps({"service": service.rstrip("/"), "conversation": base}))
        mentioned = any(
            e.get("type") == "mention" and (e.get("mentioned") or {}).get("id") == recipient
            for e in envelope.get("entities") or []
        )
        text = str(envelope.get("text") or "")
        if text and (envelope.get("textFormat") == "xml" or "<at>" in text):
            text = BeautifulSoup(text, "html.parser").get_text()
        media = []
        for attachment in envelope.get("attachments") or []:
            if not isinstance(attachment, dict):
                continue
            name = attachment.get("name") or "attachment"
            mime = str(attachment.get("contentType") or "")
            file_url = str(attachment.get("contentUrl") or "")
            if mime == "application/vnd.microsoft.teams.file.download.info":
                file_url = str((attachment.get("content") or {}).get("downloadUrl") or "")
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            if file_url:
                media.append(MessageSegment(type=media_kind(mime), mime_type=mime, file_name=name, url=file_url))
        if not text and not media:
            return
        root = thread or (str(envelope.get("replyToId") or mid) if convo.get("conversationType") == "channel" else "")
        await remember_parent(self.inbox, address, mid, root)
        await self.accept(
            incoming(
                "teams",
                room=address,
                user=who,
                mid=mid,
                text=text,
                group=group,
                media=media,
                username=(envelope.get("from") or {}).get("name", ""),
                room_name=str(convo.get("name") or ""),
                timestamp=platform_time(envelope.get("timestamp")),
                mentioned=mentioned,
                require_mention=self.config.require_mention,
                percent=self.config.unmentioned_trigger_percent,
                session="thread:" + root if root else "",
                reply=str(envelope.get("replyToId") or ""),
            )
        )

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        ref = await self.inbox.target(msg.channel.channel_id)
        service = json.loads(ref)["service"] + "/v3/attachments/" if ref else ""
        for seg in msg.segments:
            if not seg.url:
                continue
            dest = urlsplit(seg.url)
            try:
                if service and seg.url.startswith(service) and not dest.query and not dest.fragment:
                    seg.file_path = await download(
                        self.http,
                        seg.url,
                        channel=self.channel_id,
                        name=seg.file_name,
                        headers={"Authorization": "Bearer " + await self._token()},
                    )
                elif (
                    dest.scheme == "https"
                    and dest.hostname
                    and dest.hostname.endswith(".sharepoint.com")
                    and not dest.username
                ):
                    seg.file_path = await download(self.http, seg.url, channel=self.channel_id, name=seg.file_name)
            except (httpx.HTTPError, OSError, ValueError) as exc:
                log(f"Teams 附件保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
            seg.url = ""
        await self.on_message(msg)

    def plan(self, request: SendRequest) -> list[Part]:
        for segment in request.segments:
            if segment.type not in (SegmentType.TEXT, SegmentType.IMAGE):
                raise ValueError("Teams 当前支持文字与内嵌图片")
        return super().plan(request)

    async def _activities(self, address: str) -> str:
        stored = await self.inbox.target(address)
        if not stored:
            raise ValueError("当前账号没有该 Teams 会话的已验证引用")
        ref = json.loads(stored)
        return ref["service"] + "/v3/conversations/" + quote(ref["conversation"], safe="") + "/activities"

    async def prepare_sender(self, request: SendRequest) -> PartSender:
        addr = request.channel.channel_id
        root = requested_thread(request)
        if request.reply_to:
            root = await resolve_parent(self.inbox, addr, root, request.reply_to)
        endpoint = await self._activities(addr)
        if root:
            endpoint += "/" + quote(root, safe="")
        return partial(self._post, endpoint, root)

    async def _post(self, endpoint: str, root: str, part: Part) -> SendResponse:
        payload: dict[str, Any] = {"type": "message", "text": part.text, "textFormat": "plain"}
        if root:
            payload["replyToId"] = root
        if part.file:
            mime = part.mime or mimetypes.guess_type(part.file.name)[0] or ""
            if not re.fullmatch(r"image/(?:png|jpeg|gif)", mime):
                raise ValueError("Teams 内嵌图片需要 PNG、JPEG 或 GIF")
            data = base64.b64encode(part.file.read_bytes()).decode()
            payload["attachments"] = [
                {"name": part.file.name, "contentType": mime, "contentUrl": f"data:{mime};base64,{data}"}
            ]
        result = await self.http.post(
            endpoint, json=payload, headers={"Authorization": "Bearer " + await self._token()}
        )
        if root and result.status_code in (404, 410):
            raise ValueError(f"Teams 未找到会话或回复活动 {root}（HTTP {result.status_code}），未改投主会话")
        return SendResponse(success=True, message_id=receipt_id(result), submitted_reply_to=root or None)

    @channel_tool()
    async def edit_message(self, chat_id: str, message_id: str, text: str) -> str:
        """更新机器人发送的 Teams 消息。"""
        return await self._change(
            "PUT", chat_id, message_id, {"type": "message", "id": message_id, "text": text, "textFormat": "plain"}
        )

    @channel_tool(sensitive=True)
    async def delete_message(self, chat_id: str, message_id: str) -> str:
        """撤回机器人发送的 Teams 消息。"""
        return await self._change("DELETE", chat_id, message_id, None)

    async def _change(self, method: str, target: str, mid: str, body: dict[str, Any] | None) -> str:
        try:
            url = await self._activities(target) + "/" + quote(mid, safe="")
            reply = await self.http.request(
                method, url, json=body, headers={"Authorization": "Bearer " + await self._token()}
            )
            reply.raise_for_status()
            return _ok({"message_id": mid})
        except Exception as exc:
            return _err(str(exc))


def build_router() -> APIRouter:
    router = APIRouter()

    @router.post("/activities")
    @self_authenticated
    async def activity(request: Request) -> Response:
        channel = get_channel_manager().get("teams")
        if not isinstance(channel, TeamsChannel) or channel.status.value != "running":
            raise HTTPException(503, "Teams 回调未就绪")
        try:
            payload = json.loads(await body_bytes(request))
            if not isinstance(payload, dict):
                raise ValueError("activity")
        except ValueError as exc:
            raise HTTPException(400, "无效的 Activity") from exc
        await channel.activity(payload, request.headers.get("Authorization", ""))
        return Response(status_code=200)

    return router


CHANNEL_CLASS = TeamsChannel
