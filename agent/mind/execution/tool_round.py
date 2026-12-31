"""工具调用轮次的结果处理、投递与恢复决策。"""


from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, List, Optional

from agent.channel.delivery import delivery_count, delivery_tags, is_delivery_tool
from agent.mind.execution.completion import _finish_round, _handle_interrupt
from agent.mind.execution.messages import input_revised, merge_after_messages
from agent.mind.execution.responses import (
    _END_REPLY_TEXT_RE,
    _reply_tool_results,
    _round_failures,
    _strip_think_blocks,
    should_end_reply,
)
from agent.mind.execution.state import ExecutionContext, RoundOutcome, RoundState, ThinkMode
from agent.mind.execution.tool_execution import ToolCallBatch, _EarlyToolRunner, execute_tool_calls
from agent.mind.silence import should_suppress
from agent.mind.tools.core import END_REPLY_TOOL_NAME
from core.async_helper import wait_or_abort
from core.log import log

if TYPE_CHECKING:
    from agent.llm import ChatResult, ToolCall
    from agent.mind.execution.tool_execution import DispatchGuard


_PROMPT_TOOL_ERROR_ESCALATION = (
    "[工具恢复] 工具调用已连续两轮返回错误。下一步应获取能纠正原因的新证据："
    "先阅读回执中的 cause/hint 与实际输出；路径问题从已确认存在的目录列举或搜索，"
    "未知工具先查工具目录，参数问题先核对 schema。"
    "不要仅换一个猜测值继续尝试，也不要把搜索无匹配当作系统故障。"
    "如已无法取得新证据，向用户说明具体阻碍后结束本轮。"
)


async def _handle_tool_round(
        ctx: ExecutionContext,
        state: RoundState,
        result: ChatResult,
        tool_calls: List[ToolCall],
        *,
        early_runner: Optional["_EarlyToolRunner"] = None,
        dispatch_guard: DispatchGuard | None = None,
) -> RoundOutcome:
    """工具执行轮：执行工具批次、全错升级与 end_reply 结束拦截。"""
    from agent.mind.autonomous import MindPhase

    mind = ctx.mind
    tool_chain = ctx.tool_chain
    execution_steps = ctx.execution_steps
    guardrail = ctx.guardrail

    mind.set_phase(MindPhase.TOOL_EXECUTING)
    state.consecutive_empty_calls = 0
    state.reflect_text_rounds = 0
    # 反思产出语义：模型发起工作工具调用即说明此前的纯文本是中间独白而非
    # 最终结论——从产出中移除（过程留痕进 execution_steps），产出只保留
    # 收束前最后一个未被工具调用打断的连续文本段。
    # end_reply 是收束信号而非工作工具：纯 end_reply 批次不构成"打断"，
    # 已收集的连续文本段即最终结论，必须保留（同批正文在下方收束处理纳入）
    called = {tc.name for tc in tool_calls}
    sends = any(is_delivery_tool(name) for name in called)
    batch = ToolCallBatch.from_calls(tool_calls)
    tool_calls = batch.calls
    pure_end_reply = called == {END_REPLY_TOOL_NAME} and not batch.conflicts
    if ctx.mode == ThinkMode.REFLECT and ctx.collected_text and not pure_end_reply:
        dropped_chars = sum(len(s) for s in ctx.collected_text)
        execution_steps.append(
            f"→ 第{state.iteration + 1}轮: 中间独白 {dropped_chars} 字归档为过程"
            "（产出以最终总结段为准）"
        )
        ctx.collected_text.clear()
    available_calls = [tc for tc in tool_calls if tc.name in state.available_tool_names and tc.id not in batch.conflicts]
    text = _strip_think_blocks(result.content or "").strip()
    from agent.mind.execution.reply_delivery import deliver_reply, observe_send_results, publish_delivery
    delivery_task = None
    sent_before = delivery_count()
    if (ctx.mode == ThinkMode.REPLY and not state.input_revised and text and not should_suppress(text)
            and not _END_REPLY_TEXT_RE.match(text) and not sends and END_REPLY_TOOL_NAME not in called):
        state.delivery.resume_work()
        delivery_task = asyncio.create_task(wait_or_abort(deliver_reply(
            ctx, state, text, interim=True, messages=ctx.base_messages + tool_chain,
        ), ctx.abort_event))
    batch_start = len(tool_chain)
    try:
        partial_abort, successful_calls = await execute_tool_calls(
            mind, tool_chain, result, batch, state.iteration, ctx.anything,
            guardrail=guardrail, pipeline=ctx.pipeline, blocked_tools=ctx.blocked_tools,
            available_tool_names=state.available_tool_names, scope=ctx.current_scope,
            abort_event=ctx.abort_event, early=early_runner, journal=ctx.journal, operations=ctx.operations,
            base_messages=ctx.base_messages, message_revision=state.message_revision,
            switch_pending=(lambda: mind.driver.has_session_attention(ctx.current_scope)) if ctx.attend_conversations else None,
            input_revised=(lambda: input_revised(ctx, state)) if ctx.mode == ThinkMode.REPLY else None,
            dispatch_guard=dispatch_guard,
        )
        # 最新一批还没提交给模型，压缩历史时保留调用与回执的完整配对。
        state.pending_start = batch_start
        if delivery_task is not None:
            receipt, aborted = await delivery_task
            await publish_delivery(ctx, state, receipt)
            if aborted:
                state.interrupted = True
                state.completion_reason = "interrupted"
    finally:
        if delivery_task is not None:
            if not delivery_task.done():
                delivery_task.cancel()
            await asyncio.gather(delivery_task, return_exceptions=True)
    if partial_abort:
        state.partial_tool_abort = True
    if delivery_count() > sent_before:
        state.delivery.observe("sent")
    observe_send_results(ctx, state, available_calls)
    if await _handle_interrupt(ctx, state):
        return RoundOutcome.BREAK
    if state.interrupted:
        return await _finish_round(ctx, state)

    if await input_revised(ctx, state):
        execution_steps.append("本轮输入有变化，保留工具回执并合并新原话")
        state.iteration += 1
        return RoundOutcome.CONTINUE

    # 记录目标工具使用（goal nag 提醒的计数依据）
    try:
        from agent.planning.nag import note_tools_used
        note_tools_used(ctx.current_scope, [tc.name for tc in available_calls])
    except Exception:
        pass

    failures = _round_failures(tool_chain, tool_calls)
    detail = "; ".join(failures.briefs)
    if failures.all_failed:
        state.consecutive_tool_errors += 1
        log(
            f"本轮工具调用全部失败 (轮次 {state.iteration + 1}, "
            f"连续 {state.consecutive_tool_errors} 轮): {detail}",
            "DEBUG" if failures.reported else "WARNING", tag="思维",
        )
    else:
        state.consecutive_tool_errors = 0

    for tc in available_calls:
        mind.tool_assembly.record_tool_use(tc.name)

    tool_names = ", ".join(tc.name for tc in tool_calls)
    outcome = "；失败：" + detail if detail else "；结果见对应工具回执"
    execution_steps.append(f"→ 第{state.iteration + 1}轮: 调用工具 [{tool_names}]{outcome}")

    if ctx.mode == ThinkMode.REPLY:
        from agent.channel.reply_policy import get_reply_policy

        handoff = get_reply_policy(ctx.adapter_key).handoff_to_events
        if handoff is not None and handoff(_reply_tool_results(tool_chain)):
            state.delivery.blocked = True
            handoff_note = delivery_tags("event", "pending", ctx.current_scope) + "任务已受理，交给频道终态事件汇报"
            tool_chain.append({"role": "system", "content": handoff_note,
                               "_source": {"origin": "delivery_handoff"}})
            execution_steps.append("→ " + handoff_note)
            return await _finish_round(ctx, state)

    end_requested = should_end_reply(successful_calls)
    if (guardrail.halt_decision is not None or state.consecutive_tool_errors >= 3) and not end_requested:
        from agent.context.observation import emit_context_update
        from agent.mind.execution.tool_recovery import assess_tool_recovery

        trigger = (guardrail.halt_decision.message if guardrail.halt_decision is not None
                   else f"连续 {state.consecutive_tool_errors} 轮工具调用全部失败")
        decision, _ = await wait_or_abort(
            assess_tool_recovery(ctx.current_scope, ctx.base_messages + tool_chain, trigger), ctx.abort_event,
        )
        if decision is None:
            state.interrupted = True
            state.completion_reason = "interrupted"
            return await _finish_round(ctx, state)
        message = {"role": "system", "content": trigger + "。" + decision.reason,
                   "_source": {"origin": "tool_recovery"}}
        tool_chain.append(message)
        execution_steps.append(f"→ 第{state.iteration + 1}轮: {decision.reason}")
        await emit_context_update([message], origin="recovery", scope=ctx.current_scope, iteration=state.iteration + 1)
        if not decision.proceed:
            state.completion_reason = "failed"
            log(decision.reason, "WARNING", tag="守卫")
            return await _finish_round(ctx, state)
        guardrail.resume_after_halt()
        state.consecutive_tool_errors = 0

    # 连续错误达到阈值时注入警告
    if state.consecutive_tool_errors >= 2:
        tool_chain.append({
            "role": "system",
            "content": _PROMPT_TOOL_ERROR_ESCALATION,
            "_source": {"origin": "tool_recovery"},
        })

    if end_requested:
        if sends:
            from agent.mind.execution.reply_delivery import batch_deliveries_confirmed

            if batch.conflicts or not batch_deliveries_confirmed(ctx, tool_calls):
                tool_chain.append({"role": "system", "content": (
                    "[系统] 本批发送尚未全部确认成功，未接受同批 end_reply。"
                    "请依据每条真实回执处理失败；状态未知时先核对目标会话，避免重复发送。"
                    "如确认无法继续，可单独 end_reply 记录原因。"), "_source": {"origin": "delivery_guard"}})
                state.iteration += 1
                return RoundOutcome.CONTINUE
        # 收束边界：子代理本要结束时收到的追加指示（after 档）优先于收束——
        # 注入续跑而非随收束清箱丢弃（对齐 pi followUp 档：仅在即将停止时投递）
        if merge_after_messages(ctx, state):
            state.reflect_text_rounds = 0
            state.iteration += 1
            return RoundOutcome.CONTINUE
        # end_reply 即收束信号：回复走 send_message；纯收束批次的同批正文仅在本轮
        # 零送达时经 Jev 兜底（见下），其余不投递（结束备注写 reason 仅内部日志）；
        # REFLECT 下收束信号不是工作工具，同批文本即最终连续文本段，纳入产出
        end_text = _strip_think_blocks(result.content or "").strip()
        if ctx.mode == ThinkMode.REFLECT and ctx.require_output and not end_text and not ctx.collected_text:
            ctx.summary_only = True
            tool_chain.append({
                "role": "system",
                "content": (
                    "你已请求结束，但尚未提交最终总结。下一轮只根据已有工具结果补交总结，"
                    "有输出契约则提交对应 JSON。所有工具调用均已禁用，不能继续或重做操作；"
                    "未验证的事项如实标为未确认，不得推测成功。直接输出总结正文，不能只调用 end_reply。"
                ),
                "_source": {"origin": "output_recovery"},
            })
            execution_steps.append(f"→ 第{state.iteration + 1}轮: 缺少最终总结，补交一轮（禁用操作）")
            state.iteration += 1
            return RoundOutcome.CONTINUE
        if ctx.mode == ThinkMode.REPLY:
            if (pure_end_reply and end_text and ctx.anything is not None
                    and not should_suppress(end_text) and not _END_REPLY_TEXT_RE.match(end_text)
                    and not state.delivery.sent and state.delivery.status == "pending"):
                # 收束正文沿用统一审核和回执处理，失败或未知不能记为完成。
                receipt, aborted = await wait_or_abort(deliver_reply(
                    ctx, state, end_text, interim=False,
                    messages=ctx.base_messages + tool_chain,
                ), ctx.abort_event)
                await publish_delivery(ctx, state, receipt)
                if not aborted and await input_revised(ctx, state):
                    state.iteration += 1
                    return RoundOutcome.CONTINUE
                if aborted:
                    state.interrupted = True
                    state.completion_reason = "interrupted"
                    return await _finish_round(ctx, state)
            else:
                execution_steps.append(f"→ 第{state.iteration + 1}轮: end_reply 请求静默收束，过程正文不投递")
        elif end_text:
            ctx.collected_text.append(end_text)
        log(f"AI 请求结束{ctx.mode_label} (轮次 {state.iteration + 1})", tag="思维")
        # Plan 收敛由 finish_think 统一处理（所有正常结束路径的必经之地）
        return await _finish_round(ctx, state, explicit_end=True)

    state.iteration += 1
    return RoundOutcome.CONTINUE
