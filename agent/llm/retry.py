"""自适应重试工具。

提供带抖动的指数退避，避免多实例同时重试造成的惊群效应，
以及限流响应 Retry-After 头的解析。
"""
from __future__ import annotations

import math
import random
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Optional

import httpx

# 服务端 Retry-After 的采信上限（秒）：超过视为本轮放弃当前候选转回退链，
# 而非干等——服务端要求等 10 分钟时，本地重试注定撞墙，白烧一次请求与配额
RETRY_AFTER_WAIT_CAP = 60.0

# 解析的头部候选（覆盖秒数/毫秒与常见大小写；httpx.Headers 本身大小写不敏感）
_RETRY_HEADER_NAMES = ("Retry-After", "retry-after", "Retry-After-Ms", "retry-after-ms")


def jittered_backoff(
        attempt: int,
        *,
        base_delay: float = 2.0,
        max_delay: float = 60.0,
        jitter_ratio: float = 0.5,
) -> float:
    """计算带抖动的指数退避等待时间（秒）。

    Args:
        attempt: 第几次重试（从 1 开始）
        base_delay: 基础等待时间
        max_delay: 等待时间上限
        jitter_ratio: 抖动比例（0~1），在 [0, ratio * delay] 区间随机加码
    """
    attempt = max(1, attempt)
    delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
    # 抖动加码后仍钳制在上限内（capped delay 上加码会超出文档宣称的上限 50%）
    return min(delay + random.uniform(0, jitter_ratio * delay), max_delay)


def parse_retry_after(exception: BaseException) -> Optional[float]:
    """从异常携带的响应头解析 Retry-After，返回建议等待秒数。

    litellm 的 RateLimitError 等异常实例携带 ``headers`` 属性（本机已验证）。
    支持两种标准取值：秒数（``Retry-After: 30``）与 HTTP 日期
    （``Retry-After: Wed, 21 Oct 2026 07:28:00 GMT``），另兼容毫秒变体
    ``Retry-After-Ms``。无法解析（无头/垃圾值/负值）返回 None，调用方
    回退本地指数退避。
    """
    for exc in _chain(exception):
        for source in (exc, getattr(exc, "response", None)):
            seconds = retry_after_headers(getattr(source, "headers", None))
            if seconds is not None:
                return seconds
    return None


def retry_after_headers(headers: Mapping[str, str] | None) -> Optional[float]:
    """原生 HTTP 流与 SDK 异常共用同一套等待时间解析。"""
    if not headers:
        return None
    for name in _RETRY_HEADER_NAMES:
        try:
            value = headers.get(name)
        except Exception:
            value = None
        if value is None:
            continue
        seconds = _parse_retry_after_value(value)
        if seconds is None or not math.isfinite(seconds) or seconds < 0:
            continue
        if name.lower().endswith("-ms"):
            seconds /= 1000.0
        return seconds
    return None


def _parse_retry_after_value(value: object) -> Optional[float]:
    """解析单个 Retry-After 取值：秒数或 HTTP 日期 → 距现在的秒数。"""
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    import time
    from email.utils import parsedate_to_datetime
    try:
        target = parsedate_to_datetime(text).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return target - time.time()


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """只跟踪明确的异常链，避免从模型正文或上一次已处理的错误猜测状态码。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)


@dataclass(frozen=True, slots=True)
class Throttle:
    """进程间仅共享服务端等待建议和限流类别，不传递响应体、请求或鉴权头。"""

    retry_after: float | None
    reason: str = "rate"


def throttle_signal(error: BaseException) -> Throttle | None:
    """兼容 SDK、原生 HTTP 和带状态码的网关错误。只在确认为限流后读取错误码。"""
    for exc in _chain(error):
        response = getattr(exc, "response", None)
        status = getattr(exc, "status_code", None) or getattr(exc, "status", None) or getattr(response, "status_code", None)
        if status != 429 and type(exc).__name__ != "RateLimitError":
            continue
        code = getattr(exc, "code", None)
        if not code and isinstance(response, httpx.Response):
            try:
                body = response.json()
                if isinstance(body, dict):
                    nested = body.get("error")
                    code = body.get("code") or (nested.get("code") if isinstance(nested, dict) else None)
            except (AttributeError, ValueError, RuntimeError, TypeError):
                # 流式响应可能未读取或未提供 JSON。状态码和头仍然有效。
                code = None
        label = str(code or "").lower()
        if label in {"insufficient_quota", "billing_hard_limit_reached", "quota_exhausted"}:
            reason = "quota"
        elif "token" in label or "tpm" in label:
            reason = "tokens"
        elif "request" in label or "ratequota" in label or "rpm" in label:
            reason = "requests"
        else:
            reason = "rate"
        return Throttle(parse_retry_after(error), reason)
    return None
