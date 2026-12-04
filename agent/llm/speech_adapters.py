"""语音合成（TTS）与音色管理协议适配器：收口不同供应商的语音 API 差异。

同步合成、长文本异步合成（t2a_async）、音色复刻/设计/查询/删除均由适配器收口，
MediaClient 不感知具体协议差异。

模型体验声明：模型看到的是适配器按协议整理后的文本、音色与音频参数，不会看到下载地址；
Token 影响仅发生在供应商语音请求的文本和参数中，不追加主对话模型调用；
缓存影响为独立媒体调用，不写入稳定上下文前缀，也不改变主会话缓存。

扩展新供应商：实现 SpeechAdapter 并调用 register_speech_adapter() 注册；
供应商配置可通过 media_protocol 显式指定适配器，未指定时按 host 规则自动匹配。
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

from agent.llm.adapter_base import AdapterRegistry, AdapterRequest
from agent.llm.speech import SpeechAdapter, SpeechParams, TtsAsyncTaskState
from agent.llm.speech.dashscope import DashScopeSpeechAdapter
from agent.llm.speech.minimax import MiniMaxSpeechAdapter

__all__ = [
    "DashScopeSpeechAdapter", "MiniMaxSpeechAdapter", "OpenAISpeechAdapter", "SiliconFlowSpeechAdapter",
    "SpeechAdapter", "SpeechParams", "TtsAsyncTaskState",
    "register_speech_adapter", "registered_speech_protocols", "resolve_speech_adapter",
]


class OpenAISpeechAdapter(SpeechAdapter):
    """OpenAI 语音接口，原生 PCM16 为 24 kHz。"""

    name = "openai"
    binary_response = True
    pcm_stream_rate = 24000

    def build_tts_request(self, base_url: str, params: SpeechParams) -> AdapterRequest:
        payload: Dict[str, Any] = {
            "model": params.model,
            "input": params.text,
            "response_format": params.response_format,
            **self.voice_fields(params),
        }
        if params.speed is not None:
            payload["speed"] = params.speed
        return AdapterRequest(url=f"{base_url}/audio/speech", payload=payload)

    def voice_fields(self, params: SpeechParams) -> Dict[str, Any]:
        if params.references:
            raise ValueError("OpenAI 语音协议需要预设音色，参考音频可使用支持声音克隆的协议")
        return {"voice": params.voice or "alloy"}


class SiliconFlowSpeechAdapter(OpenAISpeechAdapter):
    """硅基流动的模型音色标识和参考音频参数。"""

    name = "siliconflow"
    pcm_stream_rate = 0

    def voice_fields(self, params: SpeechParams) -> Dict[str, Any]:
        if params.references:
            return {"references": params.references}
        voice = params.voice or "alex"
        if params.model and ":" not in voice:
            voice = f"{params.model}:{voice}"
        return {"voice": voice}


_REGISTRY: AdapterRegistry[SpeechAdapter] = AdapterRegistry("语音")


def register_speech_adapter(
    adapter: SpeechAdapter,
    *,
    host_keywords: Tuple[str, ...] = (),
    default: bool = False,
) -> None:
    """注册语音协议适配器（语义见 AdapterRegistry.register）。"""
    _REGISTRY.register(adapter, host_keywords=host_keywords, default=default)


def resolve_speech_adapter(base_url: str, protocol: str = "") -> SpeechAdapter:
    """解析语音协议适配器（语义见 AdapterRegistry.resolve）。"""
    return _REGISTRY.resolve(base_url, protocol)


def registered_speech_protocols() -> Tuple[str, ...]:
    """返回当前已注册的 TTS 协议名，供模型配置界面展示。"""
    return _REGISTRY.names()


register_speech_adapter(OpenAISpeechAdapter(), default=True)
register_speech_adapter(SiliconFlowSpeechAdapter(), host_keywords=("siliconflow.cn", "siliconflow.com"))
register_speech_adapter(MiniMaxSpeechAdapter(), host_keywords=("minimaxi.com", "minimax.io"))
register_speech_adapter(
    DashScopeSpeechAdapter(), host_keywords=("aliyuncs.com", "qianwenaiapi.com"),
)
