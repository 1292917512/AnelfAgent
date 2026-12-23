"""用确切的 PCM 内容和受控的提供者时序验证多轮转写与插话。"""

from __future__ import annotations

import asyncio

import pytest
from rt_fakes import (
    RATE,
    FakeSink,
    FakeStreamAsrProvider,
    FakeStreamAsrSession,
    make_delivery,
    pcm_silence,
    pcm_tone,
    wait_for,
)

from agent.audio import get_audio_registry
from agent.audio.streaming import AsrEvent
from agent.realtime.engine import RealtimeEngine
from agent.realtime.session import CallMode, SessionState
from core.audio_frames import AudioFrameError

pytestmark = pytest.mark.usefixtures("clean_registries")


@pytest.fixture
def direct_pcm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent.voice.preprocess.get_config_bool", lambda *args: False)


class Provider(FakeStreamAsrProvider):
    def __init__(self, *sessions: FakeStreamAsrSession) -> None:
        self.sessions = iter(sessions)
        self.opened = 0

    def open_session(self, sample_rate: int = RATE) -> FakeStreamAsrSession:
        self.opened += 1
        return next(self.sessions)


async def _frames(engine: RealtimeEngine, pcm: bytes, count: int) -> None:
    for _ in range(count):
        await engine.accept_pcm("c", pcm)


async def test_barge_uses_voiced_samples_and_replays_once(app, direct_pcm, monkeypatch) -> None:
    stream = FakeStreamAsrSession()
    provider = Provider(stream)
    get_audio_registry().register(provider)
    engine, sink = RealtimeEngine(), FakeSink()
    session = await engine.start("c", make_delivery(), sink.as_sink())
    try:
        await session.set_state(SessionState.SPEAKING)
        quiet, voice = pcm_silence(20), pcm_tone(20)
        await _frames(engine, quiet, 25)
        await _frames(engine, voice, 8)  # 超过 VAD 起始，未达插话确认时长
        await _frames(engine, quiet, 10)
        assert session.detector.in_speech and session.detector.voiced_ms == 0
        assert session.barge_pending and session.turn_id == 0
        await _frames(engine, quiet, 40)
        assert session.state is SessionState.SPEAKING
        with monkeypatch.context() as m:
            m.setattr("agent.realtime.engine.get_config_bool", lambda *_: False)
            await _frames(engine, voice, 35)
            await _frames(engine, quiet, 60)
            assert session.turn_id == 0 and not session.pcm_buffer and not provider.opened

        await _frames(engine, voice, 32)
        assert session.turn_id == 1 and session.state is SessionState.LISTENING
        await _frames(engine, quiet, 60)
        await wait_for(lambda: len(app.messages) == 1)
        assert provider.opened == 1
        assert stream.pcm.strip(b"\0") == (voice * 32).strip(b"\0")
        assert [data["interrupted"] for kind, data in sink.events if kind == "audio_done"] == [True]
    finally:
        await engine.stop("c")


async def test_delayed_asr_stays_in_its_own_turn(app, direct_pcm) -> None:
    entered, release, second_committed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Slow(FakeStreamAsrSession):
        async def accept_pcm(self, pcm: bytes, sample_rate: int) -> list[AsrEvent]:
            if entered.is_set():
                return []
            entered.set()
            await release.wait()
            return [AsrEvent("partial", "过期字幕"), AsrEvent("final", "第一句")]

    class Fast(FakeStreamAsrSession):
        async def commit(self) -> list[AsrEvent]:
            second_committed.set()
            return await super().commit()

    get_audio_registry().register(Provider(Slow("第二句"), Fast("下一轮")))
    engine, sink = RealtimeEngine(), FakeSink()
    session = await engine.start("c", make_delivery(), sink.as_sink(), call_mode=CallMode.PTT)
    try:
        await engine.ptt_press("c")
        await _frames(engine, pcm_tone(60), 10)
        await asyncio.wait_for(entered.wait(), 2)
        await engine.ptt_release("c")
        await engine.ptt_press("c")
        await _frames(engine, pcm_tone(60), 10)
        await engine.ptt_release("c")
        await asyncio.wait_for(second_committed.wait(), 2)
        assert not app.messages
        release.set()
        await wait_for(lambda: len(app.messages) == 2)
        assert [m["content"] for m in app.messages] == ["第一句 第二句", "下一轮"]
        assert not any(kind == "rt_partial" for kind, _ in sink.events)
        assert [p["turn_id"] for kind, p in sink.events if kind == "rt_final"] == [1, 2]
        assert session.turn_id == 2
        assert [p["turn_id"] for kind, p in sink.events
                if kind == "rt_state" and p["state"] == "thinking"] == [2]
    finally:
        release.set()
        await engine.stop("c")


async def test_cut_preserves_every_sample_and_rejects_bad_rates(app, direct_pcm, monkeypatch) -> None:
    monkeypatch.setattr("agent.realtime.recognition.get_config_float", lambda *_: 5.0)
    first, second = FakeStreamAsrSession("长句"), FakeStreamAsrSession("结尾")
    provider = Provider(first, second)
    get_audio_registry().register(provider)
    engine = RealtimeEngine()
    session = await engine.start("c", make_delivery(), FakeSink().as_sink(), call_mode=CallMode.PTT)
    try:
        await engine.ptt_press("c")
        with pytest.raises(AudioFrameError):
            await engine.accept_pcm("c", pcm_tone(60), sample_rate=48000)
        assert not session.pcm_buffer
        await _frames(engine, pcm_tone(60), 2)
        await engine.ptt_release("c")
        await wait_for(lambda: not session.asr_tasks)
        assert not provider.opened  # 短按不启动提供者
        await engine.ptt_press("c")
        assert (await engine.speak_to_scope(engine._scope_of(session), "主动播报"))["reason"] == "user-speaking"
        await _frames(engine, pcm_tone(60), 86)
        await engine.ptt_release("c")
        await wait_for(lambda: len(app.messages) == 2)
        assert len(first.pcm) == RATE * 2 * 5
        assert first.pcm + second.pcm == pcm_tone(60) * 86
    finally:
        await engine.stop("c")


async def test_hangup_releases_all_inflight_turns(app, direct_pcm) -> None:
    class Blocked(FakeStreamAsrSession):
        closed = False
        entered = False

        async def commit(self) -> list[AsrEvent]:
            self.entered = True
            await asyncio.Event().wait()
            return []

        async def close(self) -> list[AsrEvent]:
            self.closed = True
            return []

    streams = [Blocked(), Blocked()]
    get_audio_registry().register(Provider(*streams))
    engine = RealtimeEngine()
    session = await engine.start("c", make_delivery(), FakeSink().as_sink(), call_mode=CallMode.PTT)
    try:
        for _ in streams:
            await engine.ptt_press("c")
            await _frames(engine, pcm_tone(60), 8)
            await engine.ptt_release("c")
        await wait_for(lambda: all(s.entered for s in streams))
    finally:
        await engine.stop("c")
    assert all(s.closed for s in streams)
    assert not session.asr_tasks and not session.finalizers and not app.messages
