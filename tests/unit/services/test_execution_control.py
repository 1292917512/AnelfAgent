"""Web 轮次控制的隔离、幂等与安全续接。"""

from __future__ import annotations

import asyncio
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.mind.background.tasks import BackgroundTaskRegistry
from agent.mind.interrupt import InterruptRegistry
from agent.mind.mind import Mind
from services import execution_control as control
from services.chat import ChatService
from services.workspace_activity import WorkspaceActivityService


@pytest.fixture
def execution(monkeypatch):
    projection = WorkspaceActivityService()
    monkeypatch.setattr("services.workspace_activity.publish", lambda *a, **kw: None)
    monkeypatch.setattr(control, "workspace_activity", projection)
    interrupts = InterruptRegistry()
    scope = ChatService.scope_for_chat("test")
    active_scopes: set[str] = set()
    mind = SimpleNamespace(
        active_reply_scopes=active_scopes, _active_scopes=active_scopes,
        interrupts=interrupts, background_tasks=BackgroundTaskRegistry(),
        pfc=SimpleNamespace(peek_all_tasks=lambda: []),
    )

    mind.interrupt = MethodType(Mind.interrupt, mind)
    runtime = SimpleNamespace(mind=mind, pfc=mind.pfc, delegation_manager=SimpleNamespace(cancel_scope=Mock(return_value=1)))
    monkeypatch.setattr(control, "get_runtime", lambda: runtime)
    monkeypatch.setattr("services.chat.get_runtime", lambda: runtime)
    send = AsyncMock()
    monkeypatch.setattr(ChatService, "send_message", send)
    yield projection, mind, scope, send
    projection.stop()


async def start(projection, scope, run_id="run"):
    await projection._start({"turn_id": run_id, "scope": scope, "kind": "conversation"})


async def test_sdk_and_channel_share_scoped_control_and_reject_old_run(execution, monkeypatch):
    from agent.channel import get_execution_signal, request_execution_stop
    from agent.execution_control import execution_control_port, execution_stop_handler
    from core.activity import activity_scope
    from core.tool_context import tool_request
    from entities import _sdk

    _, mind, scope, _ = execution
    assert _sdk.request_execution_stop is request_execution_stop
    assert _sdk.get_execution_signal is get_execution_signal
    runtime = control.get_runtime()
    monkeypatch.setattr(execution_control_port, "_box", [execution_stop_handler(mind, runtime.delegation_manager)])
    old = mind.background_tasks.register(scope, "shell", "older task")
    kill = Mock(return_value=True)
    mind.background_tasks.attach_killer(old, kill)
    mind.active_reply_scopes.add(scope)
    with tool_request(scope):
        async with activity_scope("old", scope):
            assert await request_execution_stop() == {"status": "idle"}
        assert (await request_execution_stop(reason="启动中的当前轮"))["interrupted"]
    kill.assert_not_called()
    mind.interrupts.consume(scope)
    with mind.interrupts.execution("new", scope):
        assert await request_execution_stop(run_id="old") == {"status": "idle"}
        assert not get_execution_signal().cancelled
        assert (await request_execution_stop(reason="频道停止"))["interrupted"]
        assert get_execution_signal().reason == "频道停止"


async def test_stop_is_scoped_and_does_not_report_completion_early(execution):
    projection, mind, scope, send = execution
    await start(projection, scope)
    mind.active_reply_scopes.update({scope, ChatService.scope_for_chat("other")})
    with mind.interrupts.execution("run", scope):
        result = await control.control_execution("run", "stop")
        assert mind.interrupts.pending_scopes() == [scope]
        assert await control.control_execution("run", "stop") == {"status": "accepted"}
    assert result["interrupted"] is True
    assert projection.get_run("run")["status"] == "running"
    assert projection.get_run("run")["control"] == "stopping"
    control.get_runtime().delegation_manager.cancel_scope.assert_not_called()
    send.assert_not_called()


@pytest.mark.parametrize("case", ["other_channel", "old_turn", "not_stopped", "active", "queued", "background"])
async def test_invalid_resume_cannot_start_or_interrupt_work(execution, case):
    projection, mind, scope, send = execution
    await start(projection, "user_qq:123" if case == "other_channel" else scope)
    if case != "not_stopped":
        await projection._finish({"turn_id": "run", "status": "cancelled"})
    if case == "old_turn":
        await start(projection, scope, "new")
    if case == "active":
        mind.active_reply_scopes.add(scope)
    if case == "queued":
        mind.pfc.peek_all_tasks = lambda: [(scope, "", "", "")]
    if case == "background":
        from core.activity import activity_scope
        async with activity_scope("run", scope):
            mind.background_tasks.register(scope, "shell", "finishing cancellation")
    with pytest.raises(control.ExecutionControlError):
        await control.control_execution("run", "resume")
    send.assert_not_called()
    assert mind.interrupts.pending_scopes() == []


async def test_resume_is_once_and_uses_original_web_conversation(execution):
    projection, mind, scope, send = execution
    await start(projection, scope)
    await projection._finish({"turn_id": "run", "status": "cancelled"})
    entered, release = asyncio.Event(), asyncio.Event()

    async def accept(*a, **kw):
        entered.set()
        await release.wait()

    send.side_effect = accept
    first = asyncio.create_task(control.control_execution("run", "resume"))
    await entered.wait()
    assert await control.control_execution("run", "resume") == {"status": "accepted"}
    release.set()
    await first
    await start(projection, scope, "new")
    assert await control.control_execution("run", "resume") == {"status": "accepted"}
    send.assert_awaited_once()
    assert send.call_args.kwargs == {"chat_id": "test", "message_id": "resume-run"}
    assert "已完成的操作不要重复执行" in send.call_args.args[0]
    assert projection.get_run("run")["status"] == "cancelled"


async def test_old_stop_never_stops_new_turn(execution):
    projection, mind, scope, _ = execution
    await start(projection, scope)
    await start(projection, scope, "new")
    mind.active_reply_scopes.add(scope)
    with mind.interrupts.execution("new", scope):
        assert await control.control_execution("run", "stop") == {"status": "idle"}
    assert not mind.interrupts.is_requested(scope)


@pytest.mark.parametrize("entry", ["activity", "chat"])
async def test_stop_preserves_other_turns_and_resumes_with_older_background_work(execution, entry):
    from core.activity import activity_scope

    projection, mind, scope, send = execution
    registry = mind.background_tasks
    stopped = set()

    def job(owner, label):
        task_id = registry.register(owner, "shell", label)
        registry.attach_killer(task_id, lambda: stopped.add(label) or True)
        return task_id

    async with activity_scope("old", scope, kind="conversation"):
        job(scope, "old")
    await start(projection, scope)
    with mind.interrupts.execution("run", scope):
        async with activity_scope("run", scope, kind="conversation"):
            current = job(scope, "current")
            async with activity_scope("child", "reflect:child"):
                child = job(scope, "nested")
            async with activity_scope("independent", "elsewhere", kind="conversation"):
                job("elsewhere", "independent")
        result = (await control.control_execution("run", "stop") if entry == "activity"
                  else await ChatService().interrupt_chat("test"))
    assert result["interrupted"] and len(result["background"]) == 2
    assert stopped == {"current", "nested"}
    for task_id in (current, child):
        registry.complete(task_id, False, "stopped")
    await projection._finish({"turn_id": "run", "status": "cancelled"})
    assert (await control.control_execution("run", "resume"))["status"] == "accepted"
    send.assert_awaited_once()


async def test_reflection_stop_uses_runtime_identity_after_display_eviction(execution):
    projection, mind, scope, send = execution
    with mind.interrupts.execution("reflection", "reflect:one"), mind.interrupts.execution("other", "reflect:two"):
        result = await control.control_execution("reflection", "stop")
        assert result["interrupted"] is True
        assert mind.interrupts.pending_scopes() == ["reflect:one"]
        assert projection.get_run("reflection") is None
        assert not mind.interrupts.is_requested(scope)
    assert mind.interrupts.scope_for_run("reflection") is None
    assert mind.interrupts.pending_scopes() == []
    send.assert_not_called()
