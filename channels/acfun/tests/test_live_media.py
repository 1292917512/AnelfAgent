"""直播源的按需采样、退场、诊断与地址边界。使用内存样本，不访问平台。"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent.channel import ProviderUnavailable, vision_look
from channels.acfun.client import AcfunClient
from channels.acfun.config import AcfunConfig
from channels.acfun.live import media, stream
from channels.acfun.live.connection import LiveRoomConnection
from channels.acfun.live.entry import EnterParams
from channels.acfun.live.manager import LiveSessionManager
from channels.acfun.live.media import LiveMedia
from channels.acfun.live.stream import Playback, PlaybackExpired, SampleError, select_playback
from channels.acfun.tools import AcfunToolsMixin
from core.path import ConfigPaths
from tests.helpers.vision import small_frame

_URL = "https://ali-acfun-adaptive.pull.etoote.com/live/room.flv?auth=private-test-value"


def playback(suffix: str = "") -> Playback:
    result = select_playback([{"url": _URL + suffix, "bitrate": "1000"}])
    assert result is not None
    return result


def jpeg() -> bytes:
    return base64.b64decode(small_frame("JPEG"))


def connection(uid: str = "1001") -> LiveRoomConnection:
    return LiveRoomConnection(uid, enter_params_fn=AsyncMock(), credentials_fn=Mock(),
                              on_state=AsyncMock(), on_event=AsyncMock())


def test_selects_only_platform_flv_and_keeps_secrets_out_of_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = [None, 7, {}, {"url": []}, *({"url": url} for url in (
        "http://bad.pull.etoote.com/a.flv", "https://127.0.0.1/a.flv",
        "https://x.pull.etoote.com.example.org/a.flv", "https://bad@x.pull.etoote.com/a.flv",
        "https://x.pull.etoote.com:9999/a.flv", "https://x.pull.etoote.com/a.m3u8",
    ))]
    assert select_playback(bad) is None
    variants = [*bad, {"url": _URL + "-auto", "bitrate": "broken"},
                {"url": _URL + "-high", "bitrate": 3000, "defaultSelect": True},
                {"url": _URL, "bitrate": 1000}]
    manifest = {"liveAdaptiveManifest": [{"adaptationSet": {"representation": variants}}]}
    live = {"liveId": "lid", "availableTickets": ["private-ticket"],
            "enterRoomAttach": "private-attach", "videoPlayRes": json.dumps(manifest)}
    client = AcfunClient()
    acer = Mock(uid=1001, did="mock")
    acer.client.get.return_value.json.return_value = {"result": 0, "liveId": "lid", "authorId": 1001}
    acer.client.post.return_value.json.return_value = {"result": 1, "data": live}
    monkeypatch.setattr(client, "require_acer", lambda: acer)
    params = client.live_enter_params("1001")
    acer.client.get.assert_called_once()
    acer.client.post.assert_called_once()
    assert params.playback == playback() and "private" not in repr(params)
    assert params.is_author
    live["videoPlayRes"] = "{invalid"
    fallback = client.live_enter_params("1001")
    assert fallback.playback is None and fallback.tickets == ["private-ticket"]


async def test_lazy_room_refresh_and_stream_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", str(tmp_path))
    sample = AsyncMock(return_value=jpeg())
    monkeypatch.setattr(media, "sample", sample)
    conn = connection()
    conn._params = EnterParams(live_id="one")
    try:
        await conn._bind_media(playback())
        original = conn.media
        assert original is not None
        key = original.stream.key
        assert key == "channel:acfun:room-1001" and original.snapshot()["revision"] is None
        sample.assert_not_awaited()
        await conn._bind_media(playback("-refresh"))
        assert conn.media is original and original.playback == playback("-refresh")
        frame = json.loads(await vision_look(key))
        assert frame["_multimodal"] and Path(frame["images"][0]).read_bytes() == jpeg()
        assert original.snapshot()["revision"] is not None
        assert frame["stream_session"] == original.snapshot()["stream_session"] == conn.broadcast
        assert conn.broadcast in frame["text"] and frame["read_started_at"] <= frame["captured_at"]
        assert "private" not in json.dumps(original.snapshot())
        conn._params = EnterParams(live_id="two")
        await conn._bind_media(playback("-new"))
        assert not original.stream.enabled and conn.media is not original
        assert conn.media is not None and conn.media.stream.revision is None
        await original.close()
        assert conn.media.stream.enabled
        await conn._bind_media(None)
        assert conn.media is None and "error" in json.loads(await vision_look(key))
    finally:
        await conn.stop()


async def test_renewal_stays_in_same_show_and_retries_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = connection()
    conn._params = EnterParams(live_id="one", tickets=["saved"])
    params = EnterParams(live_id="one", playback=playback("-new"), tickets=["other"])
    refresh = AsyncMock(return_value=params)
    conn._enter_params_fn = refresh
    read = AsyncMock(side_effect=[PlaybackExpired(), jpeg(), PlaybackExpired(), PlaybackExpired(), PlaybackExpired()])
    monkeypatch.setattr(media, "sample", read)
    try:
        await conn._bind_media(playback())
        assert conn.media is not None
        assert await conn.media._frame() == jpeg()
        assert read.await_args_list[1].args[0] == params.playback and conn._current_ticket == "saved"
        with pytest.raises(PlaybackExpired):
            await conn.media._frame()
        assert read.await_count == 4 and refresh.await_count == 2
        params.live_id = "two"
        with pytest.raises(SampleError, match="续期"):
            await conn.media._frame()
        assert read.await_count == 5 and conn.media.live_id == "one"
    finally:
        await conn.stop()


async def test_room_listener_is_explicit_bounded_and_does_not_inject_transcripts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = AcfunToolsMixin()
    tool.client = SimpleNamespace(is_logined=True)
    tool.config = AcfunConfig()
    tool.live_manager = manager = LiveSessionManager(tool)
    conn = connection()
    conn._params = EnterParams(live_id="one")
    read = AsyncMock(return_value=bytes(64000))
    asr = AsyncMock(side_effect=["sample" * 110, "", ProviderUnavailable("private"), RuntimeError(_URL)])
    monkeypatch.setattr(media, "sample", read)
    monkeypatch.setattr(media, "transcribe_pcm", asr)
    try:
        await conn._bind_media(playback())
        manager._mode = True
        manager._rooms[conn.uid] = conn
        for seconds in (0, 11, False, 2.5, "bogus"):
            assert json.loads(await tool.live_listen(conn.uid, seconds))["cause"] == "param"
        assert "error" in json.loads(await tool.live_listen("9999"))
        read.assert_not_awaited()
        result = json.loads(await tool.live_listen(conn.uid, 3))
        assert result["speech"] and result["truncated"] and len(result["transcript"]) == 500
        assert result["seconds"] == 2 and result["uid"] == conn.uid
        assert result["stream_session"] == conn.broadcast
        assert result["listen_window"][0] <= result["listen_window"][1]
        read.assert_awaited_once_with(playback(), seconds=3)
        assert not json.loads(await tool.live_listen(conn.uid))["speech"]
        for _ in range(2):
            outcome = json.loads(await tool.live_listen(conn.uid))
            assert not outcome["success"] and "ASR" in outcome["error"] and "private" not in str(outcome)
        status = await tool.live_status()
        assert "channel:acfun:room-1001" in status and "sample" not in status and "private" not in status
    finally:
        await manager.stop()
    assert "error" in json.loads(await tool.live_listen(conn.uid))


async def test_close_cancels_both_jobs_and_drops_late_results(monkeypatch: pytest.MonkeyPatch) -> None:
    started, listening = asyncio.Event(), asyncio.Event()
    stopped: list[int] = []

    async def read(_: Playback, seconds: int = 0) -> bytes:
        (listening if seconds else started).set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.append(seconds)
            if not seconds:
                return jpeg()
            raise
        raise AssertionError

    monkeypatch.setattr(media, "sample", read)
    room = LiveMedia("1001", "one", playback(), AsyncMock())
    try:
        frame = asyncio.create_task(vision_look(room.stream.key))
        speech = asyncio.create_task(room.listen(3))
        async with asyncio.timeout(2):
            await started.wait()
            await listening.wait()
            with pytest.raises(SampleError, match="正在采样"):
                await room.listen(3)
            await room.close()
        assert sorted(stopped) == [0, 3] and not room.stream.enabled
        assert "error" in json.loads(await frame)
        with pytest.raises(SampleError, match="停止"):
            await speech
    finally:
        await room.close()


@pytest.mark.parametrize("status", [302, 403, 503])
async def test_cdn_no_redirect_or_account_credentials(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, headers={"Location": "http://127.0.0.1:9999/example.flv"})

    monkeypatch.setattr(stream, "AsyncNetworkTransport", lambda: httpx.MockTransport(handler))
    with pytest.raises(PlaybackExpired if status == 403 else SampleError) as caught:
        await stream.sample(playback())
    assert len(seen) == 1 and "cookie" not in seen[0].headers and "authorization" not in seen[0].headers
    assert "private" not in str(caught.value)


async def test_untrusted_failure_text_never_reaches_model_or_ui(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media, "sample", AsyncMock(side_effect=RuntimeError(_URL)))
    room = LiveMedia("1001", "one", playback(), AsyncMock())
    try:
        reply = json.loads(await vision_look(room.stream.key))
        assert "error" in reply and "private" not in str(reply) and "private" not in str(room.snapshot())
    finally:
        await room.close()


async def test_audio_marks_acquisition_before_transcription_and_reports_frame_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", str(tmp_path))
    now = 1_800_000_000.0
    monkeypatch.setattr("channels.acfun.live.media.time.time", lambda: now)
    conn = connection()
    conn._params = EnterParams(live_id="private-broadcast")

    async def acquire(_, seconds=0):
        nonlocal now
        now += seconds or 1
        return bytes(32000 * seconds) if seconds else jpeg()

    async def transcribe(*_):
        nonlocal now
        now += 12
        return "直播语音"

    monkeypatch.setattr(media, "sample", acquire)
    monkeypatch.setattr(media, "transcribe_pcm", transcribe)
    try:
        await conn._bind_media(playback())
        room = conn.media
        assert room is not None
        frame = json.loads(await vision_look(room.stream.key))
        now += 3
        result = await room.listen(2)
        assert conn.broadcast == frame["stream_session"] == result["stream_session"]
        assert result["frame_window"] == (frame["read_started_at"], frame["captured_at"])
        assert "同步" in result["alignment"]
        assert result["listen_window"] == (now - 14, now - 12)
        assert room.snapshot()["listen_age"] == 12
        assert "private" not in json.dumps([result, room.snapshot(), frame])
    finally:
        await conn.stop()
