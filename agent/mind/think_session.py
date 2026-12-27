"""思维会话上下文管理 — scope 绑定 + 会话令牌 + 会话收尾的统一封装。

一次思维会话（reply / reflect）的生命周期：
1. 进入：绑定对话 scope（工具激活隔离）+ 生成一次性会话令牌（防注入）
2. 进行：think_loop 多轮 LLM 调用
3. 退出：常驻会话消耗一轮激活周期，一次性会话释放工具和缓存基线

reply 与 reflect 共用本管理器，避免散落的 bind/reset 样板代码。

模型可见：会话空间有明确目标，内部空间无默认频道；外部感知不修改绑定。
Token 影响：不增加模型调用，当前空间说明复用执行上下文。
缓存影响：绑定仅在运行期生效，不改变稳定前缀。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:
    from agent.mind.tool_assembly import ToolAssembly


@dataclass(frozen=True)
class ContextUsage:
    """当前执行的窗口与最近一次模型输入用量。"""

    context_window: int
    tokens_used: int


current_context_usage: ContextVar[ContextUsage | None] = ContextVar("context_usage", default=None)


@contextmanager
def think_session(
        tool_assembly: ToolAssembly,
        scope: str,
        *,
        with_token: bool = True,
        clear_dynamic_tools: bool = True,
) -> Iterator[str]:
    """思维会话上下文管理器。

    Args:
        tool_assembly: 当前执行共用的工具装配器
        scope: 对话 scope（工具激活状态按 scope 隔离）
        with_token: 是否生成一次性会话令牌（reflect 等内部会话可关闭）
        clear_dynamic_tools: 常驻会话退出时是否按粘性配置清理动态工具
    """
    from agent.channel.context import bind_current_channel, reset_current_channel
    from agent.llm.scope_usage import is_ephemeral_scope
    from agent.messages import parse_entity_scope
    from agent.mind.tool_activation import tool_activation
    from agent.security.session_token import bind_token, generate_token, reset_token
    from core.conversation_scope import bind_scope, reset_scope

    ephemeral = is_ephemeral_scope(scope)
    scope_token = bind_scope(scope)
    channel_token = bind_current_channel(parse_entity_scope(scope)[1] or None)
    usage_token = current_context_usage.set(None)
    token_ctx = bind_token(generate_token()) if with_token else None
    try:
        yield scope
    finally:
        current_context_usage.reset(usage_token)
        if not ephemeral:
            tool_activation.consume_round(scope)
        reset_scope(scope_token)
        if token_ctx is not None:
            reset_token(token_ctx)
        reset_current_channel(channel_token)
        if ephemeral:
            from agent.context.prefix_guard import prefix_guard
            from agent.context.prompt_layers import prompt_cache_manager
            from agent.context.snapshot import context_snapshot
            from agent.llm.prompt_cache import release_scope_idle
            from agent.mind.execution.compression import file_state_cache_port

            tool_activation.clear_scope(scope)
            prefix_guard.reset(scope)
            prompt_cache_manager.release_scope(scope)
            context_snapshot.release_scope(scope)
            release_scope_idle(scope)
            if file_state_cache_port.bound:
                file_state_cache_port.get().clear_scope(scope)
        if ephemeral or clear_dynamic_tools:
            tool_assembly.clear_dynamic_tools(scope=scope, force=ephemeral)
