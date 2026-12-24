"""缓存命中状态行（exec_context 注入）单元测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.llm import UsageInfo
from agent.mind.execution.state import RoundState
from agent.mind.execution.usage import _cache_status_hint, _emit_context_usage


def _state(**kwargs) -> RoundState:
    state = RoundState()
    state.record_usage(UsageInfo(**{"prompt_tokens": 22819, "cache_read_input_tokens": 22784, **kwargs}))
    return state


@pytest.mark.parametrize(("threshold", "percent"), [(0, None), (1000, 10.0)])
async def test_cache_miss_and_effort_are_visible_without_a_known_window(monkeypatch, threshold, percent):
    from agent.hooks_llm.runtime import HookRuntime
    from agent.messages import build_entity_scope
    from core.event_bus import event_bus
    from core.stream_events import EVENT_CONTEXT_USAGE

    mind = SimpleNamespace(compressor=SimpleNamespace(threshold_tokens=lambda: threshold),
                           model_invoker=SimpleNamespace(get_context_length=lambda: threshold * 2))
    ctx = SimpleNamespace(mind=mind, current_scope=build_entity_scope("user", "webui", "usage"))
    emit = AsyncMock()
    monkeypatch.setattr(event_bus, "emit", emit)
    await _emit_context_usage(ctx, _state(prompt_tokens=100, cache_read_input_tokens=0), "low")
    event, data = emit.await_args.args
    assert event == EVENT_CONTEXT_USAGE and data["percent"] == percent and data["tokens"] == 100
    assert data["cache_observable"] and data["cache_hit_rate"] == 0 and data["reasoning_effort"] == "low"
    assert data["tokens_estimated"] is False

    runtime = HookRuntime(mind)
    forward = AsyncMock()
    monkeypatch.setattr(runtime, "_forward", forward)
    await runtime._on_context_pressure(data)
    if threshold:
        forward.assert_awaited_once_with("context_pressure", data)
    else:
        forward.assert_not_awaited()


async def test_missing_input_estimates_current_messages_and_tools_without_reusing_old_usage(monkeypatch) -> None:
    from agent.context.compressor import ContextCompressor
    from core.event_bus import event_bus

    mind = SimpleNamespace(compressor=SimpleNamespace(threshold_tokens=lambda: 20000),
                           model_invoker=SimpleNamespace(get_context_length=lambda: 30000))
    tools = [{"type": "function", "function": {"name": "check", "description": "catalog"}}]
    ctx = SimpleNamespace(mind=mind, current_scope="demo", base_messages=[], tool_chain=[], active_tools=tools)
    current = [{"role": "user", "content": "current"}, {"role": "system", "content": "dynamic"}]
    state = _state()
    state.record_usage(None)
    emit = AsyncMock()
    monkeypatch.setattr(event_bus, "emit", emit)
    await _emit_context_usage(ctx, state, fallback=current)
    _, payload = emit.await_args.args
    assert payload["tokens_estimated"] and not payload["cache_observable"]
    assert payload["tokens"] == ContextCompressor.estimate_request_tokens(current, tools)
    assert payload["tokens"] > ContextCompressor.estimate_tokens(current)
    assert state.last_input_tokens == 22819


class TestCacheStatusHint:
    def test_renders_rate_and_real_tokens(self) -> None:
        """有真实用量且可观测：渲染命中率与 read/输入 tokens。"""
        hint = _cache_status_hint(_state())
        assert hint.startswith("[缓存] 上轮命中 99.8%")
        assert "read 22,784 / 输入 22,819 tokens" in hint

    def test_creation_tokens_shown_when_present(self) -> None:
        """Anthropic 显式缓存写入量非零时附带写入信息。"""
        hint = _cache_status_hint(_state(prompt_tokens=24000, cache_creation_input_tokens=1024))
        assert "写入 1,024" in hint

    def test_suppressed_without_real_usage(self) -> None:
        """首轮/压缩后重置轮（last_input_tokens=0）不注入。"""
        state = _state()
        state.last_input_tokens = 0
        assert _cache_status_hint(state) == ""

    def test_missing_usage_clears_cache_without_losing_compression_anchor(self) -> None:
        for missing in (None, UsageInfo(), UsageInfo(prompt_tokens=24000, cache_observable=False)):
            state = _state()
            state.record_usage(missing)
            assert state.last_input_tokens == (24000 if missing and missing.prompt_tokens else 22819)
            assert state.last_cache_usage is None
            assert _cache_status_hint(state) == ""
            state.record_usage(UsageInfo(prompt_tokens=100, cache_read_input_tokens=0))
            assert "上轮命中 0.0%" in _cache_status_hint(state)

    def test_exclusive_caliber_shows_normalized_input(self) -> None:
        """prompt 不含缓存口径：输入占用为归一后的 total_input（含缓存读/写）。"""
        hint = _cache_status_hint(_state(
            prompt_tokens=300, cache_read_input_tokens=700, prompt_includes_cache=False,
        ))
        assert "read 700 / 输入 1,000 tokens" in hint

    def test_config_disabled(self, monkeypatch) -> None:
        """配置关闭时不注入。"""
        from core import config as config_mod
        monkeypatch.setattr(config_mod, "get_config_bool", lambda *a, **k: False)
        # execution.usage 内为函数内延迟导入，打点对模块属性同样生效
        assert _cache_status_hint(_state()) == ""
