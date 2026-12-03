"""realtime 测试共享假件：ASR/TTS 提供者桩、应用桩、录制 sink。"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from typing import TYPE_CHECKING

from agent.audio.streaming import AsrEvent
from agent.realtime.session import RealtimeSink
from agent.tts.providers import TtsStream
from agent.voice.session import VoiceDelivery

if TYPE_CHECKING:
    from agent.realtime.engine import RealtimeEngine

RATE = 16000
_DEFAULT_TRANSCRIPT = "你好世界"


def pcm_silence(ms: int) -> bytes:
    return b"\x00\x00" * int(RATE * ms / 1000)


def pcm_tone(ms: int, amp: int = 8000) -> bytes:
    n = int(RATE * ms / 1000)
    frames = bytearray()
    for i in range(n):
        v = int(amp * math.sin(2 * math.pi * 440 * i / RATE))
        frames += v.to_bytes(2, "little", signed=True)
    return bytes(frames)


class FakeStreamAsrSession:
    def __init__(self, text: str = _DEFAULT_TRANSCRIPT) -> None:
        self.text = text
        self.pcm = bytearray()

    async def accept_pcm(self, pcm: bytes, sample_rate: int) -> list[AsrEvent]:
        self.pcm.extend(pcm)
        return []

    async def commit(self) -> list[AsrEvent]:
        return [AsrEvent(kind="final", text=self.text, segments=[])]

    async def close(self) -> list[AsrEvent]:
        return []


class FakeStreamAsrProvider:
    name = "fake_stream"
    kind = "asr_stream"
    priority = 1

    def __init__(self, text: str = _DEFAULT_TRANSCRIPT) -> None:
        self.text = text

    async def check_available(self) -> bool:
        return True

    def open_session(self, sample_rate: int = RATE) -> FakeStreamAsrSession:
        return FakeStreamAsrSession(self.text)


class FakeTtsProvider:
    name = "fake_tts"
    priority = 1

    async def check_available(self) -> bool:
        return True

    def stream_synthesize(self, text: str, *, voice: str = "", sample_rate: int = 24000):
        async def _chunks():
            yield b"\x01\x02" * 240
        return TtsStream(_chunks(), 24000)


class FakeApp:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send_message(self, **kwargs) -> None:
        self.messages.append(kwargs)


class FakeSink:
    def __init__(self) -> None:
        self.audio: list[tuple[bytes, int]] = []
        self.events: list[tuple[str, dict]] = []

    def as_sink(self) -> RealtimeSink:
        async def _audio(pcm: bytes, rate: int) -> None:
            self.audio.append((pcm, rate))

        async def _event(name: str, payload: dict) -> None:
            self.events.append((name, payload))

        return RealtimeSink(send_audio=_audio, send_event=_event)


def make_delivery() -> VoiceDelivery:
    return VoiceDelivery(user_id="u1", user_name="用户", session_id="", adapter_key="webui")


async def wait_for(cond: Callable[[], bool], timeout: float = 3.0) -> None:
    async def _poll() -> None:
        while not cond():
            await asyncio.sleep(0.02)
    await asyncio.wait_for(_poll(), timeout)


async def speak_one_turn(engine: RealtimeEngine, conn: str = "c1") -> None:
    """向能量端点检测器送入底噪、语音和收束静音。"""
    silence, tone = pcm_silence(20), pcm_tone(20)
    for frame, count in ((silence, 50), (tone, 50), (silence, 60)):
        for _ in range(count):
            await engine.accept_pcm(conn, frame)
