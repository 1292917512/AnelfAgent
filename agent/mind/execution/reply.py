"""对话执行入口：会话隔离、上下文准备、中断与回复收尾。

模型看到：动态执行时间从本轮准备开始，包含 Jev 判断和召回。会话档位在首次请求前生效。
Token 影响：仅使用所选思考预算，不为启动或恢复增加模型调用。
缓存影响：会话所有权和检查点只存在运行态，不修改稳定前缀。
"""


from __future__ import annotations

import time
import uuid
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional

from agent.memory.access import memory_boundary, observe_inputs
from agent.mind.autonomous import MindPhase
from agent.mind.execution.loop import think_loop
from agent.mind.execution.media_pipeline import prepare_inbound_media
from agent.mind.execution.messages import (
    _consume_pending_for_scope,
    claim_reply_inputs,
    conversation_input_ids,
    push_sequence,
    snapshot_watermark,
)
from agent.mind.execution.reply_finalize import fail_reply, finish_think
from agent.mind.execution.reply_journal import clear_settled_reply
from agent.mind.execution.state import ThinkMode
from agent.mind.model_route import reply_model
from agent.mind.recall import coordinator
from agent.mind.think_session import think_session
from core.activity import activity_scope, mark_turn
from core.async_helper import wait_or_abort
from core.event_bus import (
    EVENT_BEFORE_REPLY,
    event_bus,
)
from core.log import log

if TYPE_CHECKING:
    from agent.llm import ImageContent
    from agent.messages import Everything
    from agent.mind.mind import Mind


async def run_owned_reply(mind: Mind, anything: Everything, *, phase: Literal["reply", "proactive"]) -> bool:
    """持有目标会话直至终态清理完成，取消时释放所有权并保留未完成的恢复依据。"""
    scope, adapter = anything.entity_scope, anything.adapter_key
    if scope in mind._active_scopes:
        return False
    # 先登记时间，确保启动期间的停止请求不会被当作旧请求清除。
    mind._reply_activated_at[scope] = time.time()
    mind._active_scopes.add(scope)
    mind._reply_idle_event.clear()
    try:
        with (
            memory_boundary(scope),
            reply_model(mind.models, scope, anything.reply_reasoning) as client,
            mind.reply_reasoning.turn(scope, client, anything.reply_reasoning),
        ):
            await observe_inputs(scope, getattr(anything, "_reply_input_ids", frozenset()))
            try:
                await mind.conversation_data.router.sqlite.record_reply_checkpoint(
                    scope, adapter_key=adapter, phase=phase,
                )
                registered = True
            except Exception as exc:
                registered = False
                log(f"回复检查点登记失败 [{phase}] ({scope}): {exc}", "DEBUG", tag="思维")
            if phase == "reply":
                mind.set_phase(MindPhase.RECALLING)
            ok = await mind.reply(anything, adapter_key=adapter)
            if registered:
                await clear_settled_reply(mind, scope)
            return ok
    finally:
        mind._active_scopes.discard(scope)
        mind._reply_activated_at.pop(scope, None)
        if not mind._active_scopes:
            mind._reply_idle_event.set()
        mind._reset_phase_if_idle()


async def reply_entry(
        mind: "Mind",
        anything: "Everything",
        images: Optional[List["ImageContent"]] = None,
        *,
        adapter_key: str = "",
        completion: Optional[Dict[str, Any]] = None,
) -> bool:
    """执行回复，异常通过完成事件和过程状态反馈。

    completion 非 None 时由 think_loop 在结束处写入结束原因与完整消息链
    （回复上下文快照），供事件层把 transcript 带出给钩子面消费。
    """
    if completion is None:
        completion = {}
    scope = anything.entity_scope
    initial_ids: frozenset[int] = getattr(anything, "_reply_input_ids", frozenset())
    sessions = mind.conversation_data.router.sqlite.sessions if adapter_key == "webui" and initial_ids else None
    try:
        await event_bus.emit(EVENT_BEFORE_REPLY, {"phase": "llm_calling"})
        from agent.mind.execution.reply_journal import build_reply_journal
        journal = build_reply_journal(mind, anything.entity_scope)
        if journal is not None:
            previous = await journal.render()
            if previous:
                await mind.conversation_data.append_context(
                    anything, "[前次执行遗留记录] 以下操作不可因前次失败而自动重做，请先核对结果。\n" + previous,
                    role="system",
                )
                await journal.clear()
        await reply_loop(mind, anything, images or [], adapter_key=adapter_key,
                         completion=completion)
    except Exception as exc:
        await fail_reply(mind, anything, exc, completion=completion)
    finally:
        if initial_ids or completion.get("observed_inputs"):
            observed = frozenset(completion.get("observed_inputs", ()))
            covered = getattr(anything, "_reply_input_ids", initial_ids) | observed
            covered -= frozenset(completion.get("settled_inputs", ()))
            delivered = covered & frozenset(completion.get("delivered_inputs", ()))
            turn_id = str(completion.get("turn_id", ""))
            # 正常结算在原消息事务内完成。未确认的来信仍可恢复。
            try:
                if delivered:
                    await mind.conversation_data.router.sqlite.acknowledge_inputs(
                        scope, delivered, turn_id=turn_id, delivered=delivered,
                    )
                if sessions is not None:
                    await sessions.progress(scope, covered - delivered, turn_id, "unknown")
            except Exception as exc:
                log(f"更新会话回执失败: {exc}", "WARNING")
    return completion.get("reason") == "completed"


async def reply_loop(
        mind: "Mind",
        anything: "Everything",
        images: Optional[List["ImageContent"]] = None,
        *,
        adapter_key: str = "",
        completion: Optional[Dict[str, Any]] = None,
) -> None:
    """多轮对话循环入口：处理图片，进入统一思维循环。"""
    mc = mind.config
    scope = anything.entity_scope if anything else ""
    from agent.messages import parse_entity_scope
    adapter_key = parse_entity_scope(scope)[1] or adapter_key
    from agent.channel.feedback import reply_feedback
    from agent.channel.reply_policy import get_reply_policy
    from agent.memory.recall_policy import recall_turn
    from core.tool_context import tool_request

    channel_policy = get_reply_policy(adapter_key)
    turn_id = uuid.uuid4().hex[:8]
    interrupts = getattr(mind, "interrupts", None)
    # 绑定本轮信号前清理旧请求，保留回复启动窗口内收到的停止。
    if scope and interrupts is not None:
        interrupts.clear_before(scope, getattr(mind, "_reply_activated_at", {}).get(scope, 0))
    preference = getattr(anything, "reply_reasoning", None)
    with reply_model(mind.models, scope, preference) as client, mind.reply_reasoning.turn(
        scope, client, preference,
    ) as effort, think_session(mind.tool_assembly, scope), tool_request(
        scope, str(getattr(anything, "uid", "") or ""),
        message_id=str(getattr(anything, "_trace_message_id", "") or getattr(anything, "adapter_message_id", "") or ""),
    ) as request, interrupts.execution(turn_id, scope) if interrupts is not None else nullcontext():
        label = anything.get_text_content() or anything._trace_input_preview
        async with activity_scope(
            turn_id, scope, label=label, kind="conversation", can_stop=True,
            trigger=anything.message_kind, message_id=request.message_id,
            received_ns=getattr(anything, "_received_ns", 0), queued_ns=getattr(anything, "_queued_ns", 0),
            initiator={"id": str(anything.uid or ""), "name": str(getattr(anything, "user_name", "") or "")},
        ) as activity, \
                recall_turn(scope, anything.recall_policy, default_policy=channel_policy.recall_policy), \
                reply_feedback(scope, has_input=bool(getattr(anything, "_reply_input_ids", ()))):
            if completion is not None:
                completion["turn_id"] = activity.turn_id
            if getattr(anything, "_reply_input_ids", None):
                cancelled = await claim_reply_inputs(mind, anything, anything._reply_input_ids, activity.turn_id)
                choices, anything._reply_choices = anything._reply_choices, ()
                if not anything._reply_input_ids:
                    activity.status = "cancelled"
                    if completion is not None:
                        completion["reason"] = "interrupted"
                    return
                if cancelled and choices:
                    retained = next((choice for row, choice in choices if row in anything._reply_input_ids), None)
                    if retained != preference:
                        anything.reply_reasoning = retained
                        effort = mind.reply_reasoning.select_input(scope, mind.models, retained, preparing=True)
            _interrupts = getattr(mind, "interrupts", None)
            push_watermark = push_sequence(mind, scope)

            async def prepare() -> tuple[List[Dict], List[Dict]]:
                mark_turn("recall")
                if getattr(anything, "_reply_input_ids", None):
                    conversation = await mind.conversation_data.get_conversation_record_by_everything(anything)
                    pending = frozenset(m["_source"]["id"] for m in conversation if m.get("_source", {}).get("pending"))
                    extra = pending - anything._reply_input_ids
                    if cancelled := await claim_reply_inputs(mind, anything, extra, activity.turn_id):
                        conversation = [m for m in conversation if m.get("_source", {}).get("id") not in cancelled]
                        extra -= cancelled
                    plan = effort
                    if extra:
                        plan = mind.reply_reasoning.accept_inputs(scope, mind.models, extra, preparing=True)
                    messages = await coordinator.prepare_recollection(
                        mind, conversation_list=conversation, anything=anything, reply_effort=plan,
                    )
                else:
                    messages = await coordinator.prepare_recollection(mind, anything=anything, reply_effort=effort)
                mark_turn("recalled")
                return await prepare_inbound_media(
                    mind, messages, scope=scope, adapter_key=adapter_key,
                    row_ids=conversation_input_ids(messages), direct=(anything, images) if images else None,
                )

            prepared, _ = await wait_or_abort(
                prepare(), _interrupts.event(scope) if _interrupts is not None and scope else None,
            )
            if prepared is None:
                reason = (_interrupts.consume(scope) if _interrupts is not None else None) or "用户请求"
                activity.status = "cancelled"
                if completion is not None:
                    completion["reason"] = "interrupted"
                await mind.conversation_data.append_context(
                    anything, f"[系统] 本次回复在准备上下文时被中断（{reason}），尚未开始模型和工具执行。",
                    role="system",
                )
                await finish_think(mind, anything, [], 0, completion=completion, turn_id=activity.turn_id)
                return
            active_tools, base_messages = prepared
            if anything:
                through_ts, activity.through_message_id = snapshot_watermark(base_messages)
                arrivals = _consume_pending_for_scope(mind, scope, through_ts, conversation_input_ids(base_messages))
                if arrivals:
                    anything._reply_direct_arrivals.update(arrivals)
            await think_loop(
                mind,
                mode=ThinkMode.REPLY,
                tool_chain=[],
                execution_steps=[],
                start_time=activity.started_at,
                safety_limit=mc.max_tool_iterations,
                collected_text=[],
                active_tools=active_tools,
                anything=anything,
                base_messages=base_messages,
                push_watermark=push_watermark,
                adapter_key=adapter_key,
                completion=completion,
                activity=activity,
            )
