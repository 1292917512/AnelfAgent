"""OpenAI 和千问共用的音频缓冲协议。

模型看到点按期间的 PCM 和松键提交的一个用户轮次，启用工具后只回传状态。
Token 消耗来自音频、实际回复和可选的短回执，按键事件不生成文本提示。
缓存沿用提供方实时会话，不改变 Anelf 聊天前缀。
"""

from __future__ import annotations

import base64
import json
from collections import deque
from collections.abc import Iterator

from .base import NativeEvent, ToolReplies
from .connection import NativeConnection, with_query
from .transport import Message, NativeSocket, SocketFactory, native_functions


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
        self._commits: deque[int] = deque()
        self._items: dict[str, int] = {}
        self._response_turn = 0
        self._input_synced = True

    async def _start(self, session: Message) -> None:
        if not self._api_key:
            raise RuntimeError("实时端点未配置同源凭据，请检查供应商账号")
        self._responding = self._discard_reply = False
        self._caption = ""
        self._commits.clear()
        self._items.clear()
        self._response_turn = self._input_turn = 0
        self._input_synced = True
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
        if len(self._commits) >= 32:
            self._commits.clear()
            self._input_synced = False
        self._commits.append(self._input_turn)
        await self._send({"type": "input_audio_buffer.commit"})
        self._responding = True
        await self._send({"type": "response.create"})

    async def send_tool_results(self, results: ToolReplies, *, resume: bool) -> None:
        for call, payload in results:
            await self._send({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": call.call_id,
                "output": json.dumps(payload, separators=(",", ":")),
            }})
        if results and resume and not self._responding:
            self._responding = True
            await self._send({"type": "response.create"})

    async def interrupt(self) -> None:
        if self._responding:
            self._discard_reply = True
            await self._send({"type": "response.cancel"})

    def _dispatch(self, message: Message) -> Iterator[NativeEvent]:
        kind = message.get("type")
        if kind == "input_audio_buffer.committed":
            turn = self._commits.popleft() if self._commits else 0
            key = message.get("item_id")
            if not isinstance(key, str) or not key or len(key) > 256 or key in self._items:
                self._response_turn = 0
                return
            self._response_turn = turn if self._input_synced else 0
            self._items[key] = self._response_turn
            if len(self._items) > 64:
                self._items.pop(next(iter(self._items)))
        elif kind == "response.created":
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
                    if self.desktop_tools and (calls := native_functions((message.get("response") or {}).get("output"))):
                        yield NativeEvent(kind="tool_calls", calls=calls, input_turn=self._response_turn)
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
            text = str(message.get("text", message.get("delta", ""))) + str(message.get("stash", ""))
            if text:
                yield NativeEvent(kind="transcript", role="user", text=text)
        elif kind == "conversation.item.input_audio_transcription.completed":
            yield NativeEvent(
                kind="transcript", role="user", text=str(message.get("transcript", "")), final=True,
                input_turn=self._items.get(str(message.get("item_id", "")), 0),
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
