"""原生实时方言测试：OpenAI Realtime / Gemini Live / 千问实时语音协议编解码（假 WS）。"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest

from agent.llm.llm_manager import LLMManager
from agent.realtime.native import create_native_client
from agent.realtime.native.gemini import GeminiLiveClient
from agent.realtime.native.openai import OpenAiRealtimeClient
from agent.realtime.native.qwen import QwenRealtimeClient


class FakeWs:
    """假 WebSocket：记录发送、脚本化接收。"""

    def __init__(self, incoming: list[dict]):
        self.sent: list[dict] = []
        self._incoming = asyncio.Queue()
        for message in incoming:
            self._incoming.put_nowait(json.dumps(message))
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        if not hasattr(self, "_ready"):
            self._ready = True
            if "setup" in self.sent[0]:
                return '{"setupComplete": {}}'
            return '{"type":"session.updated"}'
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True


def _factory(ws: FakeWs):
    async def _connect(url: str, **kwargs):
        ws.url = url
        ws.kwargs = kwargs
        return ws
    return _connect


async def _collect(client, count: int):
    events = []
    async for event in client.events():
        events.append(event)
        if len(events) >= count:
            break
    return events


class TestOpenAiRealtime:
    async def test_cancelled_turn_does_not_finish_new_playback(self) -> None:
        ws = FakeWs([
            {"type": "response.created"},
            {"type": "input_audio_buffer.speech_started"},
            {"type": "response.output_audio.delta", "delta": "AQI="},
            {"type": "response.done", "response": {"status": "cancelled"}},
            {"type": "response.created"},
            {"type": "response.output_audio_transcript.delta", "delta": "收到"},
            {"type": "response.output_audio_transcript.delta", "delta": "了"},
            {"type": "response.output_audio.delta", "delta": "AwQ="},
            {"type": "response.done", "response": {"status": "completed"}},
        ])
        client = OpenAiRealtimeClient(api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        events = await _collect(client, 5)
        assert [event.kind for event in events] == [
            "speech_started", "transcript", "transcript", "audio", "turn_complete",
        ]
        assert events[2].text == "收到了" and events[3].pcm == bytes([3, 4])
        assert len(ws.sent) == 1

    async def test_connect_sends_session_update(self) -> None:
        ws = FakeWs([])
        client = OpenAiRealtimeClient(
            api_key="sk-test", base_url="https://api.openai.com",
            ws_factory=_factory(ws))
        await client.connect()
        assert "wss://api.openai.com/v1/realtime?model=" in ws.url
        assert ws.kwargs["additional_headers"]["Authorization"] == "Bearer sk-test"
        assert ws.kwargs["proxy"] is None
        update = ws.sent[0]
        assert update["type"] == "session.update"
        assert "OpenAI-Beta" not in ws.kwargs["additional_headers"]
        assert update["session"]["type"] == "realtime"
        assert update["session"]["output_modalities"] == ["audio"]
        assert update["session"]["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
        await client.update_mode(manual=True)
        assert ws.sent[-2]["type"] == "input_audio_buffer.clear"
        assert ws.sent[-1]["session"]["audio"]["input"]["turn_detection"] is None

    async def test_send_audio_appends_base64(self) -> None:
        ws = FakeWs([])
        client = OpenAiRealtimeClient(api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        await client.send_audio(b"\x01\x02" * 100)
        append = ws.sent[-1]
        assert append["type"] == "input_audio_buffer.append"
        assert base64.b64decode(append["audio"]) == b"\x01\x02" * 100

    async def test_event_dispatch(self) -> None:
        pcm = b"\x10\x20" * 240
        ws = FakeWs([
            {"type": "response.audio.delta",
             "delta": base64.b64encode(pcm).decode()},
            {"type": "conversation.item.input_audio_transcription.completed",
             "transcript": "你好"},
            {"type": "response.done"},
            {"type": "input_audio_buffer.speech_started"},
        ])
        client = OpenAiRealtimeClient(api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        events = await _collect(client, 4)
        assert events[0].kind == "audio" and events[0].pcm == pcm
        assert events[1].kind == "transcript" and events[1].role == "user"
        assert events[2].kind == "turn_complete"
        assert events[3].kind == "speech_started"

    async def test_interrupt_sends_cancel(self) -> None:
        ws = FakeWs([])
        client = OpenAiRealtimeClient(api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        await client.interrupt()
        assert ws.sent[-1]["type"] == "session.update"
        await client.end_input()
        await client.interrupt()
        assert ws.sent[-1]["type"] == "response.cancel"

    async def test_missing_credentials_rejected(self) -> None:
        client = OpenAiRealtimeClient(api_key="")
        with pytest.raises(RuntimeError):
            await client.connect()


class TestGeminiLive:
    async def test_connect_sends_setup(self) -> None:
        ws = FakeWs([])
        client = GeminiLiveClient(api_key="gm-test", ws_factory=_factory(ws))
        await client.connect()
        assert "key=gm-test" in ws.url
        assert ws.kwargs["proxy"] is None
        setup = ws.sent[0]["setup"]
        assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]

    async def test_send_audio_media_chunk(self) -> None:
        ws = FakeWs([])
        client = GeminiLiveClient(api_key="gm-test", ws_factory=_factory(ws))
        await client.connect()
        await client.send_audio(b"\x01\x02" * 100)
        chunk = ws.sent[-1]["realtimeInput"]["audio"]
        assert chunk["mimeType"] == "audio/pcm;rate=16000"
        assert base64.b64decode(chunk["data"]) == b"\x01\x02" * 100

    async def test_event_dispatch(self) -> None:
        pcm = b"\x10\x20" * 240
        ws = FakeWs([
            {"serverContent": {"modelTurn": {"parts": [
                {"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                "data": base64.b64encode(pcm).decode()}}]}}},
            {"serverContent": {"inputTranscription": {"text": "你好"}}},
            {"serverContent": {"interrupted": True}},
            {"serverContent": {"turnComplete": True}},
        ])
        client = GeminiLiveClient(api_key="gm-test", ws_factory=_factory(ws))
        await client.connect()
        events = await _collect(client, 4)
        assert events[0].kind == "audio" and events[0].pcm == pcm
        assert events[1].kind == "transcript" and events[1].role == "user"
        assert events[2].kind == "speech_started"
        assert events[3].kind == "transcript" and events[3].text == "你好" and events[3].final


class TestQwenRealtime:
    async def test_connect_sends_session_update(self) -> None:
        ws = FakeWs([])
        client = QwenRealtimeClient(
            api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        assert "/api-ws/v1/realtime?model=qwen-audio-3.0-realtime-plus" in ws.url
        assert ws.kwargs["proxy"] is None
        assert ws.kwargs["additional_headers"]["Authorization"] == "Bearer sk-test"
        assert client.input_rate == 16000
        update = ws.sent[0]
        assert update["type"] == "session.update"
        assert update["session"]["input_audio_format"] == "pcm"
        assert update["session"]["output_audio_format"] == "pcm"
        assert update["session"]["turn_detection"]["type"] == "server_vad"

    async def test_custom_model_and_existing_query_are_preserved(self) -> None:
        ws = FakeWs([])
        client = QwenRealtimeClient(
            api_key="sk-test", model="qwen-audio-3.0-realtime-plus",
            ws_base="wss://example.test/api-ws/v1/realtime?tenant=demo",
            ws_factory=_factory(ws),
        )
        await client.connect()
        assert "tenant=demo" in ws.url
        assert "model=qwen-audio-3.0-realtime-plus" in ws.url
        assert ws.url.count("model=") == 1

    def test_factory_forwards_model_to_selected_dialect(self) -> None:
        qwen = create_native_client(
            "qwen", model="qwen-audio-3.0-realtime-plus",
            ws_base="wss://token-plan.example/api-ws/v1/realtime",
        )
        openai = create_native_client("openai", model="gpt-realtime")
        assert isinstance(qwen, QwenRealtimeClient)
        assert isinstance(openai, OpenAiRealtimeClient)
        assert qwen._model == "qwen-audio-3.0-realtime-plus"
        assert qwen._ws_base == "wss://token-plan.example/api-ws/v1/realtime"
        assert openai._model == "gpt-realtime"

    async def test_account_model_and_endpoint_stay_together(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        manager = LLMManager(str(tmp_path / "models.json"))
        base = "https://shared.example:8443/compatible-mode/v1"
        for owner in ("one", "two"):
            manager.add_provider(owner, base_url=base, api_key=owner)
            manager.add_model(owner, owner, model="future/model", model_types=["realtime"])
        monkeypatch.setattr("agent.llm.get_llm_manager", lambda: manager)
        monkeypatch.setattr("agent.realtime.native.qwen._official_key", lambda: "official")
        ws = FakeWs([])
        client = QwenRealtimeClient(model="two", ws_factory=_factory(ws))
        await client.connect()
        assert ws.url == "wss://shared.example:8443/api-ws/v1/realtime?model=future%2Fmodel"
        assert ws.kwargs["additional_headers"]["Authorization"] == "Bearer two"
        await client.close()
        with pytest.raises(ValueError, match="多个"):
            QwenRealtimeClient(model="future/model")
        with pytest.raises(ValueError, match="多个"):
            QwenRealtimeClient(model="unregistered", ws_base="wss://shared.example:8443/rt")
        for url in ("wss://elsewhere.example/rt", "ws://shared.example:8443/rt", "wss://shared.example/rt"):
            with pytest.raises(RuntimeError, match="凭据"):
                await QwenRealtimeClient(model="two", ws_base=url).connect()

    async def test_send_audio_appends_base64(self) -> None:
        ws = FakeWs([])
        client = QwenRealtimeClient(api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        await client.send_audio(b"\x01\x02" * 100)
        append = ws.sent[-1]
        assert append["type"] == "input_audio_buffer.append"
        assert base64.b64decode(append["audio"]) == b"\x01\x02" * 100

    async def test_event_dispatch(self) -> None:
        pcm = b"\x10\x20" * 240
        ws = FakeWs([
            {"type": "response.audio.delta",
             "delta": base64.b64encode(pcm).decode()},
            {"type": "conversation.item.input_audio_transcription.delta",
             "text": "你", "stash": "好"},
            {"type": "conversation.item.input_audio_transcription.completed",
             "transcript": "你好"},
            {"type": "response.audio_transcript.done",
             "transcript": "你好，有什么可以帮你的吗？"},
            {"type": "response.done"},
            {"type": "input_audio_buffer.speech_started"},
        ])
        client = QwenRealtimeClient(api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        events = await _collect(client, 6)
        assert events[0].kind == "audio" and events[0].pcm == pcm
        assert events[0].sample_rate == 24000
        assert events[1].kind == "transcript" and events[1].role == "user"
        assert events[1].text == "你好" and not events[1].final
        assert events[2].kind == "transcript" and events[2].role == "user"
        assert events[2].text == "你好" and events[2].final
        assert events[3].kind == "transcript" and events[3].role == "assistant"
        assert events[3].final
        assert events[4].kind == "turn_complete"
        assert events[5].kind == "speech_started"

    async def test_cancel_race_is_benign_but_configuration_errors_are_visible(self) -> None:
        ws = FakeWs([
            {"type": "error", "error": {"code": "response_cancel_not_active"}},
            {"type": "error", "error": {"type": "invalid_request_error", "message": "private"}},
        ])
        client = QwenRealtimeClient(api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        events = await _collect(client, 1)
        assert events[0].kind == "error" and "private" not in events[0].message

    async def test_interrupt_sends_cancel(self) -> None:
        ws = FakeWs([])
        client = QwenRealtimeClient(api_key="sk-test", ws_factory=_factory(ws))
        await client.connect()
        await client.interrupt()
        assert ws.sent[-1]["type"] == "session.update"
        await client.end_input()
        await client.interrupt()
        assert ws.sent[-1]["type"] == "response.cancel"

    async def test_missing_credentials_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        manager = LLMManager(str(tmp_path / "models.json"))
        monkeypatch.setattr("agent.llm.get_llm_manager", lambda: manager)
        monkeypatch.setattr(
            "agent.realtime.native.qwen.get_provider_key",
            lambda name, field="api_key": "")
        monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
        client = QwenRealtimeClient(api_key="")
        with pytest.raises(RuntimeError):
            await client.connect()
