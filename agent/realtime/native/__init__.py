"""原生实时语音三方言 — OpenAI Realtime / Gemini Live / 千问实时语音客户端。"""

from typing import Protocol

from agent.realtime.native.base import (
    NativeEvent,
    NativeRealtimeClient,
    provider_credentials,
)
from agent.realtime.native.gemini import GeminiLiveClient
from agent.realtime.native.openai import OpenAiRealtimeClient
from agent.realtime.native.qwen import QwenRealtimeClient
from core.config import get_config

__all__ = [
    "GeminiLiveClient",
    "NATIVE_CLIENTS",
    "NativeEvent",
    "NativeRealtimeClient",
    "OpenAiRealtimeClient",
    "QwenRealtimeClient",
    "create_native_client",
    "provider_credentials",
]


class _NativeClientFactory(Protocol):
    """已注册方言提供默认模型，并以统一的会话参数构建客户端。"""

    @property
    def default_model(self) -> str: ...

    def __call__(self, *, model: str, voice: str, instructions: str, ws_base: str) -> NativeRealtimeClient: ...


NATIVE_CLIENTS: dict[str, _NativeClientFactory] = {
    "openai": OpenAiRealtimeClient,
    "gemini": GeminiLiveClient,
    "qwen": QwenRealtimeClient,
}


def create_native_client(
    provider: str, *, model: str = "", voice: str = "", instructions: str = "", ws_base: str = "",
) -> NativeRealtimeClient:
    """方言决定握手与默认值，模型 ID 和 WS 端点可通过配置或调用参数指定。"""
    dialect = (provider or "openai").strip().lower()
    if dialect not in NATIVE_CLIENTS:
        raise ValueError(f"未知的实时语音协议: {provider}")
    return NATIVE_CLIENTS[dialect](
        model=model or str(get_config(f"realtime_{dialect}_model", "") or ""),
        ws_base=ws_base or str(get_config(f"realtime_{dialect}_ws_base", "") or ""),
        voice=voice, instructions=instructions,
    )
