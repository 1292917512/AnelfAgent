"""思维轮次编排：准备、调用、结果处理与终态收束。

模型可见：默认不注入轮次上限。主思维可在工具批次完成后处理其他会话并逐层返回。
Token 影响：让路执行独立回复，原任务仅追加恢复状态；实际用量随完成所需轮次增长。
缓存影响：动态通知与恢复事实不改稳定前缀，原任务工具链保留。
"""


from __future__ import annotations

import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Dict, List, Optional, Set

from agent.channel.delivery import capture_deliveries, delivered_inputs, observe_reply_inputs
from agent.memory.graph.curation import curation_window
from agent.mind.execution.completion import (
    _finish_round,
    _handle_interrupt,
    _handle_security_leak,
    _handle_summary_round,
)
from agent.mind.execution.messages import input_revised
from agent.mind.execution.model import _invoke_llm_round
from agent.mind.execution.reply_finalize import finish_think
from agent.mind.execution.responses import (
    _handle_length_recovery,
    resolve_tool_calls,
)
from agent.mind.execution.round_context import (
    attend_pending_conversations,
    confirm_round_context,
    prepare_round_context,
)
from agent.mind.execution.session import _prepare_think_context
from agent.mind.execution.state import ExecutionContext, RoundOutcome, RoundState, ThinkMode
from agent.mind.execution.text_round import _handle_text_only_round
from agent.mind.execution.tool_execution import _EarlyToolRunner
from agent.mind.execution.tool_round import _handle_tool_round
from agent.mind.execution.usage import _emit_context_usage
from agent.mind.execution.voice_shortcuts import run_shortcut_step
from agent.mind.recall.refresh import DialogueRecollection
from agent.skills.execution import skill_execution
from core.activity import ActivityHandle, activity_scope
from core.event_bus import (
    EVENT_THINKING_REPLY_ROUND,
    event_bus,
)
from core.log import log

if TYPE_CHECKING:
    from agent.messages import Everything
    from agent.mind.mind import Mind


async def think_loop(
        mind: Mind,
        mode: ThinkMode,
        tool_chain: List[Dict],
        execution_steps: List[str],
        start_time: float,
        safety_limit: int,
        collected_text: List[str],
        active_tools: List[Dict],
        anything: Optional[Everything] = None,
        base_messages: Optional[List[Dict]] = None,
        options: Optional[Dict] = None,
        *,
        adapter_key: str = "",
        push_watermark: int | None = None,
        blocked_tools: Optional[Set[str]] = None,
        completion: Optional[Dict] = None,
        reflect_tool_selectors: Optional[List[str]] = None,
        snapshot_tools: tuple[str, ...] | None = None,
        require_output: bool = False,
        activity: ActivityHandle | None = None,
        iteration_config_keys: tuple[str, ...] = ("max_tool_iterations",),
) -> None:
    """统一思维循环：对话和反思共享同一流程。

    通过 mode 参数区分行为：
    - REPLY：处理用户消息，通过工具发送回复，写入对话历史
    - REFLECT：收集内部文本到 collected_text；显式发送由工具权限控制

    base_messages 仅首轮获取，后续轮次复用缓存。
    工具集由调用方构建并传入，确保模式差异在入口处理。
    safety_limit 大于 0 时限制轮次，否则不设轮次上限。
    blocked_tools 为模式级禁用工具：schema 保留在数组中（跨调用前缀一致），
    执行侧拦截返回合成错误结果（可见性与权限分离）。
    reflect_tool_selectors 仅 REFLECT 模式使用：工具集版本变化重建
    active_tools 时按同一批选择器还原精简目录（与 mind.reflect 初始装配一致）。
    主循环只保留：中断检查 → LLM 调用 → 分发到阶段函数 → 终止条件判断。
    """
    ctx, state = await _prepare_think_context(
        mind, mode, tool_chain, execution_steps,
        collected_text, active_tools, anything, base_messages,
        options, adapter_key, blocked_tools, completion,
        reflect_tool_selectors=reflect_tool_selectors,
        snapshot_tools=snapshot_tools,
        require_output=require_output,
        turn_id=activity.turn_id if activity else "",
        push_watermark=push_watermark,
    )

    # 工具数组顺序由 ToolAssembly 跨回复追加式冻结（见 tool_assembly），
    # 会话内/回复间均字节稳定，无需在此再冻结。

    manager = nullcontext(activity) if activity is not None else activity_scope(
        ctx.turn_id, ctx.current_scope,
        label=anything.get_text_content() if anything is not None else "",
        kind="conversation" if mode == ThinkMode.REPLY else "reflection",
    )
    async with manager as activity:
        recollection = DialogueRecollection(mind.recollection, ctx.current_scope, ctx.base_messages)
        try:
            driver = getattr(mind, "driver", None)
            attention = (driver.conversation_attention(ctx.current_scope)
                         if not ctx.snapshot_only and driver is not None and hasattr(driver, "conversation_attention")
                         else nullcontext(False))
            with skill_execution(), curation_window(), capture_deliveries(
                ctx.current_scope, acknowledge=lambda scope, ids: mind.pfc.acknowledge_delivery(scope, ids),
            ), attention as ctx.attend_conversations:
                try:
                    await _run_think_rounds(ctx, state, safety_limit, start_time, recollection)
                finally:
                    if mode == ThinkMode.REPLY and ctx.completion is not None:
                        ctx.completion["delivered_inputs"] = delivered_inputs()
                        ctx.completion["delivery_status"] = state.delivery.status
        except Exception:
            state.completion_reason = "failed"
            raise
        finally:
            if mode == ThinkMode.REPLY:
                activity.through_message_id = max(activity.through_message_id, state.last_merged_id)
            if state.prepared is not None:
                await state.prepared.close()
            await recollection.close()
            activity.status = "cancelled" if state.interrupted else state.completion_reason
            if state.completion_reason == "budget_exhausted":
                activity.limit = {"kind": "iterations", "value": safety_limit,
                                  "config_keys": list(iteration_config_keys)}
            # 结束原因收口（调用方传入 completion 容器时写出）：
            # 中断 > 预算耗尽标记 > 默认完成
            if ctx.completion is not None:
                ctx.completion["reason"] = (
                    "interrupted" if state.interrupted else state.completion_reason
                )
                # 最终消息链（base + 工具链）随容器带出：SubAgent 据此持久化
                # transcript 供 follow_up 续跑。中断路径消息不完整，同样带出
                # （是否可续跑由 messages 是否存在决定，收束路径恒有值）。
                ctx.completion["messages"] = ctx.base_messages + ctx.tool_chain
                ctx.completion["tools"] = ctx.active_tools
                if ctx.operations is not None:
                    ctx.completion["operation_review"] = ctx.operations.review()


async def _run_think_rounds(
        ctx: ExecutionContext,
        state: RoundState,
        safety_limit: int,
        start_time: float,
        recollection: DialogueRecollection,
) -> None:
    """轮次主循环：中断检查 → LLM 调用 → 阶段分发 → 终止判断。"""
    from agent.mind.autonomous import MindPhase

    mind = ctx.mind
    anything = ctx.anything
    mode = ctx.mode
    execution_steps = ctx.execution_steps

    last_tools_version = mind.tool_assembly.catalog_revision(ctx.current_scope)

    while safety_limit <= 0 or state.iteration < safety_limit:
        # 中断检查点（协作式）：用户/守卫请求中断时安全收束
        if await _handle_interrupt(ctx, state):
            return

        # 目录变化时沿用入口的工具选择策略，固定目录不结转已失效的工具。
        cur_tools_version = mind.tool_assembly.catalog_revision(ctx.current_scope)
        if cur_tools_version != last_tools_version:
            last_tools_version = cur_tools_version
            if mode is ThinkMode.REFLECT:
                from agent.mind.tools.core import select_reflect_tools
                ctx.active_tools, _ = await select_reflect_tools(
                    mind.tool_assembly, adapter_key=ctx.adapter_key, scope=ctx.current_scope,
                    tool_tags=list(ctx.reflect_tool_selectors), snapshot_tools=ctx.snapshot_tools,
                    inherited_tools=ctx.active_tools,
                )
            else:
                ctx.active_tools = await mind.tool_assembly.get_active_tool_schemas(
                    ctx.adapter_key, scope=ctx.current_scope,
                )
            log(f"工具集版本变化，重建 active_tools: {len(ctx.active_tools)} 个", "DEBUG", tag="思维")

        await event_bus.emit(EVENT_THINKING_REPLY_ROUND, {
            "iteration": state.iteration,
            "safety_limit": safety_limit,
            "elapsed": time.time() - start_time,
            "steps_so_far": len(execution_steps),
            "mode": mode.value,
        })

        # 自主工作先获得一轮选择机会。模型调用期间才到达的新输入留给下一轮。
        waiting = (mind.pfc.next_direct_input()
                   if ctx.attend_conversations and mode == ThinkMode.REFLECT else None)
        llm_messages, require_tools = await prepare_round_context(
            ctx, state, safety_limit, start_time, recollection,
        )
        if await _handle_interrupt(ctx, state):
            return

        if state.completion_reason == "failed":
            await _finish_round(ctx, state)
            return
        shortcut = await run_shortcut_step(ctx, state, safety_limit)
        if shortcut is RoundOutcome.BREAK:
            return
        if shortcut is RoundOutcome.CONTINUE:
            continue
        mind.set_phase(MindPhase.LLM_CALLING)
        # 流中早执行：只读调用在流继续生成时提前分发，工具轮按 id 回收
        early_runner = _EarlyToolRunner(
            mind, anything, state.iteration,
            available_tool_names=state.available_tool_names,
            blocked_tools=ctx.blocked_tools, guardrail=ctx.guardrail,
        )
        if ctx.summary_only:
            early_runner.abandon()
        try:
            # 超时/上下文超限已在 _invoke_llm_round 内注入恢复提示或紧急压缩
            presenting = (mind.pfc.presenting_notifications(state.pending_providers)
                          if ctx.attend_conversations else nullcontext())
            with presenting:
                result = await _invoke_llm_round(
                    ctx, state, llm_messages, require_tools, early_runner=early_runner,
                )
            early_runner.abandon()
            if result is None:
                if state.completion_reason == "failed":
                    if not await _handle_interrupt(ctx, state):
                        await _finish_round(ctx, state)
                    return
                continue

            state.timeout_recovery_pending = False
            await confirm_round_context(ctx, state, recollection, llm_messages)

            if mode == ThinkMode.REPLY and ctx.completion is not None:
                from agent.mind.execution.messages import conversation_input_ids
                ids = conversation_input_ids(llm_messages)
                if anything and getattr(anything, "_reply_input_ids", None) and ctx.adapter_key == "webui":
                    ids &= anything._reply_input_ids
                from agent.memory.access import observe_inputs
                await observe_inputs(ctx.current_scope, ids)
                observe_reply_inputs(ids)
                ctx.completion.setdefault("observed_inputs", set()).update(ids)
            state.pending_start = None
            state.consecutive_overflow_compressions = 0
            state.record_usage(result.usage)
            await _emit_context_usage(
                ctx, state, result.reasoning_effort,
                route=getattr(result, "route", None),
                fallback=None if result.usage and result.usage.total_input_tokens > 0 else llm_messages,
            )

            # 工具批还须回收已经开始的读取，逐项配对已完成或未执行的回执。
            if await input_revised(ctx, state) and not result.tool_calls:
                ctx.execution_steps.append("本轮输入有变化，合并后重新判断")
                state.iteration += 1
                continue

            # max_output_tokens 截断恢复：长度截断时注入续写提示
            length = _handle_length_recovery(ctx, state, result)
            if length is RoundOutcome.BREAK:
                await _finish_round(ctx, state)
                return
            if length is RoundOutcome.CONTINUE:
                continue

            tool_calls = resolve_tool_calls(result)

            # 安全检测：AI 输出复述了会话令牌 → 注入纠正提示重试
            outcome = await _handle_security_leak(ctx, state, result, tool_calls)
            if outcome is RoundOutcome.BREAK:
                return
            if outcome is RoundOutcome.CONTINUE:
                continue

            if ctx.summary_only:
                outcome = await _handle_summary_round(ctx, state, result, tool_calls)
            elif not tool_calls:
                outcome = await _handle_text_only_round(ctx, state, result)
            else:
                if any(tc.name not in {"end_reply", "compress_context"} for tc in tool_calls):
                    from agent.mind.execution.prepared import PreparedSummary
                    PreparedSummary.start(ctx, state)
                outcome = await _handle_tool_round(
                    ctx, state, result, tool_calls, early_runner=early_runner,
                )
        finally:
            await early_runner.close()
        if ctx.attend_conversations and not state.interrupted:
            # 已收束的任务自然交回主循环，不在退出前再插入一次交接。
            await attend_pending_conversations(
                ctx, state, waiting=waiting if outcome is RoundOutcome.CONTINUE else None,
            )
            if await _handle_interrupt(ctx, state):
                return
        if outcome is RoundOutcome.BREAK:
            return

    # 达到安全上限：产出可能只是中途状态，标记结束原因供调用方决策
    state.completion_reason = "budget_exhausted"
    if ctx.completion is not None:
        ctx.completion.update(reason=state.completion_reason, delivery_status=state.delivery.status)
    log(f"达到安全上限 ({safety_limit} 轮)，强制结束", "WARNING", tag="思维")
    if mode == ThinkMode.REPLY and anything:
        await finish_think(mind, anything, execution_steps, safety_limit, ctx.tool_chain,
                           completion=ctx.completion, turn_id=ctx.turn_id)
