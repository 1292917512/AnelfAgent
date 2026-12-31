"""按会话水位并入实时收发消息、推送与子代理转向。

模型可见：当前快照中全部新增消息按到达顺序追加，不按条数拆轮。
Token：随实际新增内容增长；容量由上下文压缩处理。
缓存：只追加执行链，不改写已发送的稳定前缀。
"""


from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Dict, List

from agent.channel.references import project_conversation
from agent.context.message_schema import is_genuine_user_message
from agent.mind.execution.media_pipeline import prepare_inbound_media
from agent.mind.execution.state import ExecutionContext, RoundState, ThinkMode
from core.log import log

if TYPE_CHECKING:
    from agent.messages import Everything
    from agent.mind.mind import Mind
    from agent.storage.sqlite_backend import ConversationRow


def push_sequence(mind: Mind, scope: str) -> int:
    """在历史快照前读取序号。零也表示已取样，准备期间的首次推送必须并入。"""
    hub = getattr(mind, "push_hub", None)
    return hub.current_seq(scope) if hub is not None and scope else 0


def snapshot_watermark(messages: List[Dict]) -> tuple[int, int]:
    """读取本次历史快照的水位，其他读者不改变本轮已读范围。"""
    history = [m["_source"] for m in messages if m.get("_source", {}).get("origin") == "conversation"]
    return (
        max((int(row.get("ts_ns", 0)) for row in history), default=0),
        max((int(row.get("id", 0)) for row in history), default=0),
    )


def _user_initiated(messages: List[Dict]) -> bool:
    """以当前会话最新输入判定用户轮次；系统唤醒和动态注入不冒充用户。"""
    for message in reversed(messages):
        source = message.get("_source") or {}
        if source.get("origin") == "conversation" and message.get("role") in {"user", "system"}:
            return message["role"] == "user"
        if not source and not message.get("_layer") and message.get("role") == "user":
            return True
    return False


def conversation_input_ids(messages: List[Dict]) -> frozenset[int]:
    """只从会话原文读取用户消息行号。"""
    return frozenset(
        int(source["id"]) for message in messages
        if message.get("role") == "user" and (source := message.get("_source"))
        and source.get("origin") == "conversation" and source.get("id")
    )


async def input_revised(ctx: ExecutionContext, state: RoundState) -> bool:
    """同一决策只失效一次。新定向原话查待办，编辑和撤回才核对持久化关联。"""
    if getattr(ctx, "mode", None) != ThinkMode.REPLY or ctx.anything is None:
        return False
    if state.input_revised:
        return True
    pfc = ctx.mind.pfc
    marker = getattr(pfc, "last_revision_row_id", 0)
    if isinstance(marker, int) and marker > max(state.checked_revision_id, state.last_merged_id):
        ids = conversation_input_ids(ctx.base_messages + ctx.tool_chain)
        if ids and await ctx.mind.conversation_data.router.sqlite.inputs_revised(
            ctx.anything.scope_type, ctx.anything.scope_id, ids, after_id=state.last_merged_id,
        ):
            state.input_revised = True
        state.checked_revision_id = marker
    signal = pfc.get_pending_signal(ctx.current_scope)
    if signal is not None and signal.has_addressed_after(state.last_merged_id):
        state.input_revised = True
    return state.input_revised


def _consume_pending_for_scope(
    mind: Mind, scope: str, through_ts: int, row_ids: frozenset[int],
) -> dict[int, int]:
    """领取本次快照覆盖的行，保留其定向来信时间供当前执行判断。"""
    signal = mind.pfc.get_pending_signal(scope)
    arrivals = signal.direct_arrivals(row_ids) if signal else {}
    mind.pfc.consume_scope_task(scope, through_ts=through_ts, row_ids=row_ids)
    return arrivals


async def claim_reply_inputs(
    mind: Mind, anything: Everything, row_ids: frozenset[int], turn_id: str,
) -> frozenset[int]:
    """首批、快照补入和轮中插话共用原子认领，只把未撤回的行交给当前回复结算。"""
    if not row_ids or not turn_id or anything.adapter_key != "webui":
        return frozenset()
    sessions = mind.conversation_data.router.sqlite.sessions
    cancelled = await sessions.claim(anything.entity_scope, row_ids, turn_id)
    anything._reply_input_ids = (anything._reply_input_ids | row_ids) - cancelled
    return cancelled


async def _fetch_new_messages(
        mind: "Mind",
        anything: "Everything",
        since_ts: int,
        since_id: int = 0,
) -> list[ConversationRow]:
    """从实时会话窗口读取当前历史快照之后的收发消息与系统事实。"""
    try:
        rows = await mind.conversation_data.router.sqlite.fetch_live_conversation(
            scope_type=anything.scope_type, scope_id=anything.scope_id, after_id=since_id, after_ts=since_ts,
            limit=None,
        )
    except Exception as exc:
        log(f"获取新消息失败: {exc}", "DEBUG", tag="思维")
        return []

    from core.activity import current_activity_id
    incoming = frozenset(m["id"] for m in rows if m["role"] == "user")
    if cancelled := await claim_reply_inputs(mind, anything, incoming, current_activity_id.get()):
        rows = [m for m in rows if m["id"] not in cancelled]
    return rows


def _maybe_reset_guardrail_for_interjection(guardrail, new_msgs: Sequence[Mapping[str, object]]) -> bool:
    """用户插话时重置工具守卫链。

    仅认真实渠道到达的用户消息（带到达元数据标签）为插话；机器生成的
    user 角色消息（proactive 指令/prefill 独白）不触发重置。返回是否重置。
    """
    if any(
        m.get("role", "user") == "user" and is_genuine_user_message({"role": "user", "content": m.get("content")})
        for m in new_msgs
    ):
        guardrail.reset()
        return True
    return False


async def _merge_new_messages(ctx: ExecutionContext, state: RoundState) -> bool:
    """并入循环期间到达的收发消息与系统事实；返回是否接收了新的用户消息。"""
    from core.sanitizer import clean_surrogates, has_surrogates

    mind = ctx.mind
    if not (ctx.mode == ThinkMode.REPLY and ctx.anything):
        return False
    merged = await _fetch_new_messages(
        mind, ctx.anything, state.last_merged_ts, state.last_merged_id,
    )
    if not merged:
        return False
    incoming = frozenset(m["id"] for m in merged if m.get("role") == "user" and m.get("id"))
    if incoming:
        from agent.memory.access import observe_inputs

        await observe_inputs(ctx.current_scope, incoming)
        mind.reply_reasoning.accept_inputs(ctx.current_scope, mind.models, incoming)
    receipts = {message["content"] for message in ctx.tool_chain
                if message.get("_source", {}).get("origin") == "reply_delivery"
                and isinstance(message.get("content"), str)}
    updates = [message for message in merged
               if not (message["role"] == "system" and isinstance(message.get("content"), str)
                       and message["content"] in receipts)]
    additions = []
    for m in updates:
        content = m["content"]
        # 孤代理字符在并入入口清洗一次（发送边界的全量扫描是兜底；
        # 入口清洗同时保证 FTS/embedding/摘要链路拿到干净文本）
        if isinstance(content, str) and has_surrogates(content):
            content = clean_surrogates(content)
        additions.append(project_conversation({
            "role": m["role"], "content": content,
            "_source": {"origin": "conversation", "id": m.get("id", 0), "ts_ns": m["ts_ns"]},
        }))
    ctx.active_tools, additions = await prepare_inbound_media(
        mind, additions, scope=ctx.current_scope, adapter_key=ctx.adapter_key,
        row_ids=incoming, active_tools=ctx.active_tools, existing_messages=ctx.base_messages + ctx.tool_chain,
    )
    ctx.tool_chain.extend(additions)
    if _maybe_reset_guardrail_for_interjection(ctx.guardrail, merged):
        mind.reply_reasoning.on_interjection(ctx.current_scope)
        state.consecutive_tool_errors = 0
        log("用户插话，重置工具守卫链", "DEBUG", tag="守卫")
    state.last_merged_ts = max(state.last_merged_ts, max(m["ts_ns"] for m in merged))
    state.last_merged_id = max(state.last_merged_id, max(m.get("id", 0) for m in merged))
    arrivals = _consume_pending_for_scope(
        mind, getattr(ctx.anything, "entity_scope", ctx.current_scope), state.last_merged_ts,
        conversation_input_ids(ctx.base_messages + ctx.tool_chain),
    )
    log(f"并入 {len(merged)} 条循环期间新消息到当前上下文", tag="思维")
    if updates:
        ctx.execution_steps.append(
            f"→ 第{state.iteration + 1}轮前: 并入 {len(updates)} 条新消息"
        )
    from agent.context.observation import emit_context_update
    await emit_context_update([message for message in updates if message["role"] != "assistant"],
                              origin="conversation", scope=ctx.current_scope,
                              iteration=state.iteration + 1)

    new_user = any(m["role"] == "user" for m in merged)
    if new_user:
        state.delivery.new_input()
        state.delivery.observe_arrivals(arrivals.values())
    return new_user


async def _merge_pushes(ctx: ExecutionContext, state: RoundState) -> None:
    """并入循环期间到达的实体推送（[push:] 系统通知），实现轮内弹窗。

    推送到达时已写入会话历史（失败时回退短期记忆）；此处将快照后新到的推送
    直接注入当前轮工具链尾部，AI 无需等会话结束即可感知，与手机弹窗同语义。
    """
    mind = ctx.mind
    if not (ctx.mode == ThinkMode.REPLY and ctx.anything):
        return
    push_hub = getattr(mind, "push_hub", None)
    if push_hub is None:
        return
    texts = push_hub.drain_inflight(ctx.current_scope, since=state.push_watermark)
    if not texts:
        return
    known = {m["content"] for m in ctx.base_messages + ctx.tool_chain
             if m.get("role") == "system" and isinstance(m.get("content"), str)}
    texts = [text for text in texts if text not in known]
    if not texts:
        return
    lines = ["[实体推送] 以下系统通知在你回复过程中到达（[push:来源] 标签，非用户消息）："]
    lines.extend(f"- {text}" for text in texts)
    lines.append("可按需响应，或继续完成当前对话；无需处理则忽略并继续。")
    ctx.tool_chain.append({"role": "system", "content": "\n".join(lines),
                           "_source": {"origin": "push"}})
    # 消费对应的待处理队列条目，避免当前轮结束后又空转一个周期
    try:
        mind.pfc.consume_scope_task(ctx.current_scope, through_ts=state.last_merged_ts, row_ids=frozenset())
    except Exception as exc:
        log(f"消费推送待处理队列失败: {exc}", "DEBUG", tag="思维")
    log(f"并入 {len(texts)} 条实体推送到当前上下文", tag="思维")
    ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮前: 并入 {len(texts)} 条实体推送")
    from agent.context.observation import emit_context_update
    await emit_context_update([{"role": "system", "content": text} for text in texts],
                              origin="push", scope=ctx.current_scope, iteration=state.iteration + 1)


def _merge_steered_messages(ctx: ExecutionContext, state: RoundState) -> None:
    """并入转向指令（steer 档）：运行中委托在步骤边界收到的追加指示。

    委托方向运行中的子代理发送的转向消息暂存于 SteerInbox（按
    delegation_id），SubAgent 经 ContextVar 绑定 drain 闭包——此处轮顶
    取走并注入工具链尾部，当前轮 LLM 即见。主会话未绑定 drain 时恒空
    （零开销）；注入为 user 角色（带 [转向指令] 标记），消息在最近的
    步骤边界生效，可改变进行中的工作。
    """
    from agent.delegation.steer import drain_steered_messages
    messages = drain_steered_messages("steer")
    if not messages:
        return
    ctx.summary_only = False
    lines = ["[转向指令] 委托方在你执行期间发来新指令，请据此调整当前工作"
             "（不否定已完成部分，按需修正方向）："]
    lines.extend(f"- {msg}" for msg in messages)
    ctx.tool_chain.append({"role": "user", "content": "\n".join(lines),
                           "_source": {"origin": "steer"}})
    log(f"并入 {len(messages)} 条转向指令（步骤边界）", tag="委托")
    ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮前: 并入 {len(messages)} 条转向指令")


def merge_after_messages(ctx: ExecutionContext, state: RoundState) -> bool:
    """收束边界消费 after 档指令：子代理本要结束时注入追加指示续跑。

    对齐 pi 的 followUp 档（仅当代理即将停止时投递）：与 steer 档的差别
    在时机——steer 改变进行中的工作，after 在"这批做完后"追加。注入后
    重置反思纯文本计数，循环继续；主会话未绑定 drain 时恒空（返回
    False，走原收束路径）。
    """
    from agent.delegation.steer import drain_steered_messages
    messages = drain_steered_messages("after")
    if not messages:
        return False
    ctx.summary_only = False
    lines = ["[追加指令] 委托方在你即将收束时发来追加要求，请在既有进展上继续完成："]
    lines.extend(f"- {msg}" for msg in messages)
    ctx.tool_chain.append({"role": "user", "content": "\n".join(lines),
                           "_source": {"origin": "steer"}})
    log(f"并入 {len(messages)} 条追加指令（收束边界续跑）", tag="委托")
    ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: 并入 {len(messages)} 条追加指令，续跑")
    return True
