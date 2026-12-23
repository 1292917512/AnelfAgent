"""验证音频确认、打断和断线重挂的交界。"""

from __future__ import annotations

import asyncio

import pytest
from rt_fakes import FakeSink, make_delivery, wait_for

from agent.realtime.engine import RealtimeEngine
from agent.realtime.session import SessionState

pytestmark = pytest.mark.usefixtures("clean_registries")


def _client(sink: FakeSink):
    client = sink.as_sink()
    client.playback_ack = True
    return client


async def test_playback_is_confirmed_by_the_owning_client_only(app, monkeypatch) -> None:
    engine, sink = RealtimeEngine(), FakeSink()
    session = await engine.start("c", make_delivery(), _client(sink))
    spoken: list[str] = []

    async def record(scope: str, text: str, cid: str) -> None:
        spoken.append(text)

    monkeypatch.setattr(engine, "_broadcast_voice_spoken", record)
    scope = engine._scope_of(session)
    try:
        await engine.speak_to_scope(scope, "第一段")
        await wait_for(lambda: session.receipt is not None)
        first = session.receipt
        assert first and not spoken
        await engine.speak_to_scope(scope, "第二段")
        assert session.state is SessionState.SPEAKING
        samples = sum(len(data) // 2 for data, _ in sink.audio)
        assert first.samples == samples > 0
        assert not engine.playback_finished("other", first.turn_id, first.key, samples)
        assert not engine.playback_finished("c", first.turn_id + 1, first.key, samples)
        assert engine.playback_finished("c", first.turn_id, first.key, samples)
        assert not engine.playback_finished("c", first.turn_id, first.key, samples)
        await wait_for(lambda: session.receipt is not None and session.receipt is not first)
        second = session.receipt
        assert second and spoken == ["第一段"]
        assert session.state is SessionState.SPEAKING
        assert not engine.playback_finished("c", second.turn_id, first.key, samples)
        assert engine.playback_finished("c", second.turn_id, second.key, second.samples - 1)
        await wait_for(lambda: session.state is SessionState.LISTENING)
        assert spoken == ["第一段"] and session.last_playback == "incomplete"
    finally:
        await engine.stop("c")


async def test_receipt_interrupt_timeout_and_resume(app, monkeypatch) -> None:
    engine, old, new = RealtimeEngine(), FakeSink(), FakeSink()
    session = await engine.start("a", make_delivery(), _client(old))
    scope = engine._scope_of(session)
    try:
        await engine.speak_to_scope(scope, "说到一半")
        await wait_for(lambda: session.receipt is not None)
        stale = session.receipt
        assert stale
        await session.interrupt()
        await wait_for(lambda: session.receipt is None)
        assert not engine.playback_finished("a", stale.turn_id, stale.key, stale.samples)
        assert session.last_playback == "interrupted"

        await engine.handle_disconnect("a")
        count = len(old.audio)
        await engine.speak_to_scope(scope, "离线间的提醒")
        await wait_for(lambda: session.playback.pending_finals == 1)
        assert len(old.audio) == count and session.writer_task is None
        assert await engine.start("b", make_delivery(), _client(new)) is session
        await wait_for(lambda: session.receipt is not None)
        receipt = session.receipt
        assert receipt and new.audio
        assert not engine.playback_finished("a", receipt.turn_id, receipt.key, receipt.samples)
        assert engine.playback_finished("b", receipt.turn_id, receipt.key, receipt.samples)
        await wait_for(lambda: session.state is SessionState.LISTENING)
        assert session.last_playback == "confirmed"

        monkeypatch.setattr("agent.realtime.session._RECEIPT_GRACE", 0.01)
        await engine.speak_to_scope(scope, "客户端未确认")
        await wait_for(lambda: session.state is SessionState.LISTENING)
        assert session.last_playback == "incomplete"
        assert any(e == "audio_done" and p["interrupted"] for e, p in new.events)
        assert not any(t.get_name() == "rt.writer.a" for t in asyncio.all_tasks())
    finally:
        await engine.shutdown_all_sessions()


async def test_retried_stream_and_late_voice_events_do_not_mix(app) -> None:
    from agent.mind.execution.session import _make_delta_emitter

    engine, sink = RealtimeEngine(), FakeSink()
    session = await engine.start("c", make_delivery(), sink.as_sink())
    scope = engine._scope_of(session)
    try:
        await engine.user_turn(session, "周二")
        first_id = app.messages[-1]["message_id"]
        await engine.user_turn(session, "改成周三")
        origin = app.messages[-1]["message_id"]
        await _make_delta_emitter(scope, "old", first_id)("周二见。", False)
        await engine._on_after_reply({"scope": scope, "turn_id": "old", "message_id": first_id})
        assert session.tts_pipeline is None and session.state is SessionState.THINKING
        emit = _make_delta_emitter(scope, "new", origin)
        await emit("尚未成句", False)
        first = session.tts_pipeline
        assert first is not None
        await engine._on_delta({"scope": scope, "turn_id": "old", "message_id": first_id, "reset": True})
        assert not first.is_cancelled()
        reset = getattr(emit, "reset", None)
        assert reset is not None
        await reset()
        assert first.is_cancelled() and session.tts_pipeline is None
        await emit("周三见。", False)
        await engine._on_after_reply({"scope": scope, "turn_id": "new", "message_id": origin})
        await wait_for(lambda: session.state is SessionState.LISTENING)
        assert engine._pending[scope]["streamed_text"] == "周三见。"
        assert [p["interrupted"] for name, p in sink.events if name == "audio_done"] == [True, False]
    finally:
        await engine.stop("c")
