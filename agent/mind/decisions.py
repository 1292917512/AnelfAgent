"""决策执行器：各类决策的具体执行逻辑。

函数以 mind 实例为第一参数，由 Mind 方法委托调用。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union

from agent.heartbeat.log import append_entry as _hb_append
from agent.memory.memory_types import MemoryEntry, MemoryType
from agent.messages import (
    Everything,
    MessageAssistant,
    MessageAssistantGroup,
    build_entity_scope,
    parse_entity_scope,
)
from agent.mind.autonomous import Decision, DecisionType, MindPhase
from agent.mind.execution.reply import run_owned_reply
from agent.task.reflection import SELF_REFLECTION_TASK
from core.log import log
from core.tool_results import extract_error_text

if TYPE_CHECKING:
    from agent.mind.mind import Mind
    from agent.mind.prefrontal_cortex import PendingSignal


async def execute_decision(mind: Mind, decision: Decision) -> bool:
    """根据决策类型分发执行。"""
    log(f"执行决策: {decision.type.value} target={decision.target} reason={decision.reason}", tag="思维")

    if decision.type == DecisionType.REPLY:
        return await execute_reply(mind, decision)
    elif decision.type == DecisionType.REFLECT:
        return bool(await execute_reflect(mind, decision))
    elif decision.type == DecisionType.REMEMBER:
        return await execute_remember(mind, decision)
    elif decision.type == DecisionType.PROACTIVE:
        return await execute_proactive(mind, decision)
    elif decision.type == DecisionType.TOOL_ACTION:
        return await execute_tool_action(mind, decision)
    elif decision.type == DecisionType.PLAN:
        return await execute_plan(mind, decision)
    elif decision.type == DecisionType.SELF_TASK:
        return await execute_self_task(mind, decision)
    return True


async def execute_reply(mind: Mind, decision: Decision) -> bool:
    """消费目标待办并持有回复所有权，终态落库后清理检查点。"""
    target = decision.target or ""
    anything = resolve_reply_target(mind, target)
    if not anything and not target:
        anything = await pop_next_reply_target(mind)
    if not anything:
        log(f"回复目标已失效或无待处理消息: {target}", "WARNING", tag="思维")
        return False

    return await run_owned_reply(mind, anything, phase="reply")


async def execute_reflect(mind: Mind, decision: Optional[Decision] = None) -> int:
    """在当前主周期按需执行反思，复用任务认领、冷却、历史和关停路径。"""
    if mind._reflecting:
        return 0
    mind._reflecting = True
    mind.set_phase(MindPhase.INTROSPECTING)
    reason = decision.reason if decision else ""
    try:
        result = await mind.heartbeat_engine.run_task(
            SELF_REFLECTION_TASK, trigger="autonomous",
            extra_note=f"\n\n[反思触发原因]\n{reason}" if reason else "",
        )
        return int(bool(result))
    finally:
        mind._reflecting = False
        if mind.pfc.has_pending_tasks():
            mind.driver.request_cycle()


async def execute_remember(mind: Mind, decision: Decision) -> bool:
    """将决策内容存入语义记忆——与 memorize 工具同一套去重裁决管线。

    save honesty：裁决结果写入心跳日志（模型在后续自省/心跳中可见），
    重复跳过/合并更新都不是"新记一条"，避免静默吞没导致的谎报。
    """
    if not decision.content or not mind.memory_store:
        return False
    from agent.memory import metrics
    store = mind.memory_store
    content = decision.content

    # 决策记忆接入标签网络：type:fact + 当前 scope 标签（联想/上下文加权生效）
    tags = ["type:fact"]
    try:
        from agent.memory.tools import _current_scope_tag
        scope_tag = _current_scope_tag()
        if scope_tag:
            tags.append(scope_tag)
    except Exception:
        pass

    try:
        # 第一级：规则判重（零成本快速拦截）
        if await store.has_duplicate_content(content, tags=tags):
            metrics.incr("write.dedup_rule_skip")
            log("AI 主动记忆裁决: 重复跳过（规则）", tag="思维")
            _hb_append(f"主动记忆裁决: 与既有记忆重复，未写入 - {content[:60]}")
            return True

        # 第二级：LLM 语义裁决（store / skip / update / merge）
        from agent.memory.dedup import RetainedDuplicate, commit_dedup_target, gather_dedup_candidates, judge_write
        candidates = await gather_dedup_candidates(store, mind.embedder, content)
        verdict = await judge_write(content, candidates, tags=tags)

        from agent.memory.embedding import wake_embedding_worker
        committed = await commit_dedup_target(store, verdict, content, tags, actor="decision_executor")
        action = verdict.get("action", "store")
        if isinstance(committed, RetainedDuplicate) or (action == "skip" and not verdict.get("target_id")):
            log(f"AI 主动记忆裁决: 重复跳过（{verdict.get('reason', '语义重复')}）", tag="思维")
            _hb_append(f"主动记忆裁决: 已有等价记忆，未写入 - {content[:60]}")
            return True
        if committed is not None:
            wake_embedding_worker()
            log(f"AI 主动记忆裁决: 合并更新到记忆 #{committed.id}", tag="思维")
            _hb_append(f"主动记忆裁决: 已合并更新既有记忆 #{committed.id} - {content[:60]}")
            return True
        if action == "merge" and verdict.get("target_ids"):
            merge_ids = [int(i) for i in verdict["target_ids"]]
            keep_id = await store.merge_memories(
                merge_ids, str(verdict.get("content") or content), actor="decision_executor",
            )
            if keep_id:
                wake_embedding_worker()
                log(f"AI 主动记忆裁决: 合并 {len(merge_ids)} 条为记忆 #{keep_id}", tag="思维")
                _hb_append(f"主动记忆裁决: 已合并为记忆 #{keep_id} - {content[:60]}")
                return True

        entry = MemoryEntry(
            memory_type=MemoryType.SEMANTIC,
            content=content,
            importance=0.7,
            tags=tags,
        )
        mid = await store.add(entry, actor="decision_executor")
        wake_embedding_worker()
        log(f"AI 主动记忆: 已记住 #{mid}: {content[:80]}", tag="思维")
        _hb_append(f"主动记忆裁决: 已记住 #{mid} - {content[:60]}")
        return True
    except Exception as exc:
        log(f"AI 主动记忆失败: {exc}", "WARNING", tag="思维")
        _hb_append(f"主动记忆裁决: 写入失败（{exc}），未记住 - {content[:60]}")
        return False


async def execute_proactive(mind: Mind, decision: Decision) -> bool:
    """主动发送消息：将指令写入 PFC 短期记忆，然后进入思考循环。"""
    target = decision.target
    content = decision.content
    if not target or not content:
        return False
    scope = normalize_target_scope(mind, target)
    if not scope:
        log(f"PROACTIVE 目标不可路由，已放弃: {target}", "WARNING", tag="思维")
        _hb_append(f"主动消息放弃: 目标 '{target}' 无法解析为可路由会话 - {decision.content[:40]}")
        return False
    if await _target_is_empty_conversation(scope):
        log(f"PROACTIVE 目标为空会话，已放弃: {target}", "WARNING", tag="思维")
        _hb_append(f"主动消息放弃: 目标 '{target}' 从未有过对话（空会话），不主动打扰 - {decision.content[:40]}")
        return False

    if scope in mind._active_scopes:
        log(f"PROACTIVE 跳过（会话回复在飞）: {scope}", "DEBUG", tag="思维")
        return False

    # 主动联系通过检查后才认领同一会话的待办，放弃或取消检查不影响原队列。
    anything = resolve_reply_target(mind, scope) or _build_target_message(scope)
    proactive_prompt = (
        f"你要主动联系 {target}。\n"
        f"原因：{decision.reason or '主动关心'}\n"
        f"你想表达的内容：{content}\n"
        "请用自然的语气表达，不要提及这是系统指令，像朋友一样自然地说话。"
    )
    mind.pfc.add_temporary(
        {"role": "user", "content": proactive_prompt},
        scope=scope,
    )

    log(f"AI 主动消息: target={target}", tag="思维")
    return await run_owned_reply(mind, anything, phase="proactive")


async def _run_action(
    mind: Mind, decision: Decision, messages: list[dict], label: str, **options: Any,
) -> bool:
    """统一记录内部执行终态，保留中断和未确认工具操作的核验线索。"""
    completion: dict[str, Any] = {}
    try:
        output = await mind.reflect(messages, completion=completion, **options)
        reason = str(completion.get("reason") or "unknown")
        if reason == "completed" and not output and any(
            extract_error_text(msg.get("content", ""))
            for msg in completion.get("messages", []) if msg.get("role") == "tool"
        ):
            reason = "工具失败或结果未知"
    except Exception as exc:
        reason = f"执行异常 {exc}"
    ok = reason == "completed"
    result = "执行结束" if ok else f"未确认完成（{reason}），续做前核验已有操作"
    detail = f"{label}{result}: {decision.content[:80]}"
    _hb_append(detail)
    log(detail, "DEBUG" if ok else "WARNING", tag="思维")
    return ok


async def execute_tool_action(mind: Mind, decision: Decision) -> bool:
    """自主执行工具操作：进入思维循环，AI 自主选择并调用工具。"""
    content = decision.content or ""
    if not content:
        return False

    action_prompt = (
        f"你需要执行以下操作：{content}\n"
        f"原因：{decision.reason or '自主决策'}\n"
        "请使用合适的工具完成操作，完成后调用 end_reply。普通正文仅作为内部过程，不会自动发送。"
    )
    target = routable_target(mind, decision.target) if decision.target else None
    can_notify = target is not None and not await _target_is_empty_conversation(target.entity_scope)
    if decision.target:
        action_prompt += (
            f"\n需要告知结果的目标会话：{target.entity_scope}。"
            "需要通知时通过 send_message 发送，核对成功回执后再 end_reply；"
            "无需通知则直接结束，不发送例行核对过程。"
            if can_notify and target is not None else
            "\n指定通知目标不可路由或从未有过对话；仅执行内部操作，不向其他会话发送。"
        )
    messages = (
            mind.char.get_personality_msg()
            + [{"role": "user", "content": action_prompt}]
    )
    return await _run_action(
        mind, decision, messages, "工具操作", adapter_key=target.adapter_key if can_notify and target else "",
        allow_output_tools=not decision.target or can_notify,
    )


async def execute_plan(mind: Mind, decision: Decision) -> bool:
    """执行规划决策：构建规划 prompt 并进入思考循环。"""
    content = decision.content or ""
    if not content:
        return False

    memory_msgs: List[Dict] = []
    if mind.retriever:
        memory_msgs = await mind.retriever.recall(
            [{"role": "user", "content": content}], top_k=3,
        )

    plan_prompt = (
        f"请根据以下规划说明：{content}\n"
        "本轮只创建或推进持久目标，不执行目标中的任务；目标执行由对应的回复或任务循环负责。\n"
        '找目标用 list_goals(view="index")，可直接用返回的 ID、version 和进行中 step_id。'
        "读全文时，已知 ID 用 get_goal，只有完整标题用 list_goals(title=标题)。列表查归档加 include_archived=true。"
        "用 create_goal、update_goal 管理目标，不用 present_plan。\n"
        "与该目标相关的重要产出用 memorize 记录时打上 goal:{goal_id} 标签（替换为实际 goal_id），便于目标视角串联召回。\n"
        "若该规划是反复出现的周期性工作，用 create_task + set_task_schedule 沉淀为自动任务，"
        "不要每次手动重复规划。\n"
        "需要时使用 web_search 搜索相关信息。"
    )
    messages = (
            mind.char.get_personality_msg()
            + memory_msgs
            + [{"role": "user", "content": plan_prompt}]
    )
    return await _run_action(
        mind, decision, messages, "规划", tool_tags=["planning"], extra_blocked_tools={"present_plan"},
    )


async def execute_self_task(mind: Mind, decision: Decision) -> bool:
    """AI 自主执行待办任务：进入思维循环完成任务。"""
    content = decision.content or ""
    if not content:
        return False

    task_prompt = (
        f"你有一个待办任务需要完成：{content}\n"
        "请使用合适的工具完成任务，完成后调用 end_reply。"
    )
    messages = (
            mind.char.get_personality_msg()
            + [{"role": "user", "content": task_prompt}]
    )
    return await _run_action(mind, decision, messages, "自主任务")


async def _target_is_empty_conversation(scope: str) -> bool:
    """目标会话是否为空会话（从未收到过用户消息）。

    与出站层空会话拦截（channel.outbound_guard）同一事实源；无法判定
    （runtime 未就绪/查询失败）按非空处理（fail-open，不误伤正常决策）。
    """
    from agent.channel.outbound_guard import target_has_interaction

    return await target_has_interaction(scope) is False


def normalize_target_scope(mind: Mind, target: str) -> str:
    """把决策目标标识规范化为可路由 scope；无法唯一确定时返回空串。

    决策 target 由 LLM 自由生成，形态不定：规范 scope（user_qq:123 /
    group_qq:456，含 #session 后缀）直接采信；其余形态（旧格式 user_123、
    裸 id、频道前缀 qq:123 及其下划线变体）按已知会话（待回复队列 + 路由
    登记）唯一解析回填类型与频道前缀。无匹配或歧义（同 base id 命中多个
    会话）视为不可路由——由调用方回退队列消费或放弃，不拼出影子会话。
    """
    text = target.strip()
    if not text:
        return ""

    scope_type, adapter, base_id, session_id = parse_entity_scope(text)
    if scope_type and adapter:
        return build_entity_scope(scope_type, adapter, base_id, session_id)

    candidates: set[str] = set()
    for scope in mind.pfc.known_scopes():
        s_type, s_adapter, s_base, s_session = parse_entity_scope(scope)
        if not s_type:
            continue
        if scope_type:
            # 旧格式 user_123：类型明确，按 base id（含子会话）补频道前缀
            if (s_type, s_base) == (scope_type, base_id) and session_id in ("", s_session):
                candidates.add(scope)
        else:
            # 裸 id / qq:123 / qq_123：与已知会话的 base id 或 scope_id 全等命中
            scope_id = f"{s_adapter}:{s_base}"
            if text in (s_base, scope_id) or text.replace("_", ":", 1) == scope_id:
                candidates.add(scope)
    if len(candidates) == 1:
        return candidates.pop()
    return ""


def _coerce_base_id(base_id: str) -> Union[int, str]:
    """数字 base id 归一为 int（频道投递侧普遍按数字 uid 寻址）。"""
    try:
        return int(base_id)
    except ValueError:
        return base_id


def _build_target_message(scope: str, signal: PendingSignal | None = None) -> Everything:
    """按规范 scope 构造投递目标消息（uid/group_id 取 base id，携带频道与子会话）。"""
    scope_type, adapter, base_id, session_id = parse_entity_scope(scope)
    target_id = _coerce_base_id(base_id)
    if scope_type == "group":
        message: Everything = MessageAssistantGroup(group_id=target_id, adapter_key=adapter, session_id=session_id)
    else:
        message = MessageAssistant(uid=target_id, adapter_key=adapter, session_id=session_id)
    if signal:
        message._reply_input_ids = signal.row_ids
        first = min(signal.inputs.values(), key=lambda item: item.received_ns, default=None)
        if first and not first.recovered:
            message._received_ns = first.received_ns
            message._queued_ns = first.queued_ns
        message._reply_recovered = signal.recovered
        message._trace_message_id = signal.message_id
        message._trace_input_preview = signal.preview
        message.reply_reasoning = signal.reply_reasoning
        message.recall_policy = signal.recall_policy
    return message


def routable_target(mind: Mind, target: str) -> Optional[Everything]:
    """规范化决策目标为投递目标（不消费待回复队列）。

    供主动消息、工具操作结果投递等无待回复事实的场景使用。
    """
    scope = normalize_target_scope(mind, target)
    return _build_target_message(scope) if scope else None


def resolve_reply_target(mind: Mind, target: str) -> Optional[Everything]:
    """解析决策目标并精确消费其待回复条目。

    目标先规范化（见 normalize_target_scope）；不可路由或未命中待回复
    队列时返回 None，由调用方回退队列顺序消费（pop_next_reply_target）。
    """
    scope = normalize_target_scope(mind, target)
    if not scope or scope in mind._active_scopes:
        return None
    signal = mind.pfc.get_pending_signal(scope)
    if not mind.pfc.consume_scope_task(scope):
        return None
    return _build_target_message(scope, signal)


async def pop_next_reply_target(mind: Mind) -> Optional[Everything]:
    """从 PFC 取出下一个待回复目标（保留 session_id 传播）。

    跳过正在回复的 scope：盲弹队首会把"活跃会话的新消息"消费掉，
    而该消息本该由在途 think_loop 的轮内合并接管——弹走后周期不再
    触发，消息无人回复。
    """
    for scope, _, _, _ in mind.pfc.peek_all_tasks():
        if scope in mind._active_scopes:
            continue
        scope_type, scope_adapter, _base_id, _session_id = parse_entity_scope(scope)
        if not scope_type or not scope_adapter:
            # 毒丸条目：无法解析或缺少频道前缀的 scope 出站投递不了，留在
            # 队列会让自主循环以 0 退避无限空转——就地清除并告警
            log(f"清除无法路由的待处理条目: scope={scope!r}", "WARNING", tag="思维")
            mind.pfc.consume_scope_task(scope)
            continue
        # 按 scope 精确消费（含未读计数/预览清理），不依赖队首位置
        signal = mind.pfc.get_pending_signal(scope)
        mind.pfc.consume_scope_task(scope)
        return _build_target_message(scope, signal)
    return None
