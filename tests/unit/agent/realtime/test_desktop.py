"""合成语音、真实子进程和隔离输入后端联合验证。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from rt_fakes import RATE, FakeApp, FakeSink, FakeStreamAsrProvider, make_delivery, pcm_tone, speak_one_turn, wait_for

from agent.audio import get_audio_registry
from agent.execution_control import execution_control_port
from agent.mind.interrupt import InterruptRegistry
from agent.realtime import engine as rt
from agent.realtime.desktop import stop_before_correction, stop_command
from agent.realtime.echo import note_spoken
from agent.realtime.session import CallMode, SessionState
from core.tool_context import tool_request
from entities.operation.desktop import DesktopController
from entities.operation.tests.conftest import isolated_worker as isolated_worker

pytestmark = pytest.mark.usefixtures("clean_registries")


def transcript(text: str) -> None:
    get_audio_registry().reset()
    get_audio_registry().register(FakeStreamAsrProvider(text))


@pytest.fixture
async def call(monkeypatch: pytest.MonkeyPatch, app: FakeApp):
    engine = rt.RealtimeEngine()
    monkeypatch.setattr(rt, "_engine", engine)
    monkeypatch.setattr(engine, "_speaker_facts", AsyncMock(return_value=None))
    stop = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(execution_control_port, "_box", [stop])
    sink = FakeSink()
    session = await engine.start("c1", make_delivery(), sink.as_sink(), RATE, CallMode.PTT)
    try:
        await engine.user_turn(session, "输入一行", turn_id=session.next_turn())
        yield engine, session, sink, stop, app.messages[0]["message_id"]
    finally:
        await engine.shutdown_all_sessions()


async def say(engine: rt.RealtimeEngine, text: str) -> None:
    transcript(text)
    await engine.ptt_press("c1")
    for _ in range(22):
        await engine.accept_pcm("c1", pcm_tone(20))
    await engine.ptt_release("c1")


@pytest.mark.parametrize("ptt", [True, False])
async def test_stops_only_owned_run_even_without_reply_delta(
    call: tuple[Any, ...], app: FakeApp, isolated_worker: tuple[DesktopController, Path], ptt: bool,
) -> None:
    engine, session, sink, stop, message_id = call
    controller, log = isolated_worker
    scope = engine._scope_of(session)
    registry = InterruptRegistry()
    with registry.execution("owned", scope), tool_request(scope, message_id=message_id):
        task = asyncio.create_task(controller.run("type", {"text": "0123456789" * 3, "interval": .05}))
        await wait_for(lambda: controller.active and controller.active.progress["completed"])
        if ptt:
            await say(engine, "停止。")
        else:
            await engine.set_call_mode("c1", CallMode.FREE)
            transcript("停下！")
            await speak_one_turn(engine)
        result = await asyncio.wait_for(task, 3)
        await wait_for(lambda: stop.await_count == 1 and any(k == "rt_final" for k, _ in sink.events))
        assert result["input_outcome"] == "partial" and result["input_released"]
        assert result["status"] == "cancelled" and 0 < result["completed"] < result["total"]
        assert len(log.read_text().splitlines()) == result["completed"]
        assert len(app.messages) == 1 and session.state is SessionState.LISTENING
        assert stop.await_args.kwargs["run_id"] == "owned" and stop.await_args.kwargs["scope"] == scope
        states = [evt for name, evt in sink.events if name == "rt_desktop"]
        assert states[-1]["state"] == "settled" and states[-1]["input_released"]
        assert states[-1]["completed"] == result["completed"] and "012345" not in json.dumps(states)
        assert (await controller.run("key", {"keys": "enter"}))["input_outcome"] == "not_started"


async def test_press_interrupts_verification_without_erasing_input_fact(
    call: tuple[Any, ...], isolated_worker: tuple[DesktopController, Path],
) -> None:
    engine, session, _, stop, message_id = call
    controller, _ = isolated_worker
    scope = engine._scope_of(session)
    with InterruptRegistry().execution("reading", scope), tool_request(scope, message_id=message_id):
        pending = asyncio.Event()

        async def observer(receipt: dict[str, Any], original: Any) -> dict[str, Any]:
            await pending.wait()
            return receipt

        running = asyncio.create_task(controller.run("key", {"keys": "enter"}, observer))
        await wait_for(lambda: controller.active and controller.active.phase == "verifying")
        await engine.ptt_press("c1")
        result = await asyncio.wait_for(running, 1)
        assert result["verification"] == "cancelled" and result["input_outcome"] == "completed"
        assert result["status"] == "cancelled" and stop.await_count == 1


@pytest.mark.parametrize("context", ["chat", "text", "other_session"])
async def test_normal_conversation_and_unrelated_executions_are_not_cancelled(
    call: tuple[Any, ...], app: FakeApp, isolated_worker: tuple[DesktopController, Path], context: str,
) -> None:
    from agent.messages import build_entity_scope

    engine, session, sink, stop, message_id = call
    controller, _ = isolated_worker
    scope = engine._scope_of(session)
    if context == "other_session":
        scope = build_entity_scope("user", "webui", "u1", "other")
    with InterruptRegistry().execution("unrelated", scope), tool_request(
        scope, message_id="typed" if context == "text" else message_id,
    ):
        task = None
        if context != "chat":
            task = asyncio.create_task(controller.run("type", {"text": "abcde", "interval": .04}))
            await wait_for(lambda: controller.active and controller.active.progress["completed"])
        await say(engine, "停止")
        await wait_for(lambda: len(app.messages) == 2)
        assert app.messages[-1]["content"] == "停止"
        if task:
            assert (await task)["input_outcome"] == "completed"
        assert not any(name == "rt_desktop" for name, _ in sink.events)
        stop.assert_not_awaited()


@pytest.mark.parametrize("echo", [True, False])
async def test_free_voice_waits_for_final_and_ignores_echo_or_negation(
    call: tuple[Any, ...], app: FakeApp, isolated_worker: tuple[DesktopController, Path], echo: bool,
) -> None:
    from rt_fakes import pcm_silence

    engine, session, sink, stop, message_id = call
    controller, log = isolated_worker
    scope = engine._scope_of(session)
    await engine.set_call_mode("c1", CallMode.FREE)
    transcript("停止" if echo else "不要停止")
    if echo:
        note_spoken(session.spoken_recent, "停止。")
    with InterruptRegistry().execution("owned", scope), tool_request(scope, message_id=message_id):
        task = asyncio.create_task(controller.run("type", {"text": "abcdef", "interval": .08}))
        await wait_for(lambda: controller.active and controller.active.progress["completed"])
        for _ in range(35):
            await engine.accept_pcm("c1", pcm_tone(20))
        await wait_for(lambda: controller.active and controller.active.phase == "paused")
        await asyncio.sleep(.14)
        paused = log.read_text()
        await asyncio.sleep(.15)
        assert log.read_text() == paused
        for _ in range(60):
            await engine.accept_pcm("c1", pcm_silence(20))
        result = await asyncio.wait_for(task, 3)
        assert result["input_outcome"] == "completed" and result["completed"] == 6
        assert len(app.messages) == (1 if echo else 2)
        assert any(k == "rt_final" for k, _ in sink.events)
        stop.assert_not_awaited()


async def test_session_handoff_never_grants_control_of_old_request(call: tuple[Any, ...]) -> None:
    engine, session, _, stop, message_id = call
    old_scope = engine._scope_of(session)
    await engine.start("next", replace(make_delivery(), session_id="elsewhere"), FakeSink().as_sink(), RATE, CallMode.PTT)
    with pytest.raises(ValueError, match="语音连接"):
        engine.desktop_for_action(old_scope, message_id, "old")
    assert session.desktop is None
    stop.assert_not_awaited()


@pytest.mark.parametrize("text", ["停一下，改成上海", "停一下改成上海"])
async def test_correction_stops_old_input_and_delivers_entire_sentence(
    call: tuple[Any, ...], app: FakeApp, isolated_worker: tuple[DesktopController, Path], text: str,
) -> None:
    engine, session, _, stop, message_id = call
    controller, log = isolated_worker
    scope = engine._scope_of(session)
    await engine.set_call_mode("c1", CallMode.FREE)
    transcript(text)
    with InterruptRegistry().execution("typing", scope), tool_request(scope, message_id=message_id):
        action = asyncio.create_task(controller.run("type", {"text": "1234567890", "interval": .12}))
        await wait_for(lambda: controller.active and controller.active.progress["completed"])
        await speak_one_turn(engine)
        result = await asyncio.wait_for(action, 3)
        await wait_for(lambda: len(app.messages) == 2)
        assert app.messages[-1]["content"] == text
        assert result["input_outcome"] == "partial" and result["input_released"]
        assert len(log.read_text().splitlines()) == result["completed"] < 10
        stop.assert_awaited_once()
        assert stop.await_args.kwargs["run_id"] == "typing"


async def test_brief_stop_is_not_lost_in_normal_barge_in_window(call: tuple[Any, ...], app: FakeApp) -> None:
    from unittest.mock import Mock

    from rt_fakes import pcm_silence

    engine, session, _, stop, message_id = call
    await engine.set_call_mode("c1", CallMode.FREE)
    target = engine.desktop_for_action(engine._scope_of(session), message_id, "typing")
    cancel = Mock()
    assert target.attach("typing", "op", cancel, Mock())
    transcript("停")
    for _ in range(10):
        await engine.accept_pcm("c1", pcm_tone(20))
    for _ in range(60):
        await engine.accept_pcm("c1", pcm_silence(20))
    await wait_for(lambda: stop.await_count == 1)
    cancel.assert_called_once()
    assert len(app.messages) == 1


async def test_settled_or_expired_voice_never_consumes_a_new_chat_message(call: tuple[Any, ...], app: FakeApp) -> None:
    from unittest.mock import Mock

    engine, session, _, stop, message_id = call
    scope = engine._scope_of(session)
    target = engine.desktop_for_action(scope, message_id, "done")
    assert target.attach("done", "op", Mock(), Mock())
    target.finish("op", {"input_released": True})
    await engine._on_after_reply({"scope": scope, "message_id": message_id})
    assert not target.live
    await say(engine, "停止")
    await wait_for(lambda: len(app.messages) == 2)
    assert app.messages[-1]["content"] == "停止"
    session.voice_inputs.clear()
    with pytest.raises(ValueError, match="取代"):
        engine.desktop_for_action(scope, message_id, "done")
    assert engine.desktop_for_action(scope, "rt-ordinary-chat", "text") is None
    stop.assert_not_awaited()


def test_stop_requires_a_complete_command() -> None:
    assert all(map(stop_command, ["停", "停止。", "停 下！", "请先停止操作", "Stop!"]))
    assert not any(map(stop_command, ["不要停止", "输入停止", "停止按钮在哪", "“停止”", "停止？", "stop loss"]))
    assert all(map(stop_before_correction, ["停止输入换成中文", "请先停一下，先别填", "等等 改为英文"]))
    assert not any(map(stop_before_correction, ["停止按钮改成蓝色", "不要停下来改成中文", "停一下？改成上海吗", "输入停一下改成"]))


async def test_missing_audio_is_chat_only_and_mode_is_connection_local(call: tuple[Any, ...], app: FakeApp) -> None:
    engine, session, _, stop, _ = call
    scope = engine._scope_of(session)
    assert not session.desktop_enabled and engine.desktop_mode("c1", True)
    transcript("往下滚一点")
    await engine.ptt_press("c1")
    engine.input_gap("c1")
    for _ in range(22):
        await engine.accept_pcm("c1", pcm_tone(20))
    await engine.ptt_release("c1")
    await wait_for(lambda: len(app.messages) == 2)
    assert app.messages[-1]["content"] == "往下滚一点"
    with pytest.raises(ValueError, match="缺帧"):
        engine.desktop_for_action(scope, app.messages[-1]["message_id"], "run")
    await engine.start("next", make_delivery(), FakeSink().as_sink(), RATE, CallMode.PTT)
    assert not session.desktop_enabled and not engine.desktop_mode("c1", True)
    await engine.set_call_mode("next", CallMode.FREE)
    assert not engine.desktop_mode("next", True)
    stop.assert_not_awaited()


async def test_gap_during_approval_revokes_only_the_pending_voice_input(call: tuple[Any, ...]) -> None:
    engine, session, _, stop, message_id = call
    scope = engine._scope_of(session)
    engine.input_gap("c1")
    with pytest.raises(ValueError, match="缺帧"):
        engine.desktop_for_action(scope, message_id, "late")
    assert engine.desktop_for_action(scope, "typed", "text") is None
    assert session.desktop is None
    stop.assert_not_awaited()


async def test_voice_without_execution_identity_never_falls_back_to_unowned_input(
    call: tuple[Any, ...], isolated_worker: tuple[DesktopController, Path],
) -> None:
    engine, session, _, stop, message_id = call
    controller, log = isolated_worker
    with tool_request(engine._scope_of(session), message_id=message_id):
        receipt = await controller.run("key", {"keys": "enter"})
    assert receipt["input_outcome"] == "not_started" and not log.exists()
    stop.assert_not_awaited()


async def test_slow_downlink_cannot_delay_pause_or_queue_unbounded_progress(call: tuple[Any, ...]) -> None:
    from unittest.mock import Mock

    engine, session, sink, _, message_id = call
    await engine.set_call_mode("c1", CallMode.FREE)
    blocked = asyncio.Event()
    resume = asyncio.Event()

    async def slow(name: str, payload: dict[str, Any]) -> None:
        if name == "rt_state":
            blocked.set()
        await resume.wait()
        sink.events.append((name, payload))

    session.sink.send_event = slow
    target = engine.desktop_for_action(engine._scope_of(session), message_id, "run")
    pause = Mock()
    assert target.attach("run", "id", Mock(), pause)
    assert not target.attach("run", "another", Mock(), Mock())
    for i in range(20):
        target.progress(i, 20, verifying=True)

    async def speech() -> None:
        for _ in range(20):
            await engine.accept_pcm("c1", pcm_tone(20))

    task = asyncio.create_task(speech())
    try:
        await asyncio.wait_for(blocked.wait(), 2)
        pause.assert_called_once_with(True)
        target.finish("id", {"input_released": True})
        assert len(session.desktop_tasks) <= 1
    finally:
        resume.set()
        await task
    await wait_for(lambda: not session.desktop_tasks)
    assert [p["state"] for name, p in sink.events if name == "rt_desktop"][-1] == "settled"


async def test_shortcut_opt_in_cannot_be_reapplied_to_pending_transcript(
    call: tuple[Any, ...], app: FakeApp, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.desktop_window import WindowGeometry

    engine, session, _, stop, _ = call
    window = WindowGeometry(1, 2, 0, 0, 200, 100)
    monkeypatch.setattr("agent.realtime.shortcuts.active_window", lambda: window)
    assert engine.desktop_mode("c1", True)
    waiting = asyncio.Event()
    resume = asyncio.Event()

    async def speaker(*args: Any) -> None:
        waiting.set()
        await resume.wait()

    monkeypatch.setattr(engine, "_speaker_facts", speaker)
    await say(engine, "往下滚一点")
    await asyncio.wait_for(waiting.wait(), 2)
    assert engine.desktop_mode("c1", False)
    assert engine.desktop_mode("c1", True)
    resume.set()
    await wait_for(lambda: len(app.messages) == 2)
    scope = engine._scope_of(session)
    assert engine.shortcut_for(scope, app.messages[-1]["message_id"]) is None
    await say(engine, "往下滚一点")
    await wait_for(lambda: len(app.messages) == 3)
    assert engine.shortcut_for(scope, app.messages[-1]["message_id"]) is not None
    stop.assert_not_awaited()


@pytest.mark.parametrize("reason", ["hangup", "lost", "button"])
async def test_stop_is_targeted_idempotent_and_drained_on_close(call: tuple[Any, ...], reason: str) -> None:
    from unittest.mock import Mock

    engine, session, _, stop, message_id = call
    cancel = Mock()
    target = engine.desktop_for_action(engine._scope_of(session), message_id, "one")
    assert target.attach("one", "id", cancel, Mock())
    assert not engine.stop_desktop("other", "id")
    assert not engine.stop_desktop("c1", "old-id")
    cancel.assert_not_called()
    if reason == "button":
        assert engine.stop_desktop("c1", "id")
        assert not engine.stop_desktop("c1", "id")
    elif reason == "lost":
        engine.input_gap("c1")
    await engine.stop("c1")
    cancel.assert_called_once()
    stop.assert_awaited_once()
    assert stop.await_args.kwargs["run_id"] == "one"
