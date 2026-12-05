"""外部消息排队规则。

模型沿会话历史收到频道选中的群聊消息，包括未提及它的普通聊天。
触发一个正常思考回合，消息本身不额外占用 token。
排队只影响调度，不改动提示词稳定前缀。
"""

from __future__ import annotations

from agent.messages import Everything, EverythingGroup
from core.log import log


def should_enqueue_external_message(anything: Everything, *, reflecting: bool) -> bool:
    """判断外部消息是否应进入待回复队列。"""
    if not bool(getattr(anything, "trigger_mind", True)):
        return False
    text = (anything.get_text_content() or "").strip()
    has_media = bool(getattr(anything, "images", None) or getattr(anything, "media_segments", None))
    if not text and not has_media:
        log(f"忽略空消息入队: {anything.entity_scope}", "DEBUG", tag="思维")
        return False
    if (
        reflecting
        and isinstance(anything, EverythingGroup)
        and anything.message_kind != "chat"
        and not bool(getattr(anything, "to_me", False))
    ):
        return False
    return True
