"""通过 Discord Gateway 与 REST API 收发消息。

模型在标准入站消息中看到私聊、服务器文字频道、话题和可核验的消息变更，各自按原目标回复。
仅对被选中的消息发起推理，SDK 心跳、重连和限流不产生 token。
连接状态与回执留在适配器，提示词稳定前缀不变。
"""

from __future__ import annotations

import asyncio
import math
import time
from contextlib import closing
from typing import Any, Literal, TypedDict

import discord

from agent.channel import get_proxy_url
from agent.channel.base import BaseChannel, ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import ChannelStatus, _err, _ok
from agent.channel.dedup import MessageDedup
from agent.channel.schemas import ChannelInfo, ChannelType, ChannelUser, HealthStatus, SendRequest, SendResponse
from agent.channel.tool_bridge import channel_tool
from core.log import log

from .config import DiscordConfig
from .messages import SERVER_PREFIX, deliveries, inbound, snowflake

GuildChat = discord.TextChannel | discord.Thread | discord.VoiceChannel | discord.StageChannel
Chat = GuildChat | discord.DMChannel


class _SendOptions(TypedDict, total=False):
    reference: discord.MessageReference
    silent: bool
    allowed_mentions: discord.AllowedMentions


class _Gateway(discord.Client):
    def __init__(self, owner: DiscordChannel) -> None:
        cfg = owner.config
        intents = discord.Intents.none()
        intents.guilds = intents.guild_messages = intents.dm_messages = True
        intents.message_content = cfg.message_content_intent
        proxy = get_proxy_url("https://discord.com", cfg.proxy_mode)
        if proxy and not proxy.startswith(("http://", "https://")):
            raise ValueError("Discord SDK 需要 HTTP(S) 代理地址")
        super().__init__(intents=intents, proxy=proxy, allowed_mentions=discord.AllowedMentions.none(),
                         chunk_guilds_at_startup=False)
        self.owner = owner

    async def on_ready(self) -> None:
        self.owner.connection_changed(self, True)

    async def on_resumed(self) -> None:
        self.owner.connection_changed(self, True)

    async def on_disconnect(self) -> None:
        self.owner.connection_changed(self, False)

    async def on_message(self, message: discord.Message) -> None:
        if self.owner._client is self and self.user:
            await self.owner.accept(self, message, self.user.id)

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if self.owner._client is not self or not self.user or not after.edited_at:
            return
        if (before.content, before.attachments) != (after.content, after.attachments):
            await self.owner.accept(self, after, self.user.id, change="edit")

    async def on_message_delete(self, message: discord.Message) -> None:
        if self.owner._client is self and self.user:
            await self.owner.accept(self, message, self.user.id, change="recall")


class DiscordChannel(BaseChannel[DiscordConfig]):
    channel_id = "discord"
    display_name = "Discord"
    display_order = 24
    capabilities = {Cap.SEND_TEXT, Cap.SEND_PHOTO, Cap.SEND_AUDIO, Cap.SEND_VIDEO, Cap.SEND_FILE, Cap.REPLY_TO,
                    Cap.EDIT_MESSAGE, Cap.DELETE_MESSAGE, Cap.MESSAGE_REACTION, Cap.LIST_KNOWN_CHATS, Cap.GET_CHAT_INFO}
    metadata = ChannelMetadata(name="Discord", description="机器人私聊、服务器文字频道与话题",
                               homepage="https://docs.discord.com/developers/events/gateway", tags=["chat", "bot"])
    _Configs = DiscordConfig

    def __init__(self) -> None:
        self._client: _Gateway | None = None
        self._task: asyncio.Task[None] | None = None
        self._seen = MessageDedup(ttl_seconds=3600, max_size=8192)
        self._known_chats: dict[str, dict[str, str]] = {}
        self._lock = asyncio.Lock()
        self._incoming = asyncio.Lock()
        self._active: DiscordConfig | None = None
        super().__init__()

    async def start(self) -> None:
        async with self._lock:
            if self._client is not None:
                return
            self._status = ChannelStatus.STARTING
            try:
                if not self.config.bot_token.strip():
                    raise ValueError("请配置 Discord Bot Token")
                client = _Gateway(self)
                self._client, self._active = client, self.config
                async with asyncio.timeout(30):
                    await client.login(self.config.bot_token.strip())
                    self._task = asyncio.create_task(self._connect(client), name="discord-gateway")
                    ready = asyncio.create_task(client.wait_until_ready())
                    try:
                        await asyncio.wait((ready, self._task), return_when=asyncio.FIRST_COMPLETED)
                        if self._task.done():
                            await self._task
                            raise RuntimeError("Discord Gateway 在 READY 前已退出")
                        await ready
                        self._status = ChannelStatus.RUNNING
                    finally:
                        ready.cancel()
                        await asyncio.gather(ready, return_exceptions=True)
            except (Exception, asyncio.CancelledError):
                await self._close()
                self._status = ChannelStatus.ERROR
                raise

    async def _connect(self, client: _Gateway) -> None:
        try:
            await client.connect(reconnect=True)
        except Exception as exc:
            log(f"Discord Gateway 连接结束: {type(exc).__name__}", "WARNING", tag="通道")
            if self._status == ChannelStatus.STARTING:
                raise
        finally:
            if self._client is client:
                self._status = ChannelStatus.ERROR

    def connection_changed(self, client: _Gateway, connected: bool) -> None:
        if self._client is client and self._status != ChannelStatus.ERROR:
            self._status = ChannelStatus.RUNNING if connected else ChannelStatus.RECONNECTING

    def _on_config_changed(self, key: str, value: Any) -> None:
        super()._on_config_changed(key, value)
        if self._active and any(getattr(self._active, k) != getattr(self.config, k)
                                for k in ("bot_token", "message_content_intent", "proxy_mode")):
            self._status = ChannelStatus.ERROR

    async def _close(self) -> None:
        client, task = self._client, self._task
        self._client = self._task = self._active = None
        try:
            if client is not None:
                await client.close()
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def stop(self) -> None:
        async with self._lock:
            await self._close()
            self._known_chats.clear()
            self._status = ChannelStatus.STOPPED

    async def accept(
        self, client: _Gateway, message: discord.Message, self_id: int, *,
        change: Literal["edit", "recall"] | None = None,
    ) -> None:
        parsed = inbound(message, self_id, self.config)
        if parsed is None:
            return
        if change == "edit":
            if not message.edited_at:
                return
            parsed.timestamp = message.edited_at.timestamp()
            parsed.mark_revision(change, f"edit:{message.id}:{message.edited_at.isoformat()}")
        elif change == "recall":
            parsed.timestamp = time.time()
            parsed.content = "消息已删除"
            parsed.segments.clear()
            parsed.reply_content = ""
            parsed.mark_revision(change, f"recall:{message.id}")
        key = parsed.revision.event_id if parsed.revision else parsed.message_id
        async with self._incoming:
            if self._client is not client or self._status == ChannelStatus.ERROR or self._seen.is_duplicate(key):
                return
            try:
                await self.on_message(parsed)
            except (Exception, asyncio.CancelledError):
                self._seen.discard(key)
                raise
            chat = parsed.channel
            self._known_chats[chat.channel_id] = {"chat_id": chat.channel_id, "chat_name": chat.channel_name,
                                                 "channel_type": chat.channel_type.value}
            if len(self._known_chats) > 2048:
                self._known_chats.pop(next(iter(self._known_chats)))

    @staticmethod
    def is_known_group(target_id: str) -> bool:
        return target_id.startswith(SERVER_PREFIX)

    def _connected(self) -> _Gateway:
        if not self._client or self.status != ChannelStatus.RUNNING:
            raise RuntimeError("Discord 未就绪")
        return self._client

    async def _target(self, address: str, thread: int | None = None) -> Chat:
        client = self._connected()
        if not self.is_known_group(address):
            if not self.config.allow_dms or thread is not None:
                raise ValueError("Discord 私聊目标或话题不可用")
            return await client.create_dm(discord.Object(id=snowflake(address)))
        base = snowflake(address.removeprefix(SERVER_PREFIX))
        target = thread if thread is not None else base
        room = client.get_channel(target) or await client.fetch_channel(target)
        if not isinstance(room, (discord.Thread, discord.TextChannel, discord.VoiceChannel, discord.StageChannel)):
            raise ValueError("目标不是可发言的 Discord 文字频道或话题")
        parent = getattr(room, "parent_id", None)
        if target != base and (not isinstance(room, discord.Thread) or parent != base):
            raise ValueError("Discord 话题不属于目标频道")
        if not self.config.permits(room.guild.id, room.id, parent):
            raise ValueError("Discord 频道不在允许范围内")
        return room

    async def forward_message(self, request: SendRequest) -> SendResponse:
        ids: list[str] = []
        try:
            address = request.channel.channel_id
            if self.is_known_group(address) != (request.channel.channel_type == ChannelType.GROUP):
                raise ValueError("Discord 目标与会话类型不一致")
            if request.extra.get("session_id") not in (None, "", address):
                raise ValueError("Discord 话题应使用其独立频道目标")
            room = await self._target(address, request.thread_id)
            guild = getattr(room, "guild", None)
            plan = deliveries(request, getattr(guild, "filesize_limit", 10 * 1024 * 1024),
                              max(1, min(2000, self.config.message_max_length)))
            ref = room.get_partial_message(snowflake(request.reply_to)).to_reference() if request.reply_to else None
            for item in plan:
                mentions = discord.AllowedMentions(everyone=False, roles=False, replied_user=False,
                                                   users=[discord.Object(id=uid) for uid in item.mentions])
                options: _SendOptions = {"silent": request.silent, "allowed_mentions": mentions}
                if ref is not None:
                    options["reference"] = ref
                if item.path is None:
                    sent = await room.send(item.text, **options)
                else:
                    with closing(discord.File(item.path)) as attachment:
                        sent = await room.send(item.text or None, file=attachment, **options)
                ids.append(str(sent.id))
                ref = None
            return SendResponse(success=True, message_id=ids[0], message_ids=ids)
        except Exception as exc:
            return SendResponse(success=False, error=str(exc), message_id=ids[0] if ids else None, message_ids=ids)

    @channel_tool()
    async def edit_message(self, chat_id: str, message_id: str, text: str, **kwargs: Any) -> str:
        """编辑机器人在当前会话中已发的消息。"""
        try:
            if not text.strip() or len(text) > 2000:
                raise ValueError("编辑文本需为 1 至 2000 个字符")
            room = await self._target(chat_id)
            edited = await room.get_partial_message(snowflake(message_id)).edit(content=text, allowed_mentions=discord.AllowedMentions.none())
            return _ok({"message_id": str(edited.id)})
        except Exception as exc:
            return _err(str(exc))

    @channel_tool(sensitive=True)
    async def delete_message(self, chat_id: str, message_id: str, **kwargs: Any) -> str:
        """删除指定会话内机器人的一条消息。"""
        try:
            room = await self._target(chat_id)
            original = await room.fetch_message(snowflake(message_id))
            if original.author != self._connected().user:
                raise ValueError("只可删除本机器人发出的消息")
            await original.delete()
            return _ok({"message_id": message_id})
        except Exception as exc:
            return _err(str(exc))

    async def set_message_reaction(self, chat_id: str, message_id: str, emoji: str = "👍", on: bool = True) -> bool:
        try:
            client = self._connected()
            room = await self._target(chat_id)
            msg = room.get_partial_message(snowflake(message_id))
            if on:
                await msg.add_reaction(emoji)
            elif client.user:
                await msg.remove_reaction(emoji, client.user)
            else:
                return False
            return True
        except Exception as exc:
            log(f"Discord 表情操作失败: {type(exc).__name__}", "DEBUG", tag="通道")
            return False

    async def get_self_info(self) -> ChannelUser:
        user = self._connected().user
        if user is None:
            raise RuntimeError("Discord 尚未识别机器人")
        return ChannelUser(platform=self.channel_id, user_id=str(user.id), user_name=user.display_name,
                           is_bot=True, avatar=str(user.display_avatar.url))

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        room = await self._target(channel_id)
        private = isinstance(room, discord.DMChannel)
        return ChannelInfo(channel_id=channel_id, channel_name=str(room),
                           channel_type=ChannelType.PRIVATE if private else ChannelType.GROUP,
                           description=getattr(room, "topic", "") or "")

    @channel_tool()
    async def get_chat_info(self, chat_id: str) -> str:
        """查询 Discord 原会话的名称和类型。"""
        try:
            return _ok((await self.get_channel_info(chat_id)).model_dump(mode="json"))
        except Exception as exc:
            return _err(str(exc))

    @channel_tool()
    async def message_reaction(self, chat_id: str, message_id: str, emoji: str, on: bool = True) -> str:
        """添加或撤下本机器人的表情回应。"""
        if await self.set_message_reaction(chat_id, message_id, emoji, on):
            return _ok({"message_id": message_id})
        return _err("Discord 表情操作失败")

    async def health_check(self) -> HealthStatus:
        ready = bool(self._client and self._client.is_ready() and self.status == ChannelStatus.RUNNING)
        latency = self._client.latency if self._client else math.nan
        return HealthStatus(healthy=ready, detail=self.status.value,
                            latency_ms=latency * 1000 if math.isfinite(latency) else None)


CHANNEL_CLASS = DiscordChannel
