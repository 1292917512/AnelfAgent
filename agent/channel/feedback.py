"""将平台输入状态绑定到一次真实回复。状态失败不能中断思考或重发消息。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from agent.messages import parse_entity_scope
from core.log import log

from .channel_types import ChannelStatus


@asynccontextmanager
async def reply_feedback(scope: str, *, has_input: bool) -> AsyncIterator[None]:
    """仅在当前频道愿意展示时启动，正常结束、中断与取消共享清理。"""
    from .manager import get_channel_manager

    _, adapter, address, session = parse_entity_scope(scope)
    channel = get_channel_manager().get(adapter) if has_input and adapter else None
    interval = getattr(channel, "typing_interval", None)
    if (channel is None or interval is None or channel.status != ChannelStatus.RUNNING
            or not channel.config.typing_indicator):
        yield
        return

    async def indicate() -> None:
        while channel.status == ChannelStatus.RUNNING and channel.config.typing_indicator:
            try:
                await channel.set_typing(address, session, active=True)
            except Exception as exc:
                log(f"{adapter} 输入状态不可用: {type(exc).__name__}", "DEBUG", tag="通道")
                return
            if not interval:
                return
            await asyncio.sleep(interval)

    pulse = asyncio.create_task(indicate(), name=f"{adapter}-typing")
    try:
        yield
    finally:
        pulse.cancel()
        await asyncio.gather(pulse, return_exceptions=True)
        if channel.status == ChannelStatus.RUNNING:
            try:
                async with asyncio.timeout(1):
                    await channel.set_typing(address, session, active=False)
            except Exception as exc:
                log(f"{adapter} 输入状态清理失败: {type(exc).__name__}", "DEBUG", tag="通道")
