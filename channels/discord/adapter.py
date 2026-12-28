"""通过 Discord Gateway 与 REST API 收发消息。

模型在入站消息中看到核实的引用、变更和附件 ID，按需通过频道工具重新取回文件。
Token 增量限于原话摘要和附件提示，省去历史中的临时签名链接。
缓存只随对话和已启用频道的工具清单变化，运行状态不进入稳定前缀。
"""

from __future__ import annotations

import asyncio
import math
import time
from contextlib import closing
from typing import Any, Literal, TypedDict
from urllib.parse import urlsplit

import aiohttp
import discord

from agent.channel import async_network_client, get_proxy_url
from agent.channel.base import BaseChannel, ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import ChannelStatus, _err, _ok
from agent.channel.dedup import MessageDedup
from agent.channel.media import MAX_DOWNLOAD_SIZE
from agent.channel.schemas import (
    AdapterMessage,
    ChannelInfo,
    ChannelType,
    ChannelUser,
    HealthStatus,
    SendRequest,
    SendResponse,
)
from agent.channel.tool_bridge import channel_tool
from agent.channel.utils.formatter import utf16_length
from channels._shared.attachments import download
from channels._shared.messaging import UnconfirmedDelivery, send_parts
from channels._shared.ordering import ChatOrder
from core.log import log
from core.tool_errors import ErrorCause, error_from_exception, tool_error

from .config import DiscordConfig
from .messages import SERVER_PREFIX, Delivery, deliveries, inbound, snowflake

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
        self._incoming = ChatOrder()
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
        async with self._incoming.enter(message.channel.id):
            if self._client is not client or self._status == ChannelStatus.ERROR or self._seen.is_duplicate(key):
                return
            try:
                if change != "recall":
                    await self._resolve_quote(message, parsed, self_id)
                if self._client is not client:
                    self._seen.discard(key)
                    return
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
    async def _resolve_quote(message: discord.Message, parsed: AdapterMessage, self_id: int) -> None:
        """只补取同频道、未解析的原话，超时或删除不阻断正在接收的消息。"""
        ref = message.reference
        if not parsed.reply_to_id or not ref or ref.resolved is not None or ref.cached_message is not None:
            return
        try:
            async with asyncio.timeout(3):
                original = await message.channel.fetch_message(int(parsed.reply_to_id))
        except (TimeoutError, discord.DiscordException, aiohttp.ClientError, OSError) as exc:
            log(f"Discord 无法补取原消息: {type(exc).__name__}", "DEBUG", tag="通道")
            return
        if original.channel.id != message.channel.id or original.id != ref.message_id:
            return
        parsed.reply_content = original.content[:300]
        if original.author.id == self_id and parsed.channel.channel_type == ChannelType.GROUP:
            parsed.addressed_by = "reply"
            parsed.is_to_me = parsed.trigger_mind = True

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
        if room.id != target:
            raise ValueError("Discord 返回的频道与请求不一致")
        parent = getattr(room, "parent_id", None)
        if target != base and (not isinstance(room, discord.Thread) or parent != base):
            raise ValueError("Discord 话题不属于目标频道")
        if not self.config.permits(room.guild.id, room.id, parent):
            raise ValueError("Discord 频道不在允许范围内")
        return room

    async def forward_message(self, request: SendRequest) -> SendResponse:
        try:
            address = request.channel.channel_id
            client = self._connected()
            if self.is_known_group(address) != (request.channel.channel_type == ChannelType.GROUP):
                raise ValueError("Discord 目标与会话类型不一致")
            if request.extra.get("session_id") not in (None, "", address):
                raise ValueError("Discord 话题应使用其独立频道目标")
            room = await self._target(address, request.thread_id)
            guild = getattr(room, "guild", None)
            plan = deliveries(request, getattr(guild, "filesize_limit", 10 * 1024 * 1024),
                              max(1, min(2000, self.config.message_max_length)))
            ref = room.get_partial_message(snowflake(request.reply_to)).to_reference() if request.reply_to else None
        except Exception as exc:
            return SendResponse(success=False, error=str(exc))

        async def post(item: Delivery) -> SendResponse:
            nonlocal ref
            if self._connected() is not client:
                raise RuntimeError("Discord 连接已切换，后续消息未发送")
            mentions = discord.AllowedMentions(everyone=False, roles=False, replied_user=False,
                                               users=[discord.Object(id=uid) for uid in item.mentions])
            options: _SendOptions = {"silent": request.silent, "allowed_mentions": mentions}
            if ref is not None:
                options["reference"] = ref
            try:
                if item.file is None:
                    sent = await room.send(item.text, **options)
                else:
                    with closing(discord.File(item.file)) as attachment:
                        sent = await room.send(item.text or None, file=attachment, **options)
            except (discord.DiscordServerError, aiohttp.ClientError) as exc:
                raise UnconfirmedDelivery("Discord 未确认提交") from exc
            submitted = request.reply_to if ref is not None else None
            ref = None
            return SendResponse(success=True, message_id=str(sent.id), submitted_reply_to=submitted)

        return await send_parts(plan, post)

    @channel_tool()
    async def download_file(self, chat_id: str, message_id: str, file_id: str) -> str:
        """按原消息位置刷新 Discord 附件并下载到本地。

        Args:
            chat_id: 原会话地址，服务器频道或话题使用 channel.<ID>，私聊使用用户 ID。
            message_id: 原始消息 ID。
            file_id: 对应附件的 media_file_id。
        """
        try:
            mid, fid = snowflake(message_id), snowflake(file_id)
            room = await self._target(chat_id)
            original = await room.fetch_message(mid)
            if original.id != mid or original.channel.id != room.id:
                return tool_error("Discord 原消息与会话不匹配", cause=ErrorCause.NOT_FOUND)
            file = next((a for a in original.attachments if a.id == fid), None)
            if file is None:
                return tool_error("Discord 原消息中已无该附件", cause=ErrorCause.NOT_FOUND)
            if not 0 < file.size <= MAX_DOWNLOAD_SIZE:
                return tool_error("Discord 附件为空或超过下载上限", retryable=False)
            loc = urlsplit(file.url)
            if (loc.scheme != "https" or loc.hostname not in {"cdn.discordapp.com", "media.discordapp.net"}
                    or loc.username is not None or loc.port not in (None, 443)):
                return tool_error("Discord 未返回可用附件地址", retryable=False)
            async with async_network_client(proxy_mode=self.config.proxy_mode, timeout=30) as client:
                path = await download(client, file.url, channel=self.channel_id, name=file.filename,
                                      expected_size=file.size)
            return _ok({"file_path": path, "size": file.size, "file_id": str(file.id)})
        except discord.NotFound:
            return tool_error("Discord 原消息已不可用", cause=ErrorCause.NOT_FOUND)
        except ValueError as exc:
            return error_from_exception(exc, action="核对 Discord 附件")
        except Exception as exc:
            return tool_error(f"未能取回 Discord 附件 ({type(exc).__name__})", cause=ErrorCause.NETWORK)

    @channel_tool()
    async def edit_message(self, chat_id: str, message_id: str, text: str, **kwargs: Any) -> str:
        """编辑机器人在当前会话中已发的消息。"""
        try:
            if not text.strip() or utf16_length(text) > 2000:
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
