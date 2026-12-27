"""实时语音回声内容过滤测试：转写被近期已播文本高度覆盖 = 回声丢弃。

回归自线上实证：AI 播报被扬声器回录成用户轮（「稍等哈。」回声轮），
AI 回应自己的话形成自激循环（用户感知「重复播放 AI 说的话」）。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque

import pytest
from rt_fakes import (
    RATE,
    FakeSink,
    FakeStreamAsrProvider,
    make_delivery,
    pcm_silence,
    pcm_tone,
    speak_one_turn,
)
from rt_fakes import wait_for as _wait_for

from agent.realtime.echo import SpokenSentence, is_echo, note_spoken
from agent.realtime.engine import RealtimeEngine
from agent.realtime.session import CallMode

pytestmark = pytest.mark.usefixtures("clean_registries")


class TestEchoFilter:
    async def test_echo_turn_discarded(self, app) -> None:
        """转写被近期播报文本覆盖 → 判定回声：rt_final(discarded)，不进思维。"""
        from agent.audio import get_audio_registry
        get_audio_registry().register(FakeStreamAsrProvider("稍等哈。"))
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
        try:
            note_spoken(session.spoken_recent, "稍等哈，我马上查两边的天气～")
            await speak_one_turn(engine)
            await _wait_for(lambda: any(e[0] == "rt_final" for e in sink.events))
            final = next(e for e in sink.events if e[0] == "rt_final")
            assert final[1]["discarded"] is True
            await asyncio.sleep(0.1)
            assert app.messages == []
        finally:
            await engine.stop("c1")

    async def test_real_speech_delivered(self, app) -> None:
        """与播报无关的真实语音：正常投递（过滤不误伤）。"""
        from agent.audio import get_audio_registry
        get_audio_registry().register(FakeStreamAsrProvider("帮我看看明天天气怎么样"))
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
        try:
            note_spoken(session.spoken_recent, "稍等哈，我马上查两边的天气～")
            await speak_one_turn(engine)
            await _wait_for(lambda: len(app.messages) == 1)
            assert "明天天气" in app.messages[0]["content"]
        finally:
            await engine.stop("c1")

    async def test_short_interjection_not_filtered(self, app) -> None:
        """短应答（<3 归一字符）天然高重合，永不被过滤。"""
        from agent.audio import get_audio_registry
        get_audio_registry().register(FakeStreamAsrProvider("对"))
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
        try:
            note_spoken(session.spoken_recent, "对，转写就当初稿看～")
            await speak_one_turn(engine)
            await _wait_for(lambda: len(app.messages) == 1)
        finally:
            await engine.stop("c1")

    async def test_window_expired_not_echo(self, app) -> None:
        """播报超出回溯窗口：不再视为回声。"""
        from agent.audio import get_audio_registry
        get_audio_registry().register(FakeStreamAsrProvider("稍等哈。"))
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
        try:
            session.spoken_recent.append(SpokenSentence(time.monotonic() - 999.0, "稍等哈 我马上查两边的天气", 1))
            await speak_one_turn(engine)
            await _wait_for(lambda: len(app.messages) == 1)
        finally:
            await engine.stop("c1")

    async def test_disabled_config_passthrough(self, app) -> None:
        """开关关闭：回声形态照常投递。"""
        from agent.audio import get_audio_registry
        from core.config import ConfigManager
        ConfigManager.set("realtime_echo_filter_enabled", False)
        try:
            get_audio_registry().register(FakeStreamAsrProvider("稍等哈。"))
            engine = RealtimeEngine()
            sink = FakeSink()
            session = await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
            try:
                note_spoken(session.spoken_recent, "稍等哈，我马上查两边的天气～")
                await speak_one_turn(engine)
                await _wait_for(lambda: len(app.messages) == 1)
            finally:
                await engine.stop("c1")
        finally:
            ConfigManager.set("realtime_echo_filter_enabled", True)

    async def test_noise_only_discarded_silently(self, app) -> None:
        """纯标点转写（环境碎响误转）：静默丢弃，不进思维、不提示「没听清」。"""
        from agent.audio import get_audio_registry
        get_audio_registry().register(FakeStreamAsrProvider("。"))
        engine = RealtimeEngine()
        sink = FakeSink()
        await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
        try:
            await speak_one_turn(engine)
            await _wait_for(lambda: any(e[0] == "rt_final" for e in sink.events))
            final = next(e for e in sink.events if e[0] == "rt_final")
            assert final[1]["discarded"] is True
            assert not any(e[0] == "rt_error" for e in sink.events)
            await asyncio.sleep(0.1)
            assert app.messages == []
        finally:
            await engine.stop("c1")

    async def test_mid_stream_echo_discarded(self, app) -> None:
        """回复流尚未结算，已开始下行的句子可以识别回声。"""
        from agent.audio import get_audio_registry
        engine = RealtimeEngine()
        sink = FakeSink()
        await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
        scope = "user_webui:u1"
        try:
            await speak_one_turn(engine)
            await _wait_for(lambda: len(app.messages) == 1)
            await engine._on_delta({"scope": scope, "turn_id": "m1",
                                    "delta": "听感上确实会像我在自言自语。"})
            await _wait_for(lambda: bool(sink.audio))
            get_audio_registry().register(FakeStreamAsrProvider("我在自言自语。"))
            # 播放中开口：250ms 打断确认是墙钟，喂帧须留出确认窗再收声
            for _ in range(50):
                await engine.accept_pcm("c1", pcm_silence(20))
            for _ in range(20):
                await engine.accept_pcm("c1", pcm_tone(20))
            await asyncio.sleep(0.35)
            for _ in range(30):
                await engine.accept_pcm("c1", pcm_tone(20))
            for _ in range(60):
                await engine.accept_pcm("c1", pcm_silence(20))
            await _wait_for(lambda: any(
                e[0] == "rt_final" and e[1].get("discarded") for e in sink.events))
            await asyncio.sleep(0.1)
            assert len(app.messages) == 1  # 回声未进思维
        finally:
            await engine.stop("c1")


class TestSpokenRecord:
    async def test_reply_stream_recorded_on_send(self, app) -> None:
        """播报稿从音频下行登记，未断句的增量不能用于过滤。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
        scope = "user_webui:u1"
        try:
            await speak_one_turn(engine)
            await _wait_for(lambda: len(app.messages) == 1)
            await engine._on_delta({"scope": scope, "turn_id": "m1", "delta": "你好呀，"})
            assert not session.spoken_recent
            await engine._on_delta({"scope": scope, "turn_id": "m1", "delta": "我在听。"})
            await engine._on_after_reply({"scope": scope, "turn_id": "m1"})
            await _wait_for(lambda: bool(session.spoken_recent))
            assert sink.audio
            spoken = [row.text for row in session.spoken_recent]
            assert any("你好呀" in text and "我在听" in text for text in spoken)
        finally:
            await engine.stop("c1")

    async def test_proactive_broadcast_recorded(self, app) -> None:
        """主动播报与回复共用下行记录，每句仅记一次。"""
        engine = RealtimeEngine()
        sink = FakeSink()
        session = await engine.start("c1", make_delivery(), sink.as_sink(), RATE)
        try:
            result = await engine.speak_to_scope("user_webui:u1", "出发记得带伞")
            assert result["spoken"] is True
            await _wait_for(lambda: bool(session.spoken_recent))
            assert sink.audio
            spoken = [row.text for row in session.spoken_recent]
            assert spoken == ["出发记得带伞"]
        finally:
            await engine.stop("c1")

    async def test_interruption_during_send_does_not_promote_queued_text(self, app) -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked(pcm, rate):
            entered.set()
            await release.wait()

        engine, sink = RealtimeEngine(), FakeSink()
        output = sink.as_sink()
        output.send_audio = blocked
        session = await engine.start("c1", make_delivery(), output, RATE)
        try:
            await engine.speak_to_scope("user_webui:u1", "第一句正在等待。第二句已经预取。")
            await asyncio.wait_for(entered.wait(), 3)
            assert not session.spoken_recent
            await engine._barge_in(session)
            release.set()
            await _wait_for(lambda: any(name == "audio_done" and body.get("interrupted") for name, body in sink.events))
            assert not session.spoken_recent
        finally:
            release.set()
            await engine.stop("c1")

    async def test_pressed_speech_survives_mode_change_while_finalizing(self, app) -> None:
        from agent.audio import get_audio_registry

        get_audio_registry().register(FakeStreamAsrProvider("出发记得带伞"))
        engine = RealtimeEngine()
        session = await engine.start("c1", make_delivery(), FakeSink().as_sink(), RATE, call_mode=CallMode.PTT)
        try:
            note_spoken(session.spoken_recent, "出发记得带伞。")
            await engine.ptt_press("c1")
            for _ in range(30):
                await engine.accept_pcm("c1", pcm_tone(20))
            await engine.set_call_mode("c1", CallMode.FREE)
            await _wait_for(lambda: len(app.messages) == 1)
            assert "出发记得带伞" in app.messages[0]["content"]
        finally:
            await engine.stop("c1")


@pytest.mark.parametrize(("spoken", "user", "echo"), [
    ("现在开始处理这个项目", "现在不要开始处理这个项目", False),
    ("预约时间是明天下午三点", "预约时间是明天下午四点", False),
    ("最后应该设置为3.5千克", "最后应该设置为35千克", False),
    ("预计降温至-10度", "预计降温至10度", False),
    ("请把改动提交到 main 分支", "不要把改动提交到 main 分支", False),
    ("你是想要红色还是蓝色", "要红色", False),
    ("send the report to Ana", "send the report to Ada", False),
    ("这条线路已经开通", "这条线路已已经开通", True),
    ("稍等哈，我马上查一下", "稍等哈", True),
    ("Full text!", "full text", True),
])
def test_only_known_playback_before_capture_is_eligible(spoken, user, echo):
    recent = deque()
    note_spoken(recent, spoken)
    when = recent[0].timestamp
    assert not is_echo(recent, user, captured_at=when - 1, push_to_talk=False)
    assert is_echo(recent, user, captured_at=when, push_to_talk=False) is echo


@pytest.mark.parametrize("same_unit", [True, False])
def test_asr_merging_two_sentences_requires_one_playback_unit(same_unit):
    recent = deque()
    note_spoken(recent, "开始第一项检查。", unit=1)
    note_spoken(recent, "接下来查第二项。", unit=1 if same_unit else 2)
    assert is_echo(recent, "开始第一项检查，接下来查第二项。",
                   captured_at=time.monotonic(), push_to_talk=False) is same_unit
