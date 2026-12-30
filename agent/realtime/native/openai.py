"""OpenAI Realtime 正式版。会话音频选项与输出事件使用 GA 协议。

模型看到会话指令、24 kHz PCM16 用户音频和可选的桌面委派函数。
Token 按原生语音和回复计量，启用工具仅增加三个短声明和状态回执。
缓存不涉及 Anelf 聊天前缀，切换断句保留提供方会话。
"""

from __future__ import annotations

from urllib.parse import urlsplit

from .buffered import BufferedRealtime
from .connection import resolve_connection, websocket_url
from .transport import SocketFactory, desktop_functions


def _realtime_url(base: str) -> str:
    path = urlsplit(base).path.rstrip("/")
    if not path.endswith("/realtime"):
        path += "/realtime" if path.endswith("/v1") else "/v1/realtime"
    return websocket_url(base, path)


class OpenAiRealtimeClient(BufferedRealtime):
    """OpenAI 语音到语音通道，回复与输入转写共用音频缓冲协议。"""

    default_model = "gpt-realtime-2.1"
    input_rate = 24000

    def __init__(
        self, *, model: str = "", voice: str = "", instructions: str = "",
        api_key: str = "", base_url: str = "", ws_base: str = "",
        ws_factory: SocketFactory | None = None,
    ) -> None:
        connection = resolve_connection(
            model or self.default_model, configured_url=ws_base or (_realtime_url(base_url) if base_url else ""),
            api_key=api_key, default_url="wss://api.openai.com/v1/realtime", provider_url=_realtime_url,
        )
        super().__init__(connection, voice or "alloy", instructions, ws_factory)

    async def connect(self, *, manual: bool = False) -> None:
        pcm = {"type": "audio/pcm", "rate": self.input_rate}
        await self._start({
            "type": "realtime",
            "output_modalities": ["audio"],
            "instructions": self._instructions,
            **({"tools": [{"type": "function", **fn} for fn in desktop_functions()]} if self.desktop_tools else {}),
            "audio": {
                "input": {
                    "format": pcm,
                    "transcription": {"model": "whisper-1"},
                    "turn_detection": None if manual else {"type": "server_vad"},
                },
                "output": {"format": pcm, "voice": self._voice},
            },
        })

    async def update_mode(self, *, manual: bool) -> bool:
        if manual:
            await self._send({"type": "input_audio_buffer.clear"})
        await self._send({
            "type": "session.update",
            "session": {
                "type": "realtime",
                "audio": {"input": {"turn_detection": None if manual else {"type": "server_vad"}}},
            },
        })
        return True
