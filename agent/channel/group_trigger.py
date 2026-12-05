"""群聊提及策略。

模型从原会话历史看到已接收的消息，抽中的普通消息可唤醒思考。
采样不增加提示词，只有被唤醒的回合产生推理开销。
采样在入站层完成，不改变稳定前缀。
"""

from hashlib import blake2b

from pydantic import Field

from .base import ChannelConfig


class GroupMentionConfig(ChannelConfig):
    """支持群聊提及策略的频道共用的采样配置。"""

    unmentioned_trigger_percent: float = Field(
        default=0, ge=0, le=100, json_schema_extra={"visible_when": "require_mention", "min": 0, "max": 100},
        description="开启「仅 @ 回应」时，每条未 @ 机器人的群聊消息触发思考的概率（0–100%，0 关闭）",
    )


def sample_unmentioned_group_message(percent: float, chat_id: str, message_id: str) -> bool:
    """按会话和平台消息 ID 采样，同一条消息重投时保持原决定。"""
    if percent <= 0:
        return False
    if percent >= 100:
        return True
    sample = blake2b(f"{chat_id}\0{message_id}".encode(), digest_size=8).digest()
    return int.from_bytes(sample, "big") < percent / 100 * (1 << 64)
