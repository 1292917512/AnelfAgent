"""QQ 事件解析器（OneBot v11 协议）。

将 OneBot v11 标准 JSON 事件转换为 ``AdapterMessage``。
参考: https://github.com/botuniverse/onebot-11/tree/master/event

模型看到戳一戳的实际发起者、目标与机器人身份，私聊归属仍为会话好友；
群撤回事件只写入会话历史，能按消息 ID 查询时附带原消息摘要。
事件正文增加少量身份说明，撤回摘要复用引用消息的 200 字上限；仅增加动态事件
正文 token，不改变稳定前缀。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from agent.channel.schemas import (
    AdapterChannel,
    AdapterMessage,
    AdapterUser,
    ChannelType,
    MessageKind,
    MessageSegment,
    SegmentType,
)
from core.log import log

# API 回调类型：接收 action 和 params，返回 API 响应
ApiCaller = Callable[[str, Dict[str, Any]], Awaitable[Optional[Dict[str, Any]]]]

# 通知事件重要性分档（供触发思考决策，见 transport._decide_notice_trigger）
NOTICE_CATEGORY_MEMBERSHIP = "membership"
NOTICE_CATEGORY_MODERATION = "moderation"
NOTICE_CATEGORY_INTERACTION = "interaction"

_NOTICE_CATEGORIES: Dict[Tuple[str, str], str] = {
    ("group_increase", ""): NOTICE_CATEGORY_MEMBERSHIP,
    ("group_decrease", ""): NOTICE_CATEGORY_MEMBERSHIP,
    ("group_ban", ""): NOTICE_CATEGORY_MODERATION,
    ("group_admin", ""): NOTICE_CATEGORY_MODERATION,
    ("group_recall", ""): NOTICE_CATEGORY_MODERATION,
    ("group_upload", ""): NOTICE_CATEGORY_INTERACTION,
    ("notify", "poke"): NOTICE_CATEGORY_INTERACTION,
}


def notice_category(notice_type: str, sub_type: str) -> str:
    """返回通知事件的重要性分档。

    membership = 成员变动（入群/退群/移除），任何群身份都值得知晓；
    moderation = 管理相关（禁言/管理员变更/撤回），群主/管理员必须知晓；
    interaction = 互动类（文件上传/戳一戳），仅入库不主动触发。
    """
    category = _NOTICE_CATEGORIES.get((notice_type, sub_type))
    if category is not None:
        return category
    return _NOTICE_CATEGORIES.get((notice_type, ""), NOTICE_CATEGORY_INTERACTION)

# 群成员名片缓存限制：单项 TTL（秒）、最大群数、每群最大成员数
_MEMBER_CACHE_TTL_SECONDS = 3600.0
_MEMBER_CACHE_MAX_GROUPS = 200
_MEMBER_CACHE_MAX_MEMBERS_PER_GROUP = 500


class _GroupMemberCache:
    """群成员名片缓存：按群 LRU 淘汰 + 单项 TTL 过期，避免无界增长。"""

    def __init__(
        self,
        ttl: float = _MEMBER_CACHE_TTL_SECONDS,
        max_groups: int = _MEMBER_CACHE_MAX_GROUPS,
        max_members: int = _MEMBER_CACHE_MAX_MEMBERS_PER_GROUP,
    ) -> None:
        self._ttl = ttl
        self._max_groups = max_groups
        self._max_members = max_members
        # {group_id: OrderedDict{user_id: (nickname, 写入时间)}}
        self._groups: OrderedDict[str, OrderedDict[str, Tuple[str, float]]] = OrderedDict()

    def get(self, group_id: str, user_id: str) -> Optional[str]:
        """读取缓存昵称，过期项即时清除，命中项提升 LRU 热度。"""
        members = self._groups.get(group_id)
        if not members:
            return None
        entry = members.get(user_id)
        if entry is None:
            return None
        nickname, cached_at = entry
        if time.monotonic() - cached_at > self._ttl:
            del members[user_id]
            return None
        members.move_to_end(user_id)
        self._groups.move_to_end(group_id)
        return nickname

    def set(self, group_id: str, user_id: str, nickname: str) -> None:
        """写入缓存昵称，超出容量时淘汰最久未使用的群/成员。"""
        members = self._groups.get(group_id)
        if members is None:
            members = OrderedDict()
            self._groups[group_id] = members
        members[user_id] = (nickname, time.monotonic())
        members.move_to_end(user_id)
        self._groups.move_to_end(group_id)
        while len(members) > self._max_members:
            members.popitem(last=False)
        while len(self._groups) > self._max_groups:
            self._groups.popitem(last=False)


# 群成员名片缓存：{group_id: {user_id: nickname}}（带 TTL + LRU 上限）
_group_member_cache = _GroupMemberCache()

# 合并转发最大递归深度
MAX_FORWARD_DEPTH = 3


def get_cached_nickname(group_id: str, user_id: str) -> Optional[str]:
    """从缓存中获取群成员昵称。"""
    return _group_member_cache.get(group_id, user_id)


def cache_nickname(group_id: str, user_id: str, nickname: str) -> None:
    """缓存群成员昵称。"""
    _group_member_cache.set(group_id, user_id, nickname)


async def parse_event_async(
    data: Dict[str, Any],
    api_caller: Optional[ApiCaller] = None,
) -> Optional[AdapterMessage]:
    """异步解析 OneBot v11 事件（消息 + 通知）。

    Args:
        data: OneBot v11 事件数据
        api_caller: API 回调函数，用于获取被引用消息、群成员信息等

    Returns:
        解析后的 AdapterMessage，或 None
    """
    post_type = data.get("post_type")
    if post_type == "message":
        return await _parse_message_event_async(data, api_caller)
    if post_type == "notice":
        return await _parse_notice_event(data, api_caller)
    return None


async def _parse_message_event_async(
    data: Dict[str, Any],
    api_caller: Optional[ApiCaller] = None,
) -> Optional[AdapterMessage]:
    """异步解析 message 类型事件，支持获取引用消息内容和群成员昵称。

    空消息（无文本且无任何媒体/交互段）返回 None——NapCat 对灰条提示
    （如"对方已接收你发送的离线文件"）无 grayTipElement 转换器，
    会原样上报 message 为空的 message 事件，丢弃以免触发空思考。
    """
    message_type = data.get("message_type", "private")
    user_id = str(data.get("user_id", ""))
    message_id = str(data.get("message_id", ""))
    self_id = str(data.get("self_id", ""))

    sender_info = data.get("sender", {})
    user_name = (
        sender_info.get("card")
        or sender_info.get("nickname")
        or user_id
    )

    if message_type == "group":
        group_id = str(data.get("group_id", ""))
        channel = AdapterChannel(
            channel_id=group_id,
            channel_type=ChannelType.GROUP,
        )
        # 缓存发送者的群名片
        if user_name and user_name != user_id:
            cache_nickname(group_id, user_id, user_name)
    else:
        group_id = ""
        channel = AdapterChannel(
            channel_id=user_id,
            channel_type=ChannelType.PRIVATE,
        )

    raw_message = data.get("message", [])

    # 异步解析消息段（支持获取昵称和合并转发）
    content, segments = await _parse_message_segments_async(
        raw_message, group_id, self_id, api_caller
    )

    if not content.strip() and not any(
        seg.type != SegmentType.TEXT for seg in segments
    ):
        log(f"QQ: 丢弃空消息事件（通常为灰条提示回执）: user={user_id} "
            f"msg_id={message_id}", "DEBUG", tag="QQ")
        return None

    # 提取引用消息 ID 并获取内容与消息段
    reply_to_id = _extract_reply_id(raw_message)
    reply_content = ""
    reply_segments: List[MessageSegment] = []
    reply_sender = ""
    if reply_to_id and api_caller:
        reply_content, reply_segments, reply_sender = await _fetch_message_content(
            reply_to_id, api_caller, group_id, self_id
        )

    mentioned = _check_to_me(data)
    reply_to_self = bool(self_id and reply_sender == self_id)
    is_to_me = mentioned or reply_to_self

    # 消息指向 bot（私聊 / @bot）时，自动下载本条及被回复消息中的图片到本地，
    # AI 直接拿到本地路径，无需再手动调用下载工具
    if is_to_me and api_caller:
        await _auto_download_to_me_images(segments, api_caller)
        reply_images = [s for s in reply_segments if s.type == SegmentType.IMAGE]
        if reply_images:
            await _auto_download_to_me_images(reply_images, api_caller)
            segments.extend(reply_images)

    return AdapterMessage(
        message_id=message_id,
        sender=AdapterUser(
            platform="qq",
            user_id=user_id,
            user_name=user_name,
        ),
        channel=channel,
        content=content,
        segments=segments,
        is_to_me=is_to_me,
        addressed_by=("mention" if mentioned else "reply" if reply_to_self else "") if group_id else "",
        timestamp=float(data.get("time", time.time())),
        reply_to_id=reply_to_id,
        reply_content=reply_content,
    )


async def _parse_message_segments_async(
    raw_message: Any,
    group_id: str = "",
    self_id: str = "",
    api_caller: Optional[ApiCaller] = None,
) -> Tuple[str, List[MessageSegment]]:
    """异步解析消息段列表，返回 (纯文本, 消息段列表)。

    支持异步获取群成员昵称和合并转发内容。
    @ 提及使用统一标签 [at_uid:xxx]。
    """
    if isinstance(raw_message, str):
        return raw_message, [MessageSegment(type=SegmentType.TEXT, content=raw_message)]

    text_parts: List[str] = []
    segments: List[MessageSegment] = []

    if not isinstance(raw_message, list):
        return "", []

    for seg in raw_message:
        seg_type = seg.get("type", "")
        seg_data: Dict[str, Any] = seg.get("data", {})

        if seg_type == "text":
            text = seg_data.get("text", "")
            text_parts.append(text)
            segments.append(MessageSegment(type=SegmentType.TEXT, content=text))

        elif seg_type == "image":
            segments.append(_build_media_segment(SegmentType.IMAGE, seg_data))

        elif seg_type == "at":
            qq = str(seg_data.get("qq", ""))
            at_text = f"[at_uid:{qq}]" if qq else ""
            if at_text:
                nickname = seg_data.get("name", "")
                if nickname and group_id and qq not in ("all", self_id):
                    cache_nickname(group_id, qq, nickname)
                text_parts.append(at_text)
                segments.append(MessageSegment(
                    type=SegmentType.AT,
                    at_user_id=qq,
                    content=at_text,
                ))

        elif seg_type == "record":
            segments.append(_build_media_segment(
                SegmentType.VOICE, seg_data, mime_type="audio/amr"))

        elif seg_type == "video":
            segments.append(_build_media_segment(
                SegmentType.VIDEO, seg_data, mime_type="video/mp4"))

        elif seg_type == "file":
            segments.append(_build_media_segment(SegmentType.FILE, seg_data))

        elif seg_type == "json":
            summary = _parse_json_card(seg_data)
            text_parts.append(summary)
            segments.append(MessageSegment(
                type=SegmentType.JSON_CARD,
                content=summary,
            ))

        elif seg_type == "forward":
            # 尝试解析合并转发内容
            forward_id = seg_data.get("id", "")
            forward_content = await _parse_forward_message(
                forward_id, api_caller, group_id, self_id
            )
            text_parts.append(forward_content)
            segments.append(MessageSegment(
                type=SegmentType.FORWARD,
                content=forward_content,
            ))

        elif seg_type in ("face", "bface"):
            text_parts.append("[表情]")

        elif seg_type in ("mface", "marketface"):
            summary = seg_data.get("summary", "") or seg_data.get("key", "")
            label = f"[动态表情:{summary}]" if summary else "[动态表情]"
            text_parts.append(label)

        elif seg_type == "reply":
            pass

        else:
            text = seg_data.get("text", "")
            if text:
                text_parts.append(text)

    return "".join(text_parts), segments


def _parse_message_segments_sync(
    raw_message: Any,
    group_id: str = "",
    self_id: str = "",
) -> Tuple[str, List[MessageSegment]]:
    """同步解析消息段列表（不支持异步获取昵称和合并转发解析）。"""
    if isinstance(raw_message, str):
        return raw_message, [MessageSegment(type=SegmentType.TEXT, content=raw_message)]

    text_parts: List[str] = []
    segments: List[MessageSegment] = []

    if not isinstance(raw_message, list):
        return "", []

    for seg in raw_message:
        seg_type = seg.get("type", "")
        seg_data: Dict[str, Any] = seg.get("data", {})

        if seg_type == "text":
            text = seg_data.get("text", "")
            text_parts.append(text)
            segments.append(MessageSegment(type=SegmentType.TEXT, content=text))

        elif seg_type == "image":
            segments.append(_build_media_segment(SegmentType.IMAGE, seg_data))

        elif seg_type == "at":
            qq = str(seg_data.get("qq", ""))
            at_text = f"[at_uid:{qq}]" if qq else ""
            if at_text:
                nickname = seg_data.get("name", "")
                if nickname and group_id and qq not in ("all", self_id):
                    cache_nickname(group_id, qq, nickname)
                text_parts.append(at_text)
                segments.append(MessageSegment(
                    type=SegmentType.AT,
                    at_user_id=qq,
                    content=at_text,
                ))

        elif seg_type == "record":
            segments.append(_build_media_segment(
                SegmentType.VOICE, seg_data, mime_type="audio/amr"))

        elif seg_type == "video":
            segments.append(_build_media_segment(
                SegmentType.VIDEO, seg_data, mime_type="video/mp4"))

        elif seg_type == "file":
            segments.append(_build_media_segment(SegmentType.FILE, seg_data))

        elif seg_type == "json":
            summary = _parse_json_card(seg_data)
            text_parts.append(summary)
            segments.append(MessageSegment(
                type=SegmentType.JSON_CARD,
                content=summary,
            ))

        elif seg_type == "forward":
            text_parts.append("[合并转发消息]")
            segments.append(MessageSegment(
                type=SegmentType.FORWARD,
                content="[合并转发消息]",
            ))

        elif seg_type in ("face", "bface"):
            text_parts.append("[表情]")

        elif seg_type in ("mface", "marketface"):
            summary = seg_data.get("summary", "") or seg_data.get("key", "")
            label = f"[动态表情:{summary}]" if summary else "[动态表情]"
            text_parts.append(label)

        elif seg_type == "reply":
            pass

        else:
            text = seg_data.get("text", "")
            if text:
                text_parts.append(text)

    return "".join(text_parts), segments


# ======================================================================
# 异步 API 辅助函数
# ======================================================================


async def _get_member_nickname(
    group_id: str,
    user_id: str,
    api_caller: Optional[ApiCaller],
    timeout: float = 2.0,
) -> str:
    """获取群成员昵称，优先使用缓存。

    为避免阻塞消息处理，API 调用有超时限制。
    超时或失败时返回空字符串，调用方应使用 uid 作为回退。
    """
    if not group_id or not user_id:
        return ""

    cached = get_cached_nickname(group_id, user_id)
    if cached:
        return cached

    if not api_caller:
        return ""

    try:
        result = await asyncio.wait_for(
            api_caller("get_group_member_info", {
                "group_id": int(group_id),
                "user_id": int(user_id),
                "no_cache": False,
            }),
            timeout=timeout,
        )
        if result and result.get("data"):
            data = result["data"]
            nickname = data.get("card") or data.get("nickname") or ""
            if nickname:
                cache_nickname(group_id, user_id, nickname)
            return nickname
    except asyncio.TimeoutError:
        log(f"获取群成员昵称超时: group={group_id} user={user_id}", "DEBUG", tag="QQ")
    except Exception as exc:
        log(f"获取群成员信息失败: {exc}", "DEBUG", tag="QQ")
    return ""


async def _fetch_message_content(
    message_id: str,
    api_caller: Optional[ApiCaller],
    group_id: str = "",
    self_id: str = "",
    timeout: float = 3.0,
) -> Tuple[str, List[MessageSegment], str]:
    """按消息 ID 获取内容与消息段，供引用消息和撤回记录使用。

    为避免阻塞消息处理，API 调用有超时限制。
    """
    if not message_id or not api_caller:
        return "", [], ""

    try:
        result = await asyncio.wait_for(
            api_caller("get_msg", {"message_id": int(message_id)}),
            timeout=timeout,
        )
        if result and result.get("data"):
            msg_data = result["data"]
            if (group_id and msg_data.get("group_id") and str(msg_data["group_id"]) != group_id
                    or msg_data.get("message_id") and str(msg_data["message_id"]) != message_id):
                return "", [], ""
            raw_message = msg_data.get("message", [])
            # 使用同步解析避免递归异步调用
            content, segments = _parse_message_segments_sync(raw_message, group_id, self_id)
            sender = msg_data.get("sender") or {}
            sender_id = str(sender.get("user_id") or msg_data.get("user_id") or "")
            if not content.strip() and not segments:
                return "", [], sender_id
            sender_name = (
                sender.get("card")
                or sender.get("nickname")
                or str(sender.get("user_id", ""))
            )
            # 截断过长内容
            content_preview = content[:200] if len(content) > 200 else content
            if sender_name:
                return f"{sender_name}: {content_preview}", segments, sender_id
            return content_preview, segments, sender_id
    except asyncio.TimeoutError:
        log(f"获取消息内容超时: message_id={message_id}", "DEBUG", tag="QQ")
    except Exception as exc:
        log(f"获取消息内容失败: {exc}", "DEBUG", tag="QQ")
    return "", [], ""


async def _auto_download_to_me_images(
    segments: List[MessageSegment],
    api_caller: ApiCaller,
    timeout: float = 8.0,
) -> None:
    """消息指向 bot 时自动下载其中的图片到本地，回填 ``seg.file_path``。

    仅在 is_to_me 场景调用，避免全量下载群图片。优先取 NapCat 本地缓存
    （同机零拷贝），否则从 URL 落盘到 workspace/uploads/image/。失败保持
    原状，AI 后续仍可通过 qq_download_file / web_download 按需下载。
    """
    from agent.channel.media import download_to_uploads

    async def _fetch_one(seg: MessageSegment) -> None:
        if seg.file_path and os.path.isfile(seg.file_path):
            return
        url = seg.url if seg.url.startswith(("http://", "https://")) else ""
        if not url and seg.file_id:
            try:
                result = await asyncio.wait_for(
                    api_caller("get_image", {"file": seg.file_id}), timeout=timeout
                )
            except Exception as exc:
                log(f"自动获取图片信息失败: {exc}", "DEBUG", tag="QQ")
                result = None
            info = result.get("data") if isinstance(result, dict) else None
            if isinstance(info, dict):
                local = _strip_file_prefix(str(info.get("file", "") or ""))
                if local and os.path.isfile(local):
                    seg.file_path = local
                    log(f"@bot 图片就绪（本地缓存）: {local}", "DEBUG", tag="QQ")
                    return
                cand = str(info.get("url", "") or "")
                if cand.startswith(("http://", "https://")):
                    url = cand
        if not url:
            return
        path = await download_to_uploads(url, SegmentType.IMAGE, save_name=seg.file_name)
        if path:
            seg.file_path = path

    targets = [s for s in segments if s.type == SegmentType.IMAGE]
    if targets:
        await asyncio.gather(*(_fetch_one(s) for s in targets), return_exceptions=True)


async def _parse_forward_message(
    forward_id: str,
    api_caller: Optional[ApiCaller],
    group_id: str = "",
    self_id: str = "",
    depth: int = 0,
    timeout: float = 5.0,
) -> str:
    """解析合并转发消息内容。

    为避免阻塞消息处理，API 调用有超时限制。
    """
    if depth >= MAX_FORWARD_DEPTH:
        return "[嵌套转发消息，层级过深]"

    if not forward_id or not api_caller:
        return "[合并转发消息]"

    try:
        result = await asyncio.wait_for(
            api_caller("get_forward_msg", {"message_id": forward_id}),
            timeout=timeout,
        )
        if not result or not result.get("data"):
            return "[合并转发消息]"

        messages = result["data"].get("messages", [])
        if not messages:
            return "[合并转发消息]"

        parts: List[str] = ["[合并转发消息]"]
        for msg in messages[:10]:
            sender = msg.get("sender", {})
            name = sender.get("card") or sender.get("nickname") or "未知"
            content_segs = msg.get("content", msg.get("message", []))
            # 使用同步解析
            text, _ = _parse_message_segments_sync(content_segs, group_id, self_id)
            text_preview = text[:100] if len(text) > 100 else text
            if text_preview:
                parts.append(f"  {name}: {text_preview}")

        return "\n".join(parts)
    except asyncio.TimeoutError:
        log(f"解析合并转发超时: forward_id={forward_id}", "DEBUG", tag="QQ")
        return "[合并转发消息]"
    except Exception as exc:
        log(f"解析合并转发失败: {exc}", "DEBUG", tag="QQ")
        return "[合并转发消息]"


def _extract_reply_id(raw_message: Any) -> str:
    """从消息段中提取回复引用的消息 ID。"""
    if not isinstance(raw_message, list):
        return ""
    for seg in raw_message:
        if seg.get("type") == "reply":
            return str(seg.get("data", {}).get("id", ""))
    return ""


def _check_to_me(data: Dict[str, Any]) -> bool:
    """判断消息是否 @bot 或为私聊。"""
    if data.get("message_type") == "private":
        return True

    raw_message = data.get("message", [])
    if not isinstance(raw_message, list):
        return False

    self_id = str(data.get("self_id", ""))
    for seg in raw_message:
        if seg.get("type") == "at":
            qq = str(seg.get("data", {}).get("qq", ""))
            if self_id and qq == self_id:
                return True
    return False


# ======================================================================
# JSON 卡片解析
# ======================================================================


def _strip_file_prefix(path: str) -> str:
    """移除 OneBot 文件路径的 file: 前缀。"""
    if path.startswith("file://"):
        # file:///abs/path -> /abs/path（保留根斜杠）
        return path[len("file://"):]
    if path.startswith("file:"):
        return path[len("file:"):]
    return path


def _build_media_segment(
    seg_type: SegmentType,
    seg_data: Dict[str, Any],
    mime_type: str = "",
) -> MessageSegment:
    """从 OneBot 媒体段数据构建 MessageSegment。

    `file` 字段仅当指向真实存在的本地文件时作为 file_path（同机部署零拷贝），
    否则视为文件名填入 file_name，避免产生误导性的假路径。
    file_id / size 一并保留，供 AI 按需调用 qq_download_file 下载。
    """
    raw_file = _strip_file_prefix(seg_data.get("file", "") or "")
    file_path = ""
    file_name = str(seg_data.get("name", "") or "")
    if raw_file:
        if os.path.isfile(raw_file):
            file_path = raw_file
        elif not file_name:
            file_name = raw_file

    raw_size = seg_data.get("size", seg_data.get("file_size", 0))
    try:
        file_size = int(raw_size)
    except (TypeError, ValueError):
        file_size = 0

    return MessageSegment(
        type=seg_type,
        url=str(seg_data.get("url", "") or ""),
        file_path=file_path,
        file_name=file_name,
        file_id=str(seg_data.get("file_id", "") or ""),
        file_size=file_size,
        mime_type=mime_type,
    )


def _get_str_val(detail: Dict[str, Any], key: str) -> Optional[str]:
    """安全从 detail 字典中提取非空字符串。"""
    value = detail.get(key)
    if isinstance(value, str):
        return value.strip() or None
    return None


def _extract_json_card_detail(json_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """从 JSON 卡片的 meta 中提取第一个有效 detail。"""
    meta = json_data.get("meta")
    if not isinstance(meta, dict):
        return None
    for key in ("detail_1", "detail_2", "detail_3"):
        detail = meta.get(key)
        if isinstance(detail, dict) and any(
            detail.get(k) for k in ("title", "desc", "url", "qqdocurl")
        ):
            return detail
    return None


def _parse_json_card(seg_data: Dict[str, Any]) -> str:
    """解析 JSON 卡片消息段（OneBot json 类型的 data 字典），返回文本摘要。

    格式：[json_card:由xxx转发自yyy的标题为zzz的卡片消息，链接为...]
    """
    try:
        raw = seg_data.get("data", "")
        if not raw:
            return "[JSON卡片]"
        json_data: Dict[str, Any] = json.loads(raw) if isinstance(raw, str) else raw

        detail = _extract_json_card_detail(json_data)

        if detail is None:
            # fallback：使用 prompt 字段
            prompt = json_data.get("prompt", "")
            if isinstance(prompt, str) and prompt.strip():
                clean = prompt.removeprefix("[QQ小程序]").strip()
                return f"[json_card:[卡片消息]{clean[:100]}]" if clean else "[json_card:[JSON卡片]]"
            return "[json_card:[JSON卡片]]"

        app_title = _get_str_val(detail, "title")
        card_desc = _get_str_val(detail, "desc")
        url_val = detail.get("qqdocurl") or detail.get("url")
        url: Optional[str] = url_val if isinstance(url_val, str) else None
        host = detail.get("host")
        host_nick_raw = host.get("nick") if isinstance(host, dict) else None
        host_nick: Optional[str] = host_nick_raw if isinstance(host_nick_raw, str) and host_nick_raw.strip() else None

        parts: List[str] = ["[卡片消息]"]
        if host_nick:
            parts.append(f"由{host_nick}")
        if app_title:
            parts.append(f"转发自{app_title}的" if host_nick else f"来自{app_title}的")
        if card_desc:
            desc = card_desc
            if desc.startswith('"') and desc.endswith('"'):
                desc = desc[1:-1]
            parts.append(f'标题为"{desc}"的')
        parts.append("卡片消息")
        if url:
            display = url if len(url) <= 50 else f"{url[:50]}..."
            parts.append(f"，链接为{display}")

        summary = "".join(parts)
        return f"[json_card:{summary}]"

    except (json.JSONDecodeError, Exception):
        return "[json_card:[JSON卡片]]"


# ======================================================================
# 通知事件解析
# ======================================================================


async def _parse_notice_event(
    data: Dict[str, Any],
    api_caller: Optional[ApiCaller] = None,
) -> Optional[AdapterMessage]:
    """解析通知事件（群成员变动、戳一戳、禁言、撤回等）。"""
    notice_text, is_to_me = await _format_notice(data, api_caller)
    if not notice_text:
        return None

    user_id = str(data.get("user_id", "system"))
    group_id = data.get("group_id")

    if group_id:
        channel = AdapterChannel(
            channel_id=str(group_id),
            channel_type=ChannelType.GROUP,
        )
    else:
        channel = AdapterChannel(
            channel_id=user_id,
            channel_type=ChannelType.PRIVATE,
        )

    message = AdapterMessage(
        sender=AdapterUser(
            platform="qq",
            user_id=user_id,
            user_name="",
        ),
        channel=channel,
        content=notice_text,
        segments=[MessageSegment(type=SegmentType.TEXT, content=notice_text)],
        kind=MessageKind.EVENT,
        is_to_me=is_to_me,
        timestamp=float(data.get("time", time.time())),
    )
    if data.get("notice_type") == "group_recall" and data.get("message_id") is not None:
        target = str(data["message_id"]).strip()
        if target:
            message.message_id = target
            message.mark_revision("recall", f"recall:{target}")
    return message


async def _format_notice(
    data: Dict[str, Any],
    api_caller: Optional[ApiCaller] = None,
) -> Tuple[str, bool]:
    """将通知事件格式化为可读文本。

    Returns:
        (notice_text, is_to_me): 格式化的通知文本和是否针对机器人
    """
    notice_type = data.get("notice_type", "")
    sub_type = data.get("sub_type", "")
    user_id = data.get("user_id", "")
    operator_id = data.get("operator_id", "")
    self_id = str(data.get("self_id", ""))

    if notice_type == "notify" and sub_type == "poke":
        target_id = str(data.get("target_id") or "")
        group_id = str(data.get("group_id") or "")
        sender_id = str((data.get("sender_id", user_id) if not group_id else user_id) or "")
        raw_info = data.get("raw_info")
        raw_info = raw_info if isinstance(raw_info, list) else []
        item2 = raw_info[2] if len(raw_info) > 2 else None
        item4 = raw_info[4] if len(raw_info) > 4 else None
        poke_style = item2.get("txt", "戳一戳") if isinstance(item2, dict) else "戳一戳"
        poke_suffix = item4.get("txt", "") if isinstance(item4, dict) else ""

        # 解析戳一戳动作图片 URL
        action_img = ""
        if len(raw_info) > 1 and isinstance(raw_info[1], dict) and raw_info[1].get("type") == "img":
            action_img = raw_info[1].get("src", "")

        def participant(identity: str) -> str:
            """以账号区分参与者，昵称仅辅助展示。"""
            if identity in ("", "0"):
                return "身份未知"
            if identity == self_id:
                return f"机器人自身（QQ:{identity}）"
            nickname = get_cached_nickname(group_id, identity) if group_id else ""
            return f"{nickname or '用户'}（QQ:{identity}）"

        is_poke_me = target_id not in ("", "0") and target_id == self_id
        text = f"(QQ戳一戳：发起者={participant(sender_id)}；被戳者={participant(target_id)}；动作={poke_style}"
        if poke_suffix:
            text += f"；附加文案={poke_suffix}"
        text += ")"

        if action_img:
            text = f"{text} [动作图片:{action_img}]"
        return text, is_poke_me

    if notice_type == "group_upload":
        file_info = data.get("file", {})
        file_name = file_info.get("name", "未知文件")
        file_size = file_info.get("size", 0)
        file_url = file_info.get("url", "")
        file_id = str(file_info.get("id", "") or "")

        # 尝试通过 get_file API 获取下载 URL
        if not file_url and api_caller and file_id:
            file_url = await _fetch_file_url(file_id, api_caller)

        size_display = _format_file_size(file_size)
        text = f"(用户 {user_id} 上传了文件: {file_name}, 大小: {size_display}"
        if file_url:
            text += f", 链接: {file_url}，可用 web_download 下载"
        elif file_id:
            text += f", file_id: {file_id}，可用 qq_download_file 下载到本地"
        text += ")"
        return text, False

    if notice_type == "group_increase":
        return f"(新成员 {user_id} 加入了群聊)", False

    if notice_type == "group_decrease":
        return f"(成员 {user_id} 离开了群聊)", False

    if notice_type == "group_ban":
        duration = data.get("duration", 0)
        if duration == 0:
            return f"(成员 {user_id} 被 {operator_id} 解除禁言)", False
        return f"(成员 {user_id} 被 {operator_id} 禁言 {_format_duration(duration)})", False

    if notice_type == "group_recall":
        if str(user_id) == str(operator_id):
            text = f"成员 {user_id} 撤回了一条消息"
        else:
            text = f"成员 {user_id} 的消息被 {operator_id} 撤回"
        recalled_content, _, _ = await _fetch_message_content(
            str(data.get("message_id", "") or ""),
            api_caller,
            str(data.get("group_id") or ""),
            self_id,
        )
        if recalled_content:
            text += f"；原消息：{recalled_content}"
        return f"({text})", False

    if notice_type == "group_admin":
        action = "被设为管理员" if sub_type == "set" else "被取消管理员"
        return f"(成员 {user_id} {action})", False

    if notice_type == "friend_add":
        return f"(用户 {user_id} 已成为好友)", True

    return "", False


async def _fetch_file_url(
    file_id: str,
    api_caller: ApiCaller,
    timeout: float = 3.0,
) -> str:
    """通过 get_file API 获取文件下载 URL。"""
    try:
        result = await asyncio.wait_for(
            api_caller("get_file", {"file_id": file_id}),
            timeout=timeout,
        )
        if result and result.get("data"):
            return result["data"].get("url", "") or result["data"].get("file", "")
    except asyncio.TimeoutError:
        log(f"获取文件 URL 超时: file_id={file_id}", "DEBUG", tag="QQ")
    except Exception as exc:
        log(f"获取文件 URL 失败: {exc}", "DEBUG", tag="QQ")
    return ""


def _format_file_size(size_bytes: int) -> str:
    """将字节数格式化为可读的文件大小。"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def _format_duration(seconds: int) -> str:
    """将秒数格式化为可读的时长。"""
    if seconds < 60:
        return f"{seconds}秒"
    if seconds < 3600:
        return f"{seconds // 60}分钟"
    if seconds < 86400:
        h, m = divmod(seconds, 3600)
        return f"{h}小时{m // 60}分钟" if m >= 60 else f"{h}小时"
    d, remainder = divmod(seconds, 86400)
    h = remainder // 3600
    return f"{d}天{h}小时" if h else f"{d}天"
