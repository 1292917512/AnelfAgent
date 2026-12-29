"""汇合后台操作的受理凭据与实际结果，供工作流和托管工具共用。

模型可见：原始提交和子任务终态按编号对应，缺少完成证据时返回未确认。
Token 影响：按实际子任务数和摘要长度增加，普通同步调用无增量。
缓存影响：仅影响当前工具的动态回执。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from core.tool_errors import ErrorCause, tool_error

if TYPE_CHECKING:
    from .tasks import BackgroundTaskRegistry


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
