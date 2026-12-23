"""OpenAI 和千问共用的音频缓冲协议。

模型看到点按期间的 PCM 和松键提交的一个用户轮次，自由通话交给服务端断句。
Token 仅消耗有效音频和实际回复，按键事件不生成文本提示。
缓存沿用提供方实时会话，不改变 Anelf 聊天前缀。
"""

from __future__ import annotations

import base64
from collections.abc import Iterator

from .base import NativeEvent
from .connection import NativeConnection, with_query
from .transport import Message, NativeSocket, SocketFactory


class BufferedRealtime(NativeSocket):
    """两个方言仅握手形状、音频格式及少量字幕事件有别。"""

    def __init__(
        self, connection: NativeConnection, voice: str, instructions: str,
        ws_factory: SocketFactory | None,
    ) -> None:
        super().__init__(ws_factory)
        self._model = connection.model
        self._ws_base = connection.url
        self._api_key = connection.api_key
        self._voice = voice
        self._instructions = instructions
        self._responding = False
        self._discard_reply = False
        self._caption = ""

    async def _start(self, session: Message) -> None:
        if not self._api_key:
            raise RuntimeError("实时端点未配置同源凭据，请检查供应商账号")
        self._responding = self._discard_reply = False
        self._caption = ""
        await self._open(
            with_query(self._ws_base, "model", self._model),
            {"type": "session.update", "session": session},
            ready=lambda message: message.get("type") == "session.updated",
            headers={"Authorization": f"Bearer {self._api_key}"},
        )

    async def begin_input(self) -> None:
        """首次 append 即开启缓冲。"""

    async def send_audio(self, pcm: bytes) -> None:
        await self._send({
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm).decode(),
        })

    async def end_input(self) -> None:
        await self._send({"type": "input_audio_buffer.commit"})
        self._responding = True
        await self._send({"type": "response.create"})

    async def interrupt(self) -> None:
        if self._responding:
            self._discard_reply = True
            await self._send({"type": "response.cancel"})

    def _dispatch(self, message: Message) -> Iterator[NativeEvent]:
        kind = message.get("type")
        if kind == "response.created":
            self._responding = True
            self._discard_reply = False
            self._caption = ""
        elif kind == "response.done":
            status = (message.get("response") or {}).get("status")
            self._responding = False
            self._caption = ""
            if not self._discard_reply and status != "cancelled":
                if status in ("failed", "incomplete"):
                    yield NativeEvent(kind="error", message="提供方未完成语音回复")
                else:
                    yield NativeEvent(kind="turn_complete")
            self._discard_reply = False
        elif self._discard_reply and str(kind).startswith("response."):
            return
        elif kind in ("response.output_audio.delta", "response.audio.delta"):
            self._responding = True
            pcm = base64.b64decode(message["delta"], validate=True)
            if pcm:
                yield NativeEvent(kind="audio", pcm=pcm)
        elif kind in ("response.output_audio_transcript.delta", "response.audio_transcript.delta"):
            self._caption = (self._caption + str(message.get("delta", "")))[-2048:]
            yield NativeEvent(kind="transcript", role="assistant", text=self._caption)
        elif kind in ("response.output_audio_transcript.done", "response.audio_transcript.done"):
            text = str(message.get("transcript") or self._caption)
            self._caption = ""
            yield NativeEvent(kind="transcript", role="assistant", text=text, final=True)
        elif kind == "conversation.item.input_audio_transcription.delta":
            text = str(message.get("text", "")) + str(message.get("stash", ""))
            if text:
                yield NativeEvent(kind="transcript", role="user", text=text)
        elif kind == "conversation.item.input_audio_transcription.completed":
            yield NativeEvent(
                kind="transcript", role="user", text=str(message.get("transcript", "")), final=True,
            )
        elif kind == "input_audio_buffer.speech_started":
            # 服务端 VAD 已经决定打断，不再取消可能已切至下一轮的回复。
            self._discard_reply = self._responding
            yield NativeEvent(kind="speech_started")
        elif kind == "error":
            error = message.get("error") or {}
            if error.get("code") == "response_cancel_not_active":
                self._responding = self._discard_reply = False
                return
            yield NativeEvent(kind="error", message="实时语音服务拒绝请求，请检查当前会话配置")
