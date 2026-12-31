"""Mind 自主循环块：态势收集 → 元决策 → 分发执行 → 动态工具收尾。

按态势、决策、分发和收尾组织函数；内部步骤直接调用所属模块。

模型可见：定向来信和已指定会话的接力由原会话处理，其他待办由完整态势驱动决策。
Token：接力免去重复召回和元决策。定向来信使尚未派发的旧态势失效，不重放执行结果。
缓存：通知沿用会话历史尾部，调度状态不进入模型前缀。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Dict, List, Literal

from agent.heartbeat import (
    load_recent as _hb_load_recent,
)
from agent.heartbeat import (
    write_log as _hb_write,
)
from agent.llm.llm_client import LLMClient
from agent.mind.autonomous import (
    DECISION_TOOLS,
    Decision,
    DecisionType,
    MindPhase,
    PendingMessage,
    SituationContext,
    build_meta_decision_messages,
    parse_decisions_from_tool_calls,
)
from agent.mind.cross_channel import collect_channel_info
from agent.mind.decisions import execute_decision, normalize_target_scope
from agent.planning.situation import active_goal_lines
from agent.task.reflection import observed_reflection_time
from core.async_helper import wait_or_abort
from core.event_bus import (
    EVENT_THINKING_DECISION,
    EVENT_THINKING_SITUATION,
    event_bus,
)
from core.log import log

if TYPE_CHECKING:
    from agent.mind.mind import Mind


# 反思回执不回喂元决策，避免历史回执反复触发同类决策。
_DECISION_ECHO_PREFIXES = ("反思已登记", "反思完成", "反思登记被冷却拒绝")


def _strip_decision_echo(text: str) -> str:
    """剥离心跳日志中的反思域决策回执行行（保留维护议程类信息）。"""
    kept = [
        line for line in text.splitlines()
        if not line.lstrip("- ").startswith(_DECISION_ECHO_PREFIXES)
    ]
    return "\n".join(kept).strip()


def _snapshot(
    mind: "Mind", *, is_heartbeat: bool,
) -> tuple[SituationContext, Literal["direct", "resume", "decide"]]:
    """按会话选取一批工作。只给完整决策提供通用待办及其确认键。"""
    from agent.channel.reply_policy import get_reply_policy
    from agent.messages import parse_entity_scope

    direct: List[PendingMessage] = []
    resumes: List[PendingMessage] = []
    pending: List[PendingMessage] = []
    for scope, uid, group_id, preview in mind.pfc.peek_all_tasks():
        signal = mind.pfc.get_pending_signal(scope)
        adapter = mind.pfc.get_adapter_key(scope)
        message = PendingMessage(
            scope=scope, uid=uid, group_id=group_id, preview=preview, adapter_key=adapter,
            timestamp=signal.waiting_since_ns / 1e9 if signal and signal.waiting_since_ns else time.time(),
            to_me=signal.to_me if signal else False, kind=signal.kind if signal else "",
        )
        if signal and signal.inputs:
            addressed = signal.latest_addressed is not None
        else:
            addressed = parse_entity_scope(scope)[0] == "user" and (not signal or signal.kind in {"", "chat"})
        # 频道的直接回复策略适用于入站请求，不能把纯内部接力提升为用户来信。
        resume_only = signal is not None and signal.first_resume_ns > 0 and signal.latest_chat is None
        if addressed or (not resume_only and get_reply_policy(adapter).direct_reply):
            direct.append(message)
        elif signal and signal.first_resume_ns:
            resumes.append(message)
        else:
            pending.append(message)

    if direct:
        return SituationContext(pending_messages=direct, is_heartbeat=is_heartbeat), "direct"
    if resumes:
        return SituationContext(pending_messages=resumes, is_heartbeat=is_heartbeat), "resume"
    return SituationContext(
        pending_messages=pending, pending_tasks=mind.pfc.peek_general_tasks(),
        pending_profile_count=len(mind.pfc.pending_analysis), is_heartbeat=is_heartbeat,
    ), "decide"


def _replies(messages: List[PendingMessage]) -> List[Decision]:
    return [Decision(type=DecisionType.REPLY, target=pm.scope, priority=10) for pm in messages]


def _yield_to_input(mind: "Mind", end_payload: Dict[str, Any]) -> None:
    """旧态势还没有派发任何操作。保留全部队列，由原 worker 按新输入重新取快照。"""
    end_payload["reason"] = "direct_input"
    log("定向来信到达，未派发的决策让路，保留原待办", "DEBUG", tag="思维")
    mind.driver.request_cycle()


async def run_cycle(mind: "Mind", end_payload: Dict[str, Any], *, is_heartbeat: bool = False) -> None:
    """按同一份快照选取回复或准备自主决策。只有尚未执行的准备工作可以中止。"""
    situation, route = _snapshot(mind, is_heartbeat=is_heartbeat)
    if not situation.has_pending and not is_heartbeat:
        end_payload["reason"] = "no_pending"
        return

    if route == "direct":
        log(f"channel fast-path: {len(situation.pending_messages)} direct replies (no meta-decision)", tag="思维")
        await execute_decisions(mind, end_payload, situation, _replies(situation.pending_messages),
                                is_heartbeat=is_heartbeat)
        return

    with mind.pfc.watch_direct_input() as incoming:
        if route == "resume":
            log(f"接续 {len(situation.pending_messages)} 个已指定的会话，跳过元决策", "DEBUG", tag="思维")
            decisions = _replies(situation.pending_messages)
        else:
            mind.set_phase(MindPhase.DECIDING)
            planned, _ = await wait_or_abort(_prepare_decisions(mind, situation), incoming)
            # 结果和输入可在同一次事件循环就绪。旧结果尚未执行，优先使用最新输入。
            if incoming.is_set() or planned is None:
                _yield_to_input(mind, end_payload)
                return
            decisions = planned
        await execute_decisions(mind, end_payload, situation, decisions, is_heartbeat=is_heartbeat, incoming=incoming)


async def _prepare_decisions(mind: "Mind", situation: SituationContext) -> List[Decision]:
    """只读取态势与模型建议，不领取待办，不执行决策。"""
    situation.active_goals = await active_goal_lines()
    if (not situation.is_heartbeat and situation.pending_messages and not situation.pending_tasks
            and not situation.pending_profile_count and not situation.active_goals):
        return _replies(situation.pending_messages)

    await gather_situation(mind, situation)
    task_count = len(situation.pending_tasks)
    msg_count = len(situation.pending_messages)
    log(f"态势收集: {msg_count} 条消息, {task_count} 个任务", tag="思维")
    await event_bus.emit(EVENT_THINKING_SITUATION, {
        "message_count": msg_count,
        "task_count": task_count,
        "pending_messages": [
            {"scope": pm.scope, "preview": pm.preview[:80]}
            for pm in situation.pending_messages
        ],
        "active_goals": situation.active_goals[:5],
        "is_heartbeat": situation.is_heartbeat,
    })
    decisions = cover_pending_replies(mind, situation, await think_and_decide(mind, situation))
    log(f"决策结果: {', '.join(d.type.value for d in decisions)}", tag="思维")
    return decisions


def cover_pending_replies(mind: "Mind", situation: SituationContext, decisions: List[Decision]) -> List[Decision]:
    """规范化并去重 REPLY，只执行态势中的真实待办，补齐未覆盖会话。"""
    pending = {pm.scope for pm in situation.pending_messages}
    covered: set[str] = set()
    result: List[Decision] = []
    for decision in decisions:
        if decision.type != DecisionType.REPLY:
            result.append(decision)
            continue
        scope = normalize_target_scope(mind, decision.target or "")
        if scope not in pending or scope in covered:
            log(f"丢弃无效或重复 REPLY 决策: {decision.target}", "WARNING", tag="思维")
            continue
        covered.add(scope)
        result.append(replace(decision, target=scope))
    result.extend(Decision(type=DecisionType.REPLY, target=pm.scope, priority=10,
                           reason="待处理消息未被有效 REPLY 覆盖")
                  for pm in situation.pending_messages if pm.scope not in covered)
    return result


async def execute_decisions(
        mind: "Mind",
        end_payload: Dict[str, Any],
        situation: SituationContext,
        decisions: List[Decision],
        *,
        is_heartbeat: bool = False,
        incoming: asyncio.Event | None = None,
) -> None:
    """执行决策列表并完成周期收尾（供 fast-path 和主路径复用）。

    会话结束信息写入 end_payload，由 _autonomous_cycle 的 finally 统一发射，
    确保异常路径下会话也能按 id 关闭。
    """
    task_keys = {task.task_key for task in situation.pending_tasks}
    # 用户请求只由 REPLY 的工具循环执行：同一指令若再派生 TOOL_ACTION，
    # 会在另一条 reflect 工具循环中重复执行。心跳周期的自主维护仍可使用 TOOL_ACTION。
    if not is_heartbeat and situation.pending_messages:
        suppressed = [d for d in decisions if d.type == DecisionType.TOOL_ACTION]
        if suppressed:
            decisions = [d for d in decisions if d.type != DecisionType.TOOL_ACTION]
            # 决策与通用待办没有逐项对应关系，不能确认被抑制行动的待办已完成。
            task_keys.clear()
            log(f"用户消息周期抑制 {len(suppressed)} 个 TOOL_ACTION 决策"
                "（由 REPLY 工具循环统一执行）", tag="思维")

    await event_bus.emit(EVENT_THINKING_DECISION, {
        "decisions": [
            {"type": d.type.value, "target": d.target, "reason": d.reason, "priority": d.priority}
            for d in decisions
        ],
    })
    if incoming is not None and incoming.is_set():
        _yield_to_input(mind, end_payload)
        return

    sorted_decisions = sorted(decisions, key=lambda d: d.priority, reverse=True)
    if mind._reflecting:
        sorted_decisions = [d for d in sorted_decisions if d.type != DecisionType.REFLECT]

    # 同批多个 REFLECT 共享一个行动，关闭冷却也不重复执行。
    reflection_seen = False
    unique_decisions: List[Decision] = []
    for decision in sorted_decisions:
        if decision.type == DecisionType.REFLECT:
            if reflection_seen:
                continue
            reflection_seen = True
        unique_decisions.append(decision)
    sorted_decisions = unique_decisions

    executed: List[tuple[Decision, bool]] = []
    yielded: List[Decision] = []
    for index, decision in enumerate(sorted_decisions):
        if (index and decision.type == DecisionType.REPLY and decision.target
                and not mind.pfc.has_pending_scope(decision.target)):
            # 前一项可能已经通过 switch_session 或跨会话投递处理该来信。
            continue
        ok = await execute_safely(mind, decision)
        executed.append((decision, ok))
        # 通用待办按整批结算。普通周期只让出仍由队列持有的回复，避免遗失已选定的其他行动。
        if not task_keys and (
            (is_heartbeat and (not mind.pfc.pending_user.is_empty() or not mind.pfc.pending_group.is_empty()))
            or (incoming is not None and incoming.is_set() and mind.pfc.has_pending_direct_input()
                and all(d.type == DecisionType.REPLY for d in sorted_decisions[index + 1:]))
        ):
            yielded = sorted_decisions[index + 1:]
            if yielded:
                log(f"用户消息到达，{len(yielded)} 个未执行决策延后到后续周期", tag="思维")
            mind.driver.request_cycle()
            break

    progressed = any(ok and decision.type != DecisionType.IDLE for decision, ok in executed)
    if progressed:
        # 有实质进展（决策执行成功）：重置自动续轮退避
        mind._auto_cycle_retry = 0

    if task_keys and executed and not yielded and all(ok for _, ok in executed):
        mind.pfc.acknowledge_general_tasks(task_keys)

    exec_results: List[str] = [
        f"{decision.type.value} {'成功' if ok else '失败'}"
        for decision, ok in executed
    ]
    exec_results.extend(f"{decision.type.value} 用户让路" for decision in yielded)
    if is_heartbeat or decisions:
        _hb_write(
            task_names=[d.type.value for d, _ in executed] + [d.type.value for d in yielded],
            exec_results=exec_results,
            pending_messages=len(situation.pending_messages),
            active_goals=len(situation.active_goals),
        )

    mind.tool_assembly.clear_when_idle(mind._active_scopes, mind._reply_idle_event)

    end_payload.update({
        "decisions_executed": [decision.type.value for decision, ok in executed if ok],
        "decisions_failed": [decision.type.value for decision, ok in executed if not ok],
        "decisions_deferred": [decision.type.value for decision in yielded],
    })

    if mind.pfc.has_pending_tasks():
        mind._schedule_next_cycle("自主循环结束后仍有待处理任务", backoff=not progressed)


async def execute_safely(mind: "Mind", decision: Decision) -> bool:
    """返回实际执行结果；失败记录到日志和周期结果，不派生可再次执行的错误任务。"""
    try:
        return await execute_decision(mind, decision)
    except Exception as exc:
        log(f"决策执行异常 [{decision.type.value}]: {exc}", "WARNING", tag="思维")
        return False


async def gather_situation(mind: "Mind", situation: SituationContext) -> None:
    """仅在需要元决策时补充证据，保留最初的待办快照。"""
    from agent.channel.outbound_guard import render_outbound_facts

    if mind.memory_store:
        recent = await mind.memory_store.list_recent(limit=5)
        situation.recent_memories = [e.content[:100] for e in recent]
    situation.connected_channels = collect_channel_info(mind)
    if situation.is_heartbeat:
        situation.heartbeat_log = _strip_decision_echo(_hb_load_recent(3) or "")
    situation.outbound_facts = render_outbound_facts("_global")
    situation.last_reflect_time = await observed_reflection_time()
    situation.current_time = time.time()


async def think_and_decide(mind: "Mind", situation: SituationContext) -> List[Decision]:
    """让 AI 根据态势做元决策，通过 Tool Calling 返回决策列表。"""
    memory_ctx: List[Dict] = []
    if mind.retriever:
        if situation.pending_messages:
            first_pm = situation.pending_messages[0]
            memory_ctx = await mind.retriever.recall(
                [{"role": "user", "content": first_pm.preview}],
                top_k=5, entity_scope=first_pm.scope,
            )
        elif situation.is_heartbeat:
            query_parts: list[str] = []
            for mem in situation.recent_memories[:3]:
                query_parts.append(mem)
            for goal in situation.active_goals[:3]:
                query_parts.append(goal)
            if query_parts:
                query = " ".join(query_parts)
                memory_ctx = await mind.retriever.recall(
                    [{"role": "user", "content": query}],
                    top_k=3,
                )

    messages = build_meta_decision_messages(
        mind.char.get_personality_msg(), situation, memory_ctx,
    )
    try:
        mc = mind.config
        tc = {"type": "function", "function": {"name": "decide"}}
        models = mind.models
        if models.llm_manager:
            from agent.mind.model_route import execution_client
            selected = execution_client(models, purpose="meta_decision")
            primary = selected if isinstance(selected, LLMClient) else None
            result = await models.llm_manager.chat_with_fallback(
                messages,
                tools=DECISION_TOOLS,
                tool_choice=tc,
                client=primary,
                purpose="meta_decision",
                max_retries=mc.llm_max_retries,
                timeout=mc.llm_timeout,
            )
        else:
            result = await models.llm.chat(
                messages,
                tools=DECISION_TOOLS, tool_choice=tc,
            )
        if mc.log_ai_output:
            tc_preview = ", ".join(t.name for t in result.tool_calls) if result.tool_calls else "?"
            log(f"元决策结果: tool_calls=[{tc_preview}] content={result.content[:100] if result.content else ''}",
                tag="思维")
        return parse_decisions_from_tool_calls(result.tool_calls, situation)
    except Exception as exc:
        log(f"元决策 LLM 调用失败（含重试和回退），使用兜底决策: {exc}", "WARNING", tag="思维")
        return fallback_decisions(situation)


def fallback_decisions(situation: SituationContext) -> List[Decision]:
    """元决策失败时的兜底：为每条待处理消息生成 REPLY 决策。"""
    return _replies(situation.pending_messages) or [Decision(type=DecisionType.IDLE)]
