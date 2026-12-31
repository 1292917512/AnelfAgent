"""思维模型调用：统一重试、回退、流式聚合、选项合并与摘要。

模型看到当轮请求目录和原始调用回放，执行、追踪与继承使用真实方法。
Token 影响由工具视图核算，调用器不增加提示消息。
缓存观测使用实际协议请求，临时签名不会进入子任务的继承目录。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent.context import audit as context_audit
from agent.context.compressor import ContextCompressor
from agent.context.message_schema import normalize_for_send
from agent.llm import ChatResult, LLMCallAborted
from agent.llm.admission import maintenance_requests
from agent.llm.image_recovery import has_image_inputs
from agent.llm.llm_client import LLMClient
from agent.llm.model_router import Requirements
from agent.llm.providers import ProviderError
from agent.llm.request_observation import RequestObservation, observation_kwargs
from agent.llm.route_history import failure_code
from agent.llm.routing_policy import PURPOSES
from agent.llm.types import ModelWindow
from agent.messages import is_conversation_scope
from agent.mind.model_route import ModelRequest, ModelRuntime, context_length, execution_client, runtime_router
from core.event_bus import (
    EVENT_THINKING_LLM_DISPATCH,
    EVENT_THINKING_LLM_END,
    EVENT_THINKING_LLM_START,
    event_bus,
)
from core.log import log

if TYPE_CHECKING:
    from agent.llm.types import ToolCall
    from agent.messages import Everything
    from agent.mind.execution.tool_view import ToolView

# 思维链展示的思考全文字符上限：超长思考（如长链推理）截断驻留，
# 防止单节点把 tracer 内存会话与 SSE 广播撑爆
_REASONING_TRACE_MAX = 8000


def _llm_end_transcript_hook_registered() -> bool:
    """是否有 llm_end + transcript 档位的钩子注册（决定 LLM_END 是否附带消息链）。"""
    try:
        from agent.hooks_llm import HookContextMode, HookRegistry
        from agent.hooks_llm.spec import HOOK_EVENT_LLM_END
        return any(
            s.context is HookContextMode.TRANSCRIPT
            for s in HookRegistry.for_event(HOOK_EVENT_LLM_END)
        )
    except Exception:
        return False


async def _close_agen(agen: Any) -> None:
    """关闭异步生成器（流式中止时释放底层连接；不支持 aclose 则静默跳过）。"""
    close_fn = getattr(agen, "aclose", None)
    if close_fn is None:
        return
    try:
        await close_fn()
    except Exception as exc:
        log(f"关闭模型流失败: {type(exc).__name__}", "DEBUG", tag="思维")


async def _await_model(aw: Any, stop: asyncio.Task[bool] | None) -> Any:
    """只拥有本次读取，不取消流内复用的停止监听。所有退出路径先收束在途操作。"""
    if stop is None:
        return await aw
    task = asyncio.ensure_future(aw)
    try:
        done, _ = await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        if task not in done:
            raise LLMCallAborted("中断事件到达，LLM 调用已取消")
        return task.result()
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise


async def _race_abort(aw: Any, abort_event: Optional[asyncio.Event]) -> Any:
    """await 一个可等待对象并与中断事件竞争；事件先到则取消在途操作并抛 LLMCallAborted。"""
    if abort_event is None:
        return await aw
    stop = asyncio.create_task(abort_event.wait())
    try:
        return await _await_model(aw, stop)
    finally:
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)


class ModelInvoker:
    """读取实时模型预算，统一执行流式、重试、回退与摘要调用。"""

    def __init__(self, runtime: ModelRuntime) -> None:
        self._runtime = runtime
        self.session_params: dict[str, Any] = {}

    def get_model_window(self) -> ModelWindow:
        """每次取当前任务所用的真实路由，窗口和输出共用同一客户端。"""
        client = execution_client(self._runtime)
        return client.model_window if isinstance(client, LLMClient) else ModelWindow()

    def get_context_length(self) -> int:
        return self.get_model_window().limit

    def get_max_output(self) -> int:
        return self.get_model_window().output

    async def invoke(
            self,
            messages: List[Dict],
            tools: Optional[list[dict]],
            anything: Optional["Everything"] = None,
            *,
            tool_choice: Optional[str] = None,
            options: Optional[Dict] = None,
            stream: bool = False,
            on_delta: Optional[Any] = None,
            purpose: str = "reply",
            iteration: int | None = None,
            cache_tail_anchor: bool = True,
            abort_event: Optional[asyncio.Event] = None,
            on_tool_call_ready: Callable[[ToolCall], None] | None = None,
            tool_view: ToolView | None = None,
    ) -> ChatResult:
        """统一 LLM 调用（带重试、模型回退和事件追踪）。

        stream=True 时优先走选定客户端流式（增量经 on_delta 上报），
        流式失败交给非流式统一恢复路径；不可重试的失败不重复请求同一客户端。
        cache_tail_anchor=False 声明本调用是一次性的（前缀+尾部不会再被
        原样重发），缓存装饰省略链尾增量锚点以免写入永不命中的条目。
        """
        runtime = self._runtime
        registered_tools = tools
        if tool_view is not None and tool_view.tools is not None:
            tools = tool_view.tools
        request = ModelRequest.resolve(runtime, self.session_params, options, purpose)
        client = request.client
        model_name = client.config.model if isinstance(client, LLMClient) else "unknown"
        call_id = uuid.uuid4().hex

        # 前缀稳定性守卫（normalize 前，_layer 标签尚存）：对前缀层消息逐条哈希
        # 与同 scope 上一次调用比对，首个不一致位置即缓存断裂点。仅观测不阻断，
        # 归因随快照落盘 records.jsonl（轻量观测版，不阻断调用）。
        # 须先于 try_capture 计算，归因才能并入本次快照。
        from agent.context.prefix_guard import prefix_guard
        from agent.llm.scope_usage import current_stats, current_usage_scope, is_ephemeral_scope
        from core.conversation_scope import current_scope

        # 委托调用的费用归父会话，前缀对比与空闲计时归实际执行会话。
        active_scope = current_scope()
        entity_scope = getattr(anything, "entity_scope", "")
        usage_owner = entity_scope or current_usage_scope() or active_scope
        _guard_scope = active_scope if is_ephemeral_scope(active_scope) else usage_owner
        prewarm = prefix_guard.take_prewarm(_guard_scope) if purpose == "reply" and iteration in (0, None) else None
        prefix_drift = (
            prefix_guard.check(_guard_scope, messages, kind=purpose)
            if _guard_scope else None
        )
        # 合法断裂窗口（折叠/压缩刚重写了前缀）：随快照落盘，命中率列表
        # 据因标识"折叠/压缩"而非"平台波动"
        legal_break = (
            prefix_guard.legal_break_reason(_guard_scope) if _guard_scope else None
        )

        # 上下文快照捕获（normalize 前，_layer 标签尚存；未布防时零开销）
        # kind=调用用途（reply/reflect…）：列表行按用途区分主对话与任务调用，
        # 任务首轮的结构性低命中不再被误读为主对话缓存故障；scope 与 kind
        # 共同构成变更对比的前缀族键（跨族对比会把族间差异误标为层漂移）
        from agent.context.snapshot import context_snapshot
        from core.activity import mark_turn
        try:
            capture = await context_snapshot.try_capture(
                messages, tools, model_name, kind=purpose, scope=_guard_scope,
                prefix_drift=prefix_drift, legal_break=legal_break, call_id=call_id,
                context_length=lambda: context_length(client),
            )
        except Exception as exc:
            log(f"快照捕获失败，继续模型调用: {type(exc).__name__}", "DEBUG", tag="快照")
            capture = None

        # 缓存断点装饰（唯一装饰点，_layer 标签尚存时按锚点表放置；
        # 按主客户端线型判定，回退候选的供应商适配在 llm_manager）
        from agent.llm.prompt_cache import decorate_messages, is_anthropic_wire, observe_scope_idle, session_cache_key
        hook_messages = messages
        _llm_cfg = getattr(client, "config", None)
        messages = decorate_messages(messages, anthropic=is_anthropic_wire(
            getattr(_llm_cfg, "litellm_model", "") or "",
            getattr(_llm_cfg, "api_type", "") or "",
        ), api_type=getattr(_llm_cfg, "api_type", "") or "",
            idle_seconds=observe_scope_idle(_guard_scope),
            tail_anchor=cache_tail_anchor,
        )

        # 发送边界统一规整（message_schema.normalize_for_send）：
        # 角色归一（头部提示词分层保持 system 供 Anthropic 前缀缓存，中途注入
        # 转 user 保留位置语义）+ 尾部 assistant prefill 修复
        messages = normalize_for_send(messages)

        # 配对自检（诊断用，命中即 WARNING）：assistant(tool_calls) 缺 tool 响应的 id
        from agent.context.message_schema import orphan_tool_call_ids
        _orphan_ids = orphan_tool_call_ids(messages)
        if _orphan_ids:
            log(f"配对自检失败：assistant tool_calls 缺响应 {_orphan_ids}", "WARNING", tag="思维")
            # 打印最近 5 条消息形态
            for _m in messages[-8:]:
                _role = _m.get("role")
                _tc = _m.get("tool_calls")
                _tcid = _m.get("tool_call_id")
                log(f"  [{_role}] tool_calls={len(_tc) if _tc else 0} tool_call_id={_tcid!r}", "WARNING", tag="思维")

        log(f"调用 LLM: {model_name} 用途={purpose} msgs={len(messages)}", tag="思维")
        from core.tool_context import request_trace

        tool_names = [t.get("function", {}).get("name", "") for t in (tools or [])]
        from core.log import current_log_actor

        trace = {"call_id": call_id, "request": request_trace(), "message_count": len(messages), "tool_count": len(tool_names),
                 "purpose": purpose, "actor": current_log_actor()}
        await event_bus.emit(EVENT_THINKING_LLM_START, {
            **trace,
            "model": model_name,
            "message_count": len(messages),
            "tool_count": len(tools) if tools else 0,
            "tool_names": tool_names[:20],
        })

        async def dispatched(model: str, effort: str) -> None:
            if purpose == "reply":
                mark_turn("model")
            await event_bus.emit(EVENT_THINKING_LLM_DISPATCH, {
                "call_id": call_id, "model": model, "reasoning_effort": effort,
            })

        def dispatch_ready(call: ToolCall) -> None:
            if on_tool_call_ready is not None:
                on_tool_call_ready(tool_view.resolve(call) if tool_view else call)

        requests = capture.requests if capture is not None else RequestObservation(capture_fields=False)
        if tool_view is not None:
            requests.builtin_disabled = tool_view.builtin_disabled
        if purpose == "reply" and is_conversation_scope(usage_owner):
            requests.cache_key = session_cache_key(usage_owner)
        requests.prefix = prefix_guard.request_prefix(_guard_scope, purpose)
        if iteration is not None:
            requests.phase = "first" if iteration == 0 else "follow_up"
        requests.on_dispatch = dispatched
        router = runtime_router(runtime)
        if router and runtime.llm_manager is not None:
            requests.route_trace = runtime.llm_manager.route_history.begin(request.route_key)
        route = requests.route_trace
        observation = observation_kwargs(requests)
        t0 = time.monotonic()
        try:
            if stream:
                try:
                    with maintenance_requests(PURPOSES[request.route_key].maintenance):
                        result = await self.chat_stream_once(
                            messages, tools,
                            tool_choice=tool_choice, request=request, on_delta=on_delta,
                            on_tool_call_ready=dispatch_ready if on_tool_call_ready else None,
                            abort_event=abort_event, **observation,
                        )
                except LLMCallAborted:
                    # 中断不是故障：不回退非流式（重试会让用户刹车失效并重复计费）
                    raise
                except Exception as stream_exc:
                    if route:
                        route.step(failure_code(stream_exc))
                    requests.guard_replay(stream_exc)
                    if isinstance(stream_exc, ProviderError) and not stream_exc.fallback:
                        raise
                    if tool_view is not None and tool_view.is_schema_error(stream_exc):
                        # 先由执行循环恢复主模型的原生目录，避免对其他模型重复发送被拒绝的入口。
                        raise
                    log(f"流式调用失败，进入统一恢复: {stream_exc}", "DEBUG", tag="思维")
                    # 已下发的增量文本在重试全量文本到达后会重复显示，先通知通道重置
                    reset_fn = getattr(on_delta, "reset", None) if on_delta is not None else None
                    if reset_fn is not None:
                        try:
                            await reset_fn()
                        except Exception:
                            pass  # 重置通知失败不影响回退
                    result = await _race_abort(
                        self.chat_with_retry(
                            messages, tools, tool_choice=tool_choice, request=request,
                            purpose=purpose,
                            previous_failure=(client, stream_exc) if isinstance(client, LLMClient) else None,
                            **observation,
                        ),
                        abort_event,
                    )
            else:
                result = await _race_abort(
                    self.chat_with_retry(
                        messages, tools, tool_choice=tool_choice, request=request, purpose=purpose, **observation,
                    ),
                    abort_event,
                )
        except (Exception, asyncio.CancelledError) as exc:
            cancelled = isinstance(exc, (LLMCallAborted, asyncio.CancelledError))
            route_info = route.complete(error=exc, cancelled=cancelled) if route else {}
            failed_model = requests.model or model_name
            await context_snapshot.complete(
                capture, model=failed_model, status="cancelled" if cancelled else "failed",
            )
            # 关闭链路中的 LLM 节点，避免一直停留在执行中
            await event_bus.emit(EVENT_THINKING_LLM_END, {
                **trace,
                "model": failed_model,
                **({"route": route_info} if route_info else {}),
                "duration_ms": round((time.monotonic() - t0) * 1000),
                "error": str(exc) or type(exc).__name__,
                "cancelled": cancelled,
                "reasoning_effort": requests.reasoning_effort,
                "cache_request": requests.cache_diagnostics(),
                "success": False,
            })
            # 请求级审计：异常交换同样落盘（未开启时零开销）
            await context_audit.record_exchange(
                model=failed_model, messages=messages, tools=tools,
                error=exc, duration_ms=(time.monotonic() - t0) * 1000,
            )
            raise
        finally:
            requests.settle_usage(usage_owner)
        requests.confirm_prefix()
        if purpose == "reply" and (result.content or result.reasoning_content or result.tool_calls):
            mark_turn("first_output")
        elapsed_ms = (time.monotonic() - t0) * 1000
        result.reasoning_effort = requests.reasoning_effort
        if route:
            route.complete(result)
        response_model = result.model or requests.model or model_name
        if prewarm:
            usage = result.usage
            read = (f"{usage.cache_read_input_tokens}/{usage.total_input_tokens}"
                    if usage and usage.cache_observable and usage.total_input_tokens else "不可观测")
            log(f"折叠预热后首轮 [{_guard_scope}] 间隔 {t0 - prewarm.ready_at:.1f}s，"
                f"请求模型一致={prewarm.model == (requests.model or model_name)}，缓存读取/输入={read}",
                "DEBUG", tag="缓存")
        await context_snapshot.complete(capture, model=response_model, usage=result.usage)
        # 请求级审计：规整后最终发送的 messages + 完整响应（未开启时零开销）
        await context_audit.record_exchange(
            model=response_model, messages=messages, tools=tools,
            result=result, duration_ms=elapsed_ms,
        )
        if tool_view is not None and result.tool_calls:
            result.tool_calls = [tool_view.resolve(call) for call in result.tool_calls]
        mc = runtime.config
        if mc.log_ai_output:
            if result.reasoning_content:
                log(f"AI 推理: {result.reasoning_content[:300]}", "DEBUG", tag="思维")
            if result.content:
                log(f"AI 输出: {result.content[:500]}", tag="思维")
        usage_data: Dict = {}
        protocol = requests.protocol.value if requests.protocol else ""
        max_ctx = 0
        if result.usage:
            usage_data = {
                "total_input_tokens": result.usage.total_input_tokens,
                "cache_observable": result.usage.cache_observable and result.usage.total_input_tokens > 0,
                "prompt_tokens": result.usage.prompt_tokens,
                "completion_tokens": result.usage.completion_tokens,
                "total_tokens": result.usage.total_tokens,
                "cache_read_input_tokens": result.usage.cache_read_input_tokens,
                "cache_creation_input_tokens": result.usage.cache_creation_input_tokens,
                "cache_hit_rate": round(result.usage.cache_hit_rate, 4),
            }
            from agent.context.cache_stats import cache_usage_tracker
            cache_usage_tracker.record(
                result.usage, kind=purpose, model=response_model,
                protocol=protocol, phase=requests.phase, ttft_ms=result.ttft_ms, request_change=requests.request_change,
            )
            if usage_owner and (stats := current_stats()) is not None:
                stats.record(usage_owner, result.usage)
            log(
                f"LLM 用量: prompt={result.usage.prompt_tokens} "
                f"cache_read={result.usage.cache_read_input_tokens} "
                f"cache_creation={result.usage.cache_creation_input_tokens}",
                "DEBUG", tag="思维",
            )
            max_ctx = requests.fallback_window if requests.fallback_window is not None else context_length(client)
        else:
            # usage 缺失埋点：流式端点/网关未返回 usage 时缓存统计不可用
            from agent.context.cache_stats import cache_usage_tracker
            cache_usage_tracker.record_missing(
                kind=purpose, model=response_model, protocol=protocol,
                phase=requests.phase, ttft_ms=result.ttft_ms, request_change=requests.request_change,
            )
            log(
                f"LLM 调用未返回 usage（{response_model}），"
                "缓存命中统计不可用；若为流式调用，端点可能未支持 include_usage",
                "DEBUG", tag="思维",
            )
        usage_percent: Optional[float] = None
        if result.usage and max_ctx > 0:
            # 占用率用归一化输入 + 输出：独占口径（原生 Anthropic）下
            # total_tokens 不含缓存读/写，会低估真实窗口占用
            occupancy = result.usage.total_input_tokens + result.usage.completion_tokens
            if occupancy > 0:
                usage_percent = round(occupancy / max_ctx * 100, 1)
        payload: Dict[str, Any] = {
            **trace,
            "model": response_model,
            **({"route": result.route} if getattr(result, "route", None) else {}),
            "duration_ms": round(elapsed_ms),
            "reasoning_effort": result.reasoning_effort,
            "cache_request": requests.cache_diagnostics(),
            # 首个有效输出前的端到端等待，不能单独当成供应商排队或 prefill 时间。
            "ttft_ms": round(result.ttft_ms) if result.ttft_ms is not None else None,
            "has_content": bool(result.content),
            "content_preview": (result.content or "")[:200],
            "content": (result.content or "")[:_REASONING_TRACE_MAX],
            "content_truncated": len(result.content or "") > _REASONING_TRACE_MAX,
            "tool_calls": [tc.name for tc in result.tool_calls] if result.tool_calls else [],
            "has_reasoning": bool(result.reasoning_content),
            "reasoning_preview": (result.reasoning_content or "")[:800],
            # 思考全文（有界截断）：仅供思维链面板展示——驻留 tracer 内存会话
            # （max_sessions 滚动销毁），不落库、不注入 LLM 上下文
            "reasoning_content": (result.reasoning_content or "")[:_REASONING_TRACE_MAX] or None,
            "reasoning_truncated": len(result.reasoning_content or "") > _REASONING_TRACE_MAX,
            "usage": usage_data,
            "usage_percent": usage_percent,
            "max_tokens": max_ctx,
        }
        # 本次调用的发送消息链仅在有 llm_end transcript 钩子注册时附带——
        # 它是钩子面的快照源，无条件携带会让每次 LLM 调用都为潜在消费者
        # 付常驻成本（一次多轮回复十余次调用）；零钩子时完全零开销
        if _llm_end_transcript_hook_registered():
            payload["messages"] = tool_view.for_inheritance(hook_messages) if tool_view and tool_view.tools else hook_messages
            payload["tools"] = registered_tools
        await event_bus.emit(EVENT_THINKING_LLM_END, payload)
        return result

    async def chat_with_retry(
            self,
            messages: List[Dict],
            tools: Optional[list[dict]],
            *,
            tool_choice: Optional[str] = None,
            options: Optional[dict] = None,
            purpose: str = "reply",
            previous_failure: tuple[LLMClient, Exception] | None = None,
            request_observer: RequestObservation | None = None,
            request: ModelRequest | None = None,
    ) -> ChatResult:
        runtime = self._runtime
        mc = runtime.config
        request = request or ModelRequest.resolve(runtime, self.session_params, options, purpose)
        client, final_options = request.client, request.options

        if runtime.llm_manager:
            result = await runtime.llm_manager.chat_with_fallback(
                messages,
                options=final_options,
                tools=tools,
                tool_choice=tool_choice,
                client=client if isinstance(client, LLMClient) else None,
                max_retries=mc.llm_max_retries,
                timeout=mc.llm_timeout,
                purpose=purpose,
                # 主对话路径的记账权威在 ModelInvoker.invoke（scope 解析链覆盖
                # 消息实体维度），此处关闭管理器侧记账防双写
                record_usage=False,
                previous_failure=previous_failure,
                estimate_input=ContextCompressor.estimate_request_tokens,
                **observation_kwargs(request_observer),
            )
        else:
            if previous_failure is not None:
                from agent.llm.resilience import classify_llm_error

                if not classify_llm_error(previous_failure[1]).retryable:
                    raise previous_failure[1]
            if request_observer is not None and isinstance(client, LLMClient):
                pending = client.chat(messages, options=final_options, tools=tools, tool_choice=tool_choice,
                                      request_observer=request_observer)
            else:
                pending = client.chat(messages, options=final_options, tools=tools, tool_choice=tool_choice)
            result = await asyncio.wait_for(pending, timeout=mc.llm_timeout)
        if result.content:
            from core.tags import rm_unless_text
            result.content = rm_unless_text(result.content)
        return result

    async def chat_stream_once(
            self,
            messages: List[Dict],
            tools: Optional[list[dict]],
            *,
            tool_choice: Optional[str] = None,
            options: Optional[dict] = None,
            on_delta: Optional[Any] = None,
            on_tool_call_ready: Optional[Any] = None,
            abort_event: Optional[asyncio.Event] = None,
            request_observer: RequestObservation | None = None,
            request: ModelRequest | None = None,
    ) -> ChatResult:
        """主客户端单次流式调用，增量经 on_delta 上报，聚合为 ChatResult 返回。

        多频道语义约束：流式只产生过程事件，回复出口仍是 send_message/end_reply。
        失败由调用方回退到 chat_with_retry（完整降级链），本函数不重试；
        abort_event 置位是唯一例外——中断不是故障，关闭流后抛 LLMCallAborted，
        调用方不得走任何重试/回退。on_tool_call_ready 接收流中已完整的工具调用
        （early_tool_calls），执行层据此在流继续生成时提前分发。
        """
        runtime = self._runtime
        request = request or ModelRequest.resolve(runtime, self.session_params, options)
        client = request.client
        if not isinstance(client, LLMClient):
            raise RuntimeError("当前 LLM 客户端不支持流式调用")
        mc = runtime.config

        from agent.llm.stream_aggregate import StreamAggregator

        aggregator = StreamAggregator()
        observation = observation_kwargs(request_observer)
        router = runtime_router(runtime)
        if router and runtime.llm_manager is not None:
            if request_observer and request_observer.route_trace:
                request_observer.route_trace.attempt(client, router.policy)
            needs = Requirements(tools=bool(tools), vision=has_image_inputs(messages))
            router.require(client, needs, request.route_key, fallback=False)
        stream_iter = client.chat_stream(
            messages, options=request.options, tools=tools, tool_choice=tool_choice, **observation,
        ).__aiter__()
        # 总时长天花板（与管理器流式路径 ceiling_mult=20 同口径）：防端点
        # 以"周期性吐字节"方式吊流——每 chunk 都有活动、空闲超时永不触发
        loop = asyncio.get_running_loop()
        overall_deadline = loop.time() + mc.llm_timeout * 20
        # 中断等待任务全程复用（Event.wait 幂等）：abort 到达即取消当前 chunk
        # 任务并关闭生成器，复用避免每个 chunk 建一个等待任务
        abort_task = (
            asyncio.create_task(abort_event.wait()) if abort_event is not None else None
        )

        try:
            while True:
                if loop.time() > overall_deadline:
                    raise asyncio.TimeoutError("LLM 流式总时长超限")
                try:
                    async with asyncio.timeout_at(min(overall_deadline, loop.time() + mc.llm_timeout)):
                        delta = await _await_model(anext(stream_iter), abort_task)
                except StopAsyncIteration:
                    break
                if aggregator.feed(delta):
                    from core.activity import mark_turn
                    mark_turn("first_output")
                if delta.early_tool_calls and on_tool_call_ready is not None:
                    if request_observer:
                        request_observer.replay_blocked = True
                    for call in delta.early_tool_calls:
                        on_tool_call_ready(call)
                if on_delta is not None:
                    if delta.content:
                        await on_delta(delta.content, False)
                    if delta.reasoning_content:
                        await on_delta(delta.reasoning_content, True)
        finally:
            if abort_task is not None:
                abort_task.cancel()
                await asyncio.gather(abort_task, return_exceptions=True)
            await _close_agen(stream_iter)
        result = aggregator.build(model=client.config.model)
        if result.content:
            from core.tags import rm_unless_text
            result.content = rm_unless_text(result.content)
        return result

    async def summarize_text(self, prompt: str) -> str:
        """生成摘要文本（供对话折叠/上下文压缩等内部流程使用）。

        经 chat_with_fallback 流式通道调用：思考/输出期间不设墙钟（空闲才判
        超时），主模型超时/故障时自动回退其他可用 chat 模型。可经配置为摘要
        任务指定更轻量的专用模型与思考档位（conversation_summary_model /
        conversation_summary_reasoning_effort，空 = 默认主模型/跟随模型配置）。

        Model Experience:
        - 模型看到什么：无 prompt 层变化；仅通道（流式）与可选专用模型/档位。
        - token 影响：指定低思考档可显著省 token；流式本身不改用量。
        - 缓存影响：摘要为独立小请求，不共享主对话前缀，不触碰前缀层。
        """
        runtime = self._runtime
        messages = [{"role": "user", "content": prompt}]
        if runtime.llm_manager is not None:
            from agent.llm.reasoning import normalize_effort
            from core.config import get_config

            client = None
            model_id = str(get_config("conversation_summary_model", "") or "").strip()
            if model_id:
                client = runtime.llm_manager.get_enabled_client(model_id)
                if client is None:
                    log(f"摘要专用模型不存在或已停用，回落默认主模型: {model_id}",
                        "WARNING", tag="思维")
            options = None
            effort = normalize_effort(get_config("conversation_summary_reasoning_effort", ""))
            if effort:
                options = {"reasoning_effort": effort}
            result = await runtime.llm_manager.chat_with_fallback(
                messages, max_retries=1, timeout=180.0, purpose="summarize",
                client=client, options=options, stream=True,
            )
        else:
            result = await runtime.llm.chat(messages, options=None)
        return (result.content or "").strip()
