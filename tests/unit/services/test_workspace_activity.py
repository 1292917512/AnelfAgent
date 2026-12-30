"""全局过程归并、并发归属与终态恢复。"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.activity import activity_owner, activity_scope, current_activity_id
from core.event_bus import event_bus
from core.hooks import HookJudgment, HookMode, hook_execution, hook_journal
from core.realtime_hub import TERMINAL_EVENTS
from core.tags import tag_label
from services.activity_presentation import tool_presentation_owner, tool_targets
from services.activity_stream import ActivityStreamEncoder
from services.workspace_activity import WorkspaceActivityService


async def test_execution_limit_survives_terminal_event_snapshot_and_delta():
    service = WorkspaceActivityService()
    service.start()
    encoder = ActivityStreamEncoder()
    try:
        async with activity_scope("limited", "user_webui:1", kind="conversation") as handle:
            first = service.snapshot()["runs"][0]
            encoder.encode({"event": "activity", "epoch": "test", "run": first})
            handle.status = "budget_exhausted"
            handle.limit = {"kind": "iterations", "value": 12, "config_keys": ["max_tool_iterations"]}
        run = service.snapshot()["runs"][0]
        assert run["status"] == "budget_exhausted" and run["limit"] == handle.limit
        delta = encoder.encode({"event": "activity_end", "epoch": "test", "run": run})
        assert delta["run"]["limit"] == handle.limit
        run["limit"]["config_keys"].clear()
        assert service.get_run("limited")["limit"]["config_keys"] == ["max_tool_iterations"]
    finally:
        service.stop()


def test_activity_transport_sends_only_new_text_and_terminal_tool_changes():
    encoder = ActivityStreamEncoder()
    run = {"id": "run", "revision": 1, "status": "running", "entries": [
        {"id": "history", "kind": "text", "content": "History " * 25000},
        {"id": "tool", "kind": "tool", "status": "running", "arguments": "x" * 8000},
        {"id": "thought", "kind": "thinking", "content": "Thinking " * 3000},
    ]}
    first = {"event": "activity", "epoch": "p", "run": run}
    assert encoder.encode(first) is first
    updated = deepcopy(run)
    updated["revision"] = 20
    updated["entries"][-1]["content"] += "新进展 🙂"
    patch = encoder.encode({**first, "run": updated})
    assert patch == {"event": "activity_delta", "epoch": "p", "base_revision": 1,
                     "run": {"id": "run", "revision": 20}, "entries": [],
                     "appends": [{"id": "thought", "text": "新进展 🙂"}]}
    assert len(json.dumps(patch)) < 300
    assert len(json.dumps(first)) > 200000
    final = deepcopy(updated)
    final["revision"] = 30
    final["status"] = "completed"
    final["entries"][1].update(status="error", result="Command timed out", duration_ms=90019)
    patch = encoder.encode({**first, "event": "activity_end", "run": final})
    assert patch["base_revision"] == 20
    assert patch["run"]["status"] == "completed"
    assert patch["entries"] == [final["entries"][1]]
    assert run["entries"][1]["status"] == "running"


def test_activity_transport_handles_replacement_eviction_restart_and_snapshot():
    encoder = ActivityStreamEncoder()
    run = {"id": "a", "revision": 1, "entries": [
        {"id": "old", "kind": "text", "content": "old"},
        {"id": "thought", "kind": "thinking", "content": "original"},
    ]}
    first = {"event": "activity", "epoch": "p", "run": run}
    encoder.encode(first)
    updated = {**run, "revision": 3, "entries": [{"id": "thought", "kind": "thinking", "content": "replacement"}]}
    patch = encoder.encode({**first, "run": updated})
    assert patch["entry_order"] == ["thought"]
    assert patch["entries"] == updated["entries"]
    assert patch["appends"] == []
    snapshot = {"event": "activity_snapshot", "epoch": "p", "revision": 4, "runs": []}
    assert encoder.encode(snapshot) is snapshot
    assert encoder.encode(first) is first
    restarted = {**first, "epoch": "new"}
    assert encoder.encode(restarted) is restarted
    assert ActivityStreamEncoder().encode(restarted) is restarted
    reply = {"event": "reply", "content": "Delivered"}
    assert encoder.encode(reply) is reply


def test_activity_transport_bounds_per_connection_baselines():
    from services.workspace_activity import MAX_RUNS

    encoder = ActivityStreamEncoder()
    for index in range(MAX_RUNS + 1):
        encoder.encode({"event": "activity", "epoch": "p", "run": {"id": str(index), "revision": index + 1, "entries": []}})
    evicted = {"event": "activity_end", "epoch": "p", "run": {"id": "0", "revision": 100, "entries": []}}
    assert encoder.encode(evicted) is evicted


async def test_background_completion_updates_original_turn_after_reply_finishes(activity):
    from agent.mind.background.tasks import BackgroundTaskRegistry

    service, _ = activity
    registry = BackgroundTaskRegistry()
    released = asyncio.Event()

    async def operation():
        await released.wait()
        return '{"success": true, "description": "image result"}'

    async with activity_scope("origin", "user_webui:1#a"):
        task_id = registry.submit("user_webui:1#a", "vision", "read image", operation)
        await asyncio.sleep(0)
    assert service.snapshot()["runs"][0]["entries"][0]["status"] == "running"
    async with activity_scope("other", "user_qq:2"):
        released.set()
        await registry.wait_any("user_webui:1#a", 2, task_id=task_id)
        await asyncio.sleep(0)
    runs = {run["id"]: run for run in service.snapshot()["runs"]}
    assert runs["origin"]["entries"][0]["status"] == "done"
    assert "image result" in runs["origin"]["entries"][0]["result"]
    assert runs["other"]["entries"] == []
    await registry.close()


async def test_http_snapshots_only_copy_changed_runs_and_include_retained_ids(activity):
    service, _ = activity
    async with activity_scope("first", "user_webui:1"):
        pass
    baseline = service.snapshot()
    unchanged = service.snapshot(epoch=baseline["epoch"], since_revision=baseline["revision"])
    assert unchanged["runs"] == []
    assert unchanged["retained_ids"] == ["first"]
    async with activity_scope("second", "user_webui:1"):
        pass
    changed = service.snapshot(epoch=baseline["epoch"], since_revision=baseline["revision"])
    assert [run["id"] for run in changed["runs"]] == ["second"]
    assert changed["retained_ids"] == ["first", "second"]
    changed["runs"][0]["label"] = "Mutated client copy"
    assert service.snapshot()["runs"][-1]["label"] != "Mutated client copy"
    assert "retained_ids" not in service.snapshot(epoch="old-process", since_revision=baseline["revision"])
    service.clear_history()
    assert service.snapshot(epoch=baseline["epoch"], since_revision=changed["revision"])["retained_ids"] == []


async def test_threaded_background_registration_and_completion_publish_on_bound_loop(activity):
    from agent.mind.background.tasks import BackgroundTaskRegistry

    service, _ = activity
    registry = BackgroundTaskRegistry(loop=asyncio.get_running_loop())
    async with activity_scope("shell-origin", "user_webui:1"):
        task_id = await asyncio.to_thread(registry.register, "user_webui:1", "shell", "threaded shell")
        await asyncio.to_thread(registry.complete, task_id, True, "done")
        await asyncio.sleep(0)
    entry = service.snapshot()["runs"][0]["entries"][0]
    assert entry["status"] == "done" and entry["id"] == task_id
    await registry.close()


async def test_trigger_and_sender_remain_local_to_concurrent_runs(activity):
    service, _ = activity

    async def conversation():
        async with activity_scope("chat", "group_qq:42", kind="conversation", trigger="chat",
                                  initiator={"id": "7", "name": "Operator"}):
            await asyncio.sleep(0)
            async with activity_scope("child", "reflect:child"):
                await asyncio.sleep(0)

    async def task():
        with activity_owner(kind="task", label="Inspect", owner_id="inspect", trigger="scheduled"):
            async with activity_scope("task", "reflect:task"):
                await asyncio.sleep(0)

    await asyncio.gather(conversation(), task())
    runs = {run["id"]: run for run in service.snapshot()["runs"]}
    assert runs["chat"]["initiator"] == {"id": "7", "name": "Operator"}
    assert runs["chat"]["trigger"] == "chat"
    assert runs["chat"]["source"]["target"] == "42"
    assert runs["task"]["trigger"] == "scheduled"
    assert runs["task"]["kind"] == "task"
    assert runs["task"]["initiator"] is None
    assert runs["child"]["initiator"] is None
    assert runs["child"]["parent_id"] == "chat"
    assert runs["child"]["trigger"] == ""


async def test_cross_message_timeline_keeps_earlier_rows_discovered_after_a_correction(activity):
    from agent.context.observation import emit_cross_channel_updates
    from agent.messages import build_entity_scope

    service, _ = activity
    scope = build_entity_scope("user", "qq", "1")
    seen = {}
    async with activity_scope("run", build_entity_scope("user", "webui", "2")):
        for iteration, row in enumerate((4, 2, 4, 2), 1):
            await emit_cross_channel_updates([{"role": "system", "content": str(row),
                "_source": {"origin": "cross_channel_narrative", "scope": scope, "id": row}}], seen, iteration)
    notices = service.snapshot()["runs"][0]["entries"]
    assert [notice["items"][0]["message_id"] for notice in notices] == ["4", "2"]


async def test_context_updates_preserve_source_and_only_observe_new_cross_messages(activity):
    from copy import deepcopy

    from agent.context.observation import emit_context_update, emit_cross_channel_updates
    from core.activity import ACTIVITY_TEXT_LIMIT

    service, frames = activity
    messages = [{"role": "user", "content": "[channel:qq][uid:1] 新消息",
                 "_source": {"origin": "cross_channel_narrative", "scope": "user_qq:1", "id": 2,
                             "ts_ns": 1000000000, "role": "user"}}]
    original = deepcopy(messages)
    seen = {}
    async with activity_scope("run", "user_webui:1#main"):
        await emit_cross_channel_updates(messages, seen, 1)
        await emit_cross_channel_updates(messages, seen, 2)
        async with activity_scope("child", "reflect:child"):
            await emit_context_update([{"role": "system", "content": "[push:devops] 完成"}],
                                      origin="push", scope="user_webui:1#main", iteration=3)
        await emit_context_update([{"role": "user", "content": "x" * (ACTIVITY_TEXT_LIMIT + 5)}],
                                  origin="conversation", scope="user_webui:1#main", iteration=3, deferred=2)
    assert messages == original
    runs = {run["id"]: run for run in service.snapshot()["runs"]}
    entries = runs["run"]["entries"]
    assert len(entries) == 2
    assert entries[0]["kind"] == "notice" and entries[0]["iteration"] == 1
    assert entries[0]["items"][0]["source"]["scope"] == "user_qq:1"
    assert entries[0]["items"][0]["role"] == "user"
    assert entries[0]["items"][0]["message_id"] == "2"
    assert entries[1]["truncated"] and entries[1]["deferred"] == 2
    assert len(entries[1]["items"][0]["content"]) == ACTIVITY_TEXT_LIMIT
    assert runs["child"]["entries"][0]["origin"] == "push"
    assert frames


async def test_context_and_blocked_tools_are_visible_with_terminal_truth(activity):
    service, _ = activity
    async with activity_scope("run", "user_qq:1"):
        await event_bus.emit("activity_context", {"status": "running"})
        await event_bus.emit("activity_context", {"status": "done", "duration_ms": 250,
            "block_count": 1, "blocks": [{"layer": "relation", "label": "关联", "content": "[uid:1] 证据"}]})
        await event_bus.emit("thinking_tool_end", {"tool_id": "denied", "tool_name": "inspect",
            "arguments": '{"target":"user_qq:1"}', "success": False, "result": '{"error":"禁止调用","hint":"调整参数"}'})
    entries = service.snapshot()["runs"][0]["entries"]
    assert len(entries) == 2
    assert entries[0]["duration_ms"] == 250
    assert entries[0]["blocks"][0]["content"] == "[uid:1] 证据"
    assert entries[1]["status"] == "error"
    assert "调整参数" in entries[1]["result"]


async def test_observed_preparation_and_tools_keep_concurrent_scopes_and_terminal_states(activity, monkeypatch):
    from agent.context.observation import observe_preparation
    from agent.context.preparation import allocate_recollection
    from agent.mind.diagnostics import ExecutionDiagnostics
    from agent.mind.execution import tool_execution
    from core.tool_context import tool_request

    service, _ = activity
    diagnostics = ExecutionDiagnostics()
    diagnostics.start()
    monkeypatch.setattr(tool_execution, "check_tool_permission", AsyncMock(return_value=None))
    monkeypatch.setattr("agent.hooks.hooks_active", lambda _: False)

    @observe_preparation
    async def prepare(messages):
        await asyncio.sleep(0)
        report = allocate_recollection([], messages).report("deep")
        await event_bus.emit("activity_context", {"status": "running", "recall": report})
        report["level"] = "off"  # 观测持有自己的副本，终态摘要保留同一轮统计。
        return messages

    async def execute(tc):
        await asyncio.sleep(0)
        scope = current_activity_id.get()
        if scope == "user_qq:2":
            raise asyncio.CancelledError("stop")
        return scope

    monkeypatch.setattr(tool_execution.EntityRegistry, "execute_tool_call", execute)

    async def work(scope, cancelled):
        mind = SimpleNamespace(set_phase=lambda phase: None, memory_store=None)
        messages = [{"role": "system", "content": scope, "_layer": "memory"}]
        with tool_request(scope=scope):
            async with activity_scope(scope, scope):
                assert await prepare(messages) is messages
                call = tool_execution.execute_one_tool(mind, SimpleNamespace(name="inspect", id="same-id", arguments="{}"),
                                                       0, SimpleNamespace(entity_scope=scope))
                if cancelled:
                    with pytest.raises(asyncio.CancelledError):
                        await call
                else:
                    assert await call == scope
                step = diagnostics.snapshot(scope=scope)["runs"][0]["steps"][-1]
                assert step["status"] == ("interrupted" if cancelled else "completed")
                assert not diagnostics.snapshot(scope=scope)["runs"][0]["active_steps"]

    try:
        await asyncio.gather(work("user_webui:1#a", False), work("user_qq:2", True))
        runs = {run["scope"]: run for run in service.snapshot()["runs"]}
        for scope, cancelled in [("user_webui:1#a", False), ("user_qq:2", True)]:
            context, tool = runs[scope]["entries"]
            assert context["blocks"][0]["content"] == scope
            assert context["recall"]["level"] == "deep"
            assert context["recall"]["evidence"]["injected_chars"] == len(scope)
            assert tool["status"] == ("interrupted" if cancelled else "done")
            assert tool["duration_ms"] >= 0
    finally:
        diagnostics.stop()


async def test_skill_facts_survive_entry_eviction_and_only_promote_successful_reads(activity, monkeypatch):
    service, _ = activity
    monkeypatch.setattr("services.activity_entries.MAX_ENTRIES", 2)
    async with activity_scope("skill-run", "user_qq:1"):
        mcp_state = {"name": "deploy", "configured": True, "enabled": True, "connected": True, "activation": "sleeping", "tool_count": 2}
        facts = [{"name": "deploy-check", "mode": "candidate", "description": "Inspect first", "score": 0.4,
                  "mcp_status": [{**mcp_state, "url": "must-not-be-projected", "api_key": "must-not-be-projected"}]},
                 {"name": "not-used", "mode": "candidate", "description": "Candidate only"}]
        await event_bus.emit("activity_context", {"status": "done", "skills": facts})
        for call, name, success, result in [
            ("running", "not-used", None, ""), ("failure", "not-used", False, '{"error":"Missing"}'),
            ("read", "deploy-check", True, '{"ok":true,"name":"deploy-check","content":"long'),
        ]:
            await event_bus.emit("thinking_tool_start", {"tool_id": call, "tool_name": "get_skill", "arguments": json.dumps({"name": name})})
            if success is not None:
                await event_bus.emit("thinking_tool_end", {"tool_id": call, "success": success, "result": result, "result_truncated": success})
        await event_bus.emit("activity_context", {"status": "done", "skills": facts})
    run = service.snapshot()["runs"][0]
    assert len(run["entries"]) == 2 and run["truncated"]
    assert run["skills"][0] == {"name": "deploy-check", "mode": "read", "description": "Inspect first", "score": 0.4, "state": "", "truncated": True, "mcp_status": [mcp_state]}
    assert run["skills"][1]["mode"] == "candidate"
    assert facts[0]["mode"] == "candidate"


async def test_skill_summary_has_a_per_run_bound(activity):
    service, _ = activity
    async with activity_scope("bound", "reflect:test"):
        for batch in range(4):
            await event_bus.emit("activity_context", {"status": "done", "skills": [
                {"name": f"skill-{batch}-{i}", "mode": "candidate", "description": "x" * 1000}
                for i in range(16)]})
    run = service.snapshot()["runs"][0]
    assert len(run["skills"]) == 32 and run["truncated"]
    assert all(len(skill["description"]) == 300 for skill in run["skills"])


async def test_child_without_final_output_is_not_marked_completed(activity):
    service, _ = activity
    async with activity_scope("parent", "user_qq:1"):
        await event_bus.emit("delegation_started", {"delegation_id": "child", "goal": "验证"})
        with activity_owner(kind="delegation", label="验证", owner_id="child"):
            async with activity_scope("child-run", "reflect:child"):
                pass
        await event_bus.emit("delegation_resolved", {"delegation_id": "child", "success": False, "error": "未提交总结"})
    runs = service.snapshot()["runs"]
    assert runs[0]["entries"][0]["status"] == "error"
    assert runs[1]["status"] == "failed"
    assert runs[1]["error"] == "未提交总结"


async def test_background_hook_keeps_parent_until_finished(activity):
    service, _ = activity
    started, release = asyncio.Event(), asyncio.Event()

    async def work():
        async with hook_execution("review", "after_reply", HookMode.ASYNC):
            started.set()
            await release.wait()

    async with activity_scope("hook-parent", "user_qq:1", kind="conversation"):
        task = asyncio.create_task(work())
        await started.wait()
    async with activity_scope("next-turn", "user_webui:1", kind="conversation"):
        pass
    snapshot = service.clear_history()
    assert {run["id"] for run in snapshot["runs"]} == {"hook-parent"}
    release.set()
    await task
    parent = next(run for run in service.snapshot()["runs"] if run["id"] == "hook-parent")
    assert parent["entries"][0]["status"] == "done"
    assert parent["entries"][0]["mode"] == "async"


async def test_judgment_records_survive_hook_updates_with_scope_isolation(activity):
    service, _ = activity

    async def work(scope):
        async with activity_scope(scope, scope):
            async with hook_execution("review", "after_reply", HookMode.ASYNC) as hook:
                for index in range(10):
                    item = HookJudgment(str(index), "Jev", scope, 1, 0.1, status="skip", duration_ms=24)
                    item.reason = 'password="do-not-expose"'
                    hook.judgments.append(item)
                    await hook.publish()
                    await asyncio.sleep(0)
                hook.phase, hook.operation, hook.detail = "model", "get_skill", "Done"
                await hook.publish()
                return hook.id

    ids = await asyncio.gather(work("user_qq:42"), work("user_webui:42"))
    runs = service.snapshot()["runs"]
    for run in runs:
        entry = run["entries"][0]
        assert entry["status"] == "done" and entry["detail"] == "Done"
        assert len(entry["judgments"]) == 8
        assert all(item["task"] == run["scope"] and item["status"] == "skip" for item in entry["judgments"])
        assert "do-not-expose" not in str(entry)
    recent = hook_journal.snapshot()["recent"]
    assert all(any(item["id"] == key and len(item["judgments"]) == 8 for item in recent) for key in ids)


@pytest.fixture
def activity(monkeypatch):
    frames = []
    monkeypatch.setattr("services.workspace_activity.publish", lambda frame, **_: frames.append(frame))
    service = WorkspaceActivityService()
    service.start()
    yield service, frames
    service.stop()


async def test_parallel_and_nested_runs_keep_their_own_tools(activity):
    service, frames = activity

    async def work(run_id, scope):
        async with activity_scope(run_id, scope):
            await event_bus.emit("assistant_delta", {"turn_id": run_id, "delta": scope, "reasoning": True})
            await event_bus.emit("thinking_tool_start", {"tool_id": "same-call-id", "tool_name": "inspect", "arguments": '{"target":"group_qq:42"}'})
            await asyncio.sleep(0)
            await event_bus.emit("thinking_tool_end", {"tool_id": "same-call-id", "success": True, "result": scope, "duration_ms": 42})

    async with activity_scope("parent", "group_qq:42"):
        with activity_owner(kind="delegation", label="Validate deployment", owner_id="child", scope="group_qq:42"):
            await asyncio.gather(work("a", "reflect_a"), work("b", "reflect_b"))
    assert current_activity_id.get() == ""
    runs = {run["id"]: run for run in service.snapshot()["runs"]}
    for key in ("a", "b"):
        assert runs[key]["parent_id"] == "parent"
        assert runs[key]["kind"] == "delegation"
        assert runs[key]["source"]["channel"] == "qq"
        assert runs[key]["entries"][-1]["result"] == f"reflect_{key}"
    assert runs["parent"]["entries"] == []
    assert frames[-1]["event"] == "activity_end"
    assert "activity_end" in TERMINAL_EVENTS


async def test_slow_subscriber_receives_latest_completion_and_independent_runs(activity, monkeypatch):
    from core import realtime_hub

    service, _ = activity
    monkeypatch.setattr("services.workspace_activity.publish", realtime_hub.publish)
    sub = realtime_hub.subscribe()
    try:
        async with activity_scope("slow", "group_qq:42"):
            await event_bus.emit("thinking_tool_start", {"tool_id": "tool", "tool_name": "inspect"})
            async with activity_scope("other", "user_webui:1"):
                await event_bus.emit("assistant_delta", {"delta": "Other channel"})
            realtime_hub.publish({"event": "reply", "content": "Delivered"})
            for _ in range(300):
                await event_bus.emit("assistant_delta", {"delta": "x"})
                if timer := service._pending.get("slow"):
                    timer.cancel()
                service._flush("slow")
            await event_bus.emit("thinking_tool_end", {"tool_id": "tool", "success": True, "result": "Done"})
        frames = [sub.queue.get_nowait() for _ in range(sub.queue.qsize())]
        assert [frame["event"] for frame in frames] == ["activity_end", "reply", "activity_end"]
        assert frames[0]["run"]["id"] == "other"
        assert frames[-1]["run"] == next(run for run in service.snapshot()["runs"] if run["id"] == "slow")
        assert frames[-1]["run"]["entries"][0]["status"] == "done"
        assert not sub.dead
    finally:
        realtime_hub.unsubscribe(sub)


async def test_tool_id_reuse_keeps_prior_results_and_stream_identity(activity):
    service, _ = activity
    async with activity_scope("reuse", "reflect:test"):
        for name in ("write_file", "read_file", "denied"):
            await event_bus.emit("thinking_llm_start", {"model": "local"})
            call = {"tool_id": "tc_0", "tool_name": name}
            if name != "denied":
                await event_bus.emit("thinking_tool_start", call)
            await event_bus.emit("thinking_tool_end", {**call, "success": name != "denied", "result": name})
    tools = [entry for entry in service.get_run("reuse")["entries"] if entry["kind"] == "tool"]
    assert [(t["name"], t.get("result"), t["status"]) for t in tools] == [
        ("write_file", "write_file", "done"), ("read_file", "read_file", "done"), ("denied", "denied", "error"),
    ]
    assert len({t["id"] for t in tools}) == 3


async def test_stream_text_stays_current_and_redacted_across_reads_and_end(activity):
    from core.sanitizer import sanitize_text

    service, frames = activity
    first = "test sk-" + "a" * 32
    async with activity_scope("stream", "reflect:test"):
        await event_bus.emit("assistant_delta", {"delta": first})
        snapshot = service.snapshot()
        await event_bus.emit("assistant_delta", {"delta": "tail"})
        await event_bus.emit("assistant_delta", {"delta": " ✅"})
        delta = service.snapshot(epoch=snapshot["epoch"], since_revision=snapshot["revision"])
        current = service.get_run("stream")
        assert delta["runs"] == [current]
        assert current["revision"] == snapshot["revision"] + 2
        assert current["entries"][0]["content"] == sanitize_text(first + "tail ✅")
        assert snapshot["runs"][0]["entries"][0]["content"] == sanitize_text(first)
        await event_bus.emit("assistant_delta", {"reasoning": True, "delta": "inspect"})
        await event_bus.emit("assistant_delta", {"reasoning": True, "delta": " again"})
        await event_bus.emit("thinking_tool_start", {"tool_id": "inspect", "tool_name": "read_file"})
        await event_bus.emit("assistant_delta", {"delta": "finished"})
    assert frames[-1]["run"] == service.get_run("stream")
    assert [e.get("content") for e in frames[-1]["run"]["entries"]] == [
        sanitize_text(first + "tail ✅"), "inspect again", None, "finished",
    ]
    assert "tail" not in json.dumps(frames)


async def test_stream_rechecks_limits_when_tool_results_grow_during_output(activity):
    from core.activity import ACTIVITY_TEXT_LIMIT

    service, _ = activity
    async with activity_scope("long", "reflect:test"):
        for i in range(15):
            await event_bus.emit("thinking_tool_end", {"tool_id": str(i), "tool_name": "read_file",
                                                       "success": True, "result": "r" * 15000})
        await event_bus.emit("thinking_tool_start", {"tool_id": "late", "tool_name": "read_file"})
        await event_bus.emit("assistant_delta", {"delta": "first"})
        await event_bus.emit("assistant_delta", {"delta": " second"})
        await event_bus.emit("thinking_tool_end", {"tool_id": "late", "success": True, "result": "s" * 15500})
        early = service.get_run("long")
        assert early["entries"][-1]["content"] == "first second"
        assert not early["truncated"]
        await event_bus.emit("assistant_delta", {"delta": "x" * ACTIVITY_TEXT_LIMIT + " end"})
        latest = service.get_run("long")
        assert latest["truncated"] and len(latest["entries"]) == len(early["entries"]) - 1
        assert latest["entries"][-1]["truncated"]
        assert latest["entries"][-1]["content"] == "x" * (ACTIVITY_TEXT_LIMIT - 4) + " end"
        assert early["entries"][-1]["content"] == "first second"


async def test_stream_frames_keep_their_own_history_after_tool_completion_and_reset(activity):
    service, frames = activity

    async def frame(text: str):
        await event_bus.emit("assistant_delta", {"delta": text})
        service._pending["live"].cancel()
        service._flush("live")
        return frames[-1]["run"]["entries"]

    async with activity_scope("live", "reflect:test"):
        await event_bus.emit("thinking_tool_start", {"tool_id": "a", "tool_name": "read_file"})
        first = await frame("one")
        copy = service.get_run("live")
        copy["entries"][0]["status"] = "edited"
        next_frame = await frame(" two")
        assert first[0] is next_frame[0] and first[0]["status"] == "running"
        assert first[-1]["content"] == "one" and next_frame[-1]["content"] == "one two"
        await event_bus.emit("thinking_tool_end", {"tool_id": "a", "success": True, "result": "saved"})
        completed = await frame(" three")
        assert completed[0]["result"] == "saved" and "result" not in first[0]
        assert completed == service.snapshot()["runs"][0]["entries"]
        await event_bus.emit("assistant_delta", {"delta": "discard me"})
        await event_bus.emit("assistant_delta", {"reset": True})
        fallback = await frame("replacement")
        assert [entry.get("content") for entry in fallback] == [None, "replacement"]
        assert completed[-1]["content"] == "one two three"
    assert frames[-1]["run"]["entries"] == fallback


async def test_pending_stream_and_old_timer_cannot_reappear_after_eviction(activity, monkeypatch):
    service, frames = activity
    monkeypatch.setattr("services.workspace_activity.MAX_RUNS", 1)
    await service._start({"turn_id": "first"})
    await service._delta({"turn_id": "first", "delta": "evicted"})
    timer = service._pending["first"]
    await service._start({"turn_id": "second"})
    assert timer.cancelled()
    await service._start({"turn_id": "first"})
    await service._delta({"turn_id": "first", "delta": "only retained"})
    service.stop()
    assert frames[-1]["run"]["entries"][-1]["content"] == "only retained"
    assert frames[-1]["run"]["status"] == "interrupted"
    assert not service._entries._tails


async def test_empty_exception_message_does_not_make_a_model_failure_successful(activity):
    service, _ = activity
    async with activity_scope("empty-error", "chat"):
        for cancelled in (True, False):
            identity = {"model": "demo", "call_id": str(cancelled)}
            await event_bus.emit("thinking_llm_start", identity)
            await event_bus.emit("thinking_llm_end", {**identity, "success": False, "error": "", "cancelled": cancelled})
    entries = service.get_run("empty-error")["entries"]
    assert [entry["status"] for entry in entries if entry["kind"] == "model"] == ["interrupted", "error"]


async def test_fallback_reset_only_replaces_current_generation(activity):
    service, _ = activity
    async with activity_scope("run", "user_webui:web_user#chat1"):
        await event_bus.emit("thinking_llm_start", {"model": "fast"})
        await event_bus.emit("assistant_delta", {"delta": "Earlier thought", "reasoning": True})
        await event_bus.emit("thinking_llm_end", {"reasoning_content": "Earlier thought", "duration_ms": 3, "ttft_ms": 1,
            "usage": {"total_input_tokens": 100, "cache_read_input_tokens": 90,
                      "cache_creation_input_tokens": 8, "cache_observable": True}})
        await event_bus.emit("thinking_llm_start", {"model": "fast"})
        await event_bus.emit("assistant_delta", {"delta": "Partial output"})
        await event_bus.emit("assistant_delta", {"reset": True})
        await event_bus.emit("thinking_llm_end", {"model": "backup", "content": "Complete fallback", "reasoning_content": "Final thought", "duration_ms": 5,
            "usage": {"total_input_tokens": 200, "cache_read_input_tokens": 150, "cache_observable": True}})
    entries = service.snapshot()["runs"][0]["entries"]
    assert [entry["content"] for entry in entries if "content" in entry] == ["Earlier thought", "Final thought", "Complete fallback"]
    models = [entry for entry in entries if entry["kind"] == "model"]
    assert models[0]["ttft_ms"] == 1 and models[1]["ttft_ms"] is None
    assert models[0]["usage"]["cache_read_input_tokens"] == 90
    assert models[0]["usage"]["cache_creation_input_tokens"] == 8
    assert "cache_creation_input_tokens" not in models[1]["usage"]
    assert [model["name"] for model in models] == ["fast", "backup"]
    assert models[1]["usage"]["cache_read_input_tokens"] == 150


async def test_model_calls_pair_by_identity_without_rendering_compression_as_reply(activity):
    service, _ = activity
    async with activity_scope("run", "reflect:one", can_stop=True):
        await event_bus.emit("thinking_llm_start", {"model": "same", "call_id": "compress", "purpose": "compress"})
        await event_bus.emit("thinking_llm_start", {"model": "same", "call_id": "reply", "purpose": "reflect"})
        await event_bus.emit("thinking_llm_end", {"model": "summary-backup", "call_id": "compress", "purpose": "compress", "content": "Private summary", "duration_ms": 10})
        await event_bus.emit("thinking_llm_end", {"call_id": "reply", "purpose": "reflect", "content": "Reflection", "duration_ms": 20})
    run = service.get_run("run")
    assert run["can_stop"] is False
    assert [(entry["call_id"], entry["duration_ms"]) for entry in run["entries"] if entry["kind"] == "model"] == [("compress", 10), ("reply", 20)]
    assert [entry["name"] for entry in run["entries"] if entry["kind"] == "model"] == ["summary-backup", "same"]
    assert [entry["content"] for entry in run["entries"] if entry["kind"] == "text"] == ["Reflection"]


async def test_processing_phases_publish_start_and_cancelled_terminal(activity):
    from core.activity import activity_step

    service, _ = activity
    async with activity_scope("run", "reflect:one"):
        with pytest.raises(asyncio.CancelledError):
            async with activity_step("context_summary"):
                assert service.get_run("run")["entries"][0]["status"] == "running"
                raise asyncio.CancelledError
    assert service.get_run("run")["entries"][0]["status"] == "interrupted"


async def test_cancel_and_error_close_running_tools(activity, monkeypatch):
    service, _ = activity
    clock = 1000.0
    monkeypatch.setattr("services.workspace_activity.time.time", lambda: clock)
    with pytest.raises(asyncio.CancelledError):
        async with activity_scope("cancel", "group_qq:1"):
            await event_bus.emit("thinking_tool_start", {"tool_id": "tool", "tool_name": "sleep"})
            clock += 2.5
            raise asyncio.CancelledError
    with pytest.raises(ValueError):
        async with activity_scope("error", "group_qq:2"):
            raise ValueError("model unavailable")
    runs = service.snapshot()["runs"]
    assert runs[0]["status"] == "cancelled"
    assert runs[0]["entries"][0]["status"] == "interrupted"
    assert runs[0]["entries"][0]["duration_ms"] == 2500
    assert runs[1]["status"] == "failed"
    assert "model unavailable" in runs[1]["error"]
    assert current_activity_id.get() == ""


async def test_background_delegation_outlives_parent_and_plan_keeps_steps(activity):
    service, _ = activity
    async with activity_scope("parent", "group_qq:1"):
        await event_bus.emit("plan_submitted", {"plan_id": "plan", "goal": "Review", "steps": [{"content": "Inspect"}]})
        await event_bus.emit("plan_step_updated", {"plan_id": "plan", "step_index": 0, "step_status": "completed", "note": "Verified"})
        await event_bus.emit("plan_status_changed", {"plan_id": "plan", "goal_status": "completed"})
        await event_bus.emit("delegation_started", {"delegation_id": "agent", "goal": "Review asynchronously", "background": True})
        with activity_owner(kind="delegation", label="Review asynchronously", owner_id="agent"):
            async with activity_scope("child", "reflect_1"):
                pass
    assert service.snapshot()["runs"][0]["entries"][1]["status"] == "running"
    await event_bus.emit("delegation_resolved", {"delegation_id": "agent", "success": True, "output": "Checked"})
    entries = service.snapshot()["runs"][0]["entries"]
    assert entries[0]["steps"][0]["note"] == "Verified"
    assert entries[1]["result"] == "Checked"


async def test_file_changes_do_not_depend_on_web_channel(activity, monkeypatch, tmp_path):
    service, frames = activity
    monkeypatch.setattr("services.filesystem.workspace_root", lambda: str(tmp_path))
    async with activity_scope("file", "group_any_channel:42"):
        await event_bus.emit("file_diff", {"path": str(tmp_path / "new.txt"), "move_from": str(tmp_path / "old.txt"), "diff": "", "binary": True, "operation": "renamed", "truncated": True})
    frame = next(frame for frame in frames if frame["event"] == "file_diff")
    assert frame["path"] == "new.txt"
    assert frame["move_from"] == "old.txt"
    assert frame["binary"] is True
    assert frame["operation"] == "renamed"
    assert frame["truncated"] is True
    assert service.snapshot()["runs"][0]["entries"][0]["path"] == "new.txt"


async def test_snapshot_is_detached_and_subscription_is_idempotent(activity):
    service, _ = activity
    async with activity_scope("run", "group_qq:42"):
        service.start()
        await event_bus.emit("assistant_delta", {"delta": "once"})
        snapshot = service.snapshot()
        snapshot["runs"][0]["entries"].clear()
        assert service.snapshot()["runs"][0]["entries"][0]["content"] == "once"
        assert service.snapshot()["runs"][0]["status"] == "running"


async def test_process_records_and_content_are_bounded(activity):
    from services.activity_entries import MAX_RUN_TEXT, text_size
    from services.workspace_activity import MAX_RUNS

    service, _ = activity
    for index in range(MAX_RUNS + 10):
        await service._start({"turn_id": str(index), "scope": "user_test:1"})
    assert len(service.snapshot()["runs"]) == MAX_RUNS
    for index in range(40):
        await service._tool_end({"turn_id": str(MAX_RUNS + 9), "tool_id": f"tool-{index}",
                                 "tool_name": "read_file", "result": "x" * 16000, "success": True})
    current = service.snapshot()["runs"][-1]
    assert current["truncated"] is True
    assert text_size(current["entries"]) <= MAX_RUN_TEXT
    restarted = WorkspaceActivityService()
    assert restarted.snapshot()["runs"] == []
    assert restarted.snapshot()["epoch"] != service.snapshot()["epoch"]


def test_targets_decode_tags_without_inventing_routes():
    tags = tag_label("channel", "custom") + tag_label("name", "one[two]\\three")
    targets = tool_targets(json.dumps({"target": tags, "message": "[uid:fake]", "path": "notes/a.md"}))
    assert targets == [{"key": "channel", "value": "custom"}, {"key": "name", "value": "one[two]\\three"}, {"key": "path", "value": "notes/a.md"}]


async def test_clear_history_keeps_current_family_and_concurrent_work(activity, monkeypatch):
    service, frames = activity
    clock = 1.0
    monkeypatch.setattr("services.workspace_activity.time.time", lambda: clock)
    async with activity_scope("previous", "group_qq:1"):
        clock = 2.0
    clock = 10.0
    async with activity_scope("parent", "group_qq:1"):
        await event_bus.emit("thinking_tool_end", {"tool_id": "done", "tool_name": "inspect", "success": True, "result": "Keep this result"})
        clock = 11.0
    clock = 12.0
    async with activity_scope("parallel", "group_telegram:1"):
        clock = 14.0
    clock = 16.0
    await service._start({"turn_id": "child", "parent_id": "parent", "scope": "reflect:child"})
    snapshot = service.clear_history()
    assert [run["id"] for run in snapshot["runs"]] == ["parent", "child"]
    assert snapshot["runs"][0]["entries"][0]["result"] == "Keep this result"
    assert snapshot["runs"][-1]["status"] == "running"
    assert frames[-1]["event"] == "activity_snapshot"
    assert "activity_snapshot" in TERMINAL_EVENTS
    await service._tool_end({"turn_id": "child", "tool_id": "continued", "tool_name": "inspect", "success": True, "result": "Still running"})
    assert service.snapshot()["runs"][-1]["entries"][-1]["result"] == "Still running"


async def test_clear_history_removes_all_completed_rounds_and_is_idempotent(activity, monkeypatch):
    service, frames = activity
    for clock in (1.0, 2.0, 3.0):
        monkeypatch.setattr("services.workspace_activity.time.time", lambda: clock)
        async with activity_scope(str(clock), "group_qq:1"):
            pass
    snapshot = service.clear_history()
    assert snapshot["runs"] == []
    assert frames[-1] == {"event": "activity_snapshot", **snapshot}
    frame_count = len(frames)
    assert service.clear_history() == snapshot
    assert len(frames) == frame_count
    assert not service._pending


async def test_long_background_run_does_not_keep_unrelated_finished_history(activity, monkeypatch):
    service, _ = activity
    monkeypatch.setattr("services.workspace_activity.time.time", lambda: 1.0)
    await service._start({"turn_id": "background", "scope": "reflect:job"})
    for clock in (2.0, 3.0, 4.0):
        monkeypatch.setattr("services.workspace_activity.time.time", lambda: clock)
        async with activity_scope(str(clock), "user_webui:1"):
            pass
    assert [run["id"] for run in service.clear_history()["runs"]] == ["background"]


@pytest.mark.parametrize("status", ["queued", "running"])
async def test_clear_history_keeps_unsettled_family_until_background_work_finishes(activity, status):
    service, _ = activity
    async with activity_scope("parent", "user_webui:1"):
        service._entries.append(service._runs["parent"], {"kind": "delegation", "status": status})
        async with activity_scope("finished-child", "reflect:child"):
            pass
    async with activity_scope("latest", "user_webui:1"):
        pass
    assert {run["id"] for run in service.clear_history()["runs"]} == {"parent", "finished-child"}
    service._runs["parent"]["entries"][0]["status"] = "done"
    assert service.clear_history()["runs"] == []


@pytest.mark.parametrize(("module", "expected"), [
    ("entities.filesystem.tools", "entity:filesystem"),
    ("channels.demo.tools", "channel:demo"),
    ("agent.mind.tools.memory", ""),
])
def test_tool_render_owner_comes_from_registration_not_arguments(monkeypatch, module, expected):
    from core.entity import EntityRegistry

    def handler():
        pass

    handler.__module__ = module
    monkeypatch.setattr(EntityRegistry, "get", lambda name: SimpleNamespace(func=handler, entity_class=None))
    assert tool_presentation_owner("any_tool") == expected


@pytest.mark.parametrize(("source", "expected"), [("channel.demo", "channel:demo"), ("channel.auto", "")])
def test_channel_bridge_owner_uses_registered_source(monkeypatch, source, expected):
    from core.entity import EntityRegistry

    def handler():
        pass

    handler.__module__ = "agent.channel.tool_bridge"
    monkeypatch.setattr(EntityRegistry, "get", lambda name: SimpleNamespace(func=handler, source=source))
    assert tool_presentation_owner("specific_channel_tool") == expected


async def test_structured_tool_failure_is_rendered_as_failure(activity, monkeypatch):
    from agent.llm.types import ToolCall
    from agent.mind.execution.tool_execution import execute_one_tool

    service, _ = activity
    monkeypatch.setattr("agent.mind.execution.tool_execution.check_tool_permission", AsyncMock(return_value=None))
    monkeypatch.setattr("core.entity.EntityRegistry.execute_tool_call",
                        AsyncMock(return_value='{"success":false,"error":"Invalid destination","retryable":false}'))
    mind = SimpleNamespace(set_phase=lambda _: None, memory_store=None)
    async with activity_scope("failure", "group_qq:42"):
        await execute_one_tool(mind, ToolCall(id="send", name="send_message", arguments='{"target":"missing"}'), 0)
    entry = service.snapshot()["runs"][0]["entries"][0]
    assert entry["status"] == "error"
    assert "Invalid destination" in entry["result"]
    assert "retryable" in entry["result"]


@pytest.mark.parametrize(("name", "payload", "status", "outcome"), [
    ("send_message", {"ok": True}, "error", "unknown"),
    ("send_message", {"outcome": "unknown", "error": "connection lost"}, "error", "unknown"),
    ("memorize", {"outcome": "deferred", "code": "INPUT_REVISED"}, "deferred", "deferred"),
    ("wait_background_tasks", {"ok": True, "reason": "timeout", "done": False}, "done", "incomplete"),
    ("wait_background_tasks", {"ok": True, "reason": "completed", "task_success": False}, "error", None),
    ("wait_background_tasks", {"ok": True, "reason": "completed", "task_success": True, "completion_ready": True}, "done", None),
    ("launch", {"ok": True, "status": "accepted", "task_id": "t"}, "done", "accepted"),
])
async def test_activity_reports_operation_even_when_lookup_returns_ok(activity, monkeypatch, name, payload, status, outcome):
    import json

    from agent.llm.types import ToolCall
    from agent.mind.execution.tool_execution import execute_one_tool

    service, _ = activity
    monkeypatch.setattr("agent.mind.execution.tool_execution.check_tool_permission", AsyncMock(return_value=None))
    monkeypatch.setattr("core.entity.EntityRegistry.execute_tool_call", AsyncMock(return_value=json.dumps(payload)))
    mind = SimpleNamespace(set_phase=lambda _: None, memory_store=None)
    async with activity_scope("receipt", "group_qq:42"):
        await execute_one_tool(mind, ToolCall(id="op", name=name, arguments="{}"), 0)
    entry = service.snapshot()["runs"][0]["entries"][0]
    assert (entry["status"], entry.get("outcome")) == (status, outcome)


async def test_cancelled_child_closes_parent_delegation_entry(activity):
    service, _ = activity
    async with activity_scope("parent", "group_qq:42"):
        await event_bus.emit("delegation_started", {"delegation_id": "child", "goal": "Review"})
        with activity_owner(kind="delegation", label="Review", owner_id="child"):
            with pytest.raises(asyncio.CancelledError):
                async with activity_scope("child-run", "reflect_1"):
                    raise asyncio.CancelledError
    entry = service.snapshot()["runs"][0]["entries"][0]
    assert entry["status"] == "cancelled"

async def test_web_turn_carries_coverage_and_per_attempt_effort_through_terminal_delta(activity):
    from agent.messages import build_entity_scope

    service, _ = activity
    scope = build_entity_scope("user", "webui", "web_user", "tab")
    async with activity_scope("turn", scope, kind="conversation", message_id="start-1") as handle:
        handle.through_message_id = 12
        await event_bus.emit("thinking_llm_start", {"model": "primary", "call_id": "first"})
        await event_bus.emit("thinking_llm_dispatch", {"model": "primary", "call_id": "first", "reasoning_effort": "low"})
        live = service.get_run("turn")
        assert live["message_id"] == "start-1" and live["started_at"] == handle.started_at
        assert live["entries"][0]["reasoning_effort"] == "low"
        route = {"model_id": "key/backup", "requested": "plan/primary", "fallback": True,
                 "billing": "metered", "provider_id": "key"}
        await event_bus.emit("thinking_llm_end", {"model": "backup", "call_id": "first", "reasoning_effort": "off",
                             "route": {**route, "api_key": "private", "prompt": "private"},
                             "usage": {"total_input_tokens": 75, "cache_read_input_tokens": 30, "cache_observable": True}})
        handle.through_message_id = 14
    final = service.get_run("turn")
    assert final["status"] == "completed" and final["through_message_id"] == 14
    assert final["entries"][0]["name"] == "backup" and final["entries"][0]["reasoning_effort"] == "off"
    encoder = ActivityStreamEncoder()
    encoder.encode({"event": "activity", "epoch": "one", "run": live})
    delta = encoder.encode({"event": "activity_end", "epoch": "one", "run": final})
    assert delta["run"]["through_message_id"] == 14
    assert delta["entries"][0]["reasoning_effort"] == "off"
    assert delta["entries"][0]["route"] == route
