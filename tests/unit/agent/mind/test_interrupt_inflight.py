"""在途中断贯通测试：注册表事件原语、流式调用中止（不回退非流式）、非流式竞争取消。

语义锚点：
- InterruptRegistry 的 event 与请求同生命周期（登记置位、消费换新）；
- chat_stream_once 与 abort_event 竞争，中止时关闭生成器并抛
  LLMCallAborted；
- invoke 收到 LLMCallAborted 不走"流式失败回退非流式"
  （中断不是故障）；
- 非流式路径同样可中断（在途请求被取消）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from helpers.think_loop_fakes import FakeMind, run_think_loop, tool_result

import agent.mind.llm_invoker as li
from agent.llm import LLMCallAborted
from agent.llm.types import ChatStreamDelta
from agent.mind.interrupt import InterruptRegistry
from core.conversation_scope import bind_scope, reset_scope


async def test_shutdown_during_tool_round_preserves_receipts_without_another_model_call(monkeypatch, anything):
    import agent.mind.execution.tool_execution as execution

    mind = FakeMind(rounds=[tool_result("", ["request_shutdown", "write_file"])], default_text=None)
    mind.interrupts = InterruptRegistry()
    invoked: list[str] = []

    async def execute(mind, call, *args, **kwargs):
        invoked.append(call.name)
        mind.interrupts.quiesce()
        return '{"ok": true}'

    monkeypatch.setattr(execution, "execute_one_tool", execute)
    completion: dict = {}
    scope = anything.entity_scope
    token = bind_scope(scope)
    try:
        with mind.interrupts.execution("run", scope):
            await run_think_loop(mind, anything=anything, completion=completion)
        assert invoked == ["request_shutdown"]
        assert mind.llm_calls == 1
        assert completion["reason"] == "interrupted"
        receipts = [message for message in completion["messages"] if message["role"] == "tool"]
        assert len(receipts) == 2
        assert receipts[0]["content"] == '{"ok": true}'
        assert "未执行" in receipts[1]["content"]
        assert any("服务正在关闭或重启" in call.args[1] for call in mind.conversation_data.append_context.call_args_list)
    finally:
        reset_scope(token)


async def test_already_interrupted_await_does_not_start_side_effect():
    from core.async_helper import wait_or_abort

    called: list[bool] = []

    async def write() -> None:
        called.append(True)

    abort = asyncio.Event()
    abort.set()
    assert await wait_or_abort(write(), abort) == (None, True)
    assert called == []


async def test_stop_during_context_preparation_closes_work_and_reports_cancelled(monkeypatch, anything):
    import agent.mind.execution.reply as loop
    from core.activity import EVENT_ACTIVITY_FINISHED
    from core.event_bus import event_bus

    started, closed = asyncio.Event(), asyncio.Event()
    scope = anything.entity_scope
    mind = FakeMind(config_overrides={"max_tool_iterations": 10})
    mind.interrupts = InterruptRegistry()
    monkeypatch.setattr(mind.tool_assembly, "clear_dynamic_tools", lambda **kw: None)
    anything.message_kind = "chat"
    anything.recall_policy = None

    async def prepare(mind, **kw):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", prepare)
    completed = AsyncMock()
    monkeypatch.setattr("agent.mind.execution.reply_finalize.complete_reply", completed)
    events = []

    async def finish(payload):
        events.append(payload)

    event_bus.on(EVENT_ACTIVITY_FINISHED, finish)
    completion = {}
    try:
        work = asyncio.create_task(loop.reply_loop(mind, anything, completion=completion))
        await asyncio.wait_for(started.wait(), 2)
        mind.interrupts.request(scope, "Web 停止")
        await asyncio.wait_for(work, 2)
        assert closed.is_set()
        assert completion["reason"] == "interrupted"
        assert events[-1]["status"] == "cancelled"
        assert mind.llm_calls == 0
        assert mind.executed_tools == []
        completed.assert_awaited_once()
        assert completed.call_args.kwargs["turn_id"] == events[-1]["turn_id"]
        assert not mind.interrupts.is_requested(scope)
    finally:
        event_bus.off(EVENT_ACTIVITY_FINISHED, finish)


async def test_reflection_preparation_can_be_stopped_and_releases_runtime_identity(monkeypatch):
    from agent.mind.execution import reflect
    from core.activity import EVENT_ACTIVITY_STARTED
    from core.event_bus import event_bus

    started, closed = asyncio.Event(), asyncio.Event()
    mind = FakeMind()
    mind.interrupts = InterruptRegistry()
    runs = []

    async def prepare(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def observe(payload):
        runs.append(payload)

    monkeypatch.setattr(reflect, "select_reflect_tools", prepare)
    event_bus.on(EVENT_ACTIVITY_STARTED, observe)
    completion = {}
    try:
        task = asyncio.create_task(reflect.reflect_entry(mind, [], completion=completion))
        await asyncio.wait_for(started.wait(), 2)
        target = runs[-1]
        assert mind.interrupts.scope_for_run(target["turn_id"]) == target["scope"]
        mind.interrupts.request(target["scope"], "Web 停止")
        assert await asyncio.wait_for(task, 2) == ""
        assert completion["reason"] == "interrupted"
        assert closed.is_set()
        assert mind.interrupts.scope_for_run(target["turn_id"]) is None
        assert mind.interrupts.pending_scopes() == []
        assert mind.llm_calls == 0
    finally:
        event_bus.off(EVENT_ACTIVITY_STARTED, observe)


@pytest.mark.parametrize("waiting_for_lock", [True, False])
async def test_compression_abort_drains_work_and_preserves_lock_ownership(monkeypatch, waiting_for_lock):
    from agent.mind.execution import round_context
    from agent.mind.execution.state import ThinkMode
    from core.activity import EVENT_ACTIVITY_STEP
    from core.event_bus import event_bus

    started, closed, abort = asyncio.Event(), asyncio.Event(), asyncio.Event()
    lock = asyncio.Lock()
    if waiting_for_lock:
        await lock.acquire()
    mind = FakeMind()
    mind.compressor = SimpleNamespace(
        microcompact=lambda chain: 0, should_compress=lambda *a, **kw: True,
        scope_lock=lambda scope: lock, can_compact_history=lambda *a: True,
    )
    ctx = SimpleNamespace(mind=mind, anything=None, mode=ThinkMode.REFLECT, current_scope="reflect:test", execution_steps=[],
                          base_messages=[], tool_chain=[], active_tools=[], abort_event=abort)
    state = SimpleNamespace(last_input_tokens=100, iteration=0)

    async def summarize(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def phase(payload):
        if waiting_for_lock and payload["name"] == "context_compress":
            started.set()

    monkeypatch.setattr(round_context, "_precompact_flush", AsyncMock(return_value=False))
    monkeypatch.setattr(round_context, "_compress_context", summarize)
    event_bus.on(EVENT_ACTIVITY_STEP, phase)
    try:
        task = asyncio.create_task(round_context.prepare_round_context(ctx, state, 10, 0, SimpleNamespace()))
        await asyncio.wait_for(started.wait(), 2)
        abort.set()
        assert await asyncio.wait_for(task, 2) == ([], False)
        assert lock.locked() is waiting_for_lock
        assert closed.is_set() is not waiting_for_lock
        assert mind.llm_calls == 0
    finally:
        event_bus.off(EVENT_ACTIVITY_STEP, phase)
        if lock.locked():
            lock.release()


class TestRegistryEvent:
    def test_request_sets_event(self):
        reg = InterruptRegistry()
        evt = reg.event("s")
        assert not evt.is_set()
        reg.request("s", "用户刹车")
        assert evt.is_set()
        assert reg.is_requested("s")

    async def test_waiter_wakes_on_request(self):
        reg = InterruptRegistry()
        evt = reg.event("s")

        async def waiter():
            await evt.wait()
            return "woken"

        task = asyncio.get_running_loop().create_task(waiter())
        await asyncio.sleep(0.01)
        assert not task.done()
        reg.request("s")
        assert await asyncio.wait_for(task, timeout=1) == "woken"

    def test_consume_swaps_fresh_event(self):
        reg = InterruptRegistry()
        reg.request("s", "刹车")
        old = reg.event("s")
        assert reg.consume("s") == "刹车"
        assert reg.event("s") is not old
        assert not reg.event("s").is_set()  # 残留置位不误杀下一轮

    def test_clear_before_removes_stale_event(self):
        reg = InterruptRegistry()
        reg.request("s")
        req = reg._requests["s"]
        # cutoff 早于请求时间 → 回复启动窗口内的新中断，保留（连同事件）
        reg.clear_before("s", cutoff=req.requested_at - 10)
        assert reg.is_requested("s")
        retained = reg.event("s")
        assert retained.is_set()
        # cutoff 晚于请求时间 → 历史旧信号清理（事件一并移除）
        reg.clear_before("s", cutoff=req.requested_at + 10)
        assert not reg.is_requested("s")
        assert reg.event("s") is not retained
        assert not reg.event("s").is_set()


class _ClientBase:
    """替换 li.LLMClient 的测试基类（绕过 isinstance 客户端检查）。"""


class _FakeStreamClient(_ClientBase):
    """chat_stream 产出若干 delta 后挂住，等中断；closed 记录生成器是否被关闭。"""

    def __init__(self, deltas, *, hang: bool = True):
        self.config = SimpleNamespace(model="fake-model")
        self._deltas = deltas
        self._hang = hang
        self.closed = False

    def chat_stream(self, *args, **kwargs):
        return self._stream()

    async def _stream(self):
        try:
            for d in self._deltas:
                yield d
            if self._hang:
                await asyncio.sleep(30)
        finally:
            self.closed = True


def _stream_mind(client) -> SimpleNamespace:
    return SimpleNamespace(
        llm=client,
        config=SimpleNamespace(llm_timeout=5.0),
    )


class TestStreamAbort:
    async def test_abort_closes_stream_and_raises(self, monkeypatch):
        monkeypatch.setattr(li, "LLMClient", _ClientBase)
        client = _FakeStreamClient([ChatStreamDelta(content="部分输出")])
        mind = _stream_mind(client)
        abort = asyncio.Event()

        async def trigger():
            await asyncio.sleep(0.05)
            abort.set()

        trig = asyncio.get_running_loop().create_task(trigger())
        with pytest.raises(LLMCallAborted):
            await li.ModelInvoker(mind).chat_stream_once( [], None, abort_event=abort,
            )
        await trig
        assert client.closed  # 底层流被关闭（连接释放）

    async def test_normal_completion_unaffected(self, monkeypatch):
        monkeypatch.setattr(li, "LLMClient", _ClientBase)
        client = _FakeStreamClient([], hang=False)
        mind = _stream_mind(client)
        result = await li.ModelInvoker(mind).chat_stream_once( [], None)
        assert result.content == ""

    async def test_race_abort_cancels_awaited_coro(self):
        flag = {"cancelled": False}

        async def slow():
            try:
                await asyncio.sleep(30)
                return "done"
            finally:
                flag["cancelled"] = True

        abort = asyncio.Event()

        async def trigger():
            await asyncio.sleep(0.05)
            abort.set()

        trig = asyncio.get_running_loop().create_task(trigger())
        with pytest.raises(LLMCallAborted):
            await li._race_abort(slow(), abort)
        await trig
        assert flag["cancelled"]

    async def test_race_abort_passthrough_without_event(self):
        async def quick():
            return 42

        assert await li._race_abort(quick(), None) == 42


class TestUnifiedNoFallbackOnAbort:
    def _invoker(self, *, stream_fn=None, retry_fn=None):
        calls = {"fallback": 0}

        async def default_retry(messages, tools, **kwargs):
            calls["fallback"] += 1
            return SimpleNamespace(
                content="fallback", tool_calls=[], usage=None, model="m",
            )

        mind = SimpleNamespace(
            llm=SimpleNamespace(config=SimpleNamespace(
                litellm_model="fake-model", api_type="openai",
            )),
            config=SimpleNamespace(log_ai_output=False),
        )
        invoker = li.ModelInvoker(mind)
        invoker.chat_stream_once = stream_fn
        invoker.chat_with_retry = retry_fn or default_retry
        return invoker, calls

    async def test_stream_abort_does_not_fallback(self):
        async def aborting_stream(*args, **kwargs):
            raise LLMCallAborted("中断事件到达")

        invoker, calls = self._invoker(stream_fn=aborting_stream)
        abort = asyncio.Event()
        abort.set()
        with pytest.raises(LLMCallAborted):
            await invoker.invoke(
                [], None, stream=True, abort_event=abort,
            )
        assert calls["fallback"] == 0  # 中断不是故障：绝不回退非流式重试

    async def test_nonstream_abort_cancels_request(self):
        started = asyncio.Event()
        cancelled = {"hit": False}

        async def slow_retry(messages, tools, **kwargs):
            started.set()
            try:
                await asyncio.sleep(30)
                return SimpleNamespace(
                    content="done", tool_calls=[], usage=None, model="m",
                )
            finally:
                cancelled["hit"] = True

        invoker, _ = self._invoker(retry_fn=slow_retry)
        abort = asyncio.Event()

        async def trigger():
            await started.wait()
            abort.set()

        trig = asyncio.get_running_loop().create_task(trigger())
        with pytest.raises(LLMCallAborted):
            await invoker.invoke(
                [], None, stream=False, abort_event=abort,
            )
        await trig
        assert cancelled["hit"]
