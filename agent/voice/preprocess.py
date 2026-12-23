"""麦克风输入预处理链 — 谱减降噪 → 自动增益 → 限幅。

逐帧流式处理（STFT 重叠相加），任意采样率可用（帧长取 32ms），
纯 numpy 实现零外部依赖；两级均可在配置中独立开关（voice_denoise /
voice_agc），全关时字节直通。

链路职责：
- 降噪（谱减）：静音帧持续学习稳态噪声谱，语音帧按超减法抑制；
  噪声谱未建立前直通（不碰可能的开头语音）；
- 自动增益（AGC）：语音帧向目标响度自适应放大（只增不减、上限限幅），
  静音帧保持增益（不放大底噪）；
- 限幅：峰值软顶防削波，快速压制慢恢复。

处理引入一个跳距（约 16ms）的成帧时延，对端点检测与 ASR 无感。
"""

from __future__ import annotations

from typing import Callable

import numpy as np

from core.config import get_config_bool

# 谱减参数
_OVER_SUBTRACT = 2.0  # 超减系数：宁可多减，残留少
_GAIN_FLOOR_DB = -12.0  # 单频点最小增益（过度压制会产生音乐噪声）
_NOISE_LEARN_ALPHA = 0.2  # 噪声谱指数滑动系数
_NOISE_WARMUP_FRAMES = 3  # 建立噪声谱所需的连续静音帧数
_NOISE_MAX_RMS = 0.05  # 初始学习绝对门：仅接受该响度以下的帧为噪声候选
_QUIET_FACTOR = 1.5  # 帧响度低于噪声地板该倍数视为静音（学习噪声）

# AGC / 限幅参数
_AGC_TARGET_RMS = 0.08
_AGC_GATE_RMS = 0.01  # 降噪关闭时的静音判据（低于不参与增益自适应）
_AGC_SILENCE_RMS = 1e-3  # 近数字静音（≈-60dBFS）：任何情况下都保持增益
_AGC_MAX_GAIN = 8.0  # 最大增益（+18dB）
_AGC_RECOVERY_S = 0.45  # 跨音节保持强音的响度包络，避免把短促气声拉满
_AGC_RISE_S = 0.24
_AGC_FALL_S = 0.032
_AGC_PEAK = 0.7
_LIMIT_CEILING = 0.98
_LIMIT_RELEASE_TAU = 0.1


class _StftStream:
    """流式 STFT 重叠相加：帧定界、逐帧回调、按跳距吐出定帧样本。

    窗为 sqrt-Hann、50% 重叠（合成满足恒定和）；每处理完一帧，其
    首 hop 个样本的全部贡献已齐备，即可定帧输出。
    """

    def __init__(self, sample_rate: int) -> None:
        self.frame_size = int(round(sample_rate * 0.032 / 2)) * 2  # 32ms，偶数
        self.hop = self.frame_size // 2
        self._window = np.sqrt(
            0.5 - 0.5 * np.cos(2 * np.pi * np.arange(self.frame_size) / self.frame_size))
        self.reset()

    def reset(self) -> None:
        self._buf = np.empty(0, dtype=np.float32)
        self._acc = np.empty(0, dtype=np.float32)
        self._prefix = 0

    def flush(self, process_frame: Callable[[np.ndarray], np.ndarray]) -> np.ndarray:
        """补足最后一帧的重叠贡献，输出长度严格等于未送出的原始样本数。"""
        remaining = self._buf.size - self._prefix
        if remaining == 0:
            return np.empty(0, dtype=np.float32)
        out = self.feed(np.zeros(self.frame_size, dtype=np.float32), process_frame)
        self.reset()
        return out[:remaining]

    def feed(
        self, samples: np.ndarray, process_frame: Callable[[np.ndarray], np.ndarray],
    ) -> np.ndarray:
        """首帧左补半窗，按跳距累计，输出不含任何补齐样本。"""
        if not self._buf.size:
            self._prefix = self.hop
            self._buf = np.zeros(self.hop, dtype=np.float32)
            self._acc = np.zeros(self.hop, dtype=np.float32)
        self._buf = np.concatenate((self._buf, samples))
        self._acc = np.concatenate((self._acc, np.zeros(len(samples), dtype=np.float32)))
        consumed = 0
        while consumed + self.frame_size <= self._buf.size:
            window = slice(consumed, consumed + self.frame_size)
            processed = process_frame(self._buf[window] * self._window)
            if np.iscomplexobj(processed):
                processed = np.fft.irfft(processed, n=self.frame_size)
            self._acc[window] += processed * self._window
            consumed += self.hop
        out = self._acc[self._prefix:consumed]
        self._prefix = max(0, self._prefix - consumed)
        self._buf = self._buf[consumed:]
        self._acc = self._acc[consumed:]
        return out


class SpectralDenoiser:
    """稳态噪声谱减：静音帧学噪声谱，语音帧超减抑制。"""

    def __init__(self, frame_size: int) -> None:
        self._frame_size = frame_size
        self._noise_power: np.ndarray | None = None
        self._noise_rms = 0.0
        self._learned = 0

    def reset(self) -> None:
        self._noise_power = None
        self._noise_rms = 0.0
        self._learned = 0

    def ready(self) -> bool:
        """噪声谱是否已建立（可执行抑制）。"""
        return self._noise_power is not None and self._learned >= _NOISE_WARMUP_FRAMES

    def process(self, windowed: np.ndarray, rms: float | None = None) -> np.ndarray:
        """加窗帧 → 频域帧（噪声谱未建立时原样返回时域帧）。"""
        if rms is None:
            rms = float(np.sqrt(np.mean(windowed ** 2) + 1e-12))
        if self.ready():
            learn = rms < self._noise_rms * _QUIET_FACTOR
        else:
            # 建立期：绝对电平门 + 与已见噪声同量级（宽界），防语音开头被学成噪声
            learn = rms < _NOISE_MAX_RMS and (
                self._noise_power is None or rms < self._noise_rms * 8.0)
        if not learn and self.ready() and self._noise_rms < 1.0 / 32768:
            # 数字静音的估计值不足一个 PCM16 量化级，频谱减法无有效信号可减。
            return windowed
        spectrum = np.fft.rfft(windowed)
        power = np.abs(spectrum) ** 2
        if learn:
            a = _NOISE_LEARN_ALPHA
            if self._noise_power is None:
                self._noise_power = power.copy()
                self._noise_rms = rms
            else:
                self._noise_power = (1 - a) * self._noise_power + a * power
                self._noise_rms = (1 - a) * self._noise_rms + a * rms
            self._learned += 1
        elif not self.ready():
            # 建立期被响帧打断：半成品估计大概率混入语音，弃之重来
            self._noise_power = None
            self._noise_rms = 0.0
            self._learned = 0
        noise = self._noise_power
        if noise is None or not self.ready():
            return windowed  # 噪声谱未建立，直通
        gain = 1.0 - _OVER_SUBTRACT * noise / (power + 1e-12)
        gain = np.maximum(gain, 10 ** (_GAIN_FLOOR_DB / 20))
        return spectrum * gain

    def is_quiet(self, rms: float) -> bool:
        """帧响度是否属于稳态噪声（未建立期视为静音，AGC 据此保持增益）。"""
        if not self.ready():
            return True
        return 0.0 < rms < self._noise_rms * _QUIET_FACTOR


class GainController:
    """自动增益：语音帧向目标响度自适应（只放大不衰减，静音帧保持）。"""

    def __init__(self, sample_rate: int, step_samples: int) -> None:
        duration = step_samples / sample_rate
        self._decay = float(np.exp(-duration / _AGC_RECOVERY_S))
        self._rise = 1.0 - float(np.exp(-duration / _AGC_RISE_S))
        self._fall = 1.0 - float(np.exp(-duration / _AGC_FALL_S))
        self.reset()

    def reset(self) -> None:
        self._gain = 1.0
        self._level = self._peak = 0.0

    def process(self, frame: np.ndarray, quiet: bool) -> np.ndarray:
        rms = float(np.sqrt(np.mean(frame ** 2) + 1e-12))
        self._level = max(rms, self._level * self._decay)
        self._peak = max(float(np.max(np.abs(frame))), self._peak * self._decay)
        if not quiet and rms >= _AGC_SILENCE_RMS:
            desired = max(1.0, min(
                _AGC_TARGET_RMS / self._level, _AGC_PEAK / max(self._peak, 1e-6), _AGC_MAX_GAIN))
            alpha = self._rise if desired > self._gain else self._fall
            self._gain += alpha * (desired - self._gain)
        return frame * self._gain


class Limiter:
    """峰值限幅：超顶即压（瞬时攻击），慢恢复。"""

    def __init__(self, sample_rate: int) -> None:
        self._sample_rate = sample_rate
        self._gain = 1.0

    def reset(self) -> None:
        self._gain = 1.0

    def process(self, samples: np.ndarray) -> np.ndarray:
        if samples.size:
            peak = float(np.max(np.abs(samples)))
            alpha = 1.0 - np.exp(-samples.size / (_LIMIT_RELEASE_TAU * self._sample_rate))
            recovered = self._gain + alpha * (1.0 - self._gain)
            self._gain = min(recovered, _LIMIT_CEILING / max(peak, 1e-6))
        return samples * self._gain


class PcmPreprocessor:
    """PCM16 帧级预处理入口：降噪 → AGC → 限幅（全关字节直通）。

    输出可能为空（内部缓冲未凑满一帧）；调用方按返回字节数计时。
    """

    def __init__(self, sample_rate: int) -> None:
        self._sample_rate = sample_rate
        self._denoise_on = get_config_bool("voice_denoise", True)
        self._agc_on = get_config_bool("voice_agc", True)
        self._limiter = Limiter(sample_rate)
        self._stft = _StftStream(sample_rate)
        self._denoise = SpectralDenoiser(self._stft.frame_size)
        self._gain = GainController(sample_rate, self._stft.hop)
        self._passthrough = not (self._denoise_on or self._agc_on)

    def reset(self) -> None:
        self._denoise.reset()
        self._gain.reset()
        self._limiter.reset()
        self._stft.reset()

    def feed(self, pcm: bytes) -> bytes:
        if self._passthrough or len(pcm) < 2:
            return pcm
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        return self._encode(self._stft.feed(samples, self._process_frame))

    def flush(self) -> bytes:
        """收尾冲刷未输出的真实音频样本。"""
        if self._passthrough:
            return b""
        return self._encode(self._stft.flush(self._process_frame))

    def _encode(self, out: np.ndarray) -> bytes:
        # 限幅按固定跳距运行，相同输入的音量不随上行分包粒度变化。
        hop = self._stft.hop
        for i in range(0, len(out), hop):
            out[i:i + hop] = self._limiter.process(out[i:i + hop])
        return np.rint(out * 32768.0).astype("<i2").tobytes()

    def _process_frame(self, windowed: np.ndarray) -> np.ndarray:
        raw_rms = float(np.sqrt(np.mean(windowed ** 2) + 1e-12))
        processed = self._denoise.process(windowed, raw_rms) if self._denoise_on else windowed
        if np.iscomplexobj(processed):
            processed = np.fft.irfft(processed, n=len(windowed))
        time_frame = processed.astype(np.float32)
        if self._agc_on:
            # 静音判据取降噪器的噪声地板（未建立期视为静音，不放大底噪）
            quiet = (
                self._denoise.is_quiet(raw_rms) if self._denoise_on
                else raw_rms < _AGC_GATE_RMS
            )
            time_frame = self._gain.process(time_frame, quiet)
        return time_frame


def create_preprocessor(sample_rate: int) -> PcmPreprocessor:
    """按配置构建预处理链（voice_denoise / voice_agc，全关直通零开销）。"""
    return PcmPreprocessor(sample_rate)
