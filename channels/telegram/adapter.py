"""Telegram Bot 频道 —— 基于 python-telegram-bot 的模块化适配器。

继承 BaseChannel，声明完整能力集，每个能力方法自动注册为 EntityRegistry 工具。
长轮询模式，在独立线程中运行自己的 asyncio 事件循环。
模型通过独立的话题历史收到文本和媒体，每条消息按原有内容计量。
话题路由和群聊触发策略不改变提示词稳定前缀。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Dict, Set

from agent.channel.base import BaseChannel, ChannelMetadata
from agent.channel.channel_types import ChannelCapability, ChannelStatus, _err, _ok
from agent.channel.schemas import (
    AdapterMessage,
    ChannelInfo,
    ChannelType,
    ChannelUser,
    ChannelUserRole,
    HealthStatus,
    SendRequest,
    SendResponse,
)
from agent.channel.tool_bridge import channel_tool
from agent.channel.utils.formatter import format_exception as _fmt_exc
from agent.messages import parse_entity_scope
from core.log import log
from core.tool_errors import ErrorCause, tool_error

from . import send as tg_send
from .config import TelegramConfig
from .delivery import deliver_reply
from .errors import unconfirmed_send
from .helpers import build_thread_params, outbound_thread
from .media import MediaReceiver
from .runtime import TelegramRuntime
from .types import ThreadSpec

if TYPE_CHECKING:
    from telegram import Bot, ChatFullInfo
    from telegram.ext import Application


def _sent(chat_id: str, mid: int, *, thread: ThreadSpec | None, reply_to_message_id: int | None = None) -> str:
    """只回报实际向 Bot API 提交的锚点和话题。"""
    data: dict[str, Any] = {"message_id": mid, "chat_id": chat_id}
    if thread and thread.id is not None:
        data["submitted_thread"] = str(thread.id)
    if reply_to_message_id:
        data["submitted_reply_to"] = str(reply_to_message_id)
    return _ok(data)


def _send_error(exc: Exception) -> str:
    return _err(_fmt_exc(exc), {"outcome": "unknown"} if unconfirmed_send(exc) else None)


class TelegramAdapter(BaseChannel[TelegramConfig]):
    """Telegram Bot 频道（独立线程运行）。"""

    _entity_description = "Telegram Bot 频道"

    metadata = ChannelMetadata(
        name="Telegram",
        description="基于 python-telegram-bot 的 Telegram Bot 频道",
        version="1.0.0",
        author="AnelfAgent",
        tags=["telegram", "chat", "bot"],
    )
    _Configs = TelegramConfig

    def __init__(self) -> None:
        self._receiver: MediaReceiver | None = None
        self._runtime = TelegramRuntime(self.get_config, self._install_handlers, self._set_status, self._drain_inbound)
        self._known_chats: OrderedDict[str, dict] = OrderedDict()
        super().__init__()

    channel_id = "telegram"

    display_name = "Telegram"

    display_order = 22

    capabilities: Set[ChannelCapability] = {
        # 发送类
        ChannelCapability.SEND_TEXT,
        ChannelCapability.SEND_PHOTO,
        ChannelCapability.SEND_VIDEO,
        ChannelCapability.SEND_AUDIO,
        ChannelCapability.SEND_VOICE,
        ChannelCapability.SEND_FILE,
        ChannelCapability.SEND_LOCATION,
        ChannelCapability.SEND_ANIMATION,
        ChannelCapability.SEND_CONTACT,
        ChannelCapability.SEND_POLL,
        # 消息操作
        ChannelCapability.EDIT_MESSAGE,
        ChannelCapability.DELETE_MESSAGE,
        ChannelCapability.FORWARD_MESSAGE,
        ChannelCapability.PIN_MESSAGE,
        ChannelCapability.UNPIN_MESSAGE,
        # 信息查询
        ChannelCapability.GET_CHAT_INFO,
        ChannelCapability.GET_CHAT_ADMINS,
        ChannelCapability.LIST_KNOWN_CHATS,
        # 群管理
        ChannelCapability.BAN_USER,
        ChannelCapability.UNBAN_USER,
        ChannelCapability.SET_CHAT_TITLE,
        ChannelCapability.SET_CHAT_DESCRIPTION,
        # 高级
        ChannelCapability.REPLY_TO,
        ChannelCapability.INLINE_KEYBOARD,
    }

    def _set_status(self, status: ChannelStatus) -> None:
        self._status = status

    def get_status_info(self) -> Dict[str, Any]:
        info = super().get_status_info()
        runtime = self._runtime
        if runtime.username:
            info["bot_username"] = f"@{runtime.username}"
        if runtime.bot_id:
            info["bot_id"] = runtime.bot_id
        if runtime.error:
            info["error"] = runtime.error
        if self._status == ChannelStatus.RUNNING:
            # 仅入站退化时，出站工具仍可使用独立连接池。
            poll = runtime.polling_health()
            info.update(
                status=poll.status.value, last_poll_at=poll.last_success_at,
                online=poll.status == ChannelStatus.RUNNING, detail=poll.detail or f"@{runtime.username} 在线",
            )
        else:
            info.update(online=False, detail=runtime.error or "未连接")
        return info

    typing_interval = 4.0

    async def set_typing(self, chat_id: str, session_id: str, *, active: bool) -> None:
        """Telegram 以停止刷新结束输入状态，发出消息时由客户端立即清除。"""
        if active:
            thread = outbound_thread({"session_id": session_id})
            await self._runtime.call(lambda bot: tg_send.send_chat_action(bot, chat_id, "typing", thread=thread))

    async def start(self) -> None:
        await self._runtime.start()

    async def stop(self) -> None:
        await self._runtime.stop()

    def _install_handlers(self, app: Application) -> None:
        from telegram.ext import CallbackQueryHandler, MessageHandler, filters

        self._receiver = MediaReceiver(app.bot, self.on_messages)
        incoming = filters.UpdateType.MESSAGE
        app.add_handler(MessageHandler(incoming & ~filters.COMMAND, self._on_message))
        app.add_handler(MessageHandler(incoming & filters.COMMAND, self._on_command))
        app.add_handler(CallbackQueryHandler(self._on_callback_query))
        app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, self._on_edited_message))
        app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, self._on_channel_post))

    async def _receive(self, message: AdapterMessage) -> None:
        if self._receiver is None:
            raise RuntimeError("Telegram 入站未初始化")
        await self._receiver.receive(message)

    async def _drain_inbound(self) -> None:
        receiver, self._receiver = self._receiver, None
        if receiver is not None:
            await receiver.close()

    @channel_tool()
    async def download_file(self, file_id: str) -> str:
        """通过 Telegram 原生文件 ID 将附件重新下载到工作区。

        Args:
            file_id: 原始附件的 media_file_id。
        """
        from agent.channel.schemas import MessageSegment, SegmentType

        from .media import download_file

        if not file_id.strip():
            return tool_error("缺少 Telegram 文件 ID", cause=ErrorCause.PARAM)
        segment = MessageSegment(type=SegmentType.FILE, file_id=file_id.strip())
        try:
            await self._runtime.call(lambda bot: download_file(bot, segment))
        except Exception as exc:
            return tool_error(f"Telegram 文件服务不可用 ({type(exc).__name__})", cause=ErrorCause.STATE)
        if segment.download_status == "too_large":
            return tool_error("附件超过 Telegram 下载大小限制", retryable=False)
        if not segment.file_path:
            return tool_error("Telegram 未能取回附件", cause=ErrorCause.NETWORK)
        return _ok({"file_path": segment.file_path, "size": segment.file_size})

    async def send_text(self, chat_id: str, text: str, **kwargs: Any) -> str:
        """通过 Telegram 发送文本消息。"""
        reply_to = kwargs.get("reply_to")
        reply_to_mode = self.config.reply_to_mode
        parse_mode = self.config.parse_mode
        text_limit = int(self.config.text_limit)
        link_preview = bool(self.config.link_preview)

        try:
            async def deliver(bot: Bot) -> SendResponse:
                thread = outbound_thread(kwargs)
                return await deliver_reply(
                    bot, chat_id, text,
                    reply_to=reply_to, thread=thread, buttons=kwargs.get("buttons"),
                    reply_to_mode=reply_to_mode,
                    parse_mode=parse_mode,
                    text_limit=text_limit,
                    link_preview=link_preview,
                )

            result = await self._runtime.call(deliver)
            data = result.model_dump(exclude_none=True)
            data.update(chat_id=chat_id, message_ids=[int(mid) for mid in result.message_ids])
            if result.error:
                return _err(result.error, data)
            if reply_to and not result.submitted_reply_to:
                data["warning"] = "引用已关闭，按普通消息发送" if reply_to_mode == "off" else "引用 ID 无效，按普通消息发送"
            return _ok(data)
        except Exception as exc:
            log(f"Telegram send_text 失败: {exc}", "ERROR")
            return _send_error(exc)

    def _media_options(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        reply_to = kwargs.get("reply_to") if self.config.reply_to_mode != "off" else None
        mid = int(reply_to) if reply_to else None
        if mid is not None and mid <= 0:
            raise ValueError("Telegram 引用 ID 必须为正整数")
        return {"thread": outbound_thread(kwargs), "reply_to_message_id": mid}

    async def _send_media(
        self, sender: Callable[..., Awaitable[int]], chat_id: str,
        media: str, caption: str, options: dict[str, Any],
    ) -> str:
        try:
            route = self._media_options(options)
            message_id = await self._runtime.call(lambda bot: sender(bot, chat_id, media, caption=caption, **route))
            return _sent(chat_id, message_id, **route)
        except Exception as exc:
            return _send_error(exc)

    async def send_photo(self, chat_id: str, photo: str, caption: str = "", **kwargs: Any) -> str:
        """通过 Telegram 发送图片。"""
        return await self._send_media(tg_send.send_photo, chat_id, photo, caption, kwargs)

    async def send_video(self, chat_id: str, video: str, caption: str = "", **kwargs: Any) -> str:
        """通过 Telegram 发送视频。"""
        return await self._send_media(tg_send.send_video, chat_id, video, caption, kwargs)

    async def send_audio(self, chat_id: str, audio: str, caption: str = "", **kwargs: Any) -> str:
        """通过 Telegram 发送音频。"""
        return await self._send_media(tg_send.send_audio, chat_id, audio, caption, kwargs)

    async def send_voice(self, chat_id: str, voice: str, caption: str = "", **kwargs: Any) -> str:
        """通过 Telegram 发送语音消息。"""
        return await self._send_media(tg_send.send_voice, chat_id, voice, caption, kwargs)

    async def send_file(self, chat_id: str, file_path: str, caption: str = "", **kwargs: Any) -> str:
        """通过 Telegram 发送文件。"""
        return await self._send_media(tg_send.send_file, chat_id, file_path, caption, kwargs)

    @channel_tool()
    async def send_animation(self, chat_id: str, animation: str, caption: str = "", **kwargs: Any) -> str:
        """通过 Telegram 发送 GIF 动图。"""
        return await self._send_media(tg_send.send_animation, chat_id, animation, caption, kwargs)

    @channel_tool()
    async def send_location(self, chat_id: str, latitude: str, longitude: str, **kwargs: Any) -> str:
        """通过 Telegram 发送地理位置。"""
        try:
            route = self._media_options(kwargs)
            msg_id = await self._runtime.call(lambda bot: tg_send.send_location(
                bot, chat_id, float(latitude), float(longitude), **route,
            ))
            return _sent(chat_id, msg_id, **route)
        except Exception as exc:
            return _send_error(exc)

    @channel_tool()
    async def edit_message(self, chat_id: str, message_id: str, text: str, **kwargs: Any) -> str:
        """编辑已发送的 Telegram 消息。"""
        try:
            ok = await self._runtime.call(
                lambda bot: tg_send.edit_message_text(bot, chat_id, int(message_id), text)
            )
            if not ok:
                return _err("Telegram 未确认编辑消息")
            return _ok({"edited": True, "chat_id": chat_id, "message_id": message_id})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    @channel_tool()
    async def delete_message(self, chat_id: str, message_id: str, **kwargs: Any) -> str:
        """删除 Telegram 消息。"""
        try:
            ok = await self._runtime.call(lambda bot: tg_send.delete_message(bot, chat_id, int(message_id)))
            if not ok:
                return _err("Telegram 未确认删除消息")
            return _ok({"deleted": True, "chat_id": chat_id, "message_id": message_id})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    # ------------------------------------------------------------------
    # 信息查询 / 群管理 / 交互
    # ------------------------------------------------------------------

    @channel_tool()
    async def send_contact(self, chat_id: str, phone: str, first_name: str, last_name: str = "", **kwargs: Any) -> str:
        """通过 Telegram 发送联系人名片。"""
        try:
            thread = outbound_thread(kwargs)
            msg = await self._runtime.call(lambda bot: bot.send_contact(
                chat_id=chat_id, phone_number=phone, first_name=first_name, last_name=last_name or None,
                **build_thread_params(thread),
            ))
            return _sent(chat_id, msg.message_id, thread=thread)
        except Exception as exc:
            return _send_error(exc)

    @channel_tool()
    async def send_poll(self, chat_id: str, question: str, options: str, **kwargs: Any) -> str:
        """通过 Telegram 发送投票，选项用竖线分隔。"""
        try:
            opts = [o.strip() for o in options.split("|") if o.strip()]
            if len(opts) < 2:
                return _err("投票至少需要 2 个选项，用竖线分隔")
            thread = outbound_thread(kwargs)
            msg = await self._runtime.call(lambda bot: bot.send_poll(
                chat_id=chat_id, question=question, options=opts, **build_thread_params(thread),
            ))
            return _sent(chat_id, msg.message_id, thread=thread)
        except Exception as exc:
            return _send_error(exc)

    @channel_tool()
    async def forward_msg(self, chat_id: str, from_chat_id: str, message_id: str, **kwargs: Any) -> str:
        """转发 Telegram 消息到另一个会话。"""
        try:
            thread = outbound_thread(kwargs)
            msg = await self._runtime.call(lambda bot: bot.forward_message(
                chat_id=chat_id, from_chat_id=from_chat_id, message_id=int(message_id),
                **build_thread_params(thread),
            ))
            return _sent(chat_id, msg.message_id, thread=thread)
        except Exception as exc:
            return _send_error(exc)

    @channel_tool()
    async def pin_message(self, chat_id: str, message_id: str, **kwargs: Any) -> str:
        """置顶 Telegram 群组中的消息。"""
        try:
            await self._runtime.call(lambda bot: bot.pin_chat_message(chat_id=chat_id, message_id=int(message_id)))
            return _ok({"pinned": True, "chat_id": chat_id, "message_id": message_id})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    @channel_tool()
    async def unpin_message(self, chat_id: str, message_id: str, **kwargs: Any) -> str:
        """取消置顶 Telegram 群组中的消息。"""
        try:
            await self._runtime.call(lambda bot: bot.unpin_chat_message(chat_id=chat_id, message_id=int(message_id)))
            return _ok({"unpinned": True})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    async def _chat_details(self, chat_id: str | int) -> tuple[ChatFullInfo, int | None]:
        """统一查询工具与频道协议的群资料，缺少成员数权限时仍返回会话信息。"""
        async def query(bot: Bot) -> tuple[ChatFullInfo, int | None]:
            chat = await bot.get_chat(chat_id)
            count = None
            if chat.type != "private":
                try:
                    count = await bot.get_chat_member_count(chat_id)
                except Exception as exc:
                    log(f"Telegram 获取群成员数失败 ({chat_id}): {type(exc).__name__}", "DEBUG")
            return chat, count

        return await self._runtime.call(query)

    @channel_tool()
    async def get_chat_info(self, chat_id: str, **kwargs: Any) -> str:
        """查询 Telegram 会话详细信息（标题、类型、成员数等）。"""
        try:
            chat, count = await self._chat_details(chat_id)
            return _ok({
                "id": chat.id, "type": chat.type, "title": chat.title, "username": chat.username,
                "first_name": chat.first_name, "description": chat.description, "invite_link": chat.invite_link,
                "member_count": count,
            })
        except Exception as exc:
            return _err(_fmt_exc(exc))

    @channel_tool()
    async def get_chat_admins(self, chat_id: str, **kwargs: Any) -> str:
        """查询 Telegram 群组管理员列表。"""
        try:
            members = await self._runtime.call(lambda bot: bot.get_chat_administrators(chat_id=chat_id))
            admins = [
                {
                    "user_id": str(m.user.id),
                    "name": m.user.full_name or m.user.username or str(m.user.id),
                    "username": m.user.username or "",
                    "status": m.status,
                    "is_bot": m.user.is_bot,
                }
                for m in members
            ]
            return _ok({"admins": admins, "count": len(admins)})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    @channel_tool(sensitive=True)
    async def ban_user(self, chat_id: str, user_id: str, **kwargs: Any) -> str:
        """封禁 Telegram 群组中的用户。"""
        try:
            await self._runtime.call(lambda bot: bot.ban_chat_member(chat_id=chat_id, user_id=int(user_id)))
            return _ok({"banned": True, "chat_id": chat_id, "user_id": user_id})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    @channel_tool()
    async def unban_user(self, chat_id: str, user_id: str, **kwargs: Any) -> str:
        """解除 Telegram 群组中用户的封禁。"""
        try:
            await self._runtime.call(
                lambda bot: bot.unban_chat_member(chat_id=chat_id, user_id=int(user_id), only_if_banned=True)
            )
            return _ok({"unbanned": True, "chat_id": chat_id, "user_id": user_id})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    @channel_tool()
    async def set_chat_title(self, chat_id: str, title: str, **kwargs: Any) -> str:
        """修改 Telegram 群组标题。"""
        try:
            await self._runtime.call(lambda bot: bot.set_chat_title(chat_id=chat_id, title=title))
            return _ok({"chat_id": chat_id, "title": title})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    @channel_tool()
    async def set_chat_description(self, chat_id: str, description: str, **kwargs: Any) -> str:
        """修改 Telegram 群组简介描述。"""
        try:
            await self._runtime.call(lambda bot: bot.set_chat_description(chat_id=chat_id, description=description))
            return _ok({"chat_id": chat_id, "description": description[:50]})
        except Exception as exc:
            return _err(_fmt_exc(exc))

    # 已知会话容量上限（超出时按 LRU 淘汰最久未交互的会话）
    _KNOWN_CHATS_MAX = 1000

    def _record_chat(self, chat_id: str, chat_type: str, title: str = "", username: str = "") -> None:
        """记录已知会话（LRU：重复记录刷新热度，超容量淘汰最旧）。"""
        if chat_id in self._known_chats:
            self._known_chats.move_to_end(chat_id)
        self._known_chats[chat_id] = {
            "chat_id": chat_id,
            "type": chat_type,
            "title": title,
            "username": username,
        }
        while len(self._known_chats) > self._KNOWN_CHATS_MAX:
            self._known_chats.popitem(last=False)

    def _track_chat(self, update: Any) -> None:
        """从 update 中自动记录会话信息。"""
        chat = getattr(update, "effective_chat", None)
        if not chat:
            return
        self._record_chat(
            chat_id=str(chat.id),
            chat_type=getattr(chat, "type", "unknown"),
            title=getattr(chat, "title", "") or "",
            username=getattr(chat, "username", "") or "",
        )

    # ------------------------------------------------------------------
    # 入站处理器
    # ------------------------------------------------------------------

    async def _on_message(self, update: Any, context: Any) -> None:
        self._track_chat(update)
        from .handlers import handle_message
        require_mention = bool(self.config.require_mention)
        await handle_message(
            update, context,
            bot_username=self._runtime.username,
            require_mention=require_mention,
            unmentioned_trigger_percent=self.config.unmentioned_trigger_percent,
            on_message=self._receive,
        )

    async def _on_command(self, update: Any, context: Any) -> None:
        from .commands import handle_command
        handled = await handle_command(
            update, context,
            bot_username=self._runtime.username,
            bot=context.bot,
        )
        if not handled:
            await self._on_message(update, context)

    async def _on_callback_query(self, update: Any, context: Any) -> None:
        from .handlers import handle_callback_query
        await handle_callback_query(update, context, on_message=self._receive)

    async def _on_edited_message(self, update: Any, context: Any) -> None:
        from .handlers import handle_edited_message
        require_mention = bool(self.config.require_mention)
        await handle_edited_message(
            update, context,
            bot_username=self._runtime.username,
            require_mention=require_mention,
            unmentioned_trigger_percent=self.config.unmentioned_trigger_percent,
            on_message=self._receive,
        )

    async def _on_channel_post(self, update: Any, context: Any) -> None:
        from .handlers import handle_channel_post
        await handle_channel_post(
            update, context,
            on_message=self._receive,
            channel_post_trigger=bool(self.config.channel_post_trigger),
        )

    # ------------------------------------------------------------------
    # BaseChannel 协议方法
    # ------------------------------------------------------------------

    async def forward_message(self, request: SendRequest) -> SendResponse:
        """统一发送入口（段分发模板见 BaseChannel._forward_via_segment_map）。"""
        return await self._forward_via_segment_map(request)

    async def get_self_info(self) -> ChannelUser:
        """获取 Bot 自身信息。"""
        user = await self._runtime.call(lambda bot: bot.get_me())
        return ChannelUser(
            platform=self.channel_id, user_id=str(user.id), user_name=user.username or "",
            role=ChannelUserRole.MEMBER, is_bot=True,
        )

    @staticmethod
    def _chat_target(channel_id: str) -> tuple[int, bool]:
        kind, adapter, base_id, _ = parse_entity_scope(channel_id)
        if adapter and adapter != TelegramAdapter.channel_id:
            raise ValueError("会话不属于 Telegram")
        chat_id = int(base_id or channel_id.removeprefix("private_"))
        return chat_id, kind == "group" or chat_id < 0

    async def get_user_info(self, user_id: str, channel_id: str) -> ChannelUser:
        """获取用户信息。"""
        if not self._runtime.running:
            raise RuntimeError("Telegram 频道未初始化")
        try:
            chat_id, is_group = self._chat_target(channel_id)
            if is_group:
                member = await self._runtime.call(lambda bot: bot.get_chat_member(chat_id, int(user_id)))
                user = member.user
                role = {"creator": ChannelUserRole.OWNER, "administrator": ChannelUserRole.ADMIN}
                return ChannelUser(
                    platform=self.channel_id, user_id=str(user.id),
                    user_name=user.full_name or user.username or str(user.id),
                    role=role.get(member.status, ChannelUserRole.MEMBER), is_bot=user.is_bot,
                )
        except Exception as exc:
            log(f"获取用户信息失败 ({user_id}): {type(exc).__name__}", "DEBUG")
        return ChannelUser(platform=self.channel_id, user_id=user_id, user_name=user_id)

    @staticmethod
    def is_known_group(target_id: str) -> bool:
        """群与频道的 Telegram 对话 ID 为负数，重启后也能解析。"""
        return target_id.startswith("-") and target_id[1:].isdigit()

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        """获取频道信息。"""
        if not self._runtime.running:
            raise RuntimeError("Telegram 频道未初始化")
        is_group = False
        try:
            chat_id, is_group = self._chat_target(channel_id)
            chat, count = await self._chat_details(chat_id)
            return ChannelInfo(
                channel_id=channel_id, channel_name=chat.title or chat.first_name or str(chat_id),
                channel_type=ChannelType.PRIVATE if chat.type == "private" else ChannelType.GROUP,
                member_count=count, description=chat.description or "",
            )
        except Exception as exc:
            log(f"获取频道信息失败 ({channel_id}): {type(exc).__name__}", "DEBUG")
            return ChannelInfo(
                channel_id=channel_id, channel_name=channel_id,
                channel_type=ChannelType.GROUP if is_group else ChannelType.PRIVATE,
            )

    async def health_check(self) -> HealthStatus:
        """分别检查入站轮询进度和出站 Bot API 可达性。"""
        poll = self._runtime.polling_health()
        if poll.status != ChannelStatus.RUNNING:
            return HealthStatus(
                healthy=False, detail=poll.detail, last_error=poll.detail, last_success_at=poll.last_success_at,
            )
        started = time.monotonic()
        try:
            await self._runtime.call(lambda bot: bot.get_me())
        except Exception as exc:
            return HealthStatus(
                healthy=False, detail=f"getMe 失败 ({type(exc).__name__})",
                last_error=type(exc).__name__, last_success_at=poll.last_success_at,
            )
        poll = self._runtime.polling_health()
        return HealthStatus(
            healthy=poll.status == ChannelStatus.RUNNING,
            detail=poll.detail or f"@{self._runtime.username} getUpdates / getMe OK",
            last_error=poll.detail or None, latency_ms=(time.monotonic() - started) * 1000,
            last_success_at=poll.last_success_at,
        )
