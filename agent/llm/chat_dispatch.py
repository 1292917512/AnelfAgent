"""执行单次逻辑聊天请求，负责候选独立预算、退避、能力复检和原始错误传播。

模型看到本次请求及按目标协议准备的消息。Token 只由实际发送的请求消耗。
缓存按目标端点处理，跨协议回退不覆盖调用方的消息或稳定前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent.llm.config import ModelType
from agent.llm.image_recovery import corrupt_image_sources, has_image_inputs, image_input_sources, is_image_input_error
from agent.llm.llm_client import LLMClient, LLMNotConfiguredError
from agent.llm.model_router import Requirements
from agent.llm.providers import DRIVERS, ProviderError
from agent.llm.request_observation import RequestObservation, observation_kwargs
from agent.llm.resilience import ErrorCategory, classify_llm_error, next_fallback_index
from agent.llm.route_history import RouteTrace, failure_code
from agent.llm.routing_policy import PURPOSES
from agent.llm.types import ChatResult

if TYPE_CHECKING:
    from agent.llm.llm_manager import LLMManager


InputEstimator = Callable[[list[dict[str, Any]], list[dict[str, Any]] | None], int]


class ChatDispatcher:
    def __init__(
        self, manager: LLMManager, fallback: Callable[[ModelType], bool],
        warn: Callable[..., Any], info: Callable[..., Any],
    ) -> None:
        self.manager = manager
        self.fallback = fallback
        self.warn = warn
        self.info = info

    async def run(
        self,
        messages: List[Dict[str, Any]],
        *,
        trace: RouteTrace,
        route_key: str,
        options: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        client: Optional[LLMClient] = None,
        max_retries: int = 2,
        timeout: float = 120.0,
        purpose: str = "internal",
        stream: bool = False,
        record_usage: bool = True,
        model_type: ModelType = ModelType.CHAT,
        allow_fallback: bool = True,
        previous_failure: tuple[LLMClient, Exception] | None = None,
        estimate_input: InputEstimator | None = None,
        request_observer: RequestObservation | None = None,
    ) -> ChatResult:
        manager = self.manager
        source = " ".join(purpose.split())[:96] or "internal"
        needs = Requirements(model_type, bool(tools), has_image_inputs(messages))
        primary = client or manager.router.preferred(route_key, manager.get_default(), needs)
        if model_type == ModelType.CHAT:
            options = manager.router.policy.rule(route_key).options(options)
        candidates = [primary]
        if allow_fallback and self.fallback(model_type):
            available = manager.get_fallback_clients(
                model_type=model_type, exclude=primary.config.name, require_tools=needs.tools, require_vision=needs.vision,
            )
            candidates.extend(manager.router.standbys(route_key, model_type, available))
        last_exc: Optional[Exception] = None
        first_exc: Optional[Exception] = None
        index = 0
        while index < len(candidates):
            candidate = candidates[index]
            label = f"LLM [{candidate.config.name}] 用途={source}"
            # 候选独立预算：挂起型失败（慢到触发单次超时）也必须留足
            # 重试退避与后续回退的空间
            candidate_budget = max(
                timeout,
                candidate.config.timeout * (max(0, max_retries) + 1)
                + 30.0 * max(0, max_retries),
            )
            deadline = asyncio.get_running_loop().time() + candidate_budget
            # 跨供应商回退：cache_control 断点是 Anthropic 专属字段，
            # 非 Anthropic 候选必须收到剥离副本（原列表与调用方共享，禁止原地改）
            candidate_messages = manager._messages_for_candidate(candidate, messages)
            if index:
                if estimate_input is not None and isinstance(candidate, LLMClient):
                    limit = candidate.input_window
                    if limit > 0 and estimate_input(candidate_messages, tools) > limit:
                        trace.attempt(candidate, manager.router.policy)
                        trace.step("window")
                        index += 1
                        continue
                self.info(
                    f"{label} 尝试回退至 {candidate.config.model}",
                    tag="模型",
                )
            try:
                if (previous_failure is not None and candidate is previous_failure[0]
                        and (isinstance(previous_failure[1], ProviderError)
                             or not classify_llm_error(previous_failure[1]).retryable
                             or is_image_input_error(previous_failure[1], candidate_messages))):
                    raise previous_failure[1]
                observer = request_observer
                if (observer is None and isinstance(candidate, LLMClient)
                        and (record_usage or candidate.config.api_type in DRIVERS
                             or (tools and candidate.config.builtin_tools) or (options or {}).get("_reply_speed"))):
                    observer = RequestObservation(capture_fields=False)
                outer_trace = observer.route_trace if observer is not None else None
                if observer is not None:
                    observer.route_trace = trace
                try:
                    result = await self._chat_candidate(
                        candidate,
                        candidate_messages,
                        label=label,
                        needs=needs, trace=trace, route_key=route_key, fallback=bool(index),
                        options=options,
                        tools=tools,
                        tool_choice=tool_choice,
                        max_retries=max_retries,
                        deadline=deadline,
                        request_observer=observer,
                        timeout=timeout,
                        stream=stream,
                    )
                finally:
                    if observer is not None:
                        observer.route_trace = outer_trace
                        if record_usage:
                            observer.settle_usage()
                if index:
                    self.info(f"{label} 回退成功", tag="模型")
                    if request_observer is not None and isinstance(candidate, LLMClient):
                        request_observer.fallback_window = candidate.input_window
                if observer and observer.reasoning_effort is not None:
                    result.reasoning_effort = observer.reasoning_effort
                if record_usage:
                    manager._record_internal_usage(result, candidate, purpose, observer)
                return result
            except LLMNotConfiguredError:
                raise
            except Exception as exc:
                trace.step(failure_code(exc))
                if isinstance(exc, ProviderError) and not exc.fallback:
                    raise
                last_exc = exc
                if first_exc is None:
                    first_exc = exc
                # TimeoutError 等异常 str() 为空，补类型名保证日志可诊断
                safe = self.manager.safe_error(exc, candidate) or type(exc).__name__
                self.warn(
                    f"{label} 最终失败: "
                    f"{type(exc).__name__}: {safe}",
                    tag="模型",
                )
                # 上下文超限：窗口不大于当前失败者的候选必然同样溢出，
                # 跳过它们直达更大窗口候选（无则快速失败，交由调用方压缩重试）
                nxt = next_fallback_index(exc, candidate, candidates, index + 1)
                if nxt is None:
                    break
                if (exc is first_exc and needs.vision and is_image_input_error(exc, candidate_messages)
                        and await corrupt_image_sources(image_input_sources(candidate_messages))):
                    # 已证实的损坏字节随所有候选发送，交由调用方隔离后再路由。
                    break
                if nxt > index + 1:
                    for skipped_client in candidates[index + 1:nxt]:
                        trace.attempt(skipped_client, manager.router.policy)
                        trace.step("window")
                    skipped = [c.config.name for c in candidates[index + 1:nxt]]
                    self.info(
                        f"{label} 跳过窗口不更大的候选: {', '.join(skipped)}",
                        tag="模型",
                    )
                index = nxt
                continue

        # 全部候选失败：抛第一个异常（主因——主模型失败才触发回退链），
        # 末位候选的异常往往只是连带表象（如回退模型窗口更小的溢出），
        # 上层按异常类型做控制流决策，必须以主因为准
        if last_exc is not None and first_exc is None:
            first_exc = last_exc
        if first_exc is not None:
            raise first_exc
        raise RuntimeError("没有可用的 LLM 候选模型")

    async def _chat_candidate(
        self,
        client: LLMClient,
        messages: List[Dict[str, Any]],
        *,
        label: str,
        needs: Requirements,
        trace: RouteTrace,
        route_key: str,
        fallback: bool,
        options: Optional[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[Any],
        max_retries: int,
        deadline: float,
        timeout: float,
        request_observer: RequestObservation | None = None,
        stream: bool = False,
    ) -> ChatResult:
        """在候选独立预算内调用单个候选，并按错误分类自适应重试。

        重试策略由 error_classifier 驱动：
        - 不可重试错误（auth/参数/上下文超限/模型不存在）立即抛出
        - 限流错误使用更长基础退避 + 抖动
        - 其余瞬态错误使用标准指数退避 + 抖动

        单次尝试超时取 min(调用方 timeout, 客户端 timeout 配置)——调用方为
        轻量任务声明的更短超时真实生效，客户端配置只作上限封顶。

        stream=True 走流式通道（空闲超时语义，见 _chat_candidate_stream）；
        流式失败同样进入本层重试/回退（整次调用重发）。
        """
        from agent.llm.retry import RETRY_AFTER_WAIT_CAP, jittered_backoff, parse_retry_after

        name = client.config.name
        attempt_cap = min(timeout, client.config.timeout)
        for attempt in range(max(0, max_retries) + 1):
            router = self.manager.router
            trace.attempt(client, router.policy)
            if fallback and not self.fallback(needs.kind):
                raise ProviderError("该能力的自动回退已关闭", code="fallback_off", fallback=True)
            router.require(client, needs, route_key, fallback=fallback)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"LLM [{name}] 候选预算耗尽")
            attempt_timeout = min(remaining, attempt_cap)
            try:
                if stream:
                    result = await self._chat_candidate_stream(
                        client,
                        messages,
                        options=options,
                        tools=tools,
                        tool_choice=tool_choice,
                        timeout=attempt_cap,
                        request_observer=request_observer,
                    )
                else:
                    observation = observation_kwargs(request_observer)
                    result = await asyncio.wait_for(
                        client.chat(
                            messages,
                            options=options,
                            tools=tools,
                            tool_choice=tool_choice, **observation,
                        ),
                        timeout=attempt_timeout,
                    )
                if result.finish_reason == "error":
                    raise RuntimeError("LLM 返回了无有效 choices/message 的响应")
                return result
            except LLMNotConfiguredError:
                raise
            except Exception as exc:
                # wait_for 超时 str() 为空，改写为带时长的可诊断消息
                if isinstance(exc, asyncio.TimeoutError) and not str(exc):
                    if stream:
                        exc = asyncio.TimeoutError(
                            f"流式空闲超时（{attempt_cap:.0f}s 无新片段）"
                        )
                    else:
                        exc = asyncio.TimeoutError(
                            f"单次调用超时（{attempt_timeout:.0f}s 未响应）"
                        )
                if request_observer:
                    request_observer.guard_replay(exc)
                if isinstance(exc, ProviderError):
                    raise
                classified = classify_llm_error(exc)
                if (not classified.retryable or attempt >= max_retries
                        or (needs.vision and classified.category == ErrorCategory.UNKNOWN
                            and is_image_input_error(exc, messages))):
                    raise exc
                # 限流：优先采信服务端 Retry-After（不足时取本地估计的较大者），
                # 服务端要求等待超过采信上限则放弃当前候选转回退链；
                # 其余瞬态错误：标准指数退避（均带抖动）
                if classified.category == ErrorCategory.RATE_LIMIT:
                    if PURPOSES[route_key].maintenance:
                        raise exc
                    delay = jittered_backoff(attempt + 1, base_delay=5.0, max_delay=60.0)
                    server_wait = max(parse_retry_after(exc) or 0.0,
                                      self.manager.requests.for_config(client.config, "chat").remaining)
                    if server_wait:
                        if server_wait > RETRY_AFTER_WAIT_CAP:
                            safe = self.manager.safe_error(exc, client) or type(exc).__name__
                            self.warn(
                                f"{label} 服务端限流要求等待 {server_wait:.0f}s "
                                f"（超过采信上限 {RETRY_AFTER_WAIT_CAP:.0f}s），"
                                f"放弃当前候选转回退: {type(exc).__name__}: {safe}",
                                tag="模型",
                            )
                            raise exc
                        delay = max(delay, server_wait)
                else:
                    delay = jittered_backoff(attempt + 1, base_delay=2.0, max_delay=30.0)
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= delay:
                    safe = self.manager.safe_error(exc, client) or type(exc).__name__
                    raise asyncio.TimeoutError(
                        f"LLM [{name}] 重试预算不足，根因: "
                        f"{type(exc).__name__}: {safe}"
                    ) from exc
                self.warn(
                    f"{label} 调用失败 ({classified.category.value})，"
                    f"退避 {delay:.1f}s 后重试 {attempt + 1}/{max_retries}: "
                    f"{type(exc).__name__}: {self.manager.safe_error(exc, client)}",
                    tag="模型",
                )
                trace.step(failure_code(exc))
                await asyncio.sleep(delay)
        raise RuntimeError("LLM 重试流程异常退出")

    async def _chat_candidate_stream(
        self,
        client: LLMClient,
        messages: List[Dict[str, Any]],
        *,
        options: Optional[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[Any],
        timeout: float,
        request_observer: RequestObservation | None = None,
    ) -> ChatResult:
        """单次流式调用：每 chunk 空闲超时 + 总时长天花板双保险。

        空闲窗口 = min(调用方 timeout, 客户端 timeout 配置)（完全无响应才判死，
        思考/正文增量都算活动）。
        总时长天花板 = 空闲窗口 × 20：防端点以"周期性吐字节"的方式吊流
        （每 chunk 都有活动但永不结束），此时空闲超时失效、回退链不推进。
        """
        from agent.llm.stream_aggregate import aggregate_with_idle_timeout

        observation = observation_kwargs(request_observer)
        stream_gen = client.chat_stream(
            messages, options=options, tools=tools, tool_choice=tool_choice, **observation,
        )
        result = await aggregate_with_idle_timeout(
            stream_gen, idle_timeout=timeout,
            model=client.config.model, label=client.config.name,
        )
        if result.finish_reason == "error":
            raise RuntimeError("LLM 返回了无有效 choices/message 的响应")
        return result
