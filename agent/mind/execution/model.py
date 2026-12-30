"""单轮模型调用、中断与失败恢复。

Model Experience:
- 模型看到什么：可用图片与文字证据继续参与决策，未投送的原图在原位置标明。
- token 影响：坏图按需降级；所有候选超时后最多追加一次短提示，得到响应才重置。
- 缓存影响：仅在发送副本中适配当前模型的图片能力和拒绝记录，保留原始执行链和无关前缀。
"""


from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Dict, List, Optional

from agent.llm import LLMCallAborted
from agent.llm.image_recovery import (
    alternate_image_url_format,
    image_input_sources,
    images_for_model,
    is_image_input_error,
    strip_image_inputs_for_recovery,
)
from agent.llm.image_utils import is_corrupt_inline_image
from agent.mind.execution.compression import _handle_overflow
from agent.mind.execution.state import ExecutionContext, RoundState, ThinkMode
from agent.mind.execution.tool_execution import _EarlyToolRunner
from agent.mind.model_route import execution_client
from core.async_helper import wait_or_abort
from core.config import get_config_bool
from core.log import log

if TYPE_CHECKING:
    from agent.llm import ChatResult


def _streaming_enabled() -> bool:
    """与配置中心和环境变量共用流式开关。"""
    return get_config_bool("llm_stream_enabled", True)


_PROMPT_TIMEOUT = (
    "[系统通知] 本次 LLM 调用已超时（>{timeout}s），模型可能响应过慢或不可用。\n"
    "请选择以下操作之一：\n"
    "1. 调用 switch_model 切换到响应更快的模型后继续处理\n"
    "2. 调用 end_reply 结束本轮\n"
    "请立即做出选择，不要重复刚才超时的操作。"
)


def _record_llm_abort(
        ctx: ExecutionContext,
        state: RoundState,
        early_runner: Optional["_EarlyToolRunner"],
) -> None:
    """记录一次用户中断，并撤销尚未完成的流中工具调用。"""
    if early_runner is not None:
        early_runner.abandon(cancel=True)
    log(f"LLM 调用被用户中止 (轮次 {state.iteration + 1})，循环顶部收束", tag="中断")
    ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: LLM 调用被用户中止")


def _record_llm_timeout(ctx: ExecutionContext, state: RoundState) -> None:
    """候选重试耗尽后允许一次自主恢复，连续无响应时释放主循环。"""
    if state.timeout_recovery_pending:
        state.completion_reason = "failed"
        detail = "模型重试及回退后连续超时，停止本次执行，已有操作请先核对"
        ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: {detail}")
        log(detail, "WARNING", tag="思维")
        return
    state.timeout_recovery_pending = True
    timeout_val = ctx.mind.config.llm_timeout
    log(f"LLM 调用超时 ({timeout_val}s)，注入恢复提示继续循环", "WARNING", tag="思维")
    ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: LLM 调用超时 ({timeout_val}s)")
    ctx.tool_chain.append({
        "role": "system",
        "content": _PROMPT_TIMEOUT.format(timeout=timeout_val),
        "_source": {"origin": "timeout_recovery"},
    })
    state.iteration += 1


async def _recover_image_input_error(
        original: List[Dict],
        request: List[Dict],
        rejected: set[str],
        invoke: Callable[[List[Dict]], Awaitable[ChatResult]],
) -> tuple[ChatResult, str]:
    """在原消息上构建有限的恢复请求，复用第一次成功的模型响应。"""
    sources = image_input_sources(request)
    candidates: list[tuple[list[dict], str]] = []
    if len(sources) > 1:
        damaged = await asyncio.to_thread(lambda: {s for s in sources if is_corrupt_inline_image(s)})
        if damaged:
            rejected.update(damaged)
            request = strip_image_inputs_for_recovery(original, rejected)
            if sources - damaged:
                candidates.append((request, "已隔离损坏图片，保留其余图片继续"))
    alternate = alternate_image_url_format(request)
    if alternate is not None:
        candidates.append((alternate, "图片载荷已切换兼容格式继续"))
    for candidate, detail in candidates:
        try:
            return await invoke(candidate), detail
        except (LLMCallAborted, asyncio.TimeoutError):
            raise
        except Exception as exc:
            if not is_image_input_error(exc, candidate):
                raise
    rejected.update(sources)
    result = await invoke(strip_image_inputs_for_recovery(original, rejected))
    return result, "图片解析无法恢复，已保留工具文字证据继续"


async def _invoke_llm_round(
        ctx: ExecutionContext,
        state: RoundState,
        llm_messages: List[Dict],
        require_tools: bool,
        early_runner: Optional["_EarlyToolRunner"] = None,
) -> Optional[ChatResult]:
    """单次 LLM 调用；超时/上下文超限已处理（注入提示或紧急压缩）时返回 None。

    在途调用与 scope 中断事件竞争——用户刹车即刻生效（流式关闭流、
    非流式取消请求）；LLMCallAborted 返回 None，循环顶部的中断检查统一收束。
    """
    mind = ctx.mind
    on_tool_call_ready = early_runner.submit if early_runner is not None else None
    from agent.skills.execution import observe_messages
    client = execution_client(mind.models)
    config = getattr(client, "config", None)
    if ctx.mode is ThinkMode.REPLY:
        llm_messages = images_for_model(llm_messages, config)
    observe_messages(llm_messages)
    model_name = getattr(config, "name", "")
    rejected = ctx.rejected_image_inputs.get(model_name)
    request = strip_image_inputs_for_recovery(llm_messages, rejected) if rejected else llm_messages

    from core.activity import mark_turn
    mark_turn("ready")

    async def invoke(messages: List[Dict]) -> ChatResult:
        options = ctx.options
        if ctx.mode is ThinkMode.REPLY:
            options = mind.reply_reasoning.options(ctx.current_scope, client, state.iteration + 1, options)
        response = await mind.model_invoker.invoke(
            messages, ctx.active_tools or None, ctx.anything,
            tool_choice="required" if require_tools else None,
            options=options,
            purpose=ctx.mode.value,
            iteration=state.iteration,
            stream=_streaming_enabled(),
            on_delta=ctx.delta_emitter,
            on_tool_call_ready=on_tool_call_ready,
            tool_view=state.tool_view,
            abort_event=ctx.abort_event,
        )
        ctx.pipeline.acknowledge(messages)
        state.provider_delivery.confirm(messages)
        return response

    try:
        try:
            return await invoke(request)
        except (LLMCallAborted, asyncio.TimeoutError):
            raise
        except Exception as exc:
            if state.tool_view.fallback_on_schema_error(exc):
                return None
            if not is_image_input_error(exc, request):
                raise
        result, detail = await _recover_image_input_error(
            llm_messages, request, ctx.rejected_image_inputs.setdefault(model_name, set()), invoke,
        )
        ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: {detail}")
        log(detail, "WARNING", tag="模型")
        return result
    except LLMCallAborted:
        _record_llm_abort(ctx, state, early_runner)
        return None
    except asyncio.TimeoutError:
        _record_llm_timeout(ctx, state)
        return None
    except Exception as exc:
        # 上下文超限：立即压缩后重试（连续压缩无效时放弃，防止死循环）
        handled, aborted = await wait_or_abort(_handle_overflow(ctx, state, exc, request), ctx.abort_event)
        if aborted or handled:
            return None
        raise
