"""一次工具调用的执行、时间预算和收尾。注册表负责参数约束和调用追踪。

模型可见：超时回执保留已确认的输出、任务句柄和未确认状态，迟到的凭据仍可核对。
Token 影响：仅收尾路径增加短提示，不增加模型调用。
缓存影响：只处理工具结果，不改稳定前缀。
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from time import monotonic
from typing import Any

from core.cancellation import (
    ExecutionSignal,
    ToolCancelled,
    current_tool_deadline,
    execution_signal,
    get_execution_signal,
)
from core.log import log
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_results import parse_tool_result_json, redact_tool_result, tool_result_status


async def invoke_with_budget(
    name: str, func: Callable[..., Any], kwargs: dict[str, Any], *, is_async: bool, timeout: float,
    sensitive_result: bool = False,
) -> str:
    """当前调用只结算自己的超时。嵌套调用向协作式资源传递最近的截止时间。"""
    owner = get_execution_signal()
    if owner is not None:
        owner.checkpoint()
    inherited = current_tool_deadline.get()
    expires = monotonic() + timeout if timeout else None
    if inherited is not None:
        expires = min(inherited, expires) if expires is not None else inherited
    deadline = asyncio.timeout(timeout or None)
    token = current_tool_deadline.set(expires)
    try:
        async with deadline:
            if is_async:
                return _serialize_result(await func(**kwargs))
            return _serialize_result(await _run_sync_tool(name, func, kwargs, deadline))
    except ToolCancelled as exc:
        if not deadline.expired() or (owner and owner.cancelled):
            raise
        receipt = redact_tool_result(exc.result, sensitive_result=sensitive_result)
        return _timeout_receipt(name, timeout, receipt=receipt)
    except TimeoutError:
        if not deadline.expired():
            raise
        return _timeout_receipt(name, timeout, may_continue=not is_async)
    finally:
        current_tool_deadline.reset(token)


def _observe_failure(task: asyncio.Task[Any]) -> None:
    """在线程迟于调用方结束时也消费异常。"""
    if not task.cancelled() and task.exception() is not None:
        log(f"同步工具执行异常: {task.exception()}", "DEBUG", tag="实体")


async def _run_sync_tool(
    name: str, func: Callable[..., Any], kwargs: dict[str, Any], deadline: asyncio.Timeout,
) -> Any:
    """同步工具有独立停止信号，排在线程池中时也要在实际启动前检查取消。"""
    owner = get_execution_signal() or ExecutionSignal()
    with owner.child() as signal, execution_signal(signal):
        def invoke() -> Any:
            signal.checkpoint()
            return func(**kwargs)

        task = asyncio.create_task(asyncio.to_thread(invoke), name=f"tool.sync:{name}")
        task.add_done_callback(_observe_failure)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if owner.cancelled:
                log(f"执行已停止，等待同步工具安全退出: {name}", tag="实体")
                while not task.done():
                    try:
                        await asyncio.wait({task})
                    except asyncio.CancelledError:
                        continue
            else:
                signal.request("本次工具调用已取消或超时")
                # 允许协作式线程收回进程并交还输出，不无限等待第三方阻塞调用。
                await asyncio.wait({task}, timeout=1.0)
                if not deadline.expired() or not task.done():
                    raise
            if task.cancelled():
                raise
            try:
                receipt = _serialize_result(task.result())
            except Exception as exc:
                receipt = error_from_exception(exc, action=f"工具 {name} 收尾")
            raise ToolCancelled(receipt) from None


def _timeout_receipt(name: str, seconds: float, *, receipt: str = "", may_continue: bool = False) -> str:
    """超时和实际副作用分别描述。保留已返回的凭据，避免重复提交。"""
    payload = parse_tool_result_json(receipt) if receipt else None
    if not isinstance(payload, dict):
        return tool_error(
            f"工具执行超时 ({seconds:g}s): {name}", cause=ErrorCause.TIMEOUT,
            retryable=False, code="TOOL_TIMEOUT", outcome="unknown",
            hint="先检查操作状态或产物，再决定是否重试。超时不代表操作未生效。",
            timeout_seconds=seconds, timed_out=True, background_may_continue=may_continue,
        )
    status = tool_result_status(payload)
    if status == "accepted" or (status == "ok" and (payload.get("ok") is True or payload.get("success") is True)):
        notice = f"工具在 {seconds:g} 秒预算用尽后的收尾阶段返回了回执，请勿重复提交。"
        payload["warning"] = " ".join(filter(None, (str(payload.get("warning") or ""), notice)))
        payload["receipt_after_timeout"] = True
    else:
        payload.update(cause=ErrorCause.TIMEOUT, retryable=False, timed_out=True,
                       error=f"工具执行超时 ({seconds:g}s)，请核对部分完成回执与实际状态")
        payload.setdefault("code", "TOOL_TIMEOUT")
        payload.setdefault("outcome", "unknown")
    payload["timeout_seconds"] = seconds
    return json.dumps(payload, ensure_ascii=False)


def _serialize_result(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)
