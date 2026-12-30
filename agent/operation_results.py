"""工具调用状态与业务操作结果的共同判定。

模型可见：任务、工作流和执行摘要按同一回执区分暂缓未执行、执行失败、等待未完成和投递未确认。
Token 影响：按需携带子任务编号和完成摘要，普通同步结果无增量，不增加模型调用。
缓存影响：本次执行只累计回执状态，不把内部计数或未决集合写入模型消息和缓存前缀。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from agent.channel.delivery import confirmed_delivery_scope, is_delivery_tool
from agent.context.tool_pairing import orphan_tool_call_ids, tool_result_functions
from core.tool_errors import ErrorCause, tool_error
from core.tool_results import (
    ToolResultStatus,
    extract_error_text,
    parse_tool_result_json,
    pending_task_ids,
    tool_result_status,
)

if TYPE_CHECKING:
    from agent.mind.background.tasks import BackgroundTaskRegistry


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
        if self.status == "deferred":
            return "操作已暂缓，尚未执行"
        return ""


def operation_receipt(name: str, payload: object) -> OperationReceipt:
    """等待请求成功、任务执行成功、消息投递成功分别以各自的证据为准。"""
    status = tool_result_status(payload)
    # 旧执行记录只有调度原因码，读取时还原未派发事实，显式回执优先。
    if status == "deferred" or (
        isinstance(payload, dict) and not payload.get("outcome") and status in ("ok", "error")
        and (payload.get("code") == "INPUT_REVISED"
             or name == "wait_background_tasks" and payload.get("code") == "WAIT_DEFERRED")
    ):
        return OperationReceipt("deferred")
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


async def await_tool_receipt(
    registry: BackgroundTaskRegistry | None, scope: str, task_ids: tuple[str, ...], submission: dict[str, Any],
    *, sensitive: bool = False,
) -> str:
    """在原会话内核对提交结果；丢失句柄时保留未知状态，禁止自动重派。"""
    if not task_ids or registry is None:
        return tool_error("工具已受理，缺少可等待的任务回执，请核验实际结果",
                          cause=ErrorCause.STATE, retryable=False, outcome="unknown")
    try:
        results = await registry.wait_for_results(scope or "_global", task_ids)
    except ValueError:
        return tool_error("工具已受理，当前会话找不到对应任务，请核验实际结果",
                          cause=ErrorCause.STATE, retryable=False, outcome="unknown")
    completions = [{"task_id": item.task_id, "success": item.success, "completion_ready": item.completion_ready,
                    "summary": item.summary} for item in results]
    for item in results:
        if not item.completion_ready:
            detail = "敏感任务结果已隐藏" if sensitive else item.summary
            facts: dict[str, Any] = {} if sensitive else {"submission": submission, "completions": completions}
            return tool_error(f"任务 {item.task_id} 未满足完成条件：{detail}",
                              cause=ErrorCause.STATE, retryable=False, **facts)
    return json.dumps({"ok": True, "status": "completed", "submission": submission,
                       "completions": completions}, ensure_ascii=False)


class OperationReview(NamedTuple):
    receipt_count: int
    unresolved: bool


@dataclass(slots=True)
class OperationTracker:
    """一次执行的交付状态。按调用顺序接收原始事实，独立于展示裁剪与历史压缩。"""

    _count: int = 0
    _failed: bool = False
    _pending: set[str] = field(default_factory=set)

    def record(self, name: str, payload: object, receipt: OperationReceipt, *, paired: bool = True) -> None:
        deferred = receipt.status == "deferred"
        if not deferred:
            self._count += 1
        if self._failed:
            return
        if name == "wait_background_tasks" and paired and isinstance(payload, dict):
            task_id = payload.get("task_id")
            if isinstance(task_id, str) and task_id.strip():
                if deferred or (receipt.status == "incomplete" and payload.get("done") is False
                                and payload.get("task_success") is None
                                and payload.get("reason") in ("timeout", "alert", "interrupted")):
                    self._pending.add(task_id)
                    return
                if receipt.status == "ok" and payload.get("done") is True:
                    self._pending.discard(task_id)
        if deferred:
            return
        if receipt.issue:
            self._failed = True
        elif receipt.status == "accepted":
            handles = pending_task_ids(payload)
            if handles and not is_delivery_tool(name):
                self._pending.update(handles)
            else:
                self._failed = True

    def review(self) -> OperationReview:
        """只交付计数和结论，执行参数、正文及任务编号不随终态流转。"""
        return OperationReview(self._count, self._failed or bool(self._pending))


def review_operations(messages: list[dict[str, Any]]) -> OperationReview:
    """兼容仅提供消息链的执行方，按同一响应配对，孤立回执不能消解未决任务。"""
    functions = tool_result_functions(messages)
    tracker = OperationTracker()
    for index, message in enumerate(messages):
        if message.get("role") != "tool":
            continue
        name = functions.get(index, {}).get("name") or message.get("name") or ""
        content = message.get("content")
        payload = parse_tool_result_json(content) if isinstance(content, str) else content
        tracker.record(name, payload, operation_receipt(name, payload), paired=index in functions)
    result = tracker.review()
    if not result.unresolved and orphan_tool_call_ids(messages):
        return OperationReview(result.receipt_count, True)
    return result


def completion_review(completion: dict[str, Any]) -> OperationReview:
    """优先使用本轮原始回执的汇总，避免把继承的历史当成本轮执行。"""
    review = completion.get("operation_review")
    return review if isinstance(review, OperationReview) else review_operations(completion.get("messages", []))
