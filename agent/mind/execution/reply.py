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
from agent.mind.execution.messages import (
    _consume_pending_for_scope,
    conversation_input_ids,
    snapshot_watermark,
)
from agent.mind.execution.reply_finalize import fail_reply, finish_think
from agent.mind.execution.reply_journal import clear_settled_reply
from agent.mind.execution.state import ThinkMode
from agent.mind.execution.tool_execution import _await_with_abort
from agent.mind.execution.vision import apply_vision
from agent.mind.recall import coordinator
from agent.mind.think_session import think_session
from core.activity import activity_scope, mark_turn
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
        with memory_boundary(scope), mind.reply_reasoning.turn(scope, mind.models.llm, anything.reply_reasoning):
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
        if sessions is not None:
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
    from agent.channel.reply_policy import get_reply_policy
    from agent.memory.recall_policy import recall_turn
    from core.tool_context import tool_request

    channel_policy = get_reply_policy(adapter_key)
    turn_id = uuid.uuid4().hex[:8]
    interrupts = getattr(mind, "interrupts", None)
    # 绑定本轮信号前清理旧请求，保留回复启动窗口内收到的停止。
    if scope and interrupts is not None:
        interrupts.clear_before(scope, getattr(mind, "_reply_activated_at", {}).get(scope, 0))
    with mind.reply_reasoning.turn(
        scope, mind.models.llm, getattr(anything, "reply_reasoning", None),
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
                recall_turn(scope, anything.recall_policy, default_policy=channel_policy.recall_policy):
            if completion is not None:
                completion["turn_id"] = activity.turn_id
            if adapter_key == "webui" and getattr(anything, "_reply_input_ids", None):
                sessions = mind.conversation_data.router.sqlite.sessions
                cancelled = await sessions.claim(scope, anything._reply_input_ids, activity.turn_id)
                anything._reply_input_ids -= cancelled
                if not anything._reply_input_ids:
                    activity.status = "cancelled"
                    if completion is not None:
                        completion["reason"] = "interrupted"
                    return
            _interrupts = getattr(mind, "interrupts", None)
            # 推送水位必须在 base 快照之前读取：快照与水位读取之间的到达窗口内，
            # 推送既未进入 base、又被 drain_inflight 按 seq≤水位丢弃，导致吞推送。
            push_watermark = 0
            push_hub = getattr(mind, "push_hub", None)
            if push_hub is not None and scope:
                try:
                    push_watermark = push_hub.current_seq(scope)
                except Exception:
                    push_watermark = 0

            async def prepare() -> tuple[List[Dict], List[Dict]]:
                pending_media = (mind.pfc.collect_media(scope=scope, through_id=max(anything._reply_input_ids))
                                 if adapter_key == "webui" and getattr(anything, "_reply_input_ids", None)
                                 else mind.pfc.collect_media(scope=scope))
                if pending_media:
                    from agent.mind.execution.media_pipeline import process_segments
                    media_texts = await process_segments(pending_media, scope)
                    if media_texts:
                        await mind.conversation_data.append_context(anything, "\n".join(media_texts))
                mark_turn("recall")
                conversation = None
                if adapter_key == "webui" and getattr(anything, "_reply_input_ids", None):
                    conversation = await mind.conversation_data.get_conversation_record_by_everything(anything)
                    pending = frozenset(m["_source"]["id"] for m in conversation if m.get("_source", {}).get("pending"))
                    extra = pending - anything._reply_input_ids
                    if extra:
                        cancelled = await mind.conversation_data.router.sqlite.sessions.claim(scope, extra, activity.turn_id)
                        conversation = [m for m in conversation if m.get("_source", {}).get("id") not in cancelled]
                        anything._reply_input_ids |= extra - cancelled
                if conversation is None:
                    messages = await coordinator.prepare_recollection(mind, anything=anything, reply_effort=effort)
                else:
                    messages = await coordinator.prepare_recollection(
                        mind, conversation_list=conversation, anything=anything, reply_effort=effort,
                    )
                mark_turn("recalled")
                _, through_id = snapshot_watermark(messages)
                with mind.pfc.collect_images(scope, through_id=through_id) as pending_images:
                    if images or pending_images or pending_media:
                        mind.tool_assembly.activate_media_tools(images or pending_images, pending_media)
                    tools = await mind.tool_assembly.get_active_tool_schemas(adapter_key, scope=scope)
                    if pending_images or images:
                        messages = await apply_vision(
                            mind, messages, pending_images, direct=(anything, images) if images else None,
                        )
                return tools, messages

            prepared, aborted = await _await_with_abort(
                prepare(), _interrupts.event(scope) if _interrupts is not None and scope else None,
            )
            if aborted:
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
                _consume_pending_for_scope(mind, scope, through_ts, conversation_input_ids(base_messages))
            options: dict[str, Any] = {"push_watermark": push_watermark} if push_watermark else {}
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
                options=options or None,
                adapter_key=adapter_key,
                completion=completion,
                activity=activity,
            )
