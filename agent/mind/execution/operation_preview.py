"""将工具调用与回执配对，供工作记录、技能评审和中断恢复共用。

模型可见：结果预览区分暂缓未执行、已受理、结果未知、未满足完成条件和失败，保留可核对的任务编号。
Token 影响：单条参数和结果各约 200 字符，省略重复正文。
缓存影响：仅进入会话历史和恢复记录，不触碰稳定前缀。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from agent.channel.delivery import is_delivery_tool
from agent.context.tool_pairing import tool_result_functions
from agent.messages.execution_summary import format_execution_summary
from agent.operation_results import operation_receipt
from core.sanitizer import sanitize_text
from core.tags import etag_all
from core.tool_results import (
    ToolResultStatus,
    error_brief,
    extract_error_text,
    parse_tool_result_json,
    pending_task_ids,
    redact_tool_result,
)


@dataclass(frozen=True, slots=True)
class ExecutionReport:
    summary: str
    facts: list[dict[str, Any]]


def safe_arguments(tool: str, arguments: str) -> dict[str, Any] | str:
    """发送正文已独立入库，无法解析其参数时也不保留原文。"""
    text = sanitize_text(arguments)
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        if is_delivery_tool(tool):
            for key in ("content", "text", "caption"):
                parsed.pop(key, None)
        return parsed
    return "" if is_delivery_tool(tool) else text


def _call_preview(name: str, arguments: str) -> str:
    params = safe_arguments(name, arguments)
    preview = ", ".join(f"{k}={v}" for k, v in params.items()) if isinstance(params, dict) else params
    if len(preview) > 200:
        preview = preview[:200] + "…"
    return f"{name}({preview})"


def _task_handles(payload: dict[str, Any]) -> str:
    ids = payload.get("pending_ids") or pending_task_ids(payload) or []
    if not isinstance(ids, (list, tuple)):
        return ""
    handles = []
    remaining = 80
    for key in ids:
        if not isinstance(key, str) or len(key) > remaining:
            break
        handles.append(key)
        remaining -= len(key) + 2
    if not handles:
        return ""
    omitted = " 等" if len(handles) < len(ids) else ""
    return f"（任务 {', '.join(handles)}{omitted}）"


def _preview(tool: str, result: str, payload: dict[str, Any], status: ToolResultStatus) -> str:
    if status == "deferred":
        reason = payload.get("hint") or payload.get("error") or "请结合当前进度重新决定"
        if tool == "wait_background_tasks" and payload.get("task_id"):
            return f"暂缓等待任务 {payload['task_id']}（{reason}）"
        return f"暂缓未执行（{reason}）"
    error = extract_error_text(payload)
    detail = f"：{error_brief(error, 160)}" if error else ""
    if is_delivery_tool(tool):
        sent = status == "ok"
        tags = dict(etag_all(str(payload.get("delivery", ""))))
        target = tags.get("delivery_scope") or payload.get("target_id", "")
        label = "已发送" if sent else "未确认送达"
        if status == "unknown":
            label += "（结果未知，请先核对投递记录）"
        return label + (f" -> {target}" if target else "") + detail
    if tool == "wait_background_tasks" and payload.get("task_id"):
        task = f"任务 {payload['task_id']}"
        if payload.get("done") is False:
            reason = {"timeout": "等待超时", "interrupted": "等待中断", "alert": "进度提醒"}.get(
                str(payload.get("reason", "")), "本次未等到结果")
            elapsed = payload.get("elapsed_seconds")
            size = payload.get("output_bytes")
            detail = f"，已运行 {elapsed} 秒" if isinstance(elapsed, int) else ""
            if isinstance(size, int):
                detail += f"，输出 {size} 字节"
            return f"{task} {reason}{detail}，未取得终态"
        if payload.get("task_success") is False:
            return task + " 已结束但执行失败"
    if status == "accepted":
        label = "部分失败，仍有任务待核对" if error else "已受理，最终状态待核对"
        return label + _task_handles(payload) + detail
    if status in {"unknown", "incomplete"}:
        counts = payload.get("call_counts")
        if isinstance(counts, dict):
            progress = f"子调用成功 {counts.get('ok', 0)}、已受理 {counts.get('accepted', 0)}"
            progress += _task_handles(payload)
            if isinstance(steps := payload.get("receipts"), list):
                progress += " " + " ".join(
                    f"{row.get('step')}.{row.get('tool')}={row.get('status')}"
                    for row in steps[-3:] if isinstance(row, dict)
                )
            return "核验后续做，" + progress + detail
        if status == "unknown":
            return "结果未确认，继续前先核对实际状态" + detail
        return "未满足完成条件，请核验结果" + detail
    if error:
        return "执行失败" + detail
    if tool in {"get_execution_log", "get_conversation_diagnostics", "navigate_memory"}:
        return "已查阅（查询成功）" if payload.get("ok") is True else "已查阅"
    if payload.get("task_id"):
        if payload.get("done") is False:
            return f"任务 {payload['task_id']} 仍在执行"
        if payload.get("done") is True and payload.get("task_success") is False:
            return f"任务 {payload['task_id']} 已结束但执行失败"
        if payload.get("done") is True and payload.get("completion_ready") is False:
            return f"任务 {payload['task_id']} 已结束，未满足完成条件"
    return result


def _result_details(tool: str, result: str, *, sensitive_result: bool) -> tuple[ToolResultStatus, str, dict[str, Any]]:
    """一次解析脱敏回执，摘要和操作事实使用相同的结果证据。"""
    safe = redact_tool_result(result, sensitive_result=sensitive_result)
    parsed = parse_tool_result_json(safe)
    payload = parsed if isinstance(parsed, dict) else {}
    status = operation_receipt(tool, payload).status
    return status, _preview(tool, safe, payload, status)[:200], payload


def result_preview(tool: str, result: str, *, sensitive_result: bool = False) -> tuple[ToolResultStatus, str]:
    """只从可入库的回执生成预览，避免重复记录发送正文或敏感内容。"""
    status, preview, _ = _result_details(tool, result, sensitive_result=sensitive_result)
    return status, preview


def build_execution_report(
    tool_chain: list[dict[str, Any]] | None, execution_steps: list[str],
) -> ExecutionReport:
    """按发起调用的助手消息标识批次。未决调用不计成功，显式写入回执独立保留。"""
    entries = []
    facts: list[dict[str, Any]] = []
    if tool_chain:
        functions = tool_result_functions(tool_chain)
        batch = 0
        for index, message in enumerate(tool_chain):
            if message.get("role") == "assistant" and message.get("tool_calls"):
                batch += 1
            if index not in functions:
                continue
            function = functions[index]
            name = function.get("name", "?")
            status, preview, payload = _result_details(
                name, message.get("content") or "", sensitive_result=message.get("_sensitive_result") is True,
            )
            entries.append((_call_preview(name, function.get("arguments") or ""), preview))
            fact: dict[str, Any] = {"name": name, "batch": batch, "success": None}
            if status in {"ok", "error"}:
                fact["success"] = status == "ok"
            else:
                fact["status"] = status
            if isinstance(payload.get("written"), bool):
                fact["written"] = payload["written"]
            facts.append(fact)
    if entries:
        deferred = sum(item.get("status") == "deferred" for item in facts)
        return ExecutionReport(format_execution_summary(entries, deferred=deferred), facts)
    steps = "[执行步骤]\n" + "\n".join(execution_steps[-20:]) if execution_steps else ""
    return ExecutionReport(steps, [])
