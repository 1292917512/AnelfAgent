"""上下文缓存预热的发送边界规整回归测试。

锁定修复：prewarm 曾直接把带 _layer 标签的消息发给供应商（decorate 后
未经 normalize_for_send），内部分类标签泄露可能导致严格校验端点 400。
本测试断言 chat_stream 收到的消息已剥离 _layer。
"""

from __future__ import annotations

from typing import List
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.config import MindConfig
from agent.context.cache_stats import cache_usage_tracker
from agent.context.prefix_guard import prefix_guard
from agent.context.prewarm import prewarm_scope_cache
from agent.llm.prompt_cache import session_cache_key
from agent.llm.scope_usage import current_usage_scope
from agent.llm.types import ChatStreamDelta, UsageInfo
from agent.messages import build_entity_scope
from agent.mind.mind import Mind


def _fake_llm_client(sent: List[dict]) -> MagicMock:
    """构造 LLMClient 替身：chat_stream 捕获收到的 messages。"""
    from agent.llm.llm_client import LLMClient

    client = MagicMock(spec=LLMClient)
    client.config = MagicMock()
    client.config.litellm_model = "anthropic/claude-test"
    client.config.api_type = "anthropic"
    client.config.model = "claude-test"

    async def _stream(messages, *, options=None, tools=None, tool_choice=None, request_observer=None):
        assert request_observer.cache_key == session_cache_key(current_usage_scope())
        assert options == {"max_tokens": 1}
        sent.extend(messages)
        yield ChatStreamDelta(usage=UsageInfo(prompt_tokens=1200, completion_tokens=1))

    client.chat_stream = _stream
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,scope_id,topic", [
    ("user", "test:u1", ""), ("user", "webui:web_user#c1", "c1"), ("group", "irc:~id:%23room#id", "id"),
])
async def test_prewarm_strips_layer_tags(monkeypatch, kind, scope_id, topic) -> None:
    sent: List[dict] = []
    mind = MagicMock(spec=Mind)
    mind.retriever = None  # 跳过永久块检索
    mind.llm_manager = None
    mind.config = MindConfig(llm_timeout=60)

    async def _layered(*a, **k):
        return ("人设", "工具说明", "便签")

    mind.context = MagicMock()
    mind.char = MagicMock()
    mind.context.preparation.build_layers = _layered
    mind.conversation_data = MagicMock()
    mind.conversation_data.get_conversation_summary = AsyncMock(return_value=None)
    mind.conversation_data.get_conversation_record_by_everything = AsyncMock(return_value=[])

    # build_llm_context 返回带 _layer 标签的消息（真实管线行为）
    expected = build_entity_scope(kind, "", scope_id)
    caller_scope = current_usage_scope()

    async def _build_context(**kwargs):
        assert current_usage_scope() == expected
        assert kwargs["anything"].session_id == topic
        assert kwargs["anything"].scope_id == scope_id
        return [
            {"role": "system", "content": "人设", "_layer": "stable"},
            {"role": "user", "content": "你好", "_layer": "conversation"},
        ]

    mind.tool_assembly = MagicMock()
    mind.context.build_llm_context = _build_context
    mind.tool_assembly.get_active_tool_schemas = AsyncMock(return_value=[])
    mind.llm = _fake_llm_client(sent)

    await prewarm_scope_cache(
        kind, scope_id, context=mind.context, char=mind.char,
        models_summary="", direct_vision=False, retriever=None,
        conversation_data=mind.conversation_data, client=mind.llm,
        get_tools=mind.tool_assembly.get_active_tool_schemas, timeout=mind.config.llm_timeout * 20,
    )

    assert current_usage_scope() == caller_scope
    assert mind.conversation_data.get_conversation_record_by_everything.await_args.kwargs == {"schedule_fold": False}
    assert cache_usage_tracker.last(kind="prewarm")["total_input_tokens"] == 1200
    assert prefix_guard.take_prewarm(expected).ready_at > 0
    assert prefix_guard.take_prewarm(expected) is None
    assert sent, "chat_stream 应被调用"
    for msg in sent:
        assert "_layer" not in msg, f"_layer 标签不应泄露给供应商: {msg}"


@pytest.mark.asyncio
async def test_prewarm_no_llm_client_noop(monkeypatch) -> None:
    """llm 非 LLMClient 时预热静默退出，不抛异常。"""
    mind = MagicMock(spec=Mind)
    mind.retriever = None
    mind.llm_manager = None
    mind.config = MindConfig()

    async def _layered(*a, **k):
        return ("", "", "")

    mind.context = MagicMock()
    mind.char = MagicMock()
    mind.context.preparation.build_layers = _layered
    mind.conversation_data = MagicMock()
    mind.conversation_data.get_conversation_summary = AsyncMock(return_value=None)
    mind.conversation_data.get_conversation_record_by_everything = AsyncMock(return_value=[])

    async def _build_context(**kwargs):
        return [{"role": "system", "content": "x", "_layer": "stable"}]

    mind.tool_assembly = MagicMock()
    mind.context.build_llm_context = _build_context
    mind.llm = None  # 非 LLMClient

    # 不应抛异常
    await prewarm_scope_cache(
        "user", "test:u1", context=mind.context, char=mind.char,
        models_summary="", direct_vision=False, retriever=None,
        conversation_data=mind.conversation_data, client=mind.llm,
        get_tools=mind.tool_assembly.get_active_tool_schemas, timeout=mind.config.llm_timeout * 20,
    )
