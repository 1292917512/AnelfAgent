"""折叠后的上下文缓存预热，复用正式构建与发送规整路径。

模型可见：使用目标会话的新摘要、历史和工具目录，不引入新指令，也不分派工具。
Token 影响：最多请求一个输出 token，单独记录预热的输入开销。
缓存影响：按目标会话派生缓存键，过期前缀不再发出，观察随后的真实首轮。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from agent.context.assembly import ContextAssembly
from agent.context.cache_stats import cache_usage_tracker
from agent.context.message_schema import normalize_for_send
from agent.context.prefix_guard import prefix_guard
from agent.llm import ChatModel
from agent.llm.admission import maintenance_requests
from agent.llm.llm_client import LLMClient
from agent.llm.prompt_cache import decorate_messages, is_anthropic_wire, session_cache_key
from agent.llm.request_observation import RequestObservation
from agent.llm.scope_usage import bind_usage_scope, current_stats, reset_usage_scope
from agent.llm.types import UsageInfo
from agent.memory.memory_retriever import MemoryRetriever
from agent.messages import CharacterAgent
from agent.storage.data_center import ConversationData
from core.conversation_scope import bind_scope, reset_scope
from core.log import log


async def prewarm_scope_cache(
    scope_type: str, scope_id: str, *, context: ContextAssembly, char: CharacterAgent,
    models_summary: str, direct_vision: bool, retriever: MemoryRetriever | None,
    conversation_data: ConversationData, client: ChatModel,
    get_tools: Callable[..., Awaitable[list[dict]]], timeout: float,
) -> None:
    """以会话的新前缀和工具目录执行一次有界预热调用。"""
    from agent.messages import Everything, EverythingGroup, parse_scope_id

    if not isinstance(client, LLMClient):
        return
    adapter, base_id, session_id = parse_scope_id(scope_id)
    anything: Everything
    if scope_type == "group":
        anything = EverythingGroup(group_id=base_id, adapter_key=adapter, session_id=session_id)
    else:
        anything = Everything(uid=base_id, adapter_key=adapter, session_id=session_id)
    entity_scope = anything.entity_scope

    record = prefix_guard.begin_prewarm(entity_scope, client.config.model)
    scope_token = bind_scope(entity_scope)
    usage_token = bind_usage_scope(entity_scope)
    observer = RequestObservation(capture_fields=False)
    try:
        observer.cache_key = session_cache_key(entity_scope)
        async with asyncio.timeout(timeout):
            # 预热只读快照，不在读取历史时再次调度折叠。
            permanent_text = ""
            if retriever is not None:
                pinned = await retriever.load_permanent_pins()
                pin_msgs = await retriever.format_results(pinned) if pinned else []
                permanent_text = str(pin_msgs[0]["content"]) if pin_msgs else ""
            layered = await context.preparation.build_layers(
                [msg["content"] for msg in char.get_personality_msg() if msg.get("content")],
                entity_scope, models_summary, permanent_text, direct_vision=direct_vision,
            )
            summary_row = await conversation_data.get_conversation_summary(anything)
            conversation = await conversation_data.get_conversation_record_by_everything(anything, schedule_fold=False)
            messages = await context.build_llm_context(
                persona_text=layered[0], tools_text=layered[1], context_text=layered[2],
                memory_msgs=[], anything=anything, adapter_key=adapter, summary_row=summary_row,
                prefetched_conversation=conversation, scope=entity_scope,
            )
            tools = await get_tools(adapter, scope=entity_scope)
            if record.superseded:
                return
            api_type = client.config.api_type or ""
            messages = normalize_for_send(decorate_messages(
                messages, anthropic=is_anthropic_wire(client.config.litellm_model or "", api_type), api_type=api_type,
            ))
            usage: UsageInfo | None = None
            with maintenance_requests():
                async for delta in client.chat_stream(
                    messages, options={"max_tokens": 1}, tools=tools or None, request_observer=observer,
                ):
                    if delta.usage is not None:
                        usage = delta.usage
            record.model = observer.model or client.config.model
            record.ready_at = time.monotonic()
            protocol = observer.protocol.value if observer.protocol else ""
            if usage:
                cache_usage_tracker.record(usage, kind="prewarm", model=record.model, protocol=protocol, phase="fold")
                if (stats := current_stats()) is not None:
                    stats.record(entity_scope, usage)
            else:
                cache_usage_tracker.record_missing(kind="prewarm", model=record.model, protocol=protocol, phase="fold")
            log(f"折叠后缓存预热完成 [{entity_scope}] model={record.model} msgs={len(messages)} "
                f"tools={len(tools or [])} 输入={usage.total_input_tokens if usage else '不可观测'}",
                "DEBUG", tag="缓存")
    finally:
        reset_usage_scope(usage_token)
        reset_scope(scope_token)
        observer.settle_usage(entity_scope)
