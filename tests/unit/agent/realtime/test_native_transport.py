"""回环服务器验证握手、点按时序和 EOF。客户端和引擎都使用真实 WebSocket。"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import pytest
from rt_fakes import FakeSink, make_delivery, pcm_tone, wait_for
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from agent.realtime import CallMode, RealtimeEngine, SessionState
from agent.realtime.native import GeminiLiveClient, OpenAiRealtimeClient, QwenRealtimeClient
from core.config import get_config


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = {"realtime_mode": "native", "voice_min_utterance_ms": 300, "realtime_playback_rate": 48000}
    monkeypatch.setattr("core.config.get_config", lambda key, default=None: settings.get(key, get_config(key, default)))
    monkeypatch.setattr(RealtimeEngine, "_native_instructions", lambda self: "loopback")


@pytest.mark.usefixtures("native")
@pytest.mark.parametrize("provider", [OpenAiRealtimeClient, QwenRealtimeClient, GeminiLiveClient])
async def test_manual_turn_and_eof(monkeypatch: pytest.MonkeyPatch, provider: type) -> None:
    gemini = provider is GeminiLiveClient
    messages: list[dict[str, Any]] = []
    peers: list[ServerConnection] = []
    reply = base64.b64encode(b"\x01\x02" * 6000).decode()

    async def handle(ws: ServerConnection) -> None:
        peers.append(ws)
        messages.append(json.loads(await ws.recv()))
        await ws.send(json.dumps({"setupComplete": {}} if gemini else {"type": "session.updated"}))
        async for raw in ws:
            msg = json.loads(raw)
            messages.append(msg)
            if "activityEnd" in msg.get("realtimeInput", {}):
                await ws.send(json.dumps({"serverContent": {
                    "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": reply}}]},
                    "turnComplete": True,
                }}))
            elif msg.get("type") == "response.create":
                kind = "response.output_audio.delta" if provider is OpenAiRealtimeClient else "response.audio.delta"
                await ws.send(json.dumps({"type": kind, "delta": reply}))
                await ws.send(json.dumps({"type": "response.done"}))

    engine, sink = RealtimeEngine(), FakeSink()
    async with serve(handle, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/realtime"
        client = provider(api_key="local", ws_base=url)
        monkeypatch.setattr("agent.realtime.native.create_native_client", lambda *a, **kw: client)
        session = await engine.start("a", make_delivery(), sink.as_sink(), call_mode=CallMode.PTT)
        try:
            # 未按、误触和重复松键均不计入真实输入。
            await engine.accept_pcm("a", pcm_tone(80))
            await engine.ptt_press("a")
            await engine.accept_pcm("a", pcm_tone(60))
            await engine.ptt_release("a")
            await engine.ptt_press("a")
            for _ in range(7):
                await engine.accept_pcm("a", pcm_tone(60))
            await engine.ptt_release("a")
            await engine.ptt_release("a")
            await wait_for(lambda: any(name == "audio_done" for name, _ in sink.events))
            assert session.turn_id == 1 and session.state is SessionState.LISTENING
            assert sum(len(pcm) // 2 for pcm, _ in sink.audio) == 12000
            first, *data = messages
            if gemini:
                assert first["setup"]["realtimeInputConfig"]["automaticActivityDetection"]["disabled"]
                assert data[0] == {"realtimeInput": {"activityStart": {}}}
                assert data[-1] == {"realtimeInput": {"activityEnd": {}}}
                audio = [m["realtimeInput"]["audio"]["data"] for m in data[1:-1]]
            else:
                config = first["session"]
                if provider is OpenAiRealtimeClient:
                    config = config["audio"]["input"]
                assert config["turn_detection"] is None
                assert [m["type"] for m in data[-2:]] == ["input_audio_buffer.commit", "response.create"]
                audio = [m["audio"] for m in data[:-2]]
            assert sum(len(base64.b64decode(chunk)) // 2 for chunk in audio) == client.input_rate * 420 // 1000
            await engine.set_call_mode("a", CallMode.FREE)
            await wait_for(lambda: len(messages) > len(data) + 1)
            assert len(peers) == (1 if provider is OpenAiRealtimeClient else 2)
            await peers[-1].close()
            await wait_for(lambda: not engine.owns("a") and session.closed)
            assert any(name == "rt_error" and payload.get("closed") for name, payload in sink.events)
        finally:
            await engine.stop("a")


@pytest.mark.usefixtures("native")
@pytest.mark.parametrize("cancel", [True, False])
async def test_failed_handshake_releases_lease(monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    ready = asyncio.Event()
    closed = asyncio.Event()

    async def handle(ws: ServerConnection) -> None:
        await ws.recv()
        ready.set()
        if not cancel:
            await ws.send(json.dumps({"error": {"message": "private-detail"}}))
        with pytest.raises(ConnectionClosed):
            await ws.recv()
        closed.set()

    async with serve(handle, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        client = GeminiLiveClient(api_key="private-key", ws_base=url)
        monkeypatch.setattr("agent.realtime.native.create_native_client", lambda *a, **kw: client)
        engine = RealtimeEngine()
        task = asyncio.create_task(engine.start("a", make_delivery(), FakeSink().as_sink()))
        await asyncio.wait_for(ready.wait(), 3)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeError, match="握手失败") as error:
                await task
            assert "private" not in str(error.value)
        await asyncio.wait_for(closed.wait(), 3)
        assert not engine.owns("a")


@pytest.mark.usefixtures("clean_registries")
async def test_overflow_cannot_confirm_partial_native_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.realtime.native import NativeEvent
    from agent.realtime.native.call import NativeCall

    engine, sink = RealtimeEngine(), FakeSink()
    session = await engine.start("c", make_delivery(), sink.as_sink())
    call = NativeCall(session, OpenAiRealtimeClient(api_key="local"), engine.stop)
    monkeypatch.setattr(session.playback, "_MAX_FRAMES", 3)
    try:
        await call._route(NativeEvent("audio", pcm=b"\x01\x02" * 24000))
        unit = session.lane.active
        assert unit and unit.incomplete and unit.source == "native"
        await call._route(NativeEvent("turn_complete"))
        await wait_for(lambda: session.state is SessionState.LISTENING)
        assert session.last_playback == "incomplete" and not unit.spoken
    finally:
        await engine.stop("c")
