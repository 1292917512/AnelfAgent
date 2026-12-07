"""LLM 错误分类器与退避工具（agent.llm.resilience / retry）单元测试。"""

from __future__ import annotations

import asyncio

import litellm
import pytest

from agent.llm.resilience import ErrorCategory, classify_llm_error
from agent.llm.retry import jittered_backoff


class TestClassifyByExceptionType:
    def test_timeout(self) -> None:
        c = classify_llm_error(asyncio.TimeoutError("timeout"))
        assert c.category == ErrorCategory.TIMEOUT
        assert c.retryable

    def test_rate_limit(self) -> None:
        exc = litellm.RateLimitError(
            "rate limited", model="m", llm_provider="openai",
        )
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.RATE_LIMIT
        assert c.retryable

    @pytest.mark.parametrize("message", [
        "Token Plan usage limit reached; purchase credits to continue",
        "已达到 Token Plan 用量上限，请购买积分补充用量 (2056)",
    ])
    @pytest.mark.parametrize("error_type", [litellm.RateLimitError, litellm.InternalServerError])
    def test_account_token_plan_limit_fails_fast(
        self, message: str, error_type: type[litellm.RateLimitError | litellm.InternalServerError],
    ) -> None:
        """账户额度耗尽不能走瞬时限流退避，避免重复烧等待和请求。"""
        exc = error_type(message, model="m", llm_provider="openai")
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.RATE_LIMIT
        assert not c.retryable
        assert c.should_fallback
        assert c.status_code == exc.status_code

    def test_plan_name_alone_does_not_suppress_retry(self) -> None:
        exc = litellm.InternalServerError("Token Plan billing service unavailable", model="m", llm_provider="openai")
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.SERVER_ERROR and c.retryable

    def test_context_window(self) -> None:
        exc = litellm.ContextWindowExceededError(
            "too long", model="m", llm_provider="openai",
        )
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.CONTEXT_OVERFLOW
        assert not c.retryable
        assert c.should_compress

    def test_auth(self) -> None:
        exc = litellm.AuthenticationError(
            "bad key", model="m", llm_provider="openai",
        )
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.AUTH
        assert not c.retryable

    def test_bad_request(self) -> None:
        exc = litellm.BadRequestError(
            "bad param", model="m", llm_provider="openai",
        )
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.PARAM_ERROR
        assert not c.retryable

    def test_bad_request_with_429_in_request_id(self) -> None:
        """request_id 随机 hex 含 "429" 子串时不得误判为限流（类型优先于数字模式）。"""
        exc = litellm.BadRequestError(
            'AnthropicException - {"request_id":"ff2a66bb-180f-429b-bfe4",'
            '"code":"InvalidParameter","message":"The tool_choice parameter '
            'does not support being set to required or object in thinking mode"}',
            model="m", llm_provider="anthropic",
        )
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.PARAM_ERROR
        assert not c.retryable

    def test_not_found(self) -> None:
        exc = litellm.NotFoundError("no model", model="m", llm_provider="openai")
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.NOT_FOUND
        assert c.should_fallback

    def test_service_unavailable(self) -> None:
        exc = litellm.ServiceUnavailableError(
            "down", model="m", llm_provider="openai",
        )
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.OVERLOADED
        assert c.retryable
        assert c.should_fallback

    def test_content_policy_violation_type(self) -> None:
        """ContentPolicyViolationError 是 BadRequestError 子类，须优先归 CONTENT_POLICY。"""
        exc = litellm.ContentPolicyViolationError(
            "content_policy_violation", model="m", llm_provider="openai",
        )
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.CONTENT_POLICY
        assert not c.retryable
        assert c.should_fallback

    def test_content_policy_wrapped_as_server_error(self) -> None:
        """MiniMax 等网关把审核拒绝包装成 500（InternalServerError），按消息模式识别。"""
        exc = litellm.InternalServerError(
            'AnthropicException - {"type":"error","error":{"type":"api_error",'
            '"message":"input new_sensitive, messages[0]\'s content[1] image is '
            'sensitive, please check your input (1026)"},'
            '"request_id":"06c8ce2a5ee8882b8bae5f40f8ee8913"}',
            model="m", llm_provider="anthropic",
        )
        c = classify_llm_error(exc)
        assert c.category == ErrorCategory.CONTENT_POLICY
        assert not c.retryable
        assert c.should_fallback

    def test_content_policy_cn_provider_signatures(self) -> None:
        """百炼 DataInspectionFailed 与智谱 cyber_policy 审核拒绝须归 CONTENT_POLICY。"""
        ali = litellm.BadRequestError(
            'OpenAIException - {"error":{"code":"DataInspectionFailed",'
            '"message":"<400> InternalError.Algo.DataInspectionFailed: '
            'Output data may contain inappropriate content."}}',
            model="m", llm_provider="openai",
        )
        zhipu = litellm.BadRequestError(
            'OpenAIException - {"error":{"code":"cyber_policy",'
            '"message":"系统检测到输入或生成内容可能包含不安全或敏感内容"}}',
            model="m", llm_provider="openai",
        )
        for exc in (ali, zhipu):
            c = classify_llm_error(exc)
            assert c.category == ErrorCategory.CONTENT_POLICY
            assert not c.retryable
            assert c.should_fallback


class TestClassifyByMessagePattern:
    def test_wrapped_context_error(self) -> None:
        c = classify_llm_error(RuntimeError("Error: prompt is too long, max context 128k"))
        assert c.category == ErrorCategory.CONTEXT_OVERFLOW
        assert c.should_compress

    def test_wrapped_rate_limit(self) -> None:
        c = classify_llm_error(RuntimeError("429 too many requests"))
        assert c.category == ErrorCategory.RATE_LIMIT

    def test_unknown(self) -> None:
        c = classify_llm_error(RuntimeError("weird unexpected thing"))
        assert c.category == ErrorCategory.UNKNOWN
        assert c.retryable


class TestJitteredBackoff:
    def test_monotonic_base(self) -> None:
        d1 = jittered_backoff(1, base_delay=2.0, jitter_ratio=0.0)
        d2 = jittered_backoff(2, base_delay=2.0, jitter_ratio=0.0)
        d3 = jittered_backoff(3, base_delay=2.0, jitter_ratio=0.0)
        assert d1 == 2.0 and d2 == 4.0 and d3 == 8.0

    def test_max_delay_cap(self) -> None:
        d = jittered_backoff(20, base_delay=2.0, max_delay=60.0, jitter_ratio=0.0)
        assert d == 60.0

    def test_jitter_within_bounds(self) -> None:
        for _ in range(50):
            d = jittered_backoff(1, base_delay=2.0, max_delay=60.0, jitter_ratio=0.5)
            assert 2.0 <= d <= 3.0

    def test_attempt_floor(self) -> None:
        d = jittered_backoff(0, base_delay=2.0, jitter_ratio=0.0)
        assert d == 2.0
