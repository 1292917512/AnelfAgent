"""执行轮次的上下文准备与发送快照组装。

模型可见：主思维保留实时感知。快照反思只用触发时的材料和自身步骤，不注入其他工作。
Token：快照反思省去实时提供者与后台任务清单，通常每轮数百至数千 token。
缓存：只在请求副本中适配历史图片，通知与实时状态仍在动态尾部，不改稳定前缀。
"""

from __future__ import annotations

from dataclasses import dataclass

from agent.channel.delivery import observe_delivery_context
from agent.context.compressor import ContextCompressor
from agent.context.dynamic import append_execution_status, format_delivery_status
from agent.context.providers import collect_provider_messages, provider_token_budget
from agent.context.usage_rules import DEFERRED_TOOL_ORDER_HINT
from agent.judgment.evidence import latest_user_text
from agent.llm.image_recovery import images_for_model
from agent.memory.access import effective_mode
from agent.mind.background.context import background_context
from agent.mind.execution.compression import _compress_context, _precompact_flush
from agent.mind.execution.messages import _merge_new_messages, _merge_pushes, _merge_steered_messages
from agent.mind.execution.state import ExecutionContext, RoundState, ThinkMode
from agent.mind.execution.usage import _cache_status_hint, _token_budget_hint
from agent.mind.model_route import execution_client
from agent.mind.recall.refresh import DialogueRecollection
from core.activity import activity_step
from core.async_helper import wait_or_abort
from core.context_provider import ProviderBatch
from core.log import log


async def _compact_history(ctx: ExecutionContext, state: RoundState, history_end: int) -> bool:
    """只重写已处理的历史，保留轮中新增的指令和消费水位。返回是否被中止。"""
    mind = ctx.mind
    scope = ctx.current_scope

    async def compress() -> None:
        async with activity_step("context_compress"), mind.compressor.scope_lock(scope):
            history = ctx.tool_chain[:history_end]
            pending = ctx.tool_chain[history_end:]
            if mind.compressor.can_compact_history(ctx.base_messages, len(history), len(pending)):
                async with activity_step("memory_flush"):
                    if await _precompact_flush(mind, scope):
                        ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮前: 压缩前已沉淀待定记忆")
            candidate = getattr(state, "prepared", None)
            ready = await candidate.take(ctx, history) if candidate else None
            base, chain = await _compress_context(
                mind, ctx.base_messages, history, scope, tools=ctx.active_tools, prepared=ready, pending=pending,
            )
            if ready is not None and candidate is not None:
                candidate.finish("no_gain" if base is ctx.base_messages and chain is history else "adopted")
            if base is ctx.base_messages and chain is history:
                return
            ctx.base_messages, ctx.tool_chain = base, chain + pending
            if pending:
                state.pending_start = len(chain)
            state.last_input_tokens = 0
            ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮前: 上下文已压缩")

    try:
        _, aborted = await wait_or_abort(compress(), ctx.abort_event)
        return aborted
    except Exception as exc:
        log(f"上下文压缩失败，本轮不压缩继续: {exc}", "WARNING", tag="压缩")
        return False


@dataclass(slots=True)
class _RoundCost:
    """一轮内历史只追加、工具目录整体替换。压缩或重写正文后直接按完整请求核算。"""

    messages: list[dict]
    tokens: int
    tools: list[dict] | None = None
    tool_tokens: int = 0

    @classmethod
    def capture(cls, ctx: ExecutionContext) -> _RoundCost:
        messages = ctx.base_messages + ctx.tool_chain
        return cls(messages, ContextCompressor.estimate_tokens(messages))

    def estimate(self, messages: list[dict], tools: list[dict]) -> int:
        if tools is not self.tools:
            self.tool_tokens = ContextCompressor.estimate_tool_tokens(tools)
            self.tools = tools
        offset = len(self.messages)
        if messages[:offset] == self.messages:
            return self.tokens + ContextCompressor.estimate_tokens(messages[offset:]) + self.tool_tokens
        return ContextCompressor.estimate_tokens(messages) + self.tool_tokens


def _request_prefix(ctx: ExecutionContext, state: RoundState) -> list[dict]:
    chain = ctx.tool_chain if ctx.summary_only else state.tool_view.render(ctx.tool_chain)
    return ctx.base_messages + chain


def _request_cost(
    ctx: ExecutionContext, state: RoundState, messages: list[dict], meter: _RoundCost | None = None,
) -> int:
    """输入预算与发送前复核共用实际工具视图，图片按本次客户端能力计量。"""
    if ctx.mode == ThinkMode.REPLY:
        config = getattr(execution_client(ctx.mind.models), "config", None)
        messages = images_for_model(messages, config)
    tools = state.tool_view.tools or ctx.active_tools
    if meter is not None:
        return meter.estimate(messages, tools)
    return ContextCompressor.estimate_request_tokens(messages, tools)


def _memory_notice(mode: str) -> list[dict]:
    """来源约束随本次执行保留，快照反思也需看到继承的记忆策略。"""
    if mode == "normal":
        return []
    text = ("本会话长期记忆只读，勿保存本次内容。" if mode == "read-only"
            else "本会话已关闭长期记忆，依据当前对话与工作回执自主处理。")
    return [{"role": "system", "_layer": "provider", "_source": {"origin": "memory_access"}, "content": text}]


async def _round_providers(
    ctx: ExecutionContext, state: RoundState, recollection: DialogueRecollection, meter: _RoundCost | None,
) -> list[dict]:
    """先合并输入，让计划、记忆、技能和媒体去重看到同一份对话。"""
    if ctx.snapshot_only:
        state.tool_view.prepare(ctx)
        return _memory_notice(effective_mode(ctx.current_scope))
    mind, anything, mode = ctx.mind, ctx.anything, ctx.mode
    if mode == ThinkMode.REPLY or ctx.attend_conversations:
        state.message_revision = mind.pfc.message_revision
    state.input_revised = False
    state.checked_revision_id = getattr(mind.pfc, "last_revision_row_id", 0)
    await _merge_new_messages(ctx, state)
    await _merge_pushes(ctx, state)
    _merge_steered_messages(ctx, state)

    batch = ProviderBatch(ctx.current_scope, measure=ContextCompressor.estimate_text_tokens)
    config = getattr(execution_client(mind.models), "config", None)
    remaining: int | None = None

    def snapshot() -> tuple[str, list[dict]]:
        nonlocal remaining
        messages = ctx.base_messages + ctx.tool_chain
        # 合并来信可能重建媒体工具目录，本轮预算从这里开始使用新目录及增量签名。
        state.tool_view.prepare(ctx)
        if mind.compressor is not None:
            used = _request_cost(ctx, state, _request_prefix(ctx, state), meter)
            remaining = mind.compressor.threshold_tokens() - used
            batch.token_budget = provider_token_budget(mind.compressor.input_budget(), remaining)
        if effective_mode(ctx.current_scope) != "off":
            recollection.offer(messages, watermark=(state.last_merged_ts, state.last_merged_id))
        return latest_user_text(messages), messages

    latest_input, messages = snapshot()
    provider_msgs = await collect_provider_messages(
        config, ctx.current_scope, latest_input, messages, batch, state.provider_delivery,
    )
    # 采集期间又有来信时只补一次，跨频道通知不重复触发本会话的提供者。
    if mode == ThinkMode.REPLY and mind.pfc.message_revision != state.message_revision:
        revision = mind.pfc.message_revision
        if await _merge_new_messages(ctx, state):
            state.message_revision = revision
            previous, previous_budget = latest_input, batch.token_budget
            latest_input, messages = snapshot()
            current = getattr(execution_client(mind.models), "config", None)
            changed = current is not config or batch.token_budget != previous_budget
            if changed or (batch.has_focus and latest_input != previous):
                provider_msgs = await collect_provider_messages(
                    current, ctx.current_scope, latest_input, messages, batch, state.provider_delivery,
                )
    memory_mode = effective_mode(ctx.current_scope)
    if memory_mode == "off":
        recollection.stop()
        provider_msgs = [m for m in provider_msgs if m.get("_source", {}).get("provider")
                         not in {"memory_hub", "memory_deep_probe", "recall_policy"}]
    provider_msgs.extend(_memory_notice(memory_mode))

    if ctx.skill_context is not None:
        provider_texts = [message["content"] for message in provider_msgs
                          if message.get("_source", {}).get("origin") == "context_provider"
                          and isinstance(message.get("content"), str)]
        provider_msgs.extend(await ctx.skill_context.build(latest_input, provider_texts, scope=ctx.current_scope))

    if memory_mode != "off" and (mode == ThinkMode.REPLY or ctx.attend_conversations):
        from agent.mind.cross_channel import build_cross_channel_narrative
        try:
            if remaining is not None:
                remaining -= ContextCompressor.estimate_tokens(provider_msgs)
            cross_messages = await build_cross_channel_narrative(
                mind, getattr(anything, "entity_scope", ctx.current_scope), remaining_tokens=remaining,
                autonomous=ctx.attend_conversations and mode == ThinkMode.REFLECT,
            )
            provider_msgs = cross_messages + provider_msgs
        except Exception as exc:
            log(f"跨会话上下文读取失败: {exc}", "WARNING", tag="思维")

    if mode == ThinkMode.REPLY and getattr(anything, "_reply_recovered", False):
        provider_msgs.append({
            "role": "system", "_layer": "provider", "_source": {"origin": "recovered_input"},
            "content": "[重启恢复] 该会话有未结算来信。先核对历史、已执行操作和投递回执，只继续未完成的部分。",
        })

    if ctx.attend_conversations:
        waiting = mind.driver.waiting_seconds()
        if waiting and max(waiting.values()) >= 5:
            delays = "，".join(f"{kind} 等待 {sec} 秒" for kind, sec in waiting.items())
            provider_msgs.append({
                "role": "system", "_layer": "provider", "_source": {"origin": "work_waiting"},
                "content": f"[排队工作] {delays}。由主循环调度，无需重复提交。",
            })

    return provider_msgs


async def prepare_round_context(
    ctx: ExecutionContext, state: RoundState, safety_limit: int, start_time: float,
    recollection: DialogueRecollection,
) -> tuple[list[dict], bool]:
    """完成压缩和动态媒体准备后，合并实时消息并组装本次调用的输入。"""
    mind, anything, mode = ctx.mind, ctx.anything, ctx.mode
    execution_steps = ctx.execution_steps
    compressor = mind.compressor
    attempted = False
    compression_input_tokens = state.last_input_tokens
    pending_start = getattr(state, "pending_start", None)
    meter: _RoundCost | None = _RoundCost.capture(ctx) if compressor is not None else None
    if compressor is not None and meter is not None and compressor.should_compress(
        [], last_input_tokens=max(state.last_input_tokens, meter.tokens), scope=ctx.current_scope,
    ):
        meter = None
        history = ctx.tool_chain[:pending_start]
        before = ContextCompressor.estimate_tokens(history)
        candidate = getattr(state, "prepared", None)
        if (candidate is None or candidate.used) and compressor.microcompact(history):
            ctx.tool_chain[:pending_start] = history
            if pending_start is not None:
                state.pending_start = len(history)
            saved = max(0, before - ContextCompressor.estimate_tokens(history))
            compression_input_tokens = max(0, state.last_input_tokens - saved)
        attempted = compressor.should_compress(
            ctx.base_messages + ctx.tool_chain, last_input_tokens=compression_input_tokens, scope=ctx.current_scope,
        )
        if attempted and await _compact_history(ctx, state, len(history)):
            return [], False
    history_end = len(ctx.tool_chain) if state.pending_start is None else state.pending_start
    provider_msgs = await _round_providers(ctx, state, recollection, meter)
    if len(ctx.tool_chain) > history_end:
        state.pending_start = history_end

    # 合并新消息可能重建媒体工具目录，以本次模型请求的最终目录为准。
    catalog = () if ctx.summary_only else ctx.active_tools
    state.available_tool_names = frozenset(tool["function"]["name"] for tool in catalog) - ctx.blocked_tools
    exec_context = mind.context.build_execution_context(
        execution_steps, start_time, state.iteration,
        adapter_key=ctx.adapter_key, safety_limit=safety_limit,
        available_tool_names=state.available_tool_names,
        anything=anything,
        budget_hint="" if ctx.summary_only else _token_budget_hint(ctx, state),
        cache_hint=_cache_status_hint(state),
        temporary_scope=mode == ThinkMode.REFLECT, summary_only=ctx.summary_only,
    )
    from agent.mind.tool_activation import current_owner_scope
    task_context = "" if ctx.snapshot_only else background_context(ctx.background, current_owner_scope() or ctx.current_scope)
    reply = mode == ThinkMode.REPLY
    delivery = (
        format_delivery_status(
            ctx.current_scope, state.delivery.status, output_sent=state.delivery.sent,
            auto_reply_blocked=state.delivery.blocked, auto_reply_eligible=state.delivery.eligible,
            wait_seconds=state.delivery.wait_seconds,
        ) if reply else ""
    )
    # 纯工具模式（可选）且有可用工具时，API 级强制工具选择
    require_tools = bool(ctx.active_tools) and ctx.pure_tool_mode and not ctx.summary_only
    append_execution_status(
        exec_context, background=task_context, reply=reply, delivery=delivery,
        output_blocked="send_message" in ctx.blocked_tools,
        require_output=ctx.require_output, summary_only=ctx.summary_only,
    )
    if state.tool_view.tools and not ctx.summary_only:
        exec_context["content"] += "\n" + DEFERRED_TOOL_ORDER_HINT

    def request_messages() -> list[dict]:
        return _request_prefix(ctx, state) + provider_msgs + [exec_context]

    llm_messages = request_messages()
    if compressor is not None:
        # 最终目录、签名、媒体和最新输入均已就绪。压缩可能因历史太短而没有收益。
        estimated = _request_cost(ctx, state, llm_messages, meter)
        if not attempted and compressor.should_compress([], last_input_tokens=estimated, scope=ctx.current_scope):
            if await _compact_history(ctx, state, history_end):
                return [], False
            llm_messages = request_messages()
            estimated = _request_cost(ctx, state, llm_messages)
        limit = compressor.input_budget()
        if estimated > limit:
            ctx.pipeline.fit_request(llm_messages, estimated - limit, ContextCompressor.estimate_text_tokens)
            after = _request_cost(ctx, state, llm_messages)
            if after < estimated:
                execution_steps.append(f"→ 重新分配工具正文，预计输入 {estimated} → {after} tokens")
            declared = mind.model_invoker.get_context_length()
            if declared and after > declared:
                detail = f"必要输入预计 {after} tokens，超过当前模型窗口 {declared}，保留原话和操作回执，停止提交"
                execution_steps.append(detail)
                log(detail, "WARNING", tag="压缩")
                state.completion_reason = "failed"
                return [], False
    # 流式调用期间就可能产生真实投递。发起发送时冻结可引用的完整原文，只有成功回执才消费。
    observe_delivery_context(provider_msgs)
    state.pending_providers = provider_msgs

    return llm_messages, require_tools


async def confirm_round_context(
    ctx: ExecutionContext, state: RoundState, recollection: DialogueRecollection, messages: list[dict],
) -> None:
    """模型请求成功才登记展示。失败重试不推进感知或记忆可见范围。"""
    from agent.context.observation import emit_cross_channel_updates, emit_recollection_update

    providers, state.pending_providers = state.pending_providers, []
    notices = [message for message in providers if (message.get("_source") or {}).get("origin")
               in {"cross_channel_narrative", "session_notification"}]
    if notices:
        ctx.mind.pfc.observe_notifications(notices)
    recollection.acknowledge(messages, providers)
    state.observed_recollection = await emit_recollection_update(providers, state.observed_recollection)
    if notices:
        await emit_cross_channel_updates(notices, state.observed_cross_messages, state.iteration + 1)


async def attend_pending_conversations(
    ctx: ExecutionContext, state: RoundState, *, waiting: tuple[str, int, int] | None = None,
) -> None:
    """在完整工具批次后处理指定会话或一条待办。独立来信沿用正常回复，不借用任务外发权限。"""
    driver = ctx.mind.driver
    automatic = not driver.has_session_attention(ctx.current_scope)
    if automatic and (waiting is None or not driver.offer_waiting_input(ctx.current_scope, waiting)):
        return
    work = driver.service_session_attention(ctx.current_scope)
    if ctx.mode == ThinkMode.REPLY or automatic:
        # 暂停的会话收到停止请求时保留其信号，不取消另一个会话已经开始的操作。
        outcomes = await work
    else:
        completed, _ = await wait_or_abort(work, ctx.abort_event)
        if completed is None:
            state.interrupted = True
            state.completion_reason = "interrupted"
            return
        outcomes = completed
    for scope, ok in outcomes:
        status = "回复执行已结束，送达情况以该会话回执为准" if ok else "回复执行失败，未确认送达"
        # 未开启跨会话感知或预算不足时，任务也可以让路，但不能因此获得目标身份或正文。
        target = "来信" if automatic else f"会话 {scope}"
        ctx.tool_chain.append({
            "role": "system", "content": f"[返回原任务] {target}：{status}。当前已恢复原任务上下文，请从已有进展继续。",
            "_layer": "tool_chain", "_source": {"origin": "session_resume"},
        })
        ctx.execution_steps.append(f"→ {target} 处理结束，返回原任务：{status}")
