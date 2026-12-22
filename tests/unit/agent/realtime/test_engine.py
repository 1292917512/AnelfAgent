"""实时引擎级联管线测试：语音 → 定稿 → 统一入口 → 增量回复 → TTS → 播放。"""

from __future__ import annotations

import asyncio

import pytest
from rt_fakes import (
    RATE,
    FakeSink,
    FakeStreamAsrProvider,
    FakeStreamAsrSession,
    FakeTtsProvider,
    pcm_silence,
    pcm_tone,
    speak_one_turn,
)
from rt_fakes import make_delivery as _delivery
from rt_fakes import wait_for as _wait_for

from agent.audio.streaming import AsrEvent
from agent.realtime.engine import RealtimeEngine
from agent.realtime.session import RealtimeSink, SessionState
from agent.tts import get_tts_registry
from agent.tts.providers import TtsStream
from agent.voice.session import VoiceDelivery

pytestmark = pytest.mark.usefixtures("clean_registries")


class TestCascadeFlow:
    async def test_full_turn(self, app) -> None:
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            # 底噪学习 → 语音 → 静音收束
            await speak_one_turn(engine, "c1")

            # 定稿事件 + 用户消息经统一入口
            await _wait_for(lambda: any(e[0] == "rt_final" for e in sink.events))
            final = next(e for e in sink.events if e[0] == "rt_final")
            assert final[1]["text"] == "你好世界"
            await _wait_for(lambda: len(app.messages) == 1)
            assert app.messages[0]["content"] == "你好世界"

            # 模拟思维增量回复 → TTS → 下行音频
            from core.event_bus import EVENT_AFTER_REPLY, event_bus
            from core.stream_events import EVENT_ASSISTANT_DELTA
            scope = engine._scope_of(session)
            await event_bus.emit(EVENT_ASSISTANT_DELTA, {
                "scope": scope, "turn_id": "m1", "delta": "你好呀。"})
            await event_bus.emit(EVENT_AFTER_REPLY, {"scope": scope})
            await _wait_for(lambda: any(e[0] == "audio_done" for e in sink.events))
            assert sink.audio, "TTS 音频应已下行"
            assert all(rate == 48000 for _, rate in sink.audio)
            done = next(e for e in sink.events if e[0] == "audio_done")
            assert done[1]["interrupted"] is False
            assert session.state is SessionState.LISTENING
        finally:
            await engine.stop("c1")

    async def test_barge_in_interrupts_playback(self, app) -> None:
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine, "c1")
            await _wait_for(lambda: len(app.messages) == 1)

            from core.event_bus import event_bus
            from core.stream_events import EVENT_ASSISTANT_DELTA
            scope = engine._scope_of(session)
            await event_bus.emit(EVENT_ASSISTANT_DELTA, {
                "scope": scope, "turn_id": "m1", "delta": "开始说话了。"})
            await _wait_for(lambda: session.state is SessionState.SPEAKING)

            # 用户打断：新一轮语音 → interrupted 收束 + 回到收听
            old_turn = session.turn_id
            for _ in range(50):
                await engine.accept_pcm("c1", pcm_tone(20))
            await _wait_for(lambda: any(
                e[0] == "audio_done" and e[1].get("interrupted") for e in sink.events))
            assert session.turn_id > old_turn
            assert session.state is SessionState.LISTENING
        finally:
            await engine.stop("c1")

    async def test_lease_conflict_rejected(self, app) -> None:
        from agent.voice.session import VoiceLeaseBusy
        engine = RealtimeEngine()
        await engine.start("c1", _delivery(), FakeSink().as_sink(), RATE)
        try:
            with pytest.raises(VoiceLeaseBusy):
                await engine.start("c1", _delivery(), FakeSink().as_sink(), RATE)
        finally:
            await engine.stop("c1")

    async def test_frames_without_session_dropped(self, app) -> None:
        engine = RealtimeEngine()
        await engine.accept_pcm("ghost", pcm_tone(20))  # 不抛错即正确


class TestAsrPumpDecoupling:
    async def test_slow_asr_does_not_block_frame_pump(self, app) -> None:
        """转写挂起时帧泵仍能完成收音，放行后再按序提交语音。"""
        from agent.audio import get_audio_registry
        from core.config import ConfigManager

        # 字节直通让提交时收到的语音帧可以和输入逐字节比较。
        ConfigManager.set("voice_denoise", False)
        ConfigManager.set("voice_agc", False)
        entered = asyncio.Event()
        release = asyncio.Event()

        class SlowSession(FakeStreamAsrSession):
            committed_pcm = b""

            async def accept_pcm(self, pcm: bytes, sample_rate: int) -> list[AsrEvent]:
                entered.set()
                await release.wait()
                return await super().accept_pcm(pcm, sample_rate)

            async def commit(self) -> list[AsrEvent]:
                self.committed_pcm = bytes(self.pcm)
                return await super().commit()

        asr = SlowSession("完整定稿")

        class SlowProvider(FakeStreamAsrProvider):
            def open_session(self, sample_rate: int = RATE) -> SlowSession:
                return asr

        get_audio_registry().register(SlowProvider())
        engine = RealtimeEngine()
        sink = FakeSink()
        await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            async with asyncio.timeout(5):
                await speak_one_turn(engine)
                await entered.wait()
                await _wait_for(lambda: any(name == "rt_finalizing" for name, _ in sink.events))
            assert not asr.pcm
            assert all(name != "rt_final" for name, _ in sink.events)

            release.set()
            await _wait_for(lambda: any(name == "rt_final" for name, _ in sink.events))
            final = next(payload for name, payload in sink.events if name == "rt_final")
            assert final["text"] == "完整定稿"
            assert asr.committed_pcm.strip(b"\0") == (pcm_tone(20) * 50).strip(b"\0")
        finally:
            release.set()
            await engine.stop("c1")


class TestReadinessAndTurns:
    async def test_start_rejected_without_asr(self, app) -> None:
        """无 ASR 提供者：cascade 启动显式拒绝（不再静默失败）。"""
        from agent.audio import get_audio_registry
        get_audio_registry().reset()
        get_tts_registry().reset()
        get_tts_registry().register(FakeTtsProvider())
        engine = RealtimeEngine()
        with pytest.raises(RuntimeError, match="ASR"):
            await engine.start("c1", _delivery(), FakeSink().as_sink(), RATE)
        assert engine.status()["owners"] == []

    async def test_warns_when_no_tts(self, app) -> None:
        """无 TTS 提供者：会话可开（文字回复），但下行有 rt_error 警告。"""
        get_tts_registry().reset()
        engine = RealtimeEngine()
        sink = FakeSink()
        await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            warn = next(e for e in sink.events if e[0] == "rt_error")
            assert "TTS" in warn[1]["message"]
        finally:
            await engine.stop("c1")

    async def test_tool_only_reply_returns_to_listening(self, app) -> None:
        """纯工具轮（无增量文本）：after_reply 后状态回到收听（不卡思考中）。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine, "c1")
            await _wait_for(lambda: len(app.messages) == 1)
            assert session.state is SessionState.THINKING
            from core.event_bus import EVENT_AFTER_REPLY, event_bus
            await event_bus.emit(EVENT_AFTER_REPLY, {"scope": engine._scope_of(session)})
            await _wait_for(lambda: session.state is SessionState.LISTENING)
        finally:
            await engine.stop("c1")

    async def test_final_and_reply_share_turn(self, app) -> None:
        """rt_final 与后续回复音频同属一轮（turn 在语音起始时开启）。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine, "c1")
            await _wait_for(lambda: any(e[0] == "rt_final" for e in sink.events))
            final = next(e for e in sink.events if e[0] == "rt_final")
            assert final[1]["turn_id"] == 1
            # 定稿通知先于消息投递；回复只能在统一入口收到本轮消息后产生。
            await _wait_for(lambda: len(app.messages) == 1)
            from core.event_bus import EVENT_AFTER_REPLY, event_bus
            from core.stream_events import EVENT_ASSISTANT_DELTA
            scope = engine._scope_of(engine._sessions["c1"])
            await event_bus.emit(EVENT_ASSISTANT_DELTA, {
                "scope": scope, "turn_id": "m1", "delta": "你好呀。"})
            await event_bus.emit(EVENT_AFTER_REPLY, {"scope": scope})
            await _wait_for(lambda: any(e[0] == "audio_done" for e in sink.events))
            done = next(e for e in sink.events if e[0] == "audio_done")
            assert done[1]["turn_id"] == 1
        finally:
            await engine.stop("c1")


class TestCrossModeLease:
    async def test_utterance_rejected_during_realtime(self, app) -> None:
        """实时通话中开成段录音 → 租约拒绝（麦克风单会话）。"""
        import agent.realtime.engine as engine_mod
        from services.voice import VoiceLeaseBusy, get_voice_service
        engine = RealtimeEngine()
        await engine.start("c1", _delivery(), FakeSink().as_sink(), RATE)
        try:
            engine_mod._engine = engine  # 门面读单例
            with pytest.raises(VoiceLeaseBusy):
                await get_voice_service().start("c1", sample_rate=RATE, user_id="u1")
        finally:
            engine_mod._engine = None
            await engine.stop("c1")


class TestSilentFailurePaths:
    async def test_empty_transcript_sends_discarded_final(self, app) -> None:
        """未识别到有效语音：rt_final(discarded) 收帧，状态保持收听。"""
        engine = RealtimeEngine()
        sink = FakeSink()

        from agent.audio import get_audio_registry
        get_audio_registry().register(FakeStreamAsrProvider(""))
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine, "c1")
            await _wait_for(lambda: any(e[0] == "rt_final" for e in sink.events))
            final = next(e for e in sink.events if e[0] == "rt_final")
            assert final[1]["discarded"] is True
            assert session.state is SessionState.LISTENING
            assert app.messages == []
        finally:
            await engine.stop("c1")

    async def test_speaker_identity_never_owns_the_pending_reply(self, app, monkeypatch) -> None:
        engine = RealtimeEngine()
        session = await engine.start("speaker", _delivery(), FakeSink().as_sink(), RATE)
        other = VoiceDelivery(user_id="42", user_name="嘉宾", adapter_key="qq")
        peer = await engine.start("other", other, FakeSink().as_sink(), RATE)

        async def fail(**kwargs: object) -> None:
            raise RuntimeError("runtime not ready")

        try:
            await engine.user_turn(peer, "先前的问题")
            peer_scope = engine._scope_of(peer)
            monkeypatch.setattr(app, "send_message", fail)
            await engine.user_turn(session, "提问", speaker={"entity_scope": peer_scope})
            assert engine._pending.keys() == {peer_scope}
            assert engine._pending[peer_scope]["session"] is peer
            assert session.state is SessionState.LISTENING
        finally:
            await engine.stop("speaker")
            await engine.stop("other")

    async def test_late_delivery_error_leaves_new_turn_intact(self, app, monkeypatch) -> None:
        engine = RealtimeEngine()
        session = await engine.start("overlap", _delivery(), FakeSink().as_sink(), RATE)
        entered, release = asyncio.Event(), asyncio.Event()

        async def deliver(content: str, **kwargs: object) -> None:
            if content == "第一轮":
                entered.set()
                await release.wait()
                raise RuntimeError("late failure")

        monkeypatch.setattr(app, "send_message", deliver)
        early = asyncio.create_task(engine.user_turn(session, "第一轮", turn_id=1))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await engine.user_turn(session, "第二轮", turn_id=2)
            release.set()
            await early
            assert engine._pending[engine._scope_of(session)]["turn_id"] == 2
            assert session.state is SessionState.THINKING
        finally:
            release.set()
            await early
            await engine.stop("overlap")

    async def test_send_message_failure_recovers(self, app) -> None:
        """思维投递失败：rt_error 提示 + 状态回收（不断连不卡死）。"""
        async def _boom(**kwargs):
            raise RuntimeError("runtime not ready")
        app.send_message = _boom  # type: ignore[method-assign]
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine, "c1")
            await _wait_for(lambda: any(e[0] == "rt_error" for e in sink.events))
            await _wait_for(lambda: session.state is SessionState.LISTENING)
        finally:
            await engine.stop("c1")

    async def test_reply_error_warns_user(self, app) -> None:
        """思维轮出错：rt_error 提示而非无声回到收听。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine, "c1")
            await _wait_for(lambda: len(app.messages) == 1)
            from core.event_bus import EVENT_AFTER_REPLY, event_bus
            await event_bus.emit(EVENT_AFTER_REPLY, {
                "scope": engine._scope_of(session), "error": "llm_error"})
            await _wait_for(lambda: any(e[0] == "rt_error" for e in sink.events))
            await _wait_for(lambda: session.state is SessionState.LISTENING)
        finally:
            await engine.stop("c1")

    async def test_sentence_timeout_skips(self, app) -> None:
        """TTS 提供者挂起：句级超时跳过，后续流程不拖死。"""
        from core.config import ConfigManager

        class _HangProvider(FakeTtsProvider):
            name = "hang"
            priority = 0

            def stream_synthesize(self, text, *, voice="", sample_rate=24000):
                async def _chunks():
                    import asyncio as _a
                    await _a.sleep(60)
                    yield b""
                return TtsStream(_chunks(), 24000)

        get_tts_registry().reset()
        get_tts_registry().register(_HangProvider())
        ConfigManager.set("tts_sentence_timeout_s", 1)
        engine = RealtimeEngine()
        sink = FakeSink()
        await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine, "c1")
            await _wait_for(lambda: len(app.messages) == 1)
            from core.event_bus import EVENT_AFTER_REPLY, event_bus
            from core.stream_events import EVENT_ASSISTANT_DELTA
            scope = engine._scope_of(engine._sessions["c1"])
            await event_bus.emit(EVENT_ASSISTANT_DELTA, {
                "scope": scope, "turn_id": "m1", "delta": "你好呀。"})
            await event_bus.emit(EVENT_AFTER_REPLY, {"scope": scope})
            await _wait_for(
                lambda: any(e[0] == "audio_done" for e in sink.events), timeout=8.0)
            assert any(e[0] == "rt_error" for e in sink.events)
        finally:
            ConfigManager.set("tts_sentence_timeout_s", 20)
            await engine.stop("c1")


class TestPreprocessWiring:
    async def test_mic_frames_pass_preprocessor(self, app) -> None:
        """级联管线的麦克风帧先过预处理链再进端点检测/ASR。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c9", _delivery(), sink.as_sink(), RATE)
        try:
            seen: list[bytes] = []
            original = session.preprocessor.feed

            def _recording_feed(pcm: bytes) -> bytes:
                seen.append(pcm)
                return original(pcm)

            session.preprocessor.feed = _recording_feed  # type: ignore[method-assign]
            for _ in range(10):
                await engine.accept_pcm("c9", pcm_silence(20))
            assert len(seen) == 10
            assert all(frame == pcm_silence(20) for frame in seen)
        finally:
            await engine.stop("c9")


class TestSpeakToScope:
    async def test_no_session_not_spoken(self, app) -> None:
        from agent.realtime.engine import get_realtime_engine

        out = await get_realtime_engine().speak_to_scope(
            "user_webui:u1", "你好")
        assert out == {"spoken": False, "reason": "no-session"}

    async def test_user_speaking_not_interrupted(self, app) -> None:
        from agent.realtime.engine import get_realtime_engine

        engine = get_realtime_engine()
        sink = FakeSink()
        await engine.start("c-spk", _delivery(), sink.as_sink(), RATE)
        try:
            session = engine.session_for_scope("user_webui:u1")
            assert session is not None
            session.detector._in_speech = True  # 模拟用户说话中
            out = await engine.speak_to_scope("user_webui:u1", "你好")
            assert out["spoken"] is False and out["reason"] == "user-speaking"
            session.detector._in_speech = False
        finally:
            await engine.stop("c-spk")


class TestCallContextInjection:
    async def test_no_session_no_injection(self, app) -> None:
        from agent.realtime.context import RealtimeCallProvider

        snap = await RealtimeCallProvider().provide("user_webui:web_user")
        assert snap is None

    async def test_active_session_injects_discipline(self, app) -> None:
        from agent.realtime.context import RealtimeCallProvider
        from agent.realtime.engine import get_realtime_engine

        engine = get_realtime_engine()
        sink = FakeSink()
        await engine.start("c-ctx", _delivery(), sink.as_sink(), RATE)
        try:
            snap = await RealtimeCallProvider().provide("user_webui:u1")
            assert snap is not None and "send_message" in snap.content
            assert "自动以语音播出" in snap.content
            assert "频道=webui" in snap.content
        finally:
            await engine.stop("c-ctx")


class TestSendMessageAutoRoute:
    """send_message 通话自动语音路由：出口层呈现形态判定。"""

    async def test_route_spokes_when_on_call(self, app, monkeypatch) -> None:
        from agent.channel import output_tools
        from agent.realtime.engine import get_realtime_engine

        engine = get_realtime_engine()
        sink = FakeSink()
        await engine.start("c-ar", _delivery(), sink.as_sink(), RATE)
        try:
            spoken: list[tuple[str, str, str]] = []

            async def fake_speak(scope: str, text: str, *, cid: str) -> dict[str, int]:
                spoken.append((scope, text, cid))
                return {"spoken": True, "turn_id": 1}

            monkeypatch.setattr(engine, "speak_to_scope", fake_speak)
            note = await output_tools._speak_if_on_call("user_webui:u1#home", "你好呀", "reply")
            assert note == "spoken"
            assert spoken == [("user_webui:u1#home", "你好呀", "reply")]
        finally:
            await engine.stop("c-ar")

    async def test_route_skipped_without_call(self, app) -> None:
        from agent.channel import output_tools

        note = await output_tools._speak_if_on_call("user_webui:u1", "你好", "")
        assert note == ""

    async def test_route_skipped_for_other_channel(self, app) -> None:
        from agent.channel import output_tools
        from agent.realtime.engine import get_realtime_engine

        engine = get_realtime_engine()
        sink = FakeSink()
        await engine.start("c-ar2", _delivery(), sink.as_sink(), RATE)
        try:
            note = await output_tools._speak_if_on_call("user_qq:12345", "你好", "")
            assert note == ""
        finally:
            await engine.stop("c-ar2")


class TestVoiceFormEvents:
    """语音形态事件：用户转写进聊天流、AI 回复标记播出（webui 频道）。"""

    async def test_chat_events_keep_the_original_message_and_window(self, app) -> None:
        from core.event_bus import EVENT_CHAT_BROADCAST, event_bus

        engine = RealtimeEngine()
        delivery = VoiceDelivery(user_id="u1", session_id="chat7", adapter_key="webui")
        session = await engine.start("c-vc", delivery, FakeSink().as_sink(), RATE)
        frames: list[dict[str, str]] = []

        async def capture(payload: dict[str, str]) -> None:
            frames.append(payload)

        event_bus.on(EVENT_CHAT_BROADCAST, capture)
        try:
            await engine.user_turn(session, "你好呀")
            assert frames[0]["chat_id"] == "chat7"
            assert frames[0]["cid"] == app.messages[0]["message_id"]
            assert frames[0]["content"] == app.messages[0]["content"]
            await engine.speak_to_scope("user_webui:u1#other", "提醒", cid="answer-1")
            await _wait_for(lambda: any(frame["event"] == "voice_spoken" for frame in frames))
            assert frames[-1]["chat_id"] == "other"
            assert frames[-1]["cid"] == "answer-1"
            assert frames[-1]["scope_id"] == "user_webui:u1#other"
        finally:
            event_bus.off(EVENT_CHAT_BROADCAST, capture)
            await engine.stop("c-vc")

    async def test_no_broadcast_for_other_channel(self, app) -> None:
        from agent.realtime.engine import RealtimeSession, get_realtime_engine
        from agent.voice.session import VoiceDelivery

        session = RealtimeSession(
            owner="x", delivery=VoiceDelivery(
                user_id="u1", adapter_key="qq"),
            sample_rate=RATE,
            sink=FakeSink().as_sink())
        await get_realtime_engine()._broadcast_transcript(session, "hi", "q1")


class TestSpeakArbitration:
    """播报车道竞争场景：打断期间外插轮次 / 迟到完成事件 / 完成时才标记。"""

    async def test_reply_preempts_proactive_speak(self, app) -> None:
        """思考中主动消息在播 → 回复首增量到达 → 回复抢占，不双任务并发混音。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c-s1", _delivery(), sink.as_sink(), RATE)
        try:
            await engine.user_turn(session, "帮我看看天气")
            assert session.state is SessionState.THINKING
            out = await engine.speak_to_scope("user_webui:u1", "提醒：晚饭订好了")
            assert out["spoken"] is True
            await _wait_for(lambda: session.lane.active is not None
                            and session.lane.active.source == "speak")
            speak_ut = session.lane.active

            await engine._on_delta({"scope": "user_webui:u1", "delta": "今天晴", "turn_id": "t1"})
            await _wait_for(lambda: session.lane.active is not None
                            and session.lane.active.source == "reply")
            assert speak_ut.superseded is True  # 旧主动播报被取代，不再写帧
            await engine._on_after_reply({"scope": "user_webui:u1", "turn_id": "t1"})
            await _wait_for(lambda: session.lane.active is None)
            # 恰一个自然收束（audio_done 非打断）——不重复、不缺失
            dones = [p for name, p in sink.events if name == "audio_done"]
            assert len([d for d in dones if not d.get("interrupted")]) == 1
        finally:
            await engine.stop("c-s1")

    async def test_reply_preempt_drops_queued_speak_audio(self, app, clean_registries) -> None:
        """回复抢占主动播报：未播音频清空（不排空），回复音频即时开声。"""
        gate = asyncio.Event()
        produced = {"speak": 0, "reply": 0}

        class GatedTts:
            name = "gated_tts"
            priority = 1

            async def check_available(self) -> bool:
                return True

            def stream_synthesize(self, text: str, *, voice: str = "", sample_rate: int = 24000):
                kind = "speak" if "提醒" in text else "reply"

                async def _chunks():
                    marker = b"\xaa" if kind == "speak" else b"\xbb"
                    for _ in range(6):
                        await gate.wait()
                        gate.clear()
                        produced[kind] += 1
                        yield marker * 240

                return TtsStream(_chunks(), 24000)

        async def _produce_n(kind: str, n: int) -> None:
            while produced[kind] < n:
                gate.set()
                await asyncio.sleep(0.01)

        get_tts_registry().reset()
        get_tts_registry().register(GatedTts())
        engine = RealtimeEngine()
        sink = FakeSink()

        async def _slow_audio(pcm: bytes, rate: int) -> None:
            await asyncio.sleep(0.03)  # 写任务慢于生产 → 队列积压，抢占才有残帧可清
            sink.audio.append((pcm, rate))

        async def _event(name: str, payload: dict) -> None:
            sink.events.append((name, payload))

        rt_sink = RealtimeSink(send_audio=_slow_audio, send_event=_event)
        session = await engine.start("c-s2", _delivery(), rt_sink, RATE)
        try:
            await engine.user_turn(session, "帮我看看天气")
            await engine.speak_to_scope("user_webui:u1", "提醒：晚饭订好了")
            await _wait_for(lambda: session.lane.active is not None
                            and session.lane.active.source == "speak")
            await _produce_n("speak", 5)

            await engine._on_delta({"scope": "user_webui:u1", "delta": "今天晴", "turn_id": "t1"})
            await engine._on_after_reply({"scope": "user_webui:u1", "turn_id": "t1"})
            await _produce_n("reply", 6)
            await _wait_for(lambda: any(
                name == "audio_done" and not p.get("interrupted")
                for name, p in sink.events))

            aa = sum(1 for pcm, _ in sink.audio if b"\xaa" in pcm)
            bb = sum(1 for pcm, _ in sink.audio if b"\xbb" in pcm)
            assert produced["reply"] == 6 and bb == 6      # 回复全部播出
            assert aa < produced["speak"]                 # 主动播报未播帧被抢占清场
        finally:
            await engine.stop("c-s2")

    async def test_speaks_queue_not_interleaved(self, app) -> None:
        """两条主动消息按序全播（车道排队，音频不混排）。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        await engine.start("c-s2", _delivery(), sink.as_sink(), RATE)
        try:
            await engine.speak_to_scope("user_webui:u1", "第一条消息")
            await engine.speak_to_scope("user_webui:u1", "第二条消息")
            await _wait_for(lambda: session_playback_idle(engine, "c-s2"))
            dones = [p for name, p in sink.events if name == "audio_done"
                     and not p.get("interrupted")]
            assert len(dones) == 2  # 各自完整收束一次
        finally:
            await engine.stop("c-s2")

    async def test_speak_same_text_as_reply_stream_skipped(self, app) -> None:
        """回复正文已随增量流送 TTS → 其 send_message 出口的同文播报跳过（不重复播放）。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c-d1", _delivery(), sink.as_sink(), RATE)
        try:
            await engine.user_turn(session, "今天天气怎么样")
            await engine._on_delta({"scope": "user_webui:u1", "delta": "今天晴，", "turn_id": "t1"})
            await engine._on_delta({"scope": "user_webui:u1", "delta": "适合出门。", "turn_id": "t1"})
            await _wait_for(lambda: session.lane.active is not None
                            and session.lane.active.source == "reply")
            # 同一回复全文经 send_message 出口到达（标点差异不影响同文判定）
            out = await engine.speak_to_scope("user_webui:u1", "今天晴适合出门")
            assert out["spoken"] is False and out["reason"] == "reply-stream"
            assert session.lane.active is not None and session.lane.active.source == "reply"
            await engine._on_after_reply({"scope": "user_webui:u1", "turn_id": "t1"})
            await _wait_for(lambda: session_playback_idle(engine, "c-d1"))
            # 只有回复流的一次自然收束——没有第二条 TTS 播报
            dones = [p for name, p in sink.events if name == "audio_done"
                     and not p.get("interrupted")]
            assert len(dones) == 1
        finally:
            await engine.stop("c-d1")

    async def test_speak_different_text_still_spoken(self, app) -> None:
        """回复流进行中，与回复不同文的主动消息照常播报。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c-d2", _delivery(), sink.as_sink(), RATE)
        try:
            await engine.user_turn(session, "今天天气怎么样")
            await engine._on_delta({"scope": "user_webui:u1", "delta": "今天晴", "turn_id": "t1"})
            out = await engine.speak_to_scope("user_webui:u1", "提醒：晚饭订好了")
            assert out["spoken"] is True
            await engine._on_after_reply({"scope": "user_webui:u1", "turn_id": "t1"})
            await _wait_for(lambda: session_playback_idle(engine, "c-d2"))
            dones = [p for name, p in sink.events if name == "audio_done"
                     and not p.get("interrupted")]
            assert len(dones) == 2  # 回复 + 主动消息各播一次
        finally:
            await engine.stop("c-d2")

    async def test_speak_same_text_after_settle_spoken(self, app) -> None:
        """回复结算后同文去重窗口关闭：其后的主动消息即使与旧回复同文也照播。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c-d3", _delivery(), sink.as_sink(), RATE)
        try:
            await engine.user_turn(session, "今天天气怎么样")
            await engine._on_delta({"scope": "user_webui:u1", "delta": "今天晴", "turn_id": "t1"})
            await engine._on_after_reply({"scope": "user_webui:u1", "turn_id": "t1"})
            await _wait_for(lambda: session_playback_idle(engine, "c-d3"))
            out = await engine.speak_to_scope("user_webui:u1", "今天晴")
            assert out["spoken"] is True
            await _wait_for(lambda: session_playback_idle(engine, "c-d3"))
            dones = [p for name, p in sink.events if name == "audio_done"
                     and not p.get("interrupted")]
            assert len(dones) == 2
        finally:
            await engine.stop("c-d3")

    async def test_late_after_reply_keeps_new_turn(self, app, monkeypatch) -> None:
        """旧轮迟到的完成事件归因不上 → 宽限观察，不误杀新一轮语音流。"""
        import agent.realtime.engine as engine_mod
        monkeypatch.setattr(engine_mod, "_SETTLE_GRACE_SECONDS", 0.2)

        engine = engine_mod.RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c-s3", _delivery(), sink.as_sink(), RATE)
        try:
            await engine.user_turn(session, "第一个问题")
            await engine._on_delta({"scope": "user_webui:u1", "delta": "答一", "turn_id": "t1"})
            await _wait_for(lambda: session.lane.active is not None)
            # 旧轮（turn_id=t0）的完成事件迟到：归因不上 → 宽限，不立即结算
            await engine._on_after_reply({"scope": "user_webui:u1", "turn_id": "t0"})
            assert session.tts_pipeline is not None
            assert session.state is SessionState.SPEAKING
            # 宽限期内新一轮增量到达 → 并入/重开语音流，宽限任务取消
            await engine._on_delta({"scope": "user_webui:u1", "delta": "答二", "turn_id": "t2"})
            assert not engine._settle_tasks
            await engine._on_after_reply({"scope": "user_webui:u1", "turn_id": "t2"})
            await _wait_for(lambda: session_playback_idle(engine, "c-s3"))
            dones = [p for name, p in sink.events if name == "audio_done"
                     and not p.get("interrupted")]
            assert len(dones) >= 1
        finally:
            await engine.stop("c-s3")

    async def test_voice_spoken_marks_on_completion_only(self, app, monkeypatch) -> None:
        """voice_spoken 在实际播出完成时广播；被打断的播报不标记。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c-s4", _delivery(), sink.as_sink(), RATE)
        spoken_log: list[str] = []

        async def _fake_broadcast(scope: str, text: str, cid: str) -> None:
            spoken_log.append(text)

        monkeypatch.setattr(RealtimeEngine, "_broadcast_voice_spoken",
                            staticmethod(_fake_broadcast))
        try:
            await engine.speak_to_scope("user_webui:u1", "会被打断的话")
            await _wait_for(lambda: session.lane.active is not None)
            await session.interrupt()  # barge-in：播报被取消
            await _wait_for(lambda: session.lane.active is None)
            assert spoken_log == []  # 未播完，不标记

            await engine.speak_to_scope("user_webui:u1", "完整播出的提醒")
            await _wait_for(lambda: session.lane.active is None and bool(spoken_log))
            assert spoken_log == ["完整播出的提醒"]
        finally:
            await engine.stop("c-s4")

    async def test_scope_suffix_base_match(self, app) -> None:
        """#session 会话后缀不阻断自动路由（基座匹配）。"""
        engine = RealtimeEngine()
        delivery = VoiceDelivery(user_id="u1", user_name="用户",
                                 session_id="chat9", adapter_key="webui")
        await engine.start("c-s5", delivery, FakeSink().as_sink(), RATE)
        try:
            assert engine.session_for_scope("user_webui:u1") is not None
            assert engine.session_for_scope("user_webui:u1#chat9") is not None
            assert engine.session_for_scope("user_webui:u2") is None
        finally:
            await engine.stop("c-s5")


def session_playback_idle(engine: RealtimeEngine, owner: str) -> bool:
    """播报生产已结束，且下行收束帧已发送。"""
    session = engine._sessions.get(owner)
    return (
        session is not None
        and session.lane.active is None
        and session.playback.pending_finals == 0
        and session.state is SessionState.LISTENING
    )


class TestSessionReattach:
    """会话续命：断连宽限窗内同用户重挂（轮次/播放/挂起回复保留）。"""

    async def test_reattach_preserves_state(self, app) -> None:
        engine = RealtimeEngine()
        sink_a = FakeSink()
        session = await engine.start("conn-a", _delivery(), sink_a.as_sink(), RATE)
        await engine.user_turn(session, "刚才说到哪了")
        turn_before = session.turn_id
        scope = "user_webui:u1"
        assert scope in engine._pending

        await engine.handle_disconnect("conn-a")  # 断连 → 宽限窗
        sink_b = FakeSink()
        reattached = await engine.start("conn-b", _delivery(), sink_b.as_sink(), RATE)

        assert reattached is session  # 同一会话对象，未重建
        assert session.turn_id == turn_before
        assert engine._pending[scope]["session"] is session  # 挂起回复保留
        assert engine.owns("conn-b") and not engine.owns("conn-a")
        # 重挂确认帧（resumed）发到新连接
        states = [p for name, p in sink_b.events if name == "rt_state"]
        assert states and states[-1].get("resumed") is True
        await engine.stop("conn-b")

    async def test_grace_expiry_stops_session(self, app, monkeypatch) -> None:
        import agent.realtime.engine as engine_mod
        monkeypatch.setattr(engine_mod, "_grace_seconds", lambda: 0.05)

        engine = engine_mod.RealtimeEngine()
        sink = FakeSink()
        await engine.start("conn-c", _delivery(), sink.as_sink(), RATE)
        await engine.handle_disconnect("conn-c")
        await _wait_for(lambda: not engine._sessions)
        assert not engine.owns("conn-c")

    async def test_reattach_cancels_grace(self, app, monkeypatch) -> None:
        import agent.realtime.engine as engine_mod
        monkeypatch.setattr(engine_mod, "_grace_seconds", lambda: 0.3)

        engine = engine_mod.RealtimeEngine()
        sink = FakeSink()
        await engine.start("conn-d", _delivery(), sink.as_sink(), RATE)
        await engine.handle_disconnect("conn-d")
        await engine.start("conn-d2", _delivery(), FakeSink().as_sink(), RATE)
        await asyncio.sleep(0.5)  # 越过宽限时长：会话仍存活（宽限已取消）
        assert engine.owns("conn-d2")
        await engine.stop("conn-d2")

    async def test_chat_switch_rebinds_scope(self, app) -> None:
        engine = RealtimeEngine()
        session = await engine.start("conn-e", _delivery(), FakeSink().as_sink(), RATE)
        await engine.user_turn(session, "切会话前的悬置回复")
        assert "user_webui:u1" in engine._pending

        # 同一用户换 chat 重挂：挂起回复随迁到新 scope
        delivery2 = VoiceDelivery(user_id="u1", user_name="用户",
                                  session_id="chat7", adapter_key="webui")
        await engine.start("conn-e2", delivery2, FakeSink().as_sink(), RATE)
        assert "user_webui:u1" not in engine._pending
        assert "user_webui:u1#chat7" in engine._pending
        assert engine.session_for_scope("user_webui:u1#chat7") is session
        await engine.stop("conn-e2")

    async def test_fallback_follows_the_same_pending_turn_after_reattach(self, app, monkeypatch) -> None:
        monkeypatch.setattr("agent.realtime.engine._SETTLE_GRACE_SECONDS", 0.05)
        engine = RealtimeEngine()
        session = await engine.start("first", _delivery(), FakeSink().as_sink(), RATE)
        try:
            await engine.user_turn(session, "等回复")
            scope = engine._scope_of(session)
            await engine._on_delta({"scope": scope, "delta": "回答", "turn_id": "current"})
            await engine._on_after_reply({"scope": scope, "turn_id": "earlier"})
            settle = engine._settle_tasks[scope]
            delivery = VoiceDelivery(user_id="u1", session_id="chat7", adapter_key="webui")
            await engine.start("next", delivery, FakeSink().as_sink(), RATE)
            await settle
            assert not engine._settle_tasks
            assert engine._pending[engine._scope_of(session)]["settled_turn"] == "current"
        finally:
            await engine.stop(session.owner)

    async def test_sample_rate_mismatch_rebuilds(self, app) -> None:
        engine = RealtimeEngine()
        session = await engine.start("conn-f", _delivery(), FakeSink().as_sink(), RATE)
        fresh = await engine.start(
            "conn-f2", _delivery(), FakeSink().as_sink(), RATE + 8000)
        assert fresh is not session  # 采样率变 → 全新会话（检测器按率构建）
        assert not engine.owns("conn-f")
        await engine.stop("conn-f2")

    async def test_old_owner_end_is_noop_after_takeover(self, app) -> None:
        engine = RealtimeEngine()
        session = await engine.start("conn-g", _delivery(), FakeSink().as_sink(), RATE)
        await engine.start("conn-g2", _delivery(), FakeSink().as_sink(), RATE)
        await engine.stop("conn-g")  # 旧连接迟到的 voice_end：不误伤新会话
        assert engine.owns("conn-g2")
        assert not session.closed
        await engine.stop("conn-g2")

    async def test_explicit_end_bypasses_grace(self, app) -> None:
        engine = RealtimeEngine()
        await engine.start("conn-h", _delivery(), FakeSink().as_sink(), RATE)
        await engine.stop("conn-h")  # 显式挂断立即收线（无宽限）
        assert not engine._sessions and not engine._grace_tasks


class _TrackedAsrSession:
    """带代际编号与生命周期探针的 ASR 会话（跨代竞态断言用）。"""

    def __init__(self, gen: int) -> None:
        self.gen = gen
        self.pcm = bytearray()
        self.commits = 0
        self.closed = False

    async def accept_pcm(self, pcm, sample_rate):
        self.pcm.extend(pcm)
        return []

    async def commit(self):
        self.commits += 1
        return [AsrEvent(kind="final", text=f"第{self.gen}轮", segments=[])]

    async def close(self):
        self.closed = True
        return []


class _GenProvider(FakeStreamAsrProvider):
    """每代开新会话并留档的提供者（压过默认 fake_stream）。"""

    name = "gen_stream"
    priority = 0

    def __init__(self) -> None:
        self.sessions: list[_TrackedAsrSession] = []

    def open_session(self, sample_rate: int = 16000):
        session = _TrackedAsrSession(len(self.sessions) + 1)
        self.sessions.append(session)
        return session


class TestGenerationSafety:
    """ASR 代际安全：摘轮同步、哨兵不跨代、会话随轮收口、前滚回补。"""

    async def test_detach_is_synchronous_at_speech_end(self, app) -> None:
        """SPEECH_END 帧返回时本代已同步摘下（asr_session=None、缓冲已快照）——
        新一轮起始必开新一代，帧与 COMMIT 哨兵永不跨代串流。"""
        from agent.audio import get_audio_registry
        provider = _GenProvider()
        get_audio_registry().register(provider)

        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            for _ in range(50):
                await engine.accept_pcm("c1", pcm_silence(20))
            for _ in range(50):
                await engine.accept_pcm("c1", pcm_tone(20))
            assert session.asr_session is not None  # 语音段内：ASR 已开代
            for _ in range(60):
                await engine.accept_pcm("c1", pcm_silence(20))
            # 帧泵链无让渡点：若摘下在后台任务里，此刻会话必然还挂着
            assert session.asr_session is None
            assert not session.pcm_buffer
            # 摘走的会话照常完成定稿并被引擎收口（close 所有权归引擎）
            await _wait_for(lambda: any(e[0] == "rt_final" for e in sink.events))
            final = next(e for e in sink.events if e[0] == "rt_final")
            assert final[1]["text"] == "第1轮"
            await _wait_for(lambda: provider.sessions[0].closed)
            assert provider.sessions[0].commits == 1
        finally:
            await engine.stop("c1")

    async def test_commit_sentinel_stays_in_own_generation(self, app) -> None:
        """上轮收束与下轮起始紧贴：两代 ASR 各自恰好定稿一次、定稿按轮序
        到达——哨兵跨代会把新代提前定稿、旧代结果串进新轮（幻影串轮回归）。"""
        from agent.audio import get_audio_registry
        provider = _GenProvider()
        get_audio_registry().register(provider)

        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            for _ in range(50):
                await engine.accept_pcm("c1", pcm_silence(20))
            for _ in range(50):
                await engine.accept_pcm("c1", pcm_tone(20))
            assert session.asr_session is not None  # 语音段内：ASR 已开代
            for _ in range(60):
                await engine.accept_pcm("c1", pcm_silence(20))
            assert session.asr_session is None  # 轮 1 已同步摘下
            # 轮 2 立即起始（轮 1 后台定稿未必已跑）：必开新一代
            for _ in range(50):
                await engine.accept_pcm("c1", pcm_tone(20))
            assert len(provider.sessions) == 2
            for _ in range(60):
                await engine.accept_pcm("c1", pcm_silence(20))
            await _wait_for(lambda: len([
                e for e in sink.events if e[0] == "rt_final" and e[1]["text"]]) >= 2)
            finals = [e[1]["text"] for e in sink.events
                      if e[0] == "rt_final" and e[1]["text"]]
            assert finals[:2] == ["第1轮", "第2轮"]
            gen1, gen2 = provider.sessions
            assert gen1.commits == 1 and gen2.commits == 1
            await _wait_for(lambda: gen1.closed and gen2.closed)
            # 思维收到的两条用户消息与轮序一致（定稿路由正确）
            await _wait_for(lambda: len(app.messages) == 2)
            assert [m["content"] for m in app.messages] == ["第1轮", "第2轮"]
        finally:
            await engine.stop("c1")

    async def test_empty_finalize_skipped(self, app) -> None:
        """无语音内容的空收束（检测器抖动）：不排队不产事件不占轮。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            before = list(sink.events)
            engine._spawn_finalize(session)
            assert session.finalize_task is None
            assert sink.events == before
        finally:
            await engine.stop("c1")

    async def test_pre_roll_refills_onset_frames(self, app) -> None:
        """onset 确认吃掉的前导帧随开轮回补：ASR 收到的音频不少于实际
        语音帧总量（不回补则首 ~120ms 语音永远缺席，首音节被吞）。"""
        from agent.audio import get_audio_registry
        provider = _GenProvider()
        get_audio_registry().register(provider)

        engine = RealtimeEngine()
        sink = FakeSink()
        await engine.start("c1", _delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine, "c1")
            await _wait_for(lambda: provider.sessions[0].commits == 1)
            frame_bytes = RATE * 2 * 20 // 1000  # 20ms/帧
            # 50 帧语音全量 + onset 前导回补 > 纯语音总量；
            # 无回补时 ASR 只能收到 onset 确认后的 ~44 帧
            assert len(provider.sessions[0].pcm) > 50 * frame_bytes
        finally:
            await engine.stop("c1")
