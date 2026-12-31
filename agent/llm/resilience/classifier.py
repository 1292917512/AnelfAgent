"""LLM 错误分类器（按 litellm 异常体系归因）。

将 LLM 调用异常分类为可操作的类别，每种类别对应不同的处理策略：
- rate_limit:        指数退避 + 抖动后重试
- overloaded:        固定间隔重试，连续失败切换备用模型
- server_error:      退避重试
- timeout:           退避重试
- context_overflow:  不重试，触发上下文压缩后重试
- auth:              不重试（凭证问题重试无意义）
- param_error:       不重试，直接反馈 AI 修正参数
- not_found:         不重试，切换备用模型
- content_policy:    不重试（同模型确定性拒绝），切换备用模型（供应商审核尺度不同）
- unknown:           保守重试一次
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional

import litellm


class ErrorCategory(str, Enum):
    """LLM 错误类别。"""

    RATE_LIMIT = "rate_limit"
    OVERLOADED = "overloaded"
    SERVER_ERROR = "server_error"
    TIMEOUT = "timeout"
    CONTEXT_OVERFLOW = "context_overflow"
    AUTH = "auth"
    PARAM_ERROR = "param_error"
    NOT_FOUND = "not_found"
    CONTENT_POLICY = "content_policy"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ClassifiedError:
    """分类后的错误及处理策略标志。"""

    category: ErrorCategory
    retryable: bool = True
    should_compress: bool = False
    should_fallback: bool = False
    message: str = ""
    status_code: Optional[int] = None


# ------------------------------------------------------------------
# 消息模式表（供应商包装后的错误文本兜底识别）
# ------------------------------------------------------------------

_RATE_LIMIT_PATTERNS = (
    "rate limit", "rate_limit", "too many requests", "429",
    "quota exceeded", "requests per minute", "tokens per minute",
)

# 只用明确的耗尽信号覆盖网关的通用错误类型。套餐名称或计费服务异常本身不能证明额度耗尽。
_QUOTA_EXHAUSTED_PATTERNS = (
    "insufficient_quota", "exceeded your current quota", "quota has been exhausted",
    "account quota exceeded", "credit balance is too low", "usage limit reached",
    "usage upper limit reached", "用量上限", "额度已耗尽", "余额不足",
)
_ACCOUNT_QUOTA_PATTERNS = _QUOTA_EXHAUSTED_PATTERNS + ("billing", "credit balance", "account quota")

_OVERLOADED_PATTERNS = (
    "overloaded", "capacity", "service unavailable", "503",
    "temporarily unavailable", "server is busy",
)

_CONTEXT_OVERFLOW_PATTERNS = (
    "context window", "context length", "context limit",
    "context_window_exceeded", "prompt is too long", "too many tokens",
    "token limit", "max context", "maximum context",
)

_AUTH_PATTERNS = (
    "invalid api key", "incorrect api key", "unauthorized", "401",
    "authentication", "permission denied", "403", "invalid token",
)

_PARAM_ERROR_PATTERNS = (
    "invalid parameter", "invalid request", "bad request", "400",
    "validation error", "malformed", "invalid schema",
)

# 内容审核拒绝（OpenAI content_policy / Azure content_filter / MiniMax sensitive 等）：
# 对同一模型+同一内容是确定性拒绝，重试无意义；不同供应商审核尺度不同，回退可能放行
_CONTENT_POLICY_PATTERNS = (
    "content_policy", "content policy", "content_filter",
    "is sensitive", "sensitive content", "new_sensitive",
    "moderation", "unsafe content", "inappropriate content",
    # 国产厂商审核签名：百炼 DataInspectionFailed / 智谱 cyber_policy
    "datainspectionfailed", "cyber_policy",
)

# 流式响应体内的错误载荷（litellm 以通用异常抛出，无类型与状态码）
_STREAM_ERROR_PATTERNS = (
    "raised a streaming error", "unable to parse response",
)


def _match_any(text: str, patterns: tuple[str, ...]) -> bool:
    """模式匹配：数字模式（HTTP 状态码）要求词边界，避免误中随机 hex/request_id。"""
    for p in patterns:
        if p.isdigit():
            if re.search(rf"\b{p}\b", text):
                return True
        elif p in text:
            return True
    return False


def _classify_quota_error(message: str, status_code: Optional[int]) -> ClassifiedError:
    """限流细分：RPM/TPM 瞬时限流可退避重试；账户配额耗尽直接 fallback。"""
    if _match_any(message, _ACCOUNT_QUOTA_PATTERNS):
        return ClassifiedError(
            ErrorCategory.RATE_LIMIT, retryable=False, should_fallback=True,
            message=message, status_code=status_code or 429,
        )
    return ClassifiedError(
        ErrorCategory.RATE_LIMIT, retryable=True, message=message,
        status_code=status_code or 429,
    )


def classify_llm_error(exc: BaseException) -> ClassifiedError:
    """分类 LLM 调用异常，返回处理策略。

    分类优先级：litellm 异常类型 → HTTP 状态码 → 消息模式匹配 → unknown。
    """
    message = str(exc)
    msg_lower = message.lower()
    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)

    # ---- 超时 ----
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, litellm.Timeout)):
        return ClassifiedError(
            ErrorCategory.TIMEOUT, retryable=True, message=message,
            status_code=status_code,
        )

    # ---- 上下文超限（类型判断优先；不重试，触发压缩）----
    # ContextWindowExceededError 是 BadRequestError 子类，保持在其类型判断之前
    if isinstance(exc, litellm.ContextWindowExceededError):
        return ClassifiedError(
            ErrorCategory.CONTEXT_OVERFLOW, retryable=False,
            should_compress=True, message=message, status_code=status_code,
        )

    # ---- 限流及被网关包装为服务端错误的账户配额耗尽 ----
    # 必须先于溢出消息模式：TPM 限流文案（"too many tokens per minute" 类）
    # 会命中溢出模式，而 429 是瞬时限流，不该触发压缩
    if status_code == 429 or isinstance(exc, litellm.RateLimitError) or _match_any(msg_lower, _QUOTA_EXHAUSTED_PATTERNS):
        return _classify_quota_error(msg_lower, status_code)

    # ---- 上下文超限（消息模式兜底：部分供应商把溢出包装成 400 文本）----
    if _match_any(msg_lower, _CONTEXT_OVERFLOW_PATTERNS):
        return ClassifiedError(
            ErrorCategory.CONTEXT_OVERFLOW, retryable=False,
            should_compress=True, message=message, status_code=status_code,
        )

    # ---- 过载 / 服务不可用（类型）----
    if isinstance(exc, litellm.ServiceUnavailableError):
        return ClassifiedError(
            ErrorCategory.OVERLOADED, retryable=True, should_fallback=True,
            message=message, status_code=status_code or 503,
        )

    # ---- 认证 / 权限（不重试）----
    if isinstance(exc, (litellm.AuthenticationError, litellm.PermissionDeniedError)):
        return ClassifiedError(
            ErrorCategory.AUTH, retryable=False, message=message,
            status_code=status_code or 401,
        )

    # ---- 内容审核拒绝（不重试，切换备用模型）----
    # 保持在 BadRequestError/InternalServerError 类型判断之前：
    # ContentPolicyViolationError 是 BadRequestError 子类，且 MiniMax 等网关
    # 会把审核拒绝（如 image is sensitive, 1026）包装成 500 语义错误
    if isinstance(exc, litellm.ContentPolicyViolationError) or _match_any(
        msg_lower, _CONTENT_POLICY_PATTERNS
    ):
        return ClassifiedError(
            ErrorCategory.CONTENT_POLICY, retryable=False, should_fallback=True,
            message=message, status_code=status_code,
        )

    # ---- 模型不存在（切换备用模型）----
    if isinstance(exc, litellm.NotFoundError):
        return ClassifiedError(
            ErrorCategory.NOT_FOUND, retryable=False, should_fallback=True,
            message=message, status_code=status_code or 404,
        )

    # ---- 参数错误（不重试，反馈 AI 修正）----
    if isinstance(exc, litellm.BadRequestError):
        return ClassifiedError(
            ErrorCategory.PARAM_ERROR, retryable=False, message=message,
            status_code=status_code or 400,
        )
    # 裸 ValueError 仅在有 HTTP 400 语义证据时归 PARAM_ERROR；
    # 否则视为瞬态/未知错误，允许保守重试（如解析失败的包装异常）
    if isinstance(exc, ValueError):
        if status_code == 400 or _match_any(msg_lower, _PARAM_ERROR_PATTERNS):
            return ClassifiedError(
                ErrorCategory.PARAM_ERROR, retryable=False, message=message,
                status_code=status_code or 400,
            )
        return ClassifiedError(
            ErrorCategory.UNKNOWN, retryable=True, message=message,
            status_code=status_code,
        )

    # ---- 服务器错误 ----
    if isinstance(exc, litellm.InternalServerError) or (
        isinstance(status_code, int) and status_code >= 500
    ):
        return ClassifiedError(
            ErrorCategory.SERVER_ERROR, retryable=True, message=message,
            status_code=status_code,
        )

    # ---- 消息模式兜底（无类型的包装异常；request_id 等随机 hex 可能含
    # "429"/"400" 子串，故数字模式只能用于无类型的兜底识别，不能先于类型判断）----
    if _match_any(msg_lower, _RATE_LIMIT_PATTERNS):
        return _classify_quota_error(msg_lower, status_code)
    if _match_any(msg_lower, _OVERLOADED_PATTERNS):
        return ClassifiedError(
            ErrorCategory.OVERLOADED, retryable=True, should_fallback=True,
            message=message, status_code=status_code or 503,
        )
    if _match_any(msg_lower, _AUTH_PATTERNS):
        return ClassifiedError(
            ErrorCategory.AUTH, retryable=False, message=message,
            status_code=status_code,
        )
    if _match_any(msg_lower, _PARAM_ERROR_PATTERNS):
        return ClassifiedError(
            ErrorCategory.PARAM_ERROR, retryable=False, message=message,
            status_code=status_code,
        )
    if _match_any(msg_lower, _STREAM_ERROR_PATTERNS):
        return ClassifiedError(
            ErrorCategory.SERVER_ERROR, retryable=True, message=message,
            status_code=status_code,
        )

    # ---- 未知错误：保守重试 ----
    return ClassifiedError(
        ErrorCategory.UNKNOWN, retryable=True, message=message,
        status_code=status_code,
    )
