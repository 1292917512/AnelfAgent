"""频道系统平台无关消息模型。

所有频道将平台原始消息转换为此处定义的统一模型，
核心层仅与这些模型交互，从而实现平台解耦。

包含：
- 入站消息模型（AdapterMessage / MessageSegment）
- 出站消息模型（SendRequest / SendResponse / SendSegment）
- 实体信息模型（ChannelUser / ChannelInfo）
- 健康探针模型（HealthStatus）
- 命令系统模型（CommandResponse）
"""

from __future__ import annotations

import time
import uuid
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from agent.messages.revision import MessageRevision, RevisionAction

# ======================================================================
# 枚举
# ======================================================================


class ChannelType(str, Enum):
    """频道/会话类型。"""

    PRIVATE = "private"
    GROUP = "group"


class MessageKind(str, Enum):
    """入站消息类别 — 区分真人聊天与平台自动推送。

    - CHAT: 真人聊天消息（私聊/群聊/直播弹幕），默认
    - NOTIFICATION: 平台通知推送（回复/@/点赞等，非对方主动发起的对话），
      频道应将其路由到通知中心会话（见 ``notification_channel``），
      历史中以 [kind:notification] 标签标注
    - EVENT: 场景事件（直播间礼物/醒目留言/大航海等），留在原场景会话，
      历史以 [kind:event] 标注
    - SYSTEM: 系统消息（连接状态/平台公告），历史以 [kind:system] 标注
    """

    CHAT = "chat"
    NOTIFICATION = "notification"
    EVENT = "event"
    SYSTEM = "system"


# 通知中心会话 ID（每平台一个聚合收件箱，与真实聊天会话隔离）
NOTIFICATION_CHANNEL_ID = "notification"


def notification_channel(platform_name: str) -> "AdapterChannel":
    """平台通知中心会话（PRIVATE 语义；通知聚合投递处，不支持直接回复）。"""
    return AdapterChannel(
        channel_id=NOTIFICATION_CHANNEL_ID,
        channel_type=ChannelType.PRIVATE,
        channel_name=f"{platform_name}通知中心",
    )


def notification_sender(platform: str, platform_name: str) -> "AdapterUser":
    """通知中心虚拟发送者（真实行为人在正文中标注）。"""
    return AdapterUser(
        platform=platform,
        user_id=f"{platform}_notify",
        user_name=f"{platform_name}通知中心",
    )


class SegmentType(str, Enum):
    """消息段类型。"""

    TEXT = "text"
    IMAGE = "image"
    VOICE = "voice"
    AUDIO = "audio"
    VIDEO = "video"
    AT = "at"
    FILE = "file"
    LOCATION = "location"
    FORWARD = "forward"
    JSON_CARD = "json_card"


# ======================================================================
# 消息段
# ======================================================================


class MessageSegment(BaseModel):
    """接收到的消息段。"""

    type: SegmentType = SegmentType.TEXT
    content: str = ""
    url: str = ""
    file_path: str = ""
    at_user_id: str = ""
    mime_type: str = ""
    duration: float = 0
    file_name: str = ""
    file_id: str = ""
    file_size: int = 0
    media_group_id: str = ""
    download_status: Literal["", "pending", "failed", "too_large"] = ""
    download_tool: str = ""
    transient_url: bool = False  # 短效链接只供当轮读取，历史按原生位置重取


class SendSegment(BaseModel):
    """待发送的消息段。"""

    type: SegmentType = SegmentType.TEXT
    content: str = ""
    file_path: str = ""
    at_user_id: str = ""
    at_nickname: str = ""
    mime_type: str = ""
    caption: str = ""
    parse_mode: Optional[str] = None


# ======================================================================
# 平台无关实体
# ======================================================================


class AdapterUser(BaseModel):
    """平台用户。"""

    platform: str
    user_id: str
    user_name: str = ""
    avatar: str = ""


class AdapterChannel(BaseModel):
    """频道 / 会话。"""

    channel_id: str
    channel_type: ChannelType = ChannelType.PRIVATE
    channel_name: str = ""


# ======================================================================
# 收发消息
# ======================================================================


class AdapterMessage(BaseModel):
    """适配器接收到的消息（平台无关）。"""

    message_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:16])
    sender: AdapterUser
    channel: AdapterChannel
    content: str = ""
    segments: List[MessageSegment] = Field(default_factory=list)
    kind: MessageKind = MessageKind.CHAT
    revision: MessageRevision | None = None
    is_to_me: bool = False
    addressed_by: Literal["", "mention", "reply", "thread", "interaction"] = ""
    received_ns: int = Field(default_factory=time.time_ns)
    trigger_mind: bool = True
    timestamp: float = Field(default_factory=time.time)
    reply_to_id: str = ""
    reply_content: str = ""
    # 显式子会话标识（http_api 多会话等）；空则沿用 channel.channel_id 自然会话
    session_id: str = ""

    def mark_revision(self, action: RevisionAction, event_id: str) -> None:
        """原生消息 ID 可供引用，变更 ID 只表示这次操作。"""
        if not self.message_id or not event_id or self.message_id == event_id:
            raise ValueError("变更事件必须能与原消息区分")
        self.revision = MessageRevision(action=action, event_id=event_id)
        self.kind = MessageKind.EVENT
        if action in ("recall", "attachment"):
            self.trigger_mind = False


class AdapterSendRequest(BaseModel):
    """适配器发送请求（平台无关）。"""

    adapter_key: str
    channel: AdapterChannel
    content: str = ""
    segments: List[SendSegment] = Field(default_factory=list)
    reply_to: Optional[str] = None
    parse_mode: Optional[str] = None
    media_urls: Optional[List[str]] = None
    buttons: Optional[List[List[dict]]] = None
    thread_id: Optional[int] = None


class SendRequest(BaseModel):
    """统一发送请求 — 频道适配器的唯一发送入口。

    所有发送动作（文本、图片、文件、@、回复等）都打包成 SendRequest，
    由频道适配器的 forward_message() 处理。传输重试复用 submission_id，主动再次发送须创建新请求。
    """

    adapter_key: str
    channel: AdapterChannel
    segments: List[SendSegment] = Field(default_factory=list)
    reply_to: Optional[str] = None
    parse_mode: Optional[str] = None
    silent: bool = False
    thread_id: Optional[int] = None
    submission_id: str = Field(default_factory=lambda: uuid.uuid4().hex, min_length=1, max_length=128)
    extra: Dict[str, Any] = Field(default_factory=dict)


class TextRelay(BaseModel):
    """频道声明转述的实际目标与内容。禁止把原会话的引用或输入行当作目标平台的消息。"""

    channel_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    content: str = Field(min_length=1)


class SendResponse(BaseModel):
    """统一发送响应。"""

    success: bool
    message_id: Optional[str] = None
    error: Optional[str] = None
    code: str | int | None = None
    hint: str | None = None
    retryable: bool | None = None
    message_ids: List[str] = Field(default_factory=list)
    status: str | None = None
    outcome: str | None = None
    parts_completed: int | None = None
    parts_total: int | None = None
    completed_segments: list[int] | None = None  # 独立消息段允许跳过失败项，序号从 1 开始
    part_outcome: str | None = None
    confirmed_content: str | None = None
    accepted_parts: list[str] | None = None
    submitted_reply_to: str | None = None
    submitted_thread: str | None = None
    file_ids: list[str] | None = None
    methods: list[str] | None = None


# ======================================================================
# 实体信息（自身 / 用户 / 频道）
# ======================================================================


class ChannelUserRole(str, Enum):
    """用户在频道中的角色。"""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    GUEST = "guest"


class ChannelUser(BaseModel):
    """平台用户信息（统一返回模型）。"""

    platform: str
    user_id: str
    user_name: str = ""
    avatar: str = ""
    role: ChannelUserRole = ChannelUserRole.MEMBER
    is_bot: bool = False
    extra: Dict[str, Any] = Field(default_factory=dict)


class ChannelInfo(BaseModel):
    """频道 / 会话信息（统一返回模型）。"""

    channel_id: str
    channel_name: str = ""
    channel_type: ChannelType = ChannelType.PRIVATE
    member_count: Optional[int] = None
    avatar: str = ""
    description: str = ""
    extra: Dict[str, Any] = Field(default_factory=dict)


# ======================================================================
# 健康探针
# ======================================================================


class InboxProgress(BaseModel):
    """收件箱处理进度，无消息正文和收件人信息。"""

    pending: int
    processing: int
    retrying: int
    oldest_seconds: int
    max_attempts: int
    last_error: str = ""
    last_processed_at: float | None = None
    awaiting_receipt: int = 0
    last_receipt_at: float | None = None
    running: bool = True


class HealthStatus(BaseModel):
    """频道健康状态。"""

    healthy: bool
    inbox: InboxProgress | None = None
    detail: str = ""
    last_error: Optional[str] = None
    last_success_at: Optional[float] = None
    latency_ms: Optional[float] = None


# ======================================================================
# 命令系统
# ======================================================================


class CommandResponseStatus(str, Enum):
    """命令响应状态。"""

    PROCESSING = "processing"
    WAITING = "waiting"
    SUCCESS = "success"
    ERROR = "error"
    UNAUTHORIZED = "unauthorized"


class CommandResponse(BaseModel):
    """命令执行响应。"""

    status: CommandResponseStatus
    message: str = ""
    output_segments: List[SendSegment] = Field(default_factory=list)
    wait_options: List[str] = Field(default_factory=list)
    wait_timeout: Optional[float] = None
    callback_cmd: Optional[str] = None
    context_data: Dict[str, Any] = Field(default_factory=dict)
    on_timeout_message: str = "操作超时，已取消"
