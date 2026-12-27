"""单会话播放队列与客户端播完回执。音频按时长分块，打断和收束优先于数据帧。"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from uuid import uuid4

from agent.audio.pcm import PcmResampler as PcmResampler
from agent.realtime.arbiter import Utterance
from core.audio_frames import MAX_FRAME_DURATION_MS


@dataclass(slots=True)
class PlaybackReceipt:
    """一次收束只对应一个连接上的一段声音，回执须匹配编号和实际播放样本数。"""

    turn_id: int
    samples: int
    key: str = field(default_factory=lambda: uuid4().hex)
    result: asyncio.Future[bool] = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    def receive(self, turn_id: int, key: str, samples: int) -> bool:
        if self.result.done() or key != self.key or turn_id != self.turn_id:
            return False
        self.result.set_result(self.samples == samples)
        return True


@dataclass(slots=True)
class PlaybackFrame:
    """一帧音频或收束标记，保留归属单元以跟踪缺帧和确认。"""

    pcm: bytes
    sample_rate: int
    turn_id: int = 0
    final: bool = False
    unit: Utterance | None = None
    sentence: str = field(default="", repr=False)


class PlaybackQueue:
    """单写端有界队列。合成端可等待空位，实时通道满时先舍弃旧音频。"""

    _MAX_FRAMES = 100  # 100 × 120 ms

    def __init__(self) -> None:
        self._queue: deque[PlaybackFrame | None] = deque()
        self._ready = asyncio.Event()
        self._space = asyncio.Event()
        self._generation = 0
        self._pending_finals = 0

    async def write(self, pcm: bytes, rate: int, unit: Utterance, *, sentence: str = "") -> None:
        """TTS 大块拆帧。队列满时给下行写任务让出执行权，避免挤掉同一段的前半句。"""
        step = rate * MAX_FRAME_DURATION_MS // 1000 * 2
        if step <= 0 or len(pcm) % 2:
            raise ValueError("无效的 TTS 音频格式")
        generation = self._generation
        for start in range(0, len(pcm), step):
            while len(self._queue) >= self._MAX_FRAMES:
                self._space.clear()
                await self._space.wait()
            if generation != self._generation or unit.superseded:
                return
            self.push(PlaybackFrame(pcm[start:start + step], rate, unit.turn_id, unit=unit, sentence=sentence))
            sentence = ""

    def push(self, frame: PlaybackFrame) -> None:
        """即时帧不阻塞。收束密集时保留打断信号，按实际出入队维护收束计数。"""
        if len(self._queue) >= self._MAX_FRAMES:
            for i, old in enumerate(self._queue):
                if old is not None and not old.final:
                    if old.unit is not None:
                        old.unit.incomplete = True
                    del self._queue[i]
                    break
            else:
                if not frame.final:
                    if frame.unit is not None:
                        frame.unit.incomplete = True
                    return
                # 队列仅剩收束事件（至多一个打断，始终在队首）。
                del self._queue[1 if self._queue[0] is None else 0]
                self._pending_finals -= 1
        self._pending_finals += int(frame.final)
        self._queue.append(frame)
        self._ready.set()

    def finish(self, turn_id: int, unit: Utterance | None = None) -> None:
        self.push(PlaybackFrame(b"", 0, turn_id, final=True, unit=unit))

    def clear(self) -> None:
        """中止当前播放并让下行写任务发出 interrupted 收束。"""
        self.drop_pending()
        self._generation += 1
        self._queue.append(None)
        self._ready.set()

    def drop_pending(self) -> None:
        self._queue.clear()
        self._pending_finals = 0
        self._space.set()

    async def read(self) -> PlaybackFrame | None:
        while not self._queue:
            self._ready.clear()
            await self._ready.wait()
        frame = self._queue.popleft()
        if frame is not None and frame.final:
            self._pending_finals -= 1
        self._space.set()
        return frame

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def pending_finals(self) -> int:
        return self._pending_finals

    @property
    def empty(self) -> bool:
        return not self._queue
