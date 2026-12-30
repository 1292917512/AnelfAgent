"""诊断观测的并发归属、内存边界与模型可见事实。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.channel.delivery import delivery_tags
from agent.mind.diagnostic_query import recent_diagnostics
from agent.mind.diagnostics import MAX_RUNS, MAX_STEPS, execution_diagnostics
from agent.mind.tools import session_tools
from core.activity import activity_scope
from core.event_bus import event_bus
from core.tool_context import tool_request


@pytest.fixture
def diagnostics():
    store = execution_diagnostics
    store.stop()
    store.start()
    yield store
    store.stop()


async def test_turn_offsets_end_at_confirmed_delivery(diagnostics, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.channel.delivery import capture_deliveries, record_delivery
    from core.activity import mark_turn

    clock = [10.0]
    monkeypatch.setattr("core.activity.time", SimpleNamespace(monotonic=lambda: clock[0], time_ns=lambda: 4_000_000))
    async with activity_scope("timed", "test", kind="conversation", received_ns=1_000_000, queued_ns=2_000_000):
        with capture_deliveries("test"):
            clock[0] += 0.1
            mark_turn("model")
            record_delivery("other")
            clock[0] += 0.2
            mark_turn("first_output")
            clock[0] += 0.3
            record_delivery("test")
            clock[0] += 1
            record_delivery("test")
    assert diagnostics.snapshot()["runs"][0]["timing_ms"] == {
        "queued": 1, "started": 3, "model": 103, "first_output": 303, "delivered": 603,
    }
    assert diagnostics.snapshot()["reply_latency_ms"]["phases"] == {
        "ingress": {"count": 1, "p50": 1, "max": 1},
        "queue": {"count": 1, "p50": 2, "max": 2},
        "first_output": {"count": 1, "p50": 200, "max": 200},
        "after_output": {"count": 1, "p50": 300, "max": 300},
        "delivery": {"count": 1, "p50": 603, "max": 603},
    }


async def test_live_checkpoint_is_visible_outside_the_turn_without_counting_an_unfinished_reply(
    diagnostics, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.activity import current_activity_id, mark_turn

    now = [10.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], time_ns=lambda: 5_000_000, time=lambda: now[0])
    monkeypatch.setattr("core.activity.time", clock)
    monkeypatch.setattr("agent.mind.diagnostics.time", clock)
    async with activity_scope("live", "chat", kind="conversation", received_ns=1_000_000):
        now[0] += 1
        mark_turn("recall")
        for i in range(4):
            async with activity_scope(f"child-{i}", "other"):
                mark_turn("first_output")
        now[0] += 2
        token = current_activity_id.set("")
        try:
            data = diagnostics.snapshot(limit=1)
        finally:
            current_activity_id.reset(token)
        assert "reply_latency_ms" not in data
        live = data["runs"][0]
        assert live["id"] == "live"
        assert live["timing_ms"] == {"started": 4, "recall": 1004}
        assert live["live_checkpoint"] == {"name": "recall", "elapsed_ms": 2000}
        live["timing_ms"].clear()
        mark_turn("recalled")
    result = diagnostics.snapshot(scope="chat")
    assert "live_checkpoint" not in result["runs"][0]
    result["runs"][0]["timing_ms"].clear()
    assert diagnostics.snapshot(scope="chat")["runs"][0]["timing_ms"]["recalled"] == 3004
    assert result["reply_latency_ms"]["phases"]["recall"] == {"count": 1, "p50": 2000, "max": 2000}
    assert "delivery" not in result["reply_latency_ms"]["phases"]


async def test_reply_latency_scope_retention_and_insufficient_samples(diagnostics) -> None:
    from agent.mind.reply_latency import MAX_TIMED_REPLIES

    for i in range(MAX_TIMED_REPLIES + 1):
        scope = "chat" if i <= 20 else "other"
        async with activity_scope(str(i), scope, kind="conversation"):
            timing = {"queued": 1, "started": i + 1, "recall": i + 5, "recalled": i + 4}
            if i > 1:
                timing["delivered"] = i * 10
            await event_bus.emit("activity_finished", {"turn_id": str(i), "status": "completed", "timing_ms": timing})
    for i in range(MAX_RUNS):
        async with activity_scope(f"reflect-{i}", "chat"):
            pass
    assert diagnostics.snapshot()["reply_latency_ms"]["turns"] == MAX_TIMED_REPLIES
    summary = recent_diagnostics(None, scope="chat", limit=1, store=diagnostics)["reply_latency_ms"]
    assert summary["turns"] == 20
    assert summary["phases"]["queue"] == {"count": 20, "p50": 10, "p95": 19, "max": 20}
    assert summary["phases"]["delivery"] == {"count": 19, "p50": 110, "max": 200}
    assert "recall" not in summary["phases"]
    assert "reply_latency_ms" not in diagnostics.snapshot(turn_id="reflect-1")
    assert "reply_latency_ms" not in diagnostics.snapshot(scope="other-chat")
    diagnostics.stop()
    assert "reply_latency_ms" not in diagnostics.snapshot()


async def test_model_terminal_status_and_nested_snapshot_isolation(diagnostics) -> None:
    async with activity_scope("turn", "chat"):
        for cancelled in (False, True):
            identity = {"call_id": str(cancelled), "model": "demo"}
            await event_bus.emit("thinking_llm_start", identity)
            await event_bus.emit("thinking_llm_end", {
                **identity, "cancelled": cancelled, "success": False, "error": "", "usage": {"total_input_tokens": 12},
            })
    steps = diagnostics.snapshot()["runs"][0]["steps"]
    assert [step["status"] for step in steps] == ["failed", "cancelled"]
    steps[0]["usage"].clear()
    assert diagnostics.snapshot()["runs"][0]["steps"][0]["usage"] == {"total_input_tokens": 12}


async def test_parallel_calls_are_correlated_and_duration_is_wall_time(diagnostics, monkeypatch):
    clock = [10.0]
    monkeypatch.setattr("agent.mind.diagnostics.time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 1000 + clock[0]))
    async with activity_scope("main", "user_webui:me#one", kind="conversation"):
        for call_id in ("a", "b"):
            await event_bus.emit("thinking_llm_start", {"call_id": call_id, "model": "model"})
        clock[0] += 2
        await event_bus.emit("thinking_llm_end", {"call_id": "b", "model": "model-b", "duration_ms": 2000, "usage": {}})
        await event_bus.emit("thinking_llm_end", {"call_id": "a", "model": "model-a", "duration_ms": 2000, "ttft_ms": 500,
                                                   "usage": {"total_input_tokens": 1000, "cache_read_input_tokens": 900, "cache_observable": True}})
        await event_bus.emit("thinking_tool_start", {"tool_id": "a", "tool_name": "ssh_exec"})
        clock[0] += 3
        live = diagnostics.snapshot()["runs"][0]
        assert live["duration_ms"] == 5000
        assert live["active_steps"][0]["duration_ms"] == 3000
    result = diagnostics.snapshot()["runs"][0]
    assert result["duration_ms"] == 5000
    assert [(s["id"], s["name"]) for s in result["steps"][:2]] == [("a", "model-a"), ("b", "model-b")]
    assert result["steps"][0]["usage"]["cache_read_input_tokens"] == 900
    assert result["steps"][1]["usage"] == {}
    assert result["steps"][2]["status"] == "interrupted"
    assert not result["active_steps"]


async def test_reused_tool_id_and_late_receipt_are_bound_to_their_iteration(diagnostics):
    async with activity_scope("same-call", "reflect:test"):
        first = {"tool_id": "tc_0", "iteration": 0, "tool_name": "first"}
        second = {"tool_id": "tc_0", "iteration": 1, "tool_name": "second"}
        await event_bus.emit("thinking_tool_start", first)
        await event_bus.emit("thinking_tool_start", second)
        await event_bus.emit("thinking_tool_end", {**second, "success": True, "result": "ok"})
        await event_bus.emit("thinking_tool_end", {**first, "success": False, "error": "late"})
        await event_bus.emit("thinking_tool_end", {**first, "iteration": 2, "tool_name": "third", "success": False})
    steps = diagnostics.snapshot()["runs"][0]["steps"]
    assert [(step["name"], step["status"]) for step in steps] == [
        ("first", "failed"), ("second", "completed"), ("third", "failed"),
    ]
    assert len({step["id"] for step in steps}) == 3


async def test_successful_wait_can_report_an_incomplete_operation(diagnostics):
    async with activity_scope("wait", "reflect:test"):
        for outcome in ("accepted", "incomplete", "unknown", "ok", "deferred"):
            await event_bus.emit("thinking_tool_end", {
                "tool_id": outcome, "tool_name": "wait_background_tasks",
                "success": outcome not in ("unknown", "deferred"), "outcome": outcome,
            })
    steps = diagnostics.snapshot()["runs"][0]["steps"]
    assert [(step["status"], step.get("outcome")) for step in steps] == [
        ("completed", "accepted"), ("completed", "incomplete"), ("failed", "unknown"), ("completed", None),
        ("deferred", "deferred"),
    ]


async def test_nested_and_concurrent_scopes_do_not_mix(diagnostics):
    async def run(turn, scope):
        with tool_request(scope=scope):
            async with activity_scope(turn, scope):
                await asyncio.sleep(0)
                async with activity_scope(turn + "-child", "reflect:child"):
                    await event_bus.emit("thinking_tool_start", {"tool_id": "same-id", "tool_name": turn})
                    await event_bus.emit("thinking_tool_end", {"tool_id": "same-id", "success": True, "duration_ms": 20, "result": "ok"})
    await asyncio.gather(run("a", "user_webui:me#a"), run("b", "user_qq:me"))
    records = diagnostics.snapshot(scope="user_qq:me")["runs"]
    assert {record["id"] for record in records} == {"b", "b-child"}
    assert records[0]["parent_id"] == "b"
    assert records[0]["steps"][0]["name"] == "b"

    async with activity_scope("current", "user_qq:me"):
        with tool_request(scope="user_qq:me"):
            for i in range(5):
                async with activity_scope(f"child-{i}", "reflect:child"):
                    pass
        result = diagnostics.snapshot(scope="user_qq:me")
        assert result["current_turn_id"] == "current"
        assert result["runs"][0]["id"] == "current"


async def test_receipts_are_facts_and_generated_text_is_not_delivery(diagnostics):
    async with activity_scope("run", "user_qq:me"):
        await event_bus.emit("thinking_llm_start", {"call_id": "model"})
        await event_bus.emit("thinking_llm_end", {"call_id": "model", "content_preview": "I sent it"})
        await event_bus.emit("thinking_tool_start", {"tool_id": "send", "tool_name": "send_message"})
        receipt = delivery_tags("channel", "sent", "user_webui:me#a")
        await event_bus.emit("thinking_tool_end", {"tool_id": "send", "success": True, "result": json.dumps({"delivery": receipt})})
        await event_bus.emit("activity_context_update", {"origin": "delivery", "items": [{"content": delivery_tags("auto", "skipped", "user_qq:me")}]})
        await event_bus.emit("thinking_tool_start", {"tool_id": "self", "tool_name": "get_conversation_diagnostics"})
        await event_bus.emit("thinking_tool_end", {"tool_id": "self", "success": True, "duration_ms": 2, "result": '{"diagnostics":"must not recurse"}'})
    steps = diagnostics.snapshot()["runs"][0]["steps"]
    assert "delivery" not in steps[0]
    assert steps[1]["delivery"] == {"mode": "channel", "status": "sent", "scope": "user_webui:me#a"}
    assert steps[2]["delivery"]["status"] == "skipped"
    assert steps[3]["preview"] == ""
    assert steps[3]["duration_ms"] == 2


async def test_bounded_records_redaction_late_hooks_and_stop(diagnostics):
    async with activity_scope("root", "user_qq:me"):
        for i in range(MAX_STEPS + 4):
            await event_bus.emit("thinking_tool_start", {"tool_id": str(i), "tool_name": "inspect", "arguments": 'password="sensitive secret"'})
            await event_bus.emit("thinking_tool_end", {"tool_id": str(i), "success": False, "error": "x" * 20000})
        await event_bus.emit("hook_execution", {"id": "hook", "name": "review", "status": "running"})
    run = diagnostics.snapshot(steps=MAX_STEPS)["runs"][0]
    assert len(run["steps"]) == MAX_STEPS
    assert run["omitted_steps"] == 5
    assert run["active_steps"][0]["name"] == "review"
    assert "sensitive secret" not in json.dumps(run)
    assert len(run["steps"][0]["error"]) < 600
    for i in range(MAX_RUNS):
        async with activity_scope(str(i), "user_qq:me"):
            pass
    assert "root" in diagnostics.snapshot()["active_run_ids"]
    await event_bus.emit("hook_execution", {"turn_id": "root", "id": "hook", "name": "review", "status": "done", "duration_ms": 4500})
    assert not diagnostics.snapshot()["runs"][0]["active_steps"]
    for i in range(MAX_RUNS):
        async with activity_scope(f"finished-{i}", "user_qq:me"):
            pass
    assert diagnostics.snapshot()["retention"]["evicted_runs"] == MAX_RUNS + 1
    assert diagnostics.snapshot(turn_id="root")["runs"] == []
    diagnostics.stop()
    assert not diagnostics.snapshot()["collecting"]
    assert not diagnostics.scopes()


async def test_message_query_is_read_only_memory_and_ai_uses_same_contract(diagnostics, sqlite, monkeypatch):
    await sqlite.fetch_live_conversation(scope_type="user", scope_id="webui:me#a", limit=8)
    for role, content, ts in [("user", "question", 200), ("assistant", 'password="private value"', 100)]:
        await sqlite.append_conversation(scope_type="user", scope_id="webui:me#a", role=role, content=content, ts_ns=ts)
    monkeypatch.setattr(sqlite, "_get_db", AsyncMock(side_effect=AssertionError("diagnostics must not access database")))
    async with activity_scope("run", "user_webui:me#a"):
        result = recent_diagnostics(sqlite, scope="user_webui:me#a", store=diagnostics)
        excerpts = result["conversations"][0]
        assert excerpts["loaded"]
        assert [row["role"] for row in excerpts["messages"]] == ["user", "assistant"]
        assert "private value" not in json.dumps(result)
        assert recent_diagnostics(sqlite, scope="user_webui:me#b", store=diagnostics)["conversations"][0] == {"scope": "user_webui:me#b", "loaded": False, "messages": []}
        from core.conversation_scope import bind_scope, reset_scope
        token = bind_scope("user_webui:me#a")
        monkeypatch.setattr(session_tools, "mind_port", SimpleNamespace(bound=True, get=lambda: SimpleNamespace(conversation_data=SimpleNamespace(router=SimpleNamespace(sqlite=sqlite)))))
        try:
            response = json.loads(await session_tools.get_conversation_diagnostics())
            assert response["conversations"] == result["conversations"]
            assert response["runs"][0]["id"] == "run"
            assert response["current_turn_id"] == "run"
        finally:
            reset_scope(token)
        assert sqlite.peek_live_conversation(scope_type="user", scope_id="webui:me#a")[0][1]["content"] == 'password="private value"'
