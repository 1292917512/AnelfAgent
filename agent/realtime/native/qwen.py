"""千问实时语音及流式转写的同源凭据选择。

模型看到选择的音色、指令、16 kHz 输入音频和可选的桌面委派函数。
Token 按原生对话计量，启用工具仅增加三个短声明和状态回执。
缓存独立于 Anelf 聊天前缀，改变断句方式需要重新建连。
"""

from __future__ import annotations

import os

from core.provider_keys import get_provider_key

from .buffered import BufferedRealtime
from .connection import NativeConnection, resolve_connection, websocket_url
from .transport import SocketFactory, desktop_functions

_DEFAULT_WS_BASE = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"


def _official_key() -> str:
    return get_provider_key("dashscope") or os.environ.get("DASHSCOPE_API_KEY", "").strip()


def qwen_connection(model: str, ws_base: str = "", api_key: str = "") -> NativeConnection:
    """对话与流式转写共用百炼端点和凭据归属规则。"""
    return resolve_connection(
        model, configured_url=ws_base, api_key=api_key, default_url=_DEFAULT_WS_BASE,
        provider_url=lambda base: websocket_url(base, "/api-ws/v1/realtime"), default_key=_official_key,
    )


class QwenRealtimeClient(BufferedRealtime):
    """千问实时通道。首帧后不可在线修改 turn_detection。"""

    default_model = "qwen-audio-3.0-realtime-plus"
    input_rate = 16000

    def __init__(
        self, *, model: str = "", voice: str = "", instructions: str = "",
        api_key: str = "", ws_base: str = "", ws_factory: SocketFactory | None = None,
    ) -> None:
        connection = qwen_connection(model or self.default_model, ws_base, api_key)
        super().__init__(connection, voice or "longanqian", instructions, ws_factory)

    async def connect(self, *, manual: bool = False) -> None:
        if not self._model.startswith("qwen-audio-"):
            self.desktop_tools = False
        await self._start({
            "modalities": ["text", "audio"],
            "voice": self._voice,
            "instructions": self._instructions,
            **({"tools": [{"type": "function", "function": fn} for fn in desktop_functions()],
                "input_audio_transcription": {}}
               if self.desktop_tools else {}),
            "input_audio_format": "pcm",
            "output_audio_format": "pcm",
            "turn_detection": None if manual else {"type": "server_vad"},
        })
