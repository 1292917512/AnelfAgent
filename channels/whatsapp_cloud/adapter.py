"""WhatsApp Business Cloud API 的号码、业务范围用户和群消息。

模型看到来信、引用和媒体，群消息由本地触发策略决定是否唤醒。
消息正文和附件按需增加 token，签名、送达状态、服务窗口都在本地处理。
会话写入动态历史，稳定前缀不变。
"""

import hmac
import mimetypes
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import _err, _ok
from agent.channel.schemas import AdapterMessage, ChannelUser, MessageSegment, SegmentType, SendRequest, SendResponse
from agent.channel.tool_bridge import channel_tool
from channels._shared.attachments import download
from channels._shared.callbacks import active, signed_json
from channels._shared.incoming import incoming, media_kind
from channels._shared.messaging import Part, UnconfirmedDelivery
from channels._shared.service_channel import ServiceChannel, body_bytes
from core.http_endpoints import self_authenticated
from core.log import log

from .config import WhatsAppConfig


def recipient(address: str) -> dict[str, str]:
    if re.fullmatch(r"\+?[1-9][0-9]{4,15}", address):
        return {"recipient_type": "individual", "to": address.lstrip("+")}
    if re.fullmatch(r"[A-Z]{2}\.[A-Za-z0-9._-]{1,128}", address):
        return {"recipient_type": "individual", "recipient": address}
    if address.startswith("group.") and re.fullmatch(r"[\w.@-]{1,128}", address[6:]):
        return {"recipient_type": "group", "to": address[6:]}
    raise ValueError("无效的 WhatsApp 收件人")


class WhatsAppCloudChannel(ServiceChannel[WhatsAppConfig]):
    channel_id, display_name, display_order = "whatsapp_cloud", "WhatsApp Business Cloud", 29
    metadata = ChannelMetadata(
        name=display_name,
        description="Meta 官方云端消息和媒体",
        homepage="https://developers.facebook.com/documentation/business-messaging/whatsapp/",
    )
    capabilities = {Cap.SEND_TEXT, Cap.SEND_FILE, Cap.SEND_PHOTO, Cap.SEND_VIDEO, Cap.SEND_AUDIO, Cap.REPLY_TO}
    _Configs = WhatsAppConfig
    text_limit, file_limit = 4096, 100 * 1024 * 1024
    reconnect_fields = ("phone_number_id", "access_token", "app_secret", "verify_token", "graph_version", "proxy_mode")

    @property
    def api(self) -> str:
        return "https://graph.facebook.com/" + self.config.graph_version + "/"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.config.access_token}

    async def identify(self) -> ChannelUser:
        if not (
            self.config.phone_number_id.isdecimal()
            and self.config.access_token
            and self.config.app_secret
            and self.config.verify_token
        ):
            raise ValueError("请配置 WhatsApp 电话号码 ID、平台令牌和回调密钥")
        response = await self.http.get(
            self.api + self.config.phone_number_id,
            headers=self.headers,
            params={"fields": "id,display_phone_number,verified_name"},
        )
        response.raise_for_status()
        info = response.json()
        if info["id"] != self.config.phone_number_id:
            raise ValueError("WhatsApp 电话号码 ID 不匹配")
        return ChannelUser(
            platform=self.channel_id,
            user_id=info["id"],
            user_name=info.get("verified_name") or info["display_phone_number"],
            is_bot=True,
        )

    def is_known_group(self, target_id: str) -> bool:
        return target_id.startswith("group.")

    async def event(self, payload: dict[str, Any]) -> None:
        if payload.get("object") != "whatsapp_business_account":
            return
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                data = change.get("value") or {}
                if (
                    change.get("field") != "messages"
                    or (data.get("metadata") or {}).get("phone_number_id") != self.config.phone_number_id
                ):
                    continue
                contacts = {
                    str(c[key]): c.get("profile") or {}
                    for c in data.get("contacts", [])
                    for key in ("user_id", "wa_id")
                    if c.get(key)
                }
                for event in data.get("statuses", []):
                    status = event.get("status", "")
                    if event.get("id"):
                        await self.inbox.receipt(event["id"], status)
                for msg in data.get("messages", []):
                    await self._message(msg, contacts)

    async def _message(self, msg: dict[str, Any], contacts: dict[str, Any]) -> None:
        user = str(msg.get("from_user_id") or msg.get("from") or "")
        mid = str(msg.get("id") or "")
        if not user or not mid or msg.get("type") in ("system", "unsupported", "reaction"):
            return
        group = str(msg.get("group_id") or "")
        address = "group." + group if group else user
        profile = contacts.get(user) or {}
        stamp = float(msg["timestamp"])
        await self.inbox.remember_latest("window/" + address, min(stamp, time.time()))
        if not group and msg.get("from") and msg["from"] != user:
            await self.inbox.remember_latest("window/" + str(msg["from"]), min(stamp, time.time()))
        kind = msg.get("type", "")
        item = msg.get(kind) or {}
        text = str(
            (item.get("body") or item.get("caption") or item.get("text") or "") if isinstance(item, dict) else ""
        )
        media = []
        if kind in ("image", "audio", "video", "sticker", "document") and item.get("id"):
            mime = str(item.get("mime_type") or "")
            media.append(
                MessageSegment(
                    type=media_kind(mime),
                    file_id=item["id"],
                    mime_type=mime,
                    file_name=item.get("filename") or kind + (mimetypes.guess_extension(mime) or ""),
                )
            )
        elif kind == "interactive":
            choice = item.get(item.get("type", "")) or {}
            text = str(choice.get("title") or choice.get("response_json") or choice.get("id") or "")
        elif kind == "location":
            text = " ".join(str(item[k]) for k in ("name", "address", "latitude", "longitude") if k in item)
        elif kind == "contacts":
            text = ", ".join(str((c.get("name") or {}).get("formatted_name") or "") for c in item)
        if text or media:
            ctx = msg.get("context") or {}
            replying = bool(ctx.get("id") and await self.inbox.transient("sent/" + address + "/" + str(ctx["id"])))
            await self.accept(
                incoming(
                    self.channel_id,
                    room=address,
                    user=user,
                    mid=mid,
                    text=text,
                    media=media,
                    username=profile.get("name") or profile.get("username", ""),
                    reply=ctx.get("id", ""),
                    timestamp=stamp,
                    group=bool(group),
                    mentioned=replying,
                    require_mention=self.config.require_mention,
                    percent=self.config.unmentioned_trigger_percent,
                )
            )

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        for seg in msg.segments:
            if not seg.file_id or not seg.file_id.isdecimal():
                continue
            try:
                response = await self.http.get(
                    self.api + seg.file_id,
                    headers=self.headers,
                    params={"phone_number_id": self.config.phone_number_id},
                )
                response.raise_for_status()
                url = response.json()["url"]
                origin = urlsplit(url)
                if (
                    origin.scheme == "https"
                    and origin.hostname in ("lookaside.fbsbx.com", "lookaside.facebook.com")
                    and not origin.username
                ):
                    seg.file_path = await download(
                        self.http, url, channel=self.channel_id, name=seg.file_name, headers=self.headers
                    )
            except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
                log(f"WhatsApp 附件保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
        await self.on_message(msg)

    async def _send(self, address: str, body: dict[str, Any]) -> str:
        response = await self.http.post(
            self.api + self.config.phone_number_id + "/messages",
            headers=self.headers,
            json={"messaging_product": "whatsapp", **recipient(address), **body},
        )
        response.raise_for_status()
        try:
            mid = response.json()["messages"][0]["id"]
            if not isinstance(mid, str) or not mid.strip():
                raise ValueError("empty id")
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise UnconfirmedDelivery("WhatsApp 未返回有效消息 ID") from exc
        await self.inbox.submitted(mid, "accepted")
        try:
            await self.inbox.remember_once("sent/" + address + "/" + mid, "1", time.time() + 7 * 86400)
        except Exception as exc:
            log(f"WhatsApp 引用凭据暂存失败: {type(exc).__name__}", "WARNING", tag="通道")
        return mid

    def plan(self, request: SendRequest) -> list[Part]:
        result: list[Part] = []
        for part in super().plan(request):
            if part.file:
                mime = (part.mime or mimetypes.guess_type(part.file.name)[0] or "").partition(";")[0].lower()
                max_mb = {
                    SegmentType.IMAGE: 5,
                    SegmentType.VIDEO: 16,
                    SegmentType.VOICE: 16,
                    SegmentType.AUDIO: 16,
                }.get(part.kind, 100)
                allowed = {
                    SegmentType.IMAGE: {"image/jpeg", "image/png", "image/webp"},
                    SegmentType.VIDEO: {"video/mp4", "video/3gpp"},
                    SegmentType.AUDIO: {"audio/aac", "audio/amr", "audio/mpeg", "audio/mp4", "audio/ogg"},
                }
                kinds = allowed.get(SegmentType.AUDIO if part.kind == SegmentType.VOICE else part.kind)
                if part.file.stat().st_size > max_mb * 1024 * 1024 or (kinds and mime not in kinds):
                    raise ValueError("WhatsApp 附件格式或大小不符合该媒体类型的要求")
            if part.file and part.text:
                result.extend((Part(part.text), Part("", part.file, part.kind, part.mime)))
            else:
                result.append(part)
        return result

    async def post(self, request: SendRequest, part: Part) -> SendResponse:
        address = request.channel.channel_id
        recipient(address)
        if (
            not self.is_known_group(address)
            and float(await self.inbox.target("window/" + address) or 0) + 86400 <= time.time()
        ):
            raise ValueError("24 小时服务窗口已关闭，请使用已批准的消息模板")
        body: dict[str, Any] = {"type": "text", "text": {"body": part.text}}
        if part.file:
            mime = part.mime or mimetypes.guess_type(part.file.name)[0] or "application/octet-stream"
            kind = {
                SegmentType.IMAGE: "image",
                SegmentType.VIDEO: "video",
                SegmentType.AUDIO: "audio",
                SegmentType.VOICE: "audio",
            }.get(part.kind, "document")
            with part.file.open("rb") as fp:
                response = await self.http.post(
                    self.api + self.config.phone_number_id + "/media",
                    headers=self.headers,
                    data={"messaging_product": "whatsapp", "type": mime},
                    files={"file": (part.file.name, fp, mime)},
                )
            response.raise_for_status()
            obj = {"id": response.json()["id"]}
            if kind == "document":
                obj["filename"] = part.file.name
            body = {"type": kind, kind: obj}
        if request.reply_to:
            body["context"] = {"message_id": request.reply_to}
        mid = await self._send(address, body)
        return SendResponse(success=False, message_id=mid, status="accepted", outcome="pending",
                            submitted_reply_to=request.reply_to if "context" in body else None)

    @channel_tool()
    async def get_delivery_status(self, message_id: str) -> str:
        """查询本账号收到的 WhatsApp 受理、送达、已读或失败状态。"""
        try:
            return _ok({"message_id": message_id, "status": await self.inbox.receipt_status(message_id) or "unknown"})
        except Exception as exc:
            return _err(str(exc))

    @channel_tool(outbound=True, history_label="[模板消息]")
    async def send_template(
        self, chat_id: str, name: str, language: str, components: list[dict[str, Any]] | None = None
    ) -> str:
        """向已同意接收消息的联系人投递 Meta 已批准的模板。"""
        try:
            template = {"name": name, "language": {"code": language}, "components": components or []}
            mid = await self._send(chat_id, {"type": "template", "template": template})
            receipt = SendResponse(success=False, message_id=mid, status="accepted", outcome="pending")
            return receipt.model_dump_json(exclude_none=True)
        except (UnconfirmedDelivery, httpx.TransportError) as exc:
            return SendResponse(success=False, outcome="unknown", error=str(exc)).model_dump_json(exclude_none=True)
        except Exception as exc:
            return _err(str(exc))


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/webhook")
    @self_authenticated
    async def challenge(req: Request) -> PlainTextResponse:
        config = active(WhatsAppCloudChannel).config
        query = req.query_params
        if query.get("hub.mode") != "subscribe" or not hmac.compare_digest(
            query.get("hub.verify_token", "").encode(), config.verify_token.encode()
        ):
            raise HTTPException(403, "验证口令无效")
        return PlainTextResponse(query.get("hub.challenge", ""))

    @router.post("/webhook")
    @self_authenticated
    async def events(req: Request) -> dict:
        channel = active(WhatsAppCloudChannel)
        payload = signed_json(
            await body_bytes(req), channel.config.app_secret, req.headers.get("x-hub-signature-256", "")
        )
        await channel.event(payload)
        return {}

    return router


CHANNEL_CLASS = WhatsAppCloudChannel
