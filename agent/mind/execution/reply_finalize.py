"""思维循环的收尾块：结束处理、执行摘要与状态清理。

回复入口位于 reply.py，循环位于 loop.py；本模块负责终态记录、执行摘要与完成事件。

模型可见：异常终止以系统记录写入原会话，附已有工具账本，明确禁止自动重放。
Token：仅失败时增加一条有界记录；缓存：写会话尾部，不触碰稳定前缀。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Optional

from agent.llm.scope_usage import current_stats
from agent.messages.execution_summary import EXECUTION_HEADER, compact_summary_for_history
from agent.mind.execution.operation_preview import ExecutionReport, build_execution_report
from agent.storage.work_history import WorkReceipt
from core.event_bus import EVENT_AFTER_REPLY, event_bus
from core.log import log
from core.tool_results import redact_tool_messages

if TYPE_CHECKING:
    from agent.messages import Everything
    from agent.mind.mind import Mind


def _settled_inputs(mind: Mind, anything: Everything, completion: dict | None) -> frozenset[int]:
    """正常收尾确认已展示的输入。明确停止还覆盖准备中的来信，关停留待下次核验。"""
    if not completion:
        return frozenset()
    reason = completion.get("reason")
    observed = frozenset[int](completion.get("observed_inputs", ()))
    if reason == "completed":
        return observed
    if reason == "interrupted" and not getattr(getattr(mind, "interrupts", None), "closing", False):
        return observed | getattr(anything, "_reply_input_ids", frozenset())
    return frozenset()


async def finish_think(
        mind: Mind,
        anything: Everything,
        execution_steps: List[str],
        iterations: int,
        tool_chain: Optional[List[Dict]] = None,
        completion: Optional[Dict] = None,
        *,
        turn_id: str = "",
        tool_order: tuple[str, ...] = (),
) -> None:
    """思维循环结束处理：工具摘要入库 + 经 EVENT_AFTER_REPLY 交给技能评审。

    completion 为本次回复的容器（已由 think_loop 写入完整消息链），透传给
    complete_reply 供 EVENT_AFTER_REPLY 附带 messages 快照。

    turn_id 为本次思维会话标识（与增量事件同源）：EVENT_AFTER_REPLY 携带它，
    实时语音引擎据此归因结算（旧轮迟到的完成事件不再误杀新一轮语音流）。
    """
    report = build_execution_report(tool_chain, execution_steps)
    execution_summary = report.summary
    scope = getattr(anything, "entity_scope", "")
    from agent.channel.delivery import delivered_inputs, waiting_inputs

    input_ids = _settled_inputs(mind, anything, completion) - waiting_inputs()
    sent = delivered_inputs()
    interrupted = bool(completion and completion.get("reason") == "interrupted")
    if execution_summary.startswith(EXECUTION_HEADER):
        await mind.conversation_data.append_context(
            anything,
            compact_summary_for_history(execution_summary), role="system",
            work=WorkReceipt(
                scope, execution_summary, iterations, input_ids=input_ids,
                interrupted=interrupted, turn_id=turn_id, delivered=sent,
            ) if scope else None,
        )
    elif scope and input_ids:
        await mind.conversation_data.router.sqlite.acknowledge_inputs(
            scope, input_ids, turn_id=turn_id, delivered=sent, interrupted=interrupted,
        )

    if completion is not None:
        completion["settled_inputs"] = input_ids
    await complete_reply(
        mind, anything, "", iterations,
        error=bool(completion and completion.get("reason") == "failed"),
        report=report,
        completion=completion,
        turn_id=turn_id, tool_order=tool_order,
    )


async def fail_reply(
        mind: Mind, anything: Everything, exc: Exception, *, completion: Optional[Dict] = None,
) -> None:
    """记录失败和已有操作事实并发出终态，不投递替代回复或重放请求。

    落库异常不阻止终态事件，仍向上抛出，由回复所有者保留检查点与工具账本。
    """
    from agent.mind.execution.reply_journal import build_reply_journal

    detail = f"{type(exc).__name__}: {exc}"
    log(f"回复失败 [{anything.entity_scope}]: {detail}", "ERROR", tag="思维")
    if completion is not None:
        completion["reason"] = "failed"
    journal = build_reply_journal(mind, anything.entity_scope)
    record = (
        f"[本轮执行失败] {detail[:500]}\n"
        "本轮已终止，不自动重试或重放请求；本记录未投递给用户。"
        "已有操作以工具结果和投递记录为准，不得因本轮失败重复执行。"
    )
    try:
        facts = await journal.render() if journal is not None else ""
        if facts:
            record += "\n" + facts
        await mind.conversation_data.append_context(anything, record, role="system",
                                                    work=WorkReceipt(anything.entity_scope, record, interrupted=True))
    finally:
        await complete_reply(mind, anything, detail, 0, error=True,
                             report=ExecutionReport(record, []), completion=completion,
                             turn_id=(completion or {}).get("turn_id", ""))


async def complete_reply(
        mind: Mind,
        anything: Everything,
        content: str,
        iterations: int,
        *,
        error: bool = False,
        report: ExecutionReport | None = None,
        completion: Optional[Dict] = None,
        turn_id: str = "",
        tool_order: tuple[str, ...] = (),
) -> None:
    """清理回复状态并发出完成事件。

    AI 的最终输出已由输出工具（send_message 等）以
    assistant 角色写入对话历史，此处不再重复记录。

    EVENT_AFTER_REPLY.execution_summary 是 SkillReviewer 的唯一评审材料来源。

    completion 非 None 且已写入完整消息链时，EVENT_AFTER_REPLY 附带 messages
    快照（base + tool_chain），供 hooks_llm 钩子面以 transcript 档位消费；
    快照为逐条浅拷贝的冻结副本，不随主对话后续 mutate 变化。

    turn_id 与增量事件同源（本次思维会话标识）：订阅方据此把完成事件与
    自己采纳的增量对齐（实时语音的结算归因）；空串 = 无法归因。
    """
    from agent.mind.autonomous import MindPhase

    mind.set_phase(MindPhase.REPLYING)
    content = (content or "").strip()
    execution_summary = report.summary if report else ""

    _scope = getattr(anything, "entity_scope", "")
    try:
        if _scope and (stats := current_stats()) is not None:
            await stats.finish_turn(_scope)
    except Exception as exc:
        log(f"回复用量统计失败: {exc}", "DEBUG", tag="统计")

    # 用户 hook（reply_end）：fire 型事件（记录/通知类脚本挂点）。空配置零开销
    from agent.hooks import hooks_active, run_event_hooks
    if hooks_active("reply_end"):
        try:
            await run_event_hooks(
                "reply_end", scope=_scope,
                iterations=iterations, error=error,
                summary=execution_summary[:400],
            )
        except Exception as exc:
            log(f"回复结束钩子失败: {exc}", "DEBUG", tag="思维")

    # 回复上下文快照：completion 已写入完整消息链时带出（冻结副本），
    # 供 hooks_llm 钩子面以 transcript 档位并行消费；error / 缺失为空列表。
    reply_messages: List[Dict] = []
    if not error and completion:
        raw_messages = completion.get("messages")
        if isinstance(raw_messages, list):
            reply_messages = redact_tool_messages([m for m in raw_messages if isinstance(m, dict)])

    await event_bus.emit(EVENT_AFTER_REPLY, {
        "scope": _scope,
        "message_id": getattr(anything, "_trace_message_id", "") or getattr(anything, "adapter_message_id", ""),
        "content": content[:100] if content else "",
        "iterations": iterations,
        "error": error,
        "delivery_status": (completion or {}).get("delivery_status", "pending"),
        "reason": "failed" if error else (completion or {}).get("reason", "completed"),
        "execution_summary": execution_summary,
        "executed_tools": report.facts if report else [],
        "messages": reply_messages,
        "tools": (completion or {}).get("tools"),
        **({"tool_order": tool_order} if tool_order else {}),
        "turn_id": turn_id,
    })
