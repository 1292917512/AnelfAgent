"""把单条按键口令交给回复轮的正常工具处理器。普通对话、恢复和反思没有快捷分支。

模型可见：与常规调用相同的工具结果及执行步骤，未确认的动作须重新询问。
Token：查找、聚焦或滚动减少一至三轮调用生成，最终回答仍由原有模型完成。
缓存：仅追加本轮工具配对，不修改工具注册、可见性或稳定提示。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agent.mind.execution.messages import input_revised
from agent.mind.execution.state import ExecutionContext, RoundOutcome, RoundState, ThinkMode
from core.tool_context import request_trace
from core.tool_errors import ErrorCause, tool_error

if TYPE_CHECKING:
    from agent.llm.types import ToolCall
    from agent.realtime.shortcuts import DesktopShortcut


def _candidate(scope: str) -> DesktopShortcut | None:
    trace = request_trace()
    message_id = trace.get("message_id", "")
    if not message_id.startswith("rt-") or trace.get("scope") != scope:
        return None
    from agent.realtime.engine import get_realtime_engine
    return get_realtime_engine().shortcut_for(scope, message_id)


async def run_shortcut_step(ctx: ExecutionContext, state: RoundState, limit: int) -> RoundOutcome:
    """每轮至多一个工具，方法发现和取景后都要重新装配目录、合并新输入并检查中断。"""
    if (ctx.mode is not ThinkMode.REPLY or ctx.summary_only or not ctx.anything or state.iteration >= 3
            or (limit > 0 and state.iteration + 1 >= limit)):
        return RoundOutcome.PROCEED
    shortcut = _candidate(ctx.current_scope)
    if not shortcut or shortcut.closed or shortcut.dispatching:
        return RoundOutcome.PROCEED
    if (len(ctx.anything._reply_input_ids) != 1 or ctx.anything._reply_recovered
            or ctx.anything._trace_input_preview != shortcut.preview
            or (state.iteration and not shortcut.last_call) or await input_revised(ctx, state)):
        shortcut.closed = True
        return RoundOutcome.PROCEED
    call = shortcut.next_call(state.available_tool_names, ctx.tool_chain)
    if not call:
        shortcut.closed = True
        if not shortcut.last_call or shortcut.last_call.name != "desktop_act":
            ctx.execution_steps.append("语音快捷步骤已结束，没有发送输入。目标不唯一或未确认时请先询问。")
        return RoundOutcome.PROCEED

    from agent.llm.types import ChatResult
    from agent.mind.execution.tool_round import _handle_tool_round
    from agent.realtime.shortcuts import foreground

    identity = call.id, call.name, call.arguments

    async def check_dispatch(current: ToolCall) -> str | None:
        """审批可能跨越切窗、改参和掉线。仅信任本轮实际生成的那一次调用。"""
        if (identity == (current.id, current.name, current.arguments)
                and shortcut.dispatching and shortcut.active and await foreground() == shortcut.window
                and shortcut.active and _candidate(ctx.current_scope) is shortcut):
            return None
        return tool_error("口令、前台窗口或会话已变化，未执行。请重新观察并等待用户指令。",
                          cause=ErrorCause.STATE, retryable=False, input_outcome="not_started")

    shortcut.dispatching = True
    previous = state.pending_start
    try:
        result = ChatResult(content="", tool_calls=[call])
        return await _handle_tool_round(ctx, state, result, result.tool_calls, dispatch_guard=check_dispatch)
    finally:
        shortcut.dispatching = False
        if previous is not None:
            state.pending_start = previous
        if call.name == "desktop_act" or state.input_revised or state.interrupted:
            shortcut.closed = True
            ctx.execution_steps.append("本次语音口令已处理，按工具回执报告实际效果，禁止重放。")
