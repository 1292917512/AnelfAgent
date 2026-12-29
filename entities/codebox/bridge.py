"""脚本工具桥。子调用复用注册表声明、授权与结果判定，脚本不接触运行时对象。

模型可见：异常时提供有序子调用事实和任务句柄，不复制参数或结果正文。
Token 影响：最近十二步和分类总数只随失败返回，查询工具声明仅供脚本读取。
缓存影响：仅作用于工具结果，不修改稳定前缀。
"""
from __future__ import annotations

import json
import time
from collections import Counter
from typing import Any, Dict, List

from core.entity import EntityRegistry, EntityType
from core.log import log
from core.tool_errors import ErrorCause, tool_error
from core.tool_results import (
    error_brief,
    extract_error_text,
    parse_tool_result_json,
    pending_task_ids,
    tool_result_status,
)

_TAG = "代码编排"

# 脚本内不可用的工具：
# - 输出类（send_message/send_photo/send_voice/send_file/end_reply/schedule_reply）：
#   脚本不能回复用户——结果 print 出来，回复在脚本外组织
# - 编排类（activate/deactivate_tool_group/delegate_task/workflow_*/cancel_*）：
#   脚本是 worker 不是 orchestrator，嵌套编排会让审批与取消语义不可追踪
# - 交互类（ui_ask）：脚本内无人可问，调用即挂起
# - run_python 自身：禁止嵌套子进程
_EXCLUDED_TOOLS = frozenset({
    "send_message", "send_photo", "send_voice", "send_file",
    "end_reply", "schedule_reply",
    "activate_tool_group", "deactivate_tool_group",
    "delegate_task", "cancel_delegation",
    "workflow_start", "workflow_stop", "workflow_resume", "cancel_plan",
    "ui_ask", "run_python",
})


async def dispatch(tool_name: str, args: Dict[str, Any], result_cap: int) -> Dict[str, Any]:
    """校验并执行脚本子调用，完整返回数据或明确报告失败及资源限制。

    返回 {"ok", "result"|"error", "ledger"}；ledger 供运行结束后的调用账目汇总。
    """
    started = time.monotonic()
    ledger: Dict[str, Any] = {"tool": tool_name[:100], "ok": False, "ms": 0, "status": "not_started"}

    def _finish(ok: bool, text: str, **extra: Any) -> Dict[str, Any]:
        ledger["ok"] = ok
        ledger["ms"] = int((time.monotonic() - started) * 1000)
        return {"ok": ok, "result" if ok else "error": text, "ledger": ledger, **extra}

    if tool_name == "__list__":
        if name := args.get("name"):
            schemas = (EntityRegistry.get_tool_schema_by_names([name])
                       if isinstance(name, str) and name not in _EXCLUDED_TOOLS else [])
            if not schemas:
                return _finish(False, "工具不存在或在脚本内不可用")
            catalog = json.dumps(schemas[0]["function"], ensure_ascii=False)
        else:
            catalog = _tool_catalog()
        ledger["status"] = "lookup"
        return _finish(True, catalog)
    if tool_name in _EXCLUDED_TOOLS:
        return _finish(False, f"工具 {tool_name} 在脚本内不可用：输出/编排/交互类操作请在脚本外进行"
                       "（把结果 print 出来，由你在脚本外组织回复或后续编排）")

    try:
        from entities._sdk import check_tool_permission
        permission = await check_tool_permission(tool_name, args, f"代码编排脚本调用 {tool_name}")
        if permission["notice"]:
            ledger["permission_notice"] = permission["notice"]
        if not permission["allowed"]:
            return _finish(False, permission["reason"], retryable=False)
    except Exception as exc:
        log(f"代码编排权限检查异常: {type(exc).__name__}", "ERROR", tag=_TAG)
        return _finish(False, "权限检查未完成，工具未执行")

    ledger["status"] = "unknown"
    try:
        result = await EntityRegistry.execute_tool(
            tool_name, json.dumps(args, ensure_ascii=False)
        )
    except Exception as exc:  # execute_tool 正常不抛（错误走 JSON），此为防御兜底
        return _finish(False, error_brief(f"工具执行异常: {exc}", 500))

    payload = parse_tool_result_json(result)
    status = tool_result_status(payload)
    ledger["status"] = ("not_started" if isinstance(payload, dict) and payload.get("outcome") == "not_started"
                        else status)
    if handles := pending_task_ids(payload):
        ledger["task_ids"] = [key for key in handles[:4] if len(key) <= 80]
    if isinstance(payload, dict) and isinstance(diagnostic := payload.get("diagnostic"), dict):
        ledger["call_id"] = diagnostic.get("call_id")
    error = extract_error_text(payload)
    if error or status in {"unknown", "incomplete"}:
        if len(result) > min(result_cap, 2000):
            hint = str(payload.get("hint") or "") if isinstance(payload, dict) else ""
            result = tool_error(error_brief(error or "工具结果未确认", 500), retryable=False,
                                outcome=status, hint=error_brief(hint, 300), truncated=True)
        return _finish(False, result)
    if len(result) > result_cap:
        return _finish(False, tool_error(
            f"工具已执行，结果超过脚本数据上限（{len(result)}/{result_cap} 字符）",
            cause=ErrorCause.STATE, retryable=False, code="CODEBOX_RESULT_LIMIT",
            outcome="completed" if status == "ok" else status,
            hint="不要重做已执行的写操作；查询类结果请使用分页或更窄的查询范围。",
        ))
    return _finish(True, result)


def pending_handles(ledger: list[dict[str, Any]]) -> list[str]:
    """独立保留任务编号，不让较晚的步骤覆盖较早受理的任务。"""
    return list(dict.fromkeys(key for row in ledger for key in row.get("task_ids", ())))[:16]


def failure_evidence(
    ledger: list[dict[str, Any]], pending: str = "", *, failed_call: int = 0, uncertain: bool = False,
) -> dict[str, Any]:
    """执行状态与结果传给脚本的状态分开。只关联本次运行未捕获的原始子调用错误。"""
    counts = Counter(row["status"] for row in ledger)
    if pending:
        counts["unknown"] += 1
    rows = [{"step": n, "tool": row["tool"], "status": row["status"],
             **({"task_ids": row["task_ids"]} if row.get("task_ids") else {})}
            for n, row in enumerate(ledger, 1)]
    if pending:
        rows.append({"step": len(rows) + 1, "tool": pending[:100], "status": "unknown"})
    facts: dict[str, Any] = {"calls": len(rows), "completed_calls": len(ledger)}
    if rows:
        facts.update(call_counts=dict(counts), receipts=rows[-12:], omitted_calls=max(0, len(rows) - 12))
    if handles := pending_handles(ledger):
        facts["pending_ids"] = handles
    if uncertain or counts["unknown"]:
        facts["outcome"] = "unknown"
    elif counts["ok"] or counts["accepted"] or counts["incomplete"]:
        facts["outcome"] = "incomplete"
    if isinstance(failed_call, int) and 0 < failed_call <= len(ledger):
        failed = ledger[failed_call - 1]
        if not failed["ok"] and failed.get("call_id"):
            facts["cause_call_id"] = failed["call_id"]
    return facts


def _tool_catalog() -> str:
    """脚本内可调用工具目录（名称 + 一句话描述；排除清单外全部启用工具）。"""

    entries: List[Dict[str, str]] = []
    for group in EntityRegistry.get_entity_catalog():
        for e in EntityRegistry.get_by_group(group["group"]):
            if e.entity_type != EntityType.TOOL or not e.enabled:
                continue
            if e.name in _EXCLUDED_TOOLS:
                continue
            entries.append({"name": e.name, "description": (e.description or "")[:80]})
    entries.sort(key=lambda item: item["name"])
    return json.dumps(entries, ensure_ascii=False)
