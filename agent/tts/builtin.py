"""内置朗读提供者复用模型的语音适配器；edge-tts 提供独立的流式语音。

模型看到选中端点对应的文本、音色和输出格式。
Token 用量按原语音合成请求计量；每句使用一次合成请求。
缓存与主对话前缀独立。
"""

from __future__ import annotations

import shutil
from contextlib import aclosing
from typing import TYPE_CHECKING, AsyncGenerator, AsyncIterator

from agent.audio.ffmpeg import ffmpeg_bin
from agent.audio.pcm import PcmResampler
from agent.tts.decode import decode_stream_to_pcm16
from agent.tts.providers import TtsStream, get_tts_registry
from agent.tts.voice import resolve_voice
from core.log import log

if TYPE_CHECKING:
    from agent.llm.config import LLMClientConfig

_LOG_TAG = "语音合成"


class ModelTtsProvider:
    """按模型优先级选择配置，播放其协议返回的 PCM；openai 保留为已有提供者配置 ID。"""

    name = "openai"
    priority = 0

    async def check_available(self) -> bool:
        from agent.llm import ModelType, get_llm_manager
        return get_llm_manager().get_by_type(ModelType.TTS) is not None

    def stream_synthesize(
        self, text: str, *, voice: str = "", sample_rate: int = 24000,
    ) -> TtsStream:
        return TtsStream(self._stream(text, voice=voice, sample_rate=sample_rate),
                         sample_rate)

    async def _stream(
        self, text: str, *, voice: str, sample_rate: int,
    ) -> AsyncIterator[bytes]:
        from agent.llm import ModelType, get_llm_manager
        from agent.llm.fallback import fallback_enabled

        models = get_llm_manager().get_all_by_type(ModelType.TTS)
        if not fallback_enabled(ModelType.TTS):
            models = models[:1]
        selected_voice = resolve_voice(voice, "")
        for index, client in enumerate(models):
            emitted = False
            try:
                async with aclosing(self._render(client.config, text, selected_voice, sample_rate)) as audio:
                    async for chunk in audio:
                        emitted = True
                        yield chunk
                if emitted:
                    return
                raise ValueError("语音模型返回了空音频")
            except Exception as exc:
                if emitted or index == len(models) - 1:
                    raise
                log(f"TTS 模型 {client.config.name} 首块失败: {exc}", "DEBUG", tag=_LOG_TAG)
        raise RuntimeError("未配置可用的语音合成模型")

    @staticmethod
    async def _render(
        config: LLMClientConfig, text: str, voice: str, sample_rate: int,
    ) -> AsyncGenerator[bytes, None]:
        from agent.llm import MediaClient

        media = MediaClient.from_config(config)
        resampler = None
        async with aclosing(media.stream_speech_pcm(
            text, model=config.model or config.name, voice=voice,
        )) as chunks:
            async for rate, block in chunks:
                if resampler is not None and resampler.source_rate != rate:
                    if tail := resampler.flush():
                        yield tail
                    resampler = None
                if resampler is None:
                    resampler = PcmResampler(rate, sample_rate)
                pcm = resampler.feed(block)
                if pcm:
                    yield pcm
        if resampler is not None and (tail := resampler.flush()):
            yield tail


OpenAiTtsProvider = ModelTtsProvider


class EdgeTtsProvider:
    """edge-tts 流式 TTS（MP3 流经 ffmpeg 管道解码为 PCM16）。"""

    name = "edge_tts"
    priority = 30

    async def check_available(self) -> bool:
        try:
            import edge_tts  # noqa: F401
            return shutil.which(ffmpeg_bin()) is not None
        except ImportError:
            return False

    def stream_synthesize(
        self, text: str, *, voice: str = "", sample_rate: int = 24000,
    ) -> TtsStream:
        return TtsStream(self._stream(text, voice=voice, sample_rate=sample_rate),
                         sample_rate)

    async def _stream(
        self, text: str, *, voice: str, sample_rate: int,
    ) -> AsyncIterator[bytes]:
        voice_name = resolve_voice(voice, "zh-CN-XiaoxiaoNeural")

        async def _mp3() -> AsyncGenerator[bytes, None]:
            import edge_tts
            communicate = edge_tts.Communicate(text, voice_name)
            async with aclosing(communicate.stream()) as packets:
                async for chunk in packets:
                    if chunk.get("type") == "audio":
                        yield chunk["data"]

        async with aclosing(_mp3()) as encoded, aclosing(decode_stream_to_pcm16(encoded, sample_rate=sample_rate)) as pcm:
            async for chunk in pcm:
                yield chunk


def register_builtin_tts_providers() -> None:
    """注册内置流式 TTS 提供者（bootstrap 调用一次，同名覆盖幂等）。"""
    registry = get_tts_registry()
    registry.register(ModelTtsProvider())
    registry.register(EdgeTtsProvider())
    log("内置流式 TTS 提供者已注册: openai/edge_tts", "DEBUG", tag=_LOG_TAG)
