"""统一异常摘要与重试判定，不依赖 SDK 类型或业务协调器。"""

from __future__ import annotations

import asyncio

from pydantic import ValidationError

_PERMANENT_ERRORS = frozenset({
    "ValueError", "TypeError", "AuthenticationError", "PermissionDeniedError", "NotFoundError",
    "BadRequestError", "UnprocessableEntityError", "LLMPaymentRequiredError",
    "BudgetExceededError", "ValidationError",
    "IncompleteOutputException", "InstructorRetryException",
})
_POLICY_ERRORS = frozenset({"ContentPolicyFilterError", "ContentPolicyViolationError"})
_SOURCE_ERRORS = _POLICY_ERRORS | {"ContextWindowExceededError"}
_POLICY_MESSAGE = "模型服务拒绝本次内容抽取，保留原始记录"


def issue_reason(message: str) -> str:
    """旧队列仅保存包装后的异常文本。对外只提供可行动的分类。"""
    if any(name in message for name in _POLICY_ERRORS) or '"cyber_policy"' in message:
        return "policy"
    if "ContextWindowExceededError" in message:
        return "context"
    if "TimeoutError" in message:
        return "timeout"
    if "RateLimitError" in message:
        return "rate_limit"
    if "AuthenticationError" in message or "PermissionDeniedError" in message:
        return "access"
    return "other"


def visible_error(message: str) -> str:
    """清除历史拒绝记录中的供应商回显，不修改原队列。"""
    if issue_reason(message) == "policy":
        cause = next((name for name in _POLICY_ERRORS if name in message), "ContentPolicyViolationError")
        return f"{cause}: {_POLICY_MESSAGE}"
    return message


def retryable(error: BaseException, *, multiple_sources: bool = False) -> bool:
    """按异常链分类。内容相关拒绝只允许多来源批次按现有预算缩小范围。"""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (ValueError, TypeError, asyncio.CancelledError)):
            return False
        error_type = type(current).__name__
        cause = getattr(current, "error_class", None)
        if error_type in _SOURCE_ERRORS or cause in _SOURCE_ERRORS:
            return multiple_sources
        if error_type in _PERMANENT_ERRORS or cause in _PERMANENT_ERRORS:
            return False
        status = getattr(current, "status_code", None)
        # Cognee 的流水线包装统一使用 422；重试依据应是它携带的根因。
        pipeline_wrapper = error_type in {"PipelineRunFailedError", "CognifyFailedError"}
        if not pipeline_wrapper and isinstance(status, int) and 400 <= status < 500 and status not in {408, 409, 429}:
            return False
        nested = getattr(current, "first_error", None)
        current = nested if isinstance(nested, BaseException) else current.__cause__ or current.__context__
    return True


class CogneeConfigError(ValueError):
    """宿主模型配置不完整，或与指定的 Cognee 适配器不兼容。"""


def safe_output_error(exc: Exception) -> Exception:
    """在流水线记录错误前去掉生成历史和校验输入，保留供应商异常的类型。"""
    attempts = getattr(exc, "failed_attempts", None)
    if isinstance(attempts, list) and attempts:
        last = getattr(attempts[-1], "exception", None)
        if isinstance(last, Exception):
            exc = last
    if isinstance(exc, ValidationError):
        issues = exc.errors(include_input=False, include_context=False, include_url=False)
        fields = [".".join(map(str, issue["loc"])) or issue["type"] for issue in issues[:5]]
        return ValueError(f"结构校验失败，请检查字段 {', '.join(fields)} 或输出模式")
    cause = type(exc).__name__
    if cause == "IncompleteOutputException":
        return ValueError("模型输出被截断，请提高输出上限或降低思考预算")
    if cause in {"InstructorRetryException", "ValidationError", "ResponseParsingError"}:
        return ValueError("模型未返回符合要求的结构化结果，请检查输出模式和输出上限")
    return exc


def error_details(exc: BaseException) -> tuple[str, str]:
    """分别保留重试分类和错误正文，跨进程传输时不重复拼接异常类型。"""
    name = type(exc).__name__
    cause = getattr(exc, "error_class", None)
    if (cause or name) in _POLICY_ERRORS:
        return cause or name, _POLICY_MESSAGE
    if cause and hasattr(exc, "error_message"):
        message = getattr(exc, "error_message", None) or "底层未提供错误详情"
        dataset = getattr(exc, "dataset_name", None)
        return cause, message + (f"（数据集: {dataset}）" if dataset else "")
    return cause or name, str(exc).strip().removeprefix(f"{name}: ")


def error_text(exc: BaseException) -> str:
    """生成可见的错误描述，空消息保留异常类型。"""
    name = type(exc).__name__
    cause, message = error_details(exc)
    if cause in _POLICY_ERRORS:
        return f"{cause}: {message}"
    if cause != name and hasattr(exc, "error_message"):
        name = f"{name}: {cause}"
    return f"{name}: {message}" if message else name
