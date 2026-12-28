"""Twilio Programmable Messaging 的短信和彩信。

模型看到手机号会话、短信正文和收到的媒体，网络状态回调留在频道内。
实际来信和附件带来动态 token 增量。
回调验证与送达状态不触碰稳定前缀。
"""

import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from starlette.datastructures import FormData, UploadFile
from twilio.request_validator import RequestValidator

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import _err, _ok
from agent.channel.schemas import AdapterMessage, ChannelUser, MessageSegment, SendRequest, SendResponse
from agent.channel.tool_bridge import channel_tool
from channels._shared.attachments import download
from channels._shared.callbacks import active
from channels._shared.hosted_media import mount_media, publish
from channels._shared.incoming import incoming, media_kind
from channels._shared.messaging import Part, UnconfirmedDelivery
from channels._shared.service_channel import ServiceChannel, body_bytes
from core.http_endpoints import self_authenticated
from core.log import log

from .config import TwilioConfig

_E164 = re.compile(r"\+[1-9][0-9]{1,14}")
_SID = re.compile(r"(?:SM|MM)[\da-fA-F]{32}")
_ROOT = "https://api.twilio.com/2010-04-01/Accounts/"


class TwilioSmsChannel(ServiceChannel[TwilioConfig]):
    channel_id, display_name, display_order = "twilio_sms", "Twilio SMS / MMS", 31
    metadata = ChannelMetadata(
        name=display_name,
        description="通过 Twilio 号码收发短信和彩信",
        homepage="https://www.twilio.com/docs/messaging",
    )
    capabilities = {Cap.SEND_TEXT, Cap.SEND_PHOTO, Cap.SEND_FILE, Cap.SEND_AUDIO, Cap.SEND_VIDEO}
    _Configs = TwilioConfig
    text_limit, file_limit = 1600, 5 * 1024 * 1024
    reconnect_fields = ("account_sid", "auth_token", "from_number", "public_url", "proxy_mode")

    @property
    def auth(self) -> httpx.BasicAuth:
        return httpx.BasicAuth(self.config.account_sid, self.config.auth_token)

    @property
    def api(self) -> str:
        return _ROOT + self.config.account_sid

    async def identify(self) -> ChannelUser:
        url = urlsplit(self.config.public_url)
        if (
            not re.fullmatch(r"AC[0-9a-fA-F]{32}", self.config.account_sid)
            or not self.config.auth_token
            or not _E164.fullmatch(self.config.from_number)
            or url.scheme != "https"
            or not url.hostname
            or url.query
            or url.fragment
            or url.username
        ):
            raise ValueError("请配置 Twilio 账户 SID、令牌、E.164 号码和公开 HTTPS 频道地址")
        response = await self.http.get(
            self.api + "/IncomingPhoneNumbers.json", auth=self.auth, params={"PhoneNumber": self.config.from_number}
        )
        response.raise_for_status()
        numbers = response.json()["incoming_phone_numbers"]
        if not any(
            n.get("phone_number") == self.config.from_number and (n.get("capabilities") or {}).get("sms")
            for n in numbers
        ):
            raise ValueError("号码不属于该账户或尚未启用 SMS")
        return ChannelUser(
            platform=self.channel_id, user_id=self.config.from_number, user_name=self.config.from_number, is_bot=True
        )

    def account_key(self, user: ChannelUser) -> str:
        return self.config.account_sid + "/" + user.user_id

    async def webhook(self, req: Request, *, status: bool = False) -> None:
        if req.headers.get("content-type", "").partition(";")[0].strip() != "application/x-www-form-urlencoded":
            raise HTTPException(415, "回调需要表单编码")
        raw = await body_bytes(req)
        fields: list[tuple[str, str | UploadFile]] = [
            (key, value) for key, value in parse_qsl(raw.decode(), keep_blank_values=True, max_num_fields=256)
        ]
        form = FormData(fields)
        uri = self.config.public_url.rstrip("/") + ("/status" if status else "/webhook")
        if not RequestValidator(self.config.auth_token).validate(uri, form, req.headers.get("X-Twilio-Signature", "")):
            raise HTTPException(403, "无效的 Twilio 签名")
        values = {k: str(v) for k, v in form.items()}
        if values.get("AccountSid") != self.config.account_sid or (
            not status and values.get("To") != self.config.from_number
        ):
            raise HTTPException(403, "短信账户或号码不匹配")
        if status:
            mid = values.get("MessageSid", "")
            if _SID.fullmatch(mid):
                await self.inbox.receipt(mid, values.get("MessageStatus", ""))
        else:
            await self.event(values)

    async def event(self, v: dict[str, str]) -> None:
        sender, mid = v.get("From", ""), v.get("MessageSid", "")
        if not sender or sender == self.config.from_number or not _SID.fullmatch(mid):
            return
        media = []
        for i in range(min(10, int(v.get("NumMedia", "0")))):
            url = v.get(f"MediaUrl{i}", "")
            if not re.fullmatch(re.escape(self.api + "/Messages/" + mid + "/Media/") + r"ME[\da-fA-F]{32}", url):
                continue
            mime = v.get(f"MediaContentType{i}", "")
            media.append(
                MessageSegment(type=media_kind(mime), url=url, file_name=url.rsplit("/", 1)[1], mime_type=mime)
            )
        if v.get("Body") or media:
            await self.accept(
                incoming(self.channel_id, room=sender, user=sender, mid=mid, text=v.get("Body", ""), media=media)
            )

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        for seg in msg.segments:
            if not seg.url:
                continue
            try:
                seg.file_path = await download(
                    self.http,
                    seg.url,
                    channel=self.channel_id,
                    name=seg.file_name,
                    auth=self.auth,
                    allow_public_redirect=True,
                )
            except (httpx.HTTPError, OSError, ValueError) as exc:
                log(f"Twilio 彩信保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
            seg.url = ""
        await self.on_message(msg)

    async def post(self, request: SendRequest, part: Part) -> SendResponse:
        address = request.channel.channel_id
        if not _E164.fullmatch(address):
            raise ValueError("SMS 收件人需要完整 E.164 号码")
        data = {
            "From": self.config.from_number,
            "To": address,
            "StatusCallback": self.config.public_url.rstrip("/") + "/status",
        }
        if part.text:
            data["Body"] = part.text
        if part.file:
            data["MediaUrl"] = await publish(self.channel_id, self.config.public_url, part.file)
        result = await self.http.post(self.api + "/Messages.json", data=data, auth=self.auth)
        result.raise_for_status()
        try:
            receipt: dict[str, Any] = result.json()
        except ValueError as exc:
            raise UnconfirmedDelivery("Twilio 未返回有效消息凭据") from exc
        if not isinstance(receipt, dict) or not _SID.fullmatch(str(receipt.get("sid", ""))):
            raise UnconfirmedDelivery("Twilio 未返回有效消息 ID")
        if receipt.get("status") in ("failed", "undelivered", "canceled"):
            raise ValueError("Twilio 未受理该条消息")
        mid = str(receipt["sid"])
        status = str(receipt.get("status") or "accepted")
        await self.inbox.submitted(mid, status)
        sent = status in {"sent", "delivered", "read"}
        return SendResponse(success=sent, message_id=mid, status=status, outcome=None if sent else "pending")

    @channel_tool()
    async def get_delivery_status(self, message_id: str) -> str:
        """查询 Twilio 最近确认的短信和彩信送达状态。"""
        try:
            return _ok({"message_id": message_id, "status": await self.inbox.receipt_status(message_id) or "unknown"})
        except Exception as exc:
            return _err(str(exc))


def build_router() -> APIRouter:
    router = APIRouter()
    mount_media(router, "twilio_sms")

    @router.post("/webhook")
    @self_authenticated
    async def event(req: Request) -> Response:
        await active(TwilioSmsChannel).webhook(req)
        return Response("<Response/>", media_type="application/xml")

    @router.post("/status")
    @self_authenticated
    async def delivery(req: Request) -> Response:
        await active(TwilioSmsChannel).webhook(req, status=True)
        return Response(status_code=204)

    return router


CHANNEL_CLASS = TwilioSmsChannel
