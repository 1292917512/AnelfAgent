"""外部消息排队规则。

模型沿会话历史收到频道选中的群聊消息，包括未提及它的普通聊天。
触发一个正常思考回合，消息本身不额外占用 token。
排队只影响调度，不改动提示词稳定前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from agent.messages import Everything, EverythingGroup
from core.log import log

if TYPE_CHECKING:
    from agent.storage.data_center import ConversationData


@contextmanager
def optional_input_step(anything: Everything, action: str) -> Iterator[None]:
    """隔离已提交来信的辅助处理故障。写入、排队、主循环登记和取消必须正常传播。"""
    try:
        yield
    except Exception as exc:
        row_id = getattr(anything, "_conversation_row_id", 0)
        log(f"来信辅助处理失败 [{action}] row_id={row_id}: {type(exc).__name__}", "WARNING", tag="思维")


async def persist_inbound(data: ConversationData, anything: Everything) -> bool:
    """只重试未提交的来信写入。入队、工具唤醒和画像维护不重放。"""
    try:
        return await data.add_conversation_record_by_everything(anything)
    except Exception as exc:
        if getattr(anything, "_conversation_row_id", 0):
            raise
        log(f"来信写入失败，退避重试: {type(exc).__name__}", "WARNING", tag="运行时")
    await asyncio.sleep(0.5)
    return await data.add_conversation_record_by_everything(anything)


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
        log(f"反思中忽略未指向机器人的群事件: {anything.entity_scope}", "DEBUG", tag="思维")
        return False
    return True
