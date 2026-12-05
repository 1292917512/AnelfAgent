"""把平台原生的身份、会话与附件映射为普通频道消息。"""

from __future__ import annotations

import time

from agent.channel.group_trigger import sample_unmentioned_group_message
from agent.channel.schemas import AdapterChannel, AdapterMessage, AdapterUser, ChannelType, MessageSegment, SegmentType


def media_kind(mime: str) -> SegmentType:
    return {"image": SegmentType.IMAGE, "video": SegmentType.VIDEO, "audio": SegmentType.AUDIO}.get(
        mime.lower().partition("/")[0], SegmentType.FILE
    )


def incoming(
    platform: str,
    *,
    room: str,
    user: str,
    mid: str,
    text: str,
    group: bool = False,
    mentioned: bool = False,
    require_mention: bool = True,
    percent: float = 0,
    username: str = "",
    room_name: str = "",
    session: str = "",
    reply: str = "",
    timestamp: float | None = None,
    media: list[MessageSegment] | None = None,
) -> AdapterMessage:
    if not room or not user or not mid:
        raise ValueError("平台消息缺少发送者、会话或消息 ID")
    addressed = not group or mentioned
    segs = [MessageSegment(content=text)] if text else []
    segs.extend(media or [])
    return AdapterMessage(
        message_id=mid,
        sender=AdapterUser(platform=platform, user_id=user, user_name=username or user),
        channel=AdapterChannel(
            channel_id=room,
            channel_name=room_name or room,
            channel_type=ChannelType.GROUP if group else ChannelType.PRIVATE,
        ),
        content=text or " ".join(s.file_name or s.type.value for s in media or []),
        segments=segs,
        session_id=session,
        reply_to_id=reply,
        timestamp=timestamp if timestamp is not None else time.time(),
        is_to_me=addressed,
        trigger_mind=addressed or not require_mention or sample_unmentioned_group_message(percent, room, mid),
    )
