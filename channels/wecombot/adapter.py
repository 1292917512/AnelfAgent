"""企业微信智能机器人，使用官方长连接收取回调、回复和主动推送。

模型通过标准频道消息看到私聊、群内提及、引用文本和本地附件。
只有正文和实际读取的附件占用动态 token，心跳、回执及临时密钥不进入模型。
会话使用企业微信返回的用户或群 ID，不修改稳定前缀。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import ChannelStatus
from agent.channel.schemas import (
    AdapterMessage,
    ChannelType,
    ChannelUser,
    HealthStatus,
    SegmentType,
    SendRequest,
    SendResponse,
)
from channels._shared.messaging import Part, parts
from channels._shared.service_channel import ServiceChannel
from core.log import log

from .config import WeComBotConfig
from .connection import BotSocket, Frame
from .events import parse_message
from .media import FILE_LIMIT, download, media_type, upload


def _key(room: str, mid: str) -> str:
    return json.dumps([room, mid], separators=(",", ":"))


class WeComBotChannel(ServiceChannel[WeComBotConfig]):
    channel_id, display_name, display_order = "wecombot", "企业微信智能机器人", 21
    metadata = ChannelMetadata(
        name="企业微信智能机器人",
        description="智能机器人长连接，支持单聊、群内 @、附件和主动推送",
        homepage="https://developer.work.weixin.qq.com/document/path/101463",
    )
    capabilities = {
        Cap.SEND_TEXT,
        Cap.REPLY_TO,
        Cap.SEND_PHOTO,
        Cap.SEND_FILE,
        Cap.SEND_VIDEO,
        Cap.SEND_VOICE,
    }
    _Configs = WeComBotConfig
    reconnect_fields = ("bot_id", "secret", "proxy_mode")
    file_limit = FILE_LIMIT
    text_limit = 20480

    def __init__(self) -> None:
        self._socket: BotSocket | None = None
        self._reader: asyncio.Task[None] | None = None
        self._uploads = asyncio.Semaphore(2)
        self._groups: set[str] = set()
        self._detail = ""
        super().__init__()

    async def identify(self) -> ChannelUser:
        self._detail = ""
        bot_id = self.config.bot_id.strip()
        if not bot_id or not self.config.secret.strip():
            self._detail = "请填写企业微信智能机器人的 Bot ID 和长连接 Secret"
            raise ValueError(self._detail)
        return ChannelUser(
            platform=self.channel_id,
            user_id=bot_id,
            user_name=self.config.bot_name.strip() or self.display_name,
            is_bot=True,
        )

    async def connect_events(self) -> None:
        socket = BotSocket()
        try:
            await socket.connect(self.config)
        except Exception as exc:
            self._detail = str(exc) if isinstance(exc, RuntimeError) else f"企业微信订阅失败 ({type(exc).__name__})"
            raise RuntimeError(self._detail) from None
        self._socket = socket
        self._reader = asyncio.create_task(self._listen(socket), name="wecombot-receiver")

    async def _listen(self, socket: BotSocket) -> None:
        try:
            replaced = await socket.run(self.event)
        except Exception as exc:
            replaced = False
            log(f"企业微信接收连接异常 ({type(exc).__name__})", "WARNING", tag="通道")
        if self._socket is not socket:
            return
        if replaced:
            # 同一个 Bot ID 只允许一个实例。主动退让，避免两个看门狗反复相互挤下线。
            self._detail = "同一机器人已被其他实例接管，请确认仅有一个实例后手动启动"
            log(self._detail, "WARNING", tag="通道")
            self._reader = None
            await self.stop()
        else:
            self._detail = "企业微信长连接中断，等待频道监督器恢复"
            self._status = ChannelStatus.ERROR
            await socket.close()

    async def disconnect_events(self) -> None:
        socket, self._socket = self._socket, None
        task, self._reader = self._reader, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if socket is not None:
            await socket.close()
        self._groups.clear()

    def is_known_group(self, target_id: str) -> bool:
        return target_id in self._groups

    def get_status_info(self) -> dict[str, Any]:
        info = super().get_status_info()
        online = self.status == ChannelStatus.RUNNING and self._socket is not None and self._socket.online
        info.update(online=online, detail=self._detail or ("企业微信已订阅" if online else self.status.value))
        return info

    async def transport_health(self) -> HealthStatus:
        info = self.get_status_info()
        return HealthStatus(healthy=info["online"], detail=info["detail"], last_error=self._detail or None)

    async def event(self, req_id: str, body: Frame) -> None:
        parsed = parse_message(body, self.config)
        if parsed is None:
            return
        message, downloads = parsed
        room = message.channel.channel_id
        if message.channel.channel_type == ChannelType.GROUP and room not in self._groups:
            await self.inbox.remember("group/" + room, "1")
            self._groups.add(room)
        key = _key(room, message.message_id)
        now = time.time()
        await self.inbox.remember_once("reply/" + key, req_id, now + 86400)
        if downloads:
            await self.inbox.remember_once("media/" + key, json.dumps(downloads), now + 300)
        await self.accept(message, message.message_id)

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        media = [seg for seg in msg.segments if seg.type != SegmentType.TEXT]
        if media:
            key = _key(msg.channel.channel_id, msg.message_id)
            saved = await self.inbox.transient("media/" + key)
            sources = json.loads(saved) if saved else []
            for segment, (url, aeskey) in zip(media, sources, strict=False):
                try:
                    await download(self.http, segment, url, aeskey)
                except Exception as exc:
                    log(f"企业微信附件下载失败 ({type(exc).__name__})", "WARNING", tag="通道")
            if any(not item.file_path for item in media):
                msg.content += "（部分附件已失效或下载失败）"
        await self.on_message(msg)

    def plan(self, request: SendRequest) -> list[Part]:
        if not request.channel.channel_id.strip():
            raise ValueError("企业微信目标 userid 或 chatid 不能为空")
        result: list[Part] = []
        for part in parts(request, self.text_limit, self.file_limit, markdown=True, measure=lambda s: len(s.encode())):
            if part.text:
                result.append(Part(part.text))
            if part.file:
                media_type(part)
                result.append(Part("", part.file, part.kind, part.mime))
        return result

    async def post(self, request: SendRequest, part: Part) -> SendResponse:
        socket = self._socket
        if socket is None or not socket.online:
            raise ConnectionError("企业微信长连接未就绪")
        room = request.channel.channel_id
        if part.file:
            kind = media_type(part)
            async with self._uploads:
                media_id = await upload(socket, part.file, kind)
            body: Frame = {"msgtype": kind, kind: {"media_id": media_id}}
        else:
            body = {"msgtype": "markdown", "markdown": {"content": part.text}}
        rid = None
        if request.reply_to:
            rid = await self.inbox.transient("reply/" + _key(room, request.reply_to), consume=True)
        if rid:
            ack = await socket.request("aibot_respond_msg", body, req_id=rid)
        else:
            group = request.channel.channel_type == ChannelType.GROUP or self.is_known_group(room)
            if not group and await self.inbox.target("group/" + room):
                self._groups.add(room)
                group = True
            ack = await socket.request("aibot_send_msg", {"chatid": room, "chat_type": 2 if group else 1, **body})
        mid = ack.get("msgid")
        return SendResponse(success=True, message_id=mid if isinstance(mid, str) and mid else None,
                            methods=["reply" if rid else "push"])


CHANNEL_CLASS = WeComBotChannel
