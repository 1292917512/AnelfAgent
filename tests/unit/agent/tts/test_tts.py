"""TTS 核心层测试：断句 / 朗读清洗 / 提供者降级 / 句级管线。"""

from __future__ import annotations

import asyncio
import io
import json
import wave
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path

import httpx
import pytest

from agent.tts import SentenceSplitter, TtsPipeline, get_tts_registry, strip_for_speech
from agent.tts.providers import TtsStream, synthesize_sentence
from core.config import ConfigManager


class TestStripForSpeech:
    def test_markdown_stripped(self) -> None:
        text = "# 标题\n**重要** 看[链接](http://x) `code` 吧"
        out = strip_for_speech(text)
        assert "重要" in out and "链接" in out
        assert "*" not in out and "[" not in out and "`" not in out

    def test_code_fence_replaced(self) -> None:
        out = strip_for_speech("看这个```python\nprint(1)\n```就好")
        assert "print" not in out and "代码略" in out

    def test_narration_stripped(self) -> None:
        out = strip_for_speech("你好*微笑*（轻声）世界")
        assert "微笑" not in out and "轻声" not in out
        assert "你好" in out and "世界" in out

    def test_cjk_space_normalized(self) -> None:
        assert strip_for_speech("你 好 吗") == "你好吗"

    def test_emoji_removed(self) -> None:
        out = strip_for_speech("好的😊没问题👌")
        assert "😊" not in out and "👌" not in out

    def test_symbol_only_lines_dropped(self) -> None:
        assert strip_for_speech("---\n***") == ""


class TestSentenceSplitter:
    def test_basic_cjk_sentences(self) -> None:
        sp = SentenceSplitter()
        assert sp.feed("你好呀。世界呀！") == ["你好呀。", "世界呀！"]
        assert sp.flush() == []

    def test_short_sentences_merge_into_previous(self) -> None:
        """短句（<4 字）并入前句合成一次调用（听感停顿归并，内容不丢）。"""
        sp = SentenceSplitter()
        out = sp.feed("你好。世界！")
        assert out == ["你好。世界！"]

    def test_partial_buffer_kept(self) -> None:
        sp = SentenceSplitter()
        assert sp.feed("你") == []
        assert sp.feed("好。") == ["你好。"]

    def test_abbreviation_not_split(self) -> None:
        sp = SentenceSplitter()
        out = sp.feed("Version 1.5 is out. Done.")
        assert out == ["Version 1.5 is out.", "Done."]

    def test_decimal_not_split(self) -> None:
        sp = SentenceSplitter()
        assert sp.feed("价格是 3.14 元") == []

    def test_soft_break_on_long_sentence(self) -> None:
        sp = SentenceSplitter()
        long_text = "一" * 100 + "，" + "二" * 100
        out = sp.feed(long_text)
        assert out and out[0].endswith("，")

    def test_first_sentence_soft_cut_before_full_stop(self) -> None:
        """首句在窗口内软切（不等句末标点）——开声延迟压到首个分句。"""
        sp = SentenceSplitter()
        assert sp.feed("嗯，我看一下这个问题") == []
        assert sp.feed("，然后") == []
        out = sp.feed("回复你一下嘛")
        assert out == ["嗯，我看一下这个问题，"]
        # 首句已产出 → 后续回到常规规则（等句末标点）
        assert sp.feed("好。") == ["然后回复你一下嘛好。"]

    def test_first_sentence_without_soft_break_waits(self) -> None:
        """窗口内无软切点不硬切：短无标点串整段保持，等句末或常规超长规则。"""
        sp = SentenceSplitter()
        assert sp.feed("一" * 50) == []
        assert sp.flush() == ["一" * 50]

    def test_flush_takes_remainder(self) -> None:
        sp = SentenceSplitter()
        sp.feed("没有标点的尾巴")
        assert sp.flush() == ["没有标点的尾巴"]

    def test_short_tail_merged(self) -> None:
        sp = SentenceSplitter()
        out = sp.feed("今天天气很好。嗯。")
        assert out == ["今天天气很好。嗯。"]


class FakeProvider:
    def __init__(self, name: str, priority: int, *,
                 available: bool = True, fail_first: bool = False,
                 fail_mid: bool = False, rate: int = 24000):
        self.name = name
        self.priority = priority
        self._available = available
        self._fail_first = fail_first
        self._fail_mid = fail_mid
        self._rate = rate
        self.calls = 0

    async def check_available(self) -> bool:
        return self._available

    def stream_synthesize(self, text: str, *, voice: str = "", sample_rate: int = 24000):
        self.calls += 1

        async def _chunks():
            if self._fail_first:
                raise RuntimeError("首块即失败")
            yield b"\x00\x01" * 100
            if self._fail_mid:
                raise RuntimeError("中途失败")
            yield b"\x02\x03" * 100

        return TtsStream(_chunks(), self._rate)


@pytest.fixture(autouse=True)
def clean_tts_registry():
    saved = get_tts_registry().list()
    get_tts_registry().reset()
    yield
    get_tts_registry().reset()
    for p in saved:
        get_tts_registry().register(p)


class TestProviderFailover:
    @pytest.mark.parametrize("switch", [False, True])
    async def test_model_selection_uses_account_protocol_and_actual_wav_rate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: bool,
    ) -> None:
        from agent.llm import LLMManager, MediaClient
        from agent.tts.builtin import ModelTtsProvider

        manager = LLMManager(str(tmp_path / "models.json"))
        manager.add_provider("account", base_url="https://gateway.example/v1", api_key="test-key",
                             media_protocol="dashscope")
        manager.add_model("account", "first", model="remote-a", model_types=["tts"])
        manager.add_model("account", "second", model="remote-b", model_types=["tts"])
        monkeypatch.setattr("agent.llm.get_llm_manager", lambda: manager)
        ConfigManager.set("model_fallback_tts", switch)
        get_tts_registry().register(FakeProvider("installed-component", 10))
        get_tts_registry().register(ModelTtsProvider())

        audio = io.BytesIO()
        with wave.open(audio, "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", ""))
            wav.writeframes(b"\x34\x12" * 2401)
        requests: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.host == "cdn.example":
                assert "authorization" not in request.headers
                requests.append("download")
                return httpx.Response(200, content=audio.getvalue())
            assert request.url.host == "gateway.example" and request.url.path.endswith("/SpeechSynthesizer")
            assert request.headers["authorization"] == "Bearer test-key"
            payload = json.loads(request.content)
            requests.append(payload["model"])
            assert payload["input"]["voice"] == "voice-id" and payload["input"]["format"] == "wav"
            if payload["model"] == "remote-a":
                return httpx.Response(400, json={"message": "voice unavailable"})
            return httpx.Response(200, json={"output": {"audio": {"url": "https://cdn.example/clip"}}})

        transport = httpx.MockTransport(respond)
        monkeypatch.setattr(MediaClient, "_http_client", lambda self, timeout=None: httpx.AsyncClient(transport=transport))
        stream = await synthesize_sentence("hello", voice="voice-id", sample_rate=16000)
        if switch:
            assert stream is not None and stream.sample_rate == 16000
            async with aclosing(stream):
                # 2401 个 24k 样本覆盖 1601 个 16k 输出点，最后一个点须在流结束时补齐。
                assert b"".join([c async for c in stream.chunks]) == b"\x34\x12" * 1601
            assert requests == ["remote-a", "remote-b", "download"]
        else:
            assert stream is None and requests == ["remote-a"]

    async def test_edge_availability_requires_configured_decoder(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent.tts.builtin import EdgeTtsProvider

        monkeypatch.setattr("agent.tts.builtin.ffmpeg_bin", lambda: str(tmp_path / "missing-decoder"))
        assert not await EdgeTtsProvider().check_available()

    async def test_first_chunk_failure_obeys_tts_policy(self) -> None:
        bad = FakeProvider("bad", 10, fail_first=True)
        good = FakeProvider("good", 20)
        get_tts_registry().register(bad)
        get_tts_registry().register(good)
        assert await synthesize_sentence("你好") is None
        assert bad.calls == 1 and good.calls == 0
        ConfigManager.set("model_fallback_tts", True)
        stream = await synthesize_sentence("你好")
        assert stream is not None
        chunks = [c async for c in stream.chunks]
        assert len(chunks) == 2
        assert good.calls == 1

    async def test_all_providers_fail_returns_none(self) -> None:
        get_tts_registry().register(FakeProvider("bad", 10, fail_first=True))
        assert await synthesize_sentence("你好") is None

    async def test_unavailable_provider_skipped(self) -> None:
        down = FakeProvider("down", 10, available=False)
        up = FakeProvider("up", 20)
        get_tts_registry().register(down)
        get_tts_registry().register(up)
        stream = await synthesize_sentence("你好")
        assert stream is not None and up.calls == 1


class TestPipeline:
    async def test_sentence_markers_follow_audio_order_and_exclude_silent_text(self) -> None:
        get_tts_registry().register(FakeProvider("p", 10))
        pipe = TtsPipeline()
        pipe.feed("第一句。*旁白*第二句！")
        pipe.finish()
        markers = [text async for _, _, text in pipe.stream_with_text()]
        assert markers == ["第一句。", "", "第二句！", ""]

    async def test_feed_finish_stream_order(self) -> None:
        get_tts_registry().register(FakeProvider("p", 10))
        pipe = TtsPipeline()
        pipe.feed("第一句。第二句！")
        pipe.feed("第三句。")
        pipe.finish()
        chunks = [c async for c in pipe.stream()]
        # 3 句 × 每句 2 块（fake 产两块）
        assert len(chunks) == 6
        assert all(rate == 24000 for rate, _ in chunks)

    async def test_narration_filtered_before_synth(self) -> None:
        provider = FakeProvider("p", 10)
        get_tts_registry().register(provider)
        seen: list[str] = []
        original = provider.stream_synthesize

        def spy(text: str, *, voice: str = "", sample_rate: int = 24000):
            seen.append(text)
            return original(text, voice=voice, sample_rate=sample_rate)

        provider.stream_synthesize = spy  # type: ignore[method-assign]
        pipe = TtsPipeline()
        pipe.feed("你好*微笑*世界。")
        pipe.finish()
        _ = [c async for c in pipe.stream()]
        assert seen == ["你好世界。"]

    async def test_cancel_stops_stream(self) -> None:
        get_tts_registry().register(FakeProvider("p", 10))
        pipe = TtsPipeline()
        pipe.feed("一。二。三。四。五。")
        pipe.finish()
        pipe.cancel()
        chunks = [c async for c in pipe.stream()]
        assert chunks == []

    async def test_slow_consumer_bounds_prefetch_and_closes_prepared_streams(self) -> None:
        started: list[str] = []
        closed: list[str] = []
        window_full = asyncio.Event()
        overflow = asyncio.Event()

        class TrackedProvider(FakeProvider):
            def stream_synthesize(self, text: str, *, voice: str = "", sample_rate: int = 24000) -> TtsStream:
                async def chunks() -> AsyncGenerator[bytes, None]:
                    started.append(text)
                    if len(started) == 3:
                        window_full.set()
                    if len(started) > 3:
                        overflow.set()
                    try:
                        yield b"first"
                        yield b"last"
                    finally:
                        closed.append(text)

                return TtsStream(chunks(), sample_rate)

        ConfigManager.set("tts_prefetch_sentences", 2)
        get_tts_registry().register(TrackedProvider("track", 10))
        pipe = TtsPipeline()
        pipe.feed("第一句话。第二句话。第三句话。第四句话。第五句话。")
        pipe.finish()
        async with aclosing(pipe.stream()) as audio:
            assert await anext(audio) == (24000, b"first")
            await asyncio.wait_for(window_full.wait(), 2)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(overflow.wait(), 0.15)
            pipe.cancel()
        assert len(started) == 3 and sorted(closed) == sorted(started)

    async def test_interrupted_audio_plays_each_sentence_once(self) -> None:
        provider = FakeProvider("p", 10, fail_mid=True)
        get_tts_registry().register(provider)
        pipe = TtsPipeline()
        pipe.feed("第一句话。第二句话。")
        pipe.finish()
        chunks = [chunk async for _, chunk in pipe.stream()]
        assert chunks == [b"\x00\x01" * 100] * 2
        assert provider.calls == 2
        assert pipe.incomplete

    async def test_failed_sentence_skipped_others_continue(self) -> None:
        get_tts_registry().register(FakeProvider("p", 10, fail_first=True))
        pipe = TtsPipeline()
        pipe.feed("会失败的句子。")
        pipe.finish()
        chunks = [c async for c in pipe.stream()]
        assert chunks == []
