"""百炼原生语音合成的请求参数、短时签名地址和内联音频解析。

模型看到指定的文本、模型、音色和合成选项。
Token 用量由语音端点计量。
缓存独立于聊天上下文前缀。
"""
from __future__ import annotations

import base64
import binascii
import math
from typing import Any, Dict
from urllib.parse import urlparse

from agent.llm.adapter_base import AdapterRequest, host_root
from agent.llm.speech import SpeechAdapter, SpeechParams


class DashScopeSpeechAdapter(SpeechAdapter):
    """DashScope/Token Plan 原生 TTS：提交 JSON 后下载 ``output.audio.url``。

    Token Plan 的聊天兼容地址只用于模型归属与鉴权；语音请求始终从主机根路径
    拼接原生 ``SpeechSynthesizer`` 端点。下载地址是短时有效的签名 URL，必须在
    收到响应后立即由 MediaClient 下载为字节，避免把临时地址泄漏到上层。
    """

    name = "dashscope"
    _PATH = "/api/v1/services/audio/tts/SpeechSynthesizer"
    _DEFAULT_VOICE = "longanhuan_v3.6"
    _FORMATS = frozenset({"mp3", "pcm", "wav", "opus"})
    _SAMPLE_RATES = frozenset({8000, 12000, 16000, 22050, 24000, 44100, 48000})
    _OPTION_FIELDS = frozenset({
        "sample_rate", "rate", "volume", "pitch", "language_hints", "instruction",
        "enable_ssml", "word_timestamp_enabled", "seed", "enable_aigc_tag",
        "aigc_propagator", "aigc_propagate_id", "hot_fix", "enable_markdown_filter",
    })

    @staticmethod
    def _number(value: Any, field_name: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"DashScope TTS 参数 {field_name} 必须是数值")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"DashScope TTS 参数 {field_name} 必须是有限数值")
        return number

    @classmethod
    def _validate_options(cls, options: Dict[str, Any]) -> None:
        unknown = sorted(set(options) - cls._OPTION_FIELDS)
        if unknown:
            raise ValueError(f"DashScope TTS extra_body 包含不支持字段: {unknown}")
        sample_rate = options.get("sample_rate")
        if sample_rate is not None and (
            isinstance(sample_rate, bool)
            or not isinstance(sample_rate, int)
            or sample_rate not in cls._SAMPLE_RATES
        ):
            raise ValueError(
                f"DashScope TTS 参数 sample_rate 必须是支持的采样率: {sorted(cls._SAMPLE_RATES)}"
            )
        for field_name, minimum, maximum in (
            ("rate", 0.5, 2.0),
            ("pitch", 0.5, 2.0),
            ("volume", 0.0, 100.0),
        ):
            if field_name in options:
                value = cls._number(options[field_name], field_name)
                if not minimum <= value <= maximum:
                    raise ValueError(
                        f"DashScope TTS 参数 {field_name} 必须在 {minimum}~{maximum} 之间"
                    )

    @staticmethod
    def _audio(result: Dict[str, Any]) -> Dict[str, Any]:
        output = result.get("output")
        audio = output.get("audio") if isinstance(output, dict) else None
        if not isinstance(audio, dict):
            raise ValueError(f"DashScope TTS 响应中缺少 output.audio: {result}")
        return audio

    def build_tts_request(self, base_url: str, params: SpeechParams) -> AdapterRequest:
        text = params.text.strip()
        if not text:
            raise ValueError("DashScope TTS 文本不能为空")
        response_format = (params.response_format or "mp3").lower()
        if response_format not in self._FORMATS:
            raise ValueError(f"DashScope TTS 不支持音频格式: {response_format}")
        if params.references:
            raise ValueError("DashScope TTS 不支持声音克隆 references，请改用支持该能力的协议")
        if params.emotion or params.language_boost:
            raise ValueError("DashScope TTS 不支持 emotion/language_boost，请移除协议专属参数")
        if params.pitch not in (None, 0):
            raise ValueError("DashScope TTS 的 pitch 需通过 extra_body 使用 0.5~2.0 的比例值")

        input_payload: Dict[str, Any] = {
            "text": text,
            "voice": params.voice or self._DEFAULT_VOICE,
            "format": response_format,
        }
        options = dict(params.extra_body)
        self._validate_options(options)
        if params.speed is not None:
            speed = self._number(params.speed, "speed")
            if not 0.5 <= speed <= 2.0:
                raise ValueError("DashScope TTS 参数 speed 必须在 0.5~2.0 之间")
            if "rate" in options:
                raise ValueError("DashScope TTS 的 speed 与 extra_body.rate 不能同时设置")
            input_payload["rate"] = speed
        if params.vol is not None:
            volume = self._number(params.vol, "vol")
            if not 0.0 <= volume <= 100.0:
                raise ValueError("DashScope TTS 参数 vol 必须在 0~100 之间")
            if "volume" in options:
                raise ValueError("DashScope TTS 的 vol 与 extra_body.volume 不能同时设置")
            input_payload["volume"] = volume
        input_payload.update(options)
        return AdapterRequest(
            url=f"{host_root(base_url)}{self._PATH}",
            payload={"model": params.model, "input": input_payload},
        )

    def extract_audio_url(self, result: Dict[str, Any]) -> str:
        url = self._audio(result).get("url")
        if not isinstance(url, str) or not url.strip():
            return ""
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("DashScope TTS 返回了无效的音频下载地址")
        return url

    def extract_audio(self, result: Dict[str, Any]) -> bytes:
        data = self._audio(result).get("data")
        if isinstance(data, bytes):
            return data
        if not isinstance(data, str) or not data.strip():
            raise ValueError(f"DashScope TTS 响应中既无音频地址也无内联音频: {result}")
        encoded = data.split(",", 1)[1] if data.startswith("data:") and "," in data else data
        encoded = "".join(encoded.split())
        encoded += "=" * (-len(encoded) % 4)
        try:
            return base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("DashScope TTS 内联音频不是有效的 base64 数据") from exc
