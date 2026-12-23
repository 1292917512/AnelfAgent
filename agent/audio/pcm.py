"""PCM16 流式重采样与标准 WAV 的无损读写。"""
from __future__ import annotations

import asyncio
import os
import struct
import tempfile
import wave
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import numpy as np

from core.async_helper import finish_owned


class PcmWindow:
    """按字节限长的 PCM16 尾窗。保留输入块引用，仅在取快照时拼接。"""

    def __init__(self) -> None:
        self._chunks: deque[bytes] = deque()
        self._size = 0

    def __len__(self) -> int:
        return self._size

    def __bytes__(self) -> bytes:
        return b"".join(self._chunks)

    def clear(self) -> None:
        self._chunks.clear()
        self._size = 0

    def append(self, pcm: bytes, limit: int) -> None:
        if pcm:
            self._chunks.append(pcm)
            self._size += len(pcm)
        limit = max(0, limit)
        while self._size > limit:
            excess = self._size - limit
            head = self._chunks.popleft()
            if len(head) > excess:
                self._chunks.appendleft(head[excess:])
            self._size -= min(excess, len(head))


@asynccontextmanager
async def temporary_wav(pcm: bytes, rate: int) -> AsyncIterator[str]:
    """在线程中写临时 WAV，取消时等写入结束后再移除文件。"""
    with tempfile.TemporaryDirectory(prefix="anelf_pcm_") as tmp:
        wav = os.path.join(tmp, "audio.wav")
        await finish_owned(asyncio.create_task(asyncio.to_thread(write_wav, wav, pcm, rate)))
        yield wav


def write_wav(path: str, pcm: bytes, rate: int) -> None:
    """写入单声道有符号小端 PCM16。"""
    if len(pcm) % 2 or rate <= 0:
        raise ValueError("无效的 PCM16 数据或采样率")
    with wave.open(path, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(pcm)


def _open_pcm_wav(path: str) -> wave.Wave_read | None:
    try:
        size = os.path.getsize(path)
        source = wave.open(path, "rb")
    except (OSError, EOFError, wave.Error, struct.error):
        return None
    if (source.getcomptype() != "NONE" or source.getsampwidth() != 2 or source.getframerate() <= 0
            or not 0 < source.getnframes() * source.getnchannels() * 2 <= size):
        source.close()
        return None
    return source


def pcm_wav_info(path: str) -> dict[str, Any] | None:
    """仅读取标准 PCM16 WAV 头部，其他格式交给媒体工具探测。"""
    source = _open_pcm_wav(path)
    if source is None:
        return None
    with source:
        return {"sample_rate": source.getframerate(), "channels": source.getnchannels(), "codec_name": "pcm_s16le",
                "format_name": "wav", "duration_s": source.getnframes() / source.getframerate()}


def copy_wav_interval(path: str, start: float, end: float, dest: str) -> bool:
    """按帧边界拷贝标准 WAV 的区间，用有界内存处理长录音。"""
    source = _open_pcm_wav(path)
    if source is None:
        return False
    with source:
        if os.path.exists(dest) and os.path.samefile(path, dest):
            raise ValueError("音频切片不能覆盖原文件")
        rate = source.getframerate()
        first = max(0, round(start * rate))
        remaining = min(source.getnframes(), round(end * rate)) - first
        if remaining <= 0:
            raise ValueError("截取范围内没有音频")
        source.setpos(first)
        with wave.open(dest, "wb") as output:
            output.setparams(source.getparams())
            output.setnframes(remaining)
            while remaining:
                count = min(remaining, 32768)
                chunk = source.readframes(count)
                if len(chunk) != count * 2 * source.getnchannels():
                    raise ValueError("WAV 音频数据不完整")
                output.writeframesraw(chunk)
                remaining -= count
    return True


class PcmResampler:
    """PCM16 流式重采样器（跨块边界连续）。"""

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError("PCM 采样率必须为正数")
        self._src_rate = src_rate
        self._dst_rate = dst_rate
        # 下一输出点相对块首的分子，分母为目标采样率。
        self._phase = 0
        self._last_sample: int | None = None

    @property
    def passthrough(self) -> bool:
        return self._src_rate == self._dst_rate

    @property
    def source_rate(self) -> int:
        return self._src_rate

    def flush(self) -> bytes:
        """自然结束时用末样本补足最后一个采样间隔；打断时直接丢弃实例。"""
        if self._last_sample is None:
            return b""
        count = max(0, (self._dst_rate - self._phase + self._src_rate - 1) // self._src_rate)
        tail = self._last_sample.to_bytes(2, "little", signed=True) * count
        self._last_sample = None
        self._phase = 0
        return tail

    def feed(self, pcm: bytes) -> bytes:
        """喂入一块源率 PCM16，返回播放率 PCM16（可能为空字节）。"""
        if self.passthrough or not pcm:
            return pcm
        samples = np.frombuffer(pcm, dtype="<i2")
        if self._last_sample is not None:
            samples = np.concatenate((np.array([self._last_sample], dtype="<i2"), samples))
        self._last_sample = int(samples[-1])
        end = (len(samples) - 1) * self._dst_rate
        positions = np.arange(self._phase, end, self._src_rate, dtype=np.int64)
        self._phase += len(positions) * self._src_rate - end
        indices, fraction = np.divmod(positions, self._dst_rate)
        output = (samples[indices] * (self._dst_rate - fraction)
                  + samples[indices + 1] * fraction) / self._dst_rate
        return output.astype("<i2").tobytes()
