"""将工具受理回执与所属后台任务的终态关联。

模型在需要结果的步骤中看到提交凭据和完成摘要。增量与任务数及摘要长度有关。
这些回执进入工作流结果与下游动态背景，稳定前缀保持原样。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from agent.operation_results import OperationReceipt, operation_receipt
from core.tool_results import PresentedToolResult, extract_error_text, parse_tool_result_json

if TYPE_CHECKING:
    from agent.workflow.spec import WorkflowStepSpec


def step_receipt(step: WorkflowStepSpec, payload: object) -> OperationReceipt:
    """新执行和历史复用遵循相同交付要求。显式只需提交时可接收尚待验收的委托。"""
    receipt = operation_receipt(step.tool, payload)
    if step.completion == "result" and receipt.status == "accepted" and not receipt.error:
        return OperationReceipt("unknown", "请求已受理，尚无完成回执；请核验实际结果，勿重复提交")
    if (step.completion == "accepted" and receipt.status == "incomplete"
            and isinstance(payload, dict) and payload.get("mode") == "completed"):
        return OperationReceipt("accepted")
    return receipt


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
