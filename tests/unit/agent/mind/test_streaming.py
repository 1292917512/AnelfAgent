"""B1 流式内核测试：增量聚合 / on_delta 上报 / 失败回退非流式。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import List
from unittest.mock import AsyncMock

import litellm
import pytest

from agent.llm.llm_client import LLMClient, LLMClientConfig
from agent.llm.llm_manager import LLMManager
from agent.llm.types import ChatResult, ChatStreamDelta, LLMCallAborted, ToolCall, UsageInfo
from agent.mind.llm_invoker import ModelInvoker


def _fake_stream_client(deltas: List[ChatStreamDelta], raise_mid: bool = False):
    """构造绕过 __init__ 的 LLMClient 替身（isinstance 检查通过）。"""
    client = object.__new__(LLMClient)
    client.config = SimpleNamespace(model="fake-stream", name="fake")

    async def chat_stream(messages, *, options=None, tools=None, tool_choice=None, request_observer=None):
        if request_observer:
            from agent.llm.protocol import ChatProtocol
            await request_observer.record({"model": "first", "reasoning_effort": "high"}, ChatProtocol.CHAT_COMPLETIONS, "openai")
        for i, d in enumerate(deltas):
            if raise_mid and i == 1:
                raise RuntimeError("流式中途断开")
            yield d

    client.chat_stream = chat_stream
    return client


def _mind_stub(client) -> SimpleNamespace:
    mind = SimpleNamespace(
        llm=client,
        config=SimpleNamespace(llm_timeout=30),
    )
    mind.model_invoker = ModelInvoker(mind)
    return mind


@pytest.mark.parametrize("window_first", [False, True])
def test_model_budgets_follow_live_model_and_configuration(monkeypatch, window_first):
    first, second = _fake_stream_client([]), _fake_stream_client([])
    first.config = SimpleNamespace(litellm_model="first", context_window=100, max_tokens=20)
    second.config = SimpleNamespace(litellm_model="second", context_window=300, max_tokens=40)
    metadata = {"first": {"max_input_tokens": 200, "max_output_tokens": 25}, "second": {}}
    monkeypatch.setattr(LLMClient, "get_model_info", staticmethod(lambda model: metadata[model]))
    runtime = _mind_stub(first)
    invoker = runtime.model_invoker

    def budgets():
        if window_first:
            return invoker.get_context_length(), invoker.get_max_output()
        output = invoker.get_max_output()
        return invoker.get_context_length(), output

    assert budgets() == (200, 20)
    assert invoker.get_model_window().source == "input"
    runtime.llm = second
    assert budgets() == (300, 40)
    assert invoker.get_model_window().source == "context"
    second.config.context_window, second.config.max_tokens = 500, 60
    assert budgets() == (500, 60)
    runtime.llm = first
    first.config.max_tokens = 0
    assert budgets() == (200, 25)


@pytest.mark.parametrize(("stop", "expected"), [
    ("cancel", asyncio.CancelledError), ("abort", LLMCallAborted), ("timeout", TimeoutError),
])
async def test_stream_drains_pending_read_before_return(stop, expected):
    client = _fake_stream_client([])
    mind = _mind_stub(client)
    started, closed, abort = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stream(*args, **kwargs):
        try:
            started.set()
            await asyncio.Event().wait()
            yield ChatStreamDelta(content="late")
        finally:
            await asyncio.sleep(0)
            closed.set()

    client.chat_stream = stream
    mind.config.llm_timeout = .05 if stop == "timeout" else 3
    task = asyncio.create_task(mind.model_invoker.chat_stream_once([], None, abort_event=abort))
    await asyncio.wait_for(started.wait(), 1)
    if stop == "abort":
        abort.set()
    elif stop == "cancel":
        task.cancel()
    with pytest.raises(expected):
        await task
    assert closed.is_set()


@pytest.mark.parametrize("stream", [True, False])
async def test_route_uses_task_client_for_budget_and_dispatch(tmp_path, monkeypatch, stream):
    from agent.mind.model_route import task_model
    from core.conversation_scope import bind_scope, reset_scope

    primary, worker = (LLMClient(LLMClientConfig(name=name, model=name, context_window=window))
                       for name, window in [("main", 64000), ("worker", 32000)])
    manager = LLMManager(str(tmp_path / "models.json"))
    manager._clients = {"main": primary, "worker": worker}
    runtime = _mind_stub(primary)
    runtime.llm_manager = manager
    runtime.config = SimpleNamespace(llm_timeout=10, llm_max_retries=0, log_ai_output=False)
    monkeypatch.setattr(LLMClient, "get_model_info", staticmethod(lambda name: {}))
    calls = []

    async def send(label, **kwargs):
        calls.append((label, kwargs["options"]))
        return ChatResult(content=label, model=label)

    def setup(client):
        async def chunks(messages, **kwargs):
            yield ChatStreamDelta(content=(await send(client.config.name, **kwargs)).content)

        client.chat_stream = chunks
        client.chat = lambda messages, **kwargs: send(client.config.name, **kwargs)

    setup(primary)
    setup(worker)

    async def run(scope, model_id):
        options = {"_model_id": model_id, "temperature": 0.4}
        token = bind_scope(scope)
        try:
            with task_model(scope, options):
                await asyncio.sleep(0)
                budget = runtime.model_invoker.get_context_length()
                result = await runtime.model_invoker.invoke([], None, options=options, stream=stream, purpose="reflect")
                assert options["_model_id"] == model_id
                return budget, result.content
        finally:
            reset_scope(token)

    assert await asyncio.gather(run("reflect:one", "worker"), run("reflect:two", "missing")) == [
        (32000, "worker"), (64000, "main"),
    ]
    assert runtime.model_invoker.get_context_length() == 64000
    worker.config.enabled = False
    assert await run("reflect:three", "worker") == (64000, "main")
    assert len(calls) == 3 and all(options == {"temperature": 0.4} for _, options in calls)


@pytest.mark.parametrize("failure", ["timeout", "length", "recovered"])
async def test_unlimited_rounds_bound_repeated_provider_failures(anything, failure):
    from helpers.think_loop_fakes import FakeMind, end_reply_result, run_think_loop, tool_result

    from core.config import ConfigManager

    ConfigManager.set("llm_stream_enabled", False)
    mind = FakeMind()
    incomplete = tool_result("", ["send_message"])
    incomplete.finish_reason = "length"
    script = {
        "timeout": [TimeoutError(), TimeoutError()],
        "length": [incomplete] * 5,
        "recovered": [TimeoutError(), tool_result("", ["recall"]), TimeoutError(), end_reply_result()],
    }[failure]
    invoke = AsyncMock(side_effect=script)
    mind.model_invoker.invoke = invoke
    completion = {}
    await run_think_loop(mind, anything=anything, safety_limit=0, completion=completion)
    assert completion["reason"] == ("completed" if failure == "recovered" else "failed")
    assert invoke.await_count == len(script) and not any(c.kwargs["stream"] for c in invoke.await_args_list)
    assert "send_message" not in mind.executed_tools


class TestStreamAggregation:
    async def test_uses_current_model_and_session_options(self):
        first = _fake_stream_client([ChatStreamDelta(content="first")])
        second = _fake_stream_client([])
        requests = []

        async def next_stream(messages, *, options=None, tools=None, tool_choice=None):
            requests.append(options)
            yield ChatStreamDelta(content="second")

        second.chat_stream = next_stream
        mind = _mind_stub(first)
        invoker = mind.model_invoker
        assert (await invoker.chat_stream_once([], None)).content == "first"

        mind.llm = second
        invoker.session_params = {"temperature": 0.2}
        supplied = {"temperature": 0.8, "max_tokens": 200}
        assert (await invoker.chat_stream_once([], None, options=supplied)).content == "second"
        assert requests == [{"temperature": 0.2, "max_tokens": 200}]
        assert supplied == {"temperature": 0.8, "max_tokens": 200}

    async def test_content_and_reasoning_aggregated(self):
        deltas = [
            ChatStreamDelta(content="你"),
            ChatStreamDelta(content="好", reasoning_content="想"),
            ChatStreamDelta(content="吗", reasoning_content="想", finish_reason="stop",
                            usage=UsageInfo(prompt_tokens=10, completion_tokens=3, total_tokens=13)),
        ]
        mind = _mind_stub(_fake_stream_client(deltas))
        received: List[tuple] = []

        async def on_delta(delta: str, reasoning: bool):
            received.append((delta, reasoning))

        result = await mind.model_invoker.chat_stream_once(
            [{"role": "user", "content": "hi"}], None, on_delta=on_delta,
        )
        assert result.content == "你好吗"
        assert result.reasoning_content == "想想"
        assert result.finish_reason == "stop"
        assert result.usage.total_tokens == 13
        assert ("你", False) in received and ("想", True) in received

    async def test_native_responses_output_reaches_execution_result(self):
        output = [{"type": "reasoning", "id": "rs_1", "encrypted_content": "secret"}]
        mind = _mind_stub(_fake_stream_client([
            ChatStreamDelta(responses_output=output, finish_reason="stop"),
        ]))
        result = await mind.model_invoker.chat_stream_once([], None)
        assert result.responses_output == output

    def test_tool_call_raw_is_wire_format(self):
        """流式 tool_calls 的 raw 必须是完整线格式（think_loop 拼装 assistant 历史依赖）。"""
        tcs = LLMClient._complete_tool_buffers({
            0: {"id": "call_abc", "name": "read_file", "arguments": ['{"path":', '"a"}']},
        })
        raw = tcs[0].raw
        assert raw["id"] == "call_abc"
        assert raw["type"] == "function"
        assert raw["function"]["name"] == "read_file"
        assert raw["function"]["arguments"] == '{"path":"a"}'

    async def test_tool_calls_collected(self):
        tc = ToolCall(id="c1", name="read_file", arguments="{}")
        deltas = [ChatStreamDelta(tool_calls=[tc], finish_reason="tool_calls")]
        mind = _mind_stub(_fake_stream_client(deltas))
        result = await mind.model_invoker.chat_stream_once([], None)
        assert len(result.tool_calls) == 1
        assert result.tool_calls[0].name == "read_file"

    async def test_no_delta_callback_ok(self):
        mind = _mind_stub(_fake_stream_client([ChatStreamDelta(content="x")]))
        result = await mind.model_invoker.chat_stream_once([], None)
        assert result.content == "x"


class TestStreamFallback:
    @pytest.mark.parametrize("missing_finish", [False, True])
    async def test_invalid_tool_stream_recovers_once_before_tool_dispatch(self, missing_finish: bool) -> None:
        client = _fake_stream_client([])

        async def chunks():
            if missing_finish:
                func = SimpleNamespace(name="send", arguments='{"text":"x"}')
                call = SimpleNamespace(index=0, id="a", function=func)
                delta = SimpleNamespace(content="准备操作", tool_calls=[call])
                yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])
                return
            for ident, name, part in [("a", "read", '{"text":'), ("b", "send", '"x"}')]:
                func = SimpleNamespace(name=name, arguments=part)
                call = SimpleNamespace(index=0, id=ident, function=func)
                delta = SimpleNamespace(tool_calls=[call])
                yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)])
            yield SimpleNamespace(choices=[SimpleNamespace(delta=None, finish_reason="tool_calls")])

        client.chat_stream = lambda *a, **kw: LLMClient._iter_stream(chunks(), {})
        recovered = ToolCall.from_function("c", "read", '{"text":"x"}')
        client.chat = AsyncMock(return_value=ChatResult(content="", tool_calls=[recovered], finish_reason="tool_calls"))
        mind = _mind_stub(client)
        mind.config = SimpleNamespace(llm_timeout=30, log_ai_output=False)
        mind.llm_manager = None
        early: list[ToolCall] = []
        result = await mind.model_invoker.invoke(
            [{"role": "user", "content": "read x"}], None, stream=True, on_tool_call_ready=early.append,
        )
        client.chat.assert_awaited_once()
        assert early == []
        assert result.content == ""
        assert result.tool_calls == [recovered]

    async def test_mid_stream_failure_falls_back(self, monkeypatch):
        """流式中途失败 → invoke(stream=True) 回退非流式。"""
        client = _fake_stream_client(
            [ChatStreamDelta(content="半截"), ChatStreamDelta(content="丢弃")],
            raise_mid=True,
        )
        fallback_result = ChatResult(content="完整结果", finish_reason="stop")

        captured = {}
        mind = _mind_stub(client)
        mind.config = SimpleNamespace(llm_timeout=30, log_ai_output=False)
        mind.llm_manager = None

        async def fake_retry(messages, tools, *, tool_choice=None, request, previous_failure=None, purpose, request_observer):
            from agent.llm.protocol import ChatProtocol
            assert request_observer.reasoning_effort == "high"
            await request_observer.record({"model": "fallback", "reasoning": {"effort": "low"}}, ChatProtocol.RESPONSES, "openai")
            captured["called"] = True
            assert purpose == "reply"
            assert request.client is client
            assert previous_failure[0] is client
            assert isinstance(previous_failure[1], RuntimeError)
            return fallback_result

        mind.model_invoker.chat_with_retry = fake_retry
        monkeypatch.setattr("agent.mind.llm_invoker.normalize_for_send", lambda m: m)
        monkeypatch.setattr("agent.mind.llm_invoker.context_audit", SimpleNamespace(
            record_exchange=lambda **kw: asyncio.sleep(0)))

        result = await mind.model_invoker.invoke(
            [{"role": "user", "content": "hi"}], None, stream=True,
        )
        assert captured.get("called")
        assert result.content == "完整结果"
        assert result.reasoning_effort == "low"

    @pytest.mark.parametrize("manager_mode", ["enabled", "disabled", "absent"])
    @pytest.mark.parametrize("error_type,message", [
        (litellm.BadRequestError, "Input text data may contain inappropriate content."),
        (litellm.BadRequestError, "invalid parameter"),
        (litellm.AuthenticationError, "invalid api key"),
    ])
    async def test_nonretryable_stream_failure_is_not_resent(
        self, tmp_path, monkeypatch, manager_mode, error_type, message,
    ):
        """同次失败不重发；每个新调用仍先选主模型，禁用回退时保留原异常。"""
        primary = LLMClient(LLMClientConfig(name="selected", model="selected-model"))
        fallback = LLMClient(LLMClientConfig(name="backup", model="backup-model"))
        failure = error_type(message, model=primary.config.model, llm_provider="openai")
        stream_requests = []

        async def rejected_stream(messages, **kwargs):
            stream_requests.append(messages)
            raise failure
            yield  # pragma: no cover - async generator protocol

        primary.chat_stream = rejected_stream
        primary.chat = AsyncMock(side_effect=AssertionError("不可重试的主请求被重复发送"))
        fallback.chat = AsyncMock(return_value=ChatResult(content="done", model=fallback.config.model))
        manager = LLMManager(str(tmp_path / "llm.json"))
        manager._clients = {"selected": primary, "backup": fallback}
        manager._type_priorities = {"chat": ["selected", "backup"]}
        monkeypatch.setattr("agent.llm.llm_manager.fallback_enabled", lambda _: manager_mode == "enabled")
        mind = _mind_stub(primary)
        mind.config = SimpleNamespace(llm_timeout=30, llm_max_retries=2, log_ai_output=False)
        mind.llm_manager = manager if manager_mode != "absent" else None
        messages = [{"role": "user", "content": "unchanged task"}]

        for _ in range(2):
            if manager_mode == "enabled":
                result = await mind.model_invoker.invoke(messages, None, stream=True)
                assert result.model == fallback.config.model
            else:
                with pytest.raises(error_type) as caught:
                    await mind.model_invoker.invoke(messages, None, stream=True)
                assert caught.value is failure
            assert mind.llm is primary

        assert len(stream_requests) == 2
        primary.chat.assert_not_awaited()
        assert fallback.chat.await_count == (2 if manager_mode == "enabled" else 0)
        assert messages == [{"role": "user", "content": "unchanged task"}]


class TestTTFT:
    @pytest.mark.parametrize("output", [ChatStreamDelta(content="answer"), ChatStreamDelta(reasoning_content="reason"),
                                      ChatStreamDelta(early_tool_calls=[ToolCall("id", "inspect", "{}")])])
    async def test_keepalive_and_usage_do_not_count_as_first_output(self, monkeypatch, output):
        clock = 10.0
        monkeypatch.setattr("agent.llm.stream_aggregate.time", SimpleNamespace(monotonic=lambda: clock))

        async def stream(*args, **kwargs):
            nonlocal clock
            clock = 11.0
            yield ChatStreamDelta()
            yield ChatStreamDelta(usage=UsageInfo(prompt_tokens=12))
            clock = 12.0
            yield output

        client = _fake_stream_client([])
        client.chat_stream = stream
        result = await _mind_stub(client).model_invoker.chat_stream_once([], None)
        assert result.ttft_ms == 2000
        assert result.content == output.content
        assert result.reasoning_content == output.reasoning_content
        assert result.usage.prompt_tokens == 12

    async def test_ttft_measured_on_first_delta(self):
        """首 delta 到达时刻记 TTFT（毫秒），随 ChatResult 返回。"""

        async def slow_first_stream(messages, *, options=None, tools=None, tool_choice=None):
            await asyncio.sleep(0.05)
            yield ChatStreamDelta(content="首字")
            yield ChatStreamDelta(content="尾", finish_reason="stop")

        client = _fake_stream_client([])
        client.chat_stream = slow_first_stream
        mind = _mind_stub(client)
        result = await mind.model_invoker.chat_stream_once([], None)
        assert result.content == "首字尾"
        assert result.ttft_ms is not None and result.ttft_ms >= 40

    async def test_ttft_absent_when_stream_empty(self):
        """流无任何 delta（异常路径兜底）时 TTFT 为 None。"""

        async def empty_stream(messages, *, options=None, tools=None, tool_choice=None):
            return
            yield  # pragma: no cover（空生成器）

        client = _fake_stream_client([])
        client.chat_stream = empty_stream
        mind = _mind_stub(client)
        result = await mind.model_invoker.chat_stream_once([], None)
        assert result.ttft_ms is None


class _FakeLLMManager:
    """捕获 chat_with_fallback 参数的摘要调用替身。"""

    def __init__(self, known_model: str = "lite"):
        self.known_model = known_model
        self.calls: List[dict] = []
        self.known_client = SimpleNamespace(
            config=SimpleNamespace(model=f"{known_model}-model"))

    def get_enabled_client(self, model_id: str):
        return self.known_client if model_id == self.known_model else None

    async def chat_with_fallback(self, messages, **kwargs):
        self.calls.append(kwargs)
        return ChatResult(content="摘要内容")


class TestSummarizeModelSelection:
    """summarize_text：流式通道 + 可配置专用模型/思考档位。"""

    def _stub(self):
        mgr = _FakeLLMManager()
        return mgr, SimpleNamespace(llm_manager=mgr)

    async def test_default_follows_main_model(self):
        from core.config import ConfigManager

        ConfigManager.initialize()
        ConfigManager.set("conversation_summary_model", "")
        ConfigManager.set("conversation_summary_reasoning_effort", "")
        mgr, stub = self._stub()

        assert await ModelInvoker(stub).summarize_text("整理这段对话") == "摘要内容"

        kwargs = mgr.calls[0]
        assert kwargs["client"] is None
        assert kwargs["options"] is None
        assert kwargs["stream"] is True
        assert kwargs["purpose"] == "summarize"

    async def test_custom_model_and_effort(self):
        from core.config import ConfigManager

        ConfigManager.initialize()
        ConfigManager.set("conversation_summary_model", "lite")
        ConfigManager.set("conversation_summary_reasoning_effort", "low")
        try:
            mgr, stub = self._stub()
            lite = mgr.known_client

            await ModelInvoker(stub).summarize_text("整理这段对话")

            kwargs = mgr.calls[0]
            assert kwargs["client"] is lite
            assert kwargs["options"] == {"reasoning_effort": "low"}
        finally:
            ConfigManager.set("conversation_summary_model", "")
            ConfigManager.set("conversation_summary_reasoning_effort", "")

    async def test_missing_model_falls_back_to_default(self):
        from core.config import ConfigManager

        ConfigManager.initialize()
        ConfigManager.set("conversation_summary_model", "ghost")
        try:
            mgr, stub = self._stub()

            await ModelInvoker(stub).summarize_text("整理这段对话")

            assert mgr.calls[0]["client"] is None
        finally:
            ConfigManager.set("conversation_summary_model", "")

    async def test_effort_normalized_and_invalid_ignored(self):
        from core.config import ConfigManager

        ConfigManager.initialize()
        ConfigManager.set("conversation_summary_model", "")
        ConfigManager.set("conversation_summary_reasoning_effort", " LOW ")
        try:
            mgr, stub = self._stub()
            await ModelInvoker(stub).summarize_text("整理这段对话")
            assert mgr.calls[0]["options"] == {"reasoning_effort": "low"}

            mgr2, stub2 = self._stub()
            ConfigManager.set("conversation_summary_reasoning_effort", "bogus")
            await ModelInvoker(stub2).summarize_text("整理这段对话")
            assert mgr2.calls[0]["options"] is None
        finally:
            ConfigManager.set("conversation_summary_reasoning_effort", "")
