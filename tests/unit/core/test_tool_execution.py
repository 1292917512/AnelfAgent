"""工具执行边界、失败追踪与并发请求归属。"""
from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest

from core.cancellation import (
    ExecutionSignal,
    ToolCancelled,
    current_tool_deadline,
    execution_signal,
    get_execution_signal,
)
from core.entity import EntityRegistry
from core.event_bus import EVENT_TRACE_CALL_END, EVENT_TRACE_CALL_START, event_bus
from core.tool_arguments import parse_tool_arguments
from core.tool_context import tool_request
from core.tool_schema import extract_tool_params


@pytest.fixture
def execution(monkeypatch: pytest.MonkeyPatch) -> Iterator[AsyncMock]:
    emit = AsyncMock()
    monkeypatch.setattr(event_bus, "emit", emit)
    yield emit
    EntityRegistry.unregister("execution_probe")


@pytest.mark.parametrize("arguments", [
    '[]', 'null', '"text"', '{}', '{"value":1,"_timeout":true}', '{"value":1,"_timeout":NaN}',
    json.dumps({"value": 1, "_timeout": 10**400}),
])
async def test_invalid_arguments_fail_before_invocation(execution: AsyncMock, arguments: str) -> None:
    invoked = False

    async def probe(value: int) -> str:
        nonlocal invoked
        invoked = True
        return "ok"

    EntityRegistry.register_tool(name="execution_probe", func=probe, params=extract_tool_params(probe))
    result = json.loads(await EntityRegistry.execute_tool("execution_probe", arguments))
    assert not invoked
    assert result["cause"] == "param"
    assert result["retryable"] is False
    start, end = execution.await_args_list
    assert start.args[0] == EVENT_TRACE_CALL_START
    assert end.args[0] == EVENT_TRACE_CALL_END
    assert result["diagnostic"]["call_id"] == end.args[1]["call_id"] == start.args[1]["call_id"]
    assert end.args[1]["success"] is False


def test_valid_arguments_skip_repair_and_invalid_values_are_never_guessed(monkeypatch):
    example = {"text": 'https://example.org/x,y/ // 引号 " 和逗号 ,} 不能改动'}
    assert parse_tool_arguments('{"n": 2, // note\n}', repair=True) == {"n": 2}
    with pytest.raises(json.JSONDecodeError):
        parse_tool_arguments('{"query":"q", "_timeout": }', repair=True)
    monkeypatch.setattr("core.tool_arguments._repair_json_arguments", lambda _: pytest.fail("unexpected repair"))
    assert parse_tool_arguments(json.dumps(example), repair=True) == example


async def test_reported_failure_keeps_request_and_call_identity(execution: AsyncMock) -> None:
    async def probe() -> str:
        return '{"ok":false,"message":"Service unavailable","cause":"network"}'

    EntityRegistry.register_tool(name="execution_probe", func=probe)
    with tool_request("user_webui:owner#chat-a", message_id="message-a") as request:
        result = json.loads(await EntityRegistry.execute_tool("execution_probe"))
    assert result["diagnostic"]["request_id"] == request.request_id
    assert result["diagnostic"]["message_id"] == "message-a"
    event = execution.await_args_list[-1].args[1]
    assert event["success"] is False
    assert event["error"] == "Service unavailable"


async def test_timeout_does_not_encourage_duplicate_side_effects(execution: AsyncMock) -> None:
    async def probe() -> None:
        await asyncio.sleep(1)

    EntityRegistry.register_tool(name="execution_probe", func=probe)
    result = json.loads(await EntityRegistry.execute_tool("execution_probe", timeout=0.01))
    assert result["code"] == "TOOL_TIMEOUT"
    assert result["outcome"] == "unknown" and result["retryable"] is False
    assert result["diagnostic"]["call_id"]


async def test_cancellation_closes_trace_and_propagates(execution: AsyncMock) -> None:
    started = asyncio.Event()

    async def probe() -> None:
        started.set()
        await asyncio.Event().wait()

    EntityRegistry.register_tool(name="execution_probe", func=probe)
    task = asyncio.create_task(EntityRegistry.execute_tool("execution_probe"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert execution.await_args_list[-1].args[1]["cancelled"] is True


async def test_parallel_calls_do_not_mix_diagnostics(execution: AsyncMock) -> None:
    async def probe() -> str:
        await asyncio.sleep(0)
        return '{"error":"Unavailable"}'

    EntityRegistry.register_tool(name="execution_probe", func=probe)

    async def run(scope: str) -> dict[str, str]:
        with tool_request(scope):
            return json.loads(await EntityRegistry.execute_tool("execution_probe"))["diagnostic"]

    first, second = await asyncio.gather(run("chat-a"), run("chat-b"))
    assert first["scope"] == "chat-a" and second["scope"] == "chat-b"
    assert first["call_id"] != second["call_id"]
    assert first["request_id"] != second["request_id"]


@pytest.mark.parametrize("fails", [False, True])
async def test_stop_waits_for_sync_tool_to_exit_before_closing_execution(execution: AsyncMock, fails: bool) -> None:
    started, release = threading.Event(), threading.Event()
    finished: list[bool] = []

    def probe() -> str:
        started.set()
        release.wait(5)
        finished.append(True)
        if fails:
            raise RuntimeError("receipt unavailable")
        return '{"ok": true, "receipt": "saved"}'

    EntityRegistry.register_tool(name="execution_probe", func=probe)
    signal = ExecutionSignal("scope", "run")
    with execution_signal(signal):
        task = asyncio.create_task(EntityRegistry.execute_tool("execution_probe"))
        await asyncio.to_thread(started.wait, 2)
        signal.request("服务关闭")
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        release.set()
        with pytest.raises(ToolCancelled) as cancelled:
            await task
        receipt = json.loads(cancelled.value.result)
        assert "receipt unavailable" in receipt["error"] if fails else receipt["receipt"] == "saved"
    assert finished == [True]
    assert execution.await_args_list[-1].args[1]["cancelled"] is True


async def test_local_cancel_only_signals_inflight_sync_child(execution: AsyncMock) -> None:
    started = threading.Event()
    stopped = threading.Event()

    def probe() -> None:
        signal = get_execution_signal()
        assert signal is not None
        started.set()
        for _ in range(100):
            if signal.cancelled:
                stopped.set()
                break
            stopped.wait(0.01)

    EntityRegistry.register_tool(name="execution_probe", func=probe)
    owner = ExecutionSignal("scope", "run")
    with execution_signal(owner), owner.child() as sibling:
        task = asyncio.create_task(EntityRegistry.execute_tool("execution_probe"))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set() and not owner.cancelled and not sibling.cancelled
        owner.request("服务关闭")
        assert sibling.cancelled


async def test_stopped_execution_cannot_start_another_tool(execution: AsyncMock) -> None:
    probe = AsyncMock()
    EntityRegistry.register_tool(name="execution_probe", func=probe)
    signal = ExecutionSignal("scope", "run")
    signal.request("服务关闭")
    with execution_signal(signal), pytest.raises(asyncio.CancelledError):
        await EntityRegistry.execute_tool("execution_probe")
    probe.assert_not_awaited()


async def test_nested_deadline_never_extends_the_caller_or_consumes_its_cancellation(execution: AsyncMock) -> None:
    from time import monotonic

    async def probe() -> None:
        assert current_tool_deadline.get() == parent
        await asyncio.Event().wait()

    EntityRegistry.register_tool(name="execution_probe", func=probe, meta={"timeout": 0})
    parent = monotonic() + 1
    token = current_tool_deadline.set(parent)
    try:
        for args in ("{}", '{"_timeout": 30}'):
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.03):
                    await EntityRegistry.execute_tool("execution_probe", args)
            assert current_tool_deadline.get() == parent
    finally:
        current_tool_deadline.reset(token)


async def test_uncooperative_sync_timeout_is_bounded_and_does_not_claim_exit(execution: AsyncMock) -> None:
    release, finished = threading.Event(), threading.Event()

    def probe() -> None:
        release.wait(5)
        finished.set()

    EntityRegistry.register_tool(name="execution_probe", func=probe)
    try:
        result = json.loads(await EntityRegistry.execute_tool("execution_probe", '{"_timeout": 0.1}'))
        assert result["background_may_continue"] and result["outcome"] == "unknown"
        assert not result["retryable"] and not finished.is_set()
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)


async def test_internally_bounded_tool_keeps_explicit_timeout_and_cancellation(execution: AsyncMock) -> None:
    async def probe() -> str:
        async with asyncio.timeout(1):
            await asyncio.sleep(0.02)
            return "ok"

    EntityRegistry.register_tool(name="execution_probe", func=probe, meta={"timeout": 0})
    assert await EntityRegistry.execute_tool("execution_probe", timeout=0.001) == "ok"
    out = json.loads(await EntityRegistry.execute_tool("execution_probe", '{"_timeout":0.001}'))
    assert out["cause"] == "timeout"
    signal = ExecutionSignal("scope", "run")
    signal.request("stop")
    with execution_signal(signal), pytest.raises(asyncio.CancelledError):
        await EntityRegistry.execute_tool("execution_probe")
