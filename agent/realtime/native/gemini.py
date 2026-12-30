"""Gemini Live 双向语音连接。

模型看到会话指令、单声道 16 kHz 音频、点按边界和可选的桌面委派函数。
Token 由音频和生成结果决定，启用工具仅增加三个短声明和状态回执。
缓存独立于 Anelf 聊天前缀，活动检测只在建立通道时设置。
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from urllib.parse import urlsplit

from .base import NativeEvent, ToolReplies
from .connection import resolve_connection, websocket_url, with_query
from .transport import Message, NativeSocket, SocketFactory, desktop_functions, native_functions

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
        self._outstanding = False
        self._caption_turn = 0

    async def connect(self, *, manual: bool = False) -> None:
        if not self._api_key:
            raise RuntimeError("无 Gemini 凭据（llm_clients 未配置 google 供应商）")
        self._captions.clear()
        self._interrupted = False
        self._outstanding = False
        self._caption_turn = self._input_turn = 0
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
                **({"tools": [{"functionDeclarations": desktop_functions()}]} if self.desktop_tools else {}),
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
            },
        }, ready=lambda message: "setupComplete" in message or "setup_complete" in message)

    async def begin_input(self) -> None:
        # 缺少逐项 item_id 的协议，不把重叠轮次中的迟到字幕归给新按键。
        self._caption_turn = 0 if self._outstanding else self._input_turn
        self._outstanding = True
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
        self._caption_turn = 0

    async def send_tool_results(self, results: ToolReplies, *, resume: bool) -> None:
        if results:
            await self._send({"toolResponse": {"functionResponses": [
                {"id": call.call_id, "name": call.name, "response": payload} for call, payload in results
            ]}})

    def _dispatch(self, message: Message) -> Iterator[NativeEvent]:
        if "error" in message:
            yield NativeEvent(kind="error", message="Gemini Live 未能处理语音输入")
            return
        if self.desktop_tools:
            tool = message.get("toolCall") or message.get("tool_call") or {}
            cancel = message.get("toolCallCancellation") or message.get("tool_call_cancellation") or {}
            if isinstance(cancel, dict) and isinstance(ids := cancel.get("ids"), list):
                yield NativeEvent(kind="tool_cancel", cancelled=tuple(
                    i for i in ids[:16] if isinstance(i, str) and 1 <= len(i) <= 128))
            if not isinstance(tool, dict):
                tool = {}
            if calls := native_functions(tool.get("functionCalls") or tool.get("function_calls")):
                yield NativeEvent(kind="tool_calls", input_turn=self._caption_turn, calls=calls)
        server = message.get("serverContent") or message.get("server_content") or {}
        if server.get("interrupted"):
            self._interrupted = True
            self._caption_turn = 0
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
                full = self._captions.get(role, "") + tx["text"]
                if role == "user" and len(full) > 8192:
                    self._caption_turn = 0
                caption = full[-8192:]
                self._captions[role] = caption
                yield NativeEvent(kind="transcript", role=role, text=caption[-2048:])
        if server.get("turnComplete") or server.get("turn_complete"):
            for role, caption in self._captions.items():
                yield NativeEvent(kind="transcript", role=role, text=caption, final=True,
                                  input_turn=self._caption_turn if role == "user" else 0)
            self._captions.clear()
            self._outstanding = False
            self._caption_turn = 0
            if not self._interrupted:
                yield NativeEvent(kind="turn_complete")
            self._interrupted = False
