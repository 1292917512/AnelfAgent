"""执行回执的业务判定，工具调度、恢复账本和执行摘要共用。

模型可见：区分投递确认、等待结束和任务成功。失败后保留重新决定是否等待的机会。
Token：沿用工具配对位置，推迟等待时增加一条约 60 token 的回执。
缓存：只影响当轮工具结果和执行记录，不改稳定前缀。
"""
from __future__ import annotations

from agent.channel.delivery import confirmed_delivery_scope, is_delivery_tool
from core.tool_errors import ErrorCause, tool_error
from core.tool_results import ToolResultStatus, tool_result_status


def operation_status(name: str, payload: object) -> ToolResultStatus:
    """工具正常返回不代表其等待的任务已成功，也不代表消息已送达。"""
    status = tool_result_status(payload)
    if status != "ok":
        return status
    if is_delivery_tool(name) and not confirmed_delivery_scope(payload):
        return "unknown"
    if name == "wait_background_tasks" and isinstance(payload, dict):
        if payload.get("reason") in ("timeout", "interrupted", "alert"):
            return "incomplete"
        if payload.get("reason") == "completed":
            if payload.get("task_success") is False:
                return "error"
            if payload.get("completion_ready") is False:
                return "incomplete"
    return status


def deferred_wait(*, needs_attention: bool, new_input: bool) -> str | None:
    """等待前先反馈需要决策的新事实，后台执行权仍归任务自身。"""
    if not needs_attention and not new_input:
        return None
    reason = "同批已有失败或未确认回执" if needs_attention else "本轮决策期间有新消息到达"
    return tool_error(
        f"{reason}，本次未进入等待", cause=ErrorCause.STATE, code="WAIT_DEFERRED", retryable=True,
        hint="后台任务未取消。先核对回执和来信，未知结果勿重复执行；需要时可再次等待。",
    )
