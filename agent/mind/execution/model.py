"""单轮模型调用、中断与失败恢复。

Model Experience:
- 模型看到什么：图片载荷解析失败时先尝试兼容的图片块形态，仍失败则看到完整
  的文字工具回执和明确的视觉不可用说明，不会收到损坏图片。
- token 影响：最多增加一次兼容载荷请求和一次文字证据请求；成功后沿用当前轮结果，
  不额外复制整段 transcript。
- 缓存影响：恢复只作用于请求副本和动态执行尾部，稳定前缀与完整执行记录不改写。
"""


from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Dict, List, Optional

from agent.llm import LLMCallAborted
from agent.llm.image_recovery import (
    alternate_image_url_format,
    is_image_input_error,
    strip_image_inputs_for_recovery,
)
from agent.mind.execution.compression import _handle_overflow
from agent.mind.execution.state import ExecutionContext, RoundState
from agent.mind.execution.tool_execution import _await_with_abort, _EarlyToolRunner
from core.log import log

if TYPE_CHECKING:
    from agent.llm import ChatResult
    from agent.messages import Everything


def _streaming_enabled() -> bool:
    """流式内核开关（配置 mind_streaming_enabled，默认开）。

    流式只产生过程事件（assistant_delta），回复出口为统一频道管道；end_reply 只结束 —— 多频道语义不受影响。
    """
    try:
        from core.config import get_config_bool
        return get_config_bool("mind_streaming_enabled", True)
    except Exception:
        return True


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
    """把 LLM 超时转成已有的可续跑提示，而不是直接终止执行。"""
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
        ctx: ExecutionContext,
        state: RoundState,
        messages: List[Dict],
        tools: Optional[list[dict]],
        anything: Optional["Everything"],
        *,
        tool_choice: Optional[str],
        options: Optional[Dict],
        stream: bool,
        on_tool_call_ready: Optional[object],
) -> "ChatResult":
    """对图片载荷解析失败做一次格式切换，再退到文字证据请求。"""
    mind = ctx.mind
    alternate = alternate_image_url_format(messages)
    if alternate is not None:
        try:
            result = await mind.model_invoker.invoke(
                alternate, tools, anything,
                tool_choice=tool_choice, options=options, stream=stream,
                purpose=ctx.mode.value,
                on_delta=ctx.delta_emitter, on_tool_call_ready=on_tool_call_ready,
                abort_event=ctx.abort_event,
            )
            ctx.execution_steps.append(
                f"→ 第{state.iteration + 1}轮: 图片载荷解析失败，已切换兼容图片块格式继续"
            )
            log("图片载荷解析失败，切换嵌套/扁平 image_url 格式后恢复", "WARNING", tag="模型")
            return result
        except Exception as exc:
            if not is_image_input_error(exc, alternate):
                raise
            log("兼容图片块格式仍被端点拒绝，转入文字证据恢复", "WARNING", tag="模型")

    # 只在当前执行上下文内降级；原始 base/tool chain 保持完整，供续跑和审计使用。
    ctx.vision_transport_degraded = True
    recovery_messages = strip_image_inputs_for_recovery(messages)
    result = await mind.model_invoker.invoke(
        recovery_messages, tools, anything,
        tool_choice=tool_choice, options=options, stream=stream,
        purpose=ctx.mode.value,
        on_delta=ctx.delta_emitter, on_tool_call_ready=on_tool_call_ready,
        abort_event=ctx.abort_event,
    )
    ctx.execution_steps.append(
        f"→ 第{state.iteration + 1}轮: 图片解析无法恢复，已保留工具文字证据并继续收束"
    )
    log("图片载荷解析无法恢复，已保留完整执行链并使用文字证据继续", "WARNING", tag="模型")
    return result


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
    observe_messages(llm_messages)
    try:
        return await mind.model_invoker.invoke(
            llm_messages, ctx.active_tools or None, ctx.anything,
            tool_choice="required" if require_tools else None,
            options=ctx.options,
            purpose=ctx.mode.value,
            stream=_streaming_enabled(),
            on_delta=ctx.delta_emitter,
            on_tool_call_ready=on_tool_call_ready,
            abort_event=ctx.abort_event,
        )
    except LLMCallAborted:
        _record_llm_abort(ctx, state, early_runner)
        return None
    except asyncio.TimeoutError:
        _record_llm_timeout(ctx, state)
        return None
    except Exception as exc:
        if not ctx.vision_transport_degraded and is_image_input_error(exc, llm_messages):
            try:
                return await _recover_image_input_error(
                    ctx, state, llm_messages, ctx.active_tools or None, ctx.anything,
                    tool_choice="required" if require_tools else None,
                    options=ctx.options, stream=_streaming_enabled(),
                    on_tool_call_ready=on_tool_call_ready,
                )
            except LLMCallAborted:
                _record_llm_abort(ctx, state, early_runner)
                return None
            except asyncio.TimeoutError:
                _record_llm_timeout(ctx, state)
                return None
            except Exception as recovery_exc:
                # 恢复请求若又遇到上下文超限/网络等真实故障，继续走既有
                # overflow 处理；不会把图片解析错误误吞成成功。
                exc = recovery_exc
        # 上下文超限：立即压缩后重试（连续压缩无效时放弃，防止死循环）
        handled, aborted = await _await_with_abort(_handle_overflow(ctx, state, exc), ctx.abort_event)
        if aborted or handled:
            return None
        raise exc
