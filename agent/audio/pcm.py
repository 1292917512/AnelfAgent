"""PCM16 流式重采样，共用于实时输入、语音合成和播放。"""
from __future__ import annotations

import numpy as np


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

    def feed(self, pcm: bytes) -> bytes:
        """喂入一块源率 PCM16，返回播放率 PCM16（可能为空字节）。"""
        if self.passthrough or not pcm:
            return pcm
        samples = np.frombuffer(pcm, dtype="<i2")
        if self._last_sample is not None:
            samples = np.concatenate(([self._last_sample], samples))
        self._last_sample = int(samples[-1])
        end = (len(samples) - 1) * self._dst_rate
        positions = np.arange(self._phase, end, self._src_rate, dtype=np.int64)
        self._phase += len(positions) * self._src_rate - end
        indices, fraction = np.divmod(positions, self._dst_rate)
        output = (samples[indices] * (self._dst_rate - fraction)
                  + samples[indices + 1] * fraction) / self._dst_rate
        return output.astype("<i2").tobytes()
