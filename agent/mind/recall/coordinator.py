"""首轮召回流程，准备事实并交由上下文层组装。

模型在来信点名一个已登记任务时可见原始回执的只读查询方法。
仅命中时增加一行动态导航，无额外模型调用或磁盘读取，稳定前缀不变。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Optional

from agent.context.observation import observe_preparation
from agent.context.preparation import model_context
from agent.judgment.evidence import latest_user_text
from agent.memory import recall_context  # noqa: F401
from agent.memory.recall_policy import current_recall_policy
from agent.messages import CharType

if TYPE_CHECKING:
    from agent.judgment.reply_effort import ReplyEffortPlan
    from agent.messages import Everything
    from agent.mind.mind import Mind


@observe_preparation
async def prepare_recollection(
        mind: "Mind",
        conversation_list: Optional[List[Dict]] = None,
        anything: Optional["Everything"] = None,
        *,
        lean: bool = False,
        reply_effort: ReplyEffortPlan | None = None,
) -> List[Dict]:
    """按当前会话准备召回材料，交由上下文层组装。

    Args:
        conversation_list: 外部传入的对话历史（Introspection 场景）。
            若为 None，内部自动从 DB 获取最新对话。
        anything: 消息对象，用于确定对话 scope。
        lean: 仅保留人设、工具与永久记忆，跳过环境和语义检索；内部任务
            经工具按需取数，共享稳定前缀。计划状态由动态提供者负责。
    """
    # 若未传入对话历史，从 DB 实时获取
    if conversation_list is None:
        conversation_list = await mind.conversation_data.get_conversation_record_by_everything(anything) if anything else []

    entity_scope = anything.entity_scope if anything else ""
    current_adapter = getattr(anything, "adapter_key", "") or ""
    from agent.context.inputs import RecollectionInputs
    from agent.memory.access import effective_mode, observe_inputs

    pending = frozenset(m["_source"]["id"] for m in conversation_list if m.get("_source", {}).get("pending"))
    if pending:
        await observe_inputs(entity_scope, pending)

    inputs = RecollectionInputs(recall_level="off")
    if effective_mode(entity_scope) != "off":
        inputs = await mind.recollection.collect(
            conversation_list, anything, scope=entity_scope, adapter=current_adapter, lean=lean,
            reply_effort=reply_effort,
        )
        if effective_mode(entity_scope) == "off":
            inputs = RecollectionInputs(recall_level="off")
    if (not lean and anything and inputs.recall_level in {"fast", "deep"}
            and not current_recall_policy(entity_scope).tags):
        incoming = anything.text_content if anything.char_type == CharType.USER else latest_user_text([
            msg for msg in conversation_list if msg.get("_source", {}).get("id") in anything._reply_input_ids
        ])
        name = mind.heartbeat_engine.task_registry.mentioned_name(incoming) if incoming else ""
        if name:
            hint = (f'[任务原件] {name} 的执行结果、登记文件版本和送达回执可查 task_history(task_name="{name}")。'
                    '若未加载，调用 list_entity_methods(group="memory", method="task_history")。')
            inputs.recall_notice = "\n".join(filter(None, (inputs.recall_notice, hint)))
    from agent.mind.model_route import execution_client
    models_summary, direct_vision = model_context(execution_client(mind.models), mind.models.llm_manager)
    return await mind.context.preparation.build_recollection(
        inputs, conversation_list, anything,
        persona_parts=[msg["content"] for msg in mind.char.get_personality_msg() if msg.get("content")],
        models_summary=models_summary, direct_vision=direct_vision, lean=lean,
    )
