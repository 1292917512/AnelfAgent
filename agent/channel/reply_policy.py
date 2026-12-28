"""频道声明的回复入口、工具分组和操作规则。

Model Experience: 运行中频道声明入口工具、规则与默认召回强度；消息和 SDK 可覆盖召回。
Token effect: 精简目录与按需召回减少无关 schema 和记忆，手动发现与召回仍可用。
Cache effect: 规则放在历史后的 channel_policy 层，召回策略不改写 stable 前缀。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent.channel.manager import ChannelManager
    from agent.memory.recall_policy import RecallPolicy


@dataclass(frozen=True)
class ReplyToolResult:
    """本轮已返回的工具事实；不包含模型独白或结束备注。"""

    name: str
    payload: object


@dataclass(frozen=True)
class ReplyPolicy:
    """频道回复约定；默认保留普通频道的元决策和工具发现行为。"""

    direct_reply: bool = False
    tool_groups: tuple[str, ...] = ()
    instructions: str = ""
    # None 沿用全局目录；显式名单只自动注入这些工具，仍允许本会话发现/激活。
    initial_tools: tuple[str, ...] | None = None
    recall_policy: RecallPolicy | None = None
    handoff_to_events: Callable[[Sequence[ReplyToolResult]], bool] | None = None
    # 邮件线程、按原消息结算的请求等只可向唯一来信自动提交最终正文。
    reply_to_origin: bool = False


def get_reply_policy(adapter_key: str, manager: ChannelManager | None = None) -> ReplyPolicy:
    """只读取运行中频道的声明，未知或停用频道不注入规则。"""
    from agent.channel.channel_types import ChannelStatus

    if not adapter_key:
        return ReplyPolicy()
    if manager is None:
        from agent.channel.manager import get_channel_manager

        manager = get_channel_manager()
    channel = manager.get(adapter_key)
    if channel is None or getattr(channel, "status", None) != ChannelStatus.RUNNING:
        return ReplyPolicy()
    policy = getattr(channel, "reply_policy", None)
    return policy if isinstance(policy, ReplyPolicy) else ReplyPolicy()
