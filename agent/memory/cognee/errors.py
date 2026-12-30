"""统一异常摘要与重试判定，不依赖 SDK 类型或业务协调器。"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator

from pydantic import ValidationError

_ACCESS_ERRORS = frozenset({"AuthenticationError", "PermissionDeniedError", "EmbeddingCredentialsError"})
_CONTEXT_ERRORS = frozenset({"ContextWindowExceededError", "EmbeddingContextWindowTooSmallError"})
_PERMANENT_ERRORS = _ACCESS_ERRORS | {
    "ValueError", "TypeError", "EmbeddingEncodingError", "NotFoundError",
    "BadRequestError", "UnprocessableEntityError", "LLMPaymentRequiredError",
    "BudgetExceededError", "ValidationError",
    "IncompleteOutputException", "InstructorRetryException", "NonRetryableHTTPError", "CancelledError",
}
_POLICY_ERRORS = frozenset({"ContentPolicyFilterError", "ContentPolicyViolationError"})
_SOURCE_ERRORS = _POLICY_ERRORS | _CONTEXT_ERRORS
_TRANSIENT_ERRORS = frozenset({"TimeoutError", "ConnectionError", "RateLimitError"})
_EMBEDDING_TIMEOUT = "Embedding request timed out."
_POLICY_MESSAGE = "模型服务拒绝本次内容抽取，保留原始记录"
_POLICY_CODE = re.compile(r"""["'](?:code|type)["']\s*:\s*["'](?:cyber_policy|content_policy_violation)["']""")


def _causes(error: BaseException) -> Iterator[BaseException]:
    """流水线逐项失败时使用 first_error，避免跨进程后只剩统一的 422。"""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        nested = getattr(current, "first_error", None)
        if isinstance(nested, BaseException) and id(nested) not in seen:
            current = nested
            continue
        yield current
        current = current.__cause__ or current.__context__


def _error_class(exc: BaseException) -> str:
    cause = getattr(exc, "error_class", None) or type(exc).__name__
    if cause == "EmbeddingException":
        # 两种 SDK 引擎都将端点超时包装为 422。跨进程后只能从 SDK 的固定文案恢复类型。
        message = getattr(exc, "error_message", None) or str(exc)
        detail = message.partition("EmbeddingException: ")[2] or message
        if detail.startswith(_EMBEDDING_TIMEOUT):
            return "TimeoutError"
        if detail.startswith("Cannot connect to embedding endpoint."):
            return "ConnectionError"
        if detail.startswith("Invalid EMBEDDING_ENDPOINT."):
            return "ValueError"
    if cause in {"BadRequestError", "CogneePipelineError", "CognifyFailedError"}:
        detail = getattr(exc, "error_message", None) or str(exc)
        if issue_reason(detail) == "policy":
            return "ContentPolicyViolationError"
    return cause


def issue_reason(message: str) -> str:
    """旧队列仅保存包装后的异常文本。对外只提供可行动的分类。"""
    if any(name in message for name in _POLICY_ERRORS) or _POLICY_CODE.search(message):
        return "policy"
    if any(name in message for name in _CONTEXT_ERRORS):
        return "context"
    if "TimeoutError" in message or f"EmbeddingException: {_EMBEDDING_TIMEOUT}" in message:
        return "timeout"
    if "RateLimitError" in message:
        return "rate_limit"
    if any(name in message for name in _ACCESS_ERRORS):
        return "access"
    return "other"


def visible_error(message: str) -> str:
    """清除历史拒绝记录中的供应商回显，不修改原队列。"""
    if issue_reason(message) == "policy":
        cause = next((name for name in _POLICY_ERRORS if name in message), "ContentPolicyViolationError")
        return f"{cause}: {_POLICY_MESSAGE}"
    return message


def _retry_class(error: BaseException) -> str:
    """本地决策与进程间传输共用分类，异常对象及其上下文留在原进程。"""
    fallback = ""
    for current in _causes(error):
        error_type = type(current).__name__
        cause = _error_class(current)
        if cause in _SOURCE_ERRORS or cause in _PERMANENT_ERRORS:
            return cause
        if error_type in _SOURCE_ERRORS or error_type in _PERMANENT_ERRORS:
            return error_type
        for base in (ValueError, TypeError, asyncio.CancelledError):
            if isinstance(current, base):
                return base.__name__
        status = getattr(current, "status_code", None)
        # Cognee 的流水线包装统一使用 422；重试依据应是它携带的根因。
        pipeline_wrapper = error_type in {"PipelineRunFailedError", "CognifyFailedError"} or (
            error_type == "EmbeddingException" and status == 422
        )
        if not pipeline_wrapper and isinstance(status, int) and 400 <= status < 500 and status not in {408, 409, 429}:
            return "NonRetryableHTTPError"
        if not fallback or cause in _TRANSIENT_ERRORS:
            fallback = cause
    return fallback


def retryable(error: BaseException, *, multiple_sources: bool = False) -> bool:
    """内容相关拒绝只允许多来源批次按现有预算缩小范围。"""
    cause = _retry_class(error)
    return multiple_sources if cause in _SOURCE_ERRORS else cause not in _PERMANENT_ERRORS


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
    """跨进程保留可判定的异常类别。只取外层已处理的正文，避免回显内层请求和原文。"""
    exc = next(_causes(exc))
    name = type(exc).__name__
    cause = _retry_class(exc)
    if cause in _POLICY_ERRORS:
        return cause, _POLICY_MESSAGE
    if hasattr(exc, "error_message"):
        message = getattr(exc, "error_message", None) or "底层未提供错误详情"
        dataset = getattr(exc, "dataset_name", None)
        return cause, message + (f"（数据集: {dataset}）" if dataset else "")
    return cause, str(exc).strip().removeprefix(f"{name}: ")


def error_text(exc: BaseException) -> str:
    """生成可见的错误描述，空消息保留异常类型。"""
    name = type(exc).__name__
    cause, message = error_details(exc)
    if cause in _POLICY_ERRORS:
        return f"{cause}: {message}"
    if cause != name and hasattr(exc, "error_message"):
        name = f"{name}: {cause}"
    return f"{name}: {message}" if message else name
