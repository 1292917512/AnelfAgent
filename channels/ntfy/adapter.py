"""ntfy 主题订阅、缓存补投和附件发布。

模型看到主题内的消息和附件名，以发布者未披露身份的主题消息呈现。
正文与打开的媒体增加动态 token；游标、凭据和保活事件在本地处理。
稳定前缀不变。
"""

import asyncio
import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.schemas import AdapterMessage, ChannelUser, HealthStatus, MessageSegment, SendRequest
from channels._shared.attachments import download
from channels._shared.incoming import incoming, media_kind
from channels._shared.messaging import Part, UnconfirmedDelivery
from channels._shared.receiver import ReceivingChannel
from core.log import log

from .config import NtfyConfig


class NtfyChannel(ReceivingChannel[NtfyConfig]):
    channel_id, display_name, display_order = "ntfy", "ntfy", 35
    metadata = ChannelMetadata(
        name="ntfy", description="通过独立的订阅和发布主题收发通知", homepage="https://docs.ntfy.sh/"
    )
    capabilities = {Cap.SEND_TEXT, Cap.SEND_FILE, Cap.SEND_PHOTO, Cap.SEND_VIDEO, Cap.SEND_AUDIO}
    _Configs = NtfyConfig
    _last_truncated: str = ""
    text_limit, file_limit = 1024, 15 * 1024 * 1024
    reconnect_fields = ("server", "input_topic", "output_topic", "token", "proxy_mode")

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.config.token} if self.config.token else {}

    async def identify(self) -> ChannelUser:
        cfg = self.config
        u = urlsplit(cfg.server)
        if (
            not u.hostname
            or u.username
            or u.query
            or u.fragment
            or (u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")))
            or cfg.input_topic == cfg.output_topic
            or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", x) for x in (cfg.input_topic, cfg.output_topic))
        ):
            raise ValueError("请设置 ntfy 服务和两个独立且有效的收发主题")
        return ChannelUser(platform=self.channel_id, user_id=cfg.output_topic, user_name=cfg.nickname, is_bot=True)

    def account_key(self, user: ChannelUser) -> str:
        return self.config.server + "/" + self.config.input_topic + "/" + user.user_id

    def is_known_group(self, target_id: str) -> bool:
        return target_id in (self.config.input_topic, self.config.output_topic)

    async def transport_health(self) -> HealthStatus:
        status = await super().transport_health()
        if self._last_truncated:
            status.detail += f" · 上次补读被服务器截断 {self._last_truncated}，此前的消息可能缺失"
        return status

    async def receive(self) -> None:
        self._last_truncated = await self.inbox.target("last-truncated") or ""
        saved = await self.inbox.target("since")
        if not saved:
            saved = str(int(time.time()))
            await self.inbox.remember("since", saved)
        async with self.http.stream(
            "GET",
            self.config.server.rstrip("/") + "/" + self.config.input_topic + "/json",
            headers=self.headers,
            params={"since": saved},
            timeout=httpx.Timeout(90, connect=15),
        ) as response:
            response.raise_for_status()
            if response.headers.get("X-Messages-Truncated") == "1":
                self._last_truncated = time.strftime("%Y-%m-%d %H:%M:%S %z")
                await self.inbox.remember("last-truncated", self._last_truncated)
                log("ntfy 服务端缓存已截断，较早消息无法补取", "WARNING", tag="通道")
            self.connected()
            async for line in response.aiter_lines():
                if line:
                    await self.event(json.loads(line))

    async def event(self, obj: dict[str, Any]) -> None:
        if obj.get("event") != "message" or obj.get("topic") != self.config.input_topic or not obj.get("id"):
            return
        text = "\n".join(str(obj[k]) for k in ("title", "message") if obj.get(k))
        item = obj.get("attachment") or {}
        media = (
            [
                MessageSegment(
                    type=media_kind(item.get("type", "")),
                    url=item["url"],
                    file_name=item.get("name") or "attachment",
                    mime_type=item.get("type", ""),
                )
            ]
            if item.get("url")
            else []
        )
        if text or media:
            await self.accept(
                incoming(
                    self.channel_id,
                    room=obj["topic"],
                    user="topic." + obj["topic"],
                    username="主题发布者",
                    mid=obj["id"],
                    text=text,
                    group=True,
                    media=media,
                    mentioned=bool(re.search(r"(?<!\w)@" + re.escape(self.config.nickname) + r"(?!\w)", text, re.I)),
                    require_mention=self.config.require_mention,
                    percent=self.config.unmentioned_trigger_percent,
                    timestamp=float(obj["time"]),
                )
            )
        await self.inbox.remember("since", str(obj["id"]))

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        prefix = self.config.server.rstrip("/") + "/file/"
        for seg in msg.segments:
            if seg.url.startswith(prefix) and re.fullmatch(r"[A-Za-z0-9_.-]+", seg.url[len(prefix) :]):
                try:
                    seg.file_path = await download(
                        self.http, seg.url, channel=self.channel_id, name=seg.file_name, headers=self.headers
                    )
                except (ValueError, OSError, httpx.HTTPError) as exc:
                    log(f"ntfy 附件保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
        await self.on_message(msg)

    async def post(self, request: SendRequest, part: Part) -> str:
        if not self.is_known_group(request.channel.channel_id):
            raise ValueError("ntfy 目标未配置")
        base = self.config.server.rstrip("/")
        topic = self.config.output_topic
        if part.file:
            params = {"filename": part.file.name}
            if part.text:
                params["message"] = part.text
            res = await self.http.put(
                base + "/" + topic,
                params=params,
                headers=self.headers,
                content=await asyncio.to_thread(part.file.read_bytes),
            )
        else:
            res = await self.http.post(base + "/", json={"topic": topic, "message": part.text}, headers=self.headers)
        res.raise_for_status()
        try:
            out = res.json()
        except ValueError as exc:
            raise UnconfirmedDelivery("ntfy 未返回有效的发布结果") from exc
        if not isinstance(out, dict) or out.get("topic") != topic or not out.get("id"):
            raise UnconfirmedDelivery("ntfy 未返回目标主题的消息回执")
        return str(out["id"])


CHANNEL_CLASS = NtfyChannel
