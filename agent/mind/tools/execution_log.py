"""按需查阅 Anelf 在当前会话最近几次工作的有界回执。

模型看到实际操作、回执状态与可复核的会话行号。
仅显式调用时返回有界文本，无额外模型调用。
沿用原工具目录与消息窗口，明细不进入稳定前缀。
"""

from __future__ import annotations

import time

from agent.memory.note_references import Reference
from agent.messages import is_conversation_scope
from agent.mind.tools.ports import mind_port
from agent.storage.work_history import HISTORY_DEPTH, WorkCoverage, bounded_text
from core.conversation_scope import current_scope
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_registry import deferred_tool


@deferred_tool(
    group="thinking", tags=["core"], source="mind.session", concurrency_safe=True,
    description="查看本会话最近几轮回复的完整已执行操作清单（每次工具调用的参数与"
                "结果预览，按轮分组）。对话历史里只保留摘要尾部，需要回顾此前完整"
                "操作时使用。结合触发原文、后续纠正与实际回执，自主核对是否同一任务和验收情况。",
)
async def get_execution_log(turns: int = 1) -> str:
    """查看本会话最近几轮回复的完整执行日志。

    Args:
        turns: 回溯的回复轮数（默认 1 = 最近一轮，最多 8 轮）
    """
    scope = current_scope()
    if not is_conversation_scope(scope):
        return tool_error("当前无会话上下文，无法查询执行日志。", cause=ErrorCause.STATE,
                          hint="自主任务可按名称查 task_history。", retryable=False)
    try:
        rows = await mind_port.get().conversation_data.router.sqlite.recent_work(scope, turns)
    except Exception as exc:
        return error_from_exception(exc, action="读取工作回执")
    if not rows:
        return "本会话暂无执行日志记录。"
    lines = [f"[执行日志] 最近 {len(rows)} 轮工作记录（最多 {HISTORY_DEPTH} 轮）。"]
    if any(row.request or row.follow_up for row in rows):
        lines.append("按任务核对来信、执行结果和后续反馈。后续发言可能另起话题，用户未表态不代表验收通过。")
    for i, row in enumerate(rows, 1):
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row.ts_ns / 1e9))
        location = (Reference("work", (scope, str(row.row_id), str(row.ts_ns))).key
                    if row.coverage != WorkCoverage.SUMMARY else f"消息行 {row.row_id}")
        lines.extend((f"── 最近第 {i} 轮 · {when} · {location} · {row.coverage.label}",
                      bounded_text(row.summary, 16_384 // len(rows))))
        if row.request:
            lines.append("触发原文：" + row.request)
        if row.follow_up:
            lines.append("后续来信：" + row.follow_up)
    return "\n".join(lines)
