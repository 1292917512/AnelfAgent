"""工具调用状态与业务操作结果的共同判定。

模型可见：任务、工作流和执行摘要按同一回执说明执行失败、等待未完成和投递未确认。
Token 影响：仅异常时补充一句简短原因，不增加模型调用。
缓存影响：仅动态工具结果和恢复记录使用，不改稳定前缀。
"""
from __future__ import annotations

from typing import Any, NamedTuple

from agent.channel.delivery import confirmed_delivery_scope, is_delivery_tool
from agent.context.tool_pairing import tool_result_functions
from core.tool_results import (
    ToolResultStatus,
    extract_error_text,
    parse_tool_result_json,
    pending_task_ids,
    tool_result_status,
)


class OperationReceipt(NamedTuple):
    status: ToolResultStatus
    error: str = ""

    @property
    def issue(self) -> str:
        """已受理可以交接；缺少完成证据时说明原因，不推断副作用未发生。"""
        if self.error:
            return self.error
        if self.status == "unknown":
            return "工具结果未确认，请核验实际状态"
        if self.status == "incomplete":
            return "任务未满足完成条件，请核验后续跑"
        return ""


def operation_receipt(name: str, payload: object) -> OperationReceipt:
    """等待请求成功、任务执行成功、消息投递成功分别以各自的证据为准。"""
    status = tool_result_status(payload)
    if status != "ok":
        return OperationReceipt(status, extract_error_text(payload))
    if is_delivery_tool(name) and not confirmed_delivery_scope(payload):
        return OperationReceipt("unknown")
    if name == "wait_background_tasks":
        if not isinstance(payload, dict) or payload.get("reason") != "completed" or payload.get("done") is False:
            return OperationReceipt("incomplete")
        if payload.get("task_success") is False:
            return OperationReceipt("error", "后台任务执行失败")
        if payload.get("task_success") is not True or payload.get("completion_ready") is not True:
            return OperationReceipt("incomplete")
    return OperationReceipt("ok")


class OperationReview(NamedTuple):
    receipt_count: int
    unresolved: bool


def review_operations(messages: list[dict[str, Any]]) -> OperationReview:
    """无总结时核对整轮证据。只有同任务后续明确完成，才能消解先前的临时等待。"""
    functions = tool_result_functions(messages)
    count = 0
    pending: set[str] = set()
    unresolved = False
    for index, message in enumerate(messages):
        if message.get("role") != "tool":
            continue
        count += 1
        name = functions.get(index, {}).get("name") or message.get("name") or ""
        content = message.get("content")
        payload = parse_tool_result_json(content) if isinstance(content, str) else content
        receipt = operation_receipt(name, payload)
        if name == "wait_background_tasks" and index in functions and isinstance(payload, dict):
            task_id = payload.get("task_id")
            if isinstance(task_id, str) and task_id.strip():
                if (receipt.status == "incomplete" and payload.get("done") is False
                        and payload.get("task_success") is None
                        and payload.get("reason") in ("timeout", "alert", "interrupted")):
                    pending.add(task_id)
                    continue
                if receipt.status == "ok" and payload.get("done") is True:
                    pending.discard(task_id)
        if receipt.issue:
            unresolved = True
        elif receipt.status == "accepted":
            handles = pending_task_ids(payload)
            if handles and not is_delivery_tool(name):
                pending.update(handles)
            else:
                unresolved = True
    return OperationReview(count, unresolved or bool(pending))
