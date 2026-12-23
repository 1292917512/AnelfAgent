"""Gemini Live 双向语音连接。

模型看到会话指令、单声道 16 kHz 音频和点按时的显式活动边界。
Token 由音频和生成结果决定，输入输出转写只发给当前客户端。
缓存独立于 Anelf 聊天前缀，活动检测只在建立通道时设置。
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from urllib.parse import urlsplit

from .base import NativeEvent
from .connection import resolve_connection, websocket_url, with_query
from .transport import Message, NativeSocket, SocketFactory

_WS_URL = ("wss://generativelanguage.googleapis.com/ws/"
           "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")


class GeminiLiveClient(NativeSocket):
    """Gemini Live 通道。手动断句和自动活动检测互斥。"""

    default_model = "gemini-4-live"
    input_rate = 16000

    def __init__(
        self, *, model: str = "", voice: str = "", instructions: str = "",
        api_key: str = "", base_url: str = "", ws_base: str = "",
        ws_factory: SocketFactory | None = None,
    ) -> None:
        super().__init__(ws_factory)
        connection = resolve_connection(
            model or self.default_model, configured_url=ws_base or base_url, api_key=api_key,
            default_url=_WS_URL, provider_url=lambda base: websocket_url(base, urlsplit(_WS_URL).path),
        )
        self._model = connection.model.removeprefix("models/")
        self._voice = voice or "Aoede"
        self._instructions = instructions
        self._api_key = connection.api_key
        self._base_url = connection.url
        self._captions: dict[str, str] = {}
        self._interrupted = False

    async def connect(self, *, manual: bool = False) -> None:
        if not self._api_key:
            raise RuntimeError("无 Gemini 凭据（llm_clients 未配置 google 供应商）")
        self._captions.clear()
        self._interrupted = False
        await self._open(with_query(self._base_url, "key", self._api_key), {
            "setup": {
                "model": f"models/{self._model}",
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self._voice}},
                    },
                },
                "realtimeInputConfig": {"automaticActivityDetection": {"disabled": manual}},
                "systemInstruction": {"parts": [{"text": self._instructions}]},
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
            },
        }, ready=lambda message: "setupComplete" in message or "setup_complete" in message)

    async def begin_input(self) -> None:
        await self._send({"realtimeInput": {"activityStart": {}}})

    async def send_audio(self, pcm: bytes) -> None:
        await self._send({
            "realtimeInput": {"audio": {
                "mimeType": f"audio/pcm;rate={self.input_rate}",
                "data": base64.b64encode(pcm).decode(),
            }},
        })

    async def end_input(self) -> None:
        await self._send({"realtimeInput": {"activityEnd": {}}})

    async def interrupt(self) -> None:
        """Live 无独立 cancel，下一段 activityStart 会通知服务端打断。"""

    def _dispatch(self, message: Message) -> Iterator[NativeEvent]:
        if "error" in message:
            yield NativeEvent(kind="error", message="Gemini Live 未能处理语音输入")
            return
        server = message.get("serverContent") or message.get("server_content") or {}
        if server.get("interrupted"):
            self._interrupted = True
            self._captions.pop("assistant", None)
            yield NativeEvent(kind="speech_started")
        model_turn = server.get("modelTurn") or server.get("model_turn") or {}
        for part in model_turn.get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data") or {}
            mime = inline.get("mimeType") or inline.get("mime_type") or ""
            if inline.get("data") and mime.startswith("audio/pcm") and not self._interrupted:
                yield NativeEvent(kind="audio", pcm=base64.b64decode(inline["data"], validate=True))
        for role, key, alt in (
            ("user", "inputTranscription", "input_transcription"),
            ("assistant", "outputTranscription", "output_transcription"),
        ):
            tx = server.get(key) or server.get(alt) or {}
            if tx.get("text") and not (self._interrupted and role == "assistant"):
                caption = (self._captions.get(role, "") + tx["text"])[-8192:]
                self._captions[role] = caption
                yield NativeEvent(kind="transcript", role=role, text=caption[-2048:])
        if server.get("turnComplete") or server.get("turn_complete"):
            for role, caption in self._captions.items():
                yield NativeEvent(kind="transcript", role=role, text=caption, final=True)
            self._captions.clear()
            if not self._interrupted:
                yield NativeEvent(kind="turn_complete")
            self._interrupted = False
