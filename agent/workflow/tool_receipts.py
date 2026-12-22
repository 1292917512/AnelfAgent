"""将工具受理回执与所属后台任务的终态关联。

模型在需要结果的步骤中看到提交凭据和完成摘要。增量与任务数及摘要长度有关。
这些回执进入工作流结果与下游动态背景，稳定前缀保持原样。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from agent.operation_results import OperationReceipt, operation_receipt
from core.tool_errors import ErrorCause, tool_error
from core.tool_results import PresentedToolResult, extract_error_text, parse_tool_result_json

if TYPE_CHECKING:
    from agent.mind.background.tasks import BackgroundTaskRegistry
    from agent.workflow.spec import WorkflowStepSpec


def step_receipt(step: WorkflowStepSpec, payload: object) -> OperationReceipt:
    """新执行和历史复用遵循相同交付要求。显式只需提交时可接收尚待验收的委托。"""
    receipt = operation_receipt(step.tool, payload)
    if (step.completion == "accepted" and receipt.status == "incomplete"
            and isinstance(payload, dict) and payload.get("mode") == "completed"):
        return OperationReceipt("accepted")
    return receipt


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
            return tool_error(f"任务 {item.task_id} 未满足完成条件：{detail}",
                              cause=ErrorCause.STATE, retryable=False)
    return json.dumps({"ok": True, "status": "completed", "submission": submission,
                       "completions": completions}, ensure_ascii=False)


def with_permission_notice(result: str, notice: str) -> str:
    """将审批提示附到成功回执，展示确认仍交回原工具。"""
    if not notice:
        return result
    parsed = parse_tool_result_json(result)
    if extract_error_text(parsed):
        return result
    payload = parsed if isinstance(parsed, dict) else {"result": result}
    payload["permission_notice"] = notice
    text = json.dumps(payload, ensure_ascii=False)
    if not isinstance(result, PresentedToolResult):
        return text

    def acknowledge(visible: str) -> None:
        delivered = parse_tool_result_json(visible)
        body = delivered.get("result", "") if isinstance(delivered, dict) else ""
        result.acknowledge(visible if isinstance(parsed, dict) else body if isinstance(body, str) else "")

    return PresentedToolResult(text, acknowledge)
