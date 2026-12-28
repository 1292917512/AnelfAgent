"""LINE Official Account 的用户、群组及多人聊天室。

模型看到文本、引用与平台媒体，按本地条件激活。
消息正文和打开的附件贡献动态 token，回调令牌与签名不进入模型。
动态会话历史独立于稳定前缀。
"""

import asyncio
import mimetypes
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from fastapi import APIRouter, Request
from PIL import Image, ImageOps

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.schemas import AdapterMessage, ChannelUser, MessageSegment, SegmentType, SendRequest, SendResponse
from channels._shared.attachments import download
from channels._shared.callbacks import active, signed_json
from channels._shared.hosted_media import mount_media, publish
from channels._shared.incoming import incoming
from channels._shared.messaging import Part, UnconfirmedDelivery
from channels._shared.service_channel import ServiceChannel, body_bytes
from core.http_endpoints import self_authenticated
from core.log import log

from .config import LineConfig

_API = "https://api.line.me/v2/bot"
_ID = re.compile(r"[UCR][0-9a-fA-F]{32}")


def _preview(src: Path, out: Path) -> None:
    with Image.open(src) as img:
        if img.format not in ("JPEG", "PNG") or img.width * img.height > 40000000:
            raise ValueError("LINE 原图需要 JPEG 或 PNG")
        thumb = ImageOps.exif_transpose(img)
        thumb.thumbnail((480, 480))
        thumb.convert("RGB").save(out, format="JPEG", quality=82)


class LineChannel(ServiceChannel[LineConfig]):
    channel_id, display_name, display_order = "line", "LINE", 30
    metadata = ChannelMetadata(
        name="LINE",
        description="官方账号的私聊、群聊、图片和引用",
        homepage="https://developers.line.biz/en/reference/messaging-api/",
    )
    capabilities = {Cap.SEND_TEXT, Cap.SEND_PHOTO, Cap.REPLY_TO}
    _Configs = LineConfig
    text_limit, file_limit = 2500, 10 * 1024 * 1024
    reconnect_fields = ("access_token", "channel_secret", "proxy_mode")

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.config.access_token}

    async def identify(self) -> ChannelUser:
        if not self.config.access_token or not self.config.channel_secret:
            raise ValueError("请配置 LINE 令牌与频道密钥")
        resp = await self.http.get(_API + "/info", headers=self.headers)
        resp.raise_for_status()
        data = resp.json()
        return ChannelUser(platform=self.channel_id, user_id=data["userId"], user_name=data["displayName"], is_bot=True)

    def is_known_group(self, target_id: str) -> bool:
        return target_id.startswith(("C", "R"))

    async def event(self, data: dict[str, Any]) -> None:
        me = (await self.get_self_info()).user_id
        if data.get("destination") != me:
            return
        for evt in data.get("events", []):
            if evt.get("type") != "message" or evt.get("mode", "active") != "active":
                continue
            msg, source = evt.get("message") or {}, evt.get("source") or {}
            uid = str(source.get("userId") or "")
            room = str(source.get("groupId") or source.get("roomId") or uid)
            if not _ID.fullmatch(room) or uid == me or not msg.get("id"):
                continue
            mid = str(msg["id"])
            group = self.is_known_group(room)
            # LINE 可以省略未同意公开资料的发送者；只在本次消息内标识匿名发送者。
            sender = uid or "anonymous." + mid
            kind = msg.get("type")
            text = str(msg.get("text") or "")
            media = []
            if kind in ("image", "video", "audio", "file"):
                typ = {
                    "image": SegmentType.IMAGE,
                    "video": SegmentType.VIDEO,
                    "audio": SegmentType.AUDIO,
                    "file": SegmentType.FILE,
                }[kind]
                name = (
                    msg.get("fileName")
                    or {"image": "image.jpg", "video": "video.mp4", "audio": "audio.m4a", "file": "file"}[kind]
                )
                provider = msg.get("contentProvider") or {}
                media.append(
                    MessageSegment(
                        type=typ,
                        file_name=name,
                        file_id=mid if provider.get("type", "line") == "line" else "",
                        url=provider.get("originalContentUrl", ""),
                        mime_type=mimetypes.guess_type(name)[0] or "",
                    )
                )
            elif kind == "location":
                text = " ".join(str(msg[k]) for k in ("title", "address", "latitude", "longitude") if k in msg)
            elif kind == "sticker":
                text = "LINE 表情 " + str(msg.get("stickerId", ""))
            if not text and not media:
                continue
            stamp = float(evt["timestamp"]) / 1000
            key = room + "/" + mid
            if evt.get("replyToken"):
                await self.inbox.remember_once(
                    "reply/" + key, str(evt["replyToken"]), min(time.time() + 55, stamp + 20 * 60)
                )
            if msg.get("quoteToken"):
                await self.inbox.remember_once("quote/" + key, str(msg["quoteToken"]), time.time() + 7 * 86400)
            mention = any(
                m.get("isSelf") is True or m.get("userId") == me
                for m in (msg.get("mention") or {}).get("mentionees", [])
            )
            await self.accept(
                incoming(
                    self.channel_id,
                    room=room,
                    user=sender,
                    mid=mid,
                    text=text,
                    media=media,
                    group=group,
                    mentioned=mention,
                    require_mention=self.config.require_mention,
                    percent=self.config.unmentioned_trigger_percent,
                    reply=str(msg.get("quotedMessageId") or ""),
                    timestamp=stamp,
                ),
                str(evt.get("webhookEventId") or key),
            )

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        for seg in msg.segments:
            if seg.file_id.isdecimal():
                try:
                    seg.file_path = await download(
                        self.http,
                        "https://api-data.line.me/v2/bot/message/" + seg.file_id + "/content",
                        channel=self.channel_id,
                        name=seg.file_name,
                        headers=self.headers,
                    )
                except (httpx.HTTPError, OSError, ValueError) as exc:
                    log(f"LINE 附件保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
        await self.on_message(msg)

    def plan(self, request: SendRequest) -> list[Part]:
        if any(s.type not in (SegmentType.TEXT, SegmentType.IMAGE) for s in request.segments):
            raise ValueError("LINE 出站支持文本和本地 JPEG/PNG 图片")
        result: list[Part] = []
        for part in super().plan(request):
            if part.file and part.text:
                result.extend((Part(part.text), Part("", part.file, part.kind, part.mime)))
            else:
                result.append(part)
        return result

    async def post(self, request: SendRequest, part: Part) -> SendResponse:
        room = request.channel.channel_id
        if not _ID.fullmatch(room):
            raise ValueError("无效的 LINE 收件人")
        msgs: list[dict[str, str]] = []
        if part.text:
            msgs.append({"type": "text", "text": part.text})
        if part.file:
            with tempfile.TemporaryDirectory() as tmp:
                preview = Path(tmp) / "preview.jpg"
                await asyncio.to_thread(_preview, part.file, preview)
                url = await publish(self.channel_id, self.config.public_url, part.file)
                thumb = await publish(self.channel_id, self.config.public_url, preview)
            msgs.append({"type": "image", "originalContentUrl": url, "previewImageUrl": thumb})
        key = room + "/" + (request.reply_to or "")
        quote_token = await self.inbox.transient("quote/" + key) if request.reply_to else None
        if quote_token and msgs[0]["type"] == "text":
            msgs[0]["quoteToken"] = quote_token
        token = await self.inbox.transient("reply/" + key, consume=True) if request.reply_to else None
        path, address = ("reply", {"replyToken": token}) if token else ("push", {"to": room})
        headers = self.headers if token else {**self.headers, "X-Line-Retry-Key": str(uuid4())}
        result = await self.http.post(
            _API + "/message/" + path,
            headers=headers,
            json={**address, "messages": msgs, "notificationDisabled": request.silent},
        )
        result.raise_for_status()
        try:
            ids = [str(m["id"]) for m in result.json()["sentMessages"] if m.get("id")]
            if not ids:
                raise ValueError("empty id")
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise UnconfirmedDelivery("LINE 未返回有效消息凭据") from exc
        return SendResponse(success=True, message_id=ids[0], message_ids=ids, methods=[path],
                            submitted_reply_to=request.reply_to if "quoteToken" in msgs[0] else None)


def build_router() -> APIRouter:
    router = APIRouter()
    mount_media(router, "line")

    @router.post("/webhook")
    @self_authenticated
    async def events(req: Request) -> dict:
        ch = active(LineChannel)
        data = signed_json(
            await body_bytes(req), ch.config.channel_secret, req.headers.get("x-line-signature", ""), base64_digest=True
        )
        await ch.event(data)
        return {}

    return router


CHANNEL_CLASS = LineChannel
