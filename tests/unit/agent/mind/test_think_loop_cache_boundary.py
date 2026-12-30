"""think_loop 与缓存断点边界集成：链尾断点逐轮移动且不越预算。

（自 llm/test_prompt_cache.py 迁入：think_loop 集成测试归属 mind 目录。）
"""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from helpers.think_loop_fakes import FakeMind, run_think_loop, text_result, tool_result

from agent.context.compressor import CompressionConfig, ContextCompressor
from agent.context.message_schema import normalize_for_send
from agent.context.providers import collect_provider_messages
from agent.llm.prompt_cache import count_breakpoints, decorate_messages
from agent.llm.types import ModelWindow, UsageInfo
from agent.mind.execution.state import ThinkMode
from agent.operation_results import OperationReview, completion_review
from core.context_provider import ContextProviderRegistry, ProviderMeta


def _base() -> list:
    return [
        {"role": "system", "content": "人设", "_layer": "stable"},
        {"role": "user", "content": "昨天说到哪了", "_layer": "conversation"},
    ]


def test_round_cost_matches_complete_request_across_append_replacement_and_tool_changes() -> None:
    from agent.mind.execution.round_context import _RoundCost

    base = _base()
    base.append({"role": "assistant", "reasoning_content": "选择方法", "tool_calls": [{"id": "lookup"}]})
    meter = _RoundCost(base, ContextCompressor.estimate_tokens(base))
    tail = [{"role": "tool", "content": "补充资料"}, {"role": "system", "content": "跨会话通知"}]
    catalog = [{"type": "function", "function": {"name": "lookup"}}]
    expanded = [*catalog, {"type": "function", "function": {"name": "check", "description": "核实" * 50}}]
    for messages, tools in [
        (base, catalog), (base + tail, catalog), (base + tail, expanded),
        ([base[0], {"role": "user", "content": "更正" * 100}, *base[2:]], expanded),
        ([base[0]], []),
    ]:
        assert meter.estimate(messages, tools) == ContextCompressor.estimate_request_tokens(messages, tools)


def _loop_mind() -> FakeMind:
    """第 1 轮工具调用，第 2 轮纯文本独白，第 3 轮 end_reply 收敛。"""
    return FakeMind(
        rounds=[tool_result("", ["recall"]), text_result("想起来了～"),
                tool_result("", ["end_reply"], '{"silent": true}')],
        default_text=None,
    )


def _read_chain() -> list[dict]:
    source = "const MOODS: Mood[] = ['calm', 'happy', 'tender', 'sad', 'hope'];\n" * 8
    chain = []
    for index in range(24):
        chain.extend([
            {"role": "assistant", "tool_calls": [{
                "id": f"read-{index}", "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"file_path": f"{index}.ts"})},
            }]},
            {"role": "tool", "tool_call_id": f"read-{index}", "content": source},
        ])
    return chain


@pytest.mark.parametrize(("submission", "confirmed", "unresolved"), [
    ({"ok": False, "error": "failed"}, "", True),
    ({"ok": True}, "", False),
    ({"status": "accepted", "pending_ids": ["a"]}, "", True),
    ({"status": "accepted", "pending_ids": ["a"]}, "b", True),
    ({"status": "accepted", "pending_ids": ["a"]}, "a", False),
])
async def test_execution_review_survives_real_compression(submission, confirmed, unresolved):
    second = tool_result("", ["inspect_result"])
    second.usage = UsageInfo(prompt_tokens=96_000, cache_read_input_tokens=64_000)
    rounds = [tool_result("", ["start_job"]), second]
    if confirmed:
        rounds.append(tool_result("", ["wait_background_tasks"], json.dumps({"task_id": confirmed})))
    rounds.append(tool_result("", ["end_reply"]))
    mind = FakeMind(rounds=rounds, default_text=None, tool_results={
        "start_job": json.dumps({**submission, "output": "result" * 950}),
        "wait_background_tasks": json.dumps({"ok": True, "reason": "completed", "done": True,
                                            "task_id": confirmed, "task_success": True, "completion_ready": True}),
    })
    mind.compressor = ContextCompressor(
        SimpleNamespace(get_model_window=lambda: ModelWindow(100_000, 0, "context")),
        CompressionConfig(enabled=True, prefix_reuse=False, prepare_ahead=False,
                          min_compressible=4, protect_first_n=1, protect_last_n=2),
    )
    mind.model_invoker.summarize_text = AsyncMock(return_value="工作进度")
    completion = {}
    await run_think_loop(mind, mode=ThinkMode.REFLECT, base_messages=_base(), completion=completion)
    assert mind.compressor.metrics.total_compressions == 1
    assert not any(m.get("tool_call_id") == "tc_start_job" for m in completion["messages"])
    assert completion_review(completion) == OperationReview(len(rounds), unresolved)
    assert all(messages[0] == _base()[0] for messages in mind.sent_messages)


class TestThinkLoopChainBreakpoint:
    @pytest.mark.parametrize("enabled", [True, False])
    async def test_read_results_survive_long_chain_without_context_pressure(self, enabled: bool) -> None:
        chain = _read_chain()
        prefix = deepcopy(chain)
        mind = _loop_mind()
        mind.compressor = ContextCompressor(
            SimpleNamespace(get_model_window=lambda: ModelWindow(200_000, 0, "context")),
            CompressionConfig(enabled=enabled),
        )
        await run_think_loop(mind, chain=chain, base_messages=_base())
        for messages in mind.sent_messages:
            assert messages[2:2 + len(prefix)] == prefix

    @pytest.mark.parametrize(("input_tokens", "enabled", "summaries"), [
        (76_000, True, 0), (100_000, True, 1), (100_000, False, 0),
    ])
    async def test_pressure_cleanup_rechecks_capacity_without_changing_usage(
        self, monkeypatch, input_tokens: int, enabled: bool, summaries: int,
    ) -> None:
        first = tool_result("", ["recall"])
        first.usage = UsageInfo(prompt_tokens=input_tokens, cache_read_input_tokens=70_000)
        mind = FakeMind(rounds=[first, tool_result("", ["end_reply"], '{"silent": true}')])
        mind.compressor = ContextCompressor(
            SimpleNamespace(get_model_window=lambda: ModelWindow(100_000, 0, "context")),
            CompressionConfig(enabled=enabled),
        )
        summarize = AsyncMock(return_value=(_base(), []))
        build_context = Mock(wraps=mind.context.build_execution_context)
        monkeypatch.setattr(mind.context, "build_execution_context", build_context)
        monkeypatch.setattr("agent.mind.execution.round_context._compress_context", summarize)
        monkeypatch.setattr("agent.mind.execution.round_context._precompact_flush", AsyncMock(return_value=False))
        await run_think_loop(mind, chain=_read_chain(), base_messages=_base())
        assert summarize.await_count == summaries
        sent = mind.sent_messages[1]
        if not summaries:
            receipt = next(m for m in sent if m.get("tool_call_id") == "read-0")
            assert (receipt["content"] == ContextCompressor._MICROCOMPACT_PLACEHOLDER) is enabled
            assert f"输入 {input_tokens:,} tokens" in build_context.call_args_list[1].kwargs["cache_hint"]

    async def test_final_budget_protects_interjection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent.mind.execution import round_context

        mind = FakeMind(rounds=[tool_result("", ["end_reply"], '{"silent": true}')])
        mind.compressor = ContextCompressor(
            SimpleNamespace(get_model_window=lambda: ModelWindow(30_000, 0, "context")), CompressionConfig(),
        )
        incoming = "更正 " * 24_000 + "先别执行"
        async def merge(ctx, state) -> bool:
            ctx.tool_chain.append({"role": "user", "content": incoming})
            return True

        summarizer = AsyncMock(return_value=(_base(), []))
        monkeypatch.setattr(round_context, "_merge_new_messages", merge)
        monkeypatch.setattr(round_context, "_compress_context", summarizer)
        monkeypatch.setattr(round_context, "_precompact_flush", AsyncMock(return_value=False))
        await run_think_loop(mind, chain=_read_chain(), base_messages=_base())
        summarizer.assert_awaited_once()
        assert all(m.get("content") != incoming for m in summarizer.await_args.args[2])
        assert sum(m.get("content") == incoming for m in mind.sent_messages[0]) == 1

    async def test_overflow_keeps_unanswered_messages_until_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent.mind.execution import compression
        from agent.mind.execution.state import RoundState

        history = _read_chain()
        incoming = [{"role": "user", "content": str(i)} for i in range(50)]
        incoming.append({"role": "user", "content": "先别执行"})
        ctx = SimpleNamespace(
            mind=SimpleNamespace(compressor=ContextCompressor(SimpleNamespace(), CompressionConfig())),
            current_scope="check", base_messages=_base(), tool_chain=history + incoming,
            active_tools=[], execution_steps=[],
        )
        state = RoundState(pending_start=len(history))
        summarize = AsyncMock(return_value=(_base(), []))
        monkeypatch.setattr(compression, "_compress_context", summarize)
        overflow = RuntimeError("maximum context length exceeded")
        assert await compression._handle_overflow(ctx, state, overflow)
        assert summarize.await_args.args[2] == history
        assert state.pending_start == 0 and ctx.tool_chain == incoming
        assert not await compression._handle_overflow(ctx, state, overflow)
        assert summarize.await_args.args[2] == []
        assert ctx.tool_chain == incoming

    @pytest.mark.parametrize("invalidate", [False, True])
    async def test_prepared_summary_only_commits_matching_history(self, invalidate: bool) -> None:
        from agent.mind.execution.prepared import PreparedSummary
        from agent.mind.execution.state import RoundState, ThinkMode

        mind = FakeMind()
        mind.compressor = ContextCompressor(
            SimpleNamespace(get_model_window=lambda: ModelWindow(100_000, 0, "context")), CompressionConfig(),
        )
        mind.model_invoker.summarize_text = AsyncMock(return_value="已读文件")
        ctx = SimpleNamespace(mind=mind, mode=ThinkMode.REPLY, current_scope="test", base_messages=_base(),
                              tool_chain=_read_chain(), active_tools=[])
        state = RoundState(last_input_tokens=70_000)
        PreparedSummary.start(ctx, state)
        assert state.prepared
        await state.prepared.job
        assert mind.compressor.metrics.total_compressions == 0
        if invalidate:
            ctx.tool_chain[1]["content"] = "原文已修改"
        ctx.tool_chain.append({"role": "user", "content": "继续"})
        result = await state.prepared.take(ctx, ctx.tool_chain)
        if invalidate:
            assert result is None and mind.compressor.metrics.total_compressions == 0
        else:
            assert result and result[1][-1]["content"] == "继续"
            assert mind.compressor.metrics.total_compressions == 0
            from agent.mind.execution.compression import _compress_context
            base, _ = await _compress_context(mind, ctx.base_messages, ctx.tool_chain, "test", prepared=result)
            assert base is result[0] and mind.compressor.metrics.total_compressions == 1
            state.prepared.finish("adopted")
        await state.prepared.close()
        assert mind.compressor.metrics.prepared_adopted == int(not invalidate)
        assert mind.compressor.metrics.prepared_dropped == ({"changed": 1} if invalidate else {})

    async def test_rehydration_cannot_commit_larger_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent.mind.execution import compression

        mind = FakeMind()
        mind.compressor = ContextCompressor(SimpleNamespace(), CompressionConfig())
        base, chain = _base(), _read_chain()
        monkeypatch.setattr(compression, "_rehydrate_recent_files", lambda _: "恢复文件" * 50_000)
        result = await compression._compress_context(mind, base, chain, "test", prepared=(base, []))
        assert result == (base, chain)
        assert mind.compressor.metrics.total_compressions == 0

    async def test_deployment_completion_is_dynamic_state_without_changing_conversation(self, monkeypatch, tmp_path):
        from agent.retrieval.deployment import RetrievalDeployment
        from agent.retrieval.deployment_context import deployment_context
        from core.lifecycle import Lifecycle

        deployment = RetrievalDeployment(tmp_path)
        monkeypatch.setattr(Lifecycle, "get", lambda name: deployment)
        ContextProviderRegistry.register(ProviderMeta(name="retrieval_local", provide_fn=deployment_context))
        prefix = _base()
        wire = normalize_for_send(decorate_messages(prefix, anthropic=True))
        deployment._operation = {"id": "op-1", "action": "up", "status": "running", "phase": "pulling", "started_at": 100.0}
        deployment._progress()
        for scope in ("user_webui:1#main", "user_qq:1"):
            tail = await collect_provider_messages(None, scope)
            assert "pulling" in tail[0]["content"]
            deployment._progress(status="succeeded", phase="done", finished_at=125.0)
            tail = await collect_provider_messages(None, scope)
            assert "已完成" in tail[0]["content"] and "25.0" in tail[0]["content"]
            assert normalize_for_send(decorate_messages([*prefix, *tail], anthropic=True))[:len(prefix)] == wire
            deployment._progress(status="running", phase="pulling")

    async def test_reflect_refresh_preserves_inherited_directory_across_rounds(self, monkeypatch):
        from agent.mind.execution.state import ThinkMode
        from core.entity import EntityRegistry
        for name in ("cache_parent", "cache_added"):
            EntityRegistry.register_tool(name=name, func=lambda: "ok", group="cache_test", meta={"concurrency_safe": True})
        try:
            initial = await EntityRegistry.get_active_tool_schema_by_names(["cache_parent"], native=True)
            selected = await EntityRegistry.get_active_tool_schema_by_names(["cache_added"], native=True)
            mind = FakeMind(rounds=[tool_result("", ["cache_added", "cache_parent"]), tool_result("", ["cache_added"])])
            mind.tool_assembly.tools_version = 0
            monkeypatch.setattr(mind.tool_assembly, "get_active_tool_schemas", AsyncMock(return_value=selected))
            original_invoke = mind.model_invoker.invoke
            catalogs = []
            async def invoke(messages, tools, *args, **kwargs):
                catalogs.append(deepcopy(tools))
                mind.tool_assembly.tools_version += 1
                result = await original_invoke(messages, tools, *args, **kwargs)
                for call in result.tool_calls:
                    kwargs["on_tool_call_ready"](call)
                return result
            monkeypatch.setattr(mind.model_invoker, "invoke", invoke)
            await run_think_loop(mind, mode=ThinkMode.REFLECT, tools=initial, safety_limit=2)
            assert catalogs[0] == initial
            assert catalogs[1] == initial + selected
            receipt = next(m for m in mind.sent_messages[1] if m.get("tool_call_id") == "tc_cache_added")
            error = json.loads(receipt["content"])
            assert error["code"] == "TOOL_UNAVAILABLE" and error["retryable"] is False
            assert "cache_added" in error["error"] and "未执行" in error["error"]
            assert mind.executed_tools == ["cache_parent", "cache_added"]
        finally:
            for name in ("cache_parent", "cache_added"):
                EntityRegistry.unregister(name)

    async def test_async_recall_changes_only_uncached_tail(self) -> None:
        text = ""
        ContextProviderRegistry.register(ProviderMeta(name="memory", provide_fn=lambda scope: text))
        mind = _loop_mind()
        chain = [{"role": "assistant", "content": "查询记忆", "tool_calls": [
            {"id": "recall-1", "type": "function", "function": {"name": "recall", "arguments": "{}"}},
        ]}, {"role": "tool", "tool_call_id": "recall-1", "content": "已找到事实"}]
        prefix = [*_base(), *chain]
        empty = await collect_provider_messages(getattr(getattr(mind, "llm", None), "config", None), "scope")
        assert empty == []
        wire_prefix = normalize_for_send(decorate_messages(prefix, anthropic=True))
        for text in ("补充事实一", "补充事实一\n补充事实二", ""):
            tail = await collect_provider_messages(getattr(getattr(mind, "llm", None), "config", None), "scope")
            messages = decorate_messages([*prefix, *tail], anthropic=True)
            assert normalize_for_send(messages)[:len(prefix)] == wire_prefix
            assert all(not m.get("cache_control") for m in messages[len(prefix):])
            assert [m["content"] for m in tail] == ([text] if text else [])

    async def test_think_loop_never_marks_messages(self, anything, deliver_mock) -> None:
        """think_loop 不再触碰断点：发送给 invoker 的消息零 cache_control，
        装饰统一发生在真实 invoke 内（本 fake 绕过了它）。"""
        mind = _loop_mind()
        base = _base()
        await run_think_loop(mind, anything=anything, base_messages=base)
        assert len(mind.sent_messages) == 2
        for messages in mind.sent_messages:
            assert count_breakpoints(messages) == 0
        # 共享的 base 消息不被任何装饰改写
        assert all("cache_control" not in m for m in base)

    async def test_invoker_boundary_decorates_by_layer(self, anything) -> None:
        """发送边界集成：管线输出的层标签经 decorate_messages 正确落锚点
        （模拟 invoke 内的装饰调用）。"""
        mind = _loop_mind()
        base = _base()
        await run_think_loop(mind, anything=anything, base_messages=base)
        # 第 2 轮（链非空）：边界装饰 = stable 末 + 历史末 + 链尾 = 3 个
        round2 = mind.sent_messages[1]
        decorated = decorate_messages(round2, anthropic=True)
        bp = [m for m in decorated if m.get("cache_control")]
        assert len(bp) == 3
        assert bp[0]["_layer"] == "stable"
        assert bp[1]["_layer"] == "conversation"
        assert bp[2].get("_layer") is None  # 链尾（exec_context 前）
        # 原消息不被改写
        assert count_breakpoints(round2) == 0
