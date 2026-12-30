"""回环服务器验证握手、点按时序和 EOF。客户端和引擎都使用真实 WebSocket。"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from rt_fakes import FakeApp, FakeSink, make_delivery, pcm_tone, wait_for
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from agent.realtime import CallMode, RealtimeEngine, SessionState
from agent.realtime.native import GeminiLiveClient, OpenAiRealtimeClient, QwenRealtimeClient
from agent.realtime.native.base import NativeEvent, NativeFunction
from agent.realtime.native.desktop import NativeDesktop
from agent.realtime.session import RealtimeSession
from core.config import get_config


async def test_native_rejects_cancelled_replayed_or_parameterized_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    session = RealtimeSession("owner", make_delivery(), 24000, FakeSink().as_sink(), call_mode=CallMode.PTT)
    session.desktop_enabled = True
    client = GeminiLiveClient(api_key="local")
    client.desktop_tools = True
    send = AsyncMock()
    monkeypatch.setattr(client, "send_tool_results", send)
    delegate = AsyncMock(return_value=True)
    desktop = NativeDesktop(session, client, delegate)
    desktop.press()
    turn = session.next_turn()
    desktop.begin(turn)
    desktop.release()
    text = "桌面任务，检查当前窗口"
    desktop.transcript(NativeEvent("transcript", text=text, role="assistant", final=True, input_turn=turn))
    desktop.transcript(NativeEvent("transcript", text=text, role="user", final=True, input_turn=turn))
    await desktop.tools(NativeEvent("tool_cancel", cancelled=("revoked",)))
    bad = (
        NativeFunction("anelf_delegate", "revoked", True),
        NativeFunction("anelf_delegate", "with-args", False),
        NativeFunction("desktop_act", "unknown", True),
    )
    await desktop.tools(NativeEvent("tool_calls", input_turn=turn, calls=bad))
    assert [result["state"] for _, result in send.await_args.args[0]] == ["stale", "denied", "denied"]
    assert not session.desktop_tasks
    delegate.assert_not_called()
    request = NativeEvent("tool_calls", input_turn=turn, calls=(NativeFunction("anelf_delegate", "valid", True),))
    assert await desktop.tools(request)
    assert not await desktop.tools(request)
    await wait_for(lambda: delegate.await_count == 1)
    delegate.assert_awaited_once_with(text, turn)
    session.desktop_enabled = False
    session.desktop_enabled = True
    assert not desktop.current(turn)
    desktop.press()
    turn = session.next_turn()
    desktop.begin(turn)
    desktop.release()
    assert desktop.current(turn)
    session.desktop_revoked_through = turn
    assert not desktop.current(turn)
    await session.close()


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
            assert "tools" not in first.get("setup", first.get("session", {}))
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


@pytest.mark.usefixtures("native")
@pytest.mark.parametrize("provider", [OpenAiRealtimeClient, QwenRealtimeClient, GeminiLiveClient])
async def test_native_delegation_through_real_websocket(
    provider: type, app: FakeApp, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gemini = provider is GeminiLiveClient
    messages: list[dict[str, Any]] = []
    peers: list[ServerConnection] = []

    async def handle(ws: ServerConnection) -> None:
        peers.append(ws)
        messages.append(json.loads(await ws.recv()))
        await ws.send(json.dumps({"setupComplete": {}} if gemini else {"type": "session.updated"}))
        async for raw in ws:
            messages.append(json.loads(raw))

    monkeypatch.setattr("agent.realtime.native.call.get_config_bool", lambda *args: True)
    engine, sink = RealtimeEngine(), FakeSink()
    async with serve(handle, "127.0.0.1", 0) as server:
        client = provider(api_key="local", ws_base=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        monkeypatch.setattr("agent.realtime.native.create_native_client", lambda *a, **kw: client)
        session = await engine.start("c", make_delivery(), sink.as_sink(), call_mode=CallMode.PTT)
        try:
            setup = messages[0]["setup" if gemini else "session"]
            tools = setup["tools"]
            functions = tools[0]["functionDeclarations"] if gemini else [item.get("function", item) for item in tools]
            assert {fn["name"] for fn in functions} == {"anelf_delegate", "anelf_stop", "anelf_status"}
            assert all(not fn["parameters"]["properties"] for fn in functions)
            assert engine.desktop_mode("c", True)
            await engine.ptt_press("c")
            for _ in range(7):
                await engine.accept_pcm("c", pcm_tone(60))
            await engine.ptt_release("c")
            ws = peers[0]
            text = "桌面任务，查看当前窗口"
            if gemini:
                await ws.send(json.dumps({"serverContent": {"inputTranscription": {"text": text}}}))
                request = {"toolCall": {"functionCalls": [{"name": "anelf_delegate", "id": "first", "args": {}}]}}
            else:
                await ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "item1"}))
                await ws.send(json.dumps({"type": "conversation.item.input_audio_transcription.completed",
                                          "item_id": "wrong", "transcript": text}))
                request = {"type": "response.done", "response": {"status": "completed", "output": [
                    {"type": "function_call", "name": "anelf_delegate", "call_id": "first", "arguments": "{}"},
                ]}}
            await ws.send(json.dumps(request))
            await wait_for(lambda: any("toolResponse" in item or item.get("type") == "conversation.item.create"
                                       for item in messages))
            assert not app.messages
            if gemini:
                await ws.send(json.dumps({"serverContent": {"turnComplete": True}}))
            else:
                final = {"type": "conversation.item.input_audio_transcription.completed", "item_id": "item1",
                         "transcript": text}
                await ws.send(json.dumps(final))
                await ws.send(json.dumps(final))
            await wait_for(lambda: any(name == "rt_desktop_task" for name, _ in sink.events))
            assert len(app.messages) == 1 and app.messages[0]["content"] == text
            scope = engine._scope_of(session)
            message_id = app.messages[0]["message_id"]
            target = engine.desktop_for_action(scope, message_id, "run")
            assert target and target.message_id == message_id
            await engine._on_delta({"scope": scope, "message_id": message_id, "turn_id": "run", "delta": "不回传"})
            assert session.tts_pipeline is None
            response = next(m for m in messages if "toolResponse" in m or m.get("type") == "conversation.item.create")
            assert "first" in str(response) and "awaiting_transcript" in str(response)
            assert text not in json.dumps(messages, ensure_ascii=False)
            if gemini:
                await ws.send(json.dumps({"toolCallCancellation": {"ids": ["first"]}}))
                await wait_for(lambda: not session.native.desktop.current(1))
            else:
                engine.input_gap("c")
            with pytest.raises(ValueError, match="原生语音委派"):
                engine.desktop_for_action(scope, message_id, "run")
        finally:
            await engine.stop("c")
