"""飞书入站消息处理，按原生会话保序。

模型看到来信原时间、引用预览和直接回应的依据。
Token 只在迟到或有引用的消息增加少量提示。
缓存不增加系统前缀，只追加有来源的消息。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import lark_oapi as lark

from agent.channel.dedup import MessageDedup
from agent.channel.group_trigger import sample_unmentioned_group_message
from agent.channel.schemas import (
    AdapterChannel,
    AdapterMessage,
    AdapterUser,
    ChannelType,
    MessageSegment,
    SegmentType,
)
from channels._shared.incoming import platform_time
from channels._shared.ordering import ChatOrder
from core.log import log
from core.tags import tag_label

from .config import FeishuConfig
from .helpers import (
    check_bot_mentioned,
    extract_media_key,
    parse_message_content,
    parse_post_content,
)
from .media import download_image, download_message_resource
from .types import FeishuMention

# ------------------------------------------------------------------
# 消息去重（LRU）
# ------------------------------------------------------------------

_dedup = MessageDedup(ttl_seconds=None, max_size=2000)


def _is_duplicate(message_id: str) -> bool:
    """基于 message_id 的内存去重。"""
    return _dedup.is_duplicate(message_id)


# ------------------------------------------------------------------
# 事件处理入口（供 adapter.py 注册到 EventDispatcherHandler）
# ------------------------------------------------------------------


OnMessageCallback = Callable[[AdapterMessage], Awaitable[None]]
NameResolver = Callable[[str], Awaitable[str]]
ChatSeenCallback = Callable[[str, str, str], None]


def build_message_handler(
    *,
    client: lark.Client,
    bot_open_id: str,
    config: Callable[[], FeishuConfig],
    dedup: MessageDedup,
    on_message: OnMessageCallback,
    main_loop: Optional[asyncio.AbstractEventLoop] = None,
    resolve_name: Optional[NameResolver] = None,
    on_chat_seen: Optional[ChatSeenCallback] = None,
    max_download_bytes: int = 50 * 1024 * 1024,
) -> Callable[[lark.im.v1.P2ImMessageReceiveV1], None]:
    """构造飞书消息事件处理函数。

    返回一个同步回调（lark-oapi EventDispatcher 要求同步）。
    消息处理协程必须调度到主事件循环（main_loop），而非 WS 线程的 loop，
    以确保 on_message → dispatch_inbound → Mind 在同一循环上运行。
    """

    order = ChatOrder()

    async def dispatch(data: lark.im.v1.P2ImMessageReceiveV1, received_at: float) -> None:
        event = data.event
        if not event or not event.message:
            return
        cfg = config()
        async with order.enter(event.message.chat_id):
            await _handle_message_event(
                data, client=client, bot_open_id=bot_open_id,
                require_mention=cfg.require_mention, unmentioned_trigger_percent=cfg.unmentioned_trigger_percent,
                dedup=dedup, on_message=on_message, resolve_name=resolve_name, on_chat_seen=on_chat_seen,
                max_download_bytes=max_download_bytes, received_at=received_at,
            )

    def handler(data: lark.im.v1.P2ImMessageReceiveV1) -> None:
        coro = dispatch(data, time.time())
        if main_loop is not None and main_loop.is_running():
            log("飞书: 调度到主事件循环", "DEBUG")
            future = asyncio.run_coroutine_threadsafe(coro, main_loop)
            # 异常不消费会静默丢消息（Future 无人 await），done 回调兜底记日志
            future.add_done_callback(_log_coro_exception)
        else:
            log(f"飞书: main_loop 不可用(is_running={main_loop.is_running() if main_loop else None})，fallback asyncio.run", "DEBUG")
            asyncio.run(coro)

    return handler


def _log_coro_exception(future: "concurrent.futures.Future[None]") -> None:
    """消息处理协程异常兜底（future 无人 await，不取异常会被静默吞掉）。"""
    try:
        future.result()
    except Exception as exc:
        log(f"飞书: 消息处理协程异常: {exc}", "ERROR")


# ------------------------------------------------------------------
# 异步消息处理
# ------------------------------------------------------------------


async def _handle_message_event(
    data: lark.im.v1.P2ImMessageReceiveV1,
    *,
    client: lark.Client,
    bot_open_id: str,
    require_mention: bool,
    unmentioned_trigger_percent: float = 0,
    dedup: MessageDedup = _dedup,
    on_message: OnMessageCallback,
    resolve_name: Optional[NameResolver] = None,
    on_chat_seen: Optional[ChatSeenCallback] = None,
    max_download_bytes: int = 50 * 1024 * 1024,
    received_at: float | None = None,
) -> None:
    """处理 im.message.receive_v1 事件。"""
    event = data.event
    if not event or not event.message:
        return

    message = event.message
    stamp = platform_time(getattr(message, "create_time", ""), milliseconds=True) or received_at or time.time()
    sender = event.sender
    message_id = message.message_id or ""

    # 去重
    if not message_id or dedup.is_duplicate(message_id):
        log(f"飞书: 跳过重复消息 {message_id}", "DEBUG")
        return

    try:
        # 忽略 Bot 自己发的消息
        sender_open_id = ""
        if sender and sender.sender_id:
            sender_open_id = sender.sender_id.open_id or ""
        if sender_open_id == bot_open_id:
            return

        msg_type = message.message_type or "text"
        raw_content = message.content or ""
        chat_id = message.chat_id or ""
        chat_type = message.chat_type or "p2p"
        parent_id = message.parent_id or ""

        # 登记已知会话（list_known_chats / scope 归一数据源，p2p 需记录对端 open_id）
        if chat_id and on_chat_seen:
            on_chat_seen(chat_id, chat_type, sender_open_id)

        # 引用消息原文预览（随 [reply_to:xxx] 标签注入，AI 可看到被回复内容摘要）
        reply_content, parent_sender = "", ""
        if parent_id and client is not None:
            reply_content, parent_sender = await _fetch_parent_preview(client, parent_id, chat_id)

        # 解析 mentions
        raw_mentions = getattr(message, "mentions", None)
        mentions: List[FeishuMention] = []
        if raw_mentions:
            mentions = _parse_sdk_mentions(raw_mentions)

        # @Bot 检测
        mentioned = check_bot_mentioned(mentions, bot_open_id)
        reply_to_bot = bool(bot_open_id and parent_sender == bot_open_id)
        is_to_me = chat_type == "p2p" or mentioned or reply_to_bot

        # 群聊 require_mention 过滤
        is_group = chat_type == "group"
        trigger_mind = True
        if is_group and require_mention and not is_to_me:
            trigger_mind = sample_unmentioned_group_message(unmentioned_trigger_percent, chat_id, message_id)

        # 解析文本内容
        text_content = parse_message_content(raw_content, msg_type)

        if mentions:
            for m in mentions:
                at_tag = tag_label("at_uid", m.id.open_id)
                if msg_type == "text" and m.key:
                    text_content = text_content.replace(m.key, at_tag)
                elif msg_type == "post" and m.id.open_id and m.name:
                    text_content = text_content.replace(f"@{m.name}", at_tag)
            text_content = text_content.strip()

        # 提取媒体
        segments: List[MessageSegment] = []
        await _extract_media(
            client=client,
            message_id=message_id,
            msg_type=msg_type,
            raw_content=raw_content,
            segments=segments,
            max_download_bytes=max_download_bytes,
        )

        # 发送者昵称（contact API + 缓存，权限缺失时回退 open_id）
        sender_name = await resolve_name(sender_open_id) if resolve_name else ""

        # 构建 AdapterMessage
        adapter_msg = AdapterMessage(
            message_id=message_id,
            timestamp=stamp,
            received_ns=int(received_at * 1e9) if received_at else time.time_ns(),
            addressed_by=("" if not is_group else "mention" if mentioned else "reply" if reply_to_bot
                          else "thread" if getattr(message, "thread_id", None) else ""),
            session_id=f"thread:{message.thread_id}" if is_group and getattr(message, "thread_id", None) else "",
            sender=AdapterUser(
                platform="feishu",
                user_id=sender_open_id,
                user_name=sender_name or sender_open_id,
            ),
            channel=AdapterChannel(
                channel_id=chat_id,
                channel_type=ChannelType.PRIVATE if chat_type == "p2p" else ChannelType.GROUP,
            ),
            content=text_content,
            segments=segments,
            is_to_me=is_to_me,
            trigger_mind=trigger_mind,
            reply_to_id=parent_id,
            reply_content=reply_content,
        )

        log(f"飞书: 分发消息 chat={chat_id} sender={sender_open_id} type={msg_type} content={text_content[:100]}")
        await on_message(adapter_msg)
    except (Exception, asyncio.CancelledError):
        dedup.discard(message_id)
        raise


# ------------------------------------------------------------------
# 引用消息预览
# ------------------------------------------------------------------


async def _fetch_parent_preview(client: lark.Client, parent_id: str, chat_id: str) -> tuple[str, str]:
    """原消息与目标不一致时丢弃预览，仅同一会话的发送者可作为定向唤醒依据。"""
    from .send import get_message

    if not parent_id:
        return "", ""
    try:
        data = await asyncio.wait_for(get_message(client, parent_id), timeout=10)
        room = data.get("chat_id")
        if data.get("message_id") != parent_id or (room and room != chat_id):
            return "", ""
        sender = str(data.get("sender_open_id") or "") if room and room == chat_id else ""
        return str(data.get("text") or "")[:300], sender
    except Exception as exc:
        log(f"飞书: 引用消息预览拉取失败 ({parent_id}): {type(exc).__name__}", "DEBUG")
        return "", ""


# ------------------------------------------------------------------
# 媒体提取
# ------------------------------------------------------------------


async def _extract_media(
    *,
    client: lark.Client,
    message_id: str,
    msg_type: str,
    raw_content: str,
    segments: List[MessageSegment],
    max_download_bytes: int,
) -> None:
    """从消息中提取并下载媒体文件，追加到 segments。"""

    # 富文本中的嵌入图片（单张下载失败不炸穿整条消息——消息已被去重标记，
    # 异常逃逸意味着整条消息丢失且重投被去重拦截）
    if msg_type == "post":
        result = parse_post_content(raw_content)
        for image_key in result.image_keys:
            try:
                info = await download_image(client, message_id, image_key, max_bytes=max_download_bytes)
            except Exception as exc:
                log(f"飞书: 富文本图片下载失败 ({image_key}): {exc}", "WARNING")
                continue
            if info:
                segments.append(MessageSegment(
                    type=SegmentType.IMAGE,
                    file_path=info.path,
                    url=info.path,
                    file_name=info.file_name,
                ))
        return

    # 独立媒体消息
    media_types = {"image", "file", "audio", "video", "media", "sticker"}
    if msg_type not in media_types:
        return

    keys = extract_media_key(raw_content, msg_type)
    image_key = keys.get("image_key", "")
    file_key = keys.get("file_key", "")
    file_name = keys.get("file_name", "")
    resource_key = file_key or image_key
    if not resource_key:
        return

    seg_type_map: Dict[str, SegmentType] = {
        "image": SegmentType.IMAGE,
        "file": SegmentType.FILE,
        "audio": SegmentType.AUDIO,
        "video": SegmentType.VIDEO,
        "media": SegmentType.VIDEO,
        "sticker": SegmentType.IMAGE,
    }
    seg_type = seg_type_map.get(msg_type, SegmentType.FILE)
    resource_type = "image" if msg_type == "image" else "file"

    try:
        info = await download_message_resource(
            client, message_id, resource_key,
            resource_type=resource_type,
            msg_type=msg_type,
            file_name=file_name,
            max_bytes=max_download_bytes,
        )
        segments.append(MessageSegment(
            type=seg_type,
            file_path=info.path,
            url=info.path,
            file_name=info.file_name or file_name,
        ))
    except Exception as exc:
        log(f"飞书: 媒体下载失败 ({msg_type}, {resource_key}): {exc}", "WARNING")


# ------------------------------------------------------------------
# SDK mentions 解析
# ------------------------------------------------------------------


def _parse_sdk_mentions(raw_mentions: Any) -> List[FeishuMention]:
    """将 lark-oapi SDK 的 mentions 对象列表转为类型化对象。"""
    from .types import FeishuMention, FeishuSenderId

    result: List[FeishuMention] = []
    if not raw_mentions:
        return result

    for m in raw_mentions:
        sid = getattr(m, "id", None)
        open_id = ""
        user_id = ""
        union_id = ""
        if sid:
            open_id = getattr(sid, "open_id", "") or ""
            user_id = getattr(sid, "user_id", "") or ""
            union_id = getattr(sid, "union_id", "") or ""

        result.append(FeishuMention(
            key=getattr(m, "key", "") or "",
            name=getattr(m, "name", "") or "",
            id=FeishuSenderId(open_id=open_id, user_id=user_id, union_id=union_id),
            tenant_key=getattr(m, "tenant_key", "") or "",
        ))
    return result
