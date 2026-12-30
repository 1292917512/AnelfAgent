"""单轮实时转写。帧泵只追加一次 PCM，流式提供者按游标读取，整段兜底复用同一份样本。

模型只收到按说话顺序合并的有效定稿。部分转写用于字幕，按键口令开启后还可预取窗口几何。
Token 影响为每轮原始转写长度，故障时不重复投递半句和整句。
缓存仅涉及新会话消息，不改稳定前缀。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from agent.audio.streaming import KIND_ASR_STREAM, AsrEvent, StreamingAsrProvider, StreamingAsrSession
from agent.realtime.desktop import STOP_ONSET_MS
from core.audio_frames import MAX_FRAME_DURATION_MS
from core.config import get_config_float, get_config_int
from core.log import log

if TYPE_CHECKING:
    from agent.realtime.desktop import VoiceDesktopTurn
    from agent.realtime.shortcuts import Command
    from core.desktop_window import WindowGeometry


class StreamingTurn:
    """一段音频的唯一消费者。收束同步封口，提供者的开启、提交、释放均在同一任务中执行。"""

    def __init__(
        self, owner: str, turn_id: int, sample_rate: int,
        partial: Callable[[str], Awaitable[None]], *, continuation: bool = False, push_to_talk: bool = False,
        desktop: VoiceDesktopTurn | None = None,
    ) -> None:
        self.owner = owner
        self.turn_id = turn_id
        self.rate = sample_rate
        self.push_to_talk = push_to_talk
        self.desktop = desktop
        self.incomplete = continuation
        self.shortcuts = False
        self.candidate: Command | None = None
        self.window: WindowGeometry | None = None
        self.sealed_at = 0.0
        self.pcm = bytearray()
        self._partial = partial
        self._ready = asyncio.Event()
        self._sealed = False
        limit = min(300.0, max(1.0, get_config_float("voice_max_utterance_s", 30.0)))
        self.max_bytes = int(sample_rate * limit) * 2
        min_ms = 0 if continuation else max(0, get_config_int("voice_min_utterance_ms", 300))
        if desktop is not None:
            min_ms = min(min_ms, STOP_ONSET_MS)
        self._min_bytes = min_ms * sample_rate // 1000 * 2
        self.task = asyncio.create_task(self._consume(), name=f"rt.asr.{owner}.{turn_id}")

    @property
    def valid(self) -> bool:
        return bool(self.pcm) and len(self.pcm) >= self._min_bytes

    def feed(self, pcm: bytes) -> None:
        if not self._sealed and pcm:
            self.pcm.extend(pcm)
            if self.valid:
                self._ready.set()

    def seal(self) -> None:
        if not self._sealed:
            self.sealed_at = time.monotonic()
        self._sealed = True
        self._ready.set()

    async def _consume(self) -> list[AsrEvent]:
        from agent.audio import get_audio_registry

        await self._ready.wait()
        if not self.valid:
            return []
        stream: StreamingAsrSession | None = None
        try:
            provider: StreamingAsrProvider | None = await get_audio_registry().resolve(KIND_ASR_STREAM)
            if provider is None:
                return []
            stream = provider.open_session(self.rate)
            return await self._transcribe(stream)
        except Exception as exc:
            # 丢失一帧后无法证明定稿完整，所有片段统一交给整段转写兜底。
            log(f"流式转写失败，改用整段音频: {type(exc).__name__}", "WARNING", tag="实时语音")
            return []
        finally:
            if stream is not None:
                try:
                    async with asyncio.timeout(1.5):
                        await stream.close()
                except Exception as exc:
                    log(f"流式转写收尾异常: {type(exc).__name__}", "DEBUG", tag="实时语音")

    async def _transcribe(self, stream: StreamingAsrSession) -> list[AsrEvent]:
        cursor = 0
        chunk_size = self.rate * MAX_FRAME_DURATION_MS // 1000 * 2
        finals: list[AsrEvent] = []
        while True:
            self._ready.clear()
            while cursor < len(self.pcm):
                # 正常实时流即到即发，积压时合并相邻小帧，避免按网络往返次数放大延迟。
                chunk = bytes(self.pcm[cursor:cursor + chunk_size])
                cursor += len(chunk)
                for event in await stream.accept_pcm(chunk, self.rate):
                    if event.kind == "final" and event.text.strip():
                        finals.append(event)
                    elif event.kind == "partial" and event.text and not self._sealed:
                        await self._partial(event.text)
            if self._sealed:
                finals.extend(e for e in await stream.commit() if e.kind == "final" and e.text.strip())
                return finals
            await self._ready.wait()
